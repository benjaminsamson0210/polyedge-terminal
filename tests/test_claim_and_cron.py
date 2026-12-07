from pathlib import Path
from fastapi.testclient import TestClient

from backend import app as app_module
from backend.billing import BillingService
from backend.fill_survival import FillSurvivalLogger
from backend.models import Market, OrderBook, OrderLevel
from backend.storage import PolyEdgeStore


def _isolated_client(tmp_path: Path, monkeypatch):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    billing = BillingService(store)
    fill_logger = FillSurvivalLogger(store)
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module, "billing", billing)
    monkeypatch.setattr(app_module, "fill_logger", fill_logger)
    return store, billing, TestClient(app_module.app)


def test_claim_checkout_key_one_time_auth_and_webhook_guard(tmp_path: Path, monkeypatch):
    store, billing, client = _isolated_client(tmp_path, monkeypatch)

    fake_session = {
        "id": "cs_live_test_claim_001",
        "payment_status": "paid",
        "status": "complete",
        "customer_email": "buyer@example.com",
        "customer": "cus_live_001",
        "subscription": "sub_live_001",
        "metadata": {"tier": "quant", "founding": "true"},
    }
    monkeypatch.setattr(
        app_module.billing,
        "claim_checkout_key",
        lambda sid: BillingService.claim_checkout_key(billing, sid, session_fetcher=lambda _: fake_session),
    )

    first = client.post("/api/billing/claim-key", json={"session_id": "cs_live_test_claim_001"})
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "claimed"
    assert body["tier"] == "quant"
    assert body["founding"] is True
    raw_key = body["api_key"]
    assert raw_key.startswith("pe_live_")

    # Claimed key works immediately against Quant endpoint
    opps = client.get(
        "/api/v1/opportunities",
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert opps.status_code == 200

    # Second reveal for the same session is blocked with 409 Conflict
    second = client.post("/api/billing/claim-key", json={"session_id": "cs_live_test_claim_001"})
    assert second.status_code == 409

    # Late Stripe webhook for the same session must NOT overwrite the claimed api_key_hash
    wh = billing.handle_webhook_event({"type": "checkout.session.completed", "data": {"object": fake_session}})
    assert wh["status"] == "already_claimed"
    assert store.get_subscriber_by_api_key(raw_key) is not None


def test_claim_checkout_key_rejects_unpaid_and_invalid_sessions(tmp_path: Path, monkeypatch):
    _, billing, client = _isolated_client(tmp_path, monkeypatch)

    bad = client.post("/api/billing/claim-key", json={"session_id": "not_a_cs_id"})
    assert bad.status_code == 400

    unpaid_session = {
        "id": "cs_live_unpaid_001",
        "payment_status": "unpaid",
        "status": "open",
        "customer_email": "open@example.com",
        "metadata": {"tier": "shield", "founding": "true"},
    }
    monkeypatch.setattr(
        app_module.billing,
        "claim_checkout_key",
        lambda sid: BillingService.claim_checkout_key(billing, sid, session_fetcher=lambda _: unpaid_session),
    )
    unpaid = client.post("/api/billing/claim-key", json={"session_id": "cs_live_unpaid_001"})
    assert unpaid.status_code == 402


def test_cron_fill_survival_auth_and_persistence(tmp_path: Path, monkeypatch):
    store, _, client = _isolated_client(tmp_path, monkeypatch)
    monkeypatch.setenv("POLYEDGE_CRON_SECRET", "super-secret-cron-token")

    no_auth = client.post("/api/internal/cron/fill-survival", json={"wait_15s": False, "wait_30s": False})
    assert no_auth.status_code == 401

    bad_auth = client.post(
        "/api/internal/cron/fill-survival",
        headers={"Authorization": "Bearer wrong-token"},
        json={"wait_15s": False, "wait_30s": False},
    )
    assert bad_auth.status_code == 401

    mock_market = Market(
        id="mkt-live-cron-1",
        event_id="evt-live-cron-1",
        question="Will ETH hold above $4,000?",
        category="crypto",
        outcome_prices=[0.62, 0.38],
        yes_book=OrderBook(
            bids=[OrderLevel(price=0.61, size=200.0)],
            asks=[OrderLevel(price=0.63, size=300.0)],
        ),
        no_book=OrderBook(
            bids=[OrderLevel(price=0.37, size=200.0)],
            asks=[OrderLevel(price=0.39, size=300.0)],
        ),
        clob_token_ids=["tok_yes_1", "tok_no_1"],
    )
    monkeypatch.setattr(app_module, "fetch_live_markets", lambda limit=8: [mock_market])
    monkeypatch.setattr(app_module, "fetch_token_ask_depth_usdc", lambda tokens: 175.5)
    monkeypatch.setattr(app_module.time, "sleep", lambda _: None)

    ok = client.post(
        "/api/internal/cron/fill-survival",
        headers={"Authorization": "Bearer super-secret-cron-token"},
        json={"limit": 4, "wait_15s": True, "wait_30s": True},
    )
    assert ok.status_code == 200
    data = ok.json()
    assert data["logged"] >= 1
    assert data["snapshots"][0]["status"] == "SURVIVED_30S"
    assert store.list_fill_snapshots()[0]["t30_fillable_usdc"] == 175.5

    # Two-phase serverless-safe flow (t0 -> 15s recheck -> 30s recheck)
    t0 = client.post(
        "/api/internal/cron/fill-survival",
        headers={"Authorization": "Bearer super-secret-cron-token"},
        json={"phase": "t0", "limit": 4},
    )
    assert t0.status_code == 200
    t0_data = t0.json()
    assert len(t0_data["targets"]) >= 1
    assert t0_data["snapshots"][0]["status"] == "PENDING"

    r15 = client.post(
        "/api/internal/cron/fill-survival",
        headers={"Authorization": "Bearer super-secret-cron-token"},
        json={"phase": "recheck", "elapsed_seconds": 15, "targets": t0_data["targets"]},
    )
    assert r15.status_code == 200
    assert r15.json()["snapshots"][0]["status"] == "SURVIVED_15S"

    r30 = client.post(
        "/api/internal/cron/fill-survival",
        headers={"Authorization": "Bearer super-secret-cron-token"},
        json={"phase": "recheck", "elapsed_seconds": 30, "targets": t0_data["targets"]},
    )
    assert r30.status_code == 200
    assert r30.json()["snapshots"][0]["status"] == "SURVIVED_30S"
