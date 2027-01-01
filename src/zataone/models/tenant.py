# zataone tenant model

from __future__ import annotations
import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import UUID

from zataone.storage.database import Base


class Tenant(Base):
    """Tenant / Workspace model for multi-tenancy and SaaS billing."""

    __tablename__ = "tenants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    # "unmetered" (pre-billing and admin-created workspaces) has no monthly cap.
    plan = Column(String(32), nullable=False, default="unmetered")
    stripe_customer_id = Column(String(255), nullable=True, index=True)
    stripe_subscription_id = Column(String(255), nullable=True)
    monthly_check_limit = Column(Integer, nullable=False, default=50)
    monthly_checks_used = Column(Integer, nullable=False, default=0)
    billing_period_start = Column(DateTime, nullable=False, default=datetime.utcnow)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
