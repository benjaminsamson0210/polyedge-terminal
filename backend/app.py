from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import time
from typing import Any, Literal
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.billing import (
    BillingService,
    CheckoutAlreadyClaimedError,
    CheckoutNotPaidError,
    QuantCohortFullError,
    verify_stripe_signature,
)
from backend.constraint_extractor import extract_all_constraints, group_markets_into_clusters
from backend.fill_survival import FillSurvivalLogger
from backend.models import (
    ArbitrageOpportunity,
    ExecutePaperRequest,
    Market,
    PaperPortfolio,
    PaperPosition,
    ResetPaperRequest,
    ScanRequest,
    ScanResponse,
    ScanSummary,
    SettlePaperRequest,
    WorldStateVerification,
)
from backend.paper_trader import PaperTrader
from backend.polymarket_client import (
    fetch_active_events_raw,
    fetch_event_by_slug,
    fetch_live_markets,
    fetch_token_ask_depth_usdc,
    list_snapshots,
    load_snapshot,
    parse_polymarket_payload,
)
from backend.polytope_solver import solve_cluster_arbitrage
from backend.storage import PolyEdgeStore
from backend.uma_auditor import (
    UmaAuditResult,
    audit_market_resolution,
    compute_market_hash,
    extract_slug_from_url,
)


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
DISPUTE_ARCHIVE_PATH = Path(__file__).resolve().parent.parent / "data" / "dispute_archive.json"

app = FastAPI(
    title="PolyEdge Terminal & Combinatorial Arbitrage Engine",
    description="UMA Rule-Trap Auditor, MILP Marginal Polytope & Bregman KL-Projection Terminal",
    version="1.1.0",
)

paper_trader = PaperTrader()
store = PolyEdgeStore()
billing = BillingService(store)
fill_logger = FillSurvivalLogger(store)


@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "engine": "highs-milp-bregman-v1", "storage": store.backend}


@app.get("/api/snapshots")
def get_snapshots() -> dict[str, list[str]]:
    return {"snapshots": list_snapshots()}


@app.post("/api/scan", response_model=ScanResponse)
def run_scan(req: ScanRequest) -> ScanResponse:
    diagnostics: list[str] = []
    if req.source == "snapshot":
        try:
            markets = load_snapshot(req.snapshot_name)
            diagnostics.append(f"Loaded local snapshot '{req.snapshot_name}' ({len(markets)} markets).")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    elif req.source == "upload":
        if req.payload is None:
            raise HTTPException(status_code=400, detail="Missing 'payload' for upload source.")
        markets = parse_polymarket_payload(req.payload)
        diagnostics.append(f"Parsed uploaded payload ({len(markets)} markets).")
    elif req.source == "live":
        try:
            markets = fetch_live_markets(limit=25)
            diagnostics.append(f"Fetched live Polymarket Gamma/CLOB markets ({len(markets)} markets).")
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported source: {req.source}")

    constraints, llm_status = extract_all_constraints(markets, use_llm=req.use_llm)
    clusters = group_markets_into_clusters(markets, constraints)

    opportunities = []
    for cid, c_markets, c_constraints in clusters:
        opp = solve_cluster_arbitrage(
            cluster_id=cid,
            markets=c_markets,
            constraints=c_constraints,
            execution_mode=req.execution_mode,
            budget_usdc=req.budget_usdc,
            min_roi_pct=req.min_roi_pct,
        )
        opportunities.append(opp)

    # Sort: executable non-blocked arbs first by profit desc, then blocked traps, then efficient clusters
    opportunities.sort(
        key=lambda o: (
            1 if (o.guaranteed_profit > 0 and not o.blocked_from_auto_exec) else (0 if o.blocked_from_auto_exec else -1),
            o.guaranteed_profit,
            o.kl_divergence_to_polytope,
        ),
        reverse=True,
    )

    executable = [o for o in opportunities if o.guaranteed_profit > 0 and not o.blocked_from_auto_exec]
    blocked = [o for o in opportunities if o.blocked_from_auto_exec]
    efficient = [o for o in opportunities if o.guaranteed_profit <= 0]

    summary = ScanSummary(
        markets_scanned=len(markets),
        clusters_analyzed=len(clusters),
        constraints_extracted=len(constraints),
        executable_opportunities=len(executable),
        total_locked_profit_usdc=round(sum(o.guaranteed_profit for o in executable), 4),
        high_risk_traps_blocked=len(blocked),
        efficient_clusters=len(efficient),
        llm_status=llm_status,
        execution_mode=req.execution_mode,
    )

    return ScanResponse(
        summary=summary,
        constraints=constraints,
        opportunities=opportunities,
        diagnostics=diagnostics,
    )


@app.get("/api/paper/portfolio", response_model=PaperPortfolio)
def get_paper_portfolio() -> PaperPortfolio:
    return paper_trader.load_portfolio()


@app.post("/api/paper/execute", response_model=PaperPosition)
def execute_paper_trade(req: ExecutePaperRequest) -> PaperPosition:
    try:
        return paper_trader.execute_opportunity(req.opportunity, allow_high_risk=req.allow_high_risk)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/paper/settle", response_model=PaperPosition)
def settle_paper_trade(req: SettlePaperRequest) -> PaperPosition:
    try:
        return paper_trader.settle_position(req.position_id, mode=req.mode)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/paper/reset", response_model=PaperPortfolio)
def reset_paper_portfolio(req: ResetPaperRequest) -> PaperPortfolio:
    return paper_trader.reset_portfolio(starting_cash=req.starting_cash)


# ── PolyEdge Terminal v1 SaaS Endpoints ─────────────────────────────────────

class UmaCheckRequest(BaseModel):
    url_or_slug: str | None = None
    market: Market | None = None
    siblings: list[Market] = Field(default_factory=list)
    use_llm: bool = False


class WaitlistRequest(BaseModel):
    email: str
    tier: Literal["shield", "quant"] = "quant"


class CheckoutRequest(BaseModel):
    email: str
    tier: Literal["shield", "quant"] = "shield"
    founding: bool = True
    success_url: str = "http://127.0.0.1:8010/?checkout=success&session_id={CHECKOUT_SESSION_ID}"
    cancel_url: str = "http://127.0.0.1:8010/?checkout=canceled"


class ClaimKeyRequest(BaseModel):
    session_id: str


class CronFillSurvivalRequest(BaseModel):
    limit: int = Field(default=8, ge=1, le=25)
    phase: Literal["full", "t0", "recheck"] = "full"
    elapsed_seconds: int = Field(default=15, ge=1, le=300)
    targets: list[dict[str, Any]] = Field(default_factory=list)
    wait_15s: bool = True
    wait_30s: bool = True
    budget_usdc: float = Field(default=250.0, gt=0.0, le=10000.0)


class PortalRequest(BaseModel):
    email: str
    return_url: str = "http://127.0.0.1:8010/"


def _resolve_subscriber_from_auth(authorization: str | None) -> dict[str, Any] | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    raw_key = authorization.split(" ", 1)[1].strip()
    sub = store.get_subscriber_by_api_key(raw_key)
    if not sub or sub.get("status") != "active":
        return None
    return sub


@app.post("/api/v1/uma-check", response_model=UmaAuditResult)
def check_uma_rules(
    req: UmaCheckRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> UmaAuditResult:
    sub = _resolve_subscriber_from_auth(authorization)

    if req.market is not None:
        target_market = req.market
        sibling_markets = req.siblings
    elif req.url_or_slug:
        slug = extract_slug_from_url(req.url_or_slug)
        try:
            fetched = fetch_event_by_slug(slug)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        target_market = fetched[0]
        sibling_markets = fetched[1:]
    else:
        raise HTTPException(status_code=400, detail="Provide either 'url_or_slug' or inline 'market'.")

    # Enforce 3 uncached checks/day/IP for anonymous visitors; cached hits & active subscribers bypass.
    if sub is None:
        cache_key = compute_market_hash(target_market, sibling_markets)
        if store.get_cached_audit(cache_key) is None:
            client_ip = request.client.host if request.client else "unknown"
            allowed, used = store.increment_ip_rate(client_ip, limit=3)
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail=f"Free limit reached ({used}/3 uncached audits today). Subscribe to Shield ($24/mo Founding) for unlimited API checks.",
                )

    return audit_market_resolution(
        target_market,
        sibling_markets=sibling_markets,
        use_llm=req.use_llm,
        store=store,
    )


@app.get("/api/v1/disputes")
def get_dispute_archive() -> dict[str, Any]:
    if not DISPUTE_ARCHIVE_PATH.exists():
        return {"disputes": []}
    disputes = json.loads(DISPUTE_ARCHIVE_PATH.read_text(encoding="utf-8"))
    return {"disputes": disputes}


@app.get("/api/v1/live-traps")
def get_live_uma_traps(limit: int = 40, max_results: int = 10) -> dict[str, Any]:
    safe_limit = min(max(limit, 1), 60)
    safe_max = min(max(max_results, 1), 25)
    try:
        events = fetch_active_events_raw(limit=safe_limit)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    rank_map = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
    traps: list[dict[str, Any]] = []
    for evt in events:
        slug = str(evt.get("slug") or "").strip()
        if not slug:
            continue
        title = str(evt.get("title") or slug)
        vol24 = float(evt.get("volume24hr") or evt.get("volume") or 0.0)
        markets = parse_polymarket_payload([evt])
        if not markets:
            continue
        audit = audit_market_resolution(
            markets[0],
            sibling_markets=markets[1:],
            use_llm=False,
            store=None,
        )
        if audit.resolution_risk in ("HIGH", "MEDIUM") and audit.quoted_evidence:
            traps.append(
                {
                    "slug": slug,
                    "title": title,
                    "polymarket_url": f"https://polymarket.com/event/{slug}",
                    "volume_24hr": round(vol24, 2),
                    "num_markets": len(markets),
                    "resolution_risk": audit.resolution_risk,
                    "risk_score": audit.risk_score,
                    "plain_english_summary": audit.plain_english_summary,
                    "quoted_evidence": [q.model_dump() for q in audit.quoted_evidence],
                }
            )

    traps.sort(
        key=lambda item: (rank_map.get(item["resolution_risk"], 0), item["risk_score"], item["volume_24hr"]),
        reverse=True,
    )
    return {
        "events_scanned": len(events),
        "traps_found": len(traps),
        "traps": traps[:safe_max],
    }


@app.get("/api/v1/fill-logs")
def get_fill_survival_logs(limit: int = 25) -> dict[str, Any]:
    return fill_logger.get_public_summary(limit=limit)


@app.get("/api/v1/seats")
def get_seat_availability() -> dict[str, int]:
    return billing.get_seat_status()


@app.post("/api/v1/waitlist")
def join_waitlist(req: WaitlistRequest) -> dict[str, Any]:
    if "@" not in req.email:
        raise HTTPException(status_code=400, detail="Valid email is required.")
    return store.add_waitlist(req.email, tier=req.tier)


@app.get("/api/v1/opportunities")
def get_quant_opportunities(
    source: Literal["snapshot", "live"] = "snapshot",
    snapshot_name: str = "demo_combinatorial_snapshot.json",
    execution_mode: Literal["maker", "taker"] = "taker",
    budget_usdc: float = 250.0,
    min_roi_pct: float = 0.5,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    if not authorization:
        raise HTTPException(status_code=401, detail="Bearer API key required.")
    sub = _resolve_subscriber_from_auth(authorization)
    if sub is None:
        raise HTTPException(status_code=401, detail="Invalid or inactive API key.")
    if sub.get("tier") != "quant":
        raise HTTPException(status_code=403, detail="Quant tier required for executable CLOB sizing feed.")

    scan = run_scan(
        ScanRequest(
            source=source,
            snapshot_name=snapshot_name,
            execution_mode=execution_mode,
            use_llm=False,
            budget_usdc=budget_usdc,
            min_roi_pct=min_roi_pct,
        )
    )
    safe_opps = [
        o.model_dump()
        for o in scan.opportunities
        if o.guaranteed_profit > 0 and not o.blocked_from_auto_exec
    ]
    return {"count": len(safe_opps), "opportunities": safe_opps}


@app.post("/api/billing/checkout")
def create_billing_checkout(req: CheckoutRequest) -> dict[str, Any]:
    if "@" not in req.email:
        raise HTTPException(status_code=400, detail="Valid email is required.")
    try:
        return billing.create_checkout_session(
            email=req.email,
            tier=req.tier,
            founding=req.founding,
            success_url=req.success_url,
            cancel_url=req.cancel_url,
        )
    except QuantCohortFullError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/billing/portal")
def create_billing_portal(req: PortalRequest) -> dict[str, Any]:
    sub = store.get_subscriber_by_email(req.email)
    if not sub or not sub.get("stripe_customer_id"):
        raise HTTPException(status_code=404, detail="No Stripe customer found for that email.")
    return billing.create_portal_session(customer_id=sub["stripe_customer_id"], return_url=req.return_url)


@app.post("/api/billing/claim-key")
def claim_checkout_api_key(req: ClaimKeyRequest) -> dict[str, Any]:
    try:
        return billing.claim_checkout_key(req.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CheckoutNotPaidError as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    except CheckoutAlreadyClaimedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/internal/cron/fill-survival")
def run_fill_survival_cron(
    req: CronFillSurvivalRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    expected = (os.environ.get("POLYEDGE_CRON_SECRET") or os.environ.get("CRON_SECRET") or "").strip()
    if not expected:
        raise HTTPException(status_code=500, detail="POLYEDGE_CRON_SECRET not configured.")
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized cron request.")

    if req.phase == "recheck":
        rechecked: list[dict[str, Any] | None] = []
        for item in req.targets:
            sid = str(item.get("snapshot_id") or "").strip()
            toks = [str(t).strip() for t in (item.get("tokens") or []) if str(t).strip()]
            if not sid or not toks:
                continue
            depth = fetch_token_ask_depth_usdc(toks)
            try:
                updated = fill_logger.record_recheck(sid, req.elapsed_seconds, depth)
                rechecked.append(updated)
            except KeyError:
                continue
        return {"logged": len(rechecked), "snapshots": rechecked}

    try:
        try:
            live_markets = fetch_live_markets(limit=req.limit, max_books=12)
        except TypeError:
            live_markets = fetch_live_markets(limit=req.limit)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    market_by_id = {m.id: m for m in live_markets}
    scan = run_scan(
        ScanRequest(
            source="upload",
            payload={"markets": [m.model_dump() for m in live_markets]},
            execution_mode="taker",
            use_llm=False,
            budget_usdc=req.budget_usdc,
            min_roi_pct=0.1,
        )
    )

    targets: list[tuple[ArbitrageOpportunity, str, list[str]]] = []
    for opp in scan.opportunities:
        if opp.guaranteed_profit > 0 and not opp.blocked_from_auto_exec and opp.legs:
            tokens: list[str] = []
            cat = "negrisk"
            for leg in opp.legs:
                mkt = market_by_id.get(leg.market_id)
                if mkt:
                    cat = mkt.category or cat
                    if len(mkt.clob_token_ids) >= 2:
                        tokens.append(mkt.clob_token_ids[0 if leg.side == "BUY_YES" else 1])
            if tokens:
                targets.append((opp, cat, tokens))
        if len(targets) >= 3:
            break

    # Fallback when live markets are within the arb-free polytope: monitor real live CLOB liquidity
    if not targets:
        candidates: list[tuple[float, Market]] = []
        for m in live_markets:
            if not m.clob_token_ids:
                continue
            depth = sum(lvl.price * lvl.size for lvl in m.yes_book.asks)
            if depth > 0:
                candidates.append((depth, m))
        candidates.sort(key=lambda item: item[0], reverse=True)
        for depth, m in candidates[:2]:
            mon_opp = ArbitrageOpportunity(
                id=f"live-clob-{m.id[:16]}",
                cluster_id=m.event_id or m.id,
                arb_type="NONE",
                title=m.question[:120],
                execution_mode="taker",
                market_ids=[m.id],
                constraint_ids=[],
                legs=[],
                total_cost=round(depth, 2),
                total_fees=0.0,
                guaranteed_min_payout=0.0,
                guaranteed_profit=0.0,
                guaranteed_roi_pct=0.0,
                kl_divergence_to_polytope=0.0,
                fair_marginals={m.id: m.yes_mid},
                market_mids={m.id: m.yes_mid},
                resolution_risk="LOW",
                risk_notes="Live CLOB ask-depth liquidity monitor (arb-free check).",
                blocked_from_auto_exec=False,
                verification=WorldStateVerification(
                    method="exact_enumeration",
                    num_markets=1,
                    worst_case_payout=0.0,
                    best_case_payout=0.0,
                    guaranteed_profit=0.0,
                ),
            )
            targets.append((mon_opp, m.category or "general", [m.clob_token_ids[0]]))

    recorded: list[tuple[str, list[str]]] = []
    for opp, cat, tokens in targets:
        sid = fill_logger.log_t0(opp, category=cat)
        recorded.append((sid, tokens))

    if req.phase == "t0":
        snapshots = [store.get_fill_snapshot(sid) for sid, _ in recorded]
        return {
            "logged": len(snapshots),
            "targets": [{"snapshot_id": sid, "tokens": tokens} for sid, tokens in recorded],
            "snapshots": snapshots,
        }

    if recorded and req.wait_15s:
        time.sleep(15)
        for sid, tokens in recorded:
            d15 = fetch_token_ask_depth_usdc(tokens)
            fill_logger.record_recheck(sid, 15, d15)

    if recorded and req.wait_30s:
        time.sleep(15)
        for sid, tokens in recorded:
            d30 = fetch_token_ask_depth_usdc(tokens)
            fill_logger.record_recheck(sid, 30, d30)

    snapshots = [store.get_fill_snapshot(sid) for sid, _ in recorded]
    return {"logged": len(snapshots), "snapshots": snapshots}


@app.post("/api/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    stripe_signature: str = Header(default="", alias="Stripe-Signature"),
) -> dict[str, Any]:
    payload = await request.body()
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=500, detail="STRIPE_WEBHOOK_SECRET not configured.")
    if not verify_stripe_signature(payload, stripe_signature, secret):
        raise HTTPException(status_code=400, detail="Invalid Stripe signature.")
    try:
        event = json.loads(payload.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON payload.") from exc
    return billing.handle_webhook_event(event)


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "index.html"))
