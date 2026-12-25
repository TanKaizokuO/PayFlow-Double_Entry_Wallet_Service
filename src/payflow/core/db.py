"""Async engine for the runtime role and the one transaction helper."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from payflow.core.config import get_settings

_engine: AsyncEngine | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            # Keeps bound values (emails, password hashes) out of error messages and logs.
            hide_parameters=True,
        )
    return _engine


async def dispose_engine() -> None:
    global _engine
    engine, _engine = _engine, None
    if engine is not None:
        await engine.dispose()


@asynccontextmanager
async def transaction(
    isolation: str = "READ COMMITTED", read_only: bool = False
) -> AsyncIterator[AsyncConnection]:
    """One connection, one transaction: commits on success, rolls back on error."""
    async with get_engine().connect() as conn:
        await conn.execution_options(isolation_level=isolation, postgresql_readonly=read_only)
        async with conn.begin():
            yield conn


def sqlstate(exc: BaseException) -> str | None:
    """The Postgres SQLSTATE behind a driver or SQLAlchemy error, if there is one."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "sqlstate", None)
        if isinstance(code, str):
            return code
        current = getattr(current, "orig", None) or current.__cause__
    return None


async def ping_database() -> None:
    """Raises if Postgres cannot be reached."""
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))
