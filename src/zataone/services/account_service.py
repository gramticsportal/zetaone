"""Workspace user accounts and HS256 bearer token authentication.

Uses Python standard library PBKDF2-HMAC-SHA256 for password hashing and
HMAC-SHA256 JWT tokens so there are zero external auth dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from zataone.models.tenant import Tenant
from zataone.models.user import User
from zataone.services.api_key_service import APIKeyService

logger = logging.getLogger(__name__)

_PBKDF2_ITERATIONS = 310_000
_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 14  # 14 days
# Random per process: a constant here would be public and let anyone forge tokens.
_DEV_FALLBACK_SECRET = secrets.token_hex(32)


def _auth_secret() -> bytes:
    secret = (
        os.environ.get("ZATAONE_AUTH_SECRET")
        or os.environ.get("GRAMTICS_AUTH_SECRET")
        or os.environ.get("ZATAONE_ADMIN_SECRET")
        or ""
    ).strip()
    if not secret:
        if os.environ.get("K_SERVICE"):
            raise RuntimeError("ZATAONE_AUTH_SECRET must be set in production")
        secret = _DEV_FALLBACK_SECRET
    return secret.encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_s, salt_hex, dk_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def create_access_token(
    *,
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    email: str,
    role: str,
    ttl_seconds: int = _TOKEN_TTL_SECONDS,
) -> str:
    now = int(time.time())
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url_encode(
        json.dumps(
            {
                "sub": str(user_id),
                "tid": str(tenant_id),
                "email": email,
                "role": role,
                "iat": now,
                "exp": now + ttl_seconds,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(_auth_secret(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def verify_access_token(token: str) -> dict[str, Any] | None:
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected = hmac.new(_auth_secret(), signing_input, hashlib.sha256).digest()
        provided = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected, provided):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


# Checked when the account does not exist, so response time does not reveal which emails do.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


class AccountService:
    """Create workspaces, authenticate users, and serialize account state."""

    def signup(
        self,
        session: Session,
        *,
        email: str,
        password: str,
        workspace_name: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        norm_email = email.strip().lower()
        existing = session.query(User).filter(User.email == norm_email).first()
        if existing is not None:
            raise ValueError("An account with this email already exists.")

        tenant = Tenant(
            name=workspace_name.strip(),
            plan="free",
            monthly_check_limit=50,
            monthly_checks_used=0,
        )
        session.add(tenant)
        session.flush()

        user = User(
            tenant_id=tenant.id,
            email=norm_email,
            name=(name or "").strip() or None,
            password_hash=hash_password(password),
            role="owner",
            is_active=True,
        )
        session.add(user)
        try:
            session.flush()
        except IntegrityError as e:  # lost a race with another signup for the same email
            raise ValueError("An account with this email already exists.") from e

        raw_key, key_rec = APIKeyService().create_key(
            session, tenant_id=tenant.id, name="Default Workspace Key"
        )
        session.flush()

        token = create_access_token(
            user_id=user.id,
            tenant_id=tenant.id,
            email=user.email,
            role=user.role,
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "api_key": raw_key,
            "api_key_prefix": key_rec.prefix,
            "user": self.serialize_user(user),
            "workspace": self.serialize_tenant(tenant),
        }

    def login(self, session: Session, *, email: str, password: str) -> dict[str, Any] | None:
        norm_email = email.strip().lower()
        user = session.query(User).filter(User.email == norm_email).first()
        password_ok = verify_password(password, user.password_hash if user else _DUMMY_HASH)
        if user is None or not user.is_active or not password_ok:
            return None
        tenant = session.query(Tenant).filter(Tenant.id == user.tenant_id).first()
        if tenant is None:
            return None
        token = create_access_token(
            user_id=user.id,
            tenant_id=tenant.id,
            email=user.email,
            role=user.role,
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": self.serialize_user(user),
            "workspace": self.serialize_tenant(tenant),
        }

    @staticmethod
    def serialize_user(user: User) -> dict[str, Any]:
        return {
            "user_id": str(user.id),
            "tenant_id": str(user.tenant_id),
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        }

    @staticmethod
    def serialize_tenant(tenant: Tenant) -> dict[str, Any]:
        from zataone.services.billing_service import PLANS

        return {
            "tenant_id": str(tenant.id),
            "name": tenant.name,
            "plan": tenant.plan,
            "monthly_check_limit": int(tenant.monthly_check_limit or 50) if tenant.plan in PLANS else None,
            "monthly_checks_used": int(tenant.monthly_checks_used or 0),
            "stripe_connected": bool(tenant.stripe_customer_id),
        }
