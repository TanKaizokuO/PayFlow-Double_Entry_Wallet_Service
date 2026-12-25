"""Compare the three limiter algorithms against dev Redis and write the report.

Usage: ``uv run python scripts/bench_ratelimit.py [--keys 1000] [--window-s 60] [--windows 3]``

1. Burst: every key gets exactly ``limit`` requests. Latency and memory per key are measured.
2. Accuracy: one key per algorithm gets bursty traffic over several windows. The reference is
   an exact sliding log kept in this process over the same arrivals.
"""

import argparse
import asyncio
import random
import statistics
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from redis.asyncio import Redis

from payflow.core.config import get_settings
from payflow.ratelimit.limiter import ALGORITHMS, Limiter, build_key

LIMIT = 100
CONCURRENCY = 50
SEED = 1234
NAMES = {"tb": "token bucket", "swl": "sliding log", "swc": "sliding counter"}
OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "proof" / "ratelimit-bench.md"


@dataclass
class Result:
    p50_ms: float = 0.0
    p99_ms: float = 0.0
    bytes_per_key: float = 0.0
    burst_allowed: int = 0
    steady_allowed: int = 0
    steady_exact: int = 0
    disagreements: int = 0
    requests: int = 0

    @property
    def error_pct(self) -> float:
        if not self.steady_exact:
            return 0.0
        return 100 * (self.steady_allowed - self.steady_exact) / self.steady_exact


class ExactLog:
    """The reference: at most ``limit`` accepted requests in any window."""

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self.accepted: deque[float] = deque()

    def allow(self, now: float) -> bool:
        while self.accepted and self.accepted[0] <= now - self.window_s:
            self.accepted.popleft()
        if len(self.accepted) >= self.limit:
            return False
        self.accepted.append(now)
        return True


async def burst(redis: Redis, algo: str, keys: int, window_ms: int, run: str) -> Result:
    limiter = Limiter(redis, timeout_s=10)
    names = [build_key(algo, f"bench-{run}", str(i), "burst") for i in range(keys)]
    gate = asyncio.Semaphore(CONCURRENCY)
    latencies: list[float] = []
    result = Result()

    async def one(key: str) -> None:
        async with gate:
            started = time.perf_counter()
            decision = await limiter.acquire(key, LIMIT, window_ms, algo=algo)
            latencies.append((time.perf_counter() - started) * 1000)
            result.burst_allowed += decision.allowed

    for _ in range(LIMIT):
        await asyncio.gather(*(one(key) for key in names))

    sizes = [await redis.memory_usage(key) for key in names]
    result.bytes_per_key = statistics.fmean(size for size in sizes if size)
    cuts = statistics.quantiles(latencies, n=100)
    result.p50_ms, result.p99_ms = cuts[49], cuts[98]
    await redis.delete(*names)
    return result


async def accuracy(
    redis: Redis, results: dict[str, Result], window_s: int, windows: int, run: str
) -> None:
    """Offer all algorithms the same bursty arrivals, about 1.5 times the limit."""
    limiter = Limiter(redis, timeout_s=10)
    rng = random.Random(SEED)
    keys = {algo: build_key(algo, f"bench-{run}", "steady", "steady") for algo in ALGORITHMS}
    exact = {algo: ExactLog(LIMIT, window_s) for algo in ALGORITHMS}
    deadline = time.monotonic() + window_s * windows
    burst_size = 10
    mean_gap_s = window_s / (1.5 * LIMIT / burst_size)

    while time.monotonic() < deadline:
        for _ in range(burst_size):
            for algo, key in keys.items():
                reference = exact[algo].allow(time.monotonic())
                decision = await limiter.acquire(key, LIMIT, window_s * 1000, algo=algo)
                result = results[algo]
                result.requests += 1
                result.steady_allowed += decision.allowed
                result.steady_exact += reference
                result.disagreements += decision.allowed != reference
        await asyncio.sleep(rng.expovariate(1 / mean_gap_s))
    await redis.delete(*keys.values())


def report(results: dict[str, Result], keys: int, window_s: int, windows: int) -> str:
    lines = [
        "# Rate limiter benchmark",
        "",
        f"Limit {LIMIT} per {window_s} s. Burst phase: {keys} keys, {LIMIT} requests each, "
        f"{CONCURRENCY} concurrent. Accuracy phase: {windows} windows, seed {SEED}.",
        "Latency is measured by the client, so it includes the round trip and event loop queueing.",
        "",
        "| Algorithm | p50 ms | p99 ms | bytes/key | burst allowed (exact "
        f"{keys * LIMIT}) | steady allowed | exact log | error % | decisions that differ |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for algo, r in results.items():
        lines.append(
            f"| {NAMES[algo]} | {r.p50_ms:.2f} | {r.p99_ms:.2f} | {r.bytes_per_key:.0f} "
            f"| {r.burst_allowed} | {r.steady_allowed} | {r.steady_exact} "
            f"| {r.error_pct:+.1f} | {r.disagreements}/{r.requests} |"
        )
    lines += [
        "",
        "The token bucket refills while the burst runs, so it may allow more than the burst total.",
        "It also allows a full burst plus the refill within one window, unlike a sliding log.",
        "",
    ]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keys", type=int, default=1000)
    parser.add_argument("--window-s", type=int, default=60)
    parser.add_argument("--windows", type=int, default=3)
    args = parser.parse_args()

    redis = Redis.from_url(get_settings().redis_url, decode_responses=True)
    run = uuid.uuid4().hex[:8]
    try:
        results = {}
        for algo in ALGORITHMS:
            results[algo] = await burst(redis, algo, args.keys, args.window_s * 1000, run)
        await accuracy(redis, results, args.window_s, args.windows, run)
    finally:
        await redis.aclose()

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(report(results, args.keys, args.window_s, args.windows))
    print(OUTPUT)


if __name__ == "__main__":
    asyncio.run(main())
