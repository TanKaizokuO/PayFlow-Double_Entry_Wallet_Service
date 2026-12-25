"""Hand-made histories: the checker accepts a clean one and names each kind of damage."""

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from payflow.core.faults import parse_faults
from tests.history.checker import FinalState, Posting, Verdict, check, explain
from tests.history.model import Op, OpType, read_jsonl, write_jsonl
from tests.history.runner import fault_spec, plan_ops

INITIAL = {"a": 100, "b": 100}


def transfer(
    process: int, key: str, *outcomes: OpType, amount: int = 10, txn: str | None = None
) -> list[Op]:
    """One invoke and one completion per outcome, all with the same key, from `a` to `b`."""
    value = {"from": "a", "to": "b", "amount_minor": amount}
    history: list[Op] = []
    for outcome in outcomes:
        history.append(Op(process, "invoke", "transfer", value, key))
        if outcome == "ok":
            answer = {**value, "transaction_id": txn or f"txn-{key}"}
            history.append(Op(process, "ok", "transfer", answer, key))
        else:
            code = "WALLET_INSUFFICIENT_FUNDS" if outcome == "fail" else "ReadTimeout"
            history.append(Op(process, outcome, "transfer", value, key, error_code=code))
    return history


def read(process: int, balance: int) -> list[Op]:
    return [
        Op(process, "invoke", "read", {"wallet": "a"}),
        Op(process, "ok", "read", {"wallet": "a", "balance_minor": balance}),
    ]


def posting(key: str | None, amount: int = 10, txn: str | None = None) -> Posting:
    return Posting(txn or f"txn-{key}", key, "a", "b", amount)


def final(moved: int, *postings: Posting) -> FinalState:
    return FinalState(
        initial_balances=INITIAL,
        final_balances={"a": 100 - moved, "b": 100 + moved},
        postings=postings,
        reconcile_ok=True,
    )


def kinds(verdict: Verdict) -> set[str]:
    return {violation.kind for violation in verdict.violations}


CLEAN: Sequence[Op] = [
    *transfer(0, "k1", "ok"),
    *transfer(1, "k2", "fail", amount=500),
    *transfer(2, "k3", "info", "ok"),
    *transfer(3, "k4", "info"),
    *transfer(4, "k5", "info"),
    *read(5, 0),
]


def test_a_clean_history_passes() -> None:
    verdict = check(CLEAN, final(30, posting("k1"), posting("k3"), posting("k4")))
    assert verdict.ok, explain(CLEAN, verdict)
    assert verdict.counts["transfer"] == {"invoke": 6, "ok": 2, "fail": 1, "info": 3}
    assert verdict.counts["read"] == {"invoke": 1, "ok": 1, "fail": 0, "info": 0}
    assert (verdict.indeterminate_keys, verdict.unresolved_keys) == (3, 2)


def test_an_unknown_transfer_may_have_happened_or_not() -> None:
    history = transfer(0, "k", "info")
    assert check(history, final(0)).ok
    assert check(history, final(10, posting("k"))).ok


def test_a_doubled_posting_is_found() -> None:
    twice = (posting("k", txn="txn-k"), posting("k", txn="txn-2"))
    assert kinds(check(transfer(0, "k", "ok"), final(20, *twice))) == {
        "duplicate",
        "conservation",
    }
    # Without any answer, one posting is allowed, but still not two.
    assert "duplicate" in kinds(check(transfer(0, "k", "info"), final(20, *twice)))


def test_a_posting_without_a_key_is_found() -> None:
    state = final(20, posting("k"), posting(None, txn="txn-x"))
    assert kinds(check(transfer(0, "k", "ok"), state)) == {"phantom_write", "conservation"}


def test_a_lost_write_is_found() -> None:
    verdict = check(transfer(0, "k", "ok"), final(0))
    assert kinds(verdict) == {"lost_write", "conservation"}


def test_a_phantom_write_is_found() -> None:
    verdict = check(transfer(0, "k", "fail"), final(10, posting("k")))
    assert kinds(verdict) == {"phantom_write", "conservation"}


def test_a_negative_read_is_found() -> None:
    assert kinds(check(read(0, -1), final(0))) == {"negative_read"}


def test_success_and_refusal_for_one_key_is_found() -> None:
    verdict = check(transfer(0, "k", "fail", "ok"), final(10, posting("k")))
    assert kinds(verdict) == {"contradiction"}


def test_a_wrong_amount_or_transaction_id_is_found() -> None:
    history = transfer(0, "k", "ok")
    assert "wrong_posting" in kinds(check(history, final(9, posting("k", amount=9))))
    assert kinds(check(history, final(10, posting("k", txn="txn-other")))) == {"wrong_answer"}


def test_money_from_nowhere_is_found() -> None:
    state = replace(final(0), final_balances={"a": 100, "b": 101})
    assert kinds(check([], state)) == {"conservation"}


def test_a_failed_reconciliation_is_found() -> None:
    state = replace(final(0), reconcile_ok=False, broken_invariants=["I3"])
    verdict = check([], state)
    assert kinds(verdict) == {"projection"}
    assert "I3" in explain([], verdict)


def test_a_malformed_history_is_found() -> None:
    invoke, completion = transfer(0, "k", "info")
    assert kinds(check([completion], final(0))) == {"malformed"}
    assert kinds(check([invoke, invoke, completion], final(0))) == {"malformed"}


def test_the_explanation_shows_the_events_of_the_broken_key_only() -> None:
    history = [*transfer(0, "good", "ok"), *transfer(1, "bad", "info", "ok")]
    text = explain(history, check(history, final(10, posting("good"))))
    assert "[lost_write]" in text
    assert "history of key bad" in text
    assert "ReadTimeout" in text
    assert "history of key good" not in text


def test_a_history_survives_the_file(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "history.jsonl"
    write_jsonl(path, CLEAN)
    assert read_jsonl(path) == list(CLEAN)


def test_the_seed_decides_the_plan_and_the_faults() -> None:
    assert plan_ops(7, 4, 100) == plan_ops(7, 4, 100)
    assert plan_ops(7, 4, 100) != plan_ops(8, 4, 100)
    assert sum(len(plan) for plan in plan_ops(7, 4, 101)) == 101
    assert fault_spec(7) == fault_spec(7)
    for seed in range(50):
        assert len(parse_faults(fault_spec(seed))) == 5
