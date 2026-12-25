from uuid import uuid4

import httpx

from tests.support.api import with_key
from tests.support.factories import create_user, create_wallet
from tests.support.ledger import fetch


async def test_create_and_read(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    created = await client.post(
        "/v1/wallets", json={"currency": "INR"}, headers=with_key(user.headers)
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["user_id"] == str(user.id)
    assert (body["currency"], body["balance_minor"]) == ("INR", 0)

    read = await client.get(f"/v1/wallets/{body['id']}", headers=user.headers)
    assert read.status_code == 200
    assert read.json() == body


async def test_one_wallet_per_currency(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    await create_wallet(client, user, "INR")
    await create_wallet(client, user, "USD")
    again = await client.post(
        "/v1/wallets", json={"currency": "INR"}, headers=with_key(user.headers)
    )
    assert again.status_code == 409
    assert again.json()["code"] == "WALLET_ALREADY_EXISTS"
    rows = await fetch("SELECT id FROM wallets WHERE user_id = :id", id=user.id)
    assert len(rows) == 2


async def test_unknown_currency(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    response = await client.post(
        "/v1/wallets", json={"currency": "XXX"}, headers=with_key(user.headers)
    )
    assert response.status_code == 422
    assert response.json()["code"] == "CURRENCY_UNSUPPORTED"


async def test_foreign_wallet_looks_like_a_missing_one(client: httpx.AsyncClient) -> None:
    owner, stranger = await create_user(client), await create_user(client)
    wallet_id = await create_wallet(client, owner)

    def comparable(response: httpx.Response) -> dict[str, object]:
        body: dict[str, object] = response.json()
        # These two describe the request, not the wallet.
        return {k: v for k, v in body.items() if k not in {"instance", "request_id"}}

    for suffix in ("", "/transactions"):
        foreign = await client.get(f"/v1/wallets/{wallet_id}{suffix}", headers=stranger.headers)
        missing = await client.get(f"/v1/wallets/{uuid4()}{suffix}", headers=stranger.headers)
        assert foreign.status_code == missing.status_code == 404
        assert comparable(foreign) == comparable(missing)


async def test_staff_can_read_any_wallet(client: httpx.AsyncClient) -> None:
    owner = await create_user(client)
    wallet_id = await create_wallet(client, owner, funded=500)
    for role in ("support", "admin"):
        staff = await create_user(client, role)
        response = await client.get(f"/v1/wallets/{wallet_id}", headers=staff.headers)
        assert response.status_code == 200
        assert response.json()["balance_minor"] == 500
        missing = await client.get(f"/v1/wallets/{uuid4()}", headers=staff.headers)
        assert missing.status_code == 404


async def test_support_is_read_only(client: httpx.AsyncClient) -> None:
    support = await create_user(client, "support")
    response = await client.post(
        "/v1/wallets", json={"currency": "INR"}, headers=with_key(support.headers)
    )
    assert response.status_code == 403


async def test_login_is_required(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"/v1/wallets/{uuid4()}")).status_code == 401
    create = await client.post("/v1/wallets", json={"currency": "INR"}, headers=with_key({}))
    assert create.status_code == 401
