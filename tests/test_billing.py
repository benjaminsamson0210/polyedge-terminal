import hashlib
import hmac
import time
from pathlib import Path
import pytest

from backend.billing import (
    FOUNDING_COHORT_CAP,
    QUANT_SEAT_CAP,
    BillingService,
    QuantCohortFullError,
    compute_stripe_signature,
    verify_stripe_signature,
)
from backend.storage import PolyEdgeStore


def test_stripe_hmac_signature_verification():
    secret = "whsec_test_secret_123"
    payload = b'{"id":"evt_1","type":"checkout.session.completed"}'
    ts = int(time.time())
    sig_header = compute_stripe_signature(payload, secret, timestamp=ts)

    assert verify_stripe_signature(payload, sig_header, secret) is True
    assert verify_stripe_signature(payload + b" ", sig_header, secret) is False
    assert verify_stripe_signature(payload, "t=123,v1=deadbeef", secret) is False
    assert verify_stripe_signature(payload, "", secret) is False


def test_50_seat_quant_cap_rejects_51st_checkout(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    billing = BillingService(store)

    for i in range(QUANT_SEAT_CAP):
        store.upsert_subscriber(
            email=f"quant{i}@example.com",
            tier="quant",
            status="active",
            api_key_hash=hashlib.sha256(f"k-{i}".encode()).hexdigest(),
            stripe_customer_id=f"cus_{i}",
            stripe_subscription_id=f"sub_{i}",
        )

    seats = billing.get_seat_status()
    assert seats["quant_active"] == QUANT_SEAT_CAP
    assert seats["quant_remaining"] == 0

    with pytest.raises(QuantCohortFullError):
        billing.create_checkout_session(email="quant51@example.com", tier="quant", founding=True)

    # Shield remains open even when Quant 50-seat cap is reached
    shield_res = billing.create_checkout_session(email="shield1@example.com", tier="shield", founding=True)
    assert shield_res["tier"] == "shield"


def test_webhook_provisions_and_cancels_subscriber(tmp_path: Path):
    store = PolyEdgeStore(tmp_path / "polyedge.db")
    billing = BillingService(store)

    evt_checkout = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "customer": "cus_abc",
                "subscription": "sub_abc",
                "customer_details": {"email": "trader@example.com"},
                "metadata": {"tier": "quant", "founding": "true"},
            }
        },
    }
    out = billing.handle_webhook_event(evt_checkout)
    assert out["status"] == "provisioned"
    raw_key = out["api_key"]
    assert raw_key.startswith("pe_live_")

    sub = store.get_subscriber_by_api_key(raw_key)
    assert sub is not None
    assert sub["tier"] == "quant"
    assert sub["status"] == "active"

    evt_cancel = {
        "type": "customer.subscription.deleted",
        "data": {
            "object": {
                "id": "sub_abc",
                "customer": "cus_abc",
            }
        },
    }
    out_cancel = billing.handle_webhook_event(evt_cancel)
    assert out_cancel["status"] == "canceled"
    sub_after = store.get_subscriber_by_api_key(raw_key)
    assert sub_after["status"] == "canceled"
    assert billing.get_seat_status()["quant_active"] == 0
    assert FOUNDING_COHORT_CAP == 25
