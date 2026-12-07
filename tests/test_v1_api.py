import hashlib
import json
from pathlib import Path
from fastapi.testclient import TestClient

from backend import app as app_module
from backend.billing import BillingService, QUANT_SEAT_CAP, compute_stripe_signature
from backend.fill_survival import FillSurvivalLogger
from backend.storage import PolyEdgeStore


def _setup_isolated(tmp_path: Path, monkeypatch):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    billing = BillingService(store)
    fill_logger = FillSurvivalLogger(store)
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module, "billing", billing)
    monkeypatch.setattr(app_module, "fill_logger", fill_logger)
    return store, billing, fill_logger, TestClient(app_module.app)


def test_uma_check_rate_limit_cache_and_shield_bypass(tmp_path: Path, monkeypatch):
    store, _, _, client = _setup_isolated(tmp_path, monkeypatch)

    def make_payload(suffix: str):
        return {
            "market": {
                "id": f"m-{suffix}",
                "question": f"Will BTC hit $150k ({suffix})?",
                "resolution_source": "Coinbase BTC-USD",
                "description": f"Resolves 50/50 if {suffix} disputed.",
            },
            "siblings": [],
            "use_llm": False,
        }

    # 3 uncached anonymous requests succeed
    for idx in range(3):
        r = client.post("/api/v1/uma-check", json=make_payload(f"u{idx}"))
        assert r.status_code == 200
        assert r.json()["cached"] is False

    # Re-querying an already cached market does NOT consume new uncached quota
    r_cached = client.post("/api/v1/uma-check", json=make_payload("u0"))
    assert r_cached.status_code == 200
    assert r_cached.json()["cached"] is True

    # 4th distinct uncached request is rate-limited (429)
    r4 = client.post("/api/v1/uma-check", json=make_payload("u4"))
    assert r4.status_code == 429

    # Valid Shield Bearer API key bypasses the anonymous 3/day cap
    raw_shield = "pe_live_shield_test_key"
    store.upsert_subscriber(
        email="shield@example.com",
        tier="shield",
        status="active",
        api_key_hash=hashlib.sha256(raw_shield.encode()).hexdigest(),
    )
    r_auth = client.post(
        "/api/v1/uma-check",
        json=make_payload("u5"),
        headers={"Authorization": f"Bearer {raw_shield}"},
    )
    assert r_auth.status_code == 200


def test_disputes_fill_logs_seats_and_waitlist(tmp_path: Path, monkeypatch):
    store, _, fill_logger, client = _setup_isolated(tmp_path, monkeypatch)

    d_res = client.get("/api/v1/disputes")
    assert d_res.status_code == 200
    assert len(d_res.json()["disputes"]) == 10

    s_res = client.get("/api/v1/seats")
    assert s_res.status_code == 200
    assert s_res.json()["quant_cap"] == 50

    w_res = client.post("/api/v1/waitlist", json={"email": "Alpha@Example.com", "tier": "quant"})
    assert w_res.status_code == 200
    assert w_res.json()["email"] == "alpha@example.com"

    f_res = client.get("/api/v1/fill-logs")
    assert f_res.status_code == 200
    assert "survived_30s_pct" in f_res.json()


def test_quant_opportunities_auth_and_50_seat_checkout_cap(tmp_path: Path, monkeypatch):
    store, _, _, client = _setup_isolated(tmp_path, monkeypatch)

    # Anonymous rejected (401)
    assert client.get("/api/v1/opportunities").status_code == 401

    # Shield key rejected from Quant feed (403)
    raw_shield = "pe_live_shield_only"
    store.upsert_subscriber(
        email="s@example.com",
        tier="shield",
        status="active",
        api_key_hash=hashlib.sha256(raw_shield.encode()).hexdigest(),
    )
    assert client.get(
        "/api/v1/opportunities",
        headers={"Authorization": f"Bearer {raw_shield}"},
    ).status_code == 403

    # Quant key allowed (200)
    raw_quant = "pe_live_quant_ok"
    store.upsert_subscriber(
        email="q0@example.com",
        tier="quant",
        status="active",
        api_key_hash=hashlib.sha256(raw_quant.encode()).hexdigest(),
    )
    q_res = client.get(
        "/api/v1/opportunities?source=snapshot",
        headers={"Authorization": f"Bearer {raw_quant}"},
    )
    assert q_res.status_code == 200
    opps = q_res.json()["opportunities"]
    assert len(opps) >= 1
    assert all(not o["blocked_from_auto_exec"] for o in opps)

    # Fill remaining 49 Quant seats and verify 51st checkout returns 409
    for i in range(1, QUANT_SEAT_CAP):
        store.upsert_subscriber(
            email=f"q{i}@example.com",
            tier="quant",
            status="active",
            api_key_hash=hashlib.sha256(f"qk-{i}".encode()).hexdigest(),
        )
    cap_res = client.post("/api/billing/checkout", json={"email": "q51@example.com", "tier": "quant"})
    assert cap_res.status_code == 409


def test_stripe_webhook_endpoint_signature_and_provisioning(tmp_path: Path, monkeypatch):
    store, _, _, client = _setup_isolated(tmp_path, monkeypatch)
    secret = "whsec_live_test"
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)

    event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "customer": "cus_99",
                "subscription": "sub_99",
                "customer_details": {"email": "newquant@example.com"},
                "metadata": {"tier": "quant", "founding": "true"},
            }
        },
    }
    raw_body = json.dumps(event).encode("utf-8")

    # Tampered/missing signature rejected (400)
    bad = client.post("/api/webhooks/stripe", content=raw_body, headers={"Stripe-Signature": "t=1,v1=bad"})
    assert bad.status_code == 400

    # Valid signature provisions subscriber
    sig = compute_stripe_signature(raw_body, secret)
    ok = client.post("/api/webhooks/stripe", content=raw_body, headers={"Stripe-Signature": sig})
    assert ok.status_code == 200
    assert ok.json()["status"] == "provisioned"
    assert store.get_subscriber_by_email("newquant@example.com")["tier"] == "quant"


def test_frontend_terminal_ui_served(tmp_path: Path, monkeypatch):
    _, _, _, client = _setup_isolated(tmp_path, monkeypatch)
    home = client.get("/")
    assert home.status_code == 200
    assert "PolyEdge Terminal" in home.text
    assert "Free UMA Trap Checker" in home.text
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/static/script.js").status_code == 200
