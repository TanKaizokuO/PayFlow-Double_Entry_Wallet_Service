"""Helpers for tests that look at the ledger directly or run it with other settings."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from sqlalchemy import text

from payflow.core.authz import Role
from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.deps import Actor
from tests.support.factories import TestUser


def actor_of(user: TestUser, role: Role = Role.CUSTOMER) -> Actor:
    return Actor(user_id=user.id, role=role)


async def fetch(sql: str, **params: Any) -> list[dict[str, Any]]:
    async with transaction(read_only=True) as conn:
        return [dict(row) for row in (await conn.execute(text(sql), params)).mappings()]


async def balance_of(wallet_id: str | UUID) -> int:
    (row,) = await fetch(
        "SELECT balance_minor FROM wallets WHERE id = CAST(:id AS uuid)", id=UUID(str(wallet_id))
    )
    return int(row["balance_minor"])


async def count_transactions(kind: str, status: str) -> int:
    (row,) = await fetch(
        "SELECT COUNT(*) AS n FROM transactions"
        " WHERE CAST(kind AS text) = :kind AND CAST(status AS text) = :status",
        kind=kind,
        status=status,
    )
    return int(row["n"])


@contextmanager
def settings_env(**values: str) -> Iterator[None]:
    """Run with other `PAYFLOW_*` values, for example `settings_env(LOCK_TIMEOUT_MS="300")`."""
    names = {f"PAYFLOW_{name}": value for name, value in values.items()}
    before = {name: os.environ.get(name) for name in names}
    os.environ.update(names)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        get_settings.cache_clear()
