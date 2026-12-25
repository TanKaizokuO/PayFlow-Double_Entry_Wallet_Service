"""Ledger reconciliation on demand."""

from fastapi import APIRouter, Depends

from payflow.core.authz import Role, require
from payflow.core.deps import Actor
from payflow.schemas.admin import ReconcileOut
from payflow.services import reconciliation

router = APIRouter(prefix="/v1/admin", tags=["admin"])

may_reconcile = require(Role.ADMIN)


@router.post("/reconcile")
async def reconcile(actor: Actor = Depends(may_reconcile)) -> ReconcileOut:
    """Always 200: a broken invariant is a finding, so read `ok` in the body."""
    report = await reconciliation.run_as(actor)
    return ReconcileOut.model_validate(report.as_dict())
