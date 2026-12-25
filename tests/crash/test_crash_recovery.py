"""Kill the real server in the middle of a transfer, then retry like a client would.

Each case checks the database directly, twice: after the crash (nothing half done, nothing lost)
and after the retry (the money moved exactly once). All transfers are counted, not only those
linked to the key, so a second posting without a key would be found too.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from payflow.core.authz import Role
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.deps import Actor
from payflow.core.faults import CRASH_EXIT_CODE
from payflow.core.money import Money
from payflow.services import audit, ledger
from payflow.services.idempotency import sweep_stale
from tests.crash.conftest import Server, StartServer
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.invariants import assert_all_invariants

FUNDED = 10_000
AMOUNT = 2_500

BEFORE_COMMIT = [
    "idem.after_begin",
    "ledger.after_lock",
    "audit.before_insert",
    "ledger.before_commit",
]


@dataclass(frozen=True, slots=True)
class Scenario:
    """One transfer that a client wants to happen once, however often it has to send it."""

    sender: TestUser
    source: str
    target: str
    key: str
    amount: int = AMOUNT

    async def send(self, server: Server) -> httpx.Response:
        async with httpx.AsyncClient(base_url=server.base_url, timeout=30) as client:
            return await client.post(
                "/v1/transactions/transfer",
                json={
                    "from_wallet_id": self.source,
                    "to_wallet_id": self.target,
                    "amount_minor": self.amount,
                    "currency": "INR",
                },
                headers={**self.sender.headers, "Idempotency-Key": self.key},
            )


NewScenario = Callable[..., Awaitable[Scenario]]


@pytest.fixture
def new_scenario(client: httpx.AsyncClient, clean_db: None) -> NewScenario:
    """The setup runs in this process, without faults, so only the transfer can crash."""

    async def create(amount: int = AMOUNT) -> Scenario:
        sender = await create_user(client)
        receiver = await create_user(client)
        return Scenario(
            sender=sender,
            source=await create_wallet(client, sender, funded=FUNDED),
            target=await create_wallet(client, receiver),
            key=f"crash-{uuid4()}",
            amount=amount,
        )

    return create


async def _rows(sql: str, **params: Any) -> list[dict[str, Any]]:
    async with transaction(read_only=True) as conn:
        result = await conn.execute(text(sql), params)
        return [dict(row) for row in result.mappings()]


async def _balances(scenario: Scenario) -> tuple[int, int]:
    rows = await _rows("SELECT id::text AS id, balance_minor FROM wallets")
    by_id = {row["id"]: row["balance_minor"] for row in rows}
    return by_id[scenario.source], by_id[scenario.target]


async def _key_row(scenario: Scenario) -> dict[str, Any]:
    (row,) = await _rows(
        "SELECT id, status::text AS status, response_status, transaction_id, attempt"
        " FROM idempotency_keys WHERE key = :key",
        key=scenario.key,
    )
    return row


async def _transfers() -> list[dict[str, Any]]:
    return await _rows(
        "SELECT id, status::text AS status, idempotency_key_id FROM transactions"
        " WHERE kind = 'transfer'"
    )


async def assert_nothing_moved(scenario: Scenario) -> None:
    assert await _balances(scenario) == (FUNDED, 0)
    assert [row for row in await _transfers() if row["status"] != "failed"] == []
    async with transaction() as conn:
        await assert_all_invariants(conn)


async def assert_moved_exactly_once(scenario: Scenario) -> UUID:
    """One posting, with its entries, audit row, event and completed key. Returns its id."""
    assert await _balances(scenario) == (FUNDED - scenario.amount, scenario.amount)

    transfers = await _transfers()
    assert [row["status"] for row in transfers] == ["posted"]
    transaction_id: UUID = transfers[0]["id"]

    key = await _key_row(scenario)
    assert transfers[0]["idempotency_key_id"] == key["id"]
    assert (key["status"], key["response_status"]) == ("completed", 201)
    assert key["transaction_id"] == transaction_id

    (counts,) = await _rows(
        "SELECT"
        " (SELECT count(*) FROM ledger_entries WHERE transaction_id = :id) AS entries,"
        " (SELECT count(*) FROM audit_logs WHERE entity_id = CAST(:id AS uuid)::text"
        "   AND action = 'transaction.posted') AS audits,"
        " (SELECT count(*) FROM outbox_events WHERE aggregate_id = CAST(:id AS uuid)::text"
        "   AND event_type = 'transaction.posted') AS events",
        id=transaction_id,
    )
    assert counts == {"entries": 2, "audits": 1, "events": 1}

    async with transaction() as conn:
        await assert_all_invariants(conn)
    report = await audit.verify()
    assert report.ok, report
    return transaction_id


async def _sweep_after_stale_limit() -> int:
    """Run the sweeper as if the stale limit had passed, without waiting for it."""
    return await sweep_stale(
        utcnow() + timedelta(seconds=get_settings().idempotency_stale_after_s + 1)
    )


async def _send_and_crash(server: Server, scenario: Scenario) -> None:
    with pytest.raises(httpx.TransportError):
        await scenario.send(server)
    assert await server.wait_for_exit() == CRASH_EXIT_CODE, server.log()


async def _recover(server: Server, scenario: Scenario) -> None:
    """The client's view after a crash that lost the work: 409, then success, then replays."""
    early = await scenario.send(server)
    assert early.status_code == 409
    assert early.json()["code"] == "IDEMPOTENCY_IN_PROGRESS"
    assert early.headers["Retry-After"] == "1"

    # The key is not stale yet, so a sweep now must leave it alone.
    assert await sweep_stale(utcnow()) == 0
    assert (await _key_row(scenario))["status"] == "in_progress"
    await assert_nothing_moved(scenario)

    assert await _sweep_after_stale_limit() == 1

    retry = await scenario.send(server)
    assert retry.status_code == 201, retry.text
    assert "Idempotent-Replay" not in retry.headers
    transaction_id = await assert_moved_exactly_once(scenario)
    assert retry.json()["id"] == str(transaction_id)

    again = await scenario.send(server)
    assert again.status_code == 201
    assert again.headers["Idempotent-Replay"] == "true"
    assert again.json() == retry.json()
    assert await assert_moved_exactly_once(scenario) == transaction_id


@pytest.mark.parametrize("point", BEFORE_COMMIT)
async def test_crash_before_the_commit_loses_nothing_and_doubles_nothing(
    point: str, start_server: StartServer, new_scenario: NewScenario
) -> None:
    scenario = await new_scenario()
    await _send_and_crash(await start_server(f"{point}=crash"), scenario)

    await assert_nothing_moved(scenario)
    assert await _transfers() == []
    assert (await _key_row(scenario))["status"] == "in_progress"

    await _recover(await start_server(), scenario)


async def test_crash_after_the_commit_replays_the_transfer(
    start_server: StartServer, new_scenario: NewScenario
) -> None:
    scenario = await new_scenario()
    await _send_and_crash(await start_server("ledger.after_commit=crash"), scenario)

    # The client saw a broken connection, but the money has moved and the key says so.
    transaction_id = await assert_moved_exactly_once(scenario)
    assert await _sweep_after_stale_limit() == 0

    server = await start_server()
    for _ in range(2):
        retry = await scenario.send(server)
        assert retry.status_code == 201, retry.text
        assert retry.headers["Idempotent-Replay"] == "true"
        assert retry.json()["id"] == str(transaction_id)
        assert await assert_moved_exactly_once(scenario) == transaction_id


async def test_crash_before_a_refusal_is_stored(
    start_server: StartServer, new_scenario: NewScenario
) -> None:
    scenario = await new_scenario(amount=FUNDED + 1)
    await _send_and_crash(await start_server("idem.before_store_error=crash"), scenario)
    await assert_nothing_moved(scenario)
    assert (await _key_row(scenario))["status"] == "in_progress"

    server = await start_server()
    assert await _sweep_after_stale_limit() == 1
    refused = await scenario.send(server)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "WALLET_INSUFFICIENT_FUNDS"

    replay = await scenario.send(server)
    assert replay.status_code == 422
    assert replay.headers["Idempotent-Replay"] == "true"
    assert replay.json() == refused.json()
    await assert_nothing_moved(scenario)


async def _wait_for_open_transaction() -> None:
    """Wait until a transaction sits idle for longer than normal work ever does: the delay."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        (row,) = await _rows(
            "SELECT count(*) AS n FROM pg_stat_activity"
            " WHERE datname = current_database() AND state = 'idle in transaction'"
            " AND state_change < clock_timestamp() - interval '300 milliseconds'"
        )
        if row["n"]:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the transfer never reached the point before its commit")


async def test_sigkill_while_the_transaction_is_open(
    start_server: StartServer, new_scenario: NewScenario
) -> None:
    """The same as a crash point, but killed from outside, like the OOM killer would."""
    scenario = await new_scenario()
    server = await start_server("ledger.before_commit=delay:60000")
    request = asyncio.create_task(scenario.send(server))
    await _wait_for_open_transaction()
    server.process.kill()
    with pytest.raises(httpx.TransportError):
        await request
    await server.wait_for_exit()

    await assert_nothing_moved(scenario)
    await _recover(await start_server(), scenario)


async def test_the_checks_catch_a_double_transfer(new_scenario: NewScenario) -> None:
    """Teeth: post the same transfer twice behind the back of the key, and expect an alarm."""
    scenario = await new_scenario()
    actor = Actor(user_id=UUID(str(scenario.sender.id)), role=Role.CUSTOMER)
    for _ in range(2):
        await ledger.transfer(
            actor,
            UUID(scenario.source),
            UUID(scenario.target),
            Money(AMOUNT, "INR"),
            None,
        )
    with pytest.raises(AssertionError):
        await assert_moved_exactly_once(scenario)
    with pytest.raises(AssertionError):
        await assert_nothing_moved(scenario)
