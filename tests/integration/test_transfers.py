from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from payflow.core.db import transaction
from payflow.repositories import wallets as wallet_repo
from tests.support.api import with_key
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, count_transactions, fetch, settings_env

FUNDED = 10_000


@dataclass(frozen=True)
class Pair:
    alice: TestUser
    bob: TestUser
    source: str
    target: str


@pytest.fixture
async def pair(client: httpx.AsyncClient) -> Pair:
    alice, bob = await create_user(client), await create_user(client)
    return Pair(
        alice,
        bob,
        await create_wallet(client, alice, funded=FUNDED),
        await create_wallet(client, bob),
    )


async def _transfer(
    client: httpx.AsyncClient,
    user: TestUser,
    source: str,
    target: str,
    amount: Any = 2_500,
    currency: str = "INR",
    key: str | None = None,
) -> httpx.Response:
    return await client.post(
        "/v1/transactions/transfer",
        json={
            "from_wallet_id": source,
            "to_wallet_id": target,
            "amount_minor": amount,
            "currency": currency,
        },
        headers=with_key(user.headers, key),
    )


async def _check() -> None:
    async with transaction() as conn:
        await assert_all_invariants(conn)


async def test_topup_is_balanced_by_the_system_wallet(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    wallet_id = await create_wallet(client, user)
    response = await client.post(
        f"/v1/wallets/{wallet_id}/topup",
        json={"amount_minor": 700, "currency": "INR"},
        headers=with_key(user.headers),
    )
    assert response.status_code == 201, response.text
    assert (response.json()["kind"], response.json()["status"]) == ("topup", "posted")
    entries = await fetch(
        "SELECT w.kind::text AS kind, e.amount_minor FROM ledger_entries e"
        " JOIN wallets w ON w.id = e.wallet_id ORDER BY e.amount_minor"
    )
    assert entries == [
        {"kind": "system", "amount_minor": -700},
        {"kind": "user", "amount_minor": 700},
    ]
    assert await balance_of(wallet_id) == 700
    await _check()


async def test_transfer_moves_money(client: httpx.AsyncClient, pair: Pair) -> None:
    response = await _transfer(client, pair.alice, pair.source, pair.target)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["kind"], body["status"], body["amount_minor"]) == ("transfer", "posted", 2_500)
    assert await balance_of(pair.source) == FUNDED - 2_500
    assert await balance_of(pair.target) == 2_500

    # Both participants may read it, a third customer may not, staff may.
    url = f"/v1/transactions/{body['id']}"
    for user in (pair.alice, pair.bob, await create_user(client, "support")):
        read = await client.get(url, headers=user.headers)
        assert read.status_code == 200
        assert read.json() == body
    stranger = await create_user(client)
    assert (await client.get(url, headers=stranger.headers)).status_code == 404
    await _check()


async def test_whole_balance_can_be_sent(client: httpx.AsyncClient, pair: Pair) -> None:
    response = await _transfer(client, pair.alice, pair.source, pair.target, FUNDED)
    assert response.status_code == 201
    assert await balance_of(pair.source) == 0


async def test_insufficient_funds_leaves_a_failed_transaction(
    client: httpx.AsyncClient, pair: Pair
) -> None:
    response = await _transfer(client, pair.alice, pair.source, pair.target, FUNDED + 1)
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "WALLET_INSUFFICIENT_FUNDS"
    assert (body["balance_minor"], body["requested_minor"]) == (FUNDED, FUNDED + 1)

    (failed,) = await fetch(
        "SELECT t.id, t.failure_code, t.amount_minor,"
        " (SELECT COUNT(*) FROM ledger_entries e WHERE e.transaction_id = t.id) AS entries"
        " FROM transactions t WHERE t.status = 'failed'"
    )
    assert failed["failure_code"] == "WALLET_INSUFFICIENT_FUNDS"
    assert (failed["amount_minor"], failed["entries"]) == (FUNDED + 1, 0)
    assert await balance_of(pair.source) == FUNDED
    assert await balance_of(pair.target) == 0
    await _check()


async def test_currency_mismatch(client: httpx.AsyncClient, pair: Pair) -> None:
    dollars = await create_wallet(client, pair.bob, "USD")
    for target, currency in ((dollars, "INR"), (pair.target, "USD")):
        response = await _transfer(client, pair.alice, pair.source, target, currency=currency)
        assert response.status_code == 422
        assert response.json()["code"] == "CURRENCY_MISMATCH"
    assert await balance_of(pair.source) == FUNDED


async def test_same_wallet(client: httpx.AsyncClient, pair: Pair) -> None:
    response = await _transfer(client, pair.alice, pair.source, pair.source)
    assert response.status_code == 422
    assert response.json()["code"] == "SAME_WALLET_TRANSFER"


async def test_only_the_owner_can_send(client: httpx.AsyncClient, pair: Pair) -> None:
    admin = await create_user(client, "admin")
    for user in (pair.bob, admin):
        response = await _transfer(client, user, pair.source, pair.target)
        assert response.status_code == 404
        assert response.json()["code"] == "RESOURCE_NOT_FOUND"
    support = await create_user(client, "support")
    response = await _transfer(client, support, pair.source, pair.target)
    assert response.status_code == 403
    assert await balance_of(pair.source) == FUNDED


async def test_target_must_be_a_user_wallet(client: httpx.AsyncClient, pair: Pair) -> None:
    async with transaction() as conn:
        system = await wallet_repo.get_system(conn, "INR")
    assert system is not None
    for target in (str(uuid4()), str(system.id)):
        response = await _transfer(client, pair.alice, pair.source, target)
        assert response.status_code == 404


async def test_topup_rights(client: httpx.AsyncClient, pair: Pair) -> None:
    async def topup(user: TestUser) -> int:
        response = await client.post(
            f"/v1/wallets/{pair.target}/topup",
            json={"amount_minor": 10, "currency": "INR"},
            headers=with_key(user.headers),
        )
        return response.status_code

    assert await topup(pair.alice) == 404
    assert await topup(await create_user(client, "support")) == 403
    assert await topup(await create_user(client, "admin")) == 201
    assert await balance_of(pair.target) == 10


@pytest.mark.parametrize("amount", [0, -5, 1.0, 1.5, "100", True, None, 10**12 + 1])
async def test_bad_amounts(client: httpx.AsyncClient, pair: Pair, amount: Any) -> None:
    response = await _transfer(client, pair.alice, pair.source, pair.target, amount)
    assert response.status_code == 422
    assert await balance_of(pair.source) == FUNDED


async def test_lock_timeout_is_retryable(client: httpx.AsyncClient, pair: Pair) -> None:
    with settings_env(LOCK_TIMEOUT_MS="300"):
        async with transaction() as blocker:
            await wallet_repo.lock_for_update(blocker, [UUID(pair.target)])
            blocked = await _transfer(client, pair.alice, pair.source, pair.target, key="busy")
        assert blocked.status_code == 503
        assert blocked.json()["code"] == "LOCK_TIMEOUT"
        assert blocked.headers["Retry-After"] == "1"
        assert await balance_of(pair.source) == FUNDED

        again = await _transfer(client, pair.alice, pair.source, pair.target, key="busy")
        assert again.status_code == 201, again.text
    assert await count_transactions("transfer", "posted") == 1
    assert await balance_of(pair.source) == FUNDED - 2_500
    await _check()
