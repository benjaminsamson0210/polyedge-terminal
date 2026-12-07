from __future__ import annotations

import itertools
from typing import Any
import cvxpy as cp
import numpy as np
from scipy.optimize import Bounds, LinearConstraint, linprog, milp

from backend.fees import effective_unit_cost, get_executable_levels, get_taker_rate
from backend.models import (
    ArbitrageOpportunity,
    ExecutionMode,
    LogicalConstraint,
    Market,
    OrderLevel,
    RiskLevel,
    TradeLeg,
    WorldStateVerification,
)


RISK_ORDER: dict[RiskLevel, int] = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}


def build_linear_constraints_matrix(
    market_ids: list[str],
    constraints: list[LogicalConstraint],
) -> tuple[np.ndarray, np.ndarray]:
    """Convert LogicalConstraint objects into A * z <= b over binary z in {0,1}^n."""
    idx_map = {mid: i for i, mid in enumerate(market_ids)}
    n = len(market_ids)
    rows: list[np.ndarray] = []
    rhs_list: list[float] = []

    def add_row(coeffs: dict[int, float], ub: float) -> None:
        row = np.zeros(n, dtype=float)
        for idx, val in coeffs.items():
            row[idx] += val
        rows.append(row)
        rhs_list.append(float(ub))

    for c in constraints:
        if not all(m in idx_map for m in c.market_ids):
            continue
        m_idxs = [idx_map[m] for m in c.market_ids]
        ctype = c.constraint_type

        if ctype == "IMPLIES" and len(m_idxs) == 2:
            # z_a <= z_b  <=>  z_a - z_b <= 0
            a, b = m_idxs
            add_row({a: 1.0, b: -1.0}, 0.0)
        elif ctype == "EQUIVALENT" and len(m_idxs) == 2:
            a, b = m_idxs
            add_row({a: 1.0, b: -1.0}, 0.0)
            add_row({a: -1.0, b: 1.0}, 0.0)
        elif ctype == "MUTUALLY_EXCLUSIVE" and len(m_idxs) >= 2:
            # sum z_i <= 1
            add_row({i: 1.0 for i in m_idxs}, 1.0)
        elif ctype == "EXHAUSTIVE_PARTITION" and len(m_idxs) >= 2:
            # sum z_i == 1
            add_row({i: 1.0 for i in m_idxs}, 1.0)
            add_row({i: -1.0 for i in m_idxs}, -1.0)
        elif ctype == "AT_MOST_K" and c.k is not None:
            add_row({i: 1.0 for i in m_idxs}, float(c.k))
        elif ctype == "AT_LEAST_K" and c.k is not None:
            add_row({i: -1.0 for i in m_idxs}, float(-c.k))
        elif ctype == "CUSTOM_LINEAR" and c.coefficients is not None and c.rhs is not None:
            mapped = {idx_map[m]: float(v) for m, v in c.coefficients.items() if m in idx_map}
            if mapped:
                add_row(mapped, float(c.rhs))

    if not rows:
        return np.zeros((0, n), dtype=float), np.zeros((0,), dtype=float)
    return np.vstack(rows), np.array(rhs_list, dtype=float)


def _milp_solve_vertex(
    c_obj: np.ndarray,
    A: np.ndarray,
    b: np.ndarray,
) -> np.ndarray | None:
    """Solve min c_obj^T z s.t. A z <= b, z in {0, 1}^n via HiGHS MILP."""
    n = len(c_obj)
    integrality = np.ones(n, dtype=int)
    bounds = Bounds(lb=np.zeros(n), ub=np.ones(n))
    constraints = (
        (LinearConstraint(A, lb=-np.inf * np.ones(len(b)), ub=b),)
        if A.shape[0] > 0
        else ()
    )
    res = milp(c=c_obj, integrality=integrality, bounds=bounds, constraints=constraints)
    if not res.success or res.x is None:
        return None
    return np.round(res.x).astype(int)


def enumerate_feasible_states(
    n: int,
    A: np.ndarray,
    b: np.ndarray,
) -> list[np.ndarray]:
    """Enumerate all feasible binary states z in {0,1}^n when n <= 10."""
    states: list[np.ndarray] = []
    for bits in itertools.product((0, 1), repeat=n):
        z = np.array(bits, dtype=float)
        if A.shape[0] == 0 or np.all(A @ z <= b + 1e-8):
            states.append(z.astype(int))
    return states


def project_bregman_kl(
    market_ids: list[str],
    market_mids: np.ndarray,
    A: np.ndarray,
    b: np.ndarray,
    max_fw_iters: int = 35,
) -> tuple[dict[str, float], float]:
    """Frank-Wolfe + CVXPY binary KL-Bregman projection onto the marginal polytope.

    Minimizes sum_i D_KL_binary(mu_i || p_hat_i) over mu in conv(Z) where Z = {z in {0,1}^n : A z <= b}.
    """
    n = len(market_ids)
    p_hat = np.clip(np.asarray(market_mids, dtype=float), 1e-5, 1.0 - 1e-5)

    # Seed initial vertex set Z_k with diverse feasible vertices
    vertices: list[np.ndarray] = []
    seen: set[tuple[int, ...]] = set()

    def add_vertex(z: np.ndarray | None) -> bool:
        if z is None:
            return False
        key = tuple(int(v) for v in z)
        if key not in seen:
            seen.add(key)
            vertices.append(z.astype(float))
            return True
        return False

    # Seed using objective aligning with p_hat and anti-aligned directions + unit probes
    add_vertex(_milp_solve_vertex(-np.log(p_hat / (1.0 - p_hat)), A, b))
    add_vertex(_milp_solve_vertex(np.ones(n), A, b))
    add_vertex(_milp_solve_vertex(-np.ones(n), A, b))
    for i in range(n):
        e = np.zeros(n)
        e[i] = -1.0
        add_vertex(_milp_solve_vertex(e, A, b))
        e[i] = 1.0
        add_vertex(_milp_solve_vertex(e, A, b))

    if not vertices:
        # Infeasible constraint set fallback
        return {mid: float(p_hat[i]) for i, mid in enumerate(market_ids)}, 0.0

    # Initialize mu at centroid of seed vertices
    mu_curr = np.mean(np.vstack(vertices), axis=0)
    mu_curr = np.clip(mu_curr, 1e-5, 1.0 - 1e-5)

    log_odds_p = np.log(p_hat / (1.0 - p_hat))

    for _ in range(max_fw_iters):
        # Gradient of binary KL(mu || p_hat) w.r.t. mu_i is ln(mu_i/(1-mu_i)) - ln(p_hat_i/(1-p_hat_i))
        mu_clipped = np.clip(mu_curr, 1e-6, 1.0 - 1e-6)
        grad = np.log(mu_clipped / (1.0 - mu_clipped)) - log_odds_p

        z_new = _milp_solve_vertex(grad, A, b)
        added = add_vertex(z_new)

        # Solve exact convex KL projection over convex hull of discovered vertices V_mat^T lam = mu
        V_mat = np.vstack(vertices)  # shape (K, n)
        K = V_mat.shape[0]
        lam = cp.Variable(K, nonneg=True)
        mu = V_mat.T @ lam

        # DCP-compliant binary KL sum
        # D_KL(mu || p) = sum[-entr(mu) - entr(1-mu) - mu*ln(p) - (1-mu)*ln(1-p)]
        ln_p = np.log(p_hat)
        ln_1mp = np.log(1.0 - p_hat)
        kl_expr = cp.sum(
            -cp.entr(mu)
            - cp.entr(1.0 - mu)
            - cp.multiply(mu, ln_p)
            - cp.multiply(1.0 - mu, ln_1mp)
        )
        prob = cp.Problem(cp.Minimize(kl_expr), [cp.sum(lam) == 1.0])
        try:
            prob.solve(solver=cp.CLARABEL, verbose=False)
        except Exception:
            prob.solve(verbose=False)

        if mu.value is None:
            break
        mu_next = np.clip(np.asarray(mu.value, dtype=float), 0.0, 1.0)
        gap = float(np.dot(grad, mu_next - z_new)) if z_new is not None else 0.0
        mu_curr = mu_next
        if not added and abs(gap) < 1e-5:
            break

    mu_eval = np.clip(mu_curr, 1e-9, 1.0 - 1e-9)
    kl_val = float(
        np.sum(
            mu_eval * np.log(mu_eval / p_hat)
            + (1.0 - mu_eval) * np.log((1.0 - mu_eval) / (1.0 - p_hat))
        )
    )
    kl_val = max(0.0, kl_val)
    fair_dict = {mid: round(float(mu_curr[i]), 6) for i, mid in enumerate(market_ids)}
    return fair_dict, round(kl_val, 6)


def solve_cluster_arbitrage(
    cluster_id: str,
    markets: list[Market],
    constraints: list[LogicalConstraint],
    execution_mode: ExecutionMode = "maker",
    budget_usdc: float = 250.0,
    min_roi_pct: float = 0.1,
) -> ArbitrageOpportunity:
    """Solve exact multi-level CLOB arbitrage via Cutting-Plane LP + HiGHS MILP Separation Oracle."""
    market_ids = [m.id for m in markets]
    n = len(markets)
    A, b = build_linear_constraints_matrix(market_ids, constraints)

    # Build variable indexing for every CLOB level of YES and NO for each market
    # Decision vector x = [y_{0,0}, ..., y_{n-1, L}, w_{0,0}, ..., w_{n-1, L}, V]
    yes_vars: list[tuple[int, OrderLevel, float]] = []  # (market_idx, level, eff_unit_cost)
    no_vars: list[tuple[int, OrderLevel, float]] = []

    for i, m in enumerate(markets):
        for lvl in get_executable_levels(m.yes_book, execution_mode):
            eff_c = effective_unit_cost(lvl.price, m.category, execution_mode)
            yes_vars.append((i, lvl, eff_c))
        for lvl in get_executable_levels(m.no_book, execution_mode):
            eff_c = effective_unit_cost(lvl.price, m.category, execution_mode)
            no_vars.append((i, lvl, eff_c))

    n_yes = len(yes_vars)
    n_no = len(no_vars)
    n_shares = n_yes + n_no
    v_idx = n_shares

    # Compute fair marginals via Frank-Wolfe KL-Bregman Projection
    mids_arr = np.array([m.yes_mid for m in markets], dtype=float)
    fair_marginals, kl_div = project_bregman_kl(market_ids, mids_arr, A, b)
    market_mids = {m.id: round(float(m.yes_mid), 6) for m in markets}

    # Determine worst resolution risk from active constraints in this cluster
    cluster_constraints = [c for c in constraints if all(mid in market_ids for mid in c.market_ids)]
    worst_risk: RiskLevel = "LOW"
    risk_notes_list: list[str] = []
    for c in cluster_constraints:
        if RISK_ORDER[c.resolution_risk] > RISK_ORDER[worst_risk]:
            worst_risk = c.resolution_risk
        if c.risk_notes:
            risk_notes_list.append(c.risk_notes)

    # Also compute a structural risk baseline if resolution sources differ within non-NegRisk cluster
    sources = { (m.resolution_source or "").strip().lower() for m in markets if m.resolution_source }
    if len(sources) > 1 and worst_risk == "LOW":
        worst_risk = "MEDIUM"
        risk_notes_list.append("Multiple distinct resolution sources present across cluster markets.")

    # Seed cutting planes Z_k with valid binary vertices
    cut_vertices: list[np.ndarray] = []
    seen_z: set[tuple[int, ...]] = set()
    for probe in [np.zeros(n), np.ones(n), -np.ones(n)]:
        zv = _milp_solve_vertex(probe, A, b)
        if zv is not None and tuple(zv) not in seen_z:
            seen_z.add(tuple(zv))
            cut_vertices.append(zv)
    for i in range(n):
        for sgn in (1.0, -1.0):
            e = np.zeros(n)
            e[i] = sgn
            zv = _milp_solve_vertex(e, A, b)
            if zv is not None and tuple(zv) not in seen_z:
                seen_z.add(tuple(zv))
                cut_vertices.append(zv)

    if not cut_vertices or n_shares == 0:
        return _empty_opportunity(
            cluster_id, markets, cluster_constraints, execution_mode,
            kl_div, fair_marginals, market_mids, worst_risk,
            " | ".join(risk_notes_list) if risk_notes_list else "No feasible states or CLOB liquidity."
        )

    # Objective: minimize (sum eff_c * x) - V  <=> maximize V - sum eff_c * x
    c_lp = np.zeros(n_shares + 1, dtype=float)
    for idx, (_, _, eff_c) in enumerate(yes_vars):
        c_lp[idx] = eff_c
    for idx, (_, _, eff_c) in enumerate(no_vars):
        c_lp[n_yes + idx] = eff_c
    c_lp[v_idx] = -1.0

    bounds_lp = [(0.0, float(lvl.size)) for _, lvl, _ in yes_vars] + [
        (0.0, float(lvl.size)) for _, lvl, _ in no_vars
    ] + [(None, None)]

    # Budget constraint: sum eff_c * x <= budget_usdc
    budget_row = np.zeros(n_shares + 1, dtype=float)
    for idx, (_, _, eff_c) in enumerate(yes_vars):
        budget_row[idx] = eff_c
    for idx, (_, _, eff_c) in enumerate(no_vars):
        budget_row[n_yes + idx] = eff_c

    A_ub_rows: list[np.ndarray] = [budget_row]
    b_ub_vals: list[float] = [float(budget_usdc)]

    def add_state_cut(z: np.ndarray) -> None:
        # V <= sum_i (Y_i * z_i + W_i * (1 - z_i))
        # <=> -sum_i z_i * Y_i - sum_i (1 - z_i) * W_i + V <= 0
        row = np.zeros(n_shares + 1, dtype=float)
        for idx, (m_i, _, _) in enumerate(yes_vars):
            row[idx] = -float(z[m_i])
        for idx, (m_i, _, _) in enumerate(no_vars):
            row[n_yes + idx] = -float(1 - z[m_i])
        row[v_idx] = 1.0
        A_ub_rows.append(row)
        b_ub_vals.append(0.0)

    for zv in cut_vertices:
        add_state_cut(zv)

    # Cutting-plane loop
    iters = 0
    x_sol = np.zeros(n_shares + 1, dtype=float)
    worst_z = cut_vertices[0]
    worst_payout = 0.0

    for it in range(1, 61):
        iters = it
        res = linprog(
            c=c_lp,
            A_ub=np.vstack(A_ub_rows),
            b_ub=np.array(b_ub_vals, dtype=float),
            bounds=bounds_lp,
            method="highs",
        )
        if not res.success or res.x is None:
            break
        x_sol = res.x
        V_star = float(x_sol[v_idx])

        # Aggregate shares per market i: Y_i and W_i
        Y = np.zeros(n, dtype=float)
        W = np.zeros(n, dtype=float)
        for idx, (m_i, _, _) in enumerate(yes_vars):
            Y[m_i] += float(x_sol[idx])
        for idx, (m_i, _, _) in enumerate(no_vars):
            W[m_i] += float(x_sol[n_yes + idx])

        # Separation Oracle: min_{z in Z} sum_i ((Y_i - W_i) * z_i + W_i)
        oracle_obj = Y - W
        z_adv = _milp_solve_vertex(oracle_obj, A, b)
        if z_adv is None:
            break
        adv_payout = float(np.dot(Y, z_adv) + np.dot(W, 1 - z_adv))
        worst_z = z_adv
        worst_payout = adv_payout

        if adv_payout >= V_star - 1e-6:
            # Certified optimal across entire feasible polytope Z
            break

        if tuple(z_adv) not in seen_z:
            seen_z.add(tuple(z_adv))
            add_state_cut(z_adv)
        else:
            break

    # Compute exact legs, costs, fees, and payout verification
    Y_final = np.zeros(n, dtype=float)
    W_final = np.zeros(n, dtype=float)
    yes_raw = np.zeros(n, dtype=float)
    no_raw = np.zeros(n, dtype=float)
    yes_fee = np.zeros(n, dtype=float)
    no_fee = np.zeros(n, dtype=float)
    yes_lvls = np.zeros(n, dtype=int)
    no_lvls = np.zeros(n, dtype=int)

    for idx, (m_i, lvl, _) in enumerate(yes_vars):
        q = float(x_sol[idx])
        if q > 1e-6:
            Y_final[m_i] += q
            yes_raw[m_i] += q * lvl.price
            if execution_mode == "taker":
                yes_fee[m_i] += get_taker_rate(markets[m_i].category) * q * lvl.price * (1.0 - lvl.price)
            yes_lvls[m_i] += 1

    for idx, (m_i, lvl, _) in enumerate(no_vars):
        q = float(x_sol[n_yes + idx])
        if q > 1e-6:
            W_final[m_i] += q
            no_raw[m_i] += q * lvl.price
            if execution_mode == "taker":
                no_fee[m_i] += get_taker_rate(markets[m_i].category) * q * lvl.price * (1.0 - lvl.price)
            no_lvls[m_i] += 1

    legs: list[TradeLeg] = []
    for i, m in enumerate(markets):
        if Y_final[i] > 1e-5:
            q = Y_final[i]
            tc = yes_raw[i] + yes_fee[i]
            legs.append(
                TradeLeg(
                    market_id=m.id,
                    question=m.question,
                    side="BUY_YES",
                    shares=round(q, 4),
                    vwap_price=round(yes_raw[i] / q, 6),
                    fee_paid=round(yes_fee[i], 4),
                    total_cost=round(tc, 4),
                    fair_probability=fair_marginals.get(m.id),
                    market_mid=market_mids.get(m.id),
                    levels_used=int(yes_lvls[i]),
                )
            )
        if W_final[i] > 1e-5:
            q = W_final[i]
            tc = no_raw[i] + no_fee[i]
            legs.append(
                TradeLeg(
                    market_id=m.id,
                    question=m.question,
                    side="BUY_NO",
                    shares=round(q, 4),
                    vwap_price=round(no_raw[i] / q, 6),
                    fee_paid=round(no_fee[i], 4),
                    total_cost=round(tc, 4),
                    fair_probability=round(1.0 - fair_marginals[m.id], 6) if m.id in fair_marginals else None,
                    market_mid=round(1.0 - market_mids[m.id], 6) if m.id in market_mids else None,
                    levels_used=int(no_lvls[i]),
                )
            )

    total_cost = float(sum(l.total_cost for l in legs))
    total_fees = float(sum(l.fee_paid for l in legs))

    # Recompute exact worst-case & best-case payout via MILP
    z_min = _milp_solve_vertex(Y_final - W_final, A, b)
    z_max = _milp_solve_vertex(-(Y_final - W_final), A, b)
    worst_payout = float(np.dot(Y_final, z_min) + np.dot(W_final, 1 - z_min)) if z_min is not None else 0.0
    best_payout = float(np.dot(Y_final, z_max) + np.dot(W_final, 1 - z_max)) if z_max is not None else 0.0
    guaranteed_profit = worst_payout - total_cost
    roi_pct = (guaranteed_profit / total_cost * 100.0) if total_cost > 1e-6 else 0.0

    # Zero out non-profitable dust
    if guaranteed_profit <= 1e-4 or roi_pct < min_roi_pct or total_cost <= 1e-4:
        legs = []
        total_cost = 0.0
        total_fees = 0.0
        worst_payout = 0.0
        best_payout = 0.0
        guaranteed_profit = 0.0
        roi_pct = 0.0

    # Verification table
    state_table: list[dict[str, Any]] = []
    feasible_count: int | None = None
    method: str = "cutting_plane_milp"
    if n <= 10:
        method = "exact_enumeration"
        f_states = enumerate_feasible_states(n, A, b)
        feasible_count = len(f_states)
        for s_idx, zv in enumerate(f_states[:32]):
            pay = float(np.dot(Y_final, zv) + np.dot(W_final, 1 - zv))
            state_table.append(
                {
                    "state_index": s_idx,
                    "assignment": {market_ids[i]: int(zv[i]) for i in range(n)},
                    "payout": round(pay, 4),
                    "net_pnl": round(pay - total_cost, 4),
                }
            )

    has_partition = any(c.constraint_type == "EXHAUSTIVE_PARTITION" for c in cluster_constraints)
    if guaranteed_profit > 0.0:
        arb_type = "REBALANCING_PARTITION" if has_partition and len(cluster_constraints) == 1 else "COMBINATORIAL_CROSS_MARKET"
    else:
        arb_type = "NONE"

    title = markets[0].question if n == 1 else f"{markets[0].event_id or cluster_id} ({n} markets)"
    worst_state_dict = (
        {market_ids[i]: int(z_min[i]) for i in range(n)}
        if z_min is not None
        else {}
    )

    verification = WorldStateVerification(
        method=method,  # type: ignore[arg-type]
        num_markets=n,
        feasible_states_count=feasible_count,
        cutting_plane_iterations=iters,
        worst_case_state=worst_state_dict,
        worst_case_payout=round(worst_payout, 4),
        best_case_payout=round(best_payout, 4),
        guaranteed_profit=round(guaranteed_profit, 4),
        state_table=state_table,
    )

    return ArbitrageOpportunity(
        id=f"opp-{cluster_id}-{execution_mode}",
        cluster_id=cluster_id,
        arb_type=arb_type,  # type: ignore[arg-type]
        title=title,
        execution_mode=execution_mode,
        market_ids=market_ids,
        constraint_ids=[c.id for c in cluster_constraints],
        legs=legs,
        total_cost=round(total_cost, 4),
        total_fees=round(total_fees, 4),
        guaranteed_min_payout=round(worst_payout, 4),
        guaranteed_profit=round(guaranteed_profit, 4),
        guaranteed_roi_pct=round(roi_pct, 4),
        kl_divergence_to_polytope=kl_div,
        fair_marginals=fair_marginals,
        market_mids=market_mids,
        resolution_risk=worst_risk,
        risk_notes=" | ".join(dict.fromkeys(risk_notes_list)) if risk_notes_list else "Aligned resolution rules and settlement criteria.",
        blocked_from_auto_exec=(worst_risk == "HIGH" and guaranteed_profit > 0.0),
        verification=verification,
    )


def _empty_opportunity(
    cluster_id: str,
    markets: list[Market],
    cluster_constraints: list[LogicalConstraint],
    execution_mode: ExecutionMode,
    kl_div: float,
    fair_marginals: dict[str, float],
    market_mids: dict[str, float],
    worst_risk: RiskLevel,
    notes: str,
) -> ArbitrageOpportunity:
    return ArbitrageOpportunity(
        id=f"opp-{cluster_id}-{execution_mode}",
        cluster_id=cluster_id,
        arb_type="NONE",
        title=f"{cluster_id} ({len(markets)} markets)",
        execution_mode=execution_mode,
        market_ids=[m.id for m in markets],
        constraint_ids=[c.id for c in cluster_constraints],
        legs=[],
        total_cost=0.0,
        total_fees=0.0,
        guaranteed_min_payout=0.0,
        guaranteed_profit=0.0,
        guaranteed_roi_pct=0.0,
        kl_divergence_to_polytope=kl_div,
        fair_marginals=fair_marginals,
        market_mids=market_mids,
        resolution_risk=worst_risk,
        risk_notes=notes,
        blocked_from_auto_exec=False,
        verification=WorldStateVerification(
            method="cutting_plane_milp",
            num_markets=len(markets),
            feasible_states_count=None,
            cutting_plane_iterations=0,
            worst_case_state={},
            worst_case_payout=0.0,
            best_case_payout=0.0,
            guaranteed_profit=0.0,
            state_table=[],
        ),
    )
