from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


ExecutionMode = Literal["maker", "taker"]
RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]
ConstraintType = Literal[
    "IMPLIES",
    "MUTUALLY_EXCLUSIVE",
    "EXHAUSTIVE_PARTITION",
    "EQUIVALENT",
    "AT_MOST_K",
    "AT_LEAST_K",
    "CUSTOM_LINEAR",
]


class OrderLevel(BaseModel):
    price: float = Field(..., gt=0.0, lt=1.0)
    size: float = Field(..., ge=0.0)


class OrderBook(BaseModel):
    bids: list[OrderLevel] = Field(default_factory=list)
    asks: list[OrderLevel] = Field(default_factory=list)


class Market(BaseModel):
    id: str
    question: str
    event_id: str | None = None
    neg_risk: bool = False
    neg_risk_market_id: str | None = None
    category: str = "general"
    end_date: str | None = None
    resolution_source: str | None = None
    description: str | None = None
    outcomes: list[str] = Field(default_factory=lambda: ["Yes", "No"])
    outcome_prices: list[float] = Field(default_factory=lambda: [0.5, 0.5])
    yes_book: OrderBook = Field(default_factory=OrderBook)
    no_book: OrderBook = Field(default_factory=OrderBook)
    clob_token_ids: list[str] = Field(default_factory=list)

    @property
    def yes_mid(self) -> float:
        if self.yes_book.bids and self.yes_book.asks:
            best_bid = max(b.price for b in self.yes_book.bids)
            best_ask = min(a.price for a in self.yes_book.asks)
            return round((best_bid + best_ask) / 2.0, 6)
        if self.outcome_prices:
            return float(self.outcome_prices[0])
        return 0.5


class LogicalConstraint(BaseModel):
    id: str
    constraint_type: ConstraintType
    market_ids: list[str]
    source: Literal["structural", "heuristic", "llm", "manual"] = "structural"
    rationale: str = ""
    resolution_risk: RiskLevel = "LOW"
    risk_notes: str = ""
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    k: int | None = None
    coefficients: dict[str, float] | None = None
    rhs: float | None = None


class TradeLeg(BaseModel):
    market_id: str
    question: str
    side: Literal["BUY_YES", "BUY_NO"]
    shares: float
    vwap_price: float
    fee_paid: float
    total_cost: float
    fair_probability: float | None = None
    market_mid: float | None = None
    levels_used: int = 1


class WorldStateVerification(BaseModel):
    method: Literal["exact_enumeration", "cutting_plane_milp"]
    num_markets: int
    feasible_states_count: int | None = None
    cutting_plane_iterations: int = 0
    worst_case_state: dict[str, int] = Field(default_factory=dict)
    worst_case_payout: float
    best_case_payout: float
    guaranteed_profit: float
    state_table: list[dict[str, Any]] = Field(default_factory=list)


class ArbitrageOpportunity(BaseModel):
    id: str
    cluster_id: str
    arb_type: Literal["REBALANCING_PARTITION", "COMBINATORIAL_CROSS_MARKET", "NONE"]
    title: str
    execution_mode: ExecutionMode
    market_ids: list[str]
    constraint_ids: list[str]
    legs: list[TradeLeg]
    total_cost: float
    total_fees: float
    guaranteed_min_payout: float
    guaranteed_profit: float
    guaranteed_roi_pct: float
    kl_divergence_to_polytope: float
    fair_marginals: dict[str, float]
    market_mids: dict[str, float]
    resolution_risk: RiskLevel
    risk_notes: str
    blocked_from_auto_exec: bool = False
    verification: WorldStateVerification


class ScanRequest(BaseModel):
    source: Literal["snapshot", "upload", "live"] = "snapshot"
    snapshot_name: str = "demo_combinatorial_snapshot.json"
    payload: dict[str, Any] | list[Any] | None = None
    execution_mode: ExecutionMode = "maker"
    use_llm: bool = False
    budget_usdc: float = Field(default=250.0, gt=0.0, le=100000.0)
    min_roi_pct: float = Field(default=0.1, ge=0.0)


class ScanSummary(BaseModel):
    markets_scanned: int
    clusters_analyzed: int
    constraints_extracted: int
    executable_opportunities: int
    total_locked_profit_usdc: float
    high_risk_traps_blocked: int
    efficient_clusters: int
    llm_status: str
    execution_mode: ExecutionMode


class ScanResponse(BaseModel):
    summary: ScanSummary
    constraints: list[LogicalConstraint]
    opportunities: list[ArbitrageOpportunity]
    diagnostics: list[str] = Field(default_factory=list)


class PaperPosition(BaseModel):
    position_id: str
    opportunity_id: str
    title: str
    cluster_id: str
    execution_mode: ExecutionMode
    resolution_risk: RiskLevel
    status: Literal["OPEN", "SETTLED"] = "OPEN"
    opened_at: str
    settled_at: str | None = None
    settlement_mode: str | None = None
    total_cost: float
    total_fees: float
    expected_min_payout: float
    realized_payout: float | None = None
    realized_pnl: float | None = None
    legs: list[TradeLeg]
    worst_case_state: dict[str, int] = Field(default_factory=dict)


class PaperPortfolio(BaseModel):
    starting_cash: float = 10000.0
    cash_usdc: float = 10000.0
    locked_cost_usdc: float = 0.0
    realized_pnl_usdc: float = 0.0
    total_equity_usdc: float = 10000.0
    positions: list[PaperPosition] = Field(default_factory=list)


class ExecutePaperRequest(BaseModel):
    opportunity: ArbitrageOpportunity
    allow_high_risk: bool = False


class SettlePaperRequest(BaseModel):
    position_id: str
    mode: Literal["worst_case", "best_case", "adversarial_mismatch"] = "worst_case"


class ResetPaperRequest(BaseModel):
    starting_cash: float = Field(default=10000.0, gt=0.0)
