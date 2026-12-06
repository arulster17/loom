"""The gateway-to-pod RTT metric's parts, without a stack (plan §4 "Latency", §13 row M4).

`loom_gateway.upstream_timing`:
- `connect_trace(metrics, model, replica_id, clock)` is the httpcore `trace` extension of
  one upstream request. It observes `loom_gateway_upstream_connect_seconds` (phase `tcp`
  or `tls`) from each `.started` to its `.complete`, ignores everything else, and never
  raises into the request.
- `min_rtt_s(response)` reads the kernel's minimum TCP RTT (Linux `TCP_INFO` min_rtt) of
  the connection that carried a response: `extensions["network_stream"]`, then
  `get_extra_info("socket")`. None when there is nothing to read; it never raises.
- `GatewayMetrics.forget_replicas(model, keep)` drops both histograms' series of the
  model's replicas not in `keep` (the router calls it when a model's pool changes).
- With an `UpstreamTiming`, `connect_trace` also records the attempt's connects, their
  setup time and when httpcore began writing the request; `FirstByteStream` stamps the
  first body bytes (T12, T13; contracts §9 "Network timing").

No timing asserts: the clock is injected, and kernel RTTs are only checked to be in (0, 1) s.
"""

from __future__ import annotations

import socket
import ssl
import struct
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvloop
from gateway_testkit import SERVER_NAME, Certs, FakeEngine, mtls_server_config, serve
from prometheus_client import generate_latest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from loom_gateway.metrics import GatewayMetrics
from loom_gateway.upstream_timing import (
    FirstByteStream,
    UpstreamTiming,
    connect_trace,
    local_port,
    min_rtt_s,
)

MODEL = "m-rtt"
REPLICA = "e1"

linux_tcp_info = pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(socket, "TCP_INFO"),
    reason="TCP_INFO min_rtt is read only on Linux",
)


class Clock:
    """Returns the scripted times in order."""

    def __init__(self, *times: float) -> None:
        self.times = list(times)

    def __call__(self) -> float:
        return self.times.pop(0)


def connect_sample(m: GatewayMetrics, phase: str, suffix: str = "count") -> float | None:
    return m.registry.get_sample_value(
        f"loom_gateway_upstream_connect_seconds_{suffix}",
        {"model": MODEL, "replica": REPLICA, "phase": phase},
    )


def response_over(sock: Any) -> Any:
    """A response-like object whose connection's socket is `sock`."""
    stream = SimpleNamespace(get_extra_info=lambda name: sock if name == "socket" else None)
    return SimpleNamespace(extensions={"network_stream": stream})


# ------------------------------------------------------------------ connect_trace (T1, T2)


async def test_trace_times_tcp_and_tls_once_each() -> None:
    """T1: one new connection: one tcp sample (connect) and one tls sample (handshake),
    each the time from `.started` to its `.complete` on the injected clock."""
    m = GatewayMetrics()
    trace = connect_trace(m, MODEL, REPLICA, clock=Clock(1.000, 1.010, 1.010, 1.030))
    await trace("connection.connect_tcp.started", {"host": "127.0.0.1", "port": 1})
    await trace("connection.connect_tcp.complete", {"return_value": object()})
    await trace("connection.start_tls.started", {"server_hostname": SERVER_NAME})
    await trace("connection.start_tls.complete", {"return_value": object()})

    assert connect_sample(m, "tcp") == 1
    assert connect_sample(m, "tls") == 1
    assert connect_sample(m, "tcp", "sum") == pytest.approx(0.010)
    assert connect_sample(m, "tls", "sum") == pytest.approx(0.020)


async def test_trace_ignores_failures_unmatched_and_other_events() -> None:
    """T1: a `.failed` (counted by loom_gateway_upstream_failures instead), a `.complete`
    without its `.started`, and the HTTP/1.1 events record nothing."""
    m = GatewayMetrics()
    trace = connect_trace(m, MODEL, REPLICA, clock=Clock(*[float(i) for i in range(20)]))
    await trace("connection.start_tls.complete", {"return_value": object()})  # no start
    await trace("connection.connect_tcp.started", {})
    await trace("connection.connect_tcp.failed", {"exception": OSError("refused")})
    await trace("connection.start_tls.started", {})
    await trace("connection.start_tls.failed", {"exception": ssl.SSLError("bad")})
    for name in (
        "http11.send_request_headers.started",
        "http11.send_request_headers.complete",
        "http11.receive_response_body.started",
        "http11.receive_response_body.complete",
        "http2.send_connection_init.complete",
    ):
        await trace(name, {})

    assert connect_sample(m, "tcp") in (None, 0)
    assert connect_sample(m, "tls") in (None, 0)


async def test_trace_never_raises_into_the_request() -> None:
    """T2: the callback runs inside httpcore's request path, so a metrics error must not
    become a failed upstream request."""

    class Broken:
        def labels(self, *args: str) -> Broken:
            return self

        def observe(self, value: float) -> None:
            raise RuntimeError("metrics broken")

    m = SimpleNamespace(upstream_connect=Broken(), upstream_rtt=Broken())
    trace = connect_trace(m, MODEL, REPLICA, clock=Clock(1.0, 2.0, 3.0, 4.0))  # type: ignore[arg-type]
    await trace("connection.connect_tcp.started", {})
    await trace("connection.connect_tcp.complete", {})
    await trace("connection.start_tls.started", {})
    await trace("connection.start_tls.complete", {})


# ------------------------------------------------------------------ min_rtt_s (T3)


@pytest.fixture
def tcp_pair() -> Any:
    """A connected loopback TCP pair that has exchanged one byte each way."""
    server = socket.create_server(("127.0.0.1", 0))
    client = socket.create_connection(server.getsockname(), timeout=5)
    conn, _ = server.accept()
    conn.settimeout(5)
    client.sendall(b"x")
    assert conn.recv(1) == b"x"
    conn.sendall(b"y")
    assert client.recv(1) == b"y"
    try:
        yield client
    finally:
        for s in (client, conn, server):
            s.close()


@linux_tcp_info
def test_min_rtt_of_a_connected_socket(tcp_pair: socket.socket) -> None:
    """T3: a loopback connection's min_rtt is a few microseconds; only its range is checked."""
    rtt = min_rtt_s(response_over(tcp_pair))
    assert rtt is not None
    assert 0 < rtt < 1


@linux_tcp_info
def test_min_rtt_of_an_unconnected_socket_is_none() -> None:
    """T3: before any RTT sample the kernel reports min_rtt ~0U (0xFFFFFFFF): no value."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        assert min_rtt_s(response_over(s)) is None


def test_min_rtt_without_a_stream_or_socket_is_none() -> None:
    """T3: no `network_stream` extension, or a stream without a socket: no value."""
    assert min_rtt_s(SimpleNamespace(extensions={})) is None
    assert min_rtt_s(response_over(None)) is None


@linux_tcp_info
def test_min_rtt_without_tcp_info_is_none(
    tcp_pair: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: a platform without `socket.TCP_INFO` (macOS, Windows) reports nothing, never 0."""
    monkeypatch.delattr(socket, "TCP_INFO")
    assert min_rtt_s(response_over(tcp_pair)) is None


@pytest.mark.parametrize("platform", ["freebsd14", "darwin"])
def test_min_rtt_off_linux_is_none_even_with_tcp_info(
    platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: another POSIX platform may expose `socket.TCP_INFO` with its own struct
    (FreeBSD does). The Linux layout is read only on Linux, so off Linux: no value."""

    class LinuxLayout:
        def getsockopt(self, *args: Any) -> bytes:
            buf = bytearray(256)
            struct.pack_into("I", buf, 148, 1234)  # tcpi_min_rtt, µs
            return bytes(buf)

    monkeypatch.setattr(socket, "TCP_INFO", 11, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert min_rtt_s(response_over(LinuxLayout())) == pytest.approx(0.001234)
    monkeypatch.setattr(sys, "platform", platform)
    assert min_rtt_s(response_over(LinuxLayout())) is None


def test_min_rtt_when_getsockopt_fails_is_none() -> None:
    """T3: an OSError from getsockopt (a closed or non-TCP socket) reports nothing."""

    class Failing:
        def getsockopt(self, *args: Any) -> bytes:
            raise OSError(95, "Operation not supported")

    assert min_rtt_s(response_over(Failing())) is None


def test_min_rtt_of_a_short_tcp_info_is_none() -> None:
    """T3: a kernel whose struct tcp_info ends before min_rtt (offset 148) reports nothing."""

    class Short:
        def getsockopt(self, *args: Any) -> bytes:
            return b"\x01" * 100

    assert min_rtt_s(response_over(Short())) is None


# ------------------------------------------------------------------ uvloop, mTLS (T4)


async def _rtt_through_httpx_under_uvloop(certs: Certs) -> float | None:
    ctx = ssl.create_default_context(cafile=str(certs.ca))
    ctx.load_cert_chain(str(certs.client_cert), str(certs.client_key))
    async with (
        serve(FakeEngine().app(), **mtls_server_config(certs)) as port,
        httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as client,
    ):
        r = await client.get(
            f"https://127.0.0.1:{port}/v1/models", extensions={"sni_hostname": SERVER_NAME}
        )
        assert r.status_code == 200
        return min_rtt_s(r)


@linux_tcp_info
def test_min_rtt_through_httpx_over_mtls_under_uvloop(certs: Certs) -> None:
    """T4: production's path. The gateway runs under uvloop, where the socket anyio hands
    httpcore is uvloop's PseudoSocket, and upstream is TLS: the response's
    `network_stream` still yields a socket whose min_rtt reads."""
    rtt = uvloop.run(_rtt_through_httpx_under_uvloop(certs))
    assert rtt is not None
    assert 0 < rtt < 1


def _models_then_close() -> Starlette:
    """200 keep-alive to the first request; from the second on, 502 with `connection:
    close`, as the pod proxy answers a lost engine, a refusal or a 503
    (loom_podproxy.proxy `_send_simple`)."""
    calls = 0

    async def models(request: Request) -> Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return JSONResponse({"object": "list", "data": []})
        return JSONResponse(
            {"error": {"message": "engine lost"}}, status_code=502, headers={"connection": "close"}
        )

    return Starlette(routes=[Route("/v1/models", models, methods=["GET"])])


async def _rtt_after_the_server_closes(certs: Certs) -> tuple[float | None, float | None]:
    ctx = ssl.create_default_context(cafile=str(certs.ca))
    ctx.load_cert_chain(str(certs.client_cert), str(certs.client_key))
    async with (
        serve(_models_then_close(), **mtls_server_config(certs)) as port,
        httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as client,
    ):
        url = f"https://127.0.0.1:{port}/v1/models"
        ext = {"sni_hostname": SERVER_NAME}
        first = await client.get(url, extensions=ext)
        assert first.status_code == 200
        kept = min_rtt_s(first)  # uvloop caches the connection's PseudoSocket here
        second = await client.get(url, extensions=ext)  # same connection, then closed
        assert second.status_code == 502
        return kept, min_rtt_s(second)


@linux_tcp_info
def test_min_rtt_of_a_closed_connection_under_uvloop_is_none(certs: Certs) -> None:
    """T4b: once httpcore closed the connection (the server sent `connection: close`),
    uvloop's cached PseudoSocket has fd -1 and its getsockopt raises ValueError, not
    OSError. min_rtt_s reports nothing and never raises into `Proxy._send`."""
    kept, closed = uvloop.run(_rtt_after_the_server_closes(certs))
    assert kept is not None and 0 < kept < 1
    assert closed is None


def test_min_rtt_never_raises() -> None:
    """T3: any error reading the socket (here a ValueError, as uvloop raises for a closed
    connection) reports nothing."""

    class Closed:
        def getsockopt(self, *args: Any) -> bytes:
            raise ValueError("negative file descriptor")

    assert min_rtt_s(response_over(Closed())) is None


def test_local_port_of_a_connected_socket(tcp_pair: socket.socket) -> None:
    """The connection's local port (any platform): tells pooled connections apart in the
    request log (`upstream_local_port`)."""
    assert local_port(response_over(tcp_pair)) == tcp_pair.getsockname()[1]


def test_local_port_without_a_socket_or_on_error_is_none() -> None:
    """No stream, no socket, or a socket that raises (uvloop's closed PseudoSocket): no
    value, never an exception."""

    class Closed:
        def getsockname(self) -> Any:
            raise ValueError("negative file descriptor")

    assert local_port(SimpleNamespace(extensions={})) is None
    assert local_port(response_over(None)) is None
    assert local_port(response_over(Closed())) is None


# ------------------------------------------------------------------ series pruning (T9)


def _series(m: GatewayMetrics, model: str, replica: str) -> list[str]:
    """The sample names of the RTT and connect histograms labelled (model, replica)."""
    return [
        s.name
        for metric in (m.upstream_rtt, m.upstream_connect)
        for family in metric.collect()
        for s in family.samples
        if s.labels.get("model") == model and s.labels.get("replica") == replica
    ]


def test_forget_replicas_drops_the_series_of_replicas_that_left() -> None:
    """T9: pod ids change at every wake (contracts §10), so the series of a replica that
    left a model's pool are removed: the gateway's /metrics does not grow by one set of
    histograms per pod ever served. Other models' series with the same replica id stay."""
    m = GatewayMetrics()
    for model, rid in ((MODEL, "gone"), (MODEL, REPLICA), ("other", "gone")):
        m.upstream_rtt.labels(model, rid).observe(0.02)
        for phase in ("tcp", "tls"):
            m.upstream_connect.labels(model, rid, phase).observe(0.03)

    m.forget_replicas(MODEL, {REPLICA})

    assert _series(m, MODEL, "gone") == []
    assert _series(m, MODEL, REPLICA) != []
    assert _series(m, "other", "gone") != []
    assert f'model="{MODEL}",replica="gone"'.encode() not in generate_latest(m.registry)
    assert b'model="other",replica="gone"' in generate_latest(m.registry)
    assert connect_sample(m, "tcp") == 1


def test_forget_replicas_with_no_series_is_a_no_op() -> None:
    """T9: a model whose replicas never served has nothing to remove."""
    m = GatewayMetrics()
    m.forget_replicas(MODEL, set())
    m.forget_replicas(MODEL, {REPLICA})
    assert connect_sample(m, "tcp") is None


# ------------------------------------------------------------------ per-request timing (T12, T13)


def new_connections(m: GatewayMetrics) -> float | None:
    return m.registry.get_sample_value(
        "loom_gateway_upstream_new_connections_total", {"model": MODEL}
    )


async def test_trace_records_a_new_connection_in_the_timing() -> None:
    """T12: a new connection: one connect, its TCP plus TLS time, and the moment httpcore
    began writing the request; also one new connection in the per-model counter, which
    `forget_replicas` never removes."""
    m = GatewayMetrics()
    timing = UpstreamTiming(sent_at=0.5)
    clock = Clock(1.000, 1.010, 1.010, 1.030, 1.031)
    trace = connect_trace(m, MODEL, REPLICA, clock=clock, timing=timing)
    await trace("connection.connect_tcp.started", {})
    await trace("connection.connect_tcp.complete", {})
    await trace("connection.start_tls.started", {})
    await trace("connection.start_tls.complete", {})
    await trace("http11.send_request_headers.started", {})
    await trace("http11.send_request_headers.complete", {})
    await trace("http11.receive_response_headers.started", {})

    assert timing.connects == 1
    assert timing.connect_s == pytest.approx(0.030)
    assert timing.wire_at == pytest.approx(1.031)
    assert clock.times == []  # nothing else read the clock
    assert new_connections(m) == 1
    m.forget_replicas(MODEL, set())
    assert new_connections(m) == 1
    assert connect_sample(m, "tcp") is None


async def test_trace_on_a_pooled_connection_records_only_the_write() -> None:
    """T12: a pooled connection: no connect, no setup time, only the write's start."""
    m = GatewayMetrics()
    timing = UpstreamTiming(sent_at=0.5)
    trace = connect_trace(m, MODEL, REPLICA, clock=Clock(2.0), timing=timing)
    await trace("http11.send_request_headers.started", {})
    await trace("http11.send_request_body.started", {})

    assert timing.connects == 0
    assert timing.connect_s is None
    assert timing.wire_at == 2.0
    assert new_connections(m) is None


async def test_trace_keeps_the_timing_when_metrics_fail() -> None:
    """T12: a metrics error never reaches the request, and the timing is still kept."""

    class Broken:
        def labels(self, *args: str) -> Broken:
            return self

        def observe(self, value: float) -> None:
            raise RuntimeError("metrics broken")

    m = SimpleNamespace(upstream_connect=Broken(), upstream_new_connections=Broken())
    timing = UpstreamTiming(sent_at=0.0)
    trace = connect_trace(m, MODEL, REPLICA, clock=Clock(1.0, 2.0), timing=timing)  # type: ignore[arg-type]
    await trace("connection.connect_tcp.started", {})
    await trace("connection.connect_tcp.complete", {})
    assert timing.connects == 1
    assert timing.connect_s == 1.0


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self) -> Any:
        for c in self.chunks:
            yield c

    async def aclose(self) -> None:
        self.closed = True


async def test_first_byte_stream_stamps_the_first_bytes_once() -> None:
    """T13: the first non-empty chunk is stamped, once; chunks pass through unchanged and
    `aclose` reaches the inner stream."""
    inner = Chunks(b"", b"data: a", b"", b"data: b")
    timing = UpstreamTiming(sent_at=0.0)
    stream = FirstByteStream(inner, timing, clock=Clock(5.0))
    seen = [c async for c in stream]
    assert seen == [b"", b"data: a", b"", b"data: b"]
    assert timing.first_byte_at == 5.0
    await stream.aclose()
    assert inner.closed


async def test_first_byte_stream_of_an_empty_body_stamps_nothing() -> None:
    timing = UpstreamTiming(sent_at=0.0)
    stream = FirstByteStream(Chunks(), timing, clock=Clock())
    assert [c async for c in stream] == []
    assert timing.first_byte_at is None
