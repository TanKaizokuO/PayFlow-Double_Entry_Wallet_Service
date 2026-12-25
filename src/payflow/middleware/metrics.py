"""RED metrics, labelled by route template so label cardinality stays bounded."""

import json
import time
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from payflow.core import metrics

UNMATCHED = "<unmatched>"


def _flatten(routes: Sequence[Any]) -> Iterable[Any] | Iterator[Any]:
    """Return leaf routes. Recent FastAPI keeps included routers nested."""
    try:
        from fastapi.routing import iter_route_contexts
    except ImportError:
        return routes
    return iter_route_contexts(routes)


def route_template(scope: Scope) -> str:
    """Return the matching route's path template, or ``<unmatched>``."""
    app = scope.get("app")
    partial: str | None = None
    for route in _flatten(getattr(app, "routes", [])):
        match, _ = route.matches(scope)
        if match == Match.NONE:
            continue
        path: str | None = getattr(route, "path", None)
        if path is None:
            continue
        if match == Match.FULL:
            return path
        partial = partial or path
    return partial or UNMATCHED


def _error_code(body: bytes) -> str | None:
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    code = payload.get("code") if isinstance(payload, dict) else None
    return code if isinstance(code, str) else None


class MetricsMiddleware:
    """Pure ASGI middleware recording count, latency and error code per request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        route = route_template(scope)
        method = scope["method"]
        started = time.perf_counter()
        status = 500
        error_body = bytearray()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and status >= 400:
                error_body.extend(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            metrics.observe_request(
                route, method, 500, time.perf_counter() - started, "INTERNAL_ERROR"
            )
            raise
        code = _error_code(bytes(error_body)) if status >= 400 else None
        metrics.observe_request(route, method, status, time.perf_counter() - started, code)
