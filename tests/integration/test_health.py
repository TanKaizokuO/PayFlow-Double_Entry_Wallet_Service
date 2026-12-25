from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio

from payflow.core.config import get_settings
from payflow.core.redis import close_redis


@pytest_asyncio.fixture
async def dead_redis(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Point Redis at a closed port, and restore it afterwards."""
    await close_redis()
    monkeypatch.setenv("PAYFLOW_REDIS_URL", "redis://127.0.0.1:1/15")
    get_settings.cache_clear()
    yield
    await close_redis()
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_health_is_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_is_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/ready")
    assert response.status_code == 200, response.text


async def test_ready_names_the_failing_dependency(
    client: httpx.AsyncClient, dead_redis: None
) -> None:
    response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert response.json()["dependencies"] == ["redis"]
    # Liveness does not depend on Redis.
    assert (await client.get("/health")).status_code == 200


async def test_metrics_endpoint_is_public(client: httpx.AsyncClient) -> None:
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert "ledger_drift_minor" in response.text
