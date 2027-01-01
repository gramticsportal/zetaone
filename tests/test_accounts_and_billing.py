"""Signup gating, rate limits, plan enforcement, schema upgrade, and rewrite honesty.

Database tests need ZATAONE_TEST_PG_URL: a Postgres server URL whose role may create
databases. They create and drop their own, and never touch DATABASE_URL.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from zataone.main import app
from zataone.models import Tenant
from zataone.services import rate_limit
from zataone.services.account_service import AccountService
from zataone.services.billing_service import QuotaExceededError, record_check_usage
from zataone.services.rewrite_service import suggest_compliant_rewrite

ROOT = Path(__file__).resolve().parent.parent
PG_URL = os.environ.get("ZATAONE_TEST_PG_URL", "").strip()
needs_pg = pytest.mark.skipif(not PG_URL, reason="ZATAONE_TEST_PG_URL not set")


@pytest.fixture(autouse=True)
def _fresh_limiters():
    limiters = (
        rate_limit.signup_limiter,
        rate_limit.login_ip_limiter,
        rate_limit.login_email_limiter,
        rate_limit.public_check_limiter,
    )
    for lim in limiters:
        lim.reset()
    yield
    for lim in limiters:
        lim.reset()


# --- signup and rate limits -------------------------------------------------

SIGNUP = {"email": "a@example.com", "password": "correct-horse", "workspace_name": "W"}


def test_signup_is_closed_on_cloud_run_until_enabled(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "zataone-api")
    monkeypatch.delenv("ZATAONE_ALLOW_SIGNUP", raising=False)
    r = TestClient(app).post("/auth/signup", json=SIGNUP)
    assert r.status_code == 403


def test_signup_and_login_are_rate_limited(monkeypatch):
    monkeypatch.setenv("ZATAONE_ALLOW_SIGNUP", "1")
    monkeypatch.setattr(AccountService, "signup", lambda *a, **k: (_ for _ in ()).throw(ValueError("taken")))
    monkeypatch.setattr(AccountService, "login", lambda *a, **k: None)
    c = TestClient(app)
    codes = [c.post("/auth/signup", json=SIGNUP).status_code for _ in range(6)]
    assert codes == [409] * 5 + [429]
    codes = [c.post("/auth/login", json={"email": "a@example.com", "password": "x"}).status_code for _ in range(11)]
    assert codes == [401] * 10 + [429]


def test_public_instant_check_is_rate_limited(monkeypatch):
    monkeypatch.setenv("ZATAONE_PUBLIC_INSTANT_CHECK", "1")
    monkeypatch.setattr(rate_limit.public_check_limiter, "limit", 1)
    c = TestClient(app)
    body = {"text": "Fresh bread daily."}
    assert c.post("/check/instant", json=body).status_code == 200
    r = c.post("/check/instant", json=body)
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


def test_client_ip_ignores_spoofed_forwarded_for(monkeypatch):
    class Req:
        headers = {"x-forwarded-for": "6.6.6.6, 203.0.113.9"}
        client = type("C", (), {"host": "10.0.0.1"})()

    monkeypatch.setenv("K_SERVICE", "zataone-api")
    monkeypatch.delenv("ZATAONE_TRUSTED_PROXY_HOPS", raising=False)
    assert rate_limit.client_ip(Req()) == "203.0.113.9"
    monkeypatch.delenv("K_SERVICE")
    assert rate_limit.client_ip(Req()) == "10.0.0.1"


def test_limiter_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(rate_limit, "_MAX_KEYS", 3)
    lim = rate_limit.RateLimiter(limit=1, window_s=60)
    for i in range(20):
        lim.check(str(i))
    assert len(lim._hits) <= 3
    with pytest.raises(HTTPException):
        lim.check("19")


def test_paid_routes_are_metered():
    from zataone.api.routes import _metered_auth, router

    paid = {
        "/assets", "/assets/image", "/assets/document", "/assets/audio",
        "/assets/{asset_id}/llm-final-review", "/assets/{asset_id}/virality-review",
    }
    metered = {
        r.path for r in router.routes
        if "POST" in r.methods and any(d.call is _metered_auth for d in r.dependant.dependencies)
    }
    assert metered == paid


# --- rewrites ---------------------------------------------------------------


@pytest.mark.parametrize(
    "copy,expected",
    [
        ("FDA approved supplement for daily use.", "Supplement for daily use."),
        ("Guaranteed returns, risk free investment!", "Make [product name] part of your daily routine. [add a claim you can prove]"),
        ("Cures cancer.", "Make [product name] part of your daily routine. [add a claim you can prove]"),
        ("Clinically proven to cure colds overnight — guaranteed results.",
         "Make [product name] part of your daily routine. [add a claim you can prove]"),
        ("Guaranteed weight loss in 7 days — no diet, no exercise.",
         "Try [product name] alongside a balanced diet and regular exercise. [add a claim you can prove]"),
        ("Our serum heals acne. Results guaranteed. Shop now.", "Our serum [add a claim you can prove]. Shop now."),
        ("Lose 20 pounds in 2 weeks with our daily pill", "[add a claim you can prove] with our daily pill"),
        ("0% APR forever, no credit check required.",
         "[state the actual APR, promotional period and terms], [state your actual eligibility requirements]."),
    ],
)
def test_rewrites_delete_or_prompt(copy, expected):
    out = suggest_compliant_rewrite(copy, [{"category_id": "health"}])
    assert out["rewritten_text"] == expected
    assert out["needs_input"] is ("[" in expected)
    assert out["review_note"]


def test_timeframe_is_removed_only_when_flagged():
    copy = "Smoother skin in 3 days. Ships in 2 days."
    out = suggest_compliant_rewrite(copy, [{"category_id": "health", "matched_text": "in 3 days"}])
    assert out["rewritten_text"] == "Smoother skin. Ships in 2 days."


@pytest.mark.parametrize(
    "copy",
    [
        "Guaranteed weight loss in 7 days — no diet, no exercise.",
        "Clinically proven to cure colds overnight — guaranteed results.",
        "Lose 20 pounds in 2 weeks with our FDA approved pill",
    ],
)
def test_suggested_ad_is_not_itself_rejected(copy):
    client = TestClient(app)
    draft = client.post("/check/instant", json={"text": copy}).json()["suggested_rewrite"]["rewritten_text"]
    again = client.post("/check/instant", json={"text": draft}).json()
    assert again["violations"] == [], draft


@pytest.mark.parametrize(
    "copy,phrase",
    [
        ("Clinically proven to cure colds overnight.", "cure colds"),
        ("Our serum heals acne. Shop now.", "heals acne"),
        ("Gets rid of your seasonal allergies!", "Gets rid of your seasonal allergies"),
        ("Lose weight with our FDA approved pill", "FDA approved"),
        ("FDA-approved supplement for daily use.", "FDA-approved"),
    ],
)
def test_cure_and_fda_claims_are_flagged(copy, phrase):
    found = TestClient(app).post("/check/instant", json={"text": copy, "vertical": "health_claims"}).json()
    assert phrase in {v["matched_text"] for v in found["violations"]}
    assert phrase.lower() not in found["suggested_rewrite"]["rewritten_text"].lower()


@pytest.mark.parametrize(
    "copy",
    [
        "Ask for our FDA approved option when prescribed by a licensed professional.",
        "Hand-cured meats, served cold.",
        "Healthy treats for cold days.",
    ],
)
def test_cure_and_fda_rules_ignore_lawful_copy(copy):
    found = TestClient(app).post("/check/instant", json={"text": copy, "vertical": "health_claims"}).json()
    hits = [v for v in found["violations"] if v["canonical_id"] == "health.disease_cure_treatment_claims"]
    assert hits == []


def test_rewrite_rules_never_assert_new_facts():
    from zataone.services.rewrite_service import _REWRITE_RULES

    for _, replacement, _ in _REWRITE_RULES:
        assert replacement == "" or (replacement.startswith("[") and replacement.endswith("]"))


# --- database ---------------------------------------------------------------


@pytest.fixture
def pg_db():
    """URL of a new empty database, dropped afterwards."""
    name = f"zt_{uuid.uuid4().hex[:12]}"
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE DATABASE {name}"))
    yield make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


def _alembic(url: str, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(ROOT / "src")}
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]


@needs_pg
def test_upgrade_works_on_a_fresh_database(pg_db):
    _alembic(pg_db, "upgrade", "head")
    engine = create_engine(pg_db)
    with Session(engine) as s:
        assert s.query(Tenant).count() == 0
    engine.dispose()


@needs_pg
@pytest.mark.parametrize("users_table_exists", [False, True])
def test_upgrade_works_on_a_database_that_predates_billing(pg_db, users_table_exists):
    _alembic(pg_db, "upgrade", "head")
    _alembic(pg_db, "downgrade", "0001_initial_schema")
    engine = create_engine(pg_db)
    tid = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text("DROP TABLE alembic_version"))  # created by create_all_tables, never stamped
        c.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (:i, 'customer', now())"), {"i": tid})
        assert not c.execute(text("SELECT to_regclass('users')")).scalar()
    if users_table_exists:
        from zataone.models import User

        User.__table__.create(engine)
    _alembic(pg_db, "upgrade", "head")
    with Session(engine) as s:
        assert s.get(Tenant, tid).plan == "unmetered"
        # The previous release keeps working during rollout: it inserts without the new columns.
        s.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (:i, 'old', now())"), {"i": uuid.uuid4()})
        s.commit()
    engine.dispose()


@needs_pg
def test_signup_login_and_plan_limit(pg_db, monkeypatch):
    monkeypatch.delenv("ZATAONE_ENFORCE_BILLING_LIMITS", raising=False)
    _alembic(pg_db, "upgrade", "head")
    engine = create_engine(pg_db)
    svc = AccountService()
    with Session(engine) as s:
        out = svc.signup(s, email="A@Example.com", password="correct-horse", workspace_name="W")
        s.commit()
        assert out["workspace"]["plan"] == "free"
        with pytest.raises(ValueError):
            svc.signup(s, email="a@example.com", password="correct-horse", workspace_name="W")
        assert svc.login(s, email="a@example.com", password="correct-horse")
        assert svc.login(s, email="a@example.com", password="wrong") is None
        assert svc.login(s, email="nobody@example.com", password="wrong") is None

        free = s.get(Tenant, uuid.UUID(out["workspace"]["tenant_id"]))
        free.monthly_checks_used = 49
        assert record_check_usage(s, free.id)["remaining"] == 0
        with pytest.raises(QuotaExceededError):
            record_check_usage(s, free.id)

        legacy = Tenant(name="customer", monthly_checks_used=5000)
        s.add(legacy)
        s.flush()
        assert record_check_usage(s, legacy.id)["limit"] is None
    engine.dispose()
