"""Prometheus metrics, on their own registry (served on LOOM_GATEWAY_METRICS_PORT, 9100,
never on the public port)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Collection, Iterator

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

_FAST = (0.0005, 0.001, 0.002, 0.003, 0.005, 0.0075, 0.01, 0.025, 0.05, 0.1, 0.25)
_SLOW = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120, 300, 600)
_RATE = (1, 5, 10, 20, 40, 60, 80, 100, 150, 200, 400, 1000)
# Gateway-to-pod network times: fine from 5 to 100 ms (the RunPod regions), 2 s for a
# slow TLS handshake on a busy pod.
_NET = (
    *(0.0005, 0.001, 0.002, 0.005, 0.01, 0.015, 0.02, 0.03, 0.04, 0.05, 0.065, 0.08, 0.1),
    *(0.15, 0.25, 0.5, 1, 2),
)
# Per-request upstream phases: fine around RunPod round trips (5-100 ms), then up to the
# request timeout (a stream's first token can wait for a busy engine).
_UPSTREAM = (
    *(0.0005, 0.001, 0.002, 0.005, 0.01, 0.015, 0.02, 0.025, 0.03, 0.035, 0.04, 0.05),
    *(0.065, 0.08, 0.1, 0.125, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1, 2, 4, 8, 15),
    *(30, 60, 120, 300, 600),
)


class _ClientCertExpiry(Collector):
    """`loom_gateway_client_cert_expiry_seconds` (alarm G3): seconds until the client
    certificate in use expires, read at each scrape. The family (HELP/TYPE) is always
    exported, so the owning service's exports name it (A9), but it has no sample while
    none is configured or loaded (dev without mTLS), so it never reads as an expired
    certificate."""

    def __init__(self) -> None:
        self.read: Callable[[], float | None] | None = None

    def describe(self) -> Iterator[GaugeMetricFamily]:
        # Registration records the family's name (no sample), so the registry maps this
        # collector to it.
        yield self._family()

    @staticmethod
    def _family() -> GaugeMetricFamily:
        return GaugeMetricFamily(
            "loom_gateway_client_cert_expiry_seconds",
            "Seconds until the gateway's client certificate (the one in use) expires",
        )

    def collect(self) -> Iterator[GaugeMetricFamily]:
        value = None
        if self.read is not None:
            try:
                value = self.read()
            except Exception:
                value = None
        family = self._family()
        if value is not None:
            family.add_metric([], value)
        yield family


class GatewayMetrics:
    def __init__(self) -> None:
        r = self.registry = CollectorRegistry()
        self._cert_expiry = _ClientCertExpiry()
        r.register(self._cert_expiry)
        self.requests = Counter(
            "loom_gateway_requests",
            "Requests by endpoint, model and HTTP status",
            ["endpoint", "model", "status"],
            registry=r,
        )
        self.errors = Counter(
            "loom_gateway_errors", "API errors returned, by error code", ["code"], registry=r
        )
        self.inflight = Gauge(
            "loom_gateway_inflight_requests",
            "Admitted requests not yet settled",
            ["model"],
            registry=r,
        )
        self.duration = Histogram(
            "loom_gateway_request_duration_seconds",
            "Request duration, receipt to settle",
            ["endpoint", "model"],
            buckets=_SLOW,
            registry=r,
        )
        self.ttft = Histogram(
            "loom_gateway_ttft_seconds",
            "Receipt to the first streamed token sent",
            ["model"],
            buckets=_SLOW,
            registry=r,
        )
        self.tokens_per_s = Histogram(
            "loom_gateway_stream_tokens_per_second",
            "Completion tokens per second after the first token, per stream",
            ["model"],
            buckets=_RATE,
            registry=r,
        )
        self.overhead = Histogram(
            "loom_gateway_overhead_seconds",
            "Time the gateway adds: pre_dispatch = receipt to upstream request sent "
            "(auth, validation, pool, reserve); settle = the settle call",
            ["phase"],
            buckets=_FAST,
            registry=r,
        )
        self.tokens = Counter(
            "loom_gateway_tokens",
            "Engine-reported tokens billed",
            ["model", "kind"],
            registry=r,
        )
        self.cost = Counter(
            "loom_gateway_cost_micros", "Micro-dollars billed", ["model"], registry=r
        )
        self.aborts = Counter(
            "loom_gateway_stream_aborts",
            "Streams that ended early",
            ["model", "reason"],
            registry=r,
        )
        self.unforwarded = Counter(
            "loom_gateway_unforwarded_completion_tokens",
            "Completion tokens received from the engine and billed but never sent to the "
            "client (a stream that ended early behind a slow or departed client)",
            ["model"],
            registry=r,
        )
        self.stream_backlog = Gauge(
            "loom_gateway_stream_backlog_bytes",
            "Bytes received from engines and not yet sent to clients, over all open streams",
            registry=r,
        )
        self.upstream_failures = Counter(
            "loom_gateway_upstream_failures",
            "Failed upstream attempts before the first byte",
            ["model", "replica"],
            registry=r,
        )
        self.upstream_rtt = Histogram(
            "loom_gateway_upstream_rtt_seconds",
            "Gateway-to-pod network round trip: the kernel's minimum TCP RTT (Linux "
            "TCP_INFO min_rtt) of the upstream connection that carried the request; no "
            "gateway or pod processing time. Not part of loom_gateway_overhead_seconds.",
            ["model", "replica"],
            buckets=_NET,
            registry=r,
        )
        self.upstream_connect = Histogram(
            "loom_gateway_upstream_connect_seconds",
            "New upstream connections only: tcp = TCP connect (one round trip; plus DNS "
            "when the replica host is a name), tls = TLS 1.3 handshake (one round trip "
            "plus handshake crypto on both ends)",
            ["model", "replica", "phase"],
            buckets=_NET,
            registry=r,
        )
        self.upstream_new_connections = Counter(
            "loom_gateway_upstream_new_connections",
            "New upstream TCP connections, by model (not labelled by replica, so it survives "
            "pool changes): the `tcp` count of loom_gateway_upstream_connect_seconds",
            ["model"],
            registry=r,
        )
        self.upstream_phase = Histogram(
            "loom_gateway_upstream_phase_seconds",
            "Per-request upstream times, of the attempt whose response was used: wait = "
            "sent to the HTTP client until written on a connection (pool wait, plus TCP "
            "and TLS of a new connection); headers, first_byte, first_token = from written "
            "to the response headers, the first body bytes, a stream's first event with "
            "content. For dashboards: gated figures come from the request log's raw fields",
            ["model", "stream", "phase"],
            buckets=_UPSTREAM,
            registry=r,
        )
        self.upstream_drains = Counter(
            "loom_gateway_upstream_drains",
            "Streams whose upstream body was read to its end after the engine's [DONE], by "
            "result: complete (connection back in the pool), timeout, overflow, error, "
            "cancelled (gateway stop); all but complete close the connection",
            ["model", "result"],
            registry=r,
        )
        self.upstream_retries = Counter(
            "loom_gateway_upstream_retries", "Retries on another replica", ["model"], registry=r
        )
        self.reservation_excess = Counter(
            "loom_gateway_reservation_excess",
            "Requests whose cost exceeded their reservation (alert: contracts §6)",
            ["model"],
            registry=r,
        )
        self.usage_missing = Counter(
            "loom_gateway_usage_missing",
            "Requests settled without engine usage (billed only what was reported)",
            ["model"],
            registry=r,
        )
        self.usage_estimated = Counter(
            "loom_gateway_usage_estimated",
            "Non-streaming requests cut at the timeout and billed an estimate",
            ["model"],
            registry=r,
        )
        self.reserve_release_skipped = Counter(
            "loom_gateway_reserve_release_skipped",
            "Background releases of a failed reserve not started: the command was never "
            "sent (unsent) or 1,000 releases already run (cap)",
            ["reason"],
            registry=r,
        )
        self.settle_failures = Counter(
            "loom_gateway_settle_failures",
            "Settles neither accepted by Redis nor written to the spool (usage lost: alert)",
            registry=r,
        )
        self.settle_spooled = Counter(
            "loom_gateway_settle_spooled",
            "Settles Redis refused, written to the local spool for replay",
            registry=r,
        )
        self.settle_replayed = Counter(
            "loom_gateway_settle_replayed",
            "Spooled settles replayed, by result (settled | duplicate | already_billed | corrupt)",
            ["result"],
            registry=r,
        )
        self.settle_spool_depth = Gauge(
            "loom_gateway_settle_spool_depth",
            "Settles waiting in the spool for Redis (alert when above 0 for minutes)",
            registry=r,
        )
        self.max_tokens_fitted = Counter(
            "loom_gateway_max_tokens_fitted",
            "Chat requests without max_tokens resent with it fitted to a long prompt",
            ["model"],
            registry=r,
        )
        self.wakes = Counter(
            "loom_gateway_pool_wakes",
            "Wake requests published for cold or unavailable models",
            ["model"],
            registry=r,
        )
        self.model_unavailable = Counter(
            "loom_gateway_model_unavailable",
            "503 model_unavailable answers, by pool state and the pool's reason (none when "
            "the pool gives none)",
            ["model", "state", "reason"],
            registry=r,
        )

    def forget_replicas(self, model: str, keep: Collection[str]) -> None:
        """Remove the RTT and connect series of `model`'s replicas not in `keep`. Pod
        ids change at every wake (contracts §10), so without this /metrics would hold
        one set of histograms per pod ever served. The router calls it when a model's
        pool changes."""
        for metric, names in (
            (self.upstream_rtt, ("model", "replica")),
            (self.upstream_connect, ("model", "replica", "phase")),
        ):
            stale = {
                tuple(s.labels[n] for n in names)
                for family in metric.collect()
                for s in family.samples
                if s.labels.get("model") == model and s.labels.get("replica") not in keep
            }
            for values in stale:
                with contextlib.suppress(KeyError):  # removed already: nothing to do
                    metric.remove(*values)

    def set_client_cert_expiry(self, read: Callable[[], float | None]) -> None:
        """Export the client certificate's time left, as `read` reports it per scrape."""
        self._cert_expiry.read = read

    def render(self) -> bytes:
        return generate_latest(self.registry)
