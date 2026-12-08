from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from backend.models import LogicalConstraint, Market, RiskLevel


SANDBOX_ENV_PATH = Path(r"d:\Antigravity projects\Sandbox\.env")


def load_gemini_api_key() -> str | None:
    """Load GEMINI_API_KEY from environment or Sandbox .env without external deps."""
    env_val = os.environ.get("GEMINI_API_KEY")
    if env_val and env_val.strip():
        return env_val.strip()
    if SANDBOX_ENV_PATH.exists():
        for raw_line in SANDBOX_ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                cleaned = v.strip().strip('"').strip("'")
                if cleaned:
                    return cleaned
    return None


def _parse_numeric_threshold(text: str) -> float | None:
    """Extract dollar/numeric price targets like '$150,000', '$120k', '$4,000'."""
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmMbB])?", text)
    if not m:
        return None
    val = float(m.group(1).replace(",", ""))
    suffix = (m.group(2) or "").lower()
    if suffix == "k":
        val *= 1_000.0
    elif suffix == "m":
        val *= 1_000_000.0
    elif suffix == "b":
        val *= 1_000_000_000.0
    return val


def _parse_iso_date(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    s = date_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _normalize_subject(question: str) -> str:
    """Normalize a market question by stripping numbers, dates, and punctuation for grouping."""
    q = question.lower()
    q = re.sub(r"\$\s*[0-9][0-9,]*(?:\.[0-9]+)?\s*[kmb]?", "<AMT>", q)
    q = re.sub(
        r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(?:,\s*\d{4})?",
        "<DATE>",
        q,
    )
    q = re.sub(r"\bq[1-4]\s*\d{4}\b", "<DATE>", q)
    q = re.sub(r"[^a-z0-9<> ]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def assess_resolution_risk(m_a: Market, m_b: Market) -> tuple[RiskLevel, str]:
    """Audit two markets for resolution-source, timestamp, or settlement-rule mismatches."""
    notes: list[str] = []
    risk: RiskLevel = "LOW"

    src_a = (m_a.resolution_source or "").strip().lower()
    src_b = (m_b.resolution_source or "").strip().lower()
    desc_a = (m_a.description or "").strip().lower()
    desc_b = (m_b.description or "").strip().lower()

    exchanges = ("coinbase", "binance", "kraken", "bitstamp", "okx", "bybit")
    ex_a = {e for e in exchanges if e in src_a or e in desc_a}
    ex_b = {e for e in exchanges if e in src_b or e in desc_b}
    if ex_a and ex_b and ex_a != ex_b:
        risk = "HIGH"
        notes.append(f"Oracle exchange mismatch: {sorted(ex_a)} vs {sorted(ex_b)}.")

    cadence_a = "intraday" if ("intraday" in src_a or "intraday" in desc_a or "1-minute" in desc_a) else (
        "daily_close" if ("daily close" in desc_a or "00:00 utc" in desc_a or "daily utc close" in src_a) else ""
    )
    cadence_b = "intraday" if ("intraday" in src_b or "intraday" in desc_b or "1-minute" in desc_b) else (
        "daily_close" if ("daily close" in desc_b or "00:00 utc" in desc_b or "daily utc close" in src_b) else ""
    )
    if cadence_a and cadence_b and cadence_a != cadence_b:
        risk = "HIGH"
        notes.append(f"Settlement timing rule mismatch: {cadence_a} vs {cadence_b}.")

    if src_a and src_b and src_a != src_b and risk != "HIGH":
        risk = "MEDIUM"
        notes.append(f"Different resolution sources: '{m_a.resolution_source}' vs '{m_b.resolution_source}'.")

    if re.search(r"\bdiffers?\s+from\b", desc_a) or re.search(r"\bdiffers?\s+from\b", desc_b):
        if risk != "HIGH":
            risk = "HIGH"
        notes.append("Description explicitly flags divergent settlement mechanics.")

    return risk, " ".join(notes) if notes else "Aligned settlement source and criteria."


def extract_structural_constraints(markets: list[Market]) -> list[LogicalConstraint]:
    """Stage 1: Deterministic NegRisk exhaustive partition extraction."""
    groups: dict[str, list[Market]] = defaultdict(list)
    for m in markets:
        if m.neg_risk:
            gid = m.neg_risk_market_id or m.event_id
            if gid:
                groups[gid].append(m)

    constraints: list[LogicalConstraint] = []
    for gid, grp in groups.items():
        if len(grp) >= 2:
            constraints.append(
                LogicalConstraint(
                    id=f"c-struct-{gid}",
                    constraint_type="EXHAUSTIVE_PARTITION",
                    market_ids=[m.id for m in grp],
                    source="structural",
                    rationale=f"NegRisk event '{gid}' enforces mutually exclusive and exhaustive outcomes (sum z_i == 1).",
                    resolution_risk="LOW",
                    risk_notes="Shared NegRisk contract adapter and identical resolution source.",
                    confidence=1.0,
                )
            )
    return constraints


def extract_heuristic_constraints(
    markets: list[Market],
    existing_pairs: set[tuple[str, str]],
) -> list[LogicalConstraint]:
    """Stage 2: Offline deterministic monotonicity (price threshold & deadline) extraction."""
    constraints: list[LogicalConstraint] = []
    non_negrisk = [m for m in markets if not m.neg_risk]

    by_event_or_template: dict[str, list[Market]] = defaultdict(list)
    for m in non_negrisk:
        key = m.event_id or _normalize_subject(m.question)
        by_event_or_template[key].append(m)

    c_counter = 1
    for grp_key, grp in by_event_or_template.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                m1, m2 = grp[i], grp[j]
                pair_key = tuple(sorted((m1.id, m2.id)))
                if pair_key in existing_pairs:
                    continue

                # 1. Numeric threshold monotonicity on upward "reach / above / hit" questions
                t1 = _parse_numeric_threshold(m1.question)
                t2 = _parse_numeric_threshold(m2.question)
                upward_words = ("reach", "above", "exceed", "hit", "over", "at least")
                if (
                    t1 is not None
                    and t2 is not None
                    and t1 != t2
                    and any(w in m1.question.lower() for w in upward_words)
                    and any(w in m2.question.lower() for w in upward_words)
                    and _normalize_subject(m1.question) == _normalize_subject(m2.question)
                ):
                    high_m, low_m = (m1, m2) if t1 > t2 else (m2, m1)
                    high_t, low_t = max(t1, t2), min(t1, t2)
                    risk, r_notes = assess_resolution_risk(high_m, low_m)
                    constraints.append(
                        LogicalConstraint(
                            id=f"c-heur-{c_counter}",
                            constraint_type="IMPLIES",
                            market_ids=[high_m.id, low_m.id],
                            source="heuristic",
                            rationale=f"Threshold monotonicity: reaching ${high_t:,.0f} implies reaching ${low_t:,.0f} ({high_m.id} => {low_m.id}).",
                            resolution_risk=risk,
                            risk_notes=r_notes,
                            confidence=0.95,
                        )
                    )
                    existing_pairs.add(pair_key)
                    c_counter += 1
                    continue

                # 2. Deadline monotonicity on identical normalized action
                d1 = _parse_iso_date(m1.end_date)
                d2 = _parse_iso_date(m2.end_date)
                if (
                    d1 is not None
                    and d2 is not None
                    and d1 != d2
                    and _normalize_subject(m1.question) == _normalize_subject(m2.question)
                ):
                    earlier_m, later_m = (m1, m2) if d1 < d2 else (m2, m1)
                    risk, r_notes = assess_resolution_risk(earlier_m, later_m)
                    constraints.append(
                        LogicalConstraint(
                            id=f"c-heur-{c_counter}",
                            constraint_type="IMPLIES",
                            market_ids=[earlier_m.id, later_m.id],
                            source="heuristic",
                            rationale=f"Deadline monotonicity: occurring by {earlier_m.end_date} implies occurring by {later_m.end_date}.",
                            resolution_risk=risk,
                            risk_notes=r_notes,
                            confidence=0.95,
                        )
                    )
                    existing_pairs.add(pair_key)
                    c_counter += 1

    return constraints


def build_tfidf_candidate_clusters(markets: list[Market], sim_threshold: float = 0.25) -> list[list[Market]]:
    """Group non-NegRisk markets into candidate clusters using TF-IDF similarity + event_id."""
    non_nr = [m for m in markets if not m.neg_risk]
    if len(non_nr) < 2:
        return []

    texts = [f"{m.question} {m.description or ''}" for m in non_nr]
    vec = TfidfVectorizer(stop_words="english")
    mat = vec.fit_transform(texts)
    sim = cosine_similarity(mat)

    n = len(non_nr)
    adj: dict[int, set[int]] = defaultdict(set)
    for i in range(n):
        for j in range(i + 1, n):
            same_evt = bool(non_nr[i].event_id and non_nr[i].event_id == non_nr[j].event_id)
            if same_evt or sim[i, j] >= sim_threshold:
                adj[i].add(j)
                adj[j].add(i)

    visited: set[int] = set()
    clusters: list[list[Market]] = []
    for i in range(n):
        if i in visited or not adj[i]:
            continue
        comp: list[int] = []
        stack = [i]
        visited.add(i)
        while stack:
            curr = stack.pop()
            comp.append(curr)
            for nb in adj[curr]:
                if nb not in visited:
                    visited.add(nb)
                    stack.append(nb)
        if len(comp) >= 2:
            clusters.append([non_nr[idx] for idx in sorted(comp)])
    return clusters


def extract_llm_constraints(
    markets: list[Market],
    existing_pairs: set[tuple[str, str]],
) -> tuple[list[LogicalConstraint], str]:
    """Stage 3: Gemini LLM semantic constraint extractor & UMA rule auditor."""
    api_key = load_gemini_api_key()
    if not api_key:
        return [], "skipped (GEMINI_API_KEY not found; using structural + heuristic)"

    candidate_clusters = build_tfidf_candidate_clusters(markets)
    if not candidate_clusters:
        return [], "ok (no multi-market non-NegRisk clusters needed LLM)"

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        return [], f"fallback (google-genai import error: {exc})"

    client = genai.Client(api_key=api_key)
    extracted: list[LogicalConstraint] = []
    valid_ids = {m.id for m in markets}
    c_idx = 1

    for cluster in candidate_clusters:
        payload = [
            {
                "id": m.id,
                "question": m.question,
                "end_date": m.end_date,
                "resolution_source": m.resolution_source,
                "description": m.description,
            }
            for m in cluster
        ]
        prompt = (
            "You are a quantitative prediction-market logician and UMA resolution-rule auditor.\n"
            "Analyze the candidate markets below and output ONLY strict JSON matching:\n"
            '{"constraints": [{"constraint_type": "IMPLIES|MUTUALLY_EXCLUSIVE|EXHAUSTIVE_PARTITION|EQUIVALENT", '
            '"market_ids": ["id1", "id2"], "rationale": "...", "resolution_risk": "LOW|MEDIUM|HIGH", '
            '"risk_notes": "...", "confidence": 0.95}]}\n'
            "Rules:\n"
            "- For IMPLIES, market_ids=[A, B] means A happening strictly guarantees B happens (z_A <= z_B).\n"
            "- Check resolution_source, timestamps, intraday vs daily close, and wording edge cases carefully.\n"
            "- If two markets look logically linked on the surface but have different settlement sources/rules "
            "(e.g. Coinbase intraday vs Binance daily close), still emit the apparent constraint if useful to flag, "
            "AND mark resolution_risk='HIGH' explaining the trap.\n"
            "- Do not invent market_ids not in the input.\n\n"
            f"Markets:\n{json.dumps(payload, indent=2)}"
        )
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            data = json.loads(resp.text or "{}")
            for item in data.get("constraints", []):
                mids = [mid for mid in item.get("market_ids", []) if mid in valid_ids]
                ctype = item.get("constraint_type")
                if len(mids) < 2 or ctype not in (
                    "IMPLIES",
                    "MUTUALLY_EXCLUSIVE",
                    "EXHAUSTIVE_PARTITION",
                    "EQUIVALENT",
                ):
                    continue
                if len(mids) == 2:
                    pair = tuple(sorted((mids[0], mids[1])))
                    if pair in existing_pairs:
                        continue
                    existing_pairs.add(pair)
                risk = item.get("resolution_risk", "MEDIUM")
                if risk not in ("LOW", "MEDIUM", "HIGH"):
                    risk = "MEDIUM"
                extracted.append(
                    LogicalConstraint(
                        id=f"c-llm-{c_idx}",
                        constraint_type=ctype,
                        market_ids=mids,
                        source="llm",
                        rationale=str(item.get("rationale", "LLM-inferred logical relation.")),
                        resolution_risk=risk,
                        risk_notes=str(item.get("risk_notes", "")),
                        confidence=float(np.clip(float(item.get("confidence", 0.85)), 0.0, 1.0)),
                    )
                )
                c_idx += 1
        except Exception as exc:
            return extracted, f"partial/fallback (Gemini error: {type(exc).__name__}: {exc})"

    return extracted, f"active (gemini-3.5-flash-lite extracted {len(extracted)} constraints)"


def extract_all_constraints(
    markets: list[Market],
    use_llm: bool = False,
) -> tuple[list[LogicalConstraint], str]:
    """Run Stage 1 (Structural), Stage 2 (Heuristic), and optionally Stage 3 (Gemini LLM)."""
    structural = extract_structural_constraints(markets)
    existing_pairs: set[tuple[str, str]] = set()
    for c in structural:
        for i in range(len(c.market_ids)):
            for j in range(i + 1, len(c.market_ids)):
                existing_pairs.add(tuple(sorted((c.market_ids[i], c.market_ids[j]))))

    if use_llm:
        llm_constraints, llm_status = extract_llm_constraints(markets, existing_pairs)
        heuristics = extract_heuristic_constraints(markets, existing_pairs)
        return structural + llm_constraints + heuristics, llm_status

    heuristics = extract_heuristic_constraints(markets, existing_pairs)
    return structural + heuristics, "disabled (structural + deterministic heuristic mode)"


def group_markets_into_clusters(
    markets: list[Market],
    constraints: list[LogicalConstraint],
) -> list[tuple[str, list[Market], list[LogicalConstraint]]]:
    """Partition markets into connected components induced by constraints + event_id."""
    m_map = {m.id: m for m in markets}
    adj: dict[str, set[str]] = {m.id: set() for m in markets}

    for c in constraints:
        mids = [mid for mid in c.market_ids if mid in m_map]
        for i in range(len(mids)):
            for j in range(i + 1, len(mids)):
                adj[mids[i]].add(mids[j])
                adj[mids[j]].add(mids[i])

    # Also group markets sharing a neg_risk_market_id or event_id
    by_event: dict[str, list[str]] = defaultdict(list)
    for m in markets:
        gid = m.neg_risk_market_id or m.event_id
        if gid:
            by_event[gid].append(m.id)
    for mids in by_event.values():
        for i in range(len(mids)):
            for j in range(i + 1, len(mids)):
                adj[mids[i]].add(mids[j])
                adj[mids[j]].add(mids[i])

    visited: set[str] = set()
    clusters: list[tuple[str, list[Market], list[LogicalConstraint]]] = []

    for m in markets:
        if m.id in visited:
            continue
        comp_ids: list[str] = []
        stack = [m.id]
        visited.add(m.id)
        while stack:
            curr = stack.pop()
            comp_ids.append(curr)
            for nb in adj[curr]:
                if nb not in visited:
                    visited.add(nb)
                    stack.append(nb)

        comp_set = set(comp_ids)
        comp_markets = [mk for mk in markets if mk.id in comp_set]
        comp_constraints = [c for c in constraints if all(mid in comp_set for mid in c.market_ids)]
        cid = comp_markets[0].neg_risk_market_id or comp_markets[0].event_id or comp_markets[0].id
        clusters.append((cid, comp_markets, comp_constraints))

    return clusters
