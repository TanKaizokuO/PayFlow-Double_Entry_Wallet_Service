import dataclasses

import pytest

from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import BIGINT_MAX, Money


def test_add_and_negate() -> None:
    assert Money(150, "INR") + Money(-50, "INR") == Money(100, "INR")
    assert -Money(100, "INR") == Money(-100, "INR")


@pytest.mark.parametrize("amount", [1.0, 1.5, True, "100", None])
def test_only_integers_are_amounts(amount: object) -> None:
    with pytest.raises(AppError) as caught:
        Money(amount, "INR")  # type: ignore[arg-type]
    assert caught.value.code is ErrorCode.AMOUNT_INVALID


@pytest.mark.parametrize("amount", [BIGINT_MAX + 1, -BIGINT_MAX - 1])
def test_amount_must_fit_bigint(amount: int) -> None:
    with pytest.raises(AppError) as caught:
        Money(amount, "INR")
    assert caught.value.code is ErrorCode.AMOUNT_INVALID


def test_unknown_currency_is_rejected() -> None:
    with pytest.raises(AppError) as caught:
        Money(1, "XXX")
    assert caught.value.code is ErrorCode.CURRENCY_UNSUPPORTED


def test_currencies_do_not_mix() -> None:
    with pytest.raises(AppError) as caught:
        Money(1, "INR") + Money(1, "USD")
    assert caught.value.code is ErrorCode.CURRENCY_MISMATCH


def test_money_is_immutable() -> None:
    money = Money(1, "INR")
    with pytest.raises(dataclasses.FrozenInstanceError):
        money.amount_minor = 2  # type: ignore[misc]
