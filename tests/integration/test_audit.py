"""The audit log commits with the change it describes, and shows every kind of tampering."""

import asyncio
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from payflow.core import faults
from payflow.core.config import get_settings
from payflow.core.db import sqlstate, transaction
from payflow.core.errors import AppError, ErrorCode
from payflow.repositories.audit import AuditRow
from payflow.services import audit
from payflow.services.audit import AuditBreak
from payflow.services.side_effects import DomainChange, record
from tests.support.api import with_key
from tests.support.factories import create_user, create_wallet
from tests.support.invariants import assert_all_invariants


def _change(number: int = 0) -> DomainChange:
    return DomainChange(
        actor_id=None,
        action="test.change",
        entity_type="test",
        entity_id=str(number),
        before=None,
        # Text and nesting, to check that the hash survives the round trip through JSONB.
        after={"number": number, "text": "₹ café", "nested": {"z": [1, None, True], "a": "x"}},
        event_type=None,
        payload={},
        request_id="r-1",
    )


async def _append(count: int) -> None:
    for number in range(count):
        async with transaction() as conn:
            await record(conn, _change(number))


async def _rows() -> list[AuditRow]:
    """Every row, oldest first."""
    return list(reversed((await audit.list_page(1_000)).items))


async def _tamper(engine: AsyncEngine, sql: str) -> None:
    async with engine.begin() as conn:
        assert (await conn.execute(text(sql))).rowcount == 1


async def test_empty_log_is_valid(clean_db: None) -> None:
    report = await audit.verify()
    assert (report.ok, report.checked, report.first_break) == (True, 0, None)


async def test_chain_starts_at_genesis_and_links_every_row(clean_db: None) -> None:
    await _append(3)
    rows = await _rows()
    assert [row.seq for row in rows] == [1, 2, 3]
    assert [row.prev_hash for row in rows] == [audit.GENESIS_HASH, rows[0].hash, rows[1].hash]
    report = await audit.verify()
    assert (report.ok, report.checked) == (True, 3)


async def test_verify_continues_across_batches(
    clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit, "VERIFY_BATCH_SIZE", 2)
    await _append(5)
    report = await audit.verify()
    assert (report.ok, report.checked) == (True, 5)


async def test_concurrent_appends_make_one_chain(clean_db: None) -> None:
    async def append(number: int) -> None:
        async with transaction() as conn:
            await record(conn, _change(number))

    await asyncio.gather(*(append(number) for number in range(25)))
    report = await audit.verify()
    assert (report.ok, report.checked) == (True, 25)


async def test_a_rolled_back_change_leaves_no_gap(clean_db: None) -> None:
    await _append(1)
    with pytest.raises(RuntimeError):
        async with transaction() as conn:
            await record(conn, _change())
            raise RuntimeError("roll back")
    await _append(1)
    assert [row.seq for row in await _rows()] == [1, 2]
    assert (await audit.verify()).ok


async def test_each_money_operation_writes_one_row(client: httpx.AsyncClient) -> None:
    sender = await create_user(client)
    receiver = await create_user(client)
    source = await create_wallet(client, sender, funded=1_000)
    target = await create_wallet(client, receiver)
    before = len(await _rows())

    async def transfer(amount: int) -> httpx.Response:
        return await client.post(
            "/v1/transactions/transfer",
            json={
                "from_wallet_id": source,
                "to_wallet_id": target,
                "amount_minor": amount,
                "currency": "INR",
            },
            headers=with_key(sender.headers),
        )

    posted = await transfer(300)
    assert posted.status_code == 201, posted.text
    rows = (await _rows())[before:]
    assert [row.action for row in rows] == ["transaction.posted"]
    assert rows[0].entity_id == posted.json()["id"]
    assert rows[0].actor_id == sender.id
    assert rows[0].before is not None and rows[0].after is not None
    assert rows[0].before["balances"] == {source: 1_000, target: 0}
    assert rows[0].after["balances"] == {source: 700, target: 300}

    assert (await transfer(5_000)).status_code == 422
    assert [row.action for row in (await _rows())[before + 1 :]] == ["transaction.failed"]
    assert (await audit.verify()).ok


async def test_a_failed_audit_write_rolls_the_money_back(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await create_user(client)
    wallet = await create_wallet(client, user)
    before = len(await _rows())

    faults.reset_faults()
    settings = get_settings().model_copy(update={"faults": "audit.before_insert=raise"})
    monkeypatch.setattr(faults, "get_settings", lambda: settings)
    response = await client.post(
        f"/v1/wallets/{wallet}/topup",
        json={"amount_minor": 500, "currency": "INR"},
        headers=with_key(user.headers),
    )
    assert response.status_code == 500

    async with transaction(read_only=True) as conn:
        for table in ("transactions", "ledger_entries"):
            count = await conn.execute(text(f"SELECT count(*) FROM {table}"))
            assert count.scalar_one() == 0, table
        balances = await conn.execute(text("SELECT DISTINCT balance_minor FROM wallets"))
        assert balances.scalars().all() == [0]
        await assert_all_invariants(conn)
    assert len(await _rows()) == before


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            """UPDATE audit_logs SET "after" = '{"number": 99}' WHERE seq = 3""",
            AuditBreak(3, "hash_mismatch"),
        ),
        ("UPDATE audit_logs SET actor_id = id WHERE seq = 3", AuditBreak(3, "hash_mismatch")),
        (
            "UPDATE audit_logs SET hash = repeat('a', 64) WHERE seq = 3",
            AuditBreak(3, "hash_mismatch"),
        ),
        (
            "UPDATE audit_logs SET prev_hash = repeat('a', 64) WHERE seq = 3",
            AuditBreak(3, "prev_link"),
        ),
        # The gap shows at the first row after it.
        ("DELETE FROM audit_logs WHERE seq = 3", AuditBreak(4, "seq_gap")),
        ("DELETE FROM audit_logs WHERE seq = 1", AuditBreak(2, "seq_gap")),
    ],
)
async def test_tampering_is_found(
    sql: str, expected: AuditBreak, clean_db: None, migrator_engine: AsyncEngine
) -> None:
    await _append(5)
    await _tamper(migrator_engine, sql)
    report = await audit.verify()
    assert not report.ok
    assert report.first_break == expected


async def test_rewriting_a_row_with_a_matching_hash_breaks_the_next_link(
    clean_db: None, migrator_engine: AsyncEngine
) -> None:
    """A careful attacker recomputes the hash of the changed row. The next row still tells."""
    await _append(5)
    row = (await _rows())[2]
    forged = audit.compute_hash(replace(row, action="test.forged"))
    await _tamper(
        migrator_engine,
        f"UPDATE audit_logs SET action = 'test.forged', hash = '{forged}' WHERE seq = 3",
    )
    assert (await audit.verify()).first_break == AuditBreak(4, "prev_link")


async def test_pages_have_no_duplicates_or_skips_while_rows_arrive(clean_db: None) -> None:
    await _append(10)
    expected = [row.seq for row in reversed(await _rows())]

    seen: list[int] = []
    cursor: str | None = None
    while True:
        page = await audit.list_page(3, cursor)
        seen += [row.seq for row in page.items]
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
        await _append(1)
    assert seen == expected


async def test_a_bad_cursor_is_refused(clean_db: None) -> None:
    with pytest.raises(AppError) as caught:
        await audit.list_page(10, "not-a-cursor")
    assert caught.value.code == ErrorCode.CURSOR_INVALID


@pytest.mark.parametrize(
    "sql",
    ["UPDATE audit_logs SET action = 'x'", "DELETE FROM audit_logs", "TRUNCATE audit_logs"],
)
async def test_the_app_role_cannot_change_the_log(sql: str, clean_db: None) -> None:
    await _append(1)
    with pytest.raises(DBAPIError) as caught:
        async with transaction() as conn:
            await conn.execute(text(sql))
    assert sqlstate(caught.value) == "42501"
