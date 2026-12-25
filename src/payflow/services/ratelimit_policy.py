"""Rate limit policies: defaults per role, per-route overrides and admin overrides.

Admin overrides live in the Redis hash ``rl:policy`` and are recorded in the audit log.
"""

import json
from collections.abc import Awaitable
from dataclasses import asdict, dataclass
from typing import Any, cast
from uuid import UUID

from redis.exceptions import RedisError

from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode
from payflow.core.redis import get_redis
from payflow.ratelimit.limiter import ALGORITHMS, Limiter
from payflow.services import side_effects
from payflow.services.side_effects import DomainChange

POLICY_KEY = "rl:policy"
ANONYMOUS = "anonymous"
ROLES = ("customer", "support", "admin", ANONYMOUS)
LOGIN_ROUTE = "POST:/v1/auth/login"
# None means unlimited.
DEFAULT_LIMITS: dict[str, int | None] = {
    "customer": 60,
    "support": 300,
    "admin": None,
    ANONYMOUS: 30,
}
SCAN_LIMIT = 500


@dataclass(frozen=True, slots=True)
class Policy:
    limit: int | None
    window_s: int
    algo: str


def default_policy(role: str) -> Policy:
    limit = DEFAULT_LIMITS.get(role, DEFAULT_LIMITS[ANONYMOUS])
    return Policy(limit=limit, window_s=60, algo=str(get_settings().rate_limit_algo))


def route_override(route: str) -> Policy | None:
    """Routes with their own limit. Login is per IP, whatever token is sent."""
    if route == LOGIN_ROUTE:
        settings = get_settings()
        return Policy(
            limit=settings.login_ip_limit_per_min,
            window_s=60,
            algo=str(settings.rate_limit_algo),
        )
    return None


def _decode(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def effective_policy(limiter: Limiter, role: str, route: str) -> Policy:
    """The policy for one request. Raises ``LimiterUnavailable`` if Redis fails."""
    override = route_override(route)
    if override is not None:
        return override
    raw = await limiter.guard(cast("Awaitable[Any]", limiter.redis.hget(POLICY_KEY, role)))
    return Policy(**json.loads(raw)) if raw is not None else default_policy(role)


def _unavailable() -> AppError:
    return AppError(ErrorCode.RATE_LIMITER_UNAVAILABLE, "The rate limit store is unavailable.")


async def set_policy(
    *,
    actor_id: UUID,
    role: str,
    limit: int | None,
    window_s: int,
    algo: str,
    request_id: str | None,
) -> Policy:
    """Store an admin override and audit it. Redis is restored if the audit does not commit."""
    if role not in ROLES or algo not in ALGORITHMS:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Unknown role or algorithm.")
    redis = get_redis()
    new = Policy(limit=limit, window_s=window_s, algo=algo)
    try:
        previous = await cast("Awaitable[Any]", redis.hget(POLICY_KEY, role))
        old = Policy(**json.loads(previous)) if previous is not None else default_policy(role)
        try:
            async with transaction() as conn:
                await cast("Awaitable[Any]", redis.hset(POLICY_KEY, role, json.dumps(asdict(new))))
                await side_effects.record(
                    conn,
                    DomainChange(
                        actor_id=actor_id,
                        action="ratelimit.policy_updated",
                        entity_type="rate_limit_policy",
                        entity_id=role,
                        before=asdict(old),
                        after=asdict(new),
                        event_type=None,
                        payload={},
                        request_id=request_id,
                    ),
                )
        except Exception:
            if previous is None:
                await cast("Awaitable[Any]", redis.hdel(POLICY_KEY, role))
            else:
                await cast("Awaitable[Any]", redis.hset(POLICY_KEY, role, previous))
            raise
    except RedisError as exc:
        raise _unavailable() from exc
    return new


async def effective_policies() -> dict[str, Policy]:
    """The current policy of every role."""
    try:
        stored = await cast("Awaitable[dict[Any, Any]]", get_redis().hgetall(POLICY_KEY))
    except RedisError as exc:
        raise _unavailable() from exc
    overrides = {_decode(k): Policy(**json.loads(v)) for k, v in stored.items()}
    return {role: overrides.get(role, default_policy(role)) for role in ROLES}


async def live_buckets() -> list[dict[str, Any]]:
    """Up to ``SCAN_LIMIT`` live limiter keys with their state and remaining TTL."""
    redis = get_redis()
    buckets: list[dict[str, Any]] = []
    try:
        async for raw_key in redis.scan_iter(match="rl:*", count=100):
            key = _decode(raw_key)
            algo = key.split(":", 2)[1]
            if algo not in ALGORITHMS:  # rl:policy and rl:agg:* are not buckets
                continue
            if algo == "swl":
                state = {"entries": str(await cast("Awaitable[int]", redis.zcard(key)))}
            else:
                data = await cast("Awaitable[dict[Any, Any]]", redis.hgetall(key))
                state = {_decode(k): _decode(v) for k, v in data.items()}
            buckets.append({"key": key, "ttl_ms": int(await redis.pttl(key)), "state": state})
            if len(buckets) >= SCAN_LIMIT:
                break
    except RedisError as exc:
        raise _unavailable() from exc
    return buckets
