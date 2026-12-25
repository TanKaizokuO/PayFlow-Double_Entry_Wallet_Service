from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode
from payflow.core.metrics import db_lock_retries_total
from payflow.services import ledger


class DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class Attempt:
    """Fails with the given SQLSTATEs in turn, then succeeds."""

    def __init__(self, *states: str) -> None:
        self.states = list(states)
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.states:
            raise DBAPIError("SELECT 1", {}, DriverError(self.states.pop(0)))
        return "done"


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger, "BACKOFF_BASE_S", 0)


def _retries() -> float:
    return db_lock_retries_total._value.get()


@pytest.mark.parametrize("state", ["40001", "40P01"])
async def test_lost_conflicts_are_retried(state: str) -> None:
    before = _retries()
    attempt = Attempt(state, state)
    assert await ledger.with_tx_retry(attempt, transaction_id=uuid4()) == "done"
    assert attempt.calls == 3
    assert _retries() - before == 2


async def test_retries_are_bounded() -> None:
    limit = get_settings().tx_max_retries
    attempt = Attempt(*["40P01"] * (limit + 5))
    with pytest.raises(AppError) as caught:
        await ledger.with_tx_retry(attempt, transaction_id=uuid4())
    assert caught.value.code is ErrorCode.CONCURRENCY_RETRY_EXHAUSTED
    assert attempt.calls == limit + 1


async def test_lock_timeout_is_not_retried() -> None:
    attempt = Attempt("55P03")
    with pytest.raises(AppError) as caught:
        await ledger.with_tx_retry(attempt, transaction_id=uuid4())
    assert caught.value.code is ErrorCode.LOCK_TIMEOUT
    assert caught.value.headers == {"Retry-After": "1"}
    assert attempt.calls == 1


async def test_other_database_errors_pass_through() -> None:
    attempt = Attempt("23514")
    with pytest.raises(DBAPIError):
        await ledger.with_tx_retry(attempt, transaction_id=uuid4())
    assert attempt.calls == 1
