"""Usage limit notices waiting for Afterglow, and the single scan position (migration 049)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BIGINT, SMALLINT, VARCHAR, CheckConstraint, Date, Index, Numeric, UniqueConstraint
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import Mapped, mapped_column

from lumen.db import Base


class UsageLimitEvent(Base):
    __tablename__ = "usage_limit_events"

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(VARCHAR(24))
    subject_id: Mapped[str] = mapped_column(VARCHAR(64))
    period_start: Mapped[date] = mapped_column(Date)
    threshold: Mapped[int] = mapped_column(SMALLINT)
    # Empty: the managers of ``domain_id``.
    recipient_user_id: Mapped[str] = mapped_column(VARCHAR(64), server_default="")
    domain_id: Mapped[str | None] = mapped_column(VARCHAR(64))
    label: Mapped[str | None] = mapped_column(VARCHAR(100))
    used_credits: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    limit_credits: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    resets_at: Mapped[datetime | None] = mapped_column(DATETIME)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))

    __table_args__ = (
        UniqueConstraint("kind", "subject_id", "period_start", "threshold", "recipient_user_id",
                         name="uq_usage_limit_event"),
        Index("idx_usage_limit_event_pending", "acknowledged_at", "id"),
        Index("idx_usage_limit_event_created", "created_at"),
        CheckConstraint("threshold IN (80, 100)", name="ck_usage_limit_event_threshold"),
    )


class UsageLimitScan(Base):
    __tablename__ = "usage_limit_scan"

    id: Mapped[int] = mapped_column(SMALLINT, primary_key=True, autoincrement=False)
    lease_until: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    scanned_until: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
