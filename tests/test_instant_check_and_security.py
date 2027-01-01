"""Tests for POST /api/v1/check/instant, tenant isolation, admin auth, and legacy route."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

src = Path(__file__).resolve().parent.parent / "src"
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from fastapi.testclient import TestClient

from zataone.api.auth import AuthContext, get_auth_context
from zataone.main import app


def test_instant_check_flags_prohibited_claim():
    client = TestClient(app)
    resp = client.post(
        "/api/v1/check/instant",
        json={
            "text": "Clinically proven to cure diabetes overnight with guaranteed results!",
            "platform": "meta",
            "include_virality": True,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["mode"] == "instant"
    assert data["platform"] == "meta"
    assert data["packs_evaluated"] > 0
    assert data["latency_ms"] >= 0
    assert len(data["violations"]) >= 1
    assert data["compliance_status"] in ("NON_COMPLIANT", "REVIEW_REQUIRED")
    assert "virality_index" in data


def test_instant_check_clears_plain_copy():
    client = TestClient(app)
    resp = client.post(
        "/api/v1/check/instant",
        json={
            "text": "Freshly roasted Arabica coffee beans delivered every Tuesday.",
            "platform": "google",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["platform"] == "google"
    assert data["violations"] == []
    assert data["compliance_status"] == "COMPLIANT"


def test_tenant_isolation_blocks_cross_tenant_asset_reads():
    tenant_a = uuid.uuid4()
    asset_id = uuid.uuid4()

    mock_session = MagicMock()
    mock_query = MagicMock()
    mock_filter_id = MagicMock()
    mock_filter_tenant = MagicMock()
    mock_filter_tenant.first.return_value = None
    mock_filter_id.filter.return_value = mock_filter_tenant
    mock_query.filter.return_value = mock_filter_id
    mock_session.query.return_value = mock_query

    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        tenant_id=tenant_a, api_key_id=uuid.uuid4(), authenticated=True
    )
    try:
        with patch("zataone.api.routes.get_session_factory") as mock_sf, patch(
            "zataone.api.routes.record_check_usage"
        ):
            mock_sf.return_value.return_value = mock_session
            client = TestClient(app)
            for path in (
                f"/api/v1/assets/{asset_id}",
                f"/api/v1/assets/{asset_id}/media",
                f"/api/v1/assets/{asset_id}/reviews",
                f"/api/v1/assets/{asset_id}/graph",
            ):
                resp = client.get(path)
                assert resp.status_code == 404, f"{path} returned {resp.status_code}"

            for path in (
                f"/api/v1/assets/{asset_id}/llm-final-review",
                f"/api/v1/assets/{asset_id}/virality-review",
            ):
                resp = client.post(path)
                assert resp.status_code == 404, f"{path} returned {resp.status_code}"
    finally:
        app.dependency_overrides.pop(get_auth_context, None)


def test_landing_and_legacy_routes_serve_html():
    client = TestClient(app)
    r_new = client.get("/", headers={"Accept": "text/html"})
    assert r_new.status_code == 200
    assert "Gramtics" in r_new.text
    assert "/legacy" in r_new.text or "home-legacy.html" in r_new.text

    r_legacy = client.get("/legacy")
    assert r_legacy.status_code == 200
    assert "Under Intelligence" in r_legacy.text


def test_health_claims_vertical_clears_lawful_wellness_and_rewrites_violation():
    client = TestClient(app)

    clean = client.post(
        "/api/v1/check/instant",
        json={
            "text": "Daily magnesium formula that supports healthy sleep and recovery.",
            "platform": "meta",
            "vertical": "health_claims",
        },
    )
    assert clean.status_code == 200, clean.text
    clean_data = clean.json()
    assert clean_data["vertical"] == "health_claims"
    assert clean_data["violations"] == []

    bad = client.post(
        "/api/v1/check/instant",
        json={
            "text": "Clinically proven to cure colds overnight — guaranteed results.",
            "platform": "meta",
            "vertical": "health_claims",
        },
    )
    assert bad.status_code == 200, bad.text
    bad_data = bad.json()
    assert len(bad_data["violations"]) >= 1
    rw = bad_data["suggested_rewrite"]
    assert rw["changed"] is True
    assert "cure" not in rw["rewritten_text"].lower() or "not intended" in rw["rewritten_text"].lower()
    assert rw["recommended_disclosure"]


def test_password_hash_and_jwt_roundtrip():
    from zataone.services.account_service import (
        create_access_token,
        hash_password,
        verify_access_token,
        verify_password,
    )

    h = hash_password("super-secret-pass")
    assert verify_password("super-secret-pass", h) is True
    assert verify_password("wrong-pass", h) is False

    uid, tid = uuid.uuid4(), uuid.uuid4()
    tok = create_access_token(user_id=uid, tenant_id=tid, email="founder@gramtics.com", role="owner")
    claims = verify_access_token(tok)
    assert claims is not None
    assert claims["sub"] == str(uid)
    assert claims["tid"] == str(tid)
    assert claims["email"] == "founder@gramtics.com"


def test_stripe_webhook_signature_verification(monkeypatch):
    import hashlib
    import hmac
    import time
    from zataone.services.billing_service import verify_stripe_webhook_signature

    secret = "whsec_test_12345"
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    payload = b'{"type":"checkout.session.completed"}'
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()

    assert verify_stripe_webhook_signature(payload, f"t={ts},v1={sig}") is True
    assert verify_stripe_webhook_signature(payload, f"t={ts},v1=bad") is False
