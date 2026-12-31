"""Workspace authentication (/auth/*) and Stripe billing (/billing/*) routes."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from zataone.api.auth import AuthContext, get_auth_context
from zataone.models.tenant import Tenant
from zataone.models.user import User
from zataone.services.account_service import AccountService
from zataone.services.billing_service import (
    PLANS,
    apply_stripe_event,
    create_stripe_checkout_session,
    verify_stripe_webhook_signature,
)
from zataone.services.rate_limit import (
    client_ip,
    login_email_limiter,
    login_ip_limiter,
    signup_limiter,
)
from zataone.storage.database import get_session_factory

logger = logging.getLogger(__name__)

router = APIRouter(tags=["accounts & billing"])

_accounts = AccountService()


def _signup_open() -> bool:
    """Public signup hands out an API key, so on Cloud Run it stays closed until switched on."""
    v = os.environ.get("ZATAONE_ALLOW_SIGNUP", "").strip().lower()
    if v:
        return v in ("1", "true", "yes", "on")
    return not os.environ.get("K_SERVICE")


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    workspace_name: str = Field(..., min_length=1, max_length=255)
    name: str | None = Field(None, max_length=255)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class CheckoutRequest(BaseModel):
    plan_id: str = Field(..., description="Paid plan: pro | team")
    success_url: str | None = Field(None, max_length=1024)
    cancel_url: str | None = Field(None, max_length=1024)


@router.post("/auth/signup", status_code=201)
def post_signup(body: SignupRequest, request: Request) -> dict[str, Any]:
    """Create a Gramtics workspace + owner account and return a bearer token + API key."""
    if not _signup_open():
        raise HTTPException(status_code=403, detail="Self-serve signup is not open yet.")
    signup_limiter.check(client_ip(request))
    if "@" not in body.email or "." not in body.email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    session = get_session_factory()()
    try:
        out = _accounts.signup(
            session,
            email=body.email,
            password=body.password,
            workspace_name=body.workspace_name,
            name=body.name,
        )
        session.commit()
        return out
    except ValueError as e:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        session.rollback()
        logger.exception("signup failed")
        raise HTTPException(status_code=500, detail="Could not create the account.") from e
    finally:
        session.close()


@router.post("/auth/login")
def post_login(body: LoginRequest, request: Request) -> dict[str, Any]:
    """Authenticate with email + password and receive a bearer token."""
    login_ip_limiter.check(client_ip(request))
    login_email_limiter.check(body.email.strip().lower())
    session = get_session_factory()()
    try:
        out = _accounts.login(session, email=body.email, password=body.password)
        if out is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )
        return out
    finally:
        session.close()


@router.get("/auth/me")
def get_me(auth: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Return current authenticated user + workspace/plan summary."""
    if not auth.authenticated or auth.tenant_id is None:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    session = get_session_factory()()
    try:
        tenant = session.query(Tenant).filter(Tenant.id == auth.tenant_id).first()
        user = session.query(User).filter(User.id == auth.user_id).first() if auth.user_id else None
        return {
            "authenticated": True,
            "user": _accounts.serialize_user(user) if user else None,
            "workspace": _accounts.serialize_tenant(tenant) if tenant else None,
        }
    finally:
        session.close()


@router.get("/billing/plans")
def get_billing_plans() -> dict[str, Any]:
    """Public pricing & plan limits."""
    return {
        "plans": list(PLANS.values()),
        "stripe_configured": bool(
            (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
            and (os.environ.get("STRIPE_PRICE_PRO") or "").strip()
        ),
    }


@router.get("/billing/status")
def get_billing_status(auth: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Current workspace plan and monthly check usage."""
    if auth.tenant_id is None:
        return {
            "plan": "free",
            "monthly_check_limit": 50,
            "monthly_checks_used": 0,
            "authenticated": False,
        }
    session = get_session_factory()()
    try:
        tenant = session.query(Tenant).filter(Tenant.id == auth.tenant_id).first()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        return {
            **_accounts.serialize_tenant(tenant),
            "authenticated": auth.authenticated,
        }
    finally:
        session.close()


@router.post("/billing/checkout")
def post_billing_checkout(
    body: CheckoutRequest,
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Create a Stripe Checkout URL to upgrade the authenticated workspace."""
    if not auth.authenticated or auth.tenant_id is None:
        raise HTTPException(status_code=401, detail="Sign in first to upgrade your workspace.")
    session = get_session_factory()()
    try:
        tenant = session.query(Tenant).filter(Tenant.id == auth.tenant_id).first()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        origin = str(request.base_url).rstrip("/")
        try:
            return create_stripe_checkout_session(
                tenant=tenant,
                plan_id=body.plan_id.strip().lower(),
                customer_email=auth.email,
                success_url=body.success_url or f"{origin}/?upgraded=1",
                cancel_url=body.cancel_url or f"{origin}/?upgrade_cancelled=1",
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
    finally:
        session.close()


@router.post("/billing/webhook")
async def post_billing_webhook(
    request: Request,
    stripe_signature: str | None = Header(None, alias="Stripe-Signature"),
) -> dict[str, Any]:
    """Stripe webhook endpoint for subscription lifecycle events."""
    raw = await request.body()
    if not verify_stripe_webhook_signature(raw, stripe_signature):
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature.")
    try:
        event = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from e

    session = get_session_factory()()
    try:
        res = apply_stripe_event(session, event)
        session.commit()
        return {"received": True, **res}
    except Exception as e:
        session.rollback()
        logger.exception("stripe webhook failed")
        raise HTTPException(status_code=500, detail="Webhook processing failed.") from e
    finally:
        session.close()
