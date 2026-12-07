from pathlib import Path
from backend.fill_survival import FillSurvivalLogger
from backend.models import ArbitrageOpportunity, WorldStateVerification
from backend.storage import PolyEdgeStore


def _make_opp(cid: str, profit: float, budget: float) -> ArbitrageOpportunity:
    return ArbitrageOpportunity(
        id=f"opp-{cid}",
        cluster_id=cid,
        arb_type="REBALANCING_PARTITION",
        title=f"Cluster {cid}",
        market_ids=["m1", "m2"],
        constraint_ids=["c1"],
        legs=[],
        execution_mode="taker",
        total_cost=budget,
        total_fees=0.0,
        guaranteed_min_payout=budget + profit,
        guaranteed_profit=profit,
        guaranteed_roi_pct=round((profit / budget) * 100.0, 2),
        resolution_risk="LOW",
        risk_notes="Aligned",
        kl_divergence_to_polytope=0.05,
        fair_marginals={"m1": 0.5, "m2": 0.5},
        market_mids={"m1": 0.48, "m2": 0.48},
        blocked_from_auto_exec=False,
        verification=WorldStateVerification(
            method="exact_enumeration",
            num_markets=2,
            worst_case_payout=budget + profit,
            best_case_payout=budget + profit,
            guaranteed_profit=profit,
        ),
    )


def test_fill_survival_classification_and_summary(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    logger = FillSurvivalLogger(store)

    # Case 1: Survives 30s (>= 50% of t0 and >= $50)
    s1 = logger.log_t0(_make_opp("c1", profit=25.0, budget=500.0))
    logger.record_recheck(s1, elapsed_seconds=15, fillable_usdc=420.0)
    rec1 = logger.record_recheck(s1, elapsed_seconds=30, fillable_usdc=310.0)
    assert rec1["status"] == "SURVIVED_30S"

    # Case 2: Survives 15s, drains by 30s
    s2 = logger.log_t0(_make_opp("c2", profit=18.0, budget=400.0))
    logger.record_recheck(s2, elapsed_seconds=15, fillable_usdc=260.0)
    rec2 = logger.record_recheck(s2, elapsed_seconds=30, fillable_usdc=20.0)
    assert rec2["status"] == "SURVIVED_15S"

    # Case 3: Immediately filled out before 15s
    s3 = logger.log_t0(_make_opp("c3", profit=12.0, budget=300.0))
    logger.record_recheck(s3, elapsed_seconds=15, fillable_usdc=0.0)
    rec3 = logger.record_recheck(s3, elapsed_seconds=30, fillable_usdc=0.0)
    assert rec3["status"] == "FILLED_OUT"

    summary = logger.get_public_summary(limit=10)
    assert summary["total_logged"] == 3
    assert summary["survived_15s_pct"] == 66.7
    assert summary["survived_30s_pct"] == 33.3
    assert len(summary["recent"]) == 3
    assert all("cluster_label" in row for row in summary["recent"])
