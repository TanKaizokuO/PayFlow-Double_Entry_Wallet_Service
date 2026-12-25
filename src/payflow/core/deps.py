"""FastAPI dependencies: the authenticated actor and the Idempotency-Key header."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

from fastapi import Depends, Header
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError

from payflow.core.context import user_id_var
from payflow.core.errors import AppError, ErrorCode
from payflow.core.logging import get_logger
from payflow.core.redis import get_redis
from payflow.core.security import decode_token

if TYPE_CHECKING:
    from payflow.core.authz import Role

logger = get_logger(__name__)
_bearer = HTTPBearer(auto_error=False)

DENYLIST_PREFIX = "auth:deny:"
MAX_IDEMPOTENCY_KEY_LENGTH = 255


@dataclass(frozen=True)
class Actor:
    user_id: UUID
    role: Role


async def current_claims(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> dict[str, Any]:
    if credentials is None:
        raise AppError(
            ErrorCode.AUTH_TOKEN_INVALID,
            "Bearer token required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    claims = decode_token(credentials.credentials)
    try:
        denied = await get_redis().exists(f"{DENYLIST_PREFIX}{claims['jti']}")
    except RedisError as exc:
        # Fail open (docs/decisions.md D-17): access tokens are short lived.
        logger.warning("denylist_unavailable", error=type(exc).__name__)
        denied = 0
    if denied:
        raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Token has been revoked")
    user_id_var.set(str(claims["sub"]))
    return claims


async def current_actor(claims: Annotated[dict[str, Any], Depends(current_claims)]) -> Actor:
    # Imported here because core.authz imports this module.
    from payflow.core.authz import Role

    try:
        return Actor(user_id=UUID(claims["sub"]), role=Role(claims["role"]))
    except ValueError as exc:
        raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Token claims are not valid") from exc


async def idempotency_key(
    key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if not key:
        raise AppError(ErrorCode.IDEMPOTENCY_KEY_MISSING, "Idempotency-Key header is required")
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH or not key.isprintable():
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"Idempotency-Key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} printable characters",
        )
    return key
