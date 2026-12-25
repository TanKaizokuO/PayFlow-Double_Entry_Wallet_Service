"""Money as integer minor units. Only this module's class represents an amount."""

from dataclasses import dataclass

from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode

BIGINT_MAX = 2**63 - 1


@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        # bool is a subclass of int, so check the exact type.
        if type(self.amount_minor) is not int:
            raise AppError(ErrorCode.AMOUNT_INVALID, "amount_minor must be an integer")
        if not -BIGINT_MAX <= self.amount_minor <= BIGINT_MAX:
            raise AppError(ErrorCode.AMOUNT_INVALID, "amount_minor is out of range")
        if self.currency not in get_settings().currencies:
            raise AppError(ErrorCode.CURRENCY_UNSUPPORTED, "Unsupported currency")

    def __add__(self, other: object) -> "Money":
        if not isinstance(other, Money):
            return NotImplemented
        if other.currency != self.currency:
            raise AppError(
                ErrorCode.CURRENCY_MISMATCH, f"Cannot add {other.currency} to {self.currency}"
            )
        return Money(self.amount_minor + other.amount_minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount_minor, self.currency)
