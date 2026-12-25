"""Money movement: top-ups, transfers and reversals.

Each movement is one READ COMMITTED transaction: lock the wallets in id order, check the
funds, write the transaction and its entries, move the cached balances, complete the
idempotency key, record the side effects, commit. Either all of it is visible or none of it.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.authz import Role, ensure_access, ensure_role, not_found
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.context import request_id_var
from payflow.core.db import sqlstate, transaction
from payflow.core.deps import Actor
from payflow.core.errors import AppError, ErrorCode
from payflow.core.faults import (
    LEDGER_AFTER_COMMIT,
    LEDGER_AFTER_LOCK,
    LEDGER_BEFORE_COMMIT,
    fault_point,
)
from payflow.core.logging import get_logger
from payflow.core.metrics import db_lock_retries_total, transfers_total
from payflow.core.money import Money
from payflow.core.pagination import DEFAULT_LIMIT, decode_int_cursor, encode_cursor
from payflow.repositories import ledger as ledger_repo
from payflow.repositories import wallets as wallet_repo
from payflow.repositories.ledger import (
    EntryDraft,
    TransactionKind,
    TransactionRow,
    TransactionStatus,
)
from payflow.repositories.wallets import WalletKind, WalletRow
from payflow.services import side_effects
from payflow.services.idempotency import IdemContext, StoredResponse, complete
from payflow.services.side_effects import DomainChange
from payflow.services.transaction_state import assert_reversible, assert_transition

log = get_logger(__name__)

SERIALIZATION_FAILURE = "40001"
DEADLOCK_DETECTED = "40P01"
LOCK_NOT_AVAILABLE = "55P03"
BACKOFF_BASE_S = 0.020
CREATED = 201


async def with_tx_retry[T](attempt: Callable[[], Awaitable[T]], *, transaction_id: UUID) -> T:
    """Run `attempt`, which opens its own transaction, and retry it on a lost lock conflict.

    PostgreSQL has rolled the transaction back when it reports 40001 or 40P01, so running it
    again cannot post twice. A lock timeout is not retried: the client is told to come back.
    """
    max_retries = get_settings().tx_max_retries
    retries = 0
    while True:
        try:
            return await attempt()
        except DBAPIError as exc:
            state = sqlstate(exc)
            if state == LOCK_NOT_AVAILABLE:
                raise AppError(
                    ErrorCode.LOCK_TIMEOUT,
                    "The wallet is busy, try again",
                    headers={"Retry-After": "1"},
                ) from exc
            if state not in (SERIALIZATION_FAILURE, DEADLOCK_DETECTED):
                raise
            if retries >= max_retries:
                raise AppError(
                    ErrorCode.CONCURRENCY_RETRY_EXHAUSTED,
                    "Too many conflicting requests, try again",
                    headers={"Retry-After": "1"},
                ) from exc
        delay = BACKOFF_BASE_S * 2**retries * random.uniform(0.5, 1.5)
        retries += 1
        db_lock_retries_total.inc()
        log.warning("tx_retry", attempt=retries, sqlstate=state, transaction_id=str(transaction_id))
        await asyncio.sleep(delay)


async def topup(
    actor: Actor, wallet_id: UUID, amount: Money, idem: IdemContext | None
) -> StoredResponse:
    """Credit a user wallet from the system funding wallet of its currency."""
    _require_positive(amount)
    ensure_role(actor, Role.CUSTOMER, Role.ADMIN)
    txn_id = uuid4()

    async def attempt() -> StoredResponse:
        async with transaction() as conn:
            await _set_lock_timeout(conn)
            target = await wallet_repo.get(conn, wallet_id)
            if target is None or target.kind is WalletKind.SYSTEM:
                raise not_found()
            ensure_access(actor, target.user_id)
            _require_currency(amount, target)
            source = await _system_wallet(conn, amount.currency)

            locked = await wallet_repo.lock_for_update(conn, [source.id, target.id])
            await fault_point(LEDGER_AFTER_LOCK)
            now = utcnow()
            txn, balances = await _post(
                conn,
                txn_id=txn_id,
                kind=TransactionKind.TOPUP,
                actor=actor,
                amount=amount,
                source_id=source.id,
                target_id=target.id,
                drafts=_pair(source.id, target.id, amount),
                locked=locked,
                idem=idem,
                now=now,
            )
            response = await _finish(conn, txn, idem)
            await side_effects.record(conn, _posted(actor, txn, locked, balances))
            await fault_point(LEDGER_BEFORE_COMMIT)
        return response

    response = await with_tx_retry(attempt, transaction_id=txn_id)
    await fault_point(LEDGER_AFTER_COMMIT)
    return response


async def transfer(
    actor: Actor,
    from_wallet: UUID,
    to_wallet: UUID,
    amount: Money,
    idem: IdemContext | None,
    *,
    _unsorted_locks: bool = False,
) -> StoredResponse:
    """Move money from the actor's wallet to any existing user wallet of the same currency.

    Even an admin moves money only out of an own wallet. `_unsorted_locks` exists for the
    control test that provokes deadlocks.
    """
    _require_positive(amount)
    ensure_role(actor, Role.CUSTOMER, Role.ADMIN)
    if from_wallet == to_wallet:
        raise AppError(ErrorCode.SAME_WALLET_TRANSFER, "Source and target wallet are the same")
    lock = wallet_repo.lock_in_given_order if _unsorted_locks else wallet_repo.lock_for_update
    txn_id = uuid4()

    async def attempt() -> StoredResponse:
        async with transaction() as conn:
            await _set_lock_timeout(conn)
            source = await wallet_repo.get(conn, from_wallet)
            if source is None or source.user_id != actor.user_id:
                raise not_found()
            target = await wallet_repo.get(conn, to_wallet)
            if target is None or target.kind is WalletKind.SYSTEM:
                raise not_found()
            _require_currency(amount, source)
            _require_currency(amount, target)

            locked = await lock(conn, [source.id, target.id])
            await fault_point(LEDGER_AFTER_LOCK)
            now = utcnow()
            txn, balances = await _post(
                conn,
                txn_id=txn_id,
                kind=TransactionKind.TRANSFER,
                actor=actor,
                amount=amount,
                source_id=source.id,
                target_id=target.id,
                drafts=_pair(source.id, target.id, amount),
                locked=locked,
                idem=idem,
                now=now,
            )
            response = await _finish(conn, txn, idem)
            await side_effects.record(conn, _posted(actor, txn, locked, balances))
            await fault_point(LEDGER_BEFORE_COMMIT)
        return response

    try:
        response = await with_tx_retry(attempt, transaction_id=txn_id)
    except AppError as exc:
        if exc.code is ErrorCode.WALLET_INSUFFICIENT_FUNDS:
            # The attempt is rolled back. Keep a trace of it in a transaction of its own.
            await _record_failure(actor, txn_id, from_wallet, to_wallet, amount, exc.code)
            transfers_total.labels(status=TransactionStatus.FAILED.value).inc()
        raise
    transfers_total.labels(status=TransactionStatus.POSTED.value).inc()
    await fault_point(LEDGER_AFTER_COMMIT)
    return response


async def reverse(
    actor: Actor, transaction_id: UUID, reason: str, idem: IdemContext | None
) -> StoredResponse:
    """Post a new transaction that negates the original. No existing entry is touched.

    A reversal without funds is not stored as a failed transaction: the unique link to the
    original would then block a later reversal that could succeed.
    """
    ensure_role(actor, Role.SUPPORT, Role.ADMIN)
    txn_id = uuid4()

    async def attempt() -> tuple[StoredResponse, TransactionKind]:
        async with transaction() as conn:
            await _set_lock_timeout(conn)
            # This row lock makes a second, concurrent reversal wait and then see `reversed`.
            original = await ledger_repo.lock_transaction(conn, transaction_id)
            if original is None:
                raise not_found()
            assert_reversible(original.kind, original.status)
            original_entries = await ledger_repo.entries_for_transaction(conn, original.id)

            locked = await wallet_repo.lock_for_update(
                conn, [entry.wallet_id for entry in original_entries]
            )
            await fault_point(LEDGER_AFTER_LOCK)
            now = utcnow()
            reversal, balances = await _post(
                conn,
                txn_id=txn_id,
                kind=TransactionKind.REVERSAL,
                actor=actor,
                amount=Money(original.amount_minor, original.currency),
                source_id=original.to_wallet_id,
                target_id=original.from_wallet_id,
                drafts=[
                    EntryDraft(entry.wallet_id, -entry.amount_minor) for entry in original_entries
                ],
                locked=locked,
                idem=idem,
                now=now,
                reverses=original.id,
            )
            await ledger_repo.update_status(
                conn, original.id, TransactionStatus.REVERSED, now, reversed_by=reversal.id
            )
            response = await _finish(conn, reversal, idem)
            await side_effects.record(
                conn,
                DomainChange(
                    actor_id=actor.user_id,
                    action="transaction.reversed",
                    entity_type="transaction",
                    entity_id=str(original.id),
                    before={"status": original.status.value, "balances": _balances(locked)},
                    after={
                        "status": TransactionStatus.REVERSED.value,
                        "reversed_by": str(reversal.id),
                        "reason": reason,
                        "balances": balances,
                    },
                    event_type="transaction.reversed",
                    payload={
                        "transaction_id": str(original.id),
                        "reason": reason,
                        "reversal": transaction_body(reversal),
                    },
                    request_id=request_id_var.get(),
                ),
            )
            await fault_point(LEDGER_BEFORE_COMMIT)
        return response, original.kind

    response, original_kind = await with_tx_retry(attempt, transaction_id=txn_id)
    if original_kind is TransactionKind.TRANSFER:
        transfers_total.labels(status=TransactionStatus.REVERSED.value).inc()
    await fault_point(LEDGER_AFTER_COMMIT)
    return response


async def get_transaction(transaction_id: UUID) -> dict[str, Any]:
    """The transaction as a response body. The route has already checked the access."""
    async with transaction(read_only=True) as conn:
        txn = await ledger_repo.get_transaction(conn, transaction_id)
    if txn is None:
        raise not_found()
    return transaction_body(txn)


async def list_wallet_transactions(
    wallet_id: UUID, cursor: str | None = None, limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """One page of a wallet's posted movements, newest first."""
    after = None if cursor is None else decode_int_cursor(cursor)
    async with transaction(read_only=True) as conn:
        if await wallet_repo.get(conn, wallet_id) is None:
            raise not_found()
        # One row more than asked for tells whether there is a next page.
        rows = await ledger_repo.list_wallet_transactions(conn, wallet_id, after, limit + 1)
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = encode_cursor(page[-1].entry_created_at, str(page[-1].entry_id))
    return {
        "items": [
            {**transaction_body(row.transaction), "signed_amount_minor": row.entry_amount_minor}
            for row in page
        ],
        "next_cursor": next_cursor,
    }


def iso(value: datetime) -> str:
    """The format Pydantic uses, so that stored and fresh bodies look the same."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def transaction_body(txn: TransactionRow) -> dict[str, Any]:
    """The JSON body of a transaction, as returned to clients and stored for replays."""
    return {
        "id": str(txn.id),
        "kind": txn.kind.value,
        "status": txn.status.value,
        "amount_minor": txn.amount_minor,
        "currency": txn.currency,
        "from_wallet_id": str(txn.from_wallet_id),
        "to_wallet_id": str(txn.to_wallet_id),
        "reverses_transaction_id": _optional_str(txn.reverses_transaction_id),
        "reversed_by": _optional_str(txn.reversed_by),
        "failure_code": txn.failure_code,
        "created_at": iso(txn.created_at),
        "updated_at": iso(txn.updated_at),
    }


async def _post(
    conn: AsyncConnection,
    *,
    txn_id: UUID,
    kind: TransactionKind,
    actor: Actor,
    amount: Money,
    source_id: UUID,
    target_id: UUID,
    drafts: Sequence[EntryDraft],
    locked: Mapping[UUID, WalletRow],
    idem: IdemContext | None,
    now: datetime,
    reverses: UUID | None = None,
) -> tuple[TransactionRow, dict[str, int]]:
    """Write a balanced, posted transaction. Returns it with the new wallet balances.

    `now` is taken after the locks, so the entries of a wallet are in time order.
    """
    _require_funds(locked, drafts)
    pending = await ledger_repo.insert_transaction(
        conn,
        id=txn_id,
        kind=kind,
        amount_minor=amount.amount_minor,
        currency=amount.currency,
        initiated_by=actor.user_id,
        from_wallet_id=source_id,
        to_wallet_id=target_id,
        request_id=request_id_var.get(),
        now=now,
        reverses_transaction_id=reverses,
        idempotency_key_id=None if idem is None else idem.id,
    )
    await ledger_repo.insert_entries(conn, txn_id, amount.currency, drafts, now)
    balances = {
        str(draft.wallet_id): await wallet_repo.apply_delta(
            conn, draft.wallet_id, draft.amount_minor
        )
        for draft in drafts
    }
    assert_transition(pending.status, TransactionStatus.POSTED)
    posted = await ledger_repo.update_status(conn, txn_id, TransactionStatus.POSTED, now)
    return posted, balances


async def _finish(
    conn: AsyncConnection, txn: TransactionRow, idem: IdemContext | None
) -> StoredResponse:
    """Complete the idempotency key in the transaction that posts the money (D-05)."""
    body = transaction_body(txn)
    if idem is not None:
        await complete(conn, idem, CREATED, body, txn.id)
    return StoredResponse(status_code=CREATED, body=body, replayed=False)


async def _record_failure(
    actor: Actor,
    txn_id: UUID,
    from_wallet: UUID,
    to_wallet: UUID,
    amount: Money,
    code: ErrorCode,
) -> None:
    """Store the refused transfer as a `failed` transaction without entries.

    It is not linked to the idempotency key: that link means "this key posted money".
    """

    async def attempt() -> None:
        async with transaction() as conn:
            await _set_lock_timeout(conn)
            # The foreign keys lock both wallets too. Without the sorted locks first, that
            # could deadlock with a transfer in the other direction.
            await wallet_repo.lock_for_update(conn, [from_wallet, to_wallet])
            now = utcnow()
            pending = await ledger_repo.insert_transaction(
                conn,
                id=txn_id,
                kind=TransactionKind.TRANSFER,
                amount_minor=amount.amount_minor,
                currency=amount.currency,
                initiated_by=actor.user_id,
                from_wallet_id=from_wallet,
                to_wallet_id=to_wallet,
                request_id=request_id_var.get(),
                now=now,
            )
            assert_transition(pending.status, TransactionStatus.FAILED)
            failed = await ledger_repo.update_status(
                conn, txn_id, TransactionStatus.FAILED, now, failure_code=code.value
            )
            await side_effects.record(
                conn,
                DomainChange(
                    actor_id=actor.user_id,
                    action="transaction.failed",
                    entity_type="transaction",
                    entity_id=str(txn_id),
                    before=None,
                    after={"status": failed.status.value, "failure_code": code.value},
                    event_type="transaction.failed",
                    payload=transaction_body(failed),
                    request_id=request_id_var.get(),
                ),
            )

    await with_tx_retry(attempt, transaction_id=txn_id)


def _posted(
    actor: Actor,
    txn: TransactionRow,
    locked: Mapping[UUID, WalletRow],
    balances: dict[str, int],
) -> DomainChange:
    return DomainChange(
        actor_id=actor.user_id,
        action="transaction.posted",
        entity_type="transaction",
        entity_id=str(txn.id),
        before={"balances": _balances(locked)},
        after={"status": txn.status.value, "kind": txn.kind.value, "balances": balances},
        event_type="transaction.posted",
        payload=transaction_body(txn),
        request_id=request_id_var.get(),
    )


def _pair(source_id: UUID, target_id: UUID, amount: Money) -> list[EntryDraft]:
    return [
        EntryDraft(source_id, -amount.amount_minor),
        EntryDraft(target_id, amount.amount_minor),
    ]


def _balances(locked: Mapping[UUID, WalletRow]) -> dict[str, int]:
    return {str(wallet.id): wallet.balance_minor for wallet in locked.values()}


def _require_funds(locked: Mapping[UUID, WalletRow], drafts: Sequence[EntryDraft]) -> None:
    """A readable 422. The CHECK on `wallets` is the backstop."""
    for draft in drafts:
        wallet = locked[draft.wallet_id]
        if wallet.kind is WalletKind.USER and wallet.balance_minor + draft.amount_minor < 0:
            raise AppError(
                ErrorCode.WALLET_INSUFFICIENT_FUNDS,
                f"Wallet balance is {wallet.balance_minor}, requested {-draft.amount_minor}",
                balance_minor=wallet.balance_minor,
                requested_minor=-draft.amount_minor,
            )


def _require_positive(amount: Money) -> None:
    if amount.amount_minor <= 0:
        raise AppError(ErrorCode.AMOUNT_INVALID, "The amount must be greater than zero")


def _require_currency(amount: Money, wallet: WalletRow) -> None:
    if wallet.currency != amount.currency:
        raise AppError(
            ErrorCode.CURRENCY_MISMATCH,
            f"The wallet holds {wallet.currency}, not {amount.currency}",
        )


async def _system_wallet(conn: AsyncConnection, currency: str) -> WalletRow:
    wallet = await wallet_repo.get_system(conn, currency)
    if wallet is None:
        # First top-up in a newly configured currency.
        await wallet_repo.ensure_system_wallets(conn, [currency], utcnow())
        wallet = await wallet_repo.get_system(conn, currency)
    if wallet is None:
        raise LookupError(f"no system wallet for {currency}")
    return wallet


async def _set_lock_timeout(conn: AsyncConnection) -> None:
    """`SET LOCAL lock_timeout`, in the form that accepts a bound value."""
    await conn.execute(
        text("SELECT set_config('lock_timeout', :value, true)"),
        {"value": f"{get_settings().lock_timeout_ms}ms"},
    )


def _optional_str(value: UUID | None) -> str | None:
    return None if value is None else str(value)
