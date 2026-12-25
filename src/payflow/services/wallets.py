"""Wallet creation and lookup."""

from typing import Any
from uuid import UUID

from payflow.core.authz import not_found
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.context import request_id_var
from payflow.core.db import transaction
from payflow.core.deps import Actor
from payflow.core.errors import AppError, ErrorCode
from payflow.repositories import wallets as wallet_repo
from payflow.repositories.wallets import WalletRow
from payflow.services import side_effects
from payflow.services.idempotency import IdemContext, StoredResponse, complete
from payflow.services.ledger import iso
from payflow.services.side_effects import DomainChange

CREATED = 201


async def create(actor: Actor, currency: str, idem: IdemContext | None) -> StoredResponse:
    """Open the actor's wallet in `currency`. There is one wallet per user and currency."""
    if currency not in get_settings().currencies:
        raise AppError(ErrorCode.CURRENCY_UNSUPPORTED, "Unsupported currency")
    async with transaction() as conn:
        wallet = await wallet_repo.create(conn, actor.user_id, currency, utcnow())
        if wallet is None:
            raise AppError(ErrorCode.WALLET_ALREADY_EXISTS, f"You already have a {currency} wallet")
        body = wallet_body(wallet)
        if idem is not None:
            await complete(conn, idem, CREATED, body, None)
        await side_effects.record(
            conn,
            DomainChange(
                actor_id=actor.user_id,
                action="wallet.created",
                entity_type="wallet",
                entity_id=str(wallet.id),
                before=None,
                after=body,
                event_type="wallet.created",
                payload=body,
                request_id=request_id_var.get(),
            ),
        )
    return StoredResponse(status_code=CREATED, body=body, replayed=False)


async def get(wallet_id: UUID) -> dict[str, Any]:
    """The wallet as a response body. The route has already checked the access."""
    async with transaction(read_only=True) as conn:
        wallet = await wallet_repo.get(conn, wallet_id)
    if wallet is None:
        raise not_found()
    return wallet_body(wallet)


def wallet_body(wallet: WalletRow) -> dict[str, Any]:
    return {
        "id": str(wallet.id),
        "user_id": None if wallet.user_id is None else str(wallet.user_id),
        "kind": wallet.kind.value,
        "currency": wallet.currency,
        "balance_minor": wallet.balance_minor,
        "created_at": iso(wallet.created_at),
    }
