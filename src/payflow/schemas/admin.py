"""Reconciliation payloads."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


class WalletDriftOut(BaseModel):
    wallet_id: UUID
    currency: str
    cached_minor: int
    ledger_minor: int
    drift_minor: int


class InvariantOut(BaseModel):
    ok: bool
    violations: list[dict[str, Any]]


class ReconcileOut(BaseModel):
    ok: bool
    checked_wallets: int
    total_drift_minor: int
    drifts: list[WalletDriftOut]
    invariants: dict[str, InvariantOut]
    started_at: datetime
    duration_ms: float
