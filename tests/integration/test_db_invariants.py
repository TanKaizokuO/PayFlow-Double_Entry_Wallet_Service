"""The database refuses broken ledgers even if the application asks for them.

Everything here runs as `payflow_app`, the role of the running service.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.core.clock import utcnow
from payflow.core.db import sqlstate, transaction
from payflow.repositories import ledger as ledger_repo
from payflow.repositories import wallets as wallet_repo
from payflow.repositories.ledger import EntryDraft, TransactionKind, TransactionStatus
from tests.support.factories import create_user, create_wallet
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, fetch

CHECK_VIOLATION = "23514"
FOREIGN_KEY_VIOLATION = "23503"
UNIQUE_VIOLATION = "23505"
INSUFFICIENT_PRIVILEGE = "42501"
FUNDED = 1_000


@dataclass(frozen=True)
class World:
    user_id: UUID
    wallet: UUID
    system: UUID
    topup: UUID


@pytest.fixture
async def world(client: httpx.AsyncClient) -> World:
    user = await create_user(client)
    wallet = UUID(await create_wallet(client, user, funded=FUNDED))
    (topup,) = await fetch("SELECT id FROM transactions")
    async with transaction() as conn:
        system = await wallet_repo.get_system(conn, "INR")
    assert system is not None
    return World(user.id, wallet, system.id, topup["id"])


async def _insert_transaction(conn: AsyncConnection, world: World, amount: int = 100) -> UUID:
    txn = await ledger_repo.insert_transaction(
        conn,
        id=uuid4(),
        kind=TransactionKind.TOPUP,
        amount_minor=amount,
        currency="INR",
        initiated_by=world.user_id,
        from_wallet_id=world.system,
        to_wallet_id=world.wallet,
        request_id=None,
        now=utcnow(),
    )
    return txn.id


async def _entry_count() -> int:
    (row,) = await fetch("SELECT COUNT(*) AS n FROM ledger_entries")
    return int(row["n"])


async def test_balance_of_a_user_wallet_cannot_go_negative(world: World) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await wallet_repo.apply_delta(conn, world.wallet, -FUNDED - 1)
    assert sqlstate(caught.value) == CHECK_VIOLATION
    assert "wallet_balance_non_negative" in str(caught.value)
    assert await balance_of(world.wallet) == FUNDED


async def test_system_wallet_may_go_negative(world: World) -> None:
    assert await balance_of(world.system) == -FUNDED
    async with transaction() as conn:
        await assert_all_invariants(conn)


@pytest.mark.parametrize(
    "amounts", [(-100, 99), (100, 100), (-100,)], ids=["off-by-one", "same-sign", "single-entry"]
)
async def test_unbalanced_entries_fail_at_commit(world: World, amounts: tuple[int, ...]) -> None:
    before = await _entry_count()
    reached_commit = False
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            txn_id = await _insert_transaction(conn, world)
            drafts = [
                EntryDraft(wallet, amount)
                for wallet, amount in zip((world.system, world.wallet), amounts, strict=False)
            ]
            await ledger_repo.insert_entries(conn, txn_id, "INR", drafts, utcnow())
            reached_commit = True
    assert reached_commit, "the check must be deferred to COMMIT"
    assert sqlstate(caught.value) == CHECK_VIOLATION
    assert "is not balanced" in str(caught.value)
    assert await _entry_count() == before


async def test_a_posted_transaction_cannot_get_a_late_entry(world: World) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await ledger_repo.insert_entries(
                conn, world.topup, "INR", [EntryDraft(world.wallet, 5)], utcnow()
            )
    assert sqlstate(caught.value) == CHECK_VIOLATION


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_entries SET amount_minor = 1",
        "DELETE FROM ledger_entries",
        "TRUNCATE ledger_entries",
        "DELETE FROM transactions",
        "DELETE FROM wallets",
    ],
)
async def test_history_cannot_be_rewritten(world: World, statement: str) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await conn.execute(text(statement))
    assert sqlstate(caught.value) == INSUFFICIENT_PRIVILEGE


async def test_entry_currency_must_match_its_wallet(world: World) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            txn_id = await _insert_transaction(conn, world)
            drafts = [EntryDraft(world.system, -100), EntryDraft(world.wallet, 100)]
            await ledger_repo.insert_entries(conn, txn_id, "USD", drafts, utcnow())
    assert sqlstate(caught.value) == FOREIGN_KEY_VIOLATION


async def test_zero_entry_is_refused(world: World) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await ledger_repo.insert_entries(
                conn, world.topup, "INR", [EntryDraft(world.wallet, 0)], utcnow()
            )
    assert "ledger_entry_amount_non_zero" in str(caught.value)


@pytest.mark.parametrize(
    "assignment",
    [
        "amount_minor = 5",
        "currency = 'USD'",
        "kind = 'transfer'",
        "initiated_by = gen_random_uuid()",
        "from_wallet_id = to_wallet_id, to_wallet_id = from_wallet_id",
        "created_at = now()",
        "request_id = 'forged'",
        "idempotency_key_id = gen_random_uuid()",
    ],
)
async def test_transaction_facts_are_immutable(world: World, assignment: str) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await conn.execute(
                text(f"UPDATE transactions SET {assignment} WHERE id = :id"), {"id": world.topup}
            )
    assert sqlstate(caught.value) == CHECK_VIOLATION
    assert "is immutable" in str(caught.value)


async def test_transaction_status_may_change(world: World) -> None:
    async with transaction() as conn:
        txn_id = await _insert_transaction(conn, world)
        row = await ledger_repo.update_status(
            conn, txn_id, TransactionStatus.FAILED, utcnow(), failure_code="TEST"
        )
    assert (row.status, row.failure_code) == (TransactionStatus.FAILED, "TEST")


async def test_reversed_needs_a_link_to_the_reversal(world: World) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await ledger_repo.update_status(conn, world.topup, TransactionStatus.REVERSED, utcnow())
    assert "transaction_reversed_has_reversal" in str(caught.value)


async def test_a_transaction_has_at_most_one_reversal(world: World) -> None:
    async def insert_reversal(conn: AsyncConnection) -> Any:
        return await ledger_repo.insert_transaction(
            conn,
            id=uuid4(),
            kind=TransactionKind.REVERSAL,
            amount_minor=FUNDED,
            currency="INR",
            initiated_by=world.user_id,
            from_wallet_id=world.wallet,
            to_wallet_id=world.system,
            request_id=None,
            now=utcnow(),
            reverses_transaction_id=world.topup,
        )

    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await insert_reversal(conn)
            await insert_reversal(conn)
    assert sqlstate(caught.value) == UNIQUE_VIOLATION


async def test_one_system_wallet_per_currency(world: World) -> None:
    async with transaction() as conn:
        await wallet_repo.ensure_system_wallets(conn, ["INR", "USD", "INR"], utcnow())
    rows = await fetch("SELECT currency FROM wallets WHERE kind = 'system' ORDER BY currency")
    assert [row["currency"] for row in rows] == ["EUR", "INR", "USD"]
