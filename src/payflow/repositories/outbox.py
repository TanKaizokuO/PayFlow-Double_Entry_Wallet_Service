"""SQL for the outbox and the consumer's dedupe table."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.outbox import ConsumedEvent, OutboxEvent


@dataclass(frozen=True, slots=True)
class OutboxRow:
    id: UUID
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    request_id: str | None
    created_at: datetime
    available_at: datetime
    attempts: int
    last_error: str | None
    sent_at: datetime | None
    claimed_at: datetime | None


_COLUMNS = tuple(OutboxEvent.__table__.c)


async def insert_event(
    conn: AsyncConnection,
    *,
    event_id: UUID,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: dict[str, Any],
    request_id: str | None,
    now: datetime,
) -> None:
    await conn.execute(
        insert(OutboxEvent).values(
            id=event_id,
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            payload=payload,
            request_id=request_id,
            created_at=now,
            available_at=now,
        )
    )


async def claim_batch(
    conn: AsyncConnection, *, limit: int, now: datetime, stale_before: datetime
) -> list[OutboxRow]:
    """Claim due events. ``SKIP LOCKED`` keeps two workers off the same rows."""
    due = (
        select(OutboxEvent.id)
        .where(
            OutboxEvent.sent_at.is_(None),
            OutboxEvent.available_at <= now,
            or_(OutboxEvent.claimed_at.is_(None), OutboxEvent.claimed_at < stale_before),
        )
        .order_by(OutboxEvent.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await conn.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id.in_(due.scalar_subquery()))
        .values(claimed_at=now, attempts=OutboxEvent.attempts + 1)
        .returning(*_COLUMNS)
    )
    rows = [OutboxRow(**row) for row in result.mappings()]
    return sorted(rows, key=lambda row: (row.created_at, row.id))


async def mark_sent(conn: AsyncConnection, event_id: UUID, now: datetime) -> bool:
    """True if this call moved the event to sent."""
    result = await conn.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id, OutboxEvent.sent_at.is_(None))
        .values(sent_at=now, last_error=None)
    )
    return result.rowcount == 1


async def mark_failed(
    conn: AsyncConnection, event_id: UUID, *, error: str, available_at: datetime
) -> None:
    await conn.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id, OutboxEvent.sent_at.is_(None))
        .values(last_error=error, available_at=available_at, claimed_at=None)
    )


async def count_pending(conn: AsyncConnection) -> int:
    result = await conn.execute(
        select(func.count()).select_from(OutboxEvent).where(OutboxEvent.sent_at.is_(None))
    )
    return int(result.scalar_one())


async def record_consumed(
    conn: AsyncConnection, *, event_id: UUID, consumer: str, now: datetime
) -> bool:
    """Insert the dedupe row. False means the event was already consumed."""
    result = await conn.execute(
        pg_insert(ConsumedEvent)
        .values(event_id=event_id, consumer=consumer, processed_at=now)
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(ConsumedEvent.event_id)
    )
    return result.first() is not None
