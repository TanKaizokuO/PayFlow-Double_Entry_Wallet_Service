"""Liveness, readiness and Prometheus metrics. None of these need authentication."""

import asyncio

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError

from payflow.core import redis
from payflow.core.db import ping_database
from payflow.core.errors import AppError, ErrorCode
from payflow.core.logging import get_logger
from payflow.core.metrics import REGISTRY

logger = get_logger(__name__)
router = APIRouter(tags=["health"])

PING_TIMEOUT_S = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up. Touches no dependency."""
    return {"status": "ok"}


@router.get("/ready")
async def ready() -> dict[str, str]:
    """Readiness: Postgres and Redis both answer."""
    failing: list[str] = []
    try:
        async with asyncio.timeout(PING_TIMEOUT_S):
            await ping_database()
    except Exception as exc:  # any driver, network or auth failure means "not ready"
        logger.warning("readiness_failed", dependency="postgres", error=type(exc).__name__)
        failing.append("postgres")
    try:
        async with asyncio.timeout(PING_TIMEOUT_S):
            await redis.ping()
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("readiness_failed", dependency="redis", error=type(exc).__name__)
        failing.append("redis")
    if failing:
        raise AppError(
            ErrorCode.DEPENDENCY_UNAVAILABLE,
            f"Unavailable: {', '.join(failing)}",
            dependencies=failing,
        )
    return {"status": "ready"}


@router.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
