from pathlib import Path
from backend.models import Market
from backend.storage import PolyEdgeStore
from backend.uma_auditor import (
    audit_market_resolution,
    extract_slug_from_url,
)


def test_extract_slug_from_url():
    assert extract_slug_from_url("https://polymarket.com/event/fed-rate-cut-2026") == "fed-rate-cut-2026"
    assert extract_slug_from_url("https://polymarket.com/event/us-election-winner/candidate-a?tid=123") == "us-election-winner"
    assert extract_slug_from_url("btc-above-120k-dec") == "btc-above-120k-dec"


def test_deterministic_oracle_mismatch_and_quote_extraction(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    m_a = Market(
        id="m-coinbase",
        question="Will BTC hit $150k by Dec 31?",
        resolution_source="Coinbase spot BTC-USD",
        description="Resolves Yes if Coinbase BTC-USD 1-minute candle touches $150,000 intraday.",
    )
    m_b = Market(
        id="m-binance",
        question="Will BTC close above $150k?",
        resolution_source="Binance BTC/USDT daily close",
        description="Resolves Yes based on Binance BTC/USDT 00:00 UTC daily close price.",
    )

    res = audit_market_resolution(m_a, sibling_markets=[m_b], use_llm=False, store=store)
    assert res.resolution_risk == "HIGH"
    assert res.auditor_mode == "heuristic_only"
    assert res.cached is False
    categories = {q.rule_category for q in res.quoted_evidence}
    assert "ORACLE_MISMATCH" in categories
    assert "TIMESTAMP_CUTOFF" in categories
    oracle_quote = next(q for q in res.quoted_evidence if q.rule_category == "ORACLE_MISMATCH")
    assert "coinbase" in oracle_quote.market_a_quote.lower()
    assert "binance" in oracle_quote.market_b_quote.lower()


def test_void_ambiguity_and_cache_hit_protects_llm(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    calls = {"count": 0}

    def fake_llm(market: Market, siblings: list[Market]) -> dict:
        calls["count"] += 1
        return {
            "resolution_risk": "HIGH",
            "plain_english_summary": "Ambiguous void clause could settle at 50 cents.",
            "quoted_evidence": [
                {
                    "rule_category": "VOID_AMBIGUITY",
                    "market_a_quote": "Resolves 50/50 if official announcement is disputed at UMA's sole discretion.",
                    "market_b_quote": "",
                    "plain_english_summary": "50/50 void clause introduces oracle dispute risk.",
                }
            ],
        }

    m = Market(
        id="m-void",
        question="Will peace deal be signed by Q4?",
        resolution_source="Consensus of credible reporting",
        description="Resolves Yes upon official announcement. Resolves 50/50 if official announcement is disputed at UMA's sole discretion.",
    )

    res1 = audit_market_resolution(m, use_llm=True, store=store, llm_fn=fake_llm)
    assert res1.resolution_risk == "HIGH"
    assert res1.cached is False
    assert calls["count"] == 1

    # Second call with identical market content must hit SQLite cache and NOT invoke llm_fn
    res2 = audit_market_resolution(m, use_llm=True, store=store, llm_fn=fake_llm)
    assert res2.cached is True
    assert res2.resolution_risk == "HIGH"
    assert calls["count"] == 1


def test_llm_exception_falls_back_gracefully(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")

    def broken_llm(market: Market, siblings: list[Market]) -> dict:
        raise RuntimeError("Gemini quota exhausted")

    m = Market(
        id="m-fallback",
        question="Will Fed cut rates in March?",
        resolution_source="",
        description="Resolves 50/50 if FOMC meeting is postponed.",
    )
    res = audit_market_resolution(m, use_llm=True, store=store, llm_fn=broken_llm)
    assert res.auditor_mode == "heuristic_only"
    assert res.resolution_risk in ("MEDIUM", "HIGH")
    assert any(q.rule_category == "VOID_AMBIGUITY" for q in res.quoted_evidence)
