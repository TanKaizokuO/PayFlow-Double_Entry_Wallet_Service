"""The hash-chained audit log.

Every row stores the hash of the row before it, so changing, deleting or reordering a row breaks
the chain. One limit is inherent: cutting off the newest rows leaves a shorter but valid chain.
Detecting that needs the last hash to be stored somewhere outside this database.
"""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.clock import utcnow
from payflow.core.db import transaction
from payflow.core.faults import AUDIT_BEFORE_INSERT, fault_point
from payflow.core.logging import get_logger
from payflow.core.metrics import audit_verify_breaks
from payflow.core.pagination import decode_int_cursor, encode_cursor
from payflow.repositories import audit as audit_repo
from payflow.repositories.audit import AuditRow

if TYPE_CHECKING:
    from payflow.services.side_effects import DomainChange

log = get_logger(__name__)

GENESIS_HASH: Final = "0" * 64
VERIFY_BATCH_SIZE: Final = 1_000

BreakReason = Literal["hash_mismatch", "prev_link", "seq_gap"]


@dataclass(frozen=True, slots=True)
class AuditBreak:
    """The first row whose check failed. For a gap, it is the first row after the gap."""

    seq: int
    reason: BreakReason


@dataclass(frozen=True, slots=True)
class AuditVerifyReport:
    ok: bool
    checked: int
    first_break: AuditBreak | None


@dataclass(frozen=True, slots=True)
class AuditPage:
    items: list[AuditRow]
    next_cursor: str | None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"{type(value).__name__} cannot be written to the audit log")


def _plain_json(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """The value as it will look when it is read back from JSONB, so that both hash the same."""
    if value is None:
        return None
    plain: dict[str, Any] = json.loads(json.dumps(value, default=_json_default))
    return plain


def _iso(value: datetime) -> str:
    # The database may return another UTC offset for the same instant.
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def compute_hash(row: AuditRow) -> str:
    """The hash of a row: SHA-256 over its canonical JSON, `prev_hash` included."""
    content = {
        "seq": row.seq,
        "prev_hash": row.prev_hash,
        "actor_id": None if row.actor_id is None else str(row.actor_id),
        "action": row.action,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "before": row.before,
        "after": row.after,
        "request_id": row.request_id,
        "created_at_iso": _iso(row.created_at),
    }
    return hashlib.sha256(_canonical_json(content).encode()).hexdigest()


async def append(conn: AsyncConnection, change: "DomainChange") -> None:
    """Add one row to the chain, in the caller's transaction.

    If this fails, the caller's transaction must fail too: no state change without its audit row.
    """
    before = _plain_json(change.before)
    after = _plain_json(change.after)

    await audit_repo.lock_chain(conn)
    last_seq, last_hash = await audit_repo.last_link(conn) or (0, GENESIS_HASH)
    unhashed = AuditRow(
        seq=last_seq + 1,
        id=uuid4(),
        actor_id=change.actor_id,
        action=change.action,
        entity_type=change.entity_type,
        entity_id=change.entity_id,
        before=before,
        after=after,
        request_id=change.request_id,
        created_at=utcnow(),
        prev_hash=last_hash,
        hash="",
    )
    await fault_point(AUDIT_BEFORE_INSERT)
    await audit_repo.insert_row(conn, replace(unhashed, hash=compute_hash(unhashed)))


def _check(row: AuditRow, expected_seq: int, expected_prev: str) -> BreakReason | None:
    if row.seq != expected_seq:
        return "seq_gap"
    if row.prev_hash != expected_prev:
        return "prev_link"
    if row.hash != compute_hash(row):
        return "hash_mismatch"
    return None


async def verify() -> AuditVerifyReport:
    """Walk the whole chain on one snapshot and report the first break.

    `checked` counts the rows that were read, including the broken one.
    """
    checked = 0
    last_seq, last_hash = 0, GENESIS_HASH
    first_break: AuditBreak | None = None

    async with transaction(isolation="REPEATABLE READ", read_only=True) as conn:
        while first_break is None:
            rows = await audit_repo.rows_after(conn, last_seq, VERIFY_BATCH_SIZE)
            if not rows:
                break
            for row in rows:
                checked += 1
                reason = _check(row, last_seq + 1, last_hash)
                if reason is not None:
                    first_break = AuditBreak(seq=row.seq, reason=reason)
                    break
                last_seq, last_hash = row.seq, row.hash

    audit_verify_breaks.set(0 if first_break is None else 1)
    if first_break is not None:
        log.error("audit_chain_broken", seq=first_break.seq, reason=first_break.reason)
    return AuditVerifyReport(ok=first_break is None, checked=checked, first_break=first_break)


async def list_page(limit: int, cursor: str | None = None) -> AuditPage:
    """One page of the log, newest first. The caller has already checked `limit` and the role."""
    before = None if cursor is None else decode_int_cursor(cursor)

    async with transaction(read_only=True) as conn:
        # One extra row tells whether there is a next page.
        rows = await audit_repo.list_page(conn, limit=limit + 1, before=before)
    items = rows[:limit]
    has_more = len(rows) > limit
    return AuditPage(
        items=items,
        next_cursor=encode_cursor(items[-1].created_at, str(items[-1].seq)) if has_more else None,
    )
