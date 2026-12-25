"""A reader that polls during the load never sees a broken state."""

import asyncio
import random

import httpx

from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import Money
from payflow.services import ledger, reconciliation
from tests.concurrency.conftest import create_funded
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import fetch

WALLETS = 4
FUNDED = 500
TRANSFERS = 120


async def test_readers_see_only_consistent_balances(
    client: httpx.AsyncClient, rng: random.Random
) -> None:
    funded = await create_funded(client, WALLETS, FUNDED)
    total = WALLETS * FUNDED
    refused = 0
    done = asyncio.Event()

    async def drain() -> None:
        """Amounts near the whole balance, so that wallets run empty all the time."""
        nonlocal refused
        source, target = rng.sample(funded, 2)
        amount = Money(rng.randint(FUNDED // 2, FUNDED), "INR")
        try:
            await ledger.transfer(source.actor, source.wallet, target.wallet, amount, None)
        except AppError as exc:
            assert exc.code is ErrorCode.WALLET_INSUFFICIENT_FUNDS
            refused += 1

    async def poll_balances() -> int:
        polls = 0
        while not done.is_set():
            # One statement is one snapshot: the user money must add up in each of them.
            rows = await fetch("SELECT balance_minor FROM wallets WHERE kind = 'user'")
            balances = [row["balance_minor"] for row in rows]
            assert min(balances) >= 0, balances
            assert sum(balances) == total, balances
            polls += 1
        return polls

    async def poll_reconcile() -> int:
        polls = 0
        while not done.is_set():
            report = await reconciliation.run()
            assert report.ok, report
            polls += 1
        return polls

    async def load() -> None:
        try:
            await asyncio.gather(*(drain() for _ in range(TRANSFERS)))
        finally:
            done.set()

    _, balance_polls, reconcile_polls = await asyncio.gather(
        load(), poll_balances(), poll_reconcile()
    )
    assert balance_polls > 1
    assert reconcile_polls > 1
    assert 0 < refused < TRANSFERS
    async with transaction() as conn:
        await assert_all_invariants(conn)
