"""Ledger entries: append-only, the source of truth for every balance."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from payflow.models.base import Base


class LedgerEntry(Base):
    """One signed amount on one wallet. The entries of a transaction sum to zero."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        # An entry can only carry the currency of its wallet.
        ForeignKeyConstraint(
            ["wallet_id", "currency"],
            ["wallets.id", "wallets.currency"],
            name="fk_ledger_entries_wallet_id_currency_wallets",
        ),
        CheckConstraint("amount_minor <> 0", name=conv("ledger_entry_amount_non_zero")),
        Index("ix_ledger_entries_transaction_id", "transaction_id"),
        # Serves the wallet history: filter and keyset order in one index (migration 0008).
        Index(
            "ix_ledger_entries_wallet_created_id",
            "wallet_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    transaction_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("transactions.id", name="fk_ledger_entries_transaction_id_transactions"),
    )
    wallet_id: Mapped[UUID] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(CHAR(3))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
