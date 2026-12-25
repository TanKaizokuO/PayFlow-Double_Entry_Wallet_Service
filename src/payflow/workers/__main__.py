"""``python -m payflow.workers``: one asyncio task per loop.

SIGTERM or SIGINT stops the loops after their current batch. A loop still running after
``PAYFLOW_WORKER_SHUTDOWN_TIMEOUT_S`` is cancelled and the process exits with status 1.
"""

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from prometheus_client import start_http_server

from payflow.core.config import Settings, get_settings
from payflow.core.db import dispose_engine
from payflow.core.logging import configure_logging, get_logger
from payflow.core.metrics import REGISTRY
from payflow.core.redis import close_redis
from payflow.workers import outbox, reconcile, rl_flush, sweeper

METRICS_PORT = 9101

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Loop:
    name: str
    interval_s: float
    run_once: Callable[[], Awaitable[object]]
    run_on_start: bool = True


def build_loops(settings: Settings) -> list[Loop]:
    return [
        Loop("outbox", settings.worker_outbox_interval_s, outbox.run_once),
        Loop(
            "reconcile",
            settings.worker_reconcile_interval_s,
            reconcile.run_once,
            run_on_start=settings.worker_reconcile_on_start,
        ),
        Loop("sweeper", settings.worker_sweep_interval_s, sweeper.run_once),
        Loop("rl_flush", settings.worker_rl_flush_interval_s, rl_flush.run_once),
    ]


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    """Sleep until the interval passes or a stop is requested."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def run_loop(loop: Loop, stop: asyncio.Event) -> None:
    if not loop.run_on_start:
        await _wait(stop, loop.interval_s)
    while not stop.is_set():
        try:
            await loop.run_once()
        except Exception:  # one failed pass must not end the worker
            logger.exception("worker_loop_failed", loop=loop.name)
        await _wait(stop, loop.interval_s)


async def run_worker(loops: list[Loop], stop: asyncio.Event, shutdown_timeout_s: float) -> bool:
    """Run until ``stop`` is set. True if every loop finished within the timeout."""
    tasks = [asyncio.create_task(run_loop(loop, stop), name=loop.name) for loop in loops]
    await stop.wait()
    _, pending = await asyncio.wait(tasks, timeout=shutdown_timeout_s)
    for task in pending:
        logger.error("worker_shutdown_timeout", loop=task.get_name())
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    return not pending


async def serve(metrics_port: int) -> int:
    settings = get_settings()
    stop = asyncio.Event()
    event_loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        event_loop.add_signal_handler(signum, stop.set)

    start_http_server(metrics_port, registry=REGISTRY)
    logger.info("worker_started", metrics_port=metrics_port)
    try:
        clean = await run_worker(build_loops(settings), stop, settings.worker_shutdown_timeout_s)
    finally:
        await dispose_engine()
        await close_redis()
    logger.info("worker_stopped", clean=clean)
    return 0 if clean else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m payflow.workers")
    parser.add_argument("--metrics-port", type=int, default=METRICS_PORT)
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    sys.exit(asyncio.run(serve(args.metrics_port)))


if __name__ == "__main__":
    main()
