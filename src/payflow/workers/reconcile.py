"""Scheduled reconciliation. The service sets ``ledger_drift_minor``."""

from payflow.core.logging import get_logger
from payflow.services import reconciliation

logger = get_logger(__name__)


async def run_once() -> bool:
    """Run one reconciliation. Returns False, and logs at error, on any violation."""
    report = await reconciliation.run()
    if not report.ok:
        logger.error("reconciliation_drift", total_drift_minor=report.total_drift_minor)
    else:
        logger.info("reconciliation_ok")
    return report.ok
