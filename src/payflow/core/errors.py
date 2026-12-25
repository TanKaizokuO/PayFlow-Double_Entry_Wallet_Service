"""The error catalogue and the RFC 7807 renderers. Codes are an API contract: only add."""

from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from payflow.core.context import request_id_var

PROBLEM_MEDIA_TYPE = "application/problem+json"
TYPE_BASE = "https://payflow.dev/errors/"


class ErrorCode(StrEnum):
    VALIDATION_FAILED = "VALIDATION_FAILED"
    AMOUNT_INVALID = "AMOUNT_INVALID"
    CURRENCY_UNSUPPORTED = "CURRENCY_UNSUPPORTED"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    SAME_WALLET_TRANSFER = "SAME_WALLET_TRANSFER"
    WALLET_INSUFFICIENT_FUNDS = "WALLET_INSUFFICIENT_FUNDS"
    CURSOR_INVALID = "CURSOR_INVALID"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    IDEMPOTENCY_KEY_MISSING = "IDEMPOTENCY_KEY_MISSING"
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    AUTH_TOKEN_INVALID = "AUTH_TOKEN_INVALID"
    AUTH_TOKEN_EXPIRED = "AUTH_TOKEN_EXPIRED"
    AUTH_REFRESH_REUSED = "AUTH_REFRESH_REUSED"
    AUTH_ACCOUNT_LOCKED = "AUTH_ACCOUNT_LOCKED"
    FORBIDDEN = "FORBIDDEN"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    WALLET_ALREADY_EXISTS = "WALLET_ALREADY_EXISTS"
    EMAIL_ALREADY_REGISTERED = "EMAIL_ALREADY_REGISTERED"
    TRANSACTION_ILLEGAL_TRANSITION = "TRANSACTION_ILLEGAL_TRANSITION"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"
    RATE_LIMITED = "RATE_LIMITED"
    LOCK_TIMEOUT = "LOCK_TIMEOUT"
    CONCURRENCY_RETRY_EXHAUSTED = "CONCURRENCY_RETRY_EXHAUSTED"
    RATE_LIMITER_UNAVAILABLE = "RATE_LIMITER_UNAVAILABLE"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


CATALOGUE: dict[ErrorCode, tuple[int, str]] = {
    ErrorCode.VALIDATION_FAILED: (422, "Validation failed"),
    ErrorCode.AMOUNT_INVALID: (422, "Invalid amount"),
    ErrorCode.CURRENCY_UNSUPPORTED: (422, "Unsupported currency"),
    ErrorCode.CURRENCY_MISMATCH: (422, "Currency mismatch"),
    ErrorCode.SAME_WALLET_TRANSFER: (422, "Same wallet transfer"),
    ErrorCode.WALLET_INSUFFICIENT_FUNDS: (422, "Insufficient funds"),
    ErrorCode.CURSOR_INVALID: (422, "Invalid cursor"),
    ErrorCode.IDEMPOTENCY_KEY_REUSED: (422, "Idempotency key reused"),
    ErrorCode.IDEMPOTENCY_KEY_MISSING: (400, "Idempotency key missing"),
    ErrorCode.AUTH_INVALID_CREDENTIALS: (401, "Invalid credentials"),
    ErrorCode.AUTH_TOKEN_INVALID: (401, "Invalid token"),
    ErrorCode.AUTH_TOKEN_EXPIRED: (401, "Token expired"),
    ErrorCode.AUTH_REFRESH_REUSED: (401, "Refresh token reused"),
    ErrorCode.AUTH_ACCOUNT_LOCKED: (423, "Account locked"),
    ErrorCode.FORBIDDEN: (403, "Forbidden"),
    ErrorCode.RESOURCE_NOT_FOUND: (404, "Resource not found"),
    ErrorCode.METHOD_NOT_ALLOWED: (405, "Method not allowed"),
    ErrorCode.WALLET_ALREADY_EXISTS: (409, "Wallet already exists"),
    ErrorCode.EMAIL_ALREADY_REGISTERED: (409, "Email already registered"),
    ErrorCode.TRANSACTION_ILLEGAL_TRANSITION: (409, "Illegal transaction transition"),
    ErrorCode.IDEMPOTENCY_IN_PROGRESS: (409, "Request already in progress"),
    ErrorCode.RATE_LIMITED: (429, "Rate limited"),
    ErrorCode.LOCK_TIMEOUT: (503, "Lock timeout"),
    ErrorCode.CONCURRENCY_RETRY_EXHAUSTED: (503, "Concurrency retries exhausted"),
    ErrorCode.RATE_LIMITER_UNAVAILABLE: (503, "Rate limiter unavailable"),
    ErrorCode.DEPENDENCY_UNAVAILABLE: (503, "Dependency unavailable"),
    ErrorCode.INTERNAL_ERROR: (500, "Internal error"),
}


class AppError(Exception):
    """The only error services and routers raise. ``ext`` goes into the problem body."""

    def __init__(
        self,
        code: ErrorCode,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
        **ext: Any,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.headers = headers
        self.ext = ext

    @property
    def status(self) -> int:
        return CATALOGUE[self.code][0]

    @property
    def title(self) -> str:
        return CATALOGUE[self.code][1]


def problem_body(exc: AppError, instance: str, request_id: str | None) -> dict[str, Any]:
    body: dict[str, Any] = dict(exc.ext)
    body.update(
        type=TYPE_BASE + exc.code.lower().replace("_", "-"),
        title=exc.title,
        status=exc.status,
        code=exc.code.value,
        detail=exc.detail,
        instance=instance,
        request_id=request_id,
    )
    return body


def problem_response(exc: AppError, instance: str) -> JSONResponse:
    return JSONResponse(
        problem_body(exc, instance, request_id_var.get()),
        status_code=exc.status,
        headers=exc.headers,
        media_type=PROBLEM_MEDIA_TYPE,
    )


async def _handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    return problem_response(exc, request.url.path)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    # Input values are left out on purpose: they can hold passwords or tokens.
    errors = [
        {"loc": [str(part) for part in err["loc"]], "msg": err["msg"], "type": err["type"]}
        for err in exc.errors()
    ]
    error = AppError(ErrorCode.VALIDATION_FAILED, "Request validation failed", errors=errors)
    return problem_response(error, request.url.path)


async def _handle_http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = {
        404: ErrorCode.RESOURCE_NOT_FOUND,
        405: ErrorCode.METHOD_NOT_ALLOWED,
    }.get(exc.status_code, ErrorCode.VALIDATION_FAILED)
    headers = dict(exc.headers) if exc.headers else None
    return problem_response(AppError(code, str(exc.detail), headers=headers), request.url.path)


def register_exception_handlers(app: FastAPI) -> None:
    """Unhandled exceptions are rendered by the request context middleware."""
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_error)
