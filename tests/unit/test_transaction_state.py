import itertools

import pytest

from payflow.core.errors import AppError, ErrorCode
from payflow.repositories.ledger import TransactionKind, TransactionStatus
from payflow.services.transaction_state import assert_reversible, assert_transition

LEGAL = {("pending", "posted"), ("pending", "failed"), ("posted", "reversed")}


@pytest.mark.parametrize(
    ("current", "target"), list(itertools.product(TransactionStatus, repeat=2))
)
def test_every_pair(current: TransactionStatus, target: TransactionStatus) -> None:
    if (current.value, target.value) in LEGAL:
        assert_transition(current, target)
        return
    with pytest.raises(AppError) as caught:
        assert_transition(current, target)
    assert caught.value.code is ErrorCode.TRANSACTION_ILLEGAL_TRANSITION
    assert caught.value.status == 409


@pytest.mark.parametrize(
    ("kind", "status"), list(itertools.product(TransactionKind, TransactionStatus))
)
def test_only_posted_movements_are_reversible(
    kind: TransactionKind, status: TransactionStatus
) -> None:
    if kind.value in {"topup", "transfer"} and status.value == "posted":
        assert_reversible(kind, status)
        return
    with pytest.raises(AppError) as caught:
        assert_reversible(kind, status)
    assert caught.value.code is ErrorCode.TRANSACTION_ILLEGAL_TRANSITION
