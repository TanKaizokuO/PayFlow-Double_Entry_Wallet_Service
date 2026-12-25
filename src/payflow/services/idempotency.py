"""Insert-first idempotency (D-05).

1. `begin` claims the key in its own committed transaction, before any business work.
2. The business function posts the money and calls `complete` in **one** transaction. "Posted" and
   "key completed" can therefore never disagree, whenever the process dies.
3. A crash leaves the key `in_progress`. That proves that the business transaction did not commit,
   so the sweeper may free the key for a retry.

Every claim has an attempt number. A request that was so slow that the sweeper freed its key can
no longer complete it, and so its business transaction rolls back.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.context import request_id_var
from payflow.core.db import transaction
from payflow.core.errors import AppError, ErrorCode, problem_body
from payflow.core.faults import IDEM_AFTER_BEGIN, IDEM_BEFORE_STORE_ERROR, fault_point
from payflow.core.logging import get_logger
from payflow.core.metrics import idempotency_replays_total, idempotency_sweeps_total
from payflow.repositories import idempotency as idempotency_repo
from payflow.repositories import ledger as ledger_repo

log = get_logger(__name__)

SWEEP_BATCH_SIZE: Final = 500
_BEGIN_TRIES: Final = 3


@dataclass(frozen=True, slots=True)
class IdemContext:
    """The claim that a running request holds on its key."""

    id: UUID
    user_id: UUID
    key: str
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


class IdempotencyClaimLost(AppError):
    """The key was swept while this request was still running. Nothing of it was committed."""

    def __init__(self) -> None:
        super().__init__(
            ErrorCode.IDEMPOTENCY_IN_PROGRESS,
            "This request took too long and lost its idempotency key. Retry with the same key.",
            headers={"Retry-After": "1"},
        )


def request_hash(method: str, route_template: str, instance: str, body: dict[str, Any]) -> str:
    """SHA-256 of what the request asks for.

    `instance` is the real path. Without it, a key used for a top-up of one wallet would replay
    for a top-up of another wallet with the same amount.
    """
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    text = "\n".join((method.upper(), route_template, instance, canonical))
    return hashlib.sha256(text.encode()).hexdigest()


def _in_progress() -> AppError:
    return AppError(
        ErrorCode.IDEMPOTENCY_IN_PROGRESS,
        "A request with this Idempotency-Key is still in progress.",
        headers={"Retry-After": "1"},
    )


async def begin(
    user_id: UUID,
    key: str,
    method: str,
    route_template: str,
    body: dict[str, Any],
    *,
    instance: str = "",
) -> IdemContext | StoredResponse:
    """Claim the key, or return the stored answer. Commits before it returns.

    Raises 409 while another request holds the key, and 422 if the key was used for something else.
    """
    wanted_hash = request_hash(method, route_template, instance, body)
    # More than one round is needed only if the row is purged between the insert and the select.
    for _ in range(_BEGIN_TRIES):
        now = utcnow()
        expires_at = now + timedelta(seconds=get_settings().idempotency_ttl_s)
        async with transaction() as conn:
            key_id = uuid4()
            if await idempotency_repo.insert_new(
                conn,
                key_id=key_id,
                user_id=user_id,
                key=key,
                method=method.upper(),
                path=route_template,
                request_hash=wanted_hash,
                now=now,
                expires_at=expires_at,
            ):
                return IdemContext(id=key_id, user_id=user_id, key=key)

            row = await idempotency_repo.get(conn, user_id, key)
            if row is None:
                continue
            if row.status == "in_progress":
                raise _in_progress()
            if row.request_hash != wanted_hash:
                raise AppError(
                    ErrorCode.IDEMPOTENCY_KEY_REUSED,
                    "This Idempotency-Key was already used for a different request.",
                )
            if row.status == "completed":
                if row.response_status is None or row.response_body is None:
                    raise RuntimeError(f"idempotency key {row.id} is completed without a response")
                idempotency_replays_total.inc()
                return StoredResponse(row.response_status, row.response_body, replayed=True)

            attempt = await idempotency_repo.reclaim_failed(
                conn, row.id, now=now, expires_at=expires_at
            )
            if attempt is None:
                raise _in_progress()
            return IdemContext(id=row.id, user_id=user_id, key=key, attempt=attempt)
    raise _in_progress()


async def complete(
    conn: AsyncConnection,
    idem: IdemContext,
    status_code: int,
    body: dict[str, Any],
    transaction_id: UUID | None,
) -> None:
    """Store the answer in the business transaction, so that both commit or neither does.

    Raises if this request no longer holds the key. The caller's transaction must then roll back.
    """
    completed = await idempotency_repo.complete(
        conn,
        idem.id,
        idem.attempt,
        response_status=status_code,
        response_body=body,
        transaction_id=transaction_id,
    )
    if not completed:
        raise IdempotencyClaimLost


async def store_failure(idem: IdemContext, exc: AppError, instance: str) -> bool:
    """Store a deterministic 4xx as the answer for this key, after the business rollback.

    False means that this request no longer holds the key, so its answer is not final.
    """
    await fault_point(IDEM_BEFORE_STORE_ERROR)
    body = problem_body(exc, instance, request_id_var.get())
    async with transaction() as conn:
        stored = await idempotency_repo.complete(
            conn,
            idem.id,
            idem.attempt,
            response_status=exc.status,
            response_body=body,
            transaction_id=None,
        )
    if not stored:
        log.warning("idempotency_failure_not_stored", key_id=str(idem.id), code=exc.code.value)
    return stored


async def mark_failed(idem: IdemContext) -> None:
    """Free the key after an unexpected error, so that the client can retry at once.

    Safe even if the outcome of the business commit is unknown. If it did commit, the key is
    already `completed` and this changes nothing. If the commit is still running, it holds the row
    lock and this waits for it.
    """
    async with transaction() as conn:
        await idempotency_repo.mark_failed(conn, idem.id, idem.attempt)


async def _release(idem: IdemContext) -> None:
    try:
        await mark_failed(idem)
    except Exception as exc:  # the first error is the one to report; the sweeper frees the key
        log.warning("idempotency_release_failed", key_id=str(idem.id), error=type(exc).__name__)


async def run_idempotent(
    *,
    user_id: UUID,
    key: str,
    method: str,
    route_template: str,
    body: dict[str, Any],
    instance: str,
    work: Callable[[IdemContext], Awaitable[StoredResponse]],
) -> StoredResponse:
    """Run `work` at most once per key, or replay its stored answer.

    `work` must call `complete` inside its own transaction. If the client disconnects, the
    cancelled request leaves the key `in_progress` and the sweeper decides, as after a crash.
    """
    claim = await begin(user_id, key, method, route_template, body, instance=instance)
    if isinstance(claim, StoredResponse):
        return claim
    try:
        await fault_point(IDEM_AFTER_BEGIN)
        return await work(claim)
    except IdempotencyClaimLost:
        raise
    except AppError as exc:
        if exc.status >= 500:
            await _release(claim)
            raise
        try:
            stored = await store_failure(claim, exc, instance)
        except Exception:
            # The client must not see a final answer that a retry would not repeat.
            await _release(claim)
            raise
        if not stored:
            # The key was swept meanwhile, and another attempt may still post the money.
            raise IdempotencyClaimLost from exc
        raise
    except Exception:
        await _release(claim)
        raise


async def _sweep_batch(locked_before: datetime) -> int:
    # Imported here because services.ledger imports this module.
    from payflow.services.ledger import transaction_body

    async with transaction() as conn:
        rows = await idempotency_repo.lock_stale(conn, locked_before, SWEEP_BATCH_SIZE)
        for row in rows:
            linked = await ledger_repo.transaction_for_idempotency_key(conn, row.id)
            if linked is None:
                await idempotency_repo.mark_failed(conn, row.id, row.attempt)
                log.warning("idempotency_key_swept", key_id=str(row.id), attempt=row.attempt)
                continue
            # Cannot happen while posting and completion share a transaction. If a bug ever breaks
            # that, freeing the key would be the worst answer: the money has already moved.
            await idempotency_repo.complete(
                conn,
                row.id,
                row.attempt,
                response_status=201,
                response_body=transaction_body(linked),
                transaction_id=linked.id,
            )
            log.error(
                "idempotency_key_completed_by_sweeper",
                key_id=str(row.id),
                transaction_id=str(linked.id),
            )
    return len(rows)


async def sweep_stale(now: datetime) -> int:
    """Resolve keys that have been in progress for longer than the stale limit.

    Returns the number of keys resolved. Several sweepers may run at the same time.
    """
    locked_before = now - timedelta(seconds=get_settings().idempotency_stale_after_s)
    total = 0
    while True:
        swept = await _sweep_batch(locked_before)
        total += swept
        if swept < SWEEP_BATCH_SIZE:
            break
    if total:
        idempotency_sweeps_total.inc(total)
    return total


async def purge_expired(now: datetime) -> int:
    """Delete keys past their lifetime. Their transactions stay and lose only the link."""
    async with transaction() as conn:
        purged = await idempotency_repo.delete_expired(conn, now)
    if purged:
        log.info("idempotency_keys_purged", count=purged)
    return purged
