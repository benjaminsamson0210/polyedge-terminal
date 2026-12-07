import itertools
import numpy as np
import pytest

from backend.models import LogicalConstraint, Market, OrderBook, OrderLevel
from backend.polytope_solver import (
    build_linear_constraints_matrix,
    project_bregman_kl,
    solve_cluster_arbitrage,
)


def _mk_market(mid: str, p_yes: float, p_no: float | None = None, cat: str = "geopolitics", size: float = 200.0) -> Market:
    p_no_val = (1.0 - p_yes) if p_no is None else p_no
    return Market(
        id=mid,
        question=f"Question {mid}",
        category=cat,
        outcome_prices=[p_yes, p_no_val],
        yes_book=OrderBook(
            bids=[OrderLevel(price=max(0.01, p_yes - 0.005), size=size)],
            asks=[OrderLevel(price=p_yes, size=size)],
        ),
        no_book=OrderBook(
            bids=[OrderLevel(price=max(0.01, p_no_val - 0.005), size=size)],
            asks=[OrderLevel(price=p_no_val, size=size)],
        ),
    )


def test_negrisk_partition_arb_and_exhaustive_verification():
    # 4-outcome partition with asks summing to 0.92 -> 8% risk-free arb
    markets = [
        _mk_market("m1", 0.30, 0.72),
        _mk_market("m2", 0.25, 0.77),
        _mk_market("m3", 0.22, 0.80),
        _mk_market("m4", 0.15, 0.87),
    ]
    c = LogicalConstraint(
        id="c-part",
        constraint_type="EXHAUSTIVE_PARTITION",
        market_ids=["m1", "m2", "m3", "m4"],
    )
    opp = solve_cluster_arbitrage("cl-part", markets, [c], execution_mode="taker", budget_usdc=92.0)
    assert opp.arb_type == "REBALANCING_PARTITION"
    assert opp.guaranteed_profit == pytest.approx(8.0, abs=0.05)
    assert opp.guaranteed_min_payout == pytest.approx(100.0, abs=0.05)
    assert opp.verification.feasible_states_count == 4
    assert opp.kl_divergence_to_polytope > 0.001
    assert sum(opp.fair_marginals.values()) == pytest.approx(1.0, abs=1e-3)


def test_fee_killed_micro_arb_in_taker_mode():
    # Sum of YES asks = 0.992 in 5%-fee elections category:
    # Fee per 4-leg bundle at ~0.25 each: ~ 4 * 0.05 * 0.25 * 0.75 = 0.0375 > 0.008 edge -> killed in taker, alive in maker!
    markets = [
        _mk_market("e1", 0.25, 0.76, cat="elections"),
        _mk_market("e2", 0.25, 0.76, cat="elections"),
        _mk_market("e3", 0.25, 0.76, cat="elections"),
        _mk_market("e4", 0.242, 0.768, cat="elections"),
    ]
    c = LogicalConstraint(
        id="c-elec",
        constraint_type="EXHAUSTIVE_PARTITION",
        market_ids=["e1", "e2", "e3", "e4"],
    )
    taker_opp = solve_cluster_arbitrage("cl-elec", markets, [c], execution_mode="taker", budget_usdc=100.0)
    assert taker_opp.guaranteed_profit == 0.0
    assert taker_opp.arb_type == "NONE"

    # In maker mode (0% fee, passive bids at ~0.245/0.237), edge survives
    maker_opp = solve_cluster_arbitrage("cl-elec", markets, [c], execution_mode="maker", budget_usdc=100.0)
    assert maker_opp.guaranteed_profit > 0.0


def test_implication_arb_satisfies_all_valid_world_states():
    # A implies B (z_A <= z_B). Suppose B_YES=0.40, A_YES=0.55 (A_NO=0.45).
    # Buying 1 YES(B) + 1 NO(A) costs 0.40 + 0.45 = 0.85, pays >= 1.00 across (0,0), (0,1), (1,1).
    m_a = _mk_market("mA", 0.55, 0.45, cat="geopolitics")
    m_b = _mk_market("mB", 0.40, 0.60, cat="geopolitics")
    c = LogicalConstraint(id="c-imp", constraint_type="IMPLIES", market_ids=["mA", "mB"])
    opp = solve_cluster_arbitrage("cl-imp", [m_a, m_b], [c], execution_mode="taker", budget_usdc=85.0)
    assert opp.guaranteed_profit == pytest.approx(15.0, abs=0.05)
    assert opp.verification.feasible_states_count == 3
    # Every valid state has net_pnl >= 14.9
    assert all(row["net_pnl"] >= 14.9 for row in opp.verification.state_table)


def test_efficient_market_has_zero_arb_and_near_zero_kl():
    markets = [
        _mk_market("f1", 0.60, 0.41, cat="economics"),
        _mk_market("f2", 0.30, 0.71, cat="economics"),
        _mk_market("f3", 0.10, 0.91, cat="economics"),
    ]
    c = LogicalConstraint(id="c-fed", constraint_type="EXHAUSTIVE_PARTITION", market_ids=["f1", "f2", "f3"])
    opp = solve_cluster_arbitrage("cl-fed", markets, [c], execution_mode="taker", budget_usdc=250.0)
    assert opp.guaranteed_profit == 0.0
    assert opp.arb_type == "NONE"
    assert opp.kl_divergence_to_polytope < 1e-3


def test_large_cluster_n18_cutting_plane_and_bregman_scalability():
    # 18 markets (2^18 = 262,144 states) with 17 monotonicity constraints + one mispriced pair
    # Must solve cleanly without 2^n enumeration using Cutting-Plane MILP + Frank-Wolfe KL.
    n = 18
    markets = []
    constraints = []
    for i in range(n):
        # Monotonically decreasing probability except index 5 > index 4 inversion!
        p = max(0.05, 0.85 - i * 0.04)
        if i == 5:
            p = 0.78  # violates z_5 <= z_4 (since p_4 = 0.69)
        markets.append(_mk_market(f"k{i}", round(p, 3), round(1.0 - p, 3), cat="geopolitics", size=100.0))

    for i in range(n - 1):
        constraints.append(
            LogicalConstraint(
                id=f"c-chain-{i}",
                constraint_type="IMPLIES",
                market_ids=[f"k{i+1}", f"k{i}"],
            )
        )

    opp = solve_cluster_arbitrage("cl-n18", markets, constraints, execution_mode="taker", budget_usdc=200.0)
    assert opp.verification.method == "cutting_plane_milp"
    assert opp.guaranteed_profit > 5.0
    # Verify worst-case payout holds over a sample of valid monotone states (19 valid states in a chain of 18)
    for k_ones in range(n + 1):
        z = np.array([1 if idx < k_ones else 0 for idx in range(n)], dtype=float)
        payout = 0.0
        m_map = {m.id: idx for idx, m in enumerate(markets)}
        for leg in opp.legs:
            zi = z[m_map[leg.market_id]]
            payout += leg.shares * (zi if leg.side == "BUY_YES" else (1.0 - zi))
        assert payout >= opp.guaranteed_min_payout - 1e-3

    A, b = build_linear_constraints_matrix([m.id for m in markets], constraints)
    fair, kl = project_bregman_kl([m.id for m in markets], np.array([m.yes_mid for m in markets]), A, b)
    # Fair marginals must respect chain monotonicity z_{i+1} <= z_i => mu_{i+1} <= mu_i
    for i in range(n - 1):
        assert fair[f"k{i+1}"] <= fair[f"k{i}"] + 1e-3
    assert kl > 0.0
