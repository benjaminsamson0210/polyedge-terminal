from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Any, Callable, Literal
import httpx

from backend.storage import PolyEdgeStore, hash_value


QUANT_SEAT_CAP = 50
FOUNDING_COHORT_CAP = 25


class QuantCohortFullError(Exception):
    """Raised when the 50-seat Quant cap is reached."""


class CheckoutAlreadyClaimedError(Exception):
    """Raised when a Stripe Checkout session's one-time API key has already been revealed."""


class CheckoutNotPaidError(Exception):
    """Raised when a Stripe Checkout session has not yet completed payment."""


def compute_stripe_signature(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    signed_payload = f"{ts}.".encode("utf-8") + payload
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_stripe_signature(
    payload: bytes,
    sig_header: str,
    secret: str,
    tolerance_seconds: int = 300,
) -> bool:
    if not sig_header or not secret:
        return False
    parts: dict[str, list[str]] = {}
    for item in sig_header.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        parts.setdefault(k, []).append(v)

    if "t" not in parts or "v1" not in parts:
        return False
    try:
        ts = int(parts["t"][0])
    except ValueError:
        return False

    if abs(int(time.time()) - ts) > tolerance_seconds:
        return False

    signed_payload = f"{ts}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, cand) for cand in parts["v1"])


class BillingService:
    """Manages Stripe checkout, 50-seat Quant cap, Customer Portal, and webhook provisioning."""

    def __init__(self, store: PolyEdgeStore) -> None:
        self.store = store

    def get_seat_status(self) -> dict[str, int]:
        quant_active = self.store.count_active_tier("quant")
        founding_active = self.store.count_active_founding()
        return {
            "quant_active": quant_active,
            "quant_cap": QUANT_SEAT_CAP,
            "quant_remaining": max(0, QUANT_SEAT_CAP - quant_active),
            "founding_active": founding_active,
            "founding_cap": FOUNDING_COHORT_CAP,
            "founding_remaining": max(0, FOUNDING_COHORT_CAP - founding_active),
        }

    def create_checkout_session(
        self,
        *,
        email: str,
        tier: Literal["shield", "quant"],
        founding: bool = True,
        success_url: str = "http://127.0.0.1:8010/?checkout=success&session_id={CHECKOUT_SESSION_ID}",
        cancel_url: str = "http://127.0.0.1:8010/?checkout=canceled",
    ) -> dict[str, Any]:
        if tier == "quant" and self.store.count_active_tier("quant") >= QUANT_SEAT_CAP:
            raise QuantCohortFullError("Quant tier is hard-capped at 50 active seats to protect orderbook liquidity.")

        stripe_key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
        price_env_map = {
            ("shield", True): "STRIPE_PRICE_SHIELD_FOUNDING",
            ("shield", False): "STRIPE_PRICE_SHIELD_STANDARD",
            ("quant", True): "STRIPE_PRICE_QUANT_FOUNDING",
            ("quant", False): "STRIPE_PRICE_QUANT_STANDARD",
        }
        use_founding = founding and self.store.count_active_founding() < FOUNDING_COHORT_CAP
        price_id = os.environ.get(price_env_map[(tier, use_founding)], "").strip()

        if not stripe_key or not price_id:
            return {
                "checkout_mode": "unconfigured",
                "tier": tier,
                "founding": use_founding,
                "checkout_url": None,
                "message": "Set STRIPE_SECRET_KEY and STRIPE_PRICE_* env vars to enable live Stripe Checkout.",
            }

        form = {
            "mode": "subscription",
            "customer_email": email.strip().lower(),
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata[tier]": tier,
            "metadata[founding]": "true" if use_founding else "false",
        }
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                data=form,
                auth=(stripe_key, ""),
            )
            resp.raise_for_status()
            session = resp.json()
            return {
                "checkout_mode": "live",
                "tier": tier,
                "founding": use_founding,
                "session_id": session.get("id"),
                "checkout_url": session.get("url"),
            }

    def create_portal_session(
        self,
        *,
        customer_id: str,
        return_url: str = "http://127.0.0.1:8010/",
    ) -> dict[str, Any]:
        stripe_key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
        if not stripe_key:
            return {
                "portal_mode": "unconfigured",
                "portal_url": None,
                "message": "Set STRIPE_SECRET_KEY to generate live Stripe Customer Portal links.",
            }
        payload = {"customer": customer_id, "return_url": return_url}
        portal_cfg = os.environ.get("STRIPE_PORTAL_CONFIGURATION_ID", "").strip()
        if portal_cfg:
            payload["configuration"] = portal_cfg
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                "https://api.stripe.com/v1/billing_portal/sessions",
                data=payload,
                auth=(stripe_key, ""),
            )
            resp.raise_for_status()
            data = resp.json()
            return {"portal_mode": "live", "portal_url": data.get("url")}

    def claim_checkout_key(
        self,
        session_id: str,
        session_fetcher: Callable[[str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_sid = (session_id or "").strip()
        if not clean_sid.startswith("cs_"):
            raise ValueError("Invalid Stripe checkout session ID.")

        if self.store.get_checkout_claim(clean_sid) is not None:
            raise CheckoutAlreadyClaimedError(
                "This checkout API key has already been claimed. Use your saved key or contact support."
            )

        if session_fetcher is not None:
            session = session_fetcher(clean_sid)
        else:
            stripe_key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
            if not stripe_key:
                raise RuntimeError("STRIPE_SECRET_KEY not configured.")
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(
                    f"https://api.stripe.com/v1/checkout/sessions/{clean_sid}",
                    auth=(stripe_key, ""),
                )
                if resp.status_code == 404:
                    raise ValueError("Checkout session not found in Stripe.")
                resp.raise_for_status()
                session = resp.json()

        payment_status = str(session.get("payment_status") or "").lower()
        status = str(session.get("status") or "").lower()
        if payment_status not in ("paid", "no_payment_required") and status != "complete":
            raise CheckoutNotPaidError("Checkout payment has not completed yet.")

        email = (
            (session.get("customer_details") or {}).get("email")
            or session.get("customer_email")
            or ""
        ).strip().lower()
        if not email:
            raise ValueError("Stripe checkout session does not include a customer email.")

        meta = session.get("metadata") or {}
        tier = meta.get("tier", "shield")
        if tier not in ("shield", "quant"):
            tier = "shield"
        founding = str(meta.get("founding", "false")).lower() == "true"

        raw_key = f"pe_live_{secrets.token_urlsafe(24)}"
        sub = self.store.upsert_subscriber(
            email=email,
            tier=tier,
            status="active",
            api_key_hash=hash_value(raw_key),
            stripe_customer_id=session.get("customer"),
            stripe_subscription_id=session.get("subscription"),
            founding=founding,
        )
        self.store.record_checkout_claim(
            session_id=clean_sid,
            subscriber_id=sub["id"],
            email=email,
            tier=tier,
        )
        return {
            "status": "claimed",
            "email": email,
            "tier": tier,
            "founding": founding,
            "api_key": raw_key,
        }

    def handle_webhook_event(self, event: dict[str, Any]) -> dict[str, Any]:
        etype = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}

        if etype == "checkout.session.completed":
            email = (
                (obj.get("customer_details") or {}).get("email")
                or obj.get("customer_email")
                or ""
            ).strip().lower()
            if not email:
                return {"status": "ignored", "reason": "missing_email"}
            meta = obj.get("metadata") or {}
            tier = meta.get("tier", "shield")
            if tier not in ("shield", "quant"):
                tier = "shield"
            founding = str(meta.get("founding", "false")).lower() == "true"

            session_id = str(obj.get("id") or "").strip()
            if session_id and self.store.get_checkout_claim(session_id) is not None:
                self.store.update_subscriber_by_stripe(
                    stripe_subscription_id=obj.get("subscription"),
                    stripe_customer_id=obj.get("customer"),
                    tier=tier,
                    status="active",
                )
                return {"status": "already_claimed", "tier": tier}

            raw_key = f"pe_live_{secrets.token_urlsafe(24)}"
            sub = self.store.upsert_subscriber(
                email=email,
                tier=tier,
                status="active",
                api_key_hash=hash_value(raw_key),
                stripe_customer_id=obj.get("customer"),
                stripe_subscription_id=obj.get("subscription"),
                founding=founding,
            )
            return {
                "status": "provisioned",
                "subscriber_id": sub["id"],
                "tier": tier,
                "api_key": raw_key,
            }

        if etype == "customer.subscription.updated":
            sub_id = obj.get("id")
            cust_id = obj.get("customer")
            stripe_status = obj.get("status", "active")
            mapped_status = "active" if stripe_status in ("active", "trialing") else "inactive"
            meta = obj.get("metadata") or {}
            tier = meta.get("tier")
            updated = self.store.update_subscriber_by_stripe(
                stripe_subscription_id=sub_id,
                stripe_customer_id=cust_id,
                tier=tier if tier in ("shield", "quant") else None,
                status=mapped_status,
            )
            return {"status": "updated" if updated else "not_found"}

        if etype == "customer.subscription.deleted":
            sub_id = obj.get("id")
            cust_id = obj.get("customer")
            updated = self.store.update_subscriber_by_stripe(
                stripe_subscription_id=sub_id,
                stripe_customer_id=cust_id,
                status="canceled",
            )
            return {"status": "canceled" if updated else "not_found"}

        return {"status": "ignored", "event_type": etype}
