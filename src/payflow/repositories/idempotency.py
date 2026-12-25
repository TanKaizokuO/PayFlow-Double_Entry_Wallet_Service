"""SQL for idempotency keys. Every state change is a guarded UPDATE that reports if it matched."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Table, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.idempotency import IdempotencyKey, IdempotencyStatus

keys = cast(Table, IdempotencyKey.__table__)


@dataclass(frozen=True, slots=True)
class IdempotencyRow:
    id: UUID
    user_id: UUID
    key: str
    request_hash: str
    status: str
    response_status: int | None
    response_body: dict[str, Any] | None
    transaction_id: UUID | None
    attempt: int
    locked_at: datetime
    expires_at: datetime


_COLUMNS = (
    keys.c.id,
    keys.c.user_id,
    keys.c.key,
    keys.c.request_hash,
    keys.c.status,
    keys.c.response_status,
    keys.c.response_body,
    keys.c.transaction_id,
    keys.c.attempt,
    keys.c.locked_at,
    keys.c.expires_at,
)


async def insert_new(
    conn: AsyncConnection,
    *,
    key_id: UUID,
    user_id: UUID,
    key: str,
    method: str,
    path: str,
    request_hash: str,
    now: datetime,
    expires_at: datetime,
) -> bool:
    """Claim a key that nobody used yet. False means that the row already exists."""
    result = await conn.execute(
        insert(keys)
        .values(
            id=key_id,
            user_id=user_id,
            key=key,
            method=method,
            path=path,
            request_hash=request_hash,
            status=IdempotencyStatus.IN_PROGRESS,
            attempt=1,
            locked_at=now,
            created_at=now,
            expires_at=expires_at,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "key"])
        .returning(keys.c.id)
    )
    return result.one_or_none() is not None


async def get(conn: AsyncConnection, user_id: UUID, key: str) -> IdempotencyRow | None:
    result = await conn.execute(
        select(*_COLUMNS).where(keys.c.user_id == user_id, keys.c.key == key)
    )
    row = result.mappings().one_or_none()
    return None if row is None else IdempotencyRow(**row)


async def reclaim_failed(
    conn: AsyncConnection, key_id: UUID, *, now: datetime, expires_at: datetime
) -> int | None:
    """Take over a failed key. Returns the new attempt number, or None if another request won.

    The lifetime starts again. Otherwise the answer of a late retry could be purged minutes after
    it was stored, and one more retry would then move the money twice.
    """
    result = await conn.execute(
        update(keys)
        .where(keys.c.id == key_id, keys.c.status == IdempotencyStatus.FAILED)
        .values(
            status=IdempotencyStatus.IN_PROGRESS,
            attempt=keys.c.attempt + 1,
            locked_at=now,
            expires_at=expires_at,
        )
        .returning(keys.c.attempt)
    )
    return result.scalar_one_or_none()


async def complete(
    conn: AsyncConnection,
    key_id: UUID,
    attempt: int,
    *,
    response_status: int,
    response_body: dict[str, Any],
    transaction_id: UUID | None,
) -> bool:
    """Store the answer. False means that this attempt no longer holds the key."""
    result = await conn.execute(
        update(keys)
        .where(
            keys.c.id == key_id,
            keys.c.attempt == attempt,
            keys.c.status == IdempotencyStatus.IN_PROGRESS,
        )
        .values(
            status=IdempotencyStatus.COMPLETED,
            response_status=response_status,
            response_body=response_body,
            transaction_id=transaction_id,
        )
        .returning(keys.c.id)
    )
    return result.one_or_none() is not None


async def mark_failed(conn: AsyncConnection, key_id: UUID, attempt: int) -> bool:
    """Free the key for a retry. False means that this attempt no longer holds the key."""
    result = await conn.execute(
        update(keys)
        .where(
            keys.c.id == key_id,
            keys.c.attempt == attempt,
            keys.c.status == IdempotencyStatus.IN_PROGRESS,
        )
        .values(status=IdempotencyStatus.FAILED)
        .returning(keys.c.id)
    )
    return result.one_or_none() is not None


async def lock_stale(
    conn: AsyncConnection, locked_before: datetime, limit: int
) -> list[IdempotencyRow]:
    """Lock keys that have been in progress for too long.

    A key that is locked right now is skipped: its business transaction is about to commit.
    """
    result = await conn.execute(
        select(*_COLUMNS)
        .where(
            keys.c.status == IdempotencyStatus.IN_PROGRESS,
            keys.c.locked_at < locked_before,
        )
        .order_by(keys.c.locked_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return [IdempotencyRow(**row) for row in result.mappings()]


async def delete_expired(conn: AsyncConnection, now: datetime) -> int:
    """Delete expired keys, except those in progress: the sweeper decides about them first."""
    result = await conn.execute(
        delete(keys)
        .where(keys.c.expires_at < now, keys.c.status != IdempotencyStatus.IN_PROGRESS)
        .returning(keys.c.id)
    )
    return len(result.all())
