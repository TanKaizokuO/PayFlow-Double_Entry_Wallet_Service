"""Pure helpers of the limiter, the outbox and the metrics registry."""

from datetime import timedelta

import pytest

from payflow.core import metrics
from payflow.ratelimit.limiter import ALGORITHMS, build_key, load_script, ttl_ms
from payflow.services.outbox import backoff


def test_key_layout() -> None:
    key = build_key("tb", "user", "42", "POST:/v1/transactions/transfer")
    assert key == "rl:tb:user:42:POST:/v1/transactions/transfer"


@pytest.mark.parametrize(("algo", "expected"), [("tb", 66_000), ("swl", 66_000), ("swc", 132_000)])
def test_ttl_outlives_the_window(algo: str, expected: int) -> None:
    assert ttl_ms(algo, 60_000) == expected


@pytest.mark.parametrize("algo", ALGORITHMS)
def test_scripts_are_packaged_and_use_the_server_clock(algo: str) -> None:
    script = load_script(algo)
    assert "redis.call('TIME')" in script
    assert "PEXPIRE" in script


@pytest.mark.parametrize(
    ("attempts", "seconds"), [(1, 1), (2, 2), (4, 8), (10, 300), (10_000, 300)]
)
def test_backoff_doubles_and_is_capped(attempts: int, seconds: int) -> None:
    assert backoff(attempts) == timedelta(seconds=seconds)


def test_degraded_gauge_and_counter_are_both_exposed() -> None:
    metrics.reset()
    metrics.rate_limit_degraded.set(1)
    metrics.rate_limit_degraded_total.inc()
    assert metrics.REGISTRY.get_sample_value("rate_limit_degraded") == 1.0
    assert metrics.REGISTRY.get_sample_value("rate_limit_degraded_total") == 1.0
    body, content_type = metrics.render()
    assert b"rate_limit_degraded 1.0" in body
    assert b"rate_limit_degraded_total 1.0" in body
    assert content_type.startswith("text/plain")
    metrics.reset()


def test_observe_request_counts_errors_by_code() -> None:
    metrics.reset()
    metrics.observe_request("/v1/x", "GET", 200, 0.01)
    metrics.observe_request("/v1/x", "GET", 404, 0.01, "RESOURCE_NOT_FOUND")
    sample = metrics.REGISTRY.get_sample_value
    assert sample("http_requests_total", {"route": "/v1/x", "method": "GET", "status": "200"}) == 1
    assert sample("http_errors_total", {"route": "/v1/x", "code": "RESOURCE_NOT_FOUND"}) == 1
    assert sample("http_request_duration_seconds_count", {"route": "/v1/x"}) == 2
    metrics.reset()
