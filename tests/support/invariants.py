"""The one assertion that every money-moving suite ends with."""

import json

from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.repositories.reconciliation import check_all


async def assert_all_invariants(conn: AsyncConnection) -> None:
    """Fail with the full list of violations if any of I1 to I6 is broken."""
    check = await check_all(conn)
    broken = {name: result.violations for name, result in check.invariants.items() if not result.ok}
    assert not broken, "ledger invariants broken:\n" + json.dumps(broken, default=str, indent=2)
