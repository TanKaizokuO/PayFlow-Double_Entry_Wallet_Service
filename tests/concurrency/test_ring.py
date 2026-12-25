"""100 concurrent transfers around a ring of 10 wallets conserve money (spec 7.1)."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
import pytest

from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import Money
from payflow.services import ledger
from tests.concurrency.conftest import Funded, create_funded, lock_retries
from tests.support.api import with_key
from tests.support.cli import run_cli
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, count_transactions

WALLETS = 10
FUNDED = 10_000
TRANSFERS = 100
MAX_AMOUNT = 3_000
# More than any wallet can ever hold, so these must be refused in every interleaving.
IMPOSSIBLE = WALLETS * FUNDED + 1
IMPOSSIBLE_EVERY = 10


@dataclass(frozen=True)
class Move:
    source: Funded
    target: Funded
    amount: int


Send = Callable[[Move], Awaitable[bool]]


def _moves(ring: list[Funded], rng: random.Random) -> list[Move]:
    return [
        Move(
            source=ring[i % WALLETS],
            target=ring[(i + 1) % WALLETS],
            amount=IMPOSSIBLE if i % IMPOSSIBLE_EVERY == 7 else rng.randint(1, MAX_AMOUNT),
        )
        for i in range(TRANSFERS)
    ]


async def _through_service(move: Move) -> bool:
    try:
        stored = await ledger.transfer(
            move.source.actor,
            move.source.wallet,
            move.target.wallet,
            Money(move.amount, "INR"),
            None,
        )
    except AppError as exc:
        assert exc.code is ErrorCode.WALLET_INSUFFICIENT_FUNDS
        return False
    assert stored.body["status"] == "posted"
    return True


def _through_http(client: httpx.AsyncClient) -> Send:
    async def send(move: Move) -> bool:
        response = await client.post(
            "/v1/transactions/transfer",
            json={
                "from_wallet_id": str(move.source.wallet),
                "to_wallet_id": str(move.target.wallet),
                "amount_minor": move.amount,
                "currency": "INR",
            },
            headers=with_key(move.source.user.headers),
        )
        if response.status_code == 422:
            assert response.json()["code"] == "WALLET_INSUFFICIENT_FUNDS"
            return False
        assert response.status_code == 201, response.text
        return True

    return send


@pytest.mark.parametrize("path", ["service", "http"])
async def test_ring_conserves_money(
    client: httpx.AsyncClient, rng: random.Random, path: str
) -> None:
    ring = await create_funded(client, WALLETS, FUNDED)
    moves = _moves(ring, rng)
    send = _through_service if path == "service" else _through_http(client)
    retries_before = lock_retries()

    posted = await asyncio.gather(*(send(move) for move in moves))

    refused = [move for move, ok in zip(moves, posted, strict=True) if not ok]
    assert len(refused) >= TRANSFERS // IMPOSSIBLE_EVERY
    assert all(not ok for move, ok in zip(moves, posted, strict=True) if move.amount == IMPOSSIBLE)
    assert sum(posted) > 0
    assert await count_transactions("transfer", "posted") == sum(posted)
    assert await count_transactions("transfer", "failed") == len(refused)
    assert await count_transactions("transfer", "pending") == 0
    # A ring is the classic deadlock shape. Sorted locks leave nothing to retry.
    assert lock_retries() == retries_before

    # The reported outcomes explain every balance exactly.
    expected = {funded.wallet: FUNDED for funded in ring}
    for move, ok in zip(moves, posted, strict=True):
        if ok:
            expected[move.source.wallet] -= move.amount
            expected[move.target.wallet] += move.amount
    actual = {wallet: await balance_of(wallet) for wallet in expected}
    assert actual == expected
    assert sum(actual.values()) == WALLETS * FUNDED

    async with transaction() as conn:
        await assert_all_invariants(conn)
    code, output = await run_cli("reconcile")
    assert code == 0, output
