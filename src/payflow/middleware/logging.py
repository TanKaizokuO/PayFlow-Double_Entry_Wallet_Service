"""One JSON line per request. Logs the route template, never the raw path or a body."""

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from payflow.core.context import request_id_var, user_id_var
from payflow.core.logging import get_logger
from payflow.middleware.metrics import route_template

logger = get_logger("payflow.request")


class LoggingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status = 500

        async def capture_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture_status)
        finally:
            logger.info(
                "request",
                request_id=request_id_var.get(),
                user_id=user_id_var.get(),
                route=route_template(scope),
                method=scope["method"],
                status=status,
                latency_ms=round((time.perf_counter() - start) * 1000, 2),
            )
