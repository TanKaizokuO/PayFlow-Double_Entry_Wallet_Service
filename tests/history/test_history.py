"""Whole workloads against a server that delays, fails and crashes. See `runner.py`."""

import os
from uuid import UUID

import httpx
import pytest

from payflow.core.money import Money
from payflow.services import ledger
from tests.crash.conftest import StartServer
from tests.history.runner import Account, run
from tests.support.ledger import actor_of, balance_of

SEEDS = [int(seed) for seed in os.environ.get("VERIFY_SEEDS", "1,2,3").split(",")]


@pytest.mark.slow
@pytest.mark.timeout(900)
@pytest.mark.parametrize("seed", SEEDS)
async def test_no_money_is_lost_doubled_or_invented(
    seed: int, client: httpx.AsyncClient, start_server: StartServer
) -> None:
    result = await run(seed, client=client, start_server=start_server)
    if not result.ok:
        pytest.fail(result.report(), pytrace=False)
    # The run must have tested something.
    assert result.verdict.counts["transfer"]["ok"] > 0
    assert result.verdict.indeterminate_keys > 0


@pytest.mark.timeout(300)
async def test_the_checker_catches_a_double_transfer(
    client: httpx.AsyncClient, start_server: StartServer
) -> None:
    """Teeth, end to end: one transfer is booked behind the back of every client.

    The books still balance and reconciliation is happy. Only the history shows the extra one.
    """

    async def plant(accounts: list[Account]) -> None:
        balances = [await balance_of(account.wallet_id) for account in accounts]
        richest = accounts[balances.index(max(balances))]
        other = next(account for account in accounts if account is not richest)
        await ledger.transfer(
            actor_of(richest.user),
            UUID(richest.wallet_id),
            UUID(other.wallet_id),
            Money(1, "INR"),
            None,
        )

    result = await run(
        1,
        n_clients=4,
        n_ops=40,
        faults="",
        client=client,
        start_server=start_server,
        name="control",
        before_snapshot=plant,
    )
    assert not result.ok
    kinds = {violation.kind for violation in result.verdict.violations}
    assert kinds == {"phantom_write", "conservation"}, result.report()
    assert "REPRO: make verify SEEDS=1" in result.report()
