"""A->B against B->A: sorted locks never deadlock, unsorted ones do."""

import asyncio
import random
from collections.abc import Sequence
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import Money
from payflow.repositories import wallets as wallet_repo
from payflow.repositories.wallets import WalletRow
from payflow.services import ledger
from tests.concurrency.conftest import Funded, create_funded, lock_retries
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, count_transactions

TRANSFERS = 200
FUNDED = 1_000_000
CONTROL_TRANSFERS = 6


async def _send(source: Funded, target: Funded, amount: int, *, unsorted: bool = False) -> None:
    await ledger.transfer(
        source.actor,
        source.wallet,
        target.wallet,
        Money(amount, "INR"),
        None,
        _unsorted_locks=unsorted,
    )


async def test_sorted_locks_never_deadlock(client: httpx.AsyncClient, rng: random.Random) -> None:
    a, b = await create_funded(client, 2, FUNDED)
    amounts = [rng.randint(1, 1_000) for _ in range(TRANSFERS)]
    before = lock_retries()

    # gather re-raises the first error, so any 503 fails the test.
    await asyncio.gather(
        *(
            _send(a, b, amount) if i % 2 == 0 else _send(b, a, amount)
            for i, amount in enumerate(amounts)
        )
    )

    assert lock_retries() == before, "PostgreSQL reported a deadlock"
    assert await count_transactions("transfer", "posted") == TRANSFERS
    net = sum(amounts[1::2]) - sum(amounts[0::2])
    assert await balance_of(a.wallet) == FUNDED + net
    assert await balance_of(b.wallet) == FUNDED - net
    async with transaction() as conn:
        await assert_all_invariants(conn)


async def test_refused_transfers_do_not_deadlock(client: httpx.AsyncClient) -> None:
    """Recording a refusal also locks both wallets, through its foreign keys."""
    a, b = await create_funded(client, 2, 10)
    before = lock_retries()

    async def refused(source: Funded, target: Funded) -> None:
        with pytest.raises(AppError) as caught:
            await _send(source, target, 1_000)
        assert caught.value.code is ErrorCode.WALLET_INSUFFICIENT_FUNDS

    await asyncio.gather(
        *(refused(a, b) if i % 2 == 0 else refused(b, a) for i in range(60)),
        *(_send(a, b, 1) if i % 2 == 0 else _send(b, a, 1) for i in range(10)),
    )
    assert lock_retries() == before
    assert await count_transactions("transfer", "failed") == 60
    assert await count_transactions("transfer", "posted") == 10
    async with transaction() as conn:
        await assert_all_invariants(conn)


async def test_unsorted_locks_deadlock_but_stay_correct(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: without the ordering the same load deadlocks, so the ordering matters."""
    a, b = await create_funded(client, 2, FUNDED)
    lock_sorted = wallet_repo.lock_for_update

    async def lock_and_pause(conn: AsyncConnection, ids: Sequence[UUID]) -> dict[UUID, WalletRow]:
        rows = await lock_sorted(conn, ids)
        if len(ids) == 1:
            # Give the opposite transfer time to take its first lock.
            await asyncio.sleep(0.1)
        return rows

    # `lock_in_given_order` takes its locks one by one through this function.
    monkeypatch.setattr(wallet_repo, "lock_for_update", lock_and_pause)
    before = lock_retries()
    results = await asyncio.gather(
        *(
            _send(a, b, 100, unsorted=True) if i % 2 == 0 else _send(b, a, 100, unsorted=True)
            for i in range(CONTROL_TRANSFERS)
        ),
        return_exceptions=True,
    )

    assert lock_retries() > before, "the unsorted control did not deadlock"
    for result in results:
        # A victim that runs out of retries is allowed here. Any other error is not.
        assert result is None or (
            isinstance(result, AppError) and result.code is ErrorCode.CONCURRENCY_RETRY_EXHAUSTED
        ), repr(result)
    posted = sum(result is None for result in results)
    assert await count_transactions("transfer", "posted") == posted
    async with transaction() as conn:
        await assert_all_invariants(conn)
