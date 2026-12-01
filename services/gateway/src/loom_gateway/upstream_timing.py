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
"""

from __future__ import annotations

import socket
import struct
import sys
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loom_gateway.metrics import GatewayMetrics

# httpcore event name prefix -> phase label (httpcore/_async/connection.py).
_PHASES = {"connection.connect_tcp": "tcp", "connection.start_tls": "tls"}

# struct tcp_info (linux/tcp.h): __u32 tcpi_min_rtt (µs) at byte 148, present since 4.6.
_MIN_RTT_OFFSET = 148
_TCP_INFO_LEN = 256
_NO_SAMPLE = 0xFFFFFFFF  # the kernel's ~0U before any RTT sample


def connect_trace(
    metrics: GatewayMetrics,
    model: str,
    replica_id: str,
    clock: Callable[[], float] = time.perf_counter,
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """The `trace` request extension: times new-connection setup for one upstream request.
    httpcore requires a coroutine function here (httpcore/_trace.py)."""
    started: dict[str, float] = {}

    async def trace(name: str, info: dict[str, Any]) -> None:
        # Runs inside httpcore's request path: a metrics error must not fail the request.
        try:
            prefix, _, event = name.rpartition(".")
            phase = _PHASES.get(prefix)
            if phase is None:
                return
            if event == "started":
                started[phase] = clock()
            elif event == "complete" and phase in started:
                elapsed = clock() - started.pop(phase)
                metrics.upstream_connect.labels(model, replica_id, phase).observe(elapsed)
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
