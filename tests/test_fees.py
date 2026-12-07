import pytest
from backend.fees import compute_taker_fee, effective_unit_cost, get_taker_rate, simulate_clob_fill
from backend.models import OrderBook, OrderLevel


def test_category_taker_rates():
    assert get_taker_rate("geopolitics") == 0.00
    assert get_taker_rate("sports") == 0.05
    assert get_taker_rate("elections") == 0.05
    assert get_taker_rate("economics") == 0.01
    assert get_taker_rate("crypto") == 0.01


def test_polymarket_dynamic_fee_formula():
    # At p=0.50, rate=0.05, C=100 -> 0.05 * 100 * 0.5 * 0.5 = $1.25
    assert compute_taker_fee(100.0, 0.50, "elections") == pytest.approx(1.25)
    # At p=0.50, rate=0.01, C=100 -> $0.25
    assert compute_taker_fee(100.0, 0.50, "crypto") == pytest.approx(0.25)
    # Geopolitics is 0%
    assert compute_taker_fee(100.0, 0.50, "geopolitics") == pytest.approx(0.0)
    # Maker unit cost equals raw price
    assert effective_unit_cost(0.50, "elections", "maker") == pytest.approx(0.50)
    assert effective_unit_cost(0.50, "elections", "taker") == pytest.approx(0.5125)


def test_multilevel_clob_fill_vwap_and_liquidity():
    book = OrderBook(
        bids=[OrderLevel(price=0.39, size=100)],
        asks=[
            OrderLevel(price=0.40, size=50),
            OrderLevel(price=0.44, size=100),
        ],
    )
    sim = simulate_clob_fill(book, shares=100.0, execution_mode="taker", category="geopolitics")
    assert not sim.insufficient_liquidity
    assert sim.shares_filled == pytest.approx(100.0)
    assert sim.levels_used == 2
    # 50*0.40 + 50*0.44 = 20 + 22 = 42 -> VWAP 0.42
    assert sim.vwap_price == pytest.approx(0.42)
    assert sim.total_cost == pytest.approx(42.0)

    short_sim = simulate_clob_fill(book, shares=200.0, execution_mode="taker", category="geopolitics")
    assert short_sim.insufficient_liquidity
    assert short_sim.shares_filled == pytest.approx(150.0)
