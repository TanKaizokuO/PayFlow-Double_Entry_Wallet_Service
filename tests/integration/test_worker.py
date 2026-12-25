"""Worker passes, rate limit flush and SIGTERM during a batch."""

import asyncio
import os
import signal
import sys
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.redis import get_redis
from payflow.ratelimit.limiter import Limiter
from payflow.repositories import ratelimit as ratelimit_repo
from payflow.services import outbox
from payflow.services.side_effects import DomainChange
from payflow.workers import outbox as outbox_worker
from payflow.workers import reconcile, rl_flush, sweeper
from tests.support.ratelimit import clear_rate_limit_keys

ROUTE = "GET:/v1/wallets/{wallet_id}"


@pytest.fixture(autouse=True)
async def clean_keys() -> AsyncIterator[None]:
    await clear_rate_limit_keys()
    yield
    await clear_rate_limit_keys()


async def totals() -> tuple[int, int]:
    async with transaction(read_only=True) as conn:
        rows = await ratelimit_repo.list_all(conn)
    return sum(row.allowed for row in rows), sum(row.rejected for row in rows)


async def enqueue(count: int) -> None:
    async with transaction() as conn:
        for _ in range(count):
            await outbox.enqueue(
                conn,
                DomainChange(
                    actor_id=None,
                    action="wallet.created",
                    entity_type="wallet",
                    entity_id=str(uuid4()),
                    before=None,
                    after=None,
                    event_type="wallet.created",
                    payload={},
                    request_id=None,
                ),
            )


async def pending() -> int:
    return await outbox.refresh_pending_gauge()


def later() -> Any:
    return utcnow() + timedelta(minutes=2)


async def test_single_passes(clean_db: Any) -> None:
    await enqueue(3)
    assert await outbox_worker.run_once() == 3
    assert await sweeper.run_once() == (0, 0)
    assert await reconcile.run_once() is True
    assert await rl_flush.run_once() == 0


async def test_flush_keeps_every_concurrent_increment(clean_db: Any) -> None:
    limiter = Limiter(get_redis(), timeout_s=10)

    async def increments() -> None:
        for index in range(200):
            await limiter.record_outcome(ROUTE, "customer", index % 4 != 0)

    async def flushes() -> None:
        for _ in range(20):
            await rl_flush.run_once(now=later())

    await asyncio.gather(increments(), flushes())
    await rl_flush.run_once(now=later())
    assert await totals() == (150, 50)
    assert [key async for key in get_redis().scan_iter(match="rl:agg:*")] == []


async def test_open_minute_is_not_flushed(clean_db: Any) -> None:
    limiter = Limiter(get_redis(), timeout_s=10)
    await limiter.record_outcome(ROUTE, "customer", True)
    assert await rl_flush.run_once(now=utcnow() - timedelta(minutes=1)) == 0
    assert await totals() == (0, 0)


async def test_sigterm_finishes_the_batch(clean_db: Any) -> None:
    await enqueue(5)
    settings = get_settings()
    env = os.environ | {
        "PAYFLOW_ENV": "test",
        "PAYFLOW_DATABASE_URL": settings.database_url,
        "PAYFLOW_REDIS_URL": settings.redis_url,
        "PAYFLOW_FAULTS": "outbox.after_claim=delay:1500",
        "PAYFLOW_WORKER_RECONCILE_ON_START": "false",
        "PAYFLOW_WEBHOOK_URL": "",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "payflow.workers", "--metrics-port", "0", env=env
    )
    try:
        # The claim commits before the injected delay, so a claimed row means "mid-batch".
        deadline = time.monotonic() + 30
        while not await claimed():
            assert process.returncode is None, "worker exited early"
            assert time.monotonic() < deadline, "worker never claimed the batch"
            await asyncio.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 20) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert await pending() == 0


async def claimed() -> bool:
    from sqlalchemy import select

    from payflow.models.outbox import OutboxEvent

    async with transaction(read_only=True) as conn:
        result = await conn.execute(
            select(OutboxEvent.id).where(OutboxEvent.claimed_at.is_not(None)).limit(1)
        )
        return result.first() is not None
