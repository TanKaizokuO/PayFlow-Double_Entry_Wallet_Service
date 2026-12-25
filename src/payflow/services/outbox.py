"""Transactional outbox. Delivery is at-least-once, so consumers must be idempotent."""

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core import metrics
from payflow.core.clock import utcnow
from payflow.core.db import transaction
from payflow.core.logging import get_logger
from payflow.repositories import outbox as outbox_repo
from payflow.repositories.outbox import OutboxRow

if TYPE_CHECKING:
    from payflow.services.side_effects import DomainChange

CLAIM_TIMEOUT = timedelta(seconds=30)
MAX_BACKOFF_S = 300

Consumer = Callable[[OutboxRow], Awaitable[None]]

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PublishResult:
    sent: int
    failed: int


async def enqueue(conn: AsyncConnection, change: "DomainChange") -> None:
    """Write the event in the caller's transaction. No event type, no event."""
    if change.event_type is None:
        return
    await outbox_repo.insert_event(
        conn,
        event_id=uuid.uuid4(),
        event_type=change.event_type,
        aggregate_type=change.entity_type,
        aggregate_id=str(change.entity_id),
        # UUIDs and datetimes become strings before they reach JSONB.
        payload=json.loads(json.dumps(change.payload, default=str)),
        request_id=change.request_id,
        now=utcnow(),
    )


def backoff(attempts: int) -> timedelta:
    """1 s, 2 s, 4 s ... capped at five minutes."""
    return timedelta(seconds=min(2 ** min(max(attempts - 1, 0), 16), MAX_BACKOFF_S))


async def claim_batch(limit: int) -> list[OutboxRow]:
    """Claim due events and commit, so no row lock is held while publishing."""
    now = utcnow()
    async with transaction() as conn:
        return await outbox_repo.claim_batch(
            conn, limit=limit, now=now, stale_before=now - CLAIM_TIMEOUT
        )


async def publish(batch: list[OutboxRow], consumer: Consumer) -> PublishResult:
    """Deliver each event and record the outcome in its own transaction."""
    sent = failed = 0
    for event in batch:
        try:
            await consumer(event)
        except Exception as exc:  # any consumer failure is retried with backoff
            failed += 1
            logger.warning(
                "outbox_publish_failed",
                event_id=str(event.id),
                attempts=event.attempts,
                error=type(exc).__name__,
            )
            async with transaction() as conn:
                await outbox_repo.mark_failed(
                    conn,
                    event.id,
                    error=type(exc).__name__,
                    available_at=utcnow() + backoff(event.attempts),
                )
            continue
        async with transaction() as conn:
            marked = await outbox_repo.mark_sent(conn, event.id, utcnow())
        if marked:
            sent += 1
            metrics.outbox_published_total.inc()
    return PublishResult(sent=sent, failed=failed)


async def refresh_pending_gauge() -> int:
    async with transaction(read_only=True) as conn:
        pending = await outbox_repo.count_pending(conn)
    metrics.outbox_pending_events.set(pending)
    return pending
