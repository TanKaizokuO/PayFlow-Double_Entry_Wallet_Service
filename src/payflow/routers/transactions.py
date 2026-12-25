"""Transaction endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from payflow.core.authz import Role, TransactionParticipant, require
from payflow.core.deps import Actor, idempotency_key
from payflow.core.money import Money
from payflow.routers.idempotent import respond
from payflow.schemas.transactions import ReverseRequest, TransactionOut, TransferRequest
from payflow.services import ledger

router = APIRouter(prefix="/v1/transactions", tags=["transactions"])

may_transfer = require(Role.CUSTOMER, Role.ADMIN)
may_reverse = require(Role.SUPPORT, Role.ADMIN)
may_read = require(Role.CUSTOMER, Role.SUPPORT, Role.ADMIN, ownership=TransactionParticipant())


@router.post("/transfer", status_code=201, response_model=TransactionOut)
async def transfer(
    request: Request,
    body: TransferRequest,
    actor: Actor = Depends(may_transfer),
    key: str = Depends(idempotency_key),
) -> JSONResponse:
    # The source wallet is in the body, so the service checks its ownership.
    amount = Money(body.amount_minor, body.currency)
    return await respond(
        request,
        actor,
        key,
        "/v1/transactions/transfer",
        body,
        lambda idem: ledger.transfer(actor, body.from_wallet_id, body.to_wallet_id, amount, idem),
    )


@router.get("/{transaction_id}")
async def get_transaction(
    transaction_id: UUID,
    actor: Actor = Depends(may_read),
) -> TransactionOut:
    return TransactionOut.model_validate(await ledger.get_transaction(transaction_id))


@router.post("/{transaction_id}/reverse", status_code=201, response_model=TransactionOut)
async def reverse(
    request: Request,
    transaction_id: UUID,
    body: ReverseRequest,
    actor: Actor = Depends(may_reverse),
    key: str = Depends(idempotency_key),
) -> JSONResponse:
    return await respond(
        request,
        actor,
        key,
        "/v1/transactions/{transaction_id}/reverse",
        body,
        lambda idem: ledger.reverse(actor, transaction_id, body.reason, idem),
    )
