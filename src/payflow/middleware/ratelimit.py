"""Rate limiting by route template and caller. No database access on this path."""

import math
import time
from dataclasses import dataclass

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from payflow.core import metrics
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode, problem_response
from payflow.core.logging import get_logger
from payflow.core.redis import get_redis
from payflow.core.security import decode_token
from payflow.middleware.metrics import route_template
from payflow.ratelimit.limiter import Decision, Limiter, LimiterUnavailable, build_key
from payflow.services import ratelimit_policy

EXEMPT_PATHS = frozenset({"/health", "/ready", "/metrics"})
WARNING_INTERVAL_S = 10.0

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Caller:
    role: str
    user_id: str | None
    ip: str


def client_ip(scope: Scope, headers: Headers) -> str:
    """The peer address, or behind a trusted proxy the address that proxy appended."""
    if get_settings().trust_proxy:
        # The rightmost entry was added by our proxy; entries to its left are client-controlled.
        forwarded = headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if forwarded:
            return forwarded
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def identify(scope: Scope) -> Caller:
    """Role and user id from a valid access token. Anything else is anonymous, by IP."""
    headers = Headers(scope=scope)
    ip = client_ip(scope, headers)
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            claims = decode_token(token.strip())
        except AppError:
            pass  # authentication rejects it later; here it only selects the policy
        else:
            return Caller(role=str(claims["role"]), user_id=str(claims["sub"]), ip=ip)
    return Caller(role=ratelimit_policy.ANONYMOUS, user_id=None, ip=ip)


def limit_headers(decision: Decision) -> dict[str, str]:
    reset_at = math.ceil(utcnow().timestamp() + decision.reset_ms / 1000)
    return {
        "X-RateLimit-Limit": str(decision.limit),
        "X-RateLimit-Remaining": str(decision.remaining),
        "X-RateLimit-Reset": str(reset_at),
    }


class RateLimitMiddleware:
    """Pure ASGI. ``PAYFLOW_RATE_LIMIT_FAIL_MODE`` decides what happens without Redis."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._limiter: Limiter | None = None
        self._last_warning = -math.inf

    def _current_limiter(self) -> Limiter:
        redis = get_redis()
        if self._limiter is None or self._limiter.redis is not redis:
            self._limiter = Limiter(redis)
        return self._limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        route = route_template(scope)
        route_key = f"{scope['method']}:{route}"
        caller = identify(scope)
        limiter = self._current_limiter()

        try:
            decision = await self._decide(limiter, caller, route_key)
        except LimiterUnavailable as exc:
            self._degraded(str(exc))
            if get_settings().rate_limit_fail_mode == "closed":
                error = AppError(
                    ErrorCode.RATE_LIMITER_UNAVAILABLE, "The rate limit store is unavailable."
                )
                await problem_response(error, scope["path"])(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return

        metrics.rate_limit_degraded.set(0)
        allowed = decision is None or decision.allowed
        try:
            await limiter.record_outcome(route_key, caller.role, allowed)
        except LimiterUnavailable as exc:
            self._degraded(str(exc))  # the decision stands; only the report loses a count

        if decision is None:  # unlimited
            await self.app(scope, receive, send)
            return
        headers = limit_headers(decision)
        if not decision.allowed:
            metrics.rate_limit_rejections_total.labels(route=route, role=caller.role).inc()
            headers["Retry-After"] = str(max(1, math.ceil(decision.retry_after_ms / 1000)))
            error = AppError(ErrorCode.RATE_LIMITED, "Too many requests.", headers=headers)
            await problem_response(error, scope["path"])(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                for name, value in headers.items():
                    response_headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)

    async def _decide(self, limiter: Limiter, caller: Caller, route_key: str) -> Decision | None:
        policy = await ratelimit_policy.effective_policy(limiter, caller.role, route_key)
        if policy.limit is None:
            return None
        per_ip = caller.user_id is None or ratelimit_policy.route_override(route_key) is not None
        scope_name, identifier = ("ip", caller.ip) if per_ip else ("user", str(caller.user_id))
        key = build_key(policy.algo, scope_name, identifier, route_key)
        return await limiter.acquire(key, policy.limit, policy.window_s * 1000, algo=policy.algo)

    def _degraded(self, error: str) -> None:
        metrics.rate_limit_degraded_total.inc()
        metrics.rate_limit_degraded.set(1)
        now = time.monotonic()
        if now - self._last_warning >= WARNING_INTERVAL_S:
            self._last_warning = now
            logger.warning(
                "rate_limit_degraded", error=error, fail_mode=get_settings().rate_limit_fail_mode
            )
