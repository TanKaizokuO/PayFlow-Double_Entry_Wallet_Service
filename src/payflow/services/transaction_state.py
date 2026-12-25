"""The transaction state machine. No other module decides whether a transition is legal."""

from collections.abc import Mapping

from payflow.core.errors import AppError, ErrorCode
from payflow.repositories.ledger import TransactionKind, TransactionStatus

TRANSITIONS: Mapping[TransactionStatus, frozenset[TransactionStatus]] = {
    TransactionStatus.PENDING: frozenset({TransactionStatus.POSTED, TransactionStatus.FAILED}),
    TransactionStatus.POSTED: frozenset({TransactionStatus.REVERSED}),
    TransactionStatus.FAILED: frozenset(),
    TransactionStatus.REVERSED: frozenset(),
}


def assert_transition(current: TransactionStatus, target: TransactionStatus) -> None:
    """Raise 409 `TRANSACTION_ILLEGAL_TRANSITION` unless `current` may become `target`."""
    if target not in TRANSITIONS[current]:
        raise AppError(
            ErrorCode.TRANSACTION_ILLEGAL_TRANSITION,
            f"A {current.value} transaction cannot become {target.value}",
        )


def assert_reversible(kind: TransactionKind, status: TransactionStatus) -> None:
    """Raise 409 unless the transaction may be reversed. A reversal itself never may (D-08)."""
    if kind is TransactionKind.REVERSAL:
        raise AppError(
            ErrorCode.TRANSACTION_ILLEGAL_TRANSITION, "A reversal cannot itself be reversed"
        )
    assert_transition(status, TransactionStatus.REVERSED)
