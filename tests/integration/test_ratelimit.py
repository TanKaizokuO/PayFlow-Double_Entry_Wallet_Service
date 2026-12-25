"""Token bucket, middleware behaviour and the admin rate limit endpoints."""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import structlog
from redis.asyncio import Redis

from payflow.core.metrics import REGISTRY
from payflow.core.redis import get_redis
from payflow.middleware import ratelimit as ratelimit_middleware
from payflow.ratelimit.limiter import Limiter
from payflow.services import ratelimit_policy
from tests.support.factories import create_user
from tests.support.ratelimit import clear_rate_limit_keys


@pytest.fixture(autouse=True)
async def clean_keys() -> AsyncIterator[None]:
    await clear_rate_limit_keys()
    yield
    await clear_rate_limit_keys()


def wallet_url() -> str:
    return f"/v1/wallets/{uuid4()}"


async def test_customer_burst_is_limited_to_60(client: Any, clean_db: Any) -> None:
    user = await create_user(client)
    await clear_rate_limit_keys()
    started = time.monotonic()
    statuses = []
    for _ in range(90):
        response = await client.get(wallet_url(), headers=user.headers)
        statuses.append(response.status_code)
        if response.status_code == 429:
            break
    # One token refills per second, so a slow run may be granted that many more.
    refilled = int(time.monotonic() - started)
    assert 60 <= statuses.count(404) <= 60 + refilled
    assert response.status_code == 429
    assert response.json()["code"] == "RATE_LIMITED"
    assert response.headers["content-type"].startswith("application/problem+json")
    assert int(response.headers["Retry-After"]) >= 1
    assert response.headers["X-RateLimit-Limit"] == "60"
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert int(response.headers["X-RateLimit-Reset"]) >= int(time.time())


async def test_allowed_responses_carry_limit_headers(client: Any, clean_db: Any) -> None:
    response = await client.get(wallet_url())
    assert response.headers["X-RateLimit-Limit"] == "30"  # anonymous, per IP
    assert response.headers["X-RateLimit-Remaining"] == "29"


async def test_login_is_limited_per_ip(
    client: Any, clean_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin the limit: the shared test setup may raise it for the other suites.
    settings = ratelimit_policy.get_settings().model_copy(update={"login_ip_limit_per_min": 5})
    monkeypatch.setattr(ratelimit_policy, "get_settings", lambda: settings)
    statuses = []
    for _ in range(6):
        response = await client.post(
            "/v1/auth/login",
            json={"email": f"{uuid4().hex}@example.com", "password": "wrong-password-123"},
        )
        statuses.append(response.status_code)
    assert 429 not in statuses[:5]
    assert statuses[5] == 429


async def test_admin_is_unlimited(client: Any, clean_db: Any) -> None:
    admin = await create_user(client, role="admin")
    for _ in range(70):
        response = await client.get(wallet_url(), headers=admin.headers)
        assert response.status_code != 429
    assert "X-RateLimit-Limit" not in response.headers


async def test_health_and_metrics_are_exempt(client: Any) -> None:
    for _ in range(40):
        assert (await client.get("/health")).status_code == 200
    assert (await client.get("/metrics")).status_code == 200


async def test_concurrent_acquires_are_atomic() -> None:
    limiter = Limiter(get_redis(), timeout_s=10)
    key = f"rl:tb:test:{uuid4()}:x"
    decisions = await asyncio.gather(
        *(limiter.acquire(key, 50, 3_600_000, algo="tb") for _ in range(200))
    )
    assert sum(decision.allowed for decision in decisions) == 50


async def test_every_key_expires_and_uses_the_route_template(client: Any, clean_db: Any) -> None:
    url = wallet_url()
    await client.get(url)
    redis = get_redis()
    keys = [key async for key in redis.scan_iter(match="rl:*")]
    assert keys
    for key in keys:
        assert await redis.ttl(key) > 0
        assert url.rsplit("/", 1)[1] not in key
    assert any(key.startswith("rl:tb:ip:") and "/v1/wallets/{" in key for key in keys)


async def test_redis_down_fails_open(
    client: Any, clean_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0")
    monkeypatch.setattr(ratelimit_middleware, "get_redis", lambda: dead)
    before = REGISTRY.get_sample_value("rate_limit_degraded_total") or 0.0
    with structlog.testing.capture_logs() as logs:
        response = await client.get(wallet_url())
    await dead.aclose()
    assert response.status_code == 401  # reached authentication
    assert (REGISTRY.get_sample_value("rate_limit_degraded_total") or 0.0) > before
    assert REGISTRY.get_sample_value("rate_limit_degraded") == 1.0
    assert any(
        entry["event"] == "rate_limit_degraded" and entry["log_level"] == "warning"
        for entry in logs
    )


async def test_redis_down_fails_closed_when_configured(
    client: Any, clean_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = ratelimit_middleware.get_settings().model_copy(
        update={"rate_limit_fail_mode": "closed"}
    )
    dead = Redis.from_url("redis://127.0.0.1:1/0")
    monkeypatch.setattr(ratelimit_middleware, "get_settings", lambda: settings)
    monkeypatch.setattr(ratelimit_middleware, "get_redis", lambda: dead)
    response = await client.get(wallet_url())
    await dead.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "RATE_LIMITER_UNAVAILABLE"


async def test_admin_override_applies_and_is_audited(client: Any, clean_db: Any) -> None:
    admin = await create_user(client, role="admin")
    user = await create_user(client)
    await clear_rate_limit_keys()

    updated = await client.put(
        "/v1/admin/rate-limits/customer", json={"limit": 2}, headers=admin.headers
    )
    assert updated.status_code == 200
    statuses = [
        (await client.get(wallet_url(), headers=user.headers)).status_code for _ in range(3)
    ]
    assert statuses == [404, 404, 429]

    listing = (await client.get("/v1/admin/rate-limits", headers=admin.headers)).json()
    assert listing["policies"]["customer"]["limit"] == 2
    assert any(bucket["key"].startswith("rl:tb:user:") for bucket in listing["buckets"])

    log = (await client.get("/v1/admin/audit-logs", headers=admin.headers)).json()
    assert any(item["action"] == "ratelimit.policy_updated" for item in log["items"])
    verify = (await client.get("/v1/admin/audit-logs/verify", headers=admin.headers)).json()
    assert verify["ok"] is True


@pytest.mark.parametrize("role", ["customer", "support"])
async def test_rate_limit_admin_is_admin_only(client: Any, clean_db: Any, role: str) -> None:
    user = await create_user(client, role=role)
    assert (await client.get("/v1/admin/rate-limits", headers=user.headers)).status_code == 403
    update = await client.put(
        "/v1/admin/rate-limits/customer", json={"limit": 1}, headers=user.headers
    )
    assert update.status_code == 403


async def test_customer_cannot_read_the_audit_log(client: Any, clean_db: Any) -> None:
    user = await create_user(client)
    assert (await client.get("/v1/admin/audit-logs", headers=user.headers)).status_code == 403
