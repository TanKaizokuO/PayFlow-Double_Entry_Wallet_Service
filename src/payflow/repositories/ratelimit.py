"""SQL for the rate limit aggregates."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from payflow.models.ratelimit import RateLimitMetric


@dataclass(frozen=True, slots=True)
class MetricRow:
    window_start: datetime
    route: str
    role: str
    allowed: int
    rejected: int


async def add(conn: AsyncConnection, row: MetricRow) -> None:
    """Insert the row, or add its counts to the existing one."""
    statement = insert(RateLimitMetric).values(
        id=uuid.uuid4(),
        window_start=row.window_start,
        route=row.route,
        role=row.role,
        allowed=row.allowed,
        rejected=row.rejected,
    )
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=["window_start", "route", "role"],
            set_={
                "allowed": RateLimitMetric.allowed + statement.excluded.allowed,
                "rejected": RateLimitMetric.rejected + statement.excluded.rejected,
            },
        )
    )


async def list_all(conn: AsyncConnection) -> list[MetricRow]:
    result = await conn.execute(
        select(
            RateLimitMetric.window_start,
            RateLimitMetric.route,
            RateLimitMetric.role,
            RateLimitMetric.allowed,
            RateLimitMetric.rejected,
        ).order_by(RateLimitMetric.window_start, RateLimitMetric.route, RateLimitMetric.role)
    )
    return [MetricRow(**row) for row in result.mappings()]
