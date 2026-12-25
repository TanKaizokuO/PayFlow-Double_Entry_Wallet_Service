"""Role and ownership checks. This is the only place that looks at a role.

`core.deps` imports `Role` from here, and the ownership rules read through the repositories.
Both imports below are therefore local to the function that needs them.
"""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode

if TYPE_CHECKING:
    from payflow.core.deps import Actor


class Role(StrEnum):
    ADMIN = "admin"
    SUPPORT = "support"
    CUSTOMER = "customer"


class OwnershipRule(Protocol):
    """Decides whether a user owns the resource named by a path parameter."""

    param: str

    async def owns(self, user_id: UUID, resource_id: UUID, conn: AsyncConnection) -> bool: ...


class WalletOwner:
    """The user owns the wallet."""

    def __init__(self, param: str = "wallet_id") -> None:
        self.param = param

    async def owns(self, user_id: UUID, resource_id: UUID, conn: AsyncConnection) -> bool:
        from payflow.repositories import wallets

        wallet = await wallets.get(conn, resource_id)
        return wallet is not None and wallet.user_id == user_id


class TransactionParticipant:
    """The user owns the sending or the receiving wallet of the transaction."""

    def __init__(self, param: str = "transaction_id") -> None:
        self.param = param

    async def owns(self, user_id: UUID, resource_id: UUID, conn: AsyncConnection) -> bool:
        from payflow.repositories import ledger

        return await ledger.is_participant(conn, resource_id, user_id)


def not_found() -> AppError:
    """The one 404 body. It is the same for a missing and for a non-owned resource."""
    return AppError(ErrorCode.RESOURCE_NOT_FOUND, "Resource not found")


def forbidden() -> AppError:
    return AppError(ErrorCode.FORBIDDEN, "Your role may not perform this action")


def ensure_role(actor: "Actor", *roles: Role) -> None:
    if actor.role not in roles:
        raise forbidden()


def ensure_access(actor: "Actor", owner_id: UUID | None) -> None:
    """Customers reach only what they own. Support and admin are not bound by ownership."""
    if actor.role is Role.CUSTOMER and owner_id != actor.user_id:
        raise not_found()


def require(*roles: Role, ownership: OwnershipRule | None = None) -> Callable[..., Awaitable[Any]]:
    """Build a dependency that returns the actor if the role, and for customers the ownership, fit.

    A wrong role gives 403: it says nothing about a resource. A customer without ownership
    gets 404, because 403 would confirm that the resource exists.
    """
    from payflow.core.deps import Actor, current_actor

    async def dependency(request: Request, actor: Actor = Depends(current_actor)) -> Actor:
        ensure_role(actor, *roles)
        if ownership is not None and actor.role is Role.CUSTOMER:
            resource_id = _path_uuid(request, ownership.param)
            async with transaction(read_only=True) as conn:
                owned = await ownership.owns(actor.user_id, resource_id, conn)
            if not owned:
                raise not_found()
        return actor

    return dependency


def _path_uuid(request: Request, param: str) -> UUID:
    try:
        return UUID(request.path_params[param])
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{param} is not a valid UUID") from exc
