"""SaaS plans, per-workspace usage metering, and Stripe checkout/webhook integration."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from zataone.models.tenant import Tenant

logger = logging.getLogger(__name__)

PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "id": "free",
        "name": "Starter",
        "price_usd": 0,
        "monthly_check_limit": 50,
        "features": [
            "50 instant ad checks / month",
            "Chrome Extension (Meta, Google, TikTok)",
            "FTC & FDA Health & Claims rules",
            "Suggested edits for flagged copy",
        ],
    },
    "pro": {
        "id": "pro",
        "name": "Pro",
        "price_usd": 99,
        "monthly_check_limit": 1000,
        "stripe_price_env": "STRIPE_PRICE_PRO",
        "features": [
            "1,000 ad & image checks / month",
            "PolicyLens full multimodal review",
            "Suggested edits for flagged copy",
            "Printable Compliance Certificates",
        ],
    },
    "team": {
        "id": "team",
        "name": "Agency / Team",
        "price_usd": 349,
        "monthly_check_limit": 10000,
        "stripe_price_env": "STRIPE_PRICE_TEAM",
        "features": [
            "10,000 checks / month",
            "ReviewLens team sign-off queue",
            "Multi-seat workspace & API keys",
            "Audit exports & webhook notifications",
        ],
    },
}


class QuotaExceededError(Exception):
    """Raised when a workspace exhausts its monthly check allowance."""


def _enforce_limits() -> bool:
    """On by default; set ZATAONE_ENFORCE_BILLING_LIMITS=0 to count usage without blocking."""
    return os.environ.get("ZATAONE_ENFORCE_BILLING_LIMITS", "").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def record_check_usage(session: Session, tenant_id: uuid.UUID | None) -> dict[str, Any] | None:
    """Increment monthly check counter for a tenant; resets every 30 days."""
    if tenant_id is None:
        return None
    # Lock the row so concurrent requests cannot all pass the check on the last credit.
    tenant = session.query(Tenant).filter(Tenant.id == tenant_id).with_for_update().first()
    if tenant is None:
        return None

    now = datetime.utcnow()
    if tenant.billing_period_start is None or (now - tenant.billing_period_start) >= timedelta(days=30):
        tenant.billing_period_start = now
        tenant.monthly_checks_used = 0

    limit = int(tenant.monthly_check_limit or 50)
    used = int(tenant.monthly_checks_used or 0)
    metered = tenant.plan in PLANS
    if metered and _enforce_limits() and used >= limit:
        raise QuotaExceededError(
            f"Monthly plan limit reached ({used}/{limit} checks). Upgrade in Billing to continue."
        )

    tenant.monthly_checks_used = used + 1
    session.flush()
    return {
        "plan": tenant.plan,
        "used": tenant.monthly_checks_used,
        "limit": limit if metered else None,
        "remaining": max(0, limit - tenant.monthly_checks_used) if metered else None,
    }


def create_stripe_checkout_session(
    *,
    tenant: Tenant,
    plan_id: str,
    customer_email: str | None,
    success_url: str,
    cancel_url: str,
) -> dict[str, Any]:
    """Create a Stripe Checkout Session via REST API (no extra SDK required)."""
    plan = PLANS.get(plan_id)
    if not plan or plan_id == "free":
        raise ValueError("Choose a paid plan: 'pro' or 'team'.")

    secret_key = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    price_id = (os.environ.get(plan.get("stripe_price_env", "")) or "").strip()
    if not secret_key or not price_id:
        raise RuntimeError(
            "Stripe is not configured yet. Set STRIPE_SECRET_KEY and "
            f"{plan.get('stripe_price_env')} in your environment to enable self-serve checkout."
        )

    form: dict[str, str] = {
        "mode": "subscription",
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": str(tenant.id),
        "metadata[tenant_id]": str(tenant.id),
        "metadata[plan_id]": plan_id,
    }
    if tenant.stripe_customer_id:
        form["customer"] = tenant.stripe_customer_id
    elif customer_email:
        form["customer_email"] = customer_email

    resp = httpx.post(
        "https://api.stripe.com/v1/checkout/sessions",
        data=form,
        auth=(secret_key, ""),
        timeout=15.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Stripe API error ({resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    return {"checkout_url": data.get("url"), "session_id": data.get("id")}


def verify_stripe_webhook_signature(payload: bytes, sig_header: str | None) -> bool:
    """Verify Stripe-Signature header (t=...,v1=...) using HMAC-SHA256."""
    secret = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret or not sig_header:
        return False
    parts: dict[str, list[str]] = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
    ts = (parts.get("t") or [""])[0]
    sigs = parts.get("v1") or []
    if not ts or not sigs:
        return False
    try:
        if abs(int(time.time()) - int(ts)) > 300:
            return False
    except ValueError:
        return False

    signed_payload = f"{ts}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def apply_stripe_event(session: Session, event: dict[str, Any]) -> dict[str, Any]:
    """Update Tenant plan & limits from verified Stripe webhook events."""
    etype = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}

    if etype == "checkout.session.completed":
        meta = obj.get("metadata") or {}
        tid = meta.get("tenant_id") or obj.get("client_reference_id")
        plan_id = meta.get("plan_id") or "pro"
        if tid and plan_id in PLANS:
            try:
                tenant = session.query(Tenant).filter(Tenant.id == uuid.UUID(str(tid))).first()
            except ValueError:
                tenant = None
            if tenant is not None:
                tenant.plan = plan_id
                tenant.monthly_check_limit = int(PLANS[plan_id]["monthly_check_limit"])
                if obj.get("customer"):
                    tenant.stripe_customer_id = str(obj["customer"])
                if obj.get("subscription"):
                    tenant.stripe_subscription_id = str(obj["subscription"])
                session.flush()
                return {"updated": True, "tenant_id": str(tenant.id), "plan": tenant.plan}

    if etype == "customer.subscription.deleted":
        sub_id = obj.get("id")
        cust_id = obj.get("customer")
        tenant = None
        if sub_id:
            tenant = session.query(Tenant).filter(Tenant.stripe_subscription_id == str(sub_id)).first()
        if tenant is None and cust_id:
            tenant = session.query(Tenant).filter(Tenant.stripe_customer_id == str(cust_id)).first()
        if tenant is not None:
            tenant.plan = "free"
            tenant.monthly_check_limit = int(PLANS["free"]["monthly_check_limit"])
            tenant.stripe_subscription_id = None
            session.flush()
            return {"updated": True, "tenant_id": str(tenant.id), "plan": "free"}

    return {"updated": False, "event_type": etype}
