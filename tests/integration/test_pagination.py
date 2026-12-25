from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from payflow.core.money import Money
from payflow.core.pagination import encode_cursor
from payflow.services import ledger
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.ledger import actor_of

TOTAL = 250
PAGE = 50


async def _topups(user: TestUser, wallet_id: str, count: int, first: int = 1) -> list[str]:
    """Post top-ups of `first`, `first + 1`, ... and return their ids, oldest first."""
    ids: list[str] = []
    for amount in range(first, first + count):
        stored = await ledger.topup(actor_of(user), UUID(wallet_id), Money(amount, "INR"), None)
        ids.append(stored.body["id"])
    return ids


async def _page(
    client: httpx.AsyncClient, user: TestUser, wallet_id: str, **params: Any
) -> dict[str, Any]:
    response = await client.get(
        f"/v1/wallets/{wallet_id}/transactions", params=params, headers=user.headers
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize("same_time", [False, True], ids=["real-clock", "equal-timestamps"])
async def test_pages_cover_everything_once(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, same_time: bool
) -> None:
    if same_time:
        # Only the id can then break the tie between two rows.
        fixed = datetime(2026, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(ledger, "utcnow", lambda: fixed)
    user = await create_user(client)
    wallet_id = await create_wallet(client, user)
    expected = list(reversed(await _topups(user, wallet_id, TOTAL)))

    seen: list[str] = []
    sizes: list[int] = []
    params: dict[str, Any] = {"limit": PAGE}
    while True:
        page = await _page(client, user, wallet_id, **params)
        sizes.append(len(page["items"]))
        seen += [item["id"] for item in page["items"]]
        if page["next_cursor"] is None:
            break
        params["cursor"] = page["next_cursor"]
    assert seen == expected
    assert sizes == [PAGE] * (TOTAL // PAGE)


async def test_inserts_between_pages_shift_nothing(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    wallet_id = await create_wallet(client, user)
    original = list(reversed(await _topups(user, wallet_id, 30)))

    seen: list[str] = []
    params: dict[str, Any] = {"limit": 10}
    for round_number in range(3):
        page = await _page(client, user, wallet_id, **params)
        seen += [item["id"] for item in page["items"]]
        params["cursor"] = page["next_cursor"]
        await _topups(user, wallet_id, 3, first=1_000 * (round_number + 1))
    assert seen == original
    assert params["cursor"] is None


async def test_amount_is_signed_from_the_wallets_view(client: httpx.AsyncClient) -> None:
    alice, bob = await create_user(client), await create_user(client)
    source = await create_wallet(client, alice, funded=100)
    target = await create_wallet(client, bob)
    await ledger.transfer(actor_of(alice), UUID(source), UUID(target), Money(40, "INR"), None)

    sent = (await _page(client, alice, source))["items"]
    received = (await _page(client, bob, target))["items"]
    assert [item["signed_amount_minor"] for item in sent] == [-40, 100]
    assert [item["signed_amount_minor"] for item in received] == [40]
    assert sent[0]["id"] == received[0]["id"]


@pytest.mark.parametrize(
    "cursor", ["garbage", encode_cursor(datetime(2026, 1, 1, tzinfo=UTC), "not-a-number")]
)
async def test_bad_cursor(client: httpx.AsyncClient, cursor: str) -> None:
    user = await create_user(client)
    wallet_id = await create_wallet(client, user)
    response = await client.get(
        f"/v1/wallets/{wallet_id}/transactions", params={"cursor": cursor}, headers=user.headers
    )
    assert response.status_code == 422
    assert response.json()["code"] == "CURSOR_INVALID"


@pytest.mark.parametrize("limit", [0, 101])
async def test_limit_bounds(client: httpx.AsyncClient, limit: int) -> None:
    user = await create_user(client)
    wallet_id = await create_wallet(client, user)
    response = await client.get(
        f"/v1/wallets/{wallet_id}/transactions", params={"limit": limit}, headers=user.headers
    )
    assert response.status_code == 422
