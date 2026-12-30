"""Initial baseline schema from SQLAlchemy ORM models.

Existing databases created via scripts/init_db.py + legacy SQL files can stamp
directly to this revision with:
    alembic stamp 0001_initial_schema

Fresh databases can bootstrap all tables with:
    alembic upgrade head

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op

from zataone.models import (  # noqa: F401 - register ORM models
    APIKey,
    Asset,
    AuditEvent,
    Evidence,
    ReviewDecision,
    Signal,
    Tenant,
    Verdict,
    Violation,
    Webhook,
)
from zataone.storage.database import Base

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
