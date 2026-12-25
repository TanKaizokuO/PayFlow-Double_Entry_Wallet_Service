from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import Table, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.token import RefreshToken

_tokens = cast(Table, RefreshToken.__table__)


@dataclass(frozen=True)
class RefreshTokenRow:
    jti: UUID
    user_id: UUID
    family_id: UUID
    expires_at: datetime
    revoked_at: datetime | None
    replaced_by: UUID | None


async def add(
    conn: AsyncConnection,
    *,
    jti: UUID,
    user_id: UUID,
    family_id: UUID,
    expires_at: datetime,
    created_at: datetime,
) -> None:
    await conn.execute(
        insert(_tokens).values(
            jti=jti,
            user_id=user_id,
            family_id=family_id,
            expires_at=expires_at,
            created_at=created_at,
        )
    )


async def get_for_update(conn: AsyncConnection, jti: UUID) -> RefreshTokenRow | None:
    statement = select(_tokens).where(_tokens.c.jti == jti).with_for_update()
    row = (await conn.execute(statement)).first()
    if row is None:
        return None
    return RefreshTokenRow(
        row.jti, row.user_id, row.family_id, row.expires_at, row.revoked_at, row.replaced_by
    )


async def mark_replaced(conn: AsyncConnection, jti: UUID, replaced_by: UUID) -> None:
    await conn.execute(update(_tokens).where(_tokens.c.jti == jti).values(replaced_by=replaced_by))


async def revoke_family(conn: AsyncConnection, family_id: UUID, now: datetime) -> None:
    await conn.execute(
        update(_tokens)
        .where(_tokens.c.family_id == family_id, _tokens.c.revoked_at.is_(None))
        .values(revoked_at=now)
    )
