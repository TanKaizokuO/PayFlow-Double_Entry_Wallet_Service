"""Transaction payloads."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from payflow.schemas.wallets import AmountMinor, Currency


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_wallet_id: UUID
    to_wallet_id: UUID
    amount_minor: AmountMinor
    currency: Currency


class ReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=500)


class TransactionOut(BaseModel):
    id: UUID
    kind: Literal["topup", "transfer", "reversal"]
    status: Literal["pending", "posted", "failed", "reversed"]
    amount_minor: int
    currency: str
    from_wallet_id: UUID
    to_wallet_id: UUID
    reverses_transaction_id: UUID | None
    reversed_by: UUID | None
    failure_code: str | None
    created_at: datetime
    updated_at: datetime


class WalletTransactionOut(TransactionOut):
    """`signed_amount_minor` is the effect on the listed wallet: negative for money out."""

    signed_amount_minor: int


class WalletTransactionPage(BaseModel):
    items: list[WalletTransactionOut]
    next_cursor: str | None
