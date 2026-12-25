"""Reconciliation accepts a healthy ledger and detects every kind of planted damage."""

import json

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from payflow.core.metrics import ledger_drift_minor
from payflow.repositories.reconciliation import check_all
from payflow.services import reconciliation
from tests.support.api import with_key
from tests.support.cli import run_cli
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import balance_of, fetch


@pytest.fixture
async def busy_ledger(client: httpx.AsyncClient) -> str:
    """Top-ups, a posted, a failed and a reversed transfer. Returns the sender's wallet."""
    alice, bob = await create_user(client), await create_user(client)
    source = await create_wallet(client, alice, funded=10_000)
    target = await create_wallet(client, bob)

    async def transfer(user: TestUser, amount: int) -> httpx.Response:
        return await client.post(
            "/v1/transactions/transfer",
            json={
                "from_wallet_id": source,
                "to_wallet_id": target,
                "amount_minor": amount,
                "currency": "INR",
            },
            headers=with_key(user.headers),
        )

    assert (await transfer(alice, 2_000)).status_code == 201
    assert (await transfer(alice, 99_999)).status_code == 422
    disputed = await transfer(alice, 500)
    support = await create_user(client, "support")
    reversal = await client.post(
        f"/v1/transactions/{disputed.json()['id']}/reverse",
        json={"reason": "test"},
        headers=with_key(support.headers),
    )
    assert reversal.status_code == 201, reversal.text
    return source


async def test_healthy_ledger(client: httpx.AsyncClient, busy_ledger: str) -> None:
    report = await reconciliation.run()
    assert report.ok
    assert report.total_drift_minor == 0
    assert set(report.invariants) == {"I1", "I2", "I3", "I4", "I5", "I6"}
    assert report.checked_wallets == 5  # two users and three system wallets

    code, output = await run_cli("reconcile", "--json")
    assert code == 0, output
    assert json.loads(output)["ok"] is True


async def test_empty_ledger(clean_db: None) -> None:
    assert (await reconciliation.run()).ok


# Each case damages the ledger as the schema owner, in a transaction that is rolled back.
DAMAGE: dict[str, tuple[list[str], set[str]]] = {
    "lone entry": (
        [
            "INSERT INTO ledger_entries"
            " (transaction_id, wallet_id, currency, amount_minor, created_at)"
            " SELECT id, to_wallet_id, currency, 7, now() FROM transactions"
            " WHERE kind = 'transfer' AND status = 'posted'"
        ],
        {"I1", "I3", "I4"},
    ),
    "negative user wallet": (
        [
            "ALTER TABLE wallets DROP CONSTRAINT wallet_balance_non_negative",
            "UPDATE wallets SET balance_minor = -1 WHERE kind = 'user'",
        ],
        {"I2", "I3"},
    ),
    "drifted projection": (
        ["UPDATE wallets SET balance_minor = balance_minor + 1 WHERE kind = 'user'"],
        {"I3"},
    ),
    "drift that cancels out": (
        [
            "UPDATE wallets SET balance_minor = balance_minor"
            " + CASE WHEN kind = 'user' THEN 1 ELSE -2 END WHERE currency = 'INR'"
        ],
        {"I3"},
    ),
    "posted without entries": (
        ["UPDATE transactions SET status = 'posted' WHERE status = 'failed'"],
        {"I4"},
    ),
    "failed with entries": (
        ["UPDATE transactions SET status = 'failed' WHERE kind = 'transfer' AND status = 'posted'"],
        {"I4", "I5"},
    ),
    "key without its transaction": (
        [
            "UPDATE idempotency_keys SET transaction_id = gen_random_uuid()"
            " WHERE transaction_id IS NOT NULL"
        ],
        {"I5"},
    ),
    "reversal not linked back": (
        ["UPDATE transactions SET status = 'posted', reversed_by = NULL WHERE status = 'reversed'"],
        {"I6"},
    ),
    "reversal of another amount": (
        [
            "UPDATE ledger_entries SET amount_minor = amount_minor * 2 WHERE transaction_id ="
            " (SELECT id FROM transactions WHERE kind = 'reversal')"
        ],
        {"I3", "I6"},
    ),
}


@pytest.mark.parametrize("name", list(DAMAGE))
async def test_damage_is_detected(
    busy_ledger: str, migrator_engine: AsyncEngine, name: str
) -> None:
    statements, expected = DAMAGE[name]
    async with migrator_engine.connect() as conn:
        for statement in statements:
            result = await conn.execute(text(statement))
            assert result.rowcount != 0, "the damage must hit at least one row"
        check = await check_all(conn)
        with pytest.raises(AssertionError, match="ledger invariants broken"):
            await assert_all_invariants(conn)
        await conn.rollback()
    assert {key for key, result in check.invariants.items() if not result.ok} == expected
    assert not check.ok


async def test_drift_reaches_the_api_the_metric_and_the_exit_code(
    client: httpx.AsyncClient, busy_ledger: str, migrator_engine: AsyncEngine
) -> None:
    admin = await create_user(client, "admin")
    async with migrator_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE wallets SET balance_minor = balance_minor + 5 WHERE id = CAST(:id AS uuid)"
            ),
            {"id": busy_ledger},
        )

    response = await client.post("/v1/admin/reconcile", headers=admin.headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["total_drift_minor"] == 5
    (drift,) = body["drifts"]
    assert (drift["wallet_id"], drift["drift_minor"]) == (busy_ledger, 5)
    assert drift["cached_minor"] == await balance_of(busy_ledger)
    assert body["invariants"]["I3"]["ok"] is False
    assert body["invariants"]["I1"]["ok"] is True
    assert ledger_drift_minor._value.get() == 5

    code, output = await run_cli("reconcile")
    assert code == 1
    assert "I3: BROKEN" in output

    (audited,) = await fetch("SELECT after FROM audit_logs WHERE action = 'reconcile.run'")
    assert audited["after"] == {"ok": False, "total_drift_minor": 5}


async def test_only_admins_reconcile(client: httpx.AsyncClient) -> None:
    for role in ("customer", "support"):
        user = await create_user(client, role)
        response = await client.post("/v1/admin/reconcile", headers=user.headers)
        assert response.status_code == 403


async def test_seed_can_be_repeated(clean_db: None) -> None:
    for _ in range(2):
        code, output = await run_cli("seed")
        assert code == 0, output
    rows = await fetch(
        "SELECT u.email, w.balance_minor FROM wallets w JOIN users u ON u.id = w.user_id"
        " ORDER BY u.email"
    )
    assert [(row["email"], row["balance_minor"]) for row in rows] == [
        ("alice@payflow.dev", 100_000),
        ("bob@payflow.dev", 50_000),
    ]
    assert (await run_cli("reconcile"))[0] == 0
    assert (await run_cli("verify-audit"))[0] == 0
    assert (await run_cli("sweep"))[0] == 0
