"""Shared by the mutating routes: run the work once per key and render the stored answer."""

from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from payflow.core.deps import Actor
from payflow.core.errors import PROBLEM_MEDIA_TYPE
from payflow.services.idempotency import IdemContext, StoredResponse, run_idempotent


async def respond(
    request: Request,
    actor: Actor,
    key: str,
    route_template: str,
    body: BaseModel,
    work: Callable[[IdemContext], Awaitable[StoredResponse]],
) -> JSONResponse:
    stored = await run_idempotent(
        user_id=actor.user_id,
        key=key,
        method=request.method,
        route_template=route_template,
        body=body.model_dump(mode="json"),
        instance=request.url.path,
        work=work,
    )
    return JSONResponse(
        stored.body,
        status_code=stored.status_code,
        headers={"Idempotent-Replay": "true"} if stored.replayed else None,
        media_type=PROBLEM_MEDIA_TYPE if stored.status_code >= 400 else None,
    )
