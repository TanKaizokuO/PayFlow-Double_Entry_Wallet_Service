"""Application factory: `uvicorn payflow.main:create_app --factory`."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from payflow.core.config import get_settings
from payflow.core.db import dispose_engine
from payflow.core.errors import register_exception_handlers
from payflow.core.logging import configure_logging, get_logger
from payflow.core.redis import close_redis
from payflow.middleware.logging import LoggingMiddleware
from payflow.middleware.metrics import MetricsMiddleware
from payflow.middleware.ratelimit import RateLimitMiddleware
from payflow.middleware.request_context import RequestContextMiddleware
from payflow.routers import admin, admin_ops, auth, health, transactions, wallets

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("startup", env=get_settings().env)
    try:
        yield
    finally:
        # Uvicorn has drained in-flight requests by now (--timeout-graceful-shutdown).
        await dispose_engine()
        await close_redis()
        logger.info("shutdown_complete")


def create_app() -> FastAPI:
    settings = get_settings()  # fails here, at boot, on malformed configuration
    configure_logging(settings.log_level, settings.log_json)
    app = FastAPI(title="PayFlow", version="0.1.0", lifespan=lifespan)
    register_exception_handlers(app)

    # add_middleware wraps outwards: the last one added runs first.
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(LoggingMiddleware)
    app.add_middleware(RequestContextMiddleware)

    for module in (auth, wallets, transactions, admin, admin_ops, health):
        app.include_router(module.router)
    return app
