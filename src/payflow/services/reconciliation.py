"""Recompute every balance from the ledger and compare it with the cached projection."""

import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from payflow.core.clock import utcnow
from payflow.core.context import request_id_var
from payflow.core.db import transaction
from payflow.core.deps import Actor
from payflow.core.logging import get_logger
from payflow.core.metrics import ledger_drift_minor
from payflow.repositories import reconciliation as reconciliation_repo
from payflow.repositories.reconciliation import InvariantResult, WalletDrift
from payflow.services import side_effects
from payflow.services.side_effects import DomainChange

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    ok: bool
    checked_wallets: int
    total_drift_minor: int
    drifts: list[WalletDrift]
    invariants: Mapping[str, InvariantResult]
    started_at: datetime
    duration_ms: float

    def as_dict(self) -> dict[str, Any]:
        """Plain data. UUIDs and times are left for the JSON encoder."""
        return {
            "ok": self.ok,
            "checked_wallets": self.checked_wallets,
            "total_drift_minor": self.total_drift_minor,
            "drifts": [asdict(drift) for drift in self.drifts],
            "invariants": {name: asdict(result) for name, result in self.invariants.items()},
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
        }


async def run() -> ReconcileReport:
    """Check I1 to I6 on one snapshot, so that running transfers cannot look like drift."""
    started_at = utcnow()
    start = time.perf_counter()
    async with transaction(isolation="REPEATABLE READ", read_only=True) as conn:
        check = await reconciliation_repo.check_all(conn)
    # Absolute values: two opposite drifts must not cancel out.
    total_drift = sum(abs(drift.drift_minor) for drift in check.drifts)
    ledger_drift_minor.set(total_drift)
    report = ReconcileReport(
        ok=check.ok,
        checked_wallets=check.checked_wallets,
        total_drift_minor=total_drift,
        drifts=check.drifts,
        invariants=check.invariants,
        started_at=started_at,
        duration_ms=round((time.perf_counter() - start) * 1000, 3),
    )
    if report.ok:
        log.info("reconcile_ok", checked_wallets=report.checked_wallets)
    else:
        log.error(
            "reconcile_failed",
            total_drift_minor=total_drift,
            broken=[name for name, result in report.invariants.items() if not result.ok],
        )
    return report


async def run_as(actor: Actor) -> ReconcileReport:
    """Run on behalf of an admin and leave an audit row. The check itself is read-only."""
    report = await run()
    async with transaction() as conn:
        await side_effects.record(
            conn,
            DomainChange(
                actor_id=actor.user_id,
                action="reconcile.run",
                entity_type="ledger",
                entity_id="all",
                before=None,
                after={"ok": report.ok, "total_drift_minor": report.total_drift_minor},
                event_type=None,
                payload={},
                request_id=request_id_var.get(),
            ),
        )
    return report
