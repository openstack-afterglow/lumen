"""Per-minute and per-hour request and token rates of inference calls; content-free."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BIGINT, VARCHAR, CheckConstraint, Index
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import Mapped, mapped_column

from lumen.db import Base


class ChatUsageRate(Base):
    __tablename__ = "chat_usage_rates"

    grain: Mapped[str] = mapped_column(VARCHAR(6), primary_key=True)
    bucket_start: Mapped[datetime] = mapped_column(DATETIME, primary_key=True)
    user_id: Mapped[str] = mapped_column(VARCHAR(64), primary_key=True, server_default="")
    payer_domain_id: Mapped[str] = mapped_column(VARCHAR(64), primary_key=True, server_default="")
    project_id: Mapped[str] = mapped_column(VARCHAR(64), primary_key=True, server_default="")
    api_key_id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=False, server_default="0")
    model_name: Mapped[str] = mapped_column(VARCHAR(190), primary_key=True, server_default="")
    source: Mapped[str] = mapped_column(VARCHAR(10), primary_key=True)
    outcome: Mapped[str] = mapped_column(VARCHAR(16), primary_key=True)
    requests: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default="0")
    input_tokens: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default="0")
    cached_input_tokens: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default="0")
    output_tokens: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default="0")

    __table_args__ = (
        Index("idx_usage_rates_user", "user_id", "grain", "bucket_start"),
        Index("idx_usage_rates_payer_domain", "payer_domain_id", "grain", "bucket_start"),
        Index("idx_usage_rates_api_key", "api_key_id", "grain", "bucket_start"),
        CheckConstraint("grain IN ('minute', 'hour')", name="ck_usage_rates_grain"),
        CheckConstraint("outcome IN ('success', 'lumen_limited', 'provider_limited', 'error')",
                        name="ck_usage_rates_outcome"),
    )
