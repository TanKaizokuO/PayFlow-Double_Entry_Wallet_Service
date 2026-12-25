"""Registration, login with lockout, refresh rotation with reuse detection, logout."""

import asyncio
import hashlib
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, cast
from uuid import UUID

from redis.exceptions import RedisError

from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.context import request_id_var
from payflow.core.db import transaction
from payflow.core.deps import DENYLIST_PREFIX
from payflow.core.errors import AppError, ErrorCode
from payflow.core.logging import get_logger
from payflow.core.redis import get_redis
from payflow.core.security import decode_token, encode_token, hash_password, verify_password
from payflow.repositories import tokens, users
from payflow.services import side_effects
from payflow.services.side_effects import DomainChange

logger = get_logger(__name__)


@dataclass(frozen=True)
class UserRecord:
    id: UUID
    email: str
    role: str
    created_at: datetime


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int


def _normalise(email: str) -> str:
    return email.strip().lower()


def _record(row: users.UserRow) -> UserRecord:
    return UserRecord(row.id, row.email, row.role, row.created_at)


async def _create(email: str, password: str, role: str) -> UserRecord | None:
    password_hash = await asyncio.to_thread(hash_password, password)
    async with transaction() as conn:
        row = await users.create(
            conn,
            user_id=uuid.uuid4(),
            email=_normalise(email),
            password_hash=password_hash,
            role=role,
            created_at=utcnow(),
        )
        if row is not None:
            # Last in the transaction: the audit append holds a global lock until commit.
            await side_effects.record(
                conn,
                DomainChange(
                    actor_id=row.id,
                    action="user.registered",
                    entity_type="user",
                    entity_id=str(row.id),
                    before=None,
                    after={"id": str(row.id), "role": row.role},
                    event_type=None,
                    payload={},
                    request_id=request_id_var.get(),
                ),
            )
    return None if row is None else _record(row)


async def register(email: str, password: str) -> UserRecord:
    """Public registration. The role is always customer."""
    user = await _create(email, password, "customer")
    if user is None:
        raise AppError(ErrorCode.EMAIL_ALREADY_REGISTERED, "Email is already registered")
    return user


async def ensure_user(email: str, password: str, role: str) -> UserRecord:
    """For seeding and the CLI only: create the user, or return the existing one unchanged."""
    user = await _create(email, password, role)
    if user is not None:
        return user
    async with transaction() as conn:
        row = await users.get_by_email(conn, _normalise(email))
    if row is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "User disappeared while seeding")
    return _record(row)


@lru_cache
def _dummy_hash(time_cost: int, memory_kib: int) -> str:
    # Keyed by the cost settings so the dummy verify costs the same as a real one.
    return hash_password("payflow-dummy-password")


def _burn_verify(password: str) -> None:
    settings = get_settings()
    verify_password(password, _dummy_hash(settings.argon2_time_cost, settings.argon2_memory_kib))


def _locked_error(retry_after: int) -> AppError:
    return AppError(
        ErrorCode.AUTH_ACCOUNT_LOCKED,
        "Account is temporarily locked after repeated failed logins",
        headers={"Retry-After": str(retry_after)},
    )


async def _lock_ttl(identity: str) -> int:
    try:
        return int(await get_redis().ttl(f"auth:lock:{identity}"))
    except RedisError as exc:
        logger.warning("lockout_unavailable", error=type(exc).__name__)
        return 0


async def _record_failure(identity: str) -> bool:
    """Count one failed login. Returns True when this failure locks the account."""
    settings = get_settings()
    fail_key = f"auth:fail:{identity}"
    try:
        redis = get_redis()
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(fail_key)
            pipe.expire(fail_key, settings.login_lockout_s, nx=True)
            count, _ = await pipe.execute()
        if int(count) < settings.login_lockout_threshold:
            return False
        await redis.set(f"auth:lock:{identity}", "1", ex=settings.login_lockout_s)
        await redis.delete(fail_key)
    except RedisError as exc:
        logger.warning("lockout_unavailable", error=type(exc).__name__)
        return False
    return True


async def _clear_failures(identity: str) -> None:
    try:
        await cast(Awaitable[Any], get_redis().delete(f"auth:fail:{identity}"))
    except RedisError as exc:
        logger.warning("lockout_unavailable", error=type(exc).__name__)


async def _issue(user_id: UUID, role: str, family_id: UUID, jti: UUID) -> TokenPair:
    settings = get_settings()
    return TokenPair(
        access_token=encode_token(str(user_id), role, "access", settings.jwt_access_ttl_s),
        refresh_token=encode_token(
            str(user_id), role, "refresh", settings.jwt_refresh_ttl_s, jti=str(jti)
        ),
        expires_in=settings.jwt_access_ttl_s,
    )


async def login(email: str, password: str) -> TokenPair:
    email = _normalise(email)
    async with transaction() as conn:
        user = await users.get_by_email(conn, email)
    # Unknown emails are counted and locked like real ones, so lockout reveals nothing.
    identity = str(user.id) if user else "anon:" + hashlib.sha256(email.encode()).hexdigest()

    ttl = await _lock_ttl(identity)
    if ttl > 0:
        raise _locked_error(ttl)

    if user is None:
        await asyncio.to_thread(_burn_verify, password)
        valid = False
    else:
        valid = await asyncio.to_thread(verify_password, password, user.password_hash)

    if user is None or not valid:
        if await _record_failure(identity):
            logger.warning("account_locked", identity=identity)
            raise _locked_error(get_settings().login_lockout_s)
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "Invalid email or password")

    await _clear_failures(identity)
    jti, family_id, now = uuid.uuid4(), uuid.uuid4(), utcnow()
    async with transaction() as conn:
        await tokens.add(
            conn,
            jti=jti,
            user_id=user.id,
            family_id=family_id,
            expires_at=now + timedelta(seconds=get_settings().jwt_refresh_ttl_s),
            created_at=now,
        )
    return await _issue(user.id, user.role, family_id, jti)


def _token_id(claims: dict[str, Any]) -> UUID:
    try:
        return UUID(claims["jti"])
    except ValueError as exc:
        raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Token claims are not valid") from exc


async def refresh(refresh_token: str) -> TokenPair:
    """Rotate. A token that was already used or revoked revokes its whole family."""
    jti = _token_id(decode_token(refresh_token, "refresh"))
    new_jti, now = uuid.uuid4(), utcnow()
    user: users.UserRow | None = None
    async with transaction() as conn:
        stored = await tokens.get_for_update(conn, jti)
        if stored is None:
            raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Unknown refresh token")
        if stored.revoked_at is not None or stored.replaced_by is not None:
            await tokens.revoke_family(conn, stored.family_id, now)
        else:
            user = await users.get(conn, stored.user_id)
            if user is None:
                raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Unknown refresh token")
            await tokens.add(
                conn,
                jti=new_jti,
                user_id=user.id,
                family_id=stored.family_id,
                expires_at=now + timedelta(seconds=get_settings().jwt_refresh_ttl_s),
                created_at=now,
            )
            await tokens.mark_replaced(conn, jti, new_jti)
    # Raised after the block so the family revocation is committed, not rolled back.
    if user is None:
        logger.warning("refresh_reuse_detected", user_id=str(stored.user_id))
        raise AppError(ErrorCode.AUTH_REFRESH_REUSED, "Refresh token was already used")
    return await _issue(user.id, user.role, stored.family_id, new_jti)


async def logout(access_claims: dict[str, Any], refresh_token: str) -> None:
    """Revoke the refresh family and deny the access token until it would expire."""
    jti = _token_id(decode_token(refresh_token, "refresh"))
    now = utcnow()
    async with transaction() as conn:
        stored = await tokens.get_for_update(conn, jti)
        if stored is None or str(stored.user_id) != access_claims["sub"]:
            raise AppError(ErrorCode.AUTH_TOKEN_INVALID, "Unknown refresh token")
        await tokens.revoke_family(conn, stored.family_id, now)

    remaining = int(access_claims["exp"] - now.timestamp()) + 1
    if remaining <= 0:
        return
    try:
        await get_redis().set(f"{DENYLIST_PREFIX}{access_claims['jti']}", "1", ex=remaining)
    except RedisError as exc:
        raise AppError(
            ErrorCode.DEPENDENCY_UNAVAILABLE, "Could not revoke the access token; try again"
        ) from exc
