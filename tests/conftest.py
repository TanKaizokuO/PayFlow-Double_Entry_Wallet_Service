"""Test environment and shared fixtures.

The environment is set before anything imports ``payflow``, so settings, subprocess servers and
the app itself all point at the test database and Redis db 15. Only fixtures that are asked for
touch Postgres or Redis, so ``tests/unit`` runs without them.
"""

import os
from collections.abc import AsyncIterator
from pathlib import Path

TEST_DATABASE_URL = os.environ.get(
    "PAYFLOW_TEST_DATABASE_URL",
    "postgresql+asyncpg://payflow_app:payflow_app@127.0.0.1:54330/payflow_test",
)
TEST_MIGRATOR_DATABASE_URL = os.environ.get(
    "PAYFLOW_TEST_MIGRATOR_DATABASE_URL",
    "postgresql+psycopg://payflow_migrator:payflow_migrator@127.0.0.1:54330/payflow_test",
)
TEST_REDIS_URL = os.environ.get("PAYFLOW_TEST_REDIS_URL", "redis://127.0.0.1:63790/15")

os.environ.update(
    {
        "PAYFLOW_ENV": "test",
        "PAYFLOW_DATABASE_URL": TEST_DATABASE_URL,
        "PAYFLOW_MIGRATOR_DATABASE_URL": TEST_MIGRATOR_DATABASE_URL,
        "PAYFLOW_REDIS_URL": TEST_REDIS_URL,
        "PAYFLOW_JWT_SECRET": "test-only-jwt-secret-0123456789-abcdef",
        "PAYFLOW_ARGON2_TIME_COST": "1",
        "PAYFLOW_ARGON2_MEMORY_KIB": "8192",
        "PAYFLOW_CURRENCIES": "INR,USD,EUR",
        "PAYFLOW_RATE_LIMIT_FAIL_MODE": "open",
        # Tests log in many times from one address; rate limit tests lower this themselves.
        "PAYFLOW_LOGIN_IP_LIMIT_PER_MIN": "10000",
        "PAYFLOW_LOGIN_LOCKOUT_THRESHOLD": "5",
        "PAYFLOW_LOGIN_LOCKOUT_S": "900",
        "PAYFLOW_FAULTS": "",
    }
)

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from hypothesis import HealthCheck, settings
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from payflow.core.db import dispose_engine
from payflow.core.redis import close_redis
from tests.support import db as test_db

INTEGRATION_DIRS = {"integration", "concurrency", "property", "history", "crash"}
TESTS_ROOT = Path(__file__).parent

# Every step of the state machine talks to PostgreSQL, so there is no deadline. `derandomize` is
# off (Hypothesis turns it on in CI) because `make test-property` chooses and prints the seed.
for _name, _examples, _steps in (("ci", 40, 30), ("dev", 200, 50)):
    settings.register_profile(
        _name,
        max_examples=_examples,
        stateful_step_count=_steps,
        deadline=None,
        derandomize=False,
        suppress_health_check=[HealthCheck.too_slow],
    )
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        parts = item.path.relative_to(TESTS_ROOT).parts
        if parts[0] in INTEGRATION_DIRS:
            item.add_marker(pytest.mark.int)


@pytest.fixture(scope="session")
def migrated_db() -> None:
    """Rebuild the test schema once per session through the real migrations."""
    test_db.reset_schema(TEST_MIGRATOR_DATABASE_URL)
    test_db.upgrade_head(TEST_MIGRATOR_DATABASE_URL)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def migrator_engine(migrated_db: None) -> AsyncIterator[AsyncEngine]:
    """The schema owner: for cleanup, and for tampering that the app role may not do."""
    engine = create_async_engine(TEST_MIGRATOR_DATABASE_URL)
    yield engine
    await engine.dispose()
    await dispose_engine()
    await close_redis()


@pytest_asyncio.fixture
async def clean_db(migrator_engine: AsyncEngine, request: pytest.FixtureRequest) -> None:
    """Empty tables, system wallets present, empty Redis."""
    await test_db.truncate_all(migrator_engine)
    await test_db.seed_system_wallets()
    await test_db.flush_redis()
    # Only the rate limit tests run with the real per-role limits.
    if "ratelimit" not in request.node.path.name:
        await test_db.lift_role_rate_limits()


@pytest.fixture
def app() -> FastAPI:
    from payflow.main import create_app

    return create_app()


@pytest_asyncio.fixture
async def client(app: FastAPI, clean_db: None) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http
