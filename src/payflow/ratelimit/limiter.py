"""Atomic rate limit checks. Each algorithm is one Lua script run with EVALSHA."""

import asyncio
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from importlib import resources
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import NoScriptError, RedisError

from payflow.core.clock import utcnow

ALGORITHMS = ("tb", "swl", "swc")
AGG_PREFIX = "rl:agg:"
AGG_TTL_S = 7200
REDIS_TIMEOUT_S = 0.05

_SCRIPT_FILES = {
    "tb": "token_bucket.lua",
    "swl": "sliding_log.lua",
    "swc": "sliding_counter.lua",
}


class LimiterUnavailable(Exception):
    """Redis failed or did not answer in time."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_ms: int
    reset_ms: int


def build_key(algo: str, scope: str, identifier: str, route: str) -> str:
    """``rl:{algo}:{scope}:{identifier}:{route}``; ``route`` is a template, never a raw path."""
    return f"rl:{algo}:{scope}:{identifier}:{route}"


def ttl_ms(algo: str, window_ms: int) -> int:
    """Window plus 10%. The counter keeps the previous window, so it needs two."""
    windows = 2 if algo == "swc" else 1
    return window_ms * windows * 11 // 10


def load_script(algo: str) -> str:
    return (resources.files("payflow.ratelimit") / "lua" / _SCRIPT_FILES[algo]).read_text()


class Limiter:
    def __init__(self, redis: Redis, timeout_s: float = REDIS_TIMEOUT_S) -> None:
        self.redis = redis
        self.timeout_s = timeout_s
        self._shas: dict[str, str] = {}

    async def guard(self, call: Awaitable[Any]) -> Any:
        """Await a Redis call with a deadline; every failure is ``LimiterUnavailable``."""
        try:
            async with asyncio.timeout(self.timeout_s):
                return await call
        except (RedisError, OSError, TimeoutError) as exc:
            raise LimiterUnavailable(type(exc).__name__) from exc

    async def acquire(
        self, key: str, limit: int, window_ms: int = 60_000, *, algo: str = "tb", cost: int = 1
    ) -> Decision:
        """Check and consume ``cost`` units against ``limit`` per ``window_ms``."""
        if algo not in ALGORITHMS:
            raise ValueError(f"unknown rate limit algorithm: {algo}")
        ttl = ttl_ms(algo, window_ms)
        args: list[str | int | float]
        if algo == "tb":
            args = [limit, limit / window_ms, cost, ttl]
        elif algo == "swl":
            args = [limit, window_ms, cost, ttl, uuid.uuid4().hex]
        else:
            args = [limit, window_ms, cost, ttl]
        allowed, remaining, retry_after_ms, reset_ms = await self.guard(self._run(algo, key, args))
        return Decision(
            allowed=bool(allowed),
            limit=limit,
            remaining=int(remaining),
            retry_after_ms=int(retry_after_ms),
            reset_ms=int(reset_ms),
        )

    async def _run(self, algo: str, key: str, args: list[str | int | float]) -> list[int]:
        argv = [str(arg) for arg in args]
        sha = self._shas.get(algo)
        if sha is None:
            sha = await self._load(algo)
        try:
            return await cast("Awaitable[list[int]]", self.redis.evalsha(sha, 1, key, *argv))
        except NoScriptError:
            sha = await self._load(algo)
            return await cast("Awaitable[list[int]]", self.redis.evalsha(sha, 1, key, *argv))

    async def _load(self, algo: str) -> str:
        sha = str(await self.redis.script_load(load_script(algo)))
        self._shas[algo] = sha
        return sha

    async def record_outcome(self, route: str, role: str, allowed: bool) -> None:
        """Count one decision in the per-minute hash that the worker flushes to the DB."""
        key = f"{AGG_PREFIX}{int(utcnow().timestamp() // 60)}"
        field = f"{route}|{role}|{'allowed' if allowed else 'rejected'}"
        pipe = self.redis.pipeline(transaction=False)
        pipe.hincrby(key, field, 1)
        pipe.expire(key, AGG_TTL_S)
        await self.guard(pipe.execute())
