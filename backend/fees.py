from __future__ import annotations

from dataclasses import dataclass
from backend.models import ExecutionMode, OrderBook, OrderLevel


CATEGORY_TAKER_RATES: dict[str, float] = {
    "geopolitics": 0.00,
    "sports": 0.05,
    "elections": 0.05,
    "finance": 0.05,
    "tech": 0.05,
    "crypto_short": 0.05,
    "economics": 0.01,
    "politics": 0.01,
    "culture": 0.01,
    "weather": 0.01,
    "mentions": 0.01,
    "crypto": 0.01,
}


def get_taker_rate(category: str | None) -> float:
    """Return Polymarket category taker rate (0%, 1%, or 5%)."""
    if not category:
        return 0.01
    return CATEGORY_TAKER_RATES.get(category.strip().lower(), 0.01)


def compute_taker_fee(shares: float, price: float, category: str | None) -> float:
    """Compute exact Polymarket dynamic taker fee: rate * C * p * (1 - p)."""
    if shares <= 0.0:
        return 0.0
    rate = get_taker_rate(category)
    return rate * shares * price * (1.0 - price)


def effective_unit_cost(price: float, category: str | None, execution_mode: ExecutionMode) -> float:
    """Fee-adjusted unit cost per share for a given price level."""
    if execution_mode == "maker":
        return float(price)
    rate = get_taker_rate(category)
    return float(price + rate * price * (1.0 - price))


def get_executable_levels(book: OrderBook, execution_mode: ExecutionMode) -> list[OrderLevel]:
    """Return sorted executable price levels.

    - Taker mode crosses resting asks sorted ascending (cheapest first).
    - Maker mode posts passive bids at or slightly improving top-of-book; if asks
      exist, simulate passive fill capability anchored to bids (or best ask - 1 tick
      capped below ask) so 0%-fee maker liquidity is modeled deterministically.
    """
    if execution_mode == "taker":
        return sorted((lvl for lvl in book.asks if lvl.size > 0), key=lambda x: x.price)

    # Maker mode: resting bids represent passive fill prices available at 0% fee.
    # If bids are empty but asks exist, fall back to a synthetic passive quote 1 cent below best ask.
    if book.bids:
        # Sort highest bid first as most competitive passive queue, or use resting bids as available maker depth
        return sorted((lvl for lvl in book.bids if lvl.size > 0), key=lambda x: x.price)
    if book.asks:
        best_ask = min(a.price for a in book.asks)
        passive_p = max(0.01, round(best_ask - 0.01, 4))
        total_sz = sum(a.size for a in book.asks)
        return [OrderLevel(price=passive_p, size=total_sz)]
    return []


@dataclass
class FillSimulation:
    shares_requested: float
    shares_filled: float
    insufficient_liquidity: bool
    raw_cost: float
    total_fee: float
    total_cost: float
    vwap_price: float
    levels_used: int


def simulate_clob_fill(
    book: OrderBook,
    shares: float,
    execution_mode: ExecutionMode,
    category: str | None,
) -> FillSimulation:
    """Walk sorted CLOB levels and compute exact VWAP, fee, and total cost."""
    if shares <= 0.0:
        return FillSimulation(0.0, 0.0, False, 0.0, 0.0, 0.0, 0.0, 0)

    levels = get_executable_levels(book, execution_mode)
    remaining = float(shares)
    raw_cost = 0.0
    total_fee = 0.0
    filled = 0.0
    levels_used = 0

    for lvl in levels:
        if remaining <= 1e-12:
            break
        take = min(remaining, float(lvl.size))
        if take <= 0.0:
            continue
        levels_used += 1
        raw_cost += take * lvl.price
        if execution_mode == "taker":
            total_fee += compute_taker_fee(take, lvl.price, category)
        filled += take
        remaining -= take

    insufficient = remaining > 1e-7
    total_cost = raw_cost + total_fee
    vwap = raw_cost / filled if filled > 0.0 else 0.0
    return FillSimulation(
        shares_requested=float(shares),
        shares_filled=filled,
        insufficient_liquidity=insufficient,
        raw_cost=raw_cost,
        total_fee=total_fee,
        total_cost=total_cost,
        vwap_price=vwap,
        levels_used=levels_used,
    )
