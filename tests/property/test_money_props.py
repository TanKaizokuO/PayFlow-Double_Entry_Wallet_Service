"""Properties of `Money`. Pure arithmetic: no database."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import BIGINT_MAX, Money

CURRENCIES = ("INR", "USD", "EUR")

currencies = st.sampled_from(CURRENCIES)
amounts = st.integers(min_value=-BIGINT_MAX, max_value=BIGINT_MAX)
# Three of these always add up to less than BIGINT_MAX.
small_amounts = st.integers(min_value=-(BIGINT_MAX // 3), max_value=BIGINT_MAX // 3)


@given(a=small_amounts, b=small_amounts, currency=currencies)
def test_addition_is_integer_addition_and_commutes(a: int, b: int, currency: str) -> None:
    total = Money(a, currency) + Money(b, currency)
    assert total == Money(a + b, currency)
    assert total == Money(b, currency) + Money(a, currency)
    assert type(total.amount_minor) is int


@given(a=small_amounts, b=small_amounts, c=small_amounts, currency=currencies)
def test_addition_is_associative(a: int, b: int, c: int, currency: str) -> None:
    x, y, z = (Money(amount, currency) for amount in (a, b, c))
    assert (x + y) + z == x + (y + z)


@given(amount=amounts, currency=currencies)
def test_a_debit_and_its_credit_cancel_out(amount: int, currency: str) -> None:
    money = Money(amount, currency)
    negated = -money
    assert -negated == money
    assert money + (-money) == Money(0, currency)
    assert money + Money(0, currency) == money


@given(a=amounts, b=amounts, currency=currencies)
def test_a_sum_is_exact_or_refused(a: int, b: int, currency: str) -> None:
    """Never wrapped around, never rounded."""
    if abs(a + b) <= BIGINT_MAX:
        assert (Money(a, currency) + Money(b, currency)).amount_minor == a + b
        return
    with pytest.raises(AppError) as caught:
        Money(a, currency) + Money(b, currency)
    assert caught.value.code is ErrorCode.AMOUNT_INVALID


@given(
    a=small_amounts,
    b=small_amounts,
    pair=st.lists(currencies, min_size=2, max_size=2, unique=True),
)
def test_currencies_never_mix(a: int, b: int, pair: list[str]) -> None:
    with pytest.raises(AppError) as caught:
        Money(a, pair[0]) + Money(b, pair[1])
    assert caught.value.code is ErrorCode.CURRENCY_MISMATCH


@given(amount=st.one_of(st.floats(), st.booleans(), st.text(), st.decimals(), st.none()))
def test_only_integers_are_amounts(amount: object) -> None:
    with pytest.raises(AppError) as caught:
        Money(amount, "INR")  # type: ignore[arg-type]
    assert caught.value.code is ErrorCode.AMOUNT_INVALID
