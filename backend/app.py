from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.billing import BillingService, QuantCohortFullError, verify_stripe_signature
from backend.constraint_extractor import extract_all_constraints, group_markets_into_clusters
from backend.fill_survival import FillSurvivalLogger
from backend.models import (
    ExecutePaperRequest,
    Market,
    PaperPortfolio,
    PaperPosition,
    ResetPaperRequest,
    ScanRequest,
    ScanResponse,
    ScanSummary,
    SettlePaperRequest,
)
from backend.paper_trader import PaperTrader
from backend.polymarket_client import (
    fetch_event_by_slug,
    fetch_live_markets,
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
    success_url: str = "http://127.0.0.1:8010/?checkout=success"
    cancel_url: str = "http://127.0.0.1:8010/?checkout=canceled"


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
