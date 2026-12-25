"""Wallet payloads. Amounts are integers in minor units, never floats."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# Strict: "100" and 100.0 are refused, not converted.
AmountMinor = Annotated[int, Field(gt=0, le=10**12, strict=True)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class WalletCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Currency


class TopupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_minor: AmountMinor
    currency: Currency


class WalletOut(BaseModel):
    id: UUID
    user_id: UUID | None
    kind: Literal["user", "system"]
    currency: str
    balance_minor: int
    created_at: datetime
