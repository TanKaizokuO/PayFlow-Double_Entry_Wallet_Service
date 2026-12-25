"""One shared Redis client. Responses are decoded to ``str``."""

from redis.asyncio import Redis

from payflow.core.config import get_settings

_client: Redis | None = None


def get_redis() -> Redis:
    global _client
    if _client is None:
        _client = Redis.from_url(
            get_settings().redis_url,
            decode_responses=True,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
        )
    return _client


async def close_redis() -> None:
    global _client
    client, _client = _client, None
    if client is not None:
        await client.aclose()


async def ping() -> None:
    """Raises if Redis cannot be reached."""
    await get_redis().ping()  # type: ignore[misc]
