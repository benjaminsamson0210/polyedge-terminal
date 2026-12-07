from __future__ import annotations

from typing import Any, Callable
import httpx
from pydantic import BaseModel, Field


class LocalExecutionConfig(BaseModel):
    api_base_url: str = "http://127.0.0.1:8010"
    polyedge_api_key: str
    max_usd_per_cluster: float = Field(default=250.0, gt=0.0)
    min_net_roi_pct: float = Field(default=1.0, ge=0.0)
    dry_run: bool = True


class PlannedOrderLeg(BaseModel):
    market_id: str
    side: str
    shares: float
    limit_price: float
    est_cost_usdc: float
    order_type: str = "FOK"


class ExecutionPlan(BaseModel):
    opportunity_id: str
    cluster_id: str
    title: str
    approved: bool
    reason: str
    scale_factor: float = 1.0
    total_est_cost_usdc: float = 0.0
    legs: list[PlannedOrderLeg] = Field(default_factory=list)


class ExecutionResult(BaseModel):
    opportunity_id: str
    mode: str
    orders_count: int
    submissions: list[dict[str, Any]] = Field(default_factory=list)


def fetch_opportunities(
    cfg: LocalExecutionConfig,
    *,
    source: str = "live",
    execution_mode: str = "taker",
) -> list[dict[str, Any]]:
    url = f"{cfg.api_base_url.rstrip('/')}/api/v1/opportunities"
    params = {
        "source": source,
        "execution_mode": execution_mode,
        "budget_usdc": cfg.max_usd_per_cluster,
        "min_roi_pct": cfg.min_net_roi_pct,
    }
    headers = {"Authorization": f"Bearer {cfg.polyedge_api_key}"}
    with httpx.Client(timeout=12.0) as client:
        resp = client.get(url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json().get("opportunities", [])


def evaluate_opportunity(opp: dict[str, Any], cfg: LocalExecutionConfig) -> ExecutionPlan:
    opp_id = str(opp.get("id", "unknown"))
    cluster_id = str(opp.get("cluster_id", "unknown"))
    title = str(opp.get("title", "Untitled Cluster"))
    risk = str(opp.get("resolution_risk", "HIGH")).upper()
    blocked = bool(opp.get("blocked_from_auto_exec", False))

    if risk == "HIGH" or blocked:
        return ExecutionPlan(
            opportunity_id=opp_id,
            cluster_id=cluster_id,
            title=title,
            approved=False,
            reason=f"Blocked: resolution_risk={risk} or blocked_from_auto_exec={blocked}.",
        )

    roi_pct = float(opp.get("guaranteed_roi_pct", opp.get("roi_pct", 0.0)))
    profit = float(opp.get("guaranteed_profit", 0.0))
    total_cost = float(opp.get("total_cost", 0.0))
    if profit <= 0.0 or total_cost <= 0.0:
        return ExecutionPlan(
            opportunity_id=opp_id,
            cluster_id=cluster_id,
            title=title,
            approved=False,
            reason="Rejected: non-positive guaranteed profit or zero cost.",
        )

    if roi_pct < cfg.min_net_roi_pct:
        return ExecutionPlan(
            opportunity_id=opp_id,
            cluster_id=cluster_id,
            title=title,
            approved=False,
            reason=f"Rejected: ROI {roi_pct:.2f}% below min_net_roi_pct {cfg.min_net_roi_pct:.2f}%.",
        )

    scale = min(1.0, cfg.max_usd_per_cluster / total_cost)
    planned_legs: list[PlannedOrderLeg] = []
    for leg in opp.get("legs", []):
        raw_shares = float(leg.get("shares", 0.0))
        scaled_shares = round(raw_shares * scale, 4)
        vwap = float(leg.get("vwap_price", 0.5))
        est_cost = round(float(leg.get("total_cost", scaled_shares * vwap)) * scale, 4)
        planned_legs.append(
            PlannedOrderLeg(
                market_id=str(leg.get("market_id", "")),
                side=str(leg.get("side", "BUY_YES")),
                shares=scaled_shares,
                limit_price=min(0.99, round(vwap + 0.005, 4)),
                est_cost_usdc=est_cost,
            )
        )

    return ExecutionPlan(
        opportunity_id=opp_id,
        cluster_id=cluster_id,
        title=title,
        approved=True,
        reason="Approved within local risk & budget limits.",
        scale_factor=round(scale, 6),
        total_est_cost_usdc=round(total_cost * scale, 4),
        legs=planned_legs,
    )


def execute_plan(
    plan: ExecutionPlan,
    *,
    dry_run: bool = True,
    submit_fn: Callable[[PlannedOrderLeg], dict[str, Any]] | None = None,
) -> ExecutionResult:
    if not plan.approved:
        return ExecutionResult(
            opportunity_id=plan.opportunity_id,
            mode="rejected",
            orders_count=0,
            submissions=[],
        )

    if dry_run:
        return ExecutionResult(
            opportunity_id=plan.opportunity_id,
            mode="dry_run",
            orders_count=len(plan.legs),
            submissions=[{"leg": leg.model_dump(), "status": "simulated_fok"} for leg in plan.legs],
        )

    if submit_fn is None:
        raise ValueError("Live execution requires a local submit_fn (e.g., py-clob-client signer).")

    subs = [submit_fn(leg) for leg in plan.legs]
    return ExecutionResult(
        opportunity_id=plan.opportunity_id,
        mode="live",
        orders_count=len(subs),
        submissions=subs,
    )
