"""Wallet rows. Balances change only through `apply_delta`, under a row lock."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import Row, Table, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.wallet import Wallet, WalletKind

__all__ = [
    "WalletKind",
    "WalletRow",
    "apply_delta",
    "create",
    "ensure_system_wallets",
    "get",
    "get_by_user_currency",
    "get_system",
    "lock_for_update",
    "lock_in_given_order",
]

wallets = cast(Table, Wallet.__table__)


@dataclass(frozen=True, slots=True)
class WalletRow:
    id: UUID
    user_id: UUID | None
    kind: WalletKind
    currency: str
    balance_minor: int
    version: int
    created_at: datetime


def _row(row: Row[Any]) -> WalletRow:
    return WalletRow(**row._mapping)


async def create(
    conn: AsyncConnection, user_id: UUID, currency: str, now: datetime
) -> WalletRow | None:
    """Insert a user wallet. Return None if the user already has one in this currency."""
    result = await conn.execute(
        insert(wallets)
        .values(
            id=uuid4(),
            user_id=user_id,
            kind=WalletKind.USER,
            currency=currency,
            balance_minor=0,
            version=0,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[wallets.c.user_id, wallets.c.currency])
        .returning(*wallets.c)
    )
    row = result.one_or_none()
    return None if row is None else _row(row)


async def get(conn: AsyncConnection, wallet_id: UUID) -> WalletRow | None:
    row = (await conn.execute(select(wallets).where(wallets.c.id == wallet_id))).one_or_none()
    return None if row is None else _row(row)


async def get_by_user_currency(
    conn: AsyncConnection, user_id: UUID, currency: str
) -> WalletRow | None:
    result = await conn.execute(
        select(wallets).where(wallets.c.user_id == user_id, wallets.c.currency == currency)
    )
    row = result.one_or_none()
    return None if row is None else _row(row)


async def get_system(conn: AsyncConnection, currency: str) -> WalletRow | None:
    result = await conn.execute(
        select(wallets).where(wallets.c.kind == WalletKind.SYSTEM, wallets.c.currency == currency)
    )
    row = result.one_or_none()
    return None if row is None else _row(row)


async def ensure_system_wallets(
    conn: AsyncConnection, currencies: Iterable[str], now: datetime
) -> None:
    """Create the missing system funding wallets. Safe to repeat and to run concurrently."""
    for currency in sorted(set(currencies)):
        await conn.execute(
            insert(wallets)
            .values(
                id=uuid4(),
                user_id=None,
                kind=WalletKind.SYSTEM,
                currency=currency,
                balance_minor=0,
                version=0,
                created_at=now,
            )
            # The predicate must be literal SQL to match the partial unique index.
            .on_conflict_do_nothing(
                index_elements=[wallets.c.kind, wallets.c.currency],
                index_where=text("kind = 'system'"),
            )
        )


async def lock_for_update(conn: AsyncConnection, ids: Sequence[UUID]) -> dict[UUID, WalletRow]:
    """Lock the wallets in id order and return their current rows.

    Every caller takes the locks in the same order, so A->B and B->A wait instead of
    deadlocking. PostgreSQL locks the rows after the sort, in the order it returns them.
    """
    wanted = sorted(set(ids))
    result = await conn.execute(
        select(wallets).where(wallets.c.id.in_(wanted)).order_by(wallets.c.id).with_for_update()
    )
    rows = {row.id: _row(row) for row in result}
    if len(rows) != len(wanted):
        raise LookupError("a wallet to lock does not exist")
    return rows


async def lock_in_given_order(conn: AsyncConnection, ids: Sequence[UUID]) -> dict[UUID, WalletRow]:
    """Lock one by one, unsorted. Only for the test that shows why the order matters."""
    rows: dict[UUID, WalletRow] = {}
    for wallet_id in ids:
        rows.update(await lock_for_update(conn, [wallet_id]))
    return rows


async def apply_delta(conn: AsyncConnection, wallet_id: UUID, delta: int) -> int:
    """Move the cached balance and return the new value. The caller holds the row lock."""
    result = await conn.execute(
        update(wallets)
        .where(wallets.c.id == wallet_id)
        .values(balance_minor=wallets.c.balance_minor + delta, version=wallets.c.version + 1)
        .returning(wallets.c.balance_minor)
    )
    return int(result.scalar_one())
