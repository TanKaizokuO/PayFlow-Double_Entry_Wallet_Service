"""Per-minute rate limit aggregates, written by the worker only."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from payflow.models.base import Base


class RateLimitMetric(Base):
    __tablename__ = "rate_limit_metrics"
    __table_args__ = (
        UniqueConstraint(
            "window_start", "route", "role", name="uq_rate_limit_metrics_window_route_role"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    route: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    allowed: Mapped[int] = mapped_column(BigInteger)
    rejected: Mapped[int] = mapped_column(BigInteger)
