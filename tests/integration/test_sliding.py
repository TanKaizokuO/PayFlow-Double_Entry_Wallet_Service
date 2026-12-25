"""Sliding window log and counter."""

import asyncio
import math
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest

from payflow.core.redis import get_redis
from payflow.ratelimit.limiter import Limiter
from tests.support.ratelimit import clear_rate_limit_keys


@pytest.fixture(autouse=True)
async def clean_keys() -> AsyncIterator[None]:
    await clear_rate_limit_keys()
    yield
    await clear_rate_limit_keys()


def limiter() -> Limiter:
    return Limiter(get_redis(), timeout_s=10)


async def server_ms() -> int:
    seconds, micros = await get_redis().time()
    return int(seconds) * 1000 + int(micros) // 1000


async def test_log_is_exact_at_the_boundary() -> None:
    bucket, key = limiter(), f"rl:swl:test:{uuid4()}:x"
    first = [await bucket.acquire(key, 5, 1_000, algo="swl") for _ in range(5)]
    assert all(decision.allowed for decision in first)

    rejected = await bucket.acquire(key, 5, 1_000, algo="swl")
    assert not rejected.allowed
    assert 0 < rejected.retry_after_ms <= 1_000

    await asyncio.sleep(rejected.retry_after_ms / 1000 + 0.01)
    assert (await bucket.acquire(key, 5, 1_000, algo="swl")).allowed


async def test_counter_estimate_stays_within_its_bound() -> None:
    bucket, key = limiter(), f"rl:swc:test:{uuid4()}:x"
    window, limit = 2_000, 20
    # Start just after a window boundary.
    await asyncio.sleep((window - await server_ms() % window) / 1000 + 0.02)
    first = [await bucket.acquire(key, limit, window, algo="swc") for _ in range(limit + 5)]
    assert sum(decision.allowed for decision in first) == limit

    # Half way through the next window about half of the previous count still weighs.
    await asyncio.sleep((window - await server_ms() % window + window // 2) / 1000)
    started = await server_ms() % window
    second = [await bucket.acquire(key, limit, window, algo="swc") for _ in range(limit)]
    ended = await server_ms() % window
    allowed = sum(decision.allowed for decision in second)
    assert math.floor(limit * started / window) <= allowed <= math.ceil(limit * ended / window)


@pytest.mark.parametrize("algo", ["swl", "swc"])
async def test_concurrent_acquires_are_atomic(algo: str) -> None:
    bucket, key = limiter(), f"rl:{algo}:test:{uuid4()}:x"
    decisions = await asyncio.gather(
        *(bucket.acquire(key, 50, 86_400_000, algo=algo) for _ in range(200))
    )
    assert sum(decision.allowed for decision in decisions) == 50
    assert await get_redis().pttl(key) > 0
