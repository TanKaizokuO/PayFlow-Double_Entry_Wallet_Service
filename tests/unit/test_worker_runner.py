"""Graceful shutdown of the worker runner, with fake loops."""

import asyncio

import pytest

from payflow.workers.__main__ import Loop, run_worker


@pytest.mark.asyncio
async def test_stop_lets_the_current_batch_finish() -> None:
    stop = asyncio.Event()
    finished: list[int] = []

    async def batch() -> None:
        stop.set()  # the stop request arrives in the middle of the batch
        await asyncio.sleep(0.05)
        finished.append(1)

    assert await run_worker([Loop("slow", 60, batch)], stop, 5) is True
    assert finished == [1]


@pytest.mark.asyncio
async def test_stuck_loop_is_cancelled_after_the_timeout() -> None:
    stop = asyncio.Event()

    async def stuck() -> None:
        stop.set()
        await asyncio.sleep(60)

    assert await run_worker([Loop("stuck", 60, stuck)], stop, 0.05) is False


@pytest.mark.asyncio
async def test_a_failing_pass_does_not_end_the_loop() -> None:
    stop = asyncio.Event()
    calls: list[int] = []

    async def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        stop.set()

    assert await run_worker([Loop("flaky", 0.01, flaky)], stop, 5) is True
    assert len(calls) == 2
