"""Operator endpoints: audit log and rate limits."""

from typing import Literal

from fastapi import APIRouter, Depends, Query

from payflow.core.authz import Role, require
from payflow.core.context import request_id_var
from payflow.core.deps import Actor
from payflow.core.pagination import DEFAULT_LIMIT, MAX_LIMIT
from payflow.schemas.admin_ops import (
    AuditLogPage,
    AuditVerifyOut,
    BucketOut,
    PolicyOut,
    PolicyUpdate,
    RateLimitsOut,
)
from payflow.services import audit, ratelimit_policy

router = APIRouter(prefix="/v1/admin", tags=["admin"])

may_read_audit = require(Role.ADMIN, Role.SUPPORT)
may_manage_limits = require(Role.ADMIN)


@router.get("/audit-logs", response_model=AuditLogPage)
async def list_audit_logs(
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None),
    actor: Actor = Depends(may_read_audit),
) -> AuditLogPage:
    return AuditLogPage.model_validate(await audit.list_page(limit, cursor))


@router.get("/audit-logs/verify", response_model=AuditVerifyOut)
async def verify_audit_logs(
    actor: Actor = Depends(may_read_audit),
) -> AuditVerifyOut:
    return AuditVerifyOut.model_validate(await audit.verify())


@router.get("/rate-limits", response_model=RateLimitsOut)
async def get_rate_limits(actor: Actor = Depends(may_manage_limits)) -> RateLimitsOut:
    policies = await ratelimit_policy.effective_policies()
    login = ratelimit_policy.route_override(ratelimit_policy.LOGIN_ROUTE)
    overrides = {ratelimit_policy.LOGIN_ROUTE: PolicyOut.model_validate(login)} if login else {}
    return RateLimitsOut(
        policies={role: PolicyOut.model_validate(policy) for role, policy in policies.items()},
        route_overrides=overrides,
        buckets=[BucketOut(**bucket) for bucket in await ratelimit_policy.live_buckets()],
    )


@router.put("/rate-limits/{role}", response_model=PolicyOut)
async def put_rate_limit(
    role: Literal["customer", "support", "admin", "anonymous"],
    body: PolicyUpdate,
    actor: Actor = Depends(may_manage_limits),
) -> PolicyOut:
    policy = await ratelimit_policy.set_policy(
        actor_id=actor.user_id,
        role=role,
        limit=body.limit,
        window_s=body.window_s,
        algo=body.algo or ratelimit_policy.default_policy(role).algo,
        request_id=request_id_var.get(),
    )
    return PolicyOut.model_validate(policy)
