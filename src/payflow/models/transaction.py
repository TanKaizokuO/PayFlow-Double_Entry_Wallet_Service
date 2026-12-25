"""Transactions: one logical money movement. Only its status fields ever change."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from payflow.models.base import Base


class TransactionKind(StrEnum):
    TOPUP = "topup"
    TRANSFER = "transfer"
    REVERSAL = "reversal"


class TransactionStatus(StrEnum):
    PENDING = "pending"
    POSTED = "posted"
    FAILED = "failed"
    REVERSED = "reversed"


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("reverses_transaction_id", name="uq_transactions_reverses_transaction_id"),
        # Created by migration 0004: at most one posting per idempotency key.
        UniqueConstraint("idempotency_key_id", name="uq_transactions_idempotency_key_id"),
        CheckConstraint("amount_minor > 0", name=conv("transaction_amount_positive")),
        CheckConstraint("from_wallet_id <> to_wallet_id", name=conv("transaction_wallets_differ")),
        CheckConstraint(
            "(kind = 'reversal') = (reverses_transaction_id IS NOT NULL)",
            name=conv("transaction_reversal_has_original"),
        ),
        CheckConstraint(
            "(status = 'reversed') = (reversed_by IS NOT NULL)",
            name=conv("transaction_reversed_has_reversal"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[TransactionKind] = mapped_column(
        Enum(
            TransactionKind, name="transaction_kind", values_callable=lambda e: [m.value for m in e]
        )
    )
    status: Mapped[TransactionStatus] = mapped_column(
        Enum(
            TransactionStatus,
            name="transaction_status",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    initiated_by: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", name="fk_transactions_initiated_by_users")
    )
    from_wallet_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("wallets.id", name="fk_transactions_from_wallet_id_wallets")
    )
    to_wallet_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("wallets.id", name="fk_transactions_to_wallet_id_wallets")
    )
    reverses_transaction_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("transactions.id", name="fk_transactions_reverses_transaction_id_transactions"),
    )
    reversed_by: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("transactions.id", name="fk_transactions_reversed_by_transactions")
    )
    failure_code: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey(
            "idempotency_keys.id",
            name="fk_transactions_idempotency_key_id_idempotency_keys",
            ondelete="SET NULL",
        ),
    )
