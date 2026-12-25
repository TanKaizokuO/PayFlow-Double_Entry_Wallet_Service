import httpx
from sqlalchemy import text

from payflow.core.db import transaction
from tests.support import api
from tests.support.factories import create_user


async def test_register_creates_a_customer_with_a_lowercase_email(
    client: httpx.AsyncClient,
) -> None:
    user = await api.register(client, "Mixed.Case@Example.com")
    assert user["email"] == "mixed.case@example.com"
    assert user["role"] == "customer"
    assert "password" not in str(user)


async def test_register_cannot_choose_a_role(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/v1/auth/register",
        json={"email": api.unique_email(), "password": api.PASSWORD, "role": "admin"},
    )
    assert response.status_code == 422


async def test_duplicate_email_is_a_conflict(client: httpx.AsyncClient) -> None:
    email = api.unique_email()
    await api.register(client, email)
    response = await client.post(
        "/v1/auth/register", json={"email": email.upper(), "password": api.PASSWORD}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "EMAIL_ALREADY_REGISTERED"


async def test_wrong_password_and_unknown_email_look_the_same(
    client: httpx.AsyncClient,
) -> None:
    email = api.unique_email()
    await api.register(client, email)
    wrong = await api.login(client, email, "not-the-password")
    unknown = await api.login(client, api.unique_email(), "not-the-password")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["code"] == unknown.json()["code"] == "AUTH_INVALID_CREDENTIALS"
    assert wrong.json()["detail"] == unknown.json()["detail"]


async def test_fifth_failure_locks_known_and_unknown_emails(client: httpx.AsyncClient) -> None:
    known = api.unique_email()
    await api.register(client, known)
    for email in (known, api.unique_email()):
        for _ in range(4):
            assert (await api.login(client, email, "wrong-password")).status_code == 401
        fifth = await api.login(client, email, "wrong-password")
        assert fifth.status_code == 423
        assert fifth.json()["code"] == "AUTH_ACCOUNT_LOCKED"
        assert int(fifth.headers["retry-after"]) > 0
    # The right password does not open a locked account.
    assert (await api.login(client, known)).status_code == 423


async def test_success_resets_the_failure_count(client: httpx.AsyncClient) -> None:
    email = api.unique_email()
    await api.register(client, email)
    for _ in range(2):
        for _ in range(4):
            assert (await api.login(client, email, "wrong-password")).status_code == 401
        assert (await api.login(client, email)).status_code == 200


async def _refresh(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.post("/v1/auth/refresh", json={"refresh_token": token})


async def test_refresh_rotates_and_reuse_revokes_the_family(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    rotated = await _refresh(client, user.refresh_token)
    assert rotated.status_code == 200
    second = rotated.json()["refresh_token"]
    assert second != user.refresh_token

    reuse = await _refresh(client, user.refresh_token)
    assert reuse.status_code == 401
    assert reuse.json()["code"] == "AUTH_REFRESH_REUSED"
    # The token issued by the rotation is dead too.
    assert (await _refresh(client, second)).status_code == 401


async def test_access_token_cannot_be_used_to_refresh(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    response = await _refresh(client, user.token)
    assert response.status_code == 401
    assert response.json()["code"] == "AUTH_TOKEN_INVALID"


async def test_logout_revokes_both_tokens(client: httpx.AsyncClient) -> None:
    user = await create_user(client)
    body = {"refresh_token": user.refresh_token}
    assert (
        await client.post("/v1/auth/logout", json=body, headers=user.headers)
    ).status_code == 204

    again = await client.post("/v1/auth/logout", json=body, headers=user.headers)
    assert again.status_code == 401
    assert again.json()["code"] == "AUTH_TOKEN_INVALID"
    assert (await _refresh(client, user.refresh_token)).status_code == 401


async def test_logout_cannot_revoke_another_users_session(client: httpx.AsyncClient) -> None:
    victim = await create_user(client)
    attacker = await create_user(client)
    response = await client.post(
        "/v1/auth/logout",
        json={"refresh_token": victim.refresh_token},
        headers=attacker.headers,
    )
    assert response.status_code == 401
    assert (await _refresh(client, victim.refresh_token)).status_code == 200


async def test_protected_route_needs_a_token(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/auth/logout", json={"refresh_token": "x"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def _registration_audit_rows() -> list[str]:
    """The entity ids of every `user.registered` audit row."""
    query = text("SELECT entity_id FROM audit_logs WHERE action = 'user.registered'")
    async with transaction(read_only=True) as conn:
        return list((await conn.execute(query)).scalars())


async def test_registration_is_audited_exactly_once(client: httpx.AsyncClient) -> None:
    email = api.unique_email()
    user = await api.register(client, email)
    assert await _registration_audit_rows() == [user["id"]]

    duplicate = await client.post(
        "/v1/auth/register", json={"email": email, "password": api.PASSWORD}
    )
    assert duplicate.status_code == 409
    assert await _registration_audit_rows() == [user["id"]]
