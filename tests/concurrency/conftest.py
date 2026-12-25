"""Shared setup of the concurrency suite."""

import os
import random
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID

import httpx
import pytest

from payflow.core.config import get_settings
from payflow.core.deps import Actor
from payflow.core.metrics import db_lock_retries_total
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.ledger import actor_of, settings_env

DEFAULT_SEED = 20_261_225


@dataclass(frozen=True)
class Funded:
    user: TestUser
    wallet: UUID

    @property
    def actor(self) -> Actor:
        return actor_of(self.user)


async def create_funded(client: httpx.AsyncClient, count: int, amount: int) -> list[Funded]:
    """`count` users with one INR wallet each."""
    funded: list[Funded] = []
    for _ in range(count):
        user = await create_user(client)
        funded.append(Funded(user, UUID(await create_wallet(client, user, funded=amount))))
    return funded


def lock_retries() -> float:
    return db_lock_retries_total._value.get()


@pytest.fixture
def rng() -> random.Random:
    """Seeded by `PAYFLOW_TEST_SEED`. pytest shows the printed seed when a test fails."""
    seed = int(os.environ.get("PAYFLOW_TEST_SEED", DEFAULT_SEED))
    print(f"PAYFLOW_TEST_SEED={seed}")
    return random.Random(seed)


@pytest.fixture(autouse=True)
def patient_locks(clean_db: None) -> Iterator[None]:
    """Wait longer for a hot wallet, so that a slow machine is not reported as a deadlock.

    The pool must allow 30 connections, or the load would not be concurrent.
    """
    settings = get_settings()
    assert settings.db_pool_size + settings.db_max_overflow >= 30
    with settings_env(LOCK_TIMEOUT_MS="30000"):
        yield
