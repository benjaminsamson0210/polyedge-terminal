from pathlib import Path
from fastapi.testclient import TestClient

from backend import app as app_module
from backend.paper_trader import PaperTrader


def test_api_scan_and_paper_trading_lifecycle(tmp_path: Path, monkeypatch):
    isolated_trader = PaperTrader(storage_path=tmp_path / "paper_portfolio.json")
    monkeypatch.setattr(app_module, "paper_trader", isolated_trader)

    client = TestClient(app_module.app)

    # 1. Health & snapshots
    assert client.get("/api/health").status_code == 200
    snaps = client.get("/api/snapshots").json()["snapshots"]
    assert "demo_combinatorial_snapshot.json" in snaps

    # 2. Scan demo snapshot in maker mode
    scan_res = client.post(
        "/api/scan",
        json={
            "source": "snapshot",
            "snapshot_name": "demo_combinatorial_snapshot.json",
            "execution_mode": "maker",
            "use_llm": False,
            "budget_usdc": 250.0,
            "min_roi_pct": 0.1,
        },
    )
    assert scan_res.status_code == 200
    data = scan_res.json()
    summary = data["summary"]
    assert summary["markets_scanned"] == 13
    assert summary["clusters_analyzed"] == 5
    assert summary["executable_opportunities"] == 3
    assert summary["high_risk_traps_blocked"] == 1
    assert summary["efficient_clusters"] == 1
    assert summary["total_locked_profit_usdc"] > 20.0

    opps = data["opportunities"]
    blocked_opps = [o for o in opps if o["blocked_from_auto_exec"]]
    exec_opps = [o for o in opps if o["guaranteed_profit"] > 0 and not o["blocked_from_auto_exec"]]
    assert len(blocked_opps) == 1
    assert len(exec_opps) == 3

    # 3. Attempting to execute HIGH-risk trap without override must fail (400)
    trap_res = client.post(
        "/api/paper/execute",
        json={"opportunity": blocked_opps[0], "allow_high_risk": False},
    )
    assert trap_res.status_code == 400
    assert "HIGH resolution risk" in trap_res.json()["detail"]

    # 4. Execute safe opportunity and settle in worst_case mode -> positive realized P&L
    exec_res = client.post(
        "/api/paper/execute",
        json={"opportunity": exec_opps[0], "allow_high_risk": False},
    )
    assert exec_res.status_code == 200
    pos = exec_res.json()
    assert pos["status"] == "OPEN"

    settle_res = client.post(
        "/api/paper/settle",
        json={"position_id": pos["position_id"], "mode": "worst_case"},
    )
    assert settle_res.status_code == 200
    settled = settle_res.json()
    assert settled["status"] == "SETTLED"
    assert settled["realized_pnl"] > 0.0

    # 5. Simulate executing trap with override and settling via adversarial_mismatch -> total loss
    trap_override = client.post(
        "/api/paper/execute",
        json={"opportunity": blocked_opps[0], "allow_high_risk": True},
    )
    assert trap_override.status_code == 200
    trap_pos = trap_override.json()
    trap_settle = client.post(
        "/api/paper/settle",
        json={"position_id": trap_pos["position_id"], "mode": "adversarial_mismatch"},
    )
    assert trap_settle.status_code == 200
    assert trap_settle.json()["realized_payout"] == 0.0
    assert trap_settle.json()["realized_pnl"] < 0.0

    # 6. Reset portfolio
    reset_res = client.post("/api/paper/reset", json={"starting_cash": 10000.0})
    assert reset_res.status_code == 200
    assert reset_res.json()["cash_usdc"] == 10000.0
    assert reset_res.json()["positions"] == []
