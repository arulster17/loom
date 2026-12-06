"""Gateway-to-pod network timing (docs/phase1-runpod-plan.md §4 "Latency"; contracts §9).

Measured beside `loom_gateway_overhead_seconds`, never inside it:

- `connect_trace` is the httpcore `trace` extension of one upstream request. For each new
  connection it observes `loom_gateway_upstream_connect_seconds`: phase `tcp` (connect)
  and `tls` (handshake), each from `.started` to its `.complete`. A reused keep-alive
  connection fires neither, and a `.failed` records nothing (a failed handshake still
  has its `tcp` sample: the connect completed).
- `min_rtt_s` reads the kernel's minimum TCP RTT (Linux `TCP_INFO` min_rtt) of the
  connection that carried a response, for `loom_gateway_upstream_rtt_seconds`. It holds
  no gateway or pod processing time; being a minimum, it is a floor that shows no
  queueing. Read it before the body: a response with `connection: close` closes its
  connection once the body is read.
- `UpstreamTiming` holds one upstream attempt's times for the gateway's per-request log
  line (contracts §9 "Network timing", "Per-request upstream timing"): when it was sent,
  when httpcore began writing it on a connection (`connect_trace`, the HTTP/1.1
  `send_request_headers.started` event), when the response headers were read, when the
  first body byte arrived (`FirstByteStream`) and, for a stream, when the first event
  with content was read (`StreamResponse`); plus the TCP connects the attempt made and
  their setup time. They are measurements only: what part of a time is the network, the
  pod proxy or the engine is not known from them.
"""

from __future__ import annotations

import socket
import struct
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from loom_gateway.metrics import GatewayMetrics

# httpcore event name prefix -> phase label (httpcore/_async/connection.py).
_PHASES = {"connection.connect_tcp": "tcp", "connection.start_tls": "tls"}
# httpcore starts writing the request on its connection (httpcore/_async/http11.py; the
# http2 name too, though the gateway's client speaks only HTTP/1.1).
_WIRE = frozenset({"http11.send_request_headers.started", "http2.send_request_headers.started"})

# struct tcp_info (linux/tcp.h): __u32 tcpi_min_rtt (µs) at byte 148, present since 4.6.
_MIN_RTT_OFFSET = 148
_TCP_INFO_LEN = 256
_NO_SAMPLE = 0xFFFFFFFF  # the kernel's ~0U before any RTT sample


@dataclass
class UpstreamTiming:
    """One upstream attempt (a `_send`, or the context fit's `/tokenize`). Times are
    `time.perf_counter()` seconds; None until known."""

    sent_at: float  # the gateway handed the request to its HTTP client
    wire_at: float | None = None  # httpcore began writing it on a connection
    headers_at: float | None = None  # the response's status line and headers were read
    first_byte_at: float | None = None  # the first body bytes arrived
    first_token_at: float | None = None  # a stream's first event with content was read
    connects: int = 0  # TCP connects this attempt completed (0: a pooled connection)
    connect_s: float | None = None  # their TCP connect plus TLS handshake time
    min_rtt_s: float | None = None  # `min_rtt_s` of the connection that carried it
    local_port: int | None = None  # that connection's local TCP port (`local_port`)

    def connected(self, phase: str, elapsed: float) -> None:
        if phase == "tcp":
            self.connects += 1
        self.connect_s = (self.connect_s or 0.0) + elapsed


class FirstByteStream(httpx.AsyncByteStream):
    """A response body that stamps `timing.first_byte_at` at its first non-empty chunk.
    Chunks and `aclose` pass through unchanged."""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        timing: UpstreamTiming,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._inner = inner
        self._timing = timing
        self._clock = clock

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            if chunk and self._timing.first_byte_at is None:
                self._timing.first_byte_at = self._clock()
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


def connect_trace(
    metrics: GatewayMetrics,
    model: str,
    replica_id: str,
    clock: Callable[[], float] = time.perf_counter,
    timing: UpstreamTiming | None = None,
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """The `trace` request extension: times new-connection setup for one upstream request
    (and counts it in `loom_gateway_upstream_new_connections_total`). With `timing`, it
    also records the attempt's connects and the moment httpcore began writing the
    request. httpcore requires a coroutine function here (httpcore/_trace.py)."""
    started: dict[str, float] = {}

    async def trace(name: str, info: dict[str, Any]) -> None:
        # Runs inside httpcore's request path: a metrics error must not fail the request.
        try:
            if timing is not None and timing.wire_at is None and name in _WIRE:
                timing.wire_at = clock()
                return
            prefix, _, event = name.rpartition(".")
            phase = _PHASES.get(prefix)
            if phase is None:
                return
            if event == "started":
                started[phase] = clock()
            elif event == "complete" and phase in started:
                elapsed = clock() - started.pop(phase)
                if timing is not None:
                    timing.connected(phase, elapsed)
                metrics.upstream_connect.labels(model, replica_id, phase).observe(elapsed)
                if phase == "tcp":
                    metrics.upstream_new_connections.labels(model).inc()
            else:
                started.pop(phase, None)
        except Exception:
            pass

    return trace


def min_rtt_s(response: Any) -> float | None:
    """The kernel's minimum TCP RTT, in seconds, of the connection that carried
    `response`; None where it cannot be read (not Linux, no socket, no sample yet, a
    closed connection). Never raises: it runs in the request path. Under uvloop the
    socket is a cached PseudoSocket whose getsockopt raises ValueError, not OSError,
    once its connection is closed."""
    # Both looked up per call. The offset is Linux's struct tcp_info: another platform
    # that has TCP_INFO (FreeBSD) lays it out differently, so off Linux there is no value.
    tcp_info = getattr(socket, "TCP_INFO", None)
    if sys.platform != "linux" or tcp_info is None:
        return None
    try:
        stream = response.extensions.get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is None:
            return None
        buf = sock.getsockopt(socket.IPPROTO_TCP, tcp_info, _TCP_INFO_LEN)
    except Exception:
        return None
    if len(buf) < _MIN_RTT_OFFSET + 4:
        return None
    (us,) = struct.unpack_from("I", buf, _MIN_RTT_OFFSET)
    if us in (0, _NO_SAMPLE):
        return None
    return float(us) / 1e6


def local_port(response: Any) -> int | None:
    """The local TCP port of the connection that carried `response`, which tells the
    connections apart among those open at the same time (a later connection may get the
    same port again); None where it cannot be read. Never raises: it runs in the request
    path. Read before the body, as `min_rtt_s` is (a uvloop PseudoSocket raises once its
    connection is closed)."""
    try:
        stream = response.extensions.get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is None:
            return None
        port = sock.getsockname()[1]
    except Exception:
        return None
    return port if isinstance(port, int) else None
