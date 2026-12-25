"""Random sequences of requests, compared with a small model after every step.

Hypothesis picks the requests and shrinks a failing sequence to a short program, which it prints.
Every request runs through the whole stack: ASGI app, middleware, services, PostgreSQL.

Async: Hypothesis calls the rules as plain functions, but the app is async and its database pool
belongs to one event loop. `LoopThread` runs one loop in a thread for the whole test, and every
rule hands its coroutines to that loop. The app's engine and Redis client are swapped for the
time of the test, because those of other tests belong to the loop of pytest-asyncio.
"""

import asyncio
import threading
from collections import Counter
from collections.abc import Coroutine, Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    invariant,
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from payflow.core import db as core_db
from payflow.core import redis as core_redis
from payflow.core.config import get_settings
from payflow.core.db import transaction
from payflow.core.errors import CATALOGUE, ErrorCode
from payflow.core.money import Money
from payflow.repositories import wallets as wallet_repo
from payflow.repositories.ledger import EntryDraft
from payflow.services import ledger
from tests.support import db as test_db
from tests.support.api import with_key
from tests.support.factories import TestUser, create_user
from tests.support.invariants import assert_all_invariants
from tests.support.ledger import fetch, settings_env

CALL_TIMEOUT_S = 60
MAX_WALLETS = 6

# The expected answer: the HTTP status and the error code, which is None for a success.
Outcome = tuple[int, str | None]
CREATED: Outcome = (201, None)


def refused(code: ErrorCode) -> Outcome:
    return CATALOGUE[code][0], code.value


class LoopThread:
    """One event loop in a thread, for callers that are not async."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()

    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(CALL_TIMEOUT_S)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(CALL_TIMEOUT_S)
        self._loop.close()


@dataclass(frozen=True)
class Harness:
    loop: LoopThread
    client: httpx.AsyncClient
    migrator: AsyncEngine

    def reset(self) -> None:
        self.loop.run(self._reset())

    async def _reset(self) -> None:
        await test_db.truncate_all(self.migrator)
        await test_db.seed_system_wallets()
        await test_db.flush_redis()
        await test_db.lift_role_rate_limits()


async def _new_client() -> httpx.AsyncClient:
    from payflow.main import create_app

    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
def harness(migrated_db: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    # Restored after this fixture has closed its own engine and client.
    monkeypatch.setattr(core_db, "_engine", None)
    monkeypatch.setattr(core_redis, "_client", None)
    loop = LoopThread()
    with settings_env(LOG_LEVEL="ERROR"):  # thousands of requests would bury the failing example
        migrator = create_async_engine(get_settings().migrator_database_url)
        client = loop.run(_new_client())
        try:
            harness = Harness(loop, client, migrator)
            harness.reset()
            yield harness
        finally:
            loop.run(client.aclose())
            loop.run(migrator.dispose())
            loop.run(core_db.dispose_engine())
            loop.run(core_redis.close_redis())
            loop.close()


@dataclass(frozen=True)
class WalletRef:
    id: str
    currency: str
    owner: TestUser


@dataclass(frozen=True)
class PostedTxn:
    """Wallets are model keys: a wallet id, or `system:<currency>` for the funding wallet."""

    id: str
    kind: str
    source: str
    target: str
    amount: int


@dataclass(frozen=True)
class Sent:
    """A request that got its final answer, so a retry must get the same one."""

    path: str
    body: dict[str, Any]
    other_body: dict[str, Any]
    headers: dict[str, str]
    status: int
    answer: dict[str, Any]


@dataclass
class Model:
    """What the ledger should hold. Plain integers and dicts, no payflow code."""

    balances: Counter[str] = field(default_factory=Counter)
    statuses: dict[str, str] = field(default_factory=dict)
    failed_transfers: int = 0

    def post(self, txn: PostedTxn) -> None:
        self.balances[txn.source] -= txn.amount
        self.balances[txn.target] += txn.amount
        self.statuses[txn.id] = "posted"

    def expect_transfer(self, source: WalletRef, target: WalletRef, amount: int) -> Outcome:
        if source.id == target.id:
            return refused(ErrorCode.SAME_WALLET_TRANSFER)
        if source.currency != target.currency:
            return refused(ErrorCode.CURRENCY_MISMATCH)
        if self.balances[source.id] < amount:
            return refused(ErrorCode.WALLET_INSUFFICIENT_FUNDS)
        return CREATED

    def expect_reversal(self, txn: PostedTxn) -> Outcome:
        if txn.kind == "reversal" or self.statuses[txn.id] == "reversed":
            return refused(ErrorCode.TRANSACTION_ILLEGAL_TRANSITION)
        # The money goes back from the original target, which is always a user wallet.
        if self.balances[txn.target] < txn.amount:
            return refused(ErrorCode.WALLET_INSUFFICIENT_FUNDS)
        return CREATED


def system_key(currency: str) -> str:
    return f"system:{currency}"


class LedgerMachine(RuleBasedStateMachine):
    wallets = Bundle("wallets")
    posted_txns = Bundle("posted_txns")

    def __init__(self, harness: Harness) -> None:
        super().__init__()
        self.harness = harness
        self.model = Model()
        self.refs: list[WalletRef] = []
        self.sent: list[Sent] = []
        self.support = harness.loop.run(create_user(harness.client, "support"))

    def teardown(self) -> None:
        self.harness.reset()

    def _post(self, path: str, body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        return self.harness.loop.run(self.harness.client.post(path, json=body, headers=headers))

    def _request(
        self,
        user: TestUser,
        path: str,
        body: dict[str, Any],
        other_body: dict[str, Any],
        expected: Outcome,
    ) -> dict[str, Any]:
        """Send a new request and compare the answer with the model's. Returns the body."""
        headers = with_key(user.headers)
        response = self._post(path, body, headers)
        answer: dict[str, Any] = response.json()
        got = (response.status_code, answer.get("code"))
        assert got == expected, f"the model expects {expected}, the API answered {response.text}"
        assert "Idempotent-Replay" not in response.headers
        self.sent.append(Sent(path, body, other_body, headers, response.status_code, answer))
        return answer

    @precondition(lambda self: len(self.refs) < MAX_WALLETS)
    @rule(target=wallets, currency=st.sampled_from(["INR", "INR", "USD"]))
    def create_wallet(self, currency: str) -> WalletRef:
        owner = self.harness.loop.run(create_user(self.harness.client))
        answer = self._request(
            owner, "/v1/wallets", {"currency": currency}, {"currency": "EUR"}, CREATED
        )
        ref = WalletRef(answer["id"], currency, owner)
        self.refs.append(ref)
        return ref

    @rule(target=posted_txns, wallet=wallets, amount=st.integers(1, 10**6))
    def topup(self, wallet: WalletRef, amount: int) -> PostedTxn:
        body = {"amount_minor": amount, "currency": wallet.currency}
        answer = self._request(
            wallet.owner,
            f"/v1/wallets/{wallet.id}/topup",
            body,
            {**body, "amount_minor": amount + 1},
            CREATED,
        )
        txn = PostedTxn(answer["id"], "topup", system_key(wallet.currency), wallet.id, amount)
        self.model.post(txn)
        return txn

    @rule(
        target=posted_txns,
        source=wallets,
        destination=wallets,
        amount=st.integers(1, 5_000) | st.integers(1, 2 * 10**6),
    )
    def transfer(self, source: WalletRef, destination: WalletRef, amount: int) -> Any:
        expected = self.model.expect_transfer(source, destination, amount)
        body = {
            "from_wallet_id": source.id,
            "to_wallet_id": destination.id,
            "amount_minor": amount,
            "currency": source.currency,
        }
        answer = self._request(
            source.owner,
            "/v1/transactions/transfer",
            body,
            {**body, "amount_minor": amount + 1},
            expected,
        )
        if expected != CREATED:
            if expected == refused(ErrorCode.WALLET_INSUFFICIENT_FUNDS):
                self.model.failed_transfers += 1
            return multiple()
        txn = PostedTxn(answer["id"], "transfer", source.id, destination.id, amount)
        self.model.post(txn)
        return txn

    @rule(target=posted_txns, original=posted_txns)
    def reverse(self, original: PostedTxn) -> Any:
        expected = self.model.expect_reversal(original)
        answer = self._request(
            self.support,
            f"/v1/transactions/{original.id}/reverse",
            {"reason": "property test"},
            {"reason": "another reason"},
            expected,
        )
        if expected != CREATED:
            return multiple()
        txn = PostedTxn(answer["id"], "reversal", original.target, original.source, original.amount)
        self.model.post(txn)
        self.model.statuses[original.id] = "reversed"
        return txn

    @precondition(lambda self: bool(self.sent))
    @rule(data=st.data())
    def retry_with_same_key(self, data: st.DataObject) -> None:
        sent = self.sent[data.draw(st.integers(0, len(self.sent) - 1), label="request number")]
        replay = self._post(sent.path, sent.body, sent.headers)
        assert (replay.status_code, replay.json()) == (sent.status, sent.answer)
        assert replay.headers.get("Idempotent-Replay") == "true"

    @precondition(lambda self: bool(self.sent))
    @rule(data=st.data())
    def retry_with_same_key_different_payload(self, data: st.DataObject) -> None:
        sent = self.sent[data.draw(st.integers(0, len(self.sent) - 1), label="request number")]
        response = self._post(sent.path, sent.other_body, sent.headers)
        got = (response.status_code, response.json().get("code"))
        assert got == refused(ErrorCode.IDEMPOTENCY_KEY_REUSED), response.text

    @invariant()
    def ledger_is_sound_and_equals_the_model(self) -> None:
        self.harness.loop.run(self._check())

    async def _check(self) -> None:
        async with transaction(isolation="REPEATABLE READ", read_only=True) as conn:
            await assert_all_invariants(conn)

        balances: dict[str, int] = {}
        for ref in self.refs:
            response = await self.harness.client.get(
                f"/v1/wallets/{ref.id}", headers=ref.owner.headers
            )
            assert response.status_code == 200, response.text
            balances[ref.id] = response.json()["balance_minor"]
        for row in await fetch("SELECT currency, balance_minor FROM wallets WHERE kind = 'system'"):
            balances[system_key(row["currency"])] = row["balance_minor"]
        # A Counter answers 0 for a wallet that has not moved any money yet.
        wanted = {key: self.model.balances[key] for key in balances}
        assert balances == wanted, "balances differ from the model"

        rows = await fetch(
            "SELECT CAST(id AS text) AS id, CAST(status AS text) AS status FROM transactions"
        )
        statuses = {row["id"]: row["status"] for row in rows if row["status"] != "failed"}
        assert statuses == self.model.statuses, "transactions differ from the model"
        assert len(rows) - len(statuses) == self.model.failed_transfers


@pytest.mark.slow
@pytest.mark.timeout(3600)
def test_ledger_state_machine(harness: Harness) -> None:
    """The size comes from the Hypothesis profile (`HYPOTHESIS_PROFILE`, see tests/conftest.py)."""
    run_state_machine_as_test(lambda: LedgerMachine(harness), settings=settings())


# Fixed examples and no shrinking: these runs only have to notice the planted defect.
CONTROL_SETTINGS = settings(
    max_examples=50,
    stateful_step_count=10,
    derandomize=True,
    database=None,
    deadline=None,
    phases=[Phase.generate],
    report_multiple_bugs=False,
    suppress_health_check=list(HealthCheck),
)


@pytest.mark.timeout(600)
def test_state_machine_catches_bug(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Teeth: every credit reaches the cached balance one unit short."""
    real = wallet_repo.apply_delta

    async def lossy(conn: AsyncConnection, wallet_id: UUID, delta: int) -> int:
        return await real(conn, wallet_id, delta - 1 if delta > 0 else delta)

    monkeypatch.setattr(wallet_repo, "apply_delta", lossy)
    with pytest.raises(AssertionError, match="ledger invariants broken"):
        run_state_machine_as_test(lambda: LedgerMachine(harness), settings=CONTROL_SETTINGS)


@pytest.mark.timeout(600)
def test_model_catches_what_the_sql_invariants_cannot(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teeth: a wrong amount, booked consistently on both sides, still satisfies I1 to I6."""
    real = ledger._pair

    def short(source_id: UUID, target_id: UUID, amount: Money) -> list[EntryDraft]:
        less = max(1, amount.amount_minor - 1)
        return real(source_id, target_id, Money(less, amount.currency))

    monkeypatch.setattr(ledger, "_pair", short)
    with pytest.raises(AssertionError, match="balances differ from the model"):
        run_state_machine_as_test(lambda: LedgerMachine(harness), settings=CONTROL_SETTINGS)
