"""Prometheus metrics (spec 4.1). Every metric lives in one custom registry."""

from collections.abc import Iterator

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

REGISTRY = CollectorRegistry()


class _UndescribedGauge(Collector):
    """A label-less gauge registered without name reservation.

    prometheus_client reserves ``x`` for a counter named ``x_total``, so the gauge
    ``rate_limit_degraded`` cannot be a normal ``Gauge`` next to the counter
    ``rate_limit_degraded_total``. A collector without ``describe`` avoids the clash;
    the exposed sample names stay distinct.
    """

    def __init__(self, name: str, documentation: str, registry: CollectorRegistry) -> None:
        self._name = name
        self._documentation = documentation
        self._value = 0.0
        registry.register(self)

    def set(self, value: float) -> None:
        self._value = float(value)

    def collect(self) -> Iterator[GaugeMetricFamily]:
        yield GaugeMetricFamily(self._name, self._documentation, value=self._value)


http_requests_total = Counter(
    "http_requests_total", "HTTP requests.", ["route", "method", "status"], registry=REGISTRY
)
http_request_duration_seconds = Histogram(
    "http_request_duration_seconds", "HTTP request latency.", ["route"], registry=REGISTRY
)
http_errors_total = Counter(
    "http_errors_total", "HTTP error responses.", ["route", "code"], registry=REGISTRY
)
transfers_total = Counter(
    "transfers_total", "Money transfers by outcome.", ["status"], registry=REGISTRY
)
ledger_drift_minor = Gauge(
    "ledger_drift_minor", "Sum of absolute drift at last reconciliation.", registry=REGISTRY
)
idempotency_replays_total = Counter(
    "idempotency_replays_total", "Stored responses replayed.", registry=REGISTRY
)
rate_limit_rejections_total = Counter(
    "rate_limit_rejections_total",
    "Requests rejected by the rate limiter.",
    ["route", "role"],
    registry=REGISTRY,
)
outbox_pending_events = Gauge(
    "outbox_pending_events", "Outbox events not yet sent.", registry=REGISTRY
)
db_lock_retries_total = Counter(
    "db_lock_retries_total", "Transactions retried after a lock conflict.", registry=REGISTRY
)
rate_limit_degraded_total = Counter(
    "rate_limit_degraded_total", "Requests handled while Redis was failing.", registry=REGISTRY
)
rate_limit_degraded = _UndescribedGauge(
    "rate_limit_degraded", "1 while the rate limiter cannot reach Redis.", REGISTRY
)
outbox_published_total = Counter(
    "outbox_published_total", "Outbox events published.", registry=REGISTRY
)
idempotency_sweeps_total = Counter(
    "idempotency_sweeps_total", "Stale idempotency keys swept.", registry=REGISTRY
)
audit_verify_breaks = Gauge(
    "audit_verify_breaks", "Breaks found by the last audit verification.", registry=REGISTRY
)


def observe_request(
    route: str, method: str, status: int, duration_s: float, code: str | None = None
) -> None:
    """Record RED metrics for one request. ``code`` is the error code, if any."""
    http_requests_total.labels(route=route, method=method, status=str(status)).inc()
    http_request_duration_seconds.labels(route=route).observe(duration_s)
    if status >= 400:
        http_errors_total.labels(route=route, code=code or str(status)).inc()


def render() -> tuple[bytes, str]:
    """Return the exposition body and its content type."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def reset() -> None:
    """Zero every metric (tests only)."""
    for labelled in (
        http_requests_total,
        http_request_duration_seconds,
        http_errors_total,
        transfers_total,
        rate_limit_rejections_total,
    ):
        labelled.clear()
    for counter in (
        idempotency_replays_total,
        db_lock_retries_total,
        rate_limit_degraded_total,
        outbox_published_total,
        idempotency_sweeps_total,
    ):
        counter.reset()
    for gauge in (ledger_drift_minor, outbox_pending_events, audit_verify_breaks):
        gauge.set(0)
    rate_limit_degraded.set(0)
