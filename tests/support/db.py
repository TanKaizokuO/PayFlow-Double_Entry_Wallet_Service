"""Schema reset and per-test cleanup for the test database."""

import json
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.redis import get_redis

ROOT = Path(__file__).resolve().parents[2]


def _require_test_database(url: str) -> None:
    name = make_url(url).database or ""
    if not name.endswith("_test"):
        raise RuntimeError(f"refusing to wipe database {name!r}: its name must end in _test")


def reset_schema(migrator_url: str) -> None:
    _require_test_database(migrator_url)
    engine = create_engine(migrator_url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public AUTHORIZATION payflow_migrator"))
        conn.execute(text("GRANT USAGE ON SCHEMA public TO payflow_app"))
    engine.dispose()


def upgrade_head(migrator_url: str) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", migrator_url)
    command.upgrade(config, "head")


async def truncate_all(engine: AsyncEngine) -> None:
    _require_test_database(str(engine.url))
    async with engine.begin() as conn:
        result = await conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        )
        tables = ", ".join(f'"{name}"' for name in result.scalars())
        if tables:
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


async def seed_system_wallets() -> None:
    from payflow.repositories import wallets

    async with transaction() as conn:
        await wallets.ensure_system_wallets(conn, get_settings().currencies, utcnow())


async def flush_redis() -> None:
    if get_redis().connection_pool.connection_kwargs.get("db") != 15:
        raise RuntimeError("refusing to flush Redis: tests use db 15 only")
    await get_redis().flushdb()


async def lift_role_rate_limits() -> None:
    from payflow.services.ratelimit_policy import POLICY_KEY, ROLES

    unlimited = json.dumps({"limit": None, "window_s": 60, "algo": get_settings().rate_limit_algo})
    await get_redis().hset(POLICY_KEY, mapping={role: unlimited for role in ROLES})  # type: ignore[misc]
