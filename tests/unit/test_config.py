import pytest
from pydantic import ValidationError

from payflow.core.config import DEV_JWT_SECRET, Settings

SECRET = "a-strong-production-secret-0123456789"


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_currencies_come_from_a_comma_separated_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PAYFLOW_CURRENCIES", "INR, USD")
    assert settings().currencies == ("INR", "USD")


@pytest.mark.parametrize("value", ["", "inr", "RUPEE"])
def test_malformed_currencies_are_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        settings(currencies=value)


def test_short_jwt_secret_is_refused() -> None:
    with pytest.raises(ValidationError):
        settings(jwt_secret="too-short")


def test_production_refuses_the_dev_secret() -> None:
    with pytest.raises(ValidationError):
        settings(env="production", jwt_secret=DEV_JWT_SECRET, faults="")


def test_production_refuses_fault_injection() -> None:
    with pytest.raises(ValidationError):
        settings(env="production", jwt_secret=SECRET, faults="ledger.before_commit=raise@1")


def test_production_boots_with_a_real_secret() -> None:
    assert settings(env="production", jwt_secret=SECRET, faults="").env == "production"


def test_unknown_fail_mode_is_refused() -> None:
    with pytest.raises(ValidationError):
        settings(rate_limit_fail_mode="ajar")
