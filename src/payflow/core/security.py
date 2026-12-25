"""Password hashing (Argon2) and JWT (HS256) encoding."""

import uuid
from datetime import timedelta
from functools import lru_cache
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode

ALGORITHM = "HS256"


@lru_cache
def _hasher(time_cost: int, memory_kib: int) -> PasswordHasher:
    return PasswordHasher(time_cost=time_cost, memory_cost=memory_kib)


def _current_hasher() -> PasswordHasher:
    settings = get_settings()
    return _hasher(settings.argon2_time_cost, settings.argon2_memory_kib)


def hash_password(password: str) -> str:
    """CPU bound: call through ``asyncio.to_thread`` on the request path."""
    return _current_hasher().hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _current_hasher().verify(password_hash, password)
    except (Argon2Error, InvalidHashError):
        return False


def encode_token(
    sub: str, role: str, token_type: str, ttl_s: int, *, jti: str | None = None
) -> str:
    now = utcnow()
    claims = {
        "sub": sub,
        "role": role,
        "type": token_type,
        "jti": jti or str(uuid.uuid4()),
        "iat": now,
        "exp": now + timedelta(seconds=ttl_s),
    }
    return jwt.encode(claims, get_settings().jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str, expected_type: str = "access") -> dict[str, Any]:
    """Verify signature, expiry and token type. Does not consult the denylist."""
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            get_settings().jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["sub", "role", "type", "jti", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AppError(ErrorCode.AUTH_TOKEN_EXPIRED, "Token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Token is not valid") from exc
    if claims["type"] != expected_type:
        raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Wrong token type")
    return claims
