"""The one hook for everything that must commit together with a state change."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.services import audit, outbox


@dataclass(frozen=True, slots=True)
class DomainChange:
    """One state change. `event_type=None` means it is audited but not published."""

    actor_id: UUID | None
    action: str
    entity_type: str
    entity_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    event_type: str | None
    payload: dict[str, Any]
    request_id: str | None


async def record(conn: AsyncConnection, change: DomainChange) -> None:
    """Write the outbox event and the audit row in the caller's transaction.

    Call it last, just before the commit. The audit append takes a global advisory lock that is
    held until the transaction ends, so nothing slow may follow it.
    """
    if change.event_type is not None:
        await outbox.enqueue(conn, change)
    await audit.append(conn, change)
