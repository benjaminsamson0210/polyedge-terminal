from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Literal
from urllib.parse import urlparse
from pydantic import BaseModel, Field

from backend.constraint_extractor import assess_resolution_risk, load_gemini_api_key
from backend.models import Market, RiskLevel
from backend.storage import PolyEdgeStore


RuleCategory = Literal[
    "ORACLE_MISMATCH",
    "TIMESTAMP_CUTOFF",
    "VOID_AMBIGUITY",
    "DEFINITION_DRIFT",
]


class QuotedEvidence(BaseModel):
    rule_category: RuleCategory
    market_a_quote: str = ""
    market_b_quote: str = ""
    plain_english_summary: str


class UmaAuditResult(BaseModel):
    market_id: str
    question: str
    resolution_risk: RiskLevel
    risk_score: int = Field(..., ge=0, le=100)
    auditor_mode: Literal["heuristic_only", "hybrid_llm"] = "heuristic_only"
    cached: bool = False
    plain_english_summary: str
    quoted_evidence: list[QuotedEvidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    checked_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


_VOID_PATTERNS = [
    r"50/50",
    r"50\s*cents",
    r"void",
    r"cancel(?:led|ed)?",
    r"ambiguit(?:y|ies)",
    r"sole discretion",
    r"postponed",
]

_DEFINITION_DRIFT_PATTERNS = [
    r"consensus of credible reporting",
    r"official announcement",
    r"peace deal",
    r"ceasefire",
    r"invasion",
    r"de facto",
    r"uma(?:'s)?\s+discretion",
]


def extract_slug_from_url(url_or_slug: str) -> str:
    raw = (url_or_slug or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if "event" in parts:
            idx = parts.index("event")
            if idx + 1 < len(parts):
                return parts[idx + 1].strip()
        if "market" in parts:
            idx = parts.index("market")
            if idx + 1 < len(parts):
                return parts[idx + 1].strip()
        return parts[-1].strip() if parts else ""
    return raw.strip("/").split("/")[0]


def _extract_matching_sentence(text: str, patterns: list[str]) -> str | None:
    if not text:
        return None
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for sent in sentences:
            if rx.search(sent):
                return sent.strip()[:320]
    return None


def compute_market_hash(market: Market, sibling_markets: list[Market] | None = None) -> str:
    payload = {
        "id": market.id,
        "question": market.question.strip(),
        "resolution_source": (market.resolution_source or "").strip(),
        "description": (market.description or "").strip(),
        "end_date": (market.end_date or "").strip(),
        "siblings": [
            {
                "id": s.id,
                "resolution_source": (s.resolution_source or "").strip(),
                "description": (s.description or "").strip(),
                "end_date": (s.end_date or "").strip(),
            }
            for s in (sibling_markets or [])
            if s.id != market.id
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _default_gemini_uma_audit(market: Market, siblings: list[Market]) -> dict[str, Any] | None:
    api_key = load_gemini_api_key()
    if not api_key:
        return None
    from google import genai  # type: ignore

    client = genai.Client(api_key=api_key)
    sib_text = "\n".join(
        f"- {s.id}: source='{s.resolution_source or ''}' | desc='{s.description or ''}'"
        for s in siblings[:5]
    )
    prompt = (
        "Audit this Polymarket market and sibling markets for UMA resolution-rule traps. "
        "Return strict JSON with keys: resolution_risk ('LOW'|'MEDIUM'|'HIGH'), "
        "plain_english_summary (string), quoted_evidence (list of {rule_category, market_a_quote, market_b_quote, plain_english_summary}). "
        "Only quote verbatim text.\n"
        f"PRIMARY ({market.id}): question='{market.question}' | source='{market.resolution_source or ''}' | desc='{market.description or ''}'\n"
        f"SIBLINGS:\n{sib_text}"
    )
    resp = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config={"response_mime_type": "application/json", "temperature": 0.1},
    )
    return json.loads(resp.text or "{}")


def audit_market_resolution(
    market: Market,
    sibling_markets: list[Market] | None = None,
    use_llm: bool = False,
    store: PolyEdgeStore | None = None,
    llm_fn: Callable[[Market, list[Market]], dict[str, Any] | None] | None = None,
) -> UmaAuditResult:
    siblings = [s for s in (sibling_markets or []) if s.id != market.id]
    cache_key = compute_market_hash(market, siblings)

    if store is not None:
        cached_payload = store.get_cached_audit(cache_key)
        if cached_payload is not None:
            cached_payload["cached"] = True
            return UmaAuditResult.model_validate(cached_payload)

    quotes: list[QuotedEvidence] = []
    warnings: list[str] = []
    risk_score = 10
    risk: RiskLevel = "LOW"

    primary_text = f"{market.resolution_source or ''}. {market.description or ''}".strip()

    # 1. Cross-market sibling diffs (Oracle exchange, timing cadence, differing source)
    for sib in siblings:
        pair_risk, pair_notes = assess_resolution_risk(market, sib)
        sib_text = f"{sib.resolution_source or ''}. {sib.description or ''}".strip()
        if "Oracle exchange mismatch" in pair_notes:
            risk = "HIGH"
            risk_score = max(risk_score, 90)
            quotes.append(
                QuotedEvidence(
                    rule_category="ORACLE_MISMATCH",
                    market_a_quote=(market.resolution_source or market.description or "")[:320],
                    market_b_quote=(sib.resolution_source or sib.description or "")[:320],
                    plain_english_summary=f"Different price feeds between {market.id} and {sib.id}: {pair_notes}",
                )
            )
            warnings.append(pair_notes)
        if "Settlement timing rule mismatch" in pair_notes:
            risk = "HIGH"
            risk_score = max(risk_score, 85)
            quotes.append(
                QuotedEvidence(
                    rule_category="TIMESTAMP_CUTOFF",
                    market_a_quote=_extract_matching_sentence(primary_text, [r"intraday", r"1-minute", r"daily close", r"00:00 utc"])
                    or primary_text[:280],
                    market_b_quote=_extract_matching_sentence(sib_text, [r"intraday", r"1-minute", r"daily close", r"00:00 utc"])
                    or sib_text[:280],
                    plain_english_summary=f"Settlement clock/window mismatch vs {sib.id}: {pair_notes}",
                )
            )
            warnings.append(pair_notes)
        elif pair_risk == "MEDIUM" and "Different resolution sources" in pair_notes:
            if risk == "LOW":
                risk = "MEDIUM"
            risk_score = max(risk_score, 55)
            quotes.append(
                QuotedEvidence(
                    rule_category="ORACLE_MISMATCH",
                    market_a_quote=(market.resolution_source or "")[:240],
                    market_b_quote=(sib.resolution_source or "")[:240],
                    plain_english_summary=pair_notes,
                )
            )
            warnings.append(pair_notes)

    # 2. Single-market void & ambiguity traps
    void_quote = _extract_matching_sentence(primary_text, _VOID_PATTERNS)
    if void_quote:
        if risk != "HIGH":
            risk = "HIGH" if ("50/50" in void_quote.lower() or "sole discretion" in void_quote.lower()) else "MEDIUM"
        risk_score = max(risk_score, 80 if risk == "HIGH" else 55)
        quotes.append(
            QuotedEvidence(
                rule_category="VOID_AMBIGUITY",
                market_a_quote=void_quote,
                market_b_quote="",
                plain_english_summary="Contains 50/50 split, cancellation, or discretionary void language that can trap capital.",
            )
        )
        warnings.append("Void / 50-50 settlement clause detected in market rules.")

    drift_quote = _extract_matching_sentence(primary_text, _DEFINITION_DRIFT_PATTERNS)
    if drift_quote:
        if risk == "LOW":
            risk = "MEDIUM"
        risk_score = max(risk_score, 60)
        quotes.append(
            QuotedEvidence(
                rule_category="DEFINITION_DRIFT",
                market_a_quote=drift_quote,
                market_b_quote="",
                plain_english_summary="Relies on subjective event definitions or 'consensus of credible reporting', historically prone to UMA disputes.",
            )
        )
        warnings.append("Subjective resolution phrasing increases UMA DVM dispute probability.")

    if not (market.resolution_source or "").strip() and not (market.description or "").strip():
        if risk == "LOW":
            risk = "MEDIUM"
        risk_score = max(risk_score, 50)
        warnings.append("Missing explicit resolution source and rule text; inspect Polymarket rules manually before sizing.")

    auditor_mode: Literal["heuristic_only", "hybrid_llm"] = "heuristic_only"
    summary_text = (
        quotes[0].plain_english_summary
        if quotes
        else "No conflicting oracle exchanges, timing mismatches, or 50/50 void traps detected in rule text."
    )

    # 3. Optional Gemini / custom LLM enrichment with graceful fallback
    if use_llm:
        runner = llm_fn or _default_gemini_uma_audit
        try:
            llm_out = runner(market, siblings)
            if isinstance(llm_out, dict):
                auditor_mode = "hybrid_llm"
                llm_risk = llm_out.get("resolution_risk")
                rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
                if llm_risk in rank and rank[llm_risk] > rank[risk]:
                    risk = llm_risk
                    risk_score = max(risk_score, 85 if risk == "HIGH" else 55)
                if llm_out.get("plain_english_summary"):
                    summary_text = str(llm_out["plain_english_summary"])
                valid_cats = {"ORACLE_MISMATCH", "TIMESTAMP_CUTOFF", "VOID_AMBIGUITY", "DEFINITION_DRIFT"}
                for item in llm_out.get("quoted_evidence") or []:
                    if isinstance(item, dict) and item.get("plain_english_summary"):
                        raw_cat = str(item.get("rule_category") or "").upper()
                        if raw_cat not in valid_cats:
                            if any(k in raw_cat for k in ("TIME", "CUTOFF", "ZONE")):
                                raw_cat = "TIMESTAMP_CUTOFF"
                            elif any(k in raw_cat for k in ("VOID", "DISCRETION", "SPLIT")):
                                raw_cat = "VOID_AMBIGUITY"
                            elif any(k in raw_cat for k in ("ORACLE", "EXCHANGE", "PRICE", "SOURCE", "CURRENCY")):
                                raw_cat = "ORACLE_MISMATCH"
                            else:
                                raw_cat = "DEFINITION_DRIFT"
                        q_obj = QuotedEvidence(
                            rule_category=raw_cat,  # type: ignore[arg-type]
                            market_a_quote=str(item.get("market_a_quote") or ""),
                            market_b_quote=str(item.get("market_b_quote") or ""),
                            plain_english_summary=str(item.get("plain_english_summary")),
                        )
                        if not any(
                            existing.rule_category == q_obj.rule_category
                            and existing.market_a_quote == q_obj.market_a_quote
                            for existing in quotes
                        ):
                            quotes.append(q_obj)
        except Exception as exc:
            auditor_mode = "heuristic_only"
            warnings.append(f"LLM enrichment unavailable ({exc.__class__.__name__}); used deterministic rule audit.")

    result = UmaAuditResult(
        market_id=market.id,
        question=market.question,
        resolution_risk=risk,
        risk_score=risk_score,
        auditor_mode=auditor_mode,
        cached=False,
        plain_english_summary=summary_text,
        quoted_evidence=quotes,
        warnings=warnings,
    )

    if store is not None:
        store.save_cached_audit(cache_key, market.id, result.model_dump())

    return result
