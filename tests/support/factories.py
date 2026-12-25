"""Users and wallets made through the public API, so they are always consistent."""

from dataclasses import dataclass
from uuid import UUID

import httpx

from payflow.core.db import transaction
from payflow.repositories import users
from tests.support import api


@dataclass(frozen=True)
class TestUser:
    __test__ = False  # not a test class, despite the name

    id: UUID
    email: str
    token: str
    headers: dict[str, str]
    refresh_token: str = ""


async def create_user(client: httpx.AsyncClient, role: str = "customer") -> TestUser:
    email = api.unique_email()
    user_id = UUID((await api.register(client, email))["id"])
    if role != "customer":
        # Registration only makes customers; promote before logging in so the token has the role.
        async with transaction() as conn:
            await users.set_role(conn, user_id, role)
    response = await api.login(client, email)
    assert response.status_code == 200, response.text
    tokens = response.json()
    token = tokens["access_token"]
    return TestUser(user_id, email, token, api.bearer(token), tokens["refresh_token"])


async def create_wallet(
    client: httpx.AsyncClient, user: TestUser, currency: str = "INR", funded: int = 0
) -> str:
    response = await client.post(
        "/v1/wallets", json={"currency": currency}, headers=api.with_key(user.headers)
    )
    assert response.status_code == 201, response.text
    wallet_id: str = response.json()["id"]
    if funded:
        response = await client.post(
            f"/v1/wallets/{wallet_id}/topup",
            json={"amount_minor": funded, "currency": currency},
            headers=api.with_key(user.headers),
        )
        assert response.is_success, response.text
    return wallet_id
