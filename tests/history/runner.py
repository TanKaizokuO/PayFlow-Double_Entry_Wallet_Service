"""Seeded workload against a real server that is made to fail, recorded as a history.

What the seed fixes: every client's operations, wallets, amounts, timeouts and pauses, the fault
specification, and the random sequence of the fault points. What it does not fix: how the
operating system interleaves the clients. A failing seed therefore sets up the same storm again,
but it may take a few runs to fail in the same way. The recorded history can always be checked.
"""

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.errors import ErrorCode
from payflow.core.faults import (
    AUDIT_BEFORE_INSERT,
    CRASH_EXIT_CODE,
    IDEM_BEFORE_STORE_ERROR,
    LEDGER_AFTER_COMMIT,
    LEDGER_AFTER_LOCK,
    LEDGER_BEFORE_COMMIT,
)
from payflow.services import reconciliation
from payflow.services.idempotency import sweep_stale
from tests.crash.conftest import Server, StartServer
from tests.history.checker import FinalState, Posting, Verdict, check, explain
from tests.history.model import Op, OpName, OpType, write_jsonl
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.ledger import fetch, settings_env

LOGS = Path(__file__).resolve().parents[2] / "logs"

N_ACCOUNTS = 6
FUNDED = 20_000
MAX_AMOUNT = 8_000  # large enough that some transfers are refused
AGGRESSIVE_TIMEOUT_S = 0.05
PATIENT_TIMEOUT_S = 15.0
SWEEP_INTERVAL_S = 0.25
# Far shorter than in production, so that keys are swept while their requests still run.
SWEEP_AGE_S = 1.0
RESOLVE_TIMEOUT_S = 60.0

# These 4xx answers say nothing about whether the transfer happens or has happened.
INDETERMINATE_CODES = frozenset(
    {
        ErrorCode.IDEMPOTENCY_IN_PROGRESS.value,
        ErrorCode.RATE_LIMITED.value,
        ErrorCode.AUTH_TOKEN_EXPIRED.value,
    }
)


@dataclass(frozen=True, slots=True)
class PlannedOp:
    f: OpName
    source: int
    target: int
    amount: int
    timeout_s: float
    pause_s: float
    retries: int  # how often to retry at once after an unknown answer


@dataclass(frozen=True, slots=True)
class Account:
    wallet_id: str
    user: TestUser


@dataclass(frozen=True, slots=True)
class RunResult:
    seed: int
    faults: str
    crashes: int
    history: list[Op]
    verdict: Verdict
    history_path: Path

    @property
    def ok(self) -> bool:
        return self.verdict.ok and self.verdict.unresolved_keys == 0

    def report(self) -> str:
        """What to print when the run fails."""
        return "\n".join(
            (
                f"seed {self.seed}, faults {self.faults or 'none'}, crashes {self.crashes}",
                f"counts {self.verdict.counts}, unresolved keys {self.verdict.unresolved_keys}",
                explain(self.history, self.verdict),
                f"full history: {self.history_path}",
                f"REPRO: make verify SEEDS={self.seed}",
            )
        )


def fault_spec(seed: int) -> str:
    """The `PAYFLOW_FAULTS` value of a seed."""
    rng = random.Random(f"faults-{seed}")
    after_commit = rng.choice(("crash", "crash", "raise"))
    return ",".join(
        (
            f"{LEDGER_AFTER_LOCK}=delay:{rng.randint(10, 60)}@{rng.uniform(0.1, 0.3):.4f}",
            f"{LEDGER_BEFORE_COMMIT}=raise@{rng.uniform(0.01, 0.05):.4f}",
            f"{LEDGER_AFTER_COMMIT}={after_commit}@{rng.uniform(0.005, 0.015):.4f}",
            f"{IDEM_BEFORE_STORE_ERROR}=raise@{rng.uniform(0.01, 0.1):.4f}",
            f"{AUDIT_BEFORE_INSERT}=crash@{rng.uniform(0.002, 0.006):.4f}",
        )
    )


def plan_ops(seed: int, n_clients: int, n_ops: int) -> list[list[PlannedOp]]:
    """All operations, dealt out before the run, so that timing cannot change them."""
    rng = random.Random(seed)
    plans: list[list[PlannedOp]] = [[] for _ in range(n_clients)]
    for number in range(n_ops):
        source, target = rng.sample(range(N_ACCOUNTS), 2)
        aggressive = rng.random() < 0.25
        plans[number % n_clients].append(
            PlannedOp(
                f="read" if rng.random() < 0.2 else "transfer",
                source=source,
                target=target,
                amount=rng.randint(1, MAX_AMOUNT),
                timeout_s=AGGRESSIVE_TIMEOUT_S if aggressive else PATIENT_TIMEOUT_S,
                pause_s=rng.uniform(0, 0.03),
                retries=rng.choice((0, 0, 1, 2)),
            )
        )
    return plans


class Recorder:
    """Appends events in the order in which this process sees them."""

    def __init__(self) -> None:
        self.history: list[Op] = []

    def add(
        self,
        process: int,
        type: OpType,
        f: OpName,
        value: Mapping[str, Any],
        idem_key: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.history.append(
            Op(process, type, f, dict(value), idem_key, time.monotonic_ns(), error_code)
        )


class Cluster:
    """The server and its supervisor, which starts a new one after every crash."""

    def __init__(self, seed: int, start_server: StartServer, faults: str) -> None:
        self._seed = seed
        self._start_server = start_server
        self._faults = faults
        self._starts = 0
        self._server: Server | None = None
        self.crashes = 0
        self.ready = asyncio.Event()
        self.stopping = False

    @property
    def server(self) -> Server:
        assert self._server is not None, "the cluster is not started"
        return self._server

    @property
    def base_url(self) -> str:
        return self.server.base_url

    async def start(self) -> None:
        # Every start gets its own fault seed. With the same one, each new server would crash at
        # the same early request as the one before. The fixture passes our environment on.
        fault_seed = self._seed * 1_000 + self._starts
        self._starts += 1
        with settings_env(FAULT_SEED=str(fault_seed)):
            self._server = await self._start_server(self._faults)
        self.ready.set()

    def _crashed(self) -> bool:
        code = self.server.process.poll()
        if code is None:
            return False
        if code != CRASH_EXIT_CODE:
            raise RuntimeError(f"the server exited with {code}:\n{self.server.log()[-5000:]}")
        self.crashes += 1
        return True

    async def supervise(self) -> None:
        while not self.stopping:
            if self._crashed():
                self.ready.clear()
                await self.start()
            await asyncio.sleep(0.02)

    async def replace_with_healthy_server(self) -> None:
        """Kill the faulty server, with whatever it still does, and start one without faults."""
        if not self._crashed():
            await self.server.stop()
        self._faults = ""
        await self.start()


class Workload:
    def __init__(self, cluster: Cluster, accounts: list[Account], recorder: Recorder) -> None:
        self._cluster = cluster
        self._accounts = accounts
        self._recorder = recorder

    async def run_client(self, process: int, seed: int, plan: list[PlannedOp]) -> None:
        async with httpx.AsyncClient() as http:
            for number, op in enumerate(plan):
                await asyncio.sleep(op.pause_s)
                await self._cluster.ready.wait()
                if op.f == "read":
                    await self._read(http, process, op)
                    continue
                key = f"seed{seed}-client{process}-op{number}"
                value = {
                    "from": self._accounts[op.source].wallet_id,
                    "to": self._accounts[op.target].wallet_id,
                    "amount_minor": op.amount,
                }
                for _ in range(1 + op.retries):
                    if await self.transfer(http, process, key, value, op.timeout_s) != "info":
                        break
                    await asyncio.sleep(0.05)
                    await self._cluster.ready.wait()

    async def transfer(
        self,
        http: httpx.AsyncClient,
        process: int,
        key: str,
        value: Mapping[str, Any],
        timeout_s: float,
    ) -> OpType:
        """Send one transfer and record what the client learns from it."""
        owner = next(a.user for a in self._accounts if a.wallet_id == value["from"])
        self._recorder.add(process, "invoke", "transfer", value, key)
        outcome: OpType = "info"
        error_code: str | None = None
        answer = dict(value)
        try:
            response = await http.post(
                f"{self._cluster.base_url}/v1/transactions/transfer",
                json={
                    "from_wallet_id": value["from"],
                    "to_wallet_id": value["to"],
                    "amount_minor": value["amount_minor"],
                    "currency": "INR",
                },
                headers={**owner.headers, "Idempotency-Key": key},
                timeout=timeout_s,
            )
        except httpx.TransportError as exc:  # timeouts included
            error_code = type(exc).__name__
        else:
            if response.status_code == 201:
                outcome = "ok"
                answer["transaction_id"] = response.json()["id"]
            else:
                error_code = _error_code(response)
                if 400 <= response.status_code < 500 and error_code not in INDETERMINATE_CODES:
                    outcome = "fail"
        self._recorder.add(process, outcome, "transfer", answer, key, error_code)
        return outcome

    async def _read(self, http: httpx.AsyncClient, process: int, op: PlannedOp) -> None:
        account = self._accounts[op.source]
        value: dict[str, Any] = {"wallet": account.wallet_id}
        self._recorder.add(process, "invoke", "read", value)
        try:
            response = await http.get(
                f"{self._cluster.base_url}/v1/wallets/{account.wallet_id}",
                headers=account.user.headers,
                timeout=op.timeout_s,
            )
        except httpx.TransportError as exc:
            self._recorder.add(process, "info", "read", value, error_code=type(exc).__name__)
            return
        if response.status_code == 200:
            value["balance_minor"] = response.json()["balance_minor"]
            self._recorder.add(process, "ok", "read", value)
        else:
            self._recorder.add(process, "fail", "read", value, error_code=_error_code(response))

    async def resolve_unknown(self, process: int) -> None:
        """Retry every transfer without a definite answer, with its key, until it has one."""
        requests: dict[str, Mapping[str, Any]] = {}
        settled: set[str] = set()
        for op in self._recorder.history:
            if op.f != "transfer" or op.idem_key is None:
                continue
            if op.type == "invoke":
                requests.setdefault(op.idem_key, op.value)
            elif op.type in ("ok", "fail"):
                settled.add(op.idem_key)

        async with httpx.AsyncClient() as http:
            for key, value in requests.items():
                if key in settled:
                    continue
                deadline = time.monotonic() + RESOLVE_TIMEOUT_S
                while time.monotonic() < deadline:
                    if await self.transfer(http, process, key, value, PATIENT_TIMEOUT_S) != "info":
                        break
                    # Nothing else runs any more, so every key in progress is an abandoned one.
                    await _sweep(age_s=0)
                    await asyncio.sleep(0.05)


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json()["code"])
    except (ValueError, KeyError, TypeError):
        return f"HTTP_{response.status_code}"


async def _sweep(age_s: float) -> None:
    """Free keys that are in progress for `age_s`, without waiting for the real stale limit."""
    stale_after_s = get_settings().idempotency_stale_after_s
    await sweep_stale(utcnow() + timedelta(seconds=stale_after_s - age_s))


async def _sweep_while_running(cluster: Cluster) -> None:
    while not cluster.stopping:
        await _sweep(SWEEP_AGE_S)
        await asyncio.sleep(SWEEP_INTERVAL_S)


async def _user_balances() -> dict[str, int]:
    rows = await fetch(
        "SELECT CAST(id AS text) AS id, balance_minor FROM wallets WHERE kind = 'user'"
    )
    return {row["id"]: row["balance_minor"] for row in rows}


async def _final_state(initial: Mapping[str, int]) -> FinalState:
    rows = await fetch(
        "SELECT CAST(t.id AS text) AS transaction_id, k.key AS idem_key,"
        " CAST(t.from_wallet_id AS text) AS from_wallet,"
        " CAST(t.to_wallet_id AS text) AS to_wallet, t.amount_minor"
        " FROM transactions t LEFT JOIN idempotency_keys k ON k.id = t.idempotency_key_id"
        " WHERE t.kind = 'transfer' AND t.status IN ('posted', 'reversed')"
        " ORDER BY t.created_at, t.id"
    )
    report = await reconciliation.run()
    return FinalState(
        initial_balances=initial,
        final_balances=await _user_balances(),
        postings=[Posting(**row) for row in rows],
        reconcile_ok=report.ok,
        broken_invariants=[name for name, result in report.invariants.items() if not result.ok],
    )


def _write_verdict(path: Path, result: RunResult) -> None:
    body = {
        "seed": result.seed,
        "faults": result.faults,
        "crashes": result.crashes,
        **result.verdict.as_dict(),
        "ok": result.ok,
    }
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


async def run(
    seed: int,
    n_clients: int = 16,
    n_ops: int = 500,
    faults: str | None = None,
    *,
    client: httpx.AsyncClient,
    start_server: StartServer,
    name: str | None = None,
    before_snapshot: Callable[[list[Account]], Awaitable[None]] | None = None,
) -> RunResult:
    """Run one seed on an empty database and check it.

    `client` talks to the app in this process, without faults, and only prepares the accounts.
    `faults=None` takes the faults from the seed. `before_snapshot` lets a control test plant a
    defect. Writes `logs/history-<name>.jsonl` and `.verdict.json`; the name defaults to the seed.
    """
    faults = fault_spec(seed) if faults is None else faults
    name = str(seed) if name is None else name
    history_path = LOGS / f"history-{name}.jsonl"

    accounts: list[Account] = []
    for _ in range(N_ACCOUNTS):
        user = await create_user(client)
        accounts.append(Account(await create_wallet(client, user, funded=FUNDED), user))
    initial = await _user_balances()

    recorder = Recorder()
    cluster = Cluster(seed, start_server, faults)
    workload = Workload(cluster, accounts, recorder)
    try:
        await cluster.start()
        async with asyncio.TaskGroup() as background:
            background.create_task(cluster.supervise())
            background.create_task(_sweep_while_running(cluster))
            async with asyncio.TaskGroup() as clients:
                for process, plan in enumerate(plan_ops(seed, n_clients, n_ops)):
                    clients.create_task(workload.run_client(process, seed, plan))
            cluster.stopping = True
        await cluster.replace_with_healthy_server()
        await workload.resolve_unknown(process=n_clients)
    finally:
        # Also after an error: the history is the evidence.
        write_jsonl(history_path, recorder.history)

    if before_snapshot is not None:
        await before_snapshot(accounts)
    verdict = check(recorder.history, await _final_state(initial))
    result = RunResult(seed, faults, cluster.crashes, recorder.history, verdict, history_path)
    _write_verdict(LOGS / f"history-{name}.verdict.json", result)
    return result
