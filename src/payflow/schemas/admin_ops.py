"""Audit log and rate limit admin payloads."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    id: UUID
    actor_id: UUID | None
    action: str
    entity_type: str
    entity_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    request_id: str | None
    created_at: datetime
    prev_hash: str
    hash: str


class AuditLogPage(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    items: list[AuditLogOut]
    next_cursor: str | None


class AuditBreakOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    reason: str


class AuditVerifyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ok: bool
    checked: int
    first_break: AuditBreakOut | None


class PolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    limit: int | None
    window_s: int
    algo: str


class PolicyUpdate(BaseModel):
    """``limit: null`` means unlimited. ``algo: null`` keeps the configured default."""

    model_config = ConfigDict(extra="forbid")

    limit: int | None = Field(gt=0, le=1_000_000)
    window_s: int = Field(default=60, ge=1, le=3600)
    algo: Literal["tb", "swl", "swc"] | None = None


class BucketOut(BaseModel):
    key: str
    ttl_ms: int
    state: dict[str, str]


class RateLimitsOut(BaseModel):
    policies: dict[str, PolicyOut]
    route_overrides: dict[str, PolicyOut]
    buckets: list[BucketOut]
