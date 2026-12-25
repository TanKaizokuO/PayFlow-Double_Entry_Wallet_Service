"""Idempotency housekeeping: resolve stale keys, then delete expired ones."""

from payflow.core.clock import utcnow
from payflow.services import idempotency


async def run_once() -> tuple[int, int]:
    """Returns ``(swept, purged)``."""
    now = utcnow()
    swept = await idempotency.sweep_stale(now)
    purged = await idempotency.purge_expired(now)
    return swept, purged
