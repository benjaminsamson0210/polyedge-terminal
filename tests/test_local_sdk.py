import sys
from pathlib import Path

SDK_ROOT = Path(__file__).resolve().parent.parent / "polyedge_local_sdk"
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from polyedge_sdk.executor import (  # noqa: E402
    LocalExecutionConfig,
    evaluate_opportunity,
    execute_plan,
)


def _sample_opp(risk="LOW", blocked=False, cost=400.0, profit=20.0):
    return {
        "id": "opp-1",
        "cluster_id": "cluster-1",
        "title": "Test NegRisk Cluster",
        "resolution_risk": risk,
        "blocked_from_auto_exec": blocked,
        "total_cost": cost,
        "guaranteed_profit": profit,
        "guaranteed_roi_pct": round((profit / cost) * 100.0, 2),
        "legs": [
            {"market_id": "m1", "side": "BUY_YES", "shares": 200.0, "vwap_price": 0.48, "total_cost": 96.0},
            {"market_id": "m2", "side": "BUY_YES", "shares": 200.0, "vwap_price": 0.47, "total_cost": 94.0},
        ],
    }


def test_high_risk_trap_is_hard_blocked():
    cfg = LocalExecutionConfig(
        api_base_url="http://127.0.0.1:8010",
        polyedge_api_key="pe_live_test",
        max_usd_per_cluster=250.0,
        min_net_roi_pct=1.0,
        dry_run=True,
    )
    plan = evaluate_opportunity(_sample_opp(risk="HIGH", blocked=True), cfg)
    assert plan.approved is False
    assert "HIGH" in plan.reason


def test_budget_scaling_roi_filter_and_dry_run_safety():
    cfg = LocalExecutionConfig(
        api_base_url="http://127.0.0.1:8010",
        polyedge_api_key="pe_live_test",
        max_usd_per_cluster=200.0,
        min_net_roi_pct=2.0,
        dry_run=True,
    )

    # Low ROI rejected
    thin = evaluate_opportunity(_sample_opp(cost=500.0, profit=2.0), cfg)
    assert thin.approved is False
    assert "ROI" in thin.reason

    # Exceeds max_usd_per_cluster -> scaled down proportionally (400 -> 200 = 0.5x)
    plan = evaluate_opportunity(_sample_opp(cost=400.0, profit=20.0), cfg)
    assert plan.approved is True
    assert plan.scale_factor == 0.5
    assert plan.legs[0].shares == 100.0

    called = {"count": 0}

    def fake_submit(order):
        called["count"] += 1
        return {"status": "submitted"}

    res = execute_plan(plan, dry_run=True, submit_fn=fake_submit)
    assert res.mode == "dry_run"
    assert called["count"] == 0
