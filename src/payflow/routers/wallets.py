"""Wallet endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from payflow.core.authz import Role, WalletOwner, require
from payflow.core.deps import Actor, idempotency_key
from payflow.core.money import Money
from payflow.core.pagination import DEFAULT_LIMIT, MAX_LIMIT
from payflow.routers.idempotent import respond
from payflow.schemas.transactions import TransactionOut, WalletTransactionPage
from payflow.schemas.wallets import TopupRequest, WalletCreate, WalletOut
from payflow.services import ledger, wallets

router = APIRouter(prefix="/v1/wallets", tags=["wallets"])

may_create = require(Role.CUSTOMER, Role.ADMIN)
may_fund = require(Role.CUSTOMER, Role.ADMIN, ownership=WalletOwner())
may_read = require(Role.CUSTOMER, Role.SUPPORT, Role.ADMIN, ownership=WalletOwner())


@router.post("", status_code=201, response_model=WalletOut)
async def create_wallet(
    request: Request,
    body: WalletCreate,
    actor: Actor = Depends(may_create),
    key: str = Depends(idempotency_key),
) -> JSONResponse:
    return await respond(
        request,
        actor,
        key,
        "/v1/wallets",
        body,
        lambda idem: wallets.create(actor, body.currency, idem),
    )


@router.get("/{wallet_id}")
async def get_wallet(
    wallet_id: UUID,
    actor: Actor = Depends(may_read),
) -> WalletOut:
    return WalletOut.model_validate(await wallets.get(wallet_id))


@router.get("/{wallet_id}/transactions")
async def list_transactions(
    wallet_id: UUID,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None),
    actor: Actor = Depends(may_read),
) -> WalletTransactionPage:
    page = await ledger.list_wallet_transactions(wallet_id, cursor, limit)
    return WalletTransactionPage.model_validate(page)


@router.post("/{wallet_id}/topup", status_code=201, response_model=TransactionOut)
async def topup(
    request: Request,
    wallet_id: UUID,
    body: TopupRequest,
    actor: Actor = Depends(may_fund),
    key: str = Depends(idempotency_key),
) -> JSONResponse:
    amount = Money(body.amount_minor, body.currency)
    return await respond(
        request,
        actor,
        key,
        "/v1/wallets/{wallet_id}/topup",
        body,
        lambda idem: ledger.topup(actor, wallet_id, amount, idem),
    )
