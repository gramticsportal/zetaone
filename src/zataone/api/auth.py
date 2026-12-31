# zataone request authentication (Bearer JWT + X-API-Key)

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

from fastapi import Header, HTTPException, status

from zataone.services.account_service import verify_access_token
from zataone.services.api_key_service import APIKeyService
from zataone.storage.database import get_session_factory


def _auth_enabled() -> bool:
    """
    Auth is ON when ZATAONE_AUTH_ENABLED=1, or when running on Cloud Run (K_SERVICE set)
    and ZATAONE_AUTH_ENABLED is not explicitly disabled.
    Off by default in local dev (no K_SERVICE, no explicit flag).
    """
    v = os.environ.get("ZATAONE_AUTH_ENABLED", "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    # Auto-enable on Cloud Run.
    return bool(os.environ.get("K_SERVICE", "").strip())


@dataclass
class AuthContext:
    """Resolved auth state injected into route handlers."""

    tenant_id: uuid.UUID | None
    api_key_id: uuid.UUID | None
    authenticated: bool
    user_id: uuid.UUID | None = None
    email: str | None = None
    role: str | None = None


_svc = APIKeyService()


def _parse_bearer_header(authorization: str | None) -> AuthContext | None:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    claims = verify_access_token(parts[1])
    if claims is None:
        return None
    try:
        return AuthContext(
            tenant_id=uuid.UUID(str(claims["tid"])),
            api_key_id=None,
            authenticated=True,
            user_id=uuid.UUID(str(claims["sub"])),
            email=claims.get("email"),
            role=claims.get("role"),
        )
    except (KeyError, ValueError):
        return None


def get_auth_context(
    authorization: str | None = Header(None, alias="Authorization"),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
) -> AuthContext:
    """
    FastAPI dependency. Accepts either:
      - Authorization: Bearer <workspace_jwt> (web app / Chrome extension sign-in)
      - X-API-Key: <raw_api_key> (programmatic API / enterprise integrations)

    When auth is disabled (local dev): still honors valid Bearer tokens if provided,
    otherwise passes through using optional X-Tenant-ID header.
    """
    # 1. Bearer token always takes precedence when present.
    if authorization and authorization.strip().lower().startswith("bearer "):
        ctx = _parse_bearer_header(authorization)
        if ctx is not None:
            return ctx
        if _auth_enabled():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # 2. Local dev passthrough when auth is not enforced and no API key was supplied.
    if not _auth_enabled() and not x_api_key:
        tid: uuid.UUID | None = None
        if x_tenant_id:
            try:
                tid = uuid.UUID(x_tenant_id)
            except ValueError:
                pass
        return AuthContext(tenant_id=tid, api_key_id=None, authenticated=False)

    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization Bearer token or X-API-Key header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    session = get_session_factory()()
    try:
        record = _svc.validate_key(session, x_api_key)
        session.commit()
    finally:
        session.close()

    if record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired API key.",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    return AuthContext(
        tenant_id=record.tenant_id,
        api_key_id=record.id,
        authenticated=True,
    )
