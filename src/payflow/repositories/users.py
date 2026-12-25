from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Table, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.user import User

_users = cast(Table, User.__table__)


@dataclass(frozen=True)
class UserRow:
    id: UUID
    email: str
    password_hash: str
    role: str
    created_at: datetime


def _row(row: Any) -> UserRow:
    return UserRow(row.id, row.email, row.password_hash, row.role, row.created_at)


async def create(
    conn: AsyncConnection,
    *,
    user_id: UUID,
    email: str,
    password_hash: str,
    role: str,
    created_at: datetime,
) -> UserRow | None:
    """Returns ``None`` when the email is already registered."""
    statement = (
        insert(_users)
        .values(
            id=user_id,
            email=email,
            password_hash=password_hash,
            role=role,
            created_at=created_at,
        )
        .on_conflict_do_nothing(index_elements=["email"])
        .returning(*_users.c)
    )
    row = (await conn.execute(statement)).first()
    return None if row is None else _row(row)


async def get(conn: AsyncConnection, user_id: UUID) -> UserRow | None:
    row = (await conn.execute(select(_users).where(_users.c.id == user_id))).first()
    return None if row is None else _row(row)


async def get_by_email(conn: AsyncConnection, email: str) -> UserRow | None:
    row = (await conn.execute(select(_users).where(_users.c.email == email))).first()
    return None if row is None else _row(row)


async def set_role(conn: AsyncConnection, user_id: UUID, role: str) -> None:
    await conn.execute(update(_users).where(_users.c.id == user_id).values(role=role))
