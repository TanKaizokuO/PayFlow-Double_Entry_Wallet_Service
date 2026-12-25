"""The `idempotency_keys` table."""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from payflow.models.base import Base


class IdempotencyStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="idem_key_unique_per_user"),
        CheckConstraint("char_length(key) BETWEEN 1 AND 255", name=conv("idem_key_length")),
        CheckConstraint(
            "status <> 'completed' OR (response_status IS NOT NULL AND response_body IS NOT NULL)",
            name=conv("idem_completed_has_response"),
        ),
        Index("ix_idempotency_keys_status_locked_at", "status", "locked_at"),
        Index("ix_idempotency_keys_expires_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", name="fk_idempotency_keys_user_id_users")
    )
    key: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(Text)
    # The route template, not the raw path: `/v1/wallets/{id}/topup`.
    path: Mapped[str] = mapped_column(Text)
    request_hash: Mapped[str] = mapped_column(CHAR(64))
    status: Mapped[IdempotencyStatus] = mapped_column(
        Enum(
            IdempotencyStatus,
            name="idempotency_status",
            values_callable=lambda members: [member.value for member in members],
        )
    )
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # No foreign key: `transactions.idempotency_key_id` is the enforced direction.
    transaction_id: Mapped[UUID | None] = mapped_column(Uuid)
    attempt: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
