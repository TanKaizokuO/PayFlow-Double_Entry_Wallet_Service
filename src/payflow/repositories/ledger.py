"""Transactions and ledger entries."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    Row,
    Table,
    exists,
    insert,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.ledger import LedgerEntry
from payflow.models.transaction import Transaction, TransactionKind, TransactionStatus
from payflow.models.wallet import Wallet

__all__ = [
    "EntryDraft",
    "EntryRow",
    "TransactionKind",
    "TransactionRow",
    "TransactionStatus",
    "WalletTransactionRow",
    "entries_for_transaction",
    "get_transaction",
    "insert_entries",
    "insert_transaction",
    "is_participant",
    "list_wallet_transactions",
    "lock_transaction",
    "transaction_for_idempotency_key",
    "update_status",
]

transactions = cast(Table, Transaction.__table__)
entries = cast(Table, LedgerEntry.__table__)
wallets = cast(Table, Wallet.__table__)


@dataclass(frozen=True, slots=True)
class TransactionRow:
    id: UUID
    kind: TransactionKind
    status: TransactionStatus
    amount_minor: int
    currency: str
    initiated_by: UUID
    from_wallet_id: UUID
    to_wallet_id: UUID
    reverses_transaction_id: UUID | None
    reversed_by: UUID | None
    failure_code: str | None
    request_id: str | None
    created_at: datetime
    updated_at: datetime
    idempotency_key_id: UUID | None


@dataclass(frozen=True, slots=True)
class EntryDraft:
    wallet_id: UUID
    amount_minor: int


@dataclass(frozen=True, slots=True)
class EntryRow:
    id: int
    transaction_id: UUID
    wallet_id: UUID
    currency: str
    amount_minor: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class WalletTransactionRow:
    """A transaction seen from one wallet, with the signed amount of that wallet's entry."""

    transaction: TransactionRow
    entry_id: int
    entry_amount_minor: int
    entry_created_at: datetime


def _transaction(row: Row[Any]) -> TransactionRow:
    mapping = row._mapping
    return TransactionRow(**{c.name: mapping[c] for c in transactions.c})


async def insert_transaction(
    conn: AsyncConnection,
    *,
    id: UUID,
    kind: TransactionKind,
    amount_minor: int,
    currency: str,
    initiated_by: UUID,
    from_wallet_id: UUID,
    to_wallet_id: UUID,
    request_id: str | None,
    now: datetime,
    reverses_transaction_id: UUID | None = None,
    idempotency_key_id: UUID | None = None,
) -> TransactionRow:
    """Insert a transaction. It always starts as `pending`."""
    result = await conn.execute(
        insert(transactions)
        .values(
            id=id,
            kind=kind,
            status=TransactionStatus.PENDING,
            amount_minor=amount_minor,
            currency=currency,
            initiated_by=initiated_by,
            from_wallet_id=from_wallet_id,
            to_wallet_id=to_wallet_id,
            reverses_transaction_id=reverses_transaction_id,
            request_id=request_id,
            created_at=now,
            updated_at=now,
            idempotency_key_id=idempotency_key_id,
        )
        .returning(*transactions.c)
    )
    return _transaction(result.one())


async def insert_entries(
    conn: AsyncConnection,
    transaction_id: UUID,
    currency: str,
    drafts: Sequence[EntryDraft],
    now: datetime,
) -> None:
    """Append entries. The deferred trigger checks at COMMIT that they balance."""
    await conn.execute(
        insert(entries),
        [
            {
                "transaction_id": transaction_id,
                "wallet_id": draft.wallet_id,
                "currency": currency,
                "amount_minor": draft.amount_minor,
                "created_at": now,
            }
            for draft in drafts
        ],
    )


async def update_status(
    conn: AsyncConnection,
    transaction_id: UUID,
    status: TransactionStatus,
    now: datetime,
    *,
    reversed_by: UUID | None = None,
    failure_code: str | None = None,
) -> TransactionRow:
    """Write the new status. The caller has already asserted the transition."""
    result = await conn.execute(
        update(transactions)
        .where(transactions.c.id == transaction_id)
        .values(status=status, reversed_by=reversed_by, failure_code=failure_code, updated_at=now)
        .returning(*transactions.c)
    )
    return _transaction(result.one())


async def get_transaction(conn: AsyncConnection, transaction_id: UUID) -> TransactionRow | None:
    result = await conn.execute(select(transactions).where(transactions.c.id == transaction_id))
    row = result.one_or_none()
    return None if row is None else _transaction(row)


async def lock_transaction(conn: AsyncConnection, transaction_id: UUID) -> TransactionRow | None:
    result = await conn.execute(
        select(transactions).where(transactions.c.id == transaction_id).with_for_update()
    )
    row = result.one_or_none()
    return None if row is None else _transaction(row)


async def entries_for_transaction(conn: AsyncConnection, transaction_id: UUID) -> list[EntryRow]:
    result = await conn.execute(
        select(entries).where(entries.c.transaction_id == transaction_id).order_by(entries.c.id)
    )
    return [EntryRow(**row._mapping) for row in result]


async def transaction_for_idempotency_key(
    conn: AsyncConnection, idem_id: UUID
) -> TransactionRow | None:
    """The transaction posted for this key. The column is unique, so there is at most one."""
    result = await conn.execute(
        select(transactions).where(transactions.c.idempotency_key_id == idem_id)
    )
    row = result.one_or_none()
    return None if row is None else _transaction(row)


async def is_participant(conn: AsyncConnection, transaction_id: UUID, user_id: UUID) -> bool:
    """Whether the user owns the sending or the receiving wallet of the transaction."""
    statement = select(
        exists().where(
            transactions.c.id == transaction_id,
            wallets.c.user_id == user_id,
            or_(
                wallets.c.id == transactions.c.from_wallet_id,
                wallets.c.id == transactions.c.to_wallet_id,
            ),
        )
    )
    return bool((await conn.execute(statement)).scalar_one())


async def list_wallet_transactions(
    conn: AsyncConnection, wallet_id: UUID, cursor: tuple[datetime, int] | None, limit: int
) -> list[WalletTransactionRow]:
    """One page, newest first, in one query. `cursor` is the last `(created_at, id)` seen.

    Rows inserted between two page fetches sort before the cursor, so they shift nothing.
    A failed transaction has no entries and is therefore not listed.
    """
    statement = (
        select(
            transactions,
            entries.c.id.label("entry_id"),
            entries.c.amount_minor.label("entry_amount_minor"),
            entries.c.created_at.label("entry_created_at"),
        )
        .join_from(entries, transactions, entries.c.transaction_id == transactions.c.id)
        .where(entries.c.wallet_id == wallet_id)
        .order_by(entries.c.created_at.desc(), entries.c.id.desc())
        .limit(limit)
    )
    if cursor is not None:
        after = tuple_(literal(cursor[0], DateTime(timezone=True)), literal(cursor[1], BigInteger))
        statement = statement.where(tuple_(entries.c.created_at, entries.c.id) < after)
    return [
        WalletTransactionRow(
            transaction=_transaction(row),
            entry_id=row.entry_id,
            entry_amount_minor=row.entry_amount_minor,
            entry_created_at=row.entry_created_at,
        )
        for row in await conn.execute(statement)
    ]
