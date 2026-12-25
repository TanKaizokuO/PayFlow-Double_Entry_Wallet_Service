"""Small HTTP helpers shared by the API tests."""

from typing import Any
from uuid import uuid4

import httpx

PASSWORD = "correct-horse-battery"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def with_key(headers: dict[str, str], key: str | None = None) -> dict[str, str]:
    """``headers`` plus an Idempotency-Key (a fresh one unless given)."""
    return {**headers, "Idempotency-Key": key or str(uuid4())}


def unique_email() -> str:
    return f"user-{uuid4().hex[:12]}@example.com"


async def register(
    client: httpx.AsyncClient, email: str, password: str = PASSWORD
) -> dict[str, Any]:
    response = await client.post("/v1/auth/register", json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def login(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> httpx.Response:
    return await client.post("/v1/auth/login", json={"email": email, "password": password})
