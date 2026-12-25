"""SQL for the audit log. It can only insert and read: the app role has no UPDATE or DELETE."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Table, func, insert, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.audit import AuditLog

logs = cast(Table, AuditLog.__table__)

# Any constant works, as long as nothing else in the database uses the same one.
AUDIT_CHAIN_LOCK: Final = 7_201_835_001


@dataclass(frozen=True, slots=True)
class AuditRow:
    seq: int
    id: UUID
    actor_id: UUID | None
    action: str
    entity_type: str
    entity_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    request_id: str | None
    created_at: datetime
    prev_hash: str
    hash: str


async def lock_chain(conn: AsyncConnection) -> None:
    """Serialise appends until the end of the transaction.

    This must be its own statement. Under READ COMMITTED the next statement then sees the row that
    the previous holder of the lock committed.
    """
    await conn.execute(select(func.pg_advisory_xact_lock(literal(AUDIT_CHAIN_LOCK, BigInteger))))


async def last_link(conn: AsyncConnection) -> tuple[int, str] | None:
    """The `(seq, hash)` of the newest row, or None when the log is empty."""
    row = (
        await conn.execute(select(logs.c.seq, logs.c.hash).order_by(logs.c.seq.desc()).limit(1))
    ).one_or_none()
    return None if row is None else (row.seq, row.hash)


async def insert_row(conn: AsyncConnection, row: AuditRow) -> None:
    await conn.execute(
        insert(logs).values(
            seq=row.seq,
            id=row.id,
            actor_id=row.actor_id,
            action=row.action,
            entity_type=row.entity_type,
            entity_id=row.entity_id,
            before=row.before,
            after=row.after,
            request_id=row.request_id,
            created_at=row.created_at,
            prev_hash=row.prev_hash,
            hash=row.hash,
        )
    )


async def rows_after(conn: AsyncConnection, seq: int, limit: int) -> list[AuditRow]:
    """The next rows of the chain, oldest first."""
    result = await conn.execute(
        select(logs).where(logs.c.seq > seq).order_by(logs.c.seq).limit(limit)
    )
    return [AuditRow(**row) for row in result.mappings()]


async def list_page(
    conn: AsyncConnection, *, limit: int, before: tuple[datetime, int] | None = None
) -> list[AuditRow]:
    """Newest first. `before` is the `(created_at, seq)` of the last row already returned."""
    statement = select(logs)
    if before is not None:
        position = tuple_(
            literal(before[0], DateTime(timezone=True)), literal(before[1], BigInteger)
        )
        statement = statement.where(tuple_(logs.c.created_at, logs.c.seq) < position)
    result = await conn.execute(
        statement.order_by(logs.c.created_at.desc(), logs.c.seq.desc()).limit(limit)
    )
    return [AuditRow(**row) for row in result.mappings()]
