"""Wallets: one per user and currency, plus one system funding wallet per currency."""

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
    Index,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from payflow.models.base import Base


class WalletKind(StrEnum):
    USER = "user"
    SYSTEM = "system"


class Wallet(Base):
    """`balance_minor` is a cached projection. The ledger entries are the source of truth."""

    __tablename__ = "wallets"
    __table_args__ = (
        UniqueConstraint("user_id", "currency", name="uq_wallets_user_id_currency"),
        # Target of the composite foreign key on ledger_entries.
        UniqueConstraint("id", "currency", name="uq_wallets_id_currency"),
        Index(
            "uq_wallets_system_currency",
            "kind",
            "currency",
            unique=True,
            postgresql_where=text("kind = 'system'"),
        ),
        CheckConstraint(
            "kind = 'system' OR balance_minor >= 0", name=conv("wallet_balance_non_negative")
        ),
        CheckConstraint(
            "(kind = 'system') = (user_id IS NULL)", name=conv("wallet_system_has_no_user")
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", name="fk_wallets_user_id_users")
    )
    kind: Mapped[WalletKind] = mapped_column(
        Enum(WalletKind, name="wallet_kind", values_callable=lambda e: [m.value for m in e])
    )
    currency: Mapped[str] = mapped_column(CHAR(3))
    balance_minor: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
