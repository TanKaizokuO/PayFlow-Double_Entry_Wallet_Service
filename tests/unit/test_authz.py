from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from payflow.core import authz
from payflow.core.authz import Role, ensure_access, require
from payflow.core.deps import Actor
from payflow.core.errors import AppError, ErrorCode

ALL_ROLES = (Role.ADMIN, Role.SUPPORT, Role.CUSTOMER)


class FakeRule:
    param = "thing_id"

    def __init__(self, owner: UUID) -> None:
        self.owner = owner
        self.asked: list[UUID] = []

    async def owns(self, user_id: UUID, resource_id: UUID, conn: Any) -> bool:
        self.asked.append(resource_id)
        return user_id == self.owner


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fake_transaction(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(authz, "transaction", fake_transaction)


def _request(thing_id: str) -> Any:
    return SimpleNamespace(path_params={"thing_id": thing_id})


@pytest.mark.parametrize("role", ALL_ROLES)
@pytest.mark.parametrize("allowed", [(Role.ADMIN,), (Role.SUPPORT, Role.ADMIN), ALL_ROLES])
async def test_role_matrix(role: Role, allowed: tuple[Role, ...]) -> None:
    actor = Actor(user_id=uuid4(), role=role)
    dependency = require(*allowed)
    if role in allowed:
        assert await dependency(request=_request(""), actor=actor) == actor
        return
    with pytest.raises(AppError) as caught:
        await dependency(request=_request(""), actor=actor)
    assert caught.value.code is ErrorCode.FORBIDDEN


async def test_customer_needs_ownership() -> None:
    owner, thing = uuid4(), uuid4()
    rule = FakeRule(owner)
    dependency = require(*ALL_ROLES, ownership=rule)

    actor = Actor(user_id=owner, role=Role.CUSTOMER)
    assert await dependency(request=_request(str(thing)), actor=actor) == actor
    assert rule.asked == [thing]

    with pytest.raises(AppError) as caught:
        await dependency(
            request=_request(str(thing)), actor=Actor(user_id=uuid4(), role=Role.CUSTOMER)
        )
    assert caught.value.code is ErrorCode.RESOURCE_NOT_FOUND


@pytest.mark.parametrize("role", [Role.ADMIN, Role.SUPPORT])
async def test_staff_is_not_bound_by_ownership(role: Role) -> None:
    dependency = require(*ALL_ROLES, ownership=FakeRule(uuid4()))
    actor = Actor(user_id=uuid4(), role=role)
    assert await dependency(request=_request(str(uuid4())), actor=actor) == actor


async def test_role_is_checked_before_ownership() -> None:
    rule = FakeRule(uuid4())
    dependency = require(Role.ADMIN, ownership=rule)
    with pytest.raises(AppError) as caught:
        await dependency(
            request=_request(str(uuid4())), actor=Actor(user_id=rule.owner, role=Role.CUSTOMER)
        )
    assert caught.value.code is ErrorCode.FORBIDDEN
    assert rule.asked == []


async def test_malformed_id_is_a_validation_error() -> None:
    owner = uuid4()
    dependency = require(Role.CUSTOMER, ownership=FakeRule(owner))
    with pytest.raises(AppError) as caught:
        await dependency(
            request=_request("not-a-uuid"), actor=Actor(user_id=owner, role=Role.CUSTOMER)
        )
    assert caught.value.code is ErrorCode.VALIDATION_FAILED


def test_ensure_access() -> None:
    me = uuid4()
    ensure_access(Actor(user_id=me, role=Role.CUSTOMER), me)
    ensure_access(Actor(user_id=me, role=Role.ADMIN), uuid4())
    for owner in (uuid4(), None):
        with pytest.raises(AppError) as caught:
            ensure_access(Actor(user_id=me, role=Role.CUSTOMER), owner)
        assert caught.value.code is ErrorCode.RESOURCE_NOT_FOUND
