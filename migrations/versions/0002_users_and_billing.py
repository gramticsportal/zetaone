"""Add users table and SaaS billing columns on tenants.

Revision ID: 0002_users_and_billing
Revises: 0001_initial_schema
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_users_and_billing"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("plan", sa.String(length=32), nullable=False, server_default="free"))
    op.add_column("tenants", sa.Column("stripe_customer_id", sa.String(length=255), nullable=True))
    op.add_column("tenants", sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True))
    op.add_column("tenants", sa.Column("monthly_check_limit", sa.Integer(), nullable=False, server_default="50"))
    op.add_column("tenants", sa.Column("monthly_checks_used", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("tenants", sa.Column("billing_period_start", sa.DateTime(), nullable=False, server_default=sa.func.now()))
    op.create_index("ix_tenants_stripe_customer_id", "tenants", ["stripe_customer_id"])

    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False, unique=True),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False, server_default="owner"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_index("ix_users_tenant_id", "users", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_users_tenant_id", table_name="users")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
    op.drop_index("ix_tenants_stripe_customer_id", table_name="tenants")
    for col in (
        "billing_period_start",
        "monthly_checks_used",
        "monthly_check_limit",
        "stripe_subscription_id",
        "stripe_customer_id",
        "plan",
    ):
        op.drop_column("tenants", col)
