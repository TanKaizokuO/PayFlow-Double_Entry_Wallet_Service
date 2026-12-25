"""Move closed per-minute rate limit counters from Redis into ``rate_limit_metrics``.

Each minute is renamed before it is read, so no increment lands in a hash that is being
flushed. A crash between the DB commit and the key delete adds that minute twice. One flusher
is assumed.
"""

from collections import defaultdict
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from payflow.core.clock import utcnow
from payflow.core.db import transaction
from payflow.core.redis import get_redis
from payflow.ratelimit.limiter import AGG_PREFIX
from payflow.repositories import ratelimit as ratelimit_repo

FLUSHING_SUFFIX = ":flushing"


async def run_once(now: datetime | None = None) -> int:
    """Flush every minute that has ended. Returns the number of rows written."""
    redis = get_redis()
    current = int((now or utcnow()).timestamp() // 60)
    keys = [str(key) async for key in redis.scan_iter(match=f"{AGG_PREFIX}*", count=100)]

    written = 0
    # Leftovers of an interrupted flush go first, so a rename cannot overwrite them.
    for key in sorted(k for k in keys if k.endswith(FLUSHING_SUFFIX)):
        minute = int(key.removeprefix(AGG_PREFIX).removesuffix(FLUSHING_SUFFIX))
        written += await _drain(redis, key, minute)
    for key in sorted(k for k in keys if not k.endswith(FLUSHING_SUFFIX)):
        minute = int(key.removeprefix(AGG_PREFIX))
        if minute >= current:
            continue
        claimed = key + FLUSHING_SUFFIX
        try:
            renamed = await redis.renamenx(key, claimed)
        except ResponseError:  # the key expired since the scan
            continue
        if renamed:
            written += await _drain(redis, claimed, minute)
    return written


async def _drain(redis: Redis, key: str, minute: int) -> int:
    data: dict[str, str] = await redis.hgetall(key)  # type: ignore[misc]
    counts: defaultdict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"allowed": 0, "rejected": 0}
    )
    for field, value in data.items():
        route, role, outcome = field.rsplit("|", 2)
        counts[(route, role)][outcome] += int(value)

    if counts:
        window_start = datetime.fromtimestamp(minute * 60, UTC)
        async with transaction() as conn:
            for (route, role), totals in sorted(counts.items()):
                await ratelimit_repo.add(
                    conn,
                    ratelimit_repo.MetricRow(
                        window_start=window_start,
                        route=route,
                        role=role,
                        allowed=totals["allowed"],
                        rejected=totals["rejected"],
                    ),
                )
    await redis.delete(key)
    return len(counts)
