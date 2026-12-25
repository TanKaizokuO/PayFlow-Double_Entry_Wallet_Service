"""Decide from a history and the final state whether any money was lost, doubled or invented.

Pure: no database, no clock. Whatever the clients were told must agree with what the ledger holds.
An operation that is only ever `info` may have happened once or not at all, but never twice.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from tests.history.model import Op


@dataclass(frozen=True, slots=True)
class Posting:
    """A posted transfer. `idem_key` is None if no key is linked to it."""

    transaction_id: str
    idem_key: str | None
    from_wallet: str
    to_wallet: str
    amount_minor: int


@dataclass(frozen=True, slots=True)
class FinalState:
    initial_balances: Mapping[str, int]
    final_balances: Mapping[str, int]
    postings: Sequence[Posting]
    reconcile_ok: bool
    broken_invariants: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class Violation:
    kind: str
    message: str
    idem_key: str | None = None


@dataclass(frozen=True, slots=True)
class Verdict:
    counts: dict[str, dict[str, int]]
    # Keys whose answer was unknown at least once, and those for which it still is.
    indeterminate_keys: int
    unresolved_keys: int
    postings: int
    violations: list[Violation] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, **asdict(self)}


def check(history: Sequence[Op], final: FinalState) -> Verdict:
    violations = _malformed(history)
    counts = {
        name: dict.fromkeys(("invoke", "ok", "fail", "info"), 0) for name in ("transfer", "read")
    }
    by_key: defaultdict[str, list[Op]] = defaultdict(list)
    for op in history:
        counts[op.f][op.type] += 1
        if op.f == "transfer" and op.idem_key is not None:
            by_key[op.idem_key].append(op)
        if op.f == "read" and op.type == "ok" and op.value["balance_minor"] < 0:
            violations.append(
                Violation(
                    "negative_read",
                    f"process {op.process} read {op.value['balance_minor']}"
                    f" from wallet {op.value['wallet']}",
                )
            )

    postings: defaultdict[str, list[Posting]] = defaultdict(list)
    for posting in final.postings:
        if posting.idem_key is None or posting.idem_key not in by_key:
            violations.append(
                Violation(
                    "phantom_write",
                    f"transaction {posting.transaction_id} moved {posting.amount_minor},"
                    " but no client asked for it",
                    posting.idem_key,
                )
            )
        else:
            postings[posting.idem_key].append(posting)

    expected = dict(final.initial_balances)
    indeterminate = unresolved = 0
    for key, ops in by_key.items():
        types = {op.type for op in ops}
        definite = bool(types & {"ok", "fail"})
        indeterminate += "info" in types or not definite
        unresolved += not definite
        violations.extend(_check_key(key, ops, postings[key]))
        # What the clients were told decides. Only without an answer does the ledger decide.
        happened = "ok" in types or (not definite and bool(postings[key]))
        if happened:
            value = ops[0].value
            amount = value["amount_minor"]
            expected[value["from"]] = expected.get(value["from"], 0) - amount
            expected[value["to"]] = expected.get(value["to"], 0) + amount

    violations.extend(_check_balances(expected, final))
    if not final.reconcile_ok:
        violations.append(
            Violation("projection", f"reconciliation failed: {', '.join(final.broken_invariants)}")
        )
    return Verdict(
        counts=counts,
        indeterminate_keys=indeterminate,
        unresolved_keys=unresolved,
        postings=len(final.postings),
        violations=violations,
    )


def _malformed(history: Iterable[Op]) -> list[Violation]:
    """A process has one open operation at a time. Otherwise the recorder itself is broken."""
    found: list[Violation] = []
    pending: dict[int, Op] = {}
    for number, op in enumerate(history):
        if op.f == "transfer" and op.idem_key is None:
            found.append(Violation("malformed", f"event {number}: a transfer without a key"))
        if op.type == "invoke":
            if op.process in pending:
                found.append(
                    Violation("malformed", f"event {number}: process {op.process} is still busy")
                )
            pending[op.process] = op
            continue
        invoke = pending.pop(op.process, None)
        if invoke is None or (invoke.f, invoke.idem_key) != (op.f, op.idem_key):
            found.append(Violation("malformed", f"event {number}: a completion without its invoke"))
    return found


def _check_key(key: str, ops: Sequence[Op], postings: Sequence[Posting]) -> list[Violation]:
    found: list[Violation] = []
    oks = [op for op in ops if op.type == "ok"]
    fails = [op for op in ops if op.type == "fail"]
    if oks and fails:
        found.append(
            Violation("contradiction", "the client was told both success and refusal", key)
        )
    if len(postings) > 1:
        ids = ", ".join(posting.transaction_id for posting in postings)
        found.append(Violation("duplicate", f"posted {len(postings)} times: {ids}", key))
    if oks and not postings:
        found.append(Violation("lost_write", "answered ok, but nothing was posted", key))
    if fails and not oks and postings:
        codes = ", ".join(sorted({str(op.error_code) for op in fails}))
        found.append(Violation("phantom_write", f"refused with {codes}, but posted", key))

    told = {op.value.get("transaction_id") for op in oks}
    posted = {posting.transaction_id for posting in postings}
    if postings and not told <= posted:
        found.append(
            Violation("wrong_answer", f"answered with {told}, but the ledger has {posted}", key)
        )
    asked = ops[0].value
    wanted = (asked["from"], asked["to"], asked["amount_minor"])
    for posting in postings:
        got = (posting.from_wallet, posting.to_wallet, posting.amount_minor)
        if got != wanted:
            found.append(Violation("wrong_posting", f"asked for {wanted}, posted {got}", key))
    return found


def _check_balances(expected: Mapping[str, int], final: FinalState) -> list[Violation]:
    found = [
        Violation(
            "conservation",
            f"wallet {wallet} should hold {expected.get(wallet)},"
            f" but holds {final.final_balances.get(wallet)}",
        )
        for wallet in sorted(expected.keys() | final.final_balances.keys())
        if expected.get(wallet) != final.final_balances.get(wallet)
    ]
    before, after = sum(final.initial_balances.values()), sum(final.final_balances.values())
    if before != after:
        found.append(Violation("conservation", f"the total went from {before} to {after}"))
    return found


def explain(history: Sequence[Op], verdict: Verdict, limit: int = 20) -> str:
    """The violations, each followed by every event of the key it is about."""
    lines = [f"{len(verdict.violations)} violation(s)"]
    start = history[0].time_ns if history else 0
    for violation in verdict.violations[:limit]:
        lines.append(f"[{violation.kind}] {violation.message}")
        if violation.idem_key is None:
            continue
        lines.append(f"  history of key {violation.idem_key}:")
        lines.extend(
            f"    +{(op.time_ns - start) / 1e6:10.1f} ms  process {op.process:<3}"
            f" {op.type:<6} {op.error_code or ''} {op.value}"
            for op in history
            if op.idem_key == violation.idem_key
        )
    if len(verdict.violations) > limit:
        lines.append(f"... and {len(verdict.violations) - limit} more")
    return "\n".join(lines)
