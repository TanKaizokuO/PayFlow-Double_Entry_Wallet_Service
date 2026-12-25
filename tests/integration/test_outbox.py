"""Outbox: atomic enqueue, competing publishers, reclaim and consumer dedupe."""

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from payflow.core.authz import Role
from payflow.core.clock import utcnow
from payflow.core.db import transaction
from payflow.core.deps import Actor
from payflow.core.money import Money
from payflow.models.outbox import ConsumedEvent, OutboxEvent
from payflow.repositories import outbox as outbox_repo
from payflow.services import audit, ledger, outbox
from payflow.services.side_effects import DomainChange
from payflow.workers import outbox as outbox_worker
from tests.support.factories import create_user, create_wallet


def change(request_id: str = "req-1") -> DomainChange:
    return DomainChange(
        actor_id=None,
        action="wallet.created",
        entity_type="wallet",
        entity_id=str(uuid4()),
        before=None,
        after=None,
        event_type="wallet.created",
        payload={"wallet_id": uuid4()},
        request_id=request_id,
    )


async def enqueue(count: int, request_id: str = "req-1") -> None:
    async with transaction() as conn:
        for _ in range(count):
            await outbox.enqueue(conn, change(request_id))


async def rows() -> list[Any]:
    async with transaction(read_only=True) as conn:
        return list((await conn.execute(select(*OutboxEvent.__table__.c))).all())


async def consumed_count() -> int:
    async with transaction(read_only=True) as conn:
        result = await conn.execute(select(func.count()).select_from(ConsumedEvent))
        return int(result.scalar_one())


async def funded_pair(client: Any) -> tuple[Actor, UUID, UUID]:
    alice = await create_user(client)
    bob = await create_user(client)
    source = await create_wallet(client, alice, funded=1_000)
    target = await create_wallet(client, bob)
    actor = Actor(user_id=UUID(str(alice.id)), role=Role.CUSTOMER)
    return actor, UUID(source), UUID(target)


async def posted_events() -> int:
    return sum(row.event_type == "transaction.posted" for row in await rows())


async def test_transfer_writes_exactly_one_event(client: Any, clean_db: Any) -> None:
    actor, source, target = await funded_pair(client)
    before = await posted_events()
    await ledger.transfer(actor, source, target, Money(100, "INR"), None)
    assert await posted_events() == before + 1


async def test_rolled_back_transfer_writes_no_event(
    client: Any, clean_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor, source, target = await funded_pair(client)
    before = len(await rows())

    async def broken(conn: Any, change: DomainChange) -> None:
        raise RuntimeError("audit failed")

    monkeypatch.setattr(audit, "append", broken)
    with pytest.raises(RuntimeError):
        await ledger.transfer(actor, source, target, Money(100, "INR"), None)
    assert len(await rows()) == before


async def test_two_publishers_send_every_event_once(clean_db: Any) -> None:
    await enqueue(40)
    sent = await asyncio.gather(
        outbox_worker.run_once(batch_size=40), outbox_worker.run_once(batch_size=40)
    )
    assert sum(sent) == 40
    assert all(row.sent_at is not None and row.attempts == 1 for row in await rows())
    assert await consumed_count() == 40


async def test_reclaimed_event_is_delivered_twice_and_consumed_once(clean_db: Any) -> None:
    await enqueue(1)
    consumer = outbox_worker.FakeNotifier()
    [event] = await outbox.claim_batch(10)
    await consumer(event)  # delivered, then the worker dies before mark_sent

    assert await outbox.claim_batch(10) == []  # the claim is still fresh
    later = utcnow() + outbox.CLAIM_TIMEOUT + timedelta(seconds=1)
    async with transaction() as conn:
        [again] = await outbox_repo.claim_batch(
            conn, limit=10, now=later, stale_before=later - outbox.CLAIM_TIMEOUT
        )
    assert (again.id, again.attempts) == (event.id, 2)
    result = await outbox.publish([again], consumer)
    assert result.sent == 1
    assert await consumed_count() == 1


async def test_failed_delivery_backs_off(clean_db: Any) -> None:
    await enqueue(1)

    async def broken(event: outbox_repo.OutboxRow) -> None:
        raise ConnectionError("receiver down")

    result = await outbox.publish(await outbox.claim_batch(10), broken)
    assert (result.sent, result.failed) == (0, 1)
    [row] = await rows()
    assert row.sent_at is None
    assert row.claimed_at is None
    assert row.last_error == "ConnectionError"
    assert row.available_at > row.created_at


async def test_request_id_reaches_the_consumer(clean_db: Any) -> None:
    await enqueue(1, request_id="req-propagated")
    seen: list[str | None] = []

    async def record(event: outbox_repo.OutboxRow) -> None:
        seen.append(event.request_id)

    await outbox.publish(await outbox.claim_batch(10), record)
    assert seen == ["req-propagated"]
