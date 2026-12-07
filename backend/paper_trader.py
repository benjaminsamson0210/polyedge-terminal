from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from backend.models import (
    ArbitrageOpportunity,
    PaperPortfolio,
    PaperPosition,
)


def _default_portfolio_path() -> Path:
    data_dir = os.environ.get("POLYEDGE_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "paper_portfolio.json"
    if os.environ.get("VERCEL"):
        return Path("/tmp/polyedge_data/paper_portfolio.json")
    return Path(__file__).resolve().parent.parent / "data" / "paper_portfolio.json"


DEFAULT_PORTFOLIO_PATH = _default_portfolio_path()


class PaperTrader:
    def __init__(self, storage_path: Path | None = None) -> None:
        self.storage_path = storage_path or DEFAULT_PORTFOLIO_PATH
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

    def load_portfolio(self) -> PaperPortfolio:
        if not self.storage_path.exists():
            portfolio = PaperPortfolio()
            self.save_portfolio(portfolio)
            return portfolio
        raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        return PaperPortfolio.model_validate(raw)

    def save_portfolio(self, portfolio: PaperPortfolio) -> None:
        self._recompute_totals(portfolio)
        self.storage_path.write_text(portfolio.model_dump_json(indent=2), encoding="utf-8")

    @staticmethod
    def _recompute_totals(portfolio: PaperPortfolio) -> None:
        open_cost = sum(p.total_cost for p in portfolio.positions if p.status == "OPEN")
        realized = sum((p.realized_pnl or 0.0) for p in portfolio.positions if p.status == "SETTLED")
        portfolio.locked_cost_usdc = round(open_cost, 4)
        portfolio.realized_pnl_usdc = round(realized, 4)
        portfolio.total_equity_usdc = round(portfolio.cash_usdc + open_cost, 4)

    def reset_portfolio(self, starting_cash: float = 10000.0) -> PaperPortfolio:
        portfolio = PaperPortfolio(
            starting_cash=round(starting_cash, 4),
            cash_usdc=round(starting_cash, 4),
            locked_cost_usdc=0.0,
            realized_pnl_usdc=0.0,
            total_equity_usdc=round(starting_cash, 4),
            positions=[],
        )
        self.save_portfolio(portfolio)
        return portfolio

    def execute_opportunity(
        self,
        opportunity: ArbitrageOpportunity,
        allow_high_risk: bool = False,
    ) -> PaperPosition:
        if opportunity.resolution_risk == "HIGH" and not allow_high_risk:
            raise ValueError(
                f"Blocked by UMA Resolution-Risk Auditor: '{opportunity.title}' carries HIGH resolution risk "
                f"({opportunity.risk_notes}). Pass allow_high_risk=True only to simulate a trap."
            )
        if not opportunity.legs or opportunity.total_cost <= 0.0:
            raise ValueError("Opportunity has no executable trade legs.")

        portfolio = self.load_portfolio()
        if portfolio.cash_usdc < opportunity.total_cost - 1e-6:
            raise ValueError(
                f"Insufficient paper cash (${portfolio.cash_usdc:.2f} available vs ${opportunity.total_cost:.2f} required)."
            )

        portfolio.cash_usdc = round(portfolio.cash_usdc - opportunity.total_cost, 4)
        pos = PaperPosition(
            position_id=f"pos-{uuid.uuid4().hex[:8]}",
            opportunity_id=opportunity.id,
            title=opportunity.title,
            cluster_id=opportunity.cluster_id,
            execution_mode=opportunity.execution_mode,
            resolution_risk=opportunity.resolution_risk,
            status="OPEN",
            opened_at=datetime.now(timezone.utc).isoformat(),
            total_cost=opportunity.total_cost,
            total_fees=opportunity.total_fees,
            expected_min_payout=opportunity.guaranteed_min_payout,
            legs=opportunity.legs,
            worst_case_state=opportunity.verification.worst_case_state,
        )
        portfolio.positions.insert(0, pos)
        self.save_portfolio(portfolio)
        return pos

    def settle_position(
        self,
        position_id: str,
        mode: str = "worst_case",
    ) -> PaperPosition:
        portfolio = self.load_portfolio()
        target = next((p for p in portfolio.positions if p.position_id == position_id), None)
        if target is None:
            raise KeyError(f"Position '{position_id}' not found.")
        if target.status == "SETTLED":
            raise ValueError(f"Position '{position_id}' is already settled.")

        if mode == "worst_case":
            payout = target.expected_min_payout
        elif mode == "best_case":
            # Sum payouts assuming every leg hits maximum possible within position (upper bound simulation)
            # Better: compute payout of opposite extreme or sum winning side
            payout = max(target.expected_min_payout, sum(l.shares for l in target.legs) / max(1, len(target.legs)) * 1.1)
            payout = round(max(target.expected_min_payout, sum(l.shares for l in target.legs[:1])), 4)
            # If worst_case_state is known, check inverse state payout for cross-market
            if target.worst_case_state:
                inv_payout = 0.0
                for leg in target.legs:
                    z_val = 1 - target.worst_case_state.get(leg.market_id, 0)
                    inv_payout += leg.shares * (z_val if leg.side == "BUY_YES" else (1 - z_val))
                payout = round(max(target.expected_min_payout, inv_payout), 4)
        elif mode == "adversarial_mismatch":
            # Simulates an oracle divergence trap where BOTH legs resolve against the trader (payout = $0)
            payout = 0.0
        else:
            raise ValueError(f"Unknown settlement mode: {mode}")

        target.status = "SETTLED"
        target.settled_at = datetime.now(timezone.utc).isoformat()
        target.settlement_mode = mode
        target.realized_payout = round(payout, 4)
        target.realized_pnl = round(payout - target.total_cost, 4)

        portfolio.cash_usdc = round(portfolio.cash_usdc + payout, 4)
        self.save_portfolio(portfolio)
        return target
