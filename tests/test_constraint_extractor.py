from backend.constraint_extractor import extract_all_constraints, group_markets_into_clusters
from backend.polymarket_client import load_snapshot


def test_demo_snapshot_constraint_extraction_and_trap_detection():
    markets = load_snapshot("demo_combinatorial_snapshot.json")
    assert len(markets) == 13

    constraints, llm_status = extract_all_constraints(markets, use_llm=False)
    assert "disabled" in llm_status

    # Should find 2 NegRisk partitions (euro-election, fed) + 3 heuristic implications (BTC, Eastern peace, ETH trap)
    types = [c.constraint_type for c in constraints]
    assert types.count("EXHAUSTIVE_PARTITION") == 2
    assert types.count("IMPLIES") == 3

    # ETH trap (Coinbase intraday vs Binance daily close) must be flagged HIGH risk
    eth_constraints = [c for c in constraints if "eth-5k-binance-trap" in c.market_ids]
    assert len(eth_constraints) == 1
    assert eth_constraints[0].resolution_risk == "HIGH"
    assert eth_constraints[0].market_ids == ["eth-5k-binance-trap", "eth-4k-coinbase-trap"]

    clusters = group_markets_into_clusters(markets, constraints)
    assert len(clusters) == 5
