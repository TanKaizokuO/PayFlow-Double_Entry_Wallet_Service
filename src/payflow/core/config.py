"""All configuration. Every value comes from a ``PAYFLOW_*`` environment variable."""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-0123456789"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PAYFLOW_", env_file=".env", extra="ignore", frozen=True
    )

    env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+asyncpg://payflow_app:payflow_app@127.0.0.1:54330/payflow"
    migrator_database_url: str = (
        "postgresql+psycopg://payflow_migrator:payflow_migrator@127.0.0.1:54330/payflow"
    )
    redis_url: str = "redis://127.0.0.1:63790/0"

    jwt_secret: str = Field(default=DEV_JWT_SECRET, min_length=32, repr=False)
    jwt_access_ttl_s: int = Field(default=900, gt=0)
    jwt_refresh_ttl_s: int = Field(default=1_209_600, gt=0)
    argon2_time_cost: int = Field(default=3, ge=1)
    argon2_memory_kib: int = Field(default=65_536, ge=8192)

    currencies: Annotated[tuple[str, ...], NoDecode] = ("INR", "USD", "EUR")
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=20, ge=0)
    lock_timeout_ms: int = Field(default=3000, gt=0)
    tx_max_retries: int = Field(default=3, ge=0)
    idempotency_ttl_s: int = Field(default=86_400, gt=0)
    idempotency_stale_after_s: int = Field(default=60, gt=0)

    rate_limit_fail_mode: Literal["open", "closed"] = "open"
    rate_limit_algo: Literal["tb", "swl", "swc"] = "tb"
    trust_proxy: bool = False
    login_ip_limit_per_min: int = Field(default=5, gt=0)
    login_lockout_threshold: int = Field(default=5, gt=0)
    login_lockout_s: int = Field(default=900, gt=0)

    log_level: str = "INFO"
    log_json: bool = True

    faults: str = ""
    fault_seed: int = 0

    worker_outbox_interval_s: float = Field(default=1, gt=0)
    worker_reconcile_interval_s: float = Field(default=86_400, gt=0)
    worker_reconcile_on_start: bool = True
    worker_sweep_interval_s: float = Field(default=15, gt=0)
    worker_rl_flush_interval_s: float = Field(default=30, gt=0)
    worker_shutdown_timeout_s: float = Field(default=20, gt=0)
    webhook_url: str = ""

    @field_validator("currencies", mode="before")
    @classmethod
    def _split_currencies(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("currencies")
    @classmethod
    def _check_currencies(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one currency is required")
        for code in value:
            if not (len(code) == 3 and code.isascii() and code.isalpha() and code.isupper()):
                raise ValueError(f"currency codes are three upper-case letters, got {code!r}")
        return value

    @field_validator("log_level")
    @classmethod
    def _check_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"unknown log level {value!r}")
        return level

    @model_validator(mode="after")
    def _check_production(self) -> "Settings":
        if self.env == "production":
            if self.jwt_secret == DEV_JWT_SECRET:
                raise ValueError("PAYFLOW_JWT_SECRET must not be the dev default in production")
            if self.faults:
                raise ValueError("PAYFLOW_FAULTS must be empty in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
