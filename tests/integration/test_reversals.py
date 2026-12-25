import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
import pytest

from payflow.core.db import transaction
from tests.support.api import with_key
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, count_transactions, fetch

FUNDED = 10_000
AMOUNT = 4_000


@dataclass(frozen=True)
class World:
    alice: TestUser
    bob: TestUser
    carol: TestUser
    support: TestUser
    source: str
    target: str
    other: str


@pytest.fixture
async def world(client: httpx.AsyncClient) -> World:
    alice, bob, carol = [await create_user(client) for _ in range(3)]
    return World(
        alice=alice,
        bob=bob,
        carol=carol,
        support=await create_user(client, "support"),
        source=await create_wallet(client, alice, funded=FUNDED),
        target=await create_wallet(client, bob),
        other=await create_wallet(client, carol),
    )


async def _transfer(
    client: httpx.AsyncClient, user: TestUser, source: str, target: str, amount: int = AMOUNT
) -> httpx.Response:
    return await client.post(
        "/v1/transactions/transfer",
        json={
            "from_wallet_id": source,
            "to_wallet_id": target,
            "amount_minor": amount,
            "currency": "INR",
        },
        headers=with_key(user.headers),
    )


async def _reverse(
    client: httpx.AsyncClient, user: TestUser, transaction_id: str, key: str | None = None
) -> httpx.Response:
    return await client.post(
        f"/v1/transactions/{transaction_id}/reverse",
        json={"reason": "customer dispute"},
        headers=with_key(user.headers, key),
    )


async def _entries(transaction_id: str) -> list[dict[str, Any]]:
    return await fetch(
        "SELECT * FROM ledger_entries WHERE transaction_id = CAST(:id AS uuid) ORDER BY id",
        id=transaction_id,
    )


async def _check() -> None:
    async with transaction() as conn:
        await assert_all_invariants(conn)


async def _posted(client: httpx.AsyncClient, world: World) -> str:
    response = await _transfer(client, world.alice, world.source, world.target)
    assert response.status_code == 201, response.text
    transaction_id: str = response.json()["id"]
    return transaction_id


async def test_reverse_a_transfer(client: httpx.AsyncClient, world: World) -> None:
    original_id = await _posted(client, world)
    before = await _entries(original_id)

    response = await _reverse(client, world.support, original_id)
    assert response.status_code == 201, response.text
    reversal = response.json()
    assert (reversal["kind"], reversal["status"]) == ("reversal", "posted")
    assert reversal["reverses_transaction_id"] == original_id

    assert await balance_of(world.source) == FUNDED
    assert await balance_of(world.target) == 0
    assert await _entries(original_id) == before
    negated = {row["wallet_id"]: -row["amount_minor"] for row in before}
    assert {
        row["wallet_id"]: row["amount_minor"] for row in await _entries(reversal["id"])
    } == negated

    original = await client.get(f"/v1/transactions/{original_id}", headers=world.alice.headers)
    assert original.json()["status"] == "reversed"
    assert original.json()["reversed_by"] == reversal["id"]
    await _check()


async def test_reverse_a_topup(client: httpx.AsyncClient, world: World) -> None:
    (topup,) = await fetch("SELECT CAST(id AS text) AS id FROM transactions")
    admin = await create_user(client, "admin")
    assert (await _reverse(client, admin, topup["id"])).status_code == 201
    assert await balance_of(world.source) == 0
    await _check()


async def test_illegal_reversals(client: httpx.AsyncClient, world: World) -> None:
    original_id = await _posted(client, world)
    reversal_id = (await _reverse(client, world.support, original_id)).json()["id"]
    assert (await _transfer(client, world.bob, world.target, world.source)).status_code == 422
    (failed,) = await fetch("SELECT CAST(id AS text) AS id FROM transactions WHERE status='failed'")

    for name, transaction_id in {
        "reversed": original_id,
        "reversal": reversal_id,
        "failed": failed["id"],
    }.items():
        response = await _reverse(client, world.support, transaction_id)
        assert response.status_code == 409, name
        assert response.json()["code"] == "TRANSACTION_ILLEGAL_TRANSITION", name
    assert await count_transactions("reversal", "posted") == 1
    assert await balance_of(world.source) == FUNDED
    await _check()


async def test_customers_cannot_reverse(client: httpx.AsyncClient, world: World) -> None:
    original_id = await _posted(client, world)
    for user in (world.alice, world.bob):
        assert (await _reverse(client, user, original_id)).status_code == 403
    assert await balance_of(world.target) == AMOUNT


async def test_missing_transaction_and_reason(client: httpx.AsyncClient, world: World) -> None:
    assert (await _reverse(client, world.support, str(uuid4()))).status_code == 404
    response = await client.post(
        f"/v1/transactions/{uuid4()}/reverse",
        json={"reason": "   "},
        headers=with_key(world.support.headers),
    )
    assert response.status_code == 422


async def test_recipient_without_funds(client: httpx.AsyncClient, world: World) -> None:
    original_id = await _posted(client, world)
    spent = await _transfer(client, world.bob, world.target, world.other, 1)
    assert spent.status_code == 201

    refused = await _reverse(client, world.support, original_id)
    assert refused.status_code == 422
    assert refused.json()["code"] == "WALLET_INSUFFICIENT_FUNDS"
    assert await count_transactions("transfer", "reversed") == 0
    await _check()

    # The refusal must not block a later reversal, once the money is back.
    assert (await _transfer(client, world.carol, world.other, world.target, 1)).is_success
    assert (await _reverse(client, world.support, original_id)).status_code == 201
    assert await balance_of(world.source) == FUNDED
    await _check()


async def test_same_key_reverses_once(client: httpx.AsyncClient, world: World) -> None:
    original_id = await _posted(client, world)
    first = await _reverse(client, world.support, original_id, "r-1")
    second = await _reverse(client, world.support, original_id, "r-1")
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.json() == first.json()


async def test_concurrent_reversals_with_different_keys(
    client: httpx.AsyncClient, world: World
) -> None:
    original_id = await _posted(client, world)
    # Enough money at the recipient, so that only the state machine can stop a second one.
    assert (await _transfer(client, world.alice, world.source, world.target)).is_success
    responses = await asyncio.gather(
        *(_reverse(client, world.support, original_id) for _ in range(8))
    )
    assert sorted(response.status_code for response in responses) == [201] + [409] * 7
    assert await count_transactions("reversal", "posted") == 1
    assert await balance_of(world.target) == AMOUNT
    await _check()
