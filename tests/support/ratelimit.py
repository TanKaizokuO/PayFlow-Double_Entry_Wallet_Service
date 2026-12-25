"""Helpers shared by the rate limit and worker tests."""

from payflow.core.redis import get_redis


async def clear_rate_limit_keys() -> None:
    redis = get_redis()
    keys = [key async for key in redis.scan_iter(match="rl:*")]
    if keys:
        await redis.delete(*keys)
