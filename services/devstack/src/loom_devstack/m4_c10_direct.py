"""C10's direct path (docs/phase1-m4-spec.md §5 "Load test", §9 Q10), piped into the poolmgr
container by `loom-m4-acceptance` (`PoolmgrExec.module`), never run on the driver's side:

    python - c10-direct <run id>            # one repetition (M4_DATA below); prints JSON
    python - c10-direct-preflight <run id>  # 3 sequential streams: reuse, TCP_INFO, salt
    python - c10-direct-stop <run id>       # stop a repetition of that run id

The Lab's requests at the Lab's times, sent straight to the pod's proxy with the manager's
client certificate (mTLS, TLS 1.3, SNI = the pod id, the pod token in
`X-Loom-Pod-Token`): the gateway's own upstream request, without the gateway. The body is
the one the gateway would send for the same request (`upstream_payload`: usage on every
chunk, an explicit `max_tokens`), plus a `cache_salt` per repetition so the engine's prefix
cache never serves one path's prompts to the other. The generator is the bench's open
loop (`run_open_loop`, which keeps its connections alive), so the client is the same as
the gateway path's; this module adds the transport (`DirectTransport`) that sets the
server name and token and times each request: TCP_INFO min_rtt of the connection that
carried it, the response headers and the first body byte.

`M4_DATA` (stdin, never argv) for `c10-direct`: url, server_name, token, model, requests
(`PreparedRequest` fields), arrivals, duration_s, warmup_s, drain_timeout_s,
request_timeout_s, max_inflight, rate_req_s, gpus, cache_salt, start_at_unix. For the
preflight: url, server_name, token, model, requests (3), cache_salt.

Stop and bounds: the process writes `/tmp/loom-m4-c10-<run id>.pid` (0600) before its
heavy imports, then checks for `/tmp/loom-m4-c10-<run id>.stop`, at the start and every
second; `c10-direct-stop` writes that marker, then SIGTERMs the pid if its command line
holds the run id (never another process: a pid file that outlived a container restart
names some other process, without the run id). SIGTERM cancels the run; a hard deadline
(start + duration + drain + 60 s) ends it if the driver is lost.

Standard library, httpx and loom_bench only: the poolmgr image has no loom_devstack. It
prints counts, times and summaries; never the token, a prompt or the pool hash. A failure
prints only its exception type (a validation error's repr could hold prompt text, and the
driver records the stderr tail).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import socket
import struct
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any

PID_DIR = "/tmp"
KEEPALIVE_S = 60.0  # below the pod proxy's 75 s idle timeout; the gateway's (track A) too
CPU_SLICE_S = 5.0
DEADLINE_SLACK_S = 60.0
STOP_POLL_S = 1.0
STOP_WAIT_S = 10.0
MAX_ERRORS = 5
RUN_ID = re.compile(r"^[a-z0-9-]{8,64}$")
# httpcore trace events (httpcore/_async/connection.py, http11.py).
TCP_CONNECTED = "connection.connect_tcp.complete"
WIRE = frozenset({"http11.send_request_headers.started", "http2.send_request_headers.started"})
# struct tcp_info (linux/tcp.h): __u32 tcpi_min_rtt (µs) at byte 148, as the gateway reads
# it (loom_gateway.upstream_timing, which this image cannot import).
_MIN_RTT_OFFSET = 148
_TCP_INFO_LEN = 256
_NO_SAMPLE = 0xFFFFFFFF


# ---------------------------------------------------------------------------- files


def pid_path(run_id: str, pid_dir: str = PID_DIR) -> str:
    return os.path.join(pid_dir, f"loom-m4-c10-{run_id}.pid")


def stop_path(run_id: str, pid_dir: str = PID_DIR) -> str:
    return os.path.join(pid_dir, f"loom-m4-c10-{run_id}.stop")


def _write_private(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def stop_requested(run_id: str, pid_dir: str = PID_DIR) -> bool:
    return os.path.exists(stop_path(run_id, pid_dir))


def _holds_run_id(pid: int, run_id: str) -> bool:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read().split(b"\0")
    except OSError:
        return False
    return run_id.encode() in argv


def stop(run_id: str, pid_dir: str = PID_DIR, wait_s: float = STOP_WAIT_S) -> dict[str, Any]:
    """Write the stop marker (a repetition not started yet then never starts), then
    SIGTERM the repetition's process if it runs, SIGKILL after `wait_s`."""
    _write_private(stop_path(run_id, pid_dir), "stop\n")
    out: dict[str, Any] = {"found": False, "signalled": False, "killed": False}
    try:
        with open(pid_path(run_id, pid_dir)) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return out
    if not _holds_run_id(pid, run_id):
        return out
    out["found"] = True
    try:
        os.kill(pid, signal.SIGTERM)
        out["signalled"] = True
    except ProcessLookupError:
        return out
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not _holds_run_id(pid, run_id):
            return out
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
        out["killed"] = True
    except ProcessLookupError:
        pass
    return out


# ---------------------------------------------------------------------------- the request


def upstream_payload(
    payload: dict[str, Any], endpoint: str, cache_salt: str | None = None
) -> dict[str, Any]:
    """The body the gateway sends upstream for a streamed `payload`
    (loom_gateway.request_body.prepare): usage on every chunk and an explicit `max_tokens`
    (chat: the smaller of `max_tokens` and `max_completion_tokens`, written to both when
    the latter is there), plus `cache_salt`. A request without a `max_tokens` is refused:
    the gateway would fill in its own default, which this module cannot know."""
    out = dict(payload)
    if endpoint == "chat":
        given = [
            v
            for v in (out.get("max_completion_tokens"), out.get("max_tokens"))
            if isinstance(v, int) and not isinstance(v, bool)
        ]
        if not given:
            raise ValueError("a request without max_tokens")
        n = min(given)
        if out.get("max_completion_tokens") is not None:
            out["max_completion_tokens"] = n
        out["max_tokens"] = n
    else:
        n_raw = out.get("max_tokens")
        if not isinstance(n_raw, int) or isinstance(n_raw, bool):
            raise ValueError("a request without max_tokens")
    out["stream"] = True
    out["stream_options"] = {"include_usage": True, "continuous_usage_stats": True}
    if cache_salt:
        out["cache_salt"] = cache_salt
    return out


def min_rtt_s(network_stream: Any) -> float | None:
    """The kernel's minimum RTT (s) of the connection under `network_stream`; None off
    Linux, without a socket, or before any sample."""
    tcp_info = getattr(socket, "TCP_INFO", None)
    if sys.platform != "linux" or tcp_info is None or network_stream is None:
        return None
    try:
        sock = network_stream.get_extra_info("socket")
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


@dataclass
class Sample:
    """One request's times (`time.perf_counter()` seconds) on the direct path."""

    sent: float
    wire: float | None = None  # httpcore began writing it on a connection
    headers: float | None = None
    first_byte: float | None = None
    new_conn: bool = False
    min_rtt_s: float | None = None
    conn: int | None = None  # which connection (an index in the transport's list)


def _transport_classes() -> tuple[type, type]:
    """Built on first use, so the pid file is written before httpx is imported."""
    import httpx

    class FirstByteStream(httpx.AsyncByteStream):
        def __init__(self, inner: Any, sample: Sample) -> None:
            self._inner = inner
            self._sample = sample

        async def __aiter__(self) -> Any:
            async for chunk in self._inner:
                if chunk and self._sample.first_byte is None:
                    self._sample.first_byte = time.perf_counter()
                yield chunk

        async def aclose(self) -> None:  # the pool gets its connection back through this
            await self._inner.aclose()

    class DirectTransport(httpx.AsyncBaseTransport):
        """The pod's server name and token on every request, and its times (`Sample`).
        Pool settings are the inner transport's: httpx ignores a client's `limits` when
        it is given a transport."""

        def __init__(self, inner: Any, server_name: str, token: str) -> None:
            self.inner = inner
            self.server_name = server_name
            self.token = token
            self.samples: list[Sample] = []
            self.conns: list[Any] = []  # the network streams seen, kept so ids stay unique
            self.conn_rtt: dict[int, tuple[float, float | None]] = {}  # index -> last use

        async def handle_async_request(self, request: Any) -> Any:
            request.headers["X-Loom-Pod-Token"] = self.token
            request.headers["X-Loom-Request-Id"] = str(uuid.uuid4())
            request.extensions["sni_hostname"] = self.server_name
            sample = Sample(sent=time.perf_counter())
            outer = request.extensions.get("trace")

            async def trace(event: str, info: dict[str, Any]) -> None:
                if event == TCP_CONNECTED:
                    sample.new_conn = True
                elif event in WIRE and sample.wire is None:
                    sample.wire = time.perf_counter()
                if outer is not None:
                    await outer(event, info)

            request.extensions["trace"] = trace
            response = await self.inner.handle_async_request(request)
            sample.headers = time.perf_counter()
            stream = response.extensions.get("network_stream")
            sample.min_rtt_s = min_rtt_s(stream)
            if stream is not None:
                for i, s in enumerate(self.conns):
                    if s is stream:
                        sample.conn = i
                        break
                else:
                    self.conns.append(stream)
                    sample.conn = len(self.conns) - 1
                self.conn_rtt[sample.conn] = (sample.headers, sample.min_rtt_s)
            response.stream = FirstByteStream(response.stream, sample)
            self.samples.append(sample)
            return response

        async def aclose(self) -> None:
            await self.inner.aclose()

    return FirstByteStream, DirectTransport


def tls_context() -> Any:
    """The manager's client certificate and the pods' trust bundle (as the C10 engine
    metrics script), TLS 1.3 only, as the gateway's `TlsSource`."""
    import ssl

    bundle = os.environ.get("LOOM_POOLMGR_CA_BUNDLE") or ""
    ca = bundle if bundle and os.path.isfile(bundle) else os.environ["LOOM_POOLMGR_CA_CERT"]
    ctx = ssl.create_default_context(cafile=ca)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(
        os.environ["LOOM_POOLMGR_CLIENT_CERT"], os.environ["LOOM_POOLMGR_CLIENT_KEY"]
    )
    return ctx


def build_transport(d: dict[str, Any], max_conns: int, ssl_context: Any = None) -> Any:
    import httpx

    _, direct_cls = _transport_classes()
    if ssl_context is None and str(d["url"]).startswith("https:"):
        ssl_context = tls_context()
    inner = httpx.AsyncHTTPTransport(
        verify=ssl_context if ssl_context is not None else True,
        limits=httpx.Limits(
            max_connections=max_conns,
            max_keepalive_connections=max_conns,
            keepalive_expiry=KEEPALIVE_S,
        ),
        trust_env=False,
    )
    return direct_cls(inner, str(d["server_name"]), str(d["token"]))


def prepared(d: dict[str, Any]) -> list[Any]:
    from loom_bench.client.openai_stream import PreparedRequest

    salt = d.get("cache_salt") or None
    out = []
    for r in d["requests"]:
        endpoint = r["endpoint"]
        out.append(
            PreparedRequest(
                request_id=str(r["request_id"]),
                endpoint=endpoint,
                payload=upstream_payload(dict(r["payload"]), endpoint, salt),
                expected_prompt_tokens=r.get("expected_prompt_tokens"),
                max_tokens=r.get("max_tokens"),
                meta=dict(r.get("meta") or {}),
            )
        )
    return out


# ---------------------------------------------------------------------------- summaries


def _ms(values: list[float]) -> list[float]:
    return [round(v * 1000, 3) for v in values]


def sample_lists(
    transport: Any, tstart: float, window: tuple[float, float]
) -> dict[str, list[float]]:
    """In-window lists (by the time the headers arrived): min_rtt per request and per
    connection (each connection's value at its last use in the window), and the headers
    and first-byte times from when the request went on the wire (from when it was sent
    when the wire time is unknown), all in ms."""
    lo, hi = window
    inside = [
        s for s in transport.samples if s.headers is not None and lo <= s.headers - tstart < hi
    ]
    per_conn: dict[int, float] = {}
    for s in inside:  # in order: the last use wins
        if s.conn is not None and s.min_rtt_s is not None:
            per_conn[s.conn] = s.min_rtt_s
    start = [s.wire if s.wire is not None else s.sent for s in inside]
    return {
        "rtt_per_request_ms": _ms([s.min_rtt_s for s in inside if s.min_rtt_s is not None]),
        "rtt_per_connection_ms": _ms(list(per_conn.values())),
        "headers_ms": _ms([s.headers - t for s, t in zip(inside, start, strict=True)]),
        "first_byte_ms": _ms(
            [
                s.first_byte - t
                for s, t in zip(inside, start, strict=True)
                if s.first_byte is not None
            ]
        ),
        "new_connection_requests": [1 for s in inside if s.new_conn],
    }


def _errors(records: list[Any]) -> list[str]:
    seen: list[str] = []
    for r in records:
        e = (r.error or "")[:200]
        if e and e not in seen:
            seen.append(e)
        if len(seen) >= MAX_ERRORS:
            break
    return seen


def outcome(
    result: Any,
    transport: Any,
    tstart: float,
    d: dict[str, Any],
    cpu: list[tuple[float, float]],
) -> dict[str, Any]:
    from loom_bench.metrics.summary import summarize_run
    from loom_bench.stats import percentile

    duration, warmup = float(d["duration_s"]), float(d["warmup_s"])
    summary = summarize_run(result.records, window_s=duration - warmup, gpus=int(d["gpus"]))
    measured = [r for r in result.records if not r.warmup]
    lags = [r.queue_delay_s * 1000 for r in measured if r.queue_delay_s is not None]
    failed = Counter(
        f"{r.status.value} {r.http_status}"
        for r in measured
        if r.status.value in ("error", "timeout")
    )
    lists = sample_lists(transport, tstart, (warmup, duration))
    new_req = lists.pop("new_connection_requests")
    return {
        "summary": summary.model_dump(mode="json"),
        "client_saturated_count": result.client_saturated_count,
        "unsent": result.meta.get("unsent"),
        # None, never 0.0, without samples: the driver treats it as not measured.
        "send_lag_p99_ms": round(percentile(lags, 99), 3) if lags else None,
        "send_lag_samples": len(lags),
        "failed_by_status": dict(sorted(failed.items())),
        "connections": result.meta.get("connections"),
        "new_connection_requests_in_window": len(new_req),
        "requests_in_window": len(measured),
        "peak_inflight_window": result.meta.get("peak_inflight_window"),
        "loop_lag_ms": result.meta.get("loop_lag_ms"),
        "cpu_pct": [round(p, 1) for t, p in cpu if warmup <= t < duration],
        "cpu_t": [round(t, 3) for t, p in cpu if warmup <= t < duration],
        "cached_prompt_fraction": summary.cached_prompt_fraction,
        "errors": _errors(measured),
        **lists,
    }


# ---------------------------------------------------------------------------- runs


async def _cpu_slices(tstart: float, out: list[tuple[float, float]]) -> None:
    """The process's CPU use per `CPU_SLICE_S` slice, % of one core, by slice end."""
    wall, cpu = time.perf_counter(), time.process_time()
    while True:
        await asyncio.sleep(CPU_SLICE_S)
        w, c = time.perf_counter(), time.process_time()
        if w > wall:
            out.append((w - tstart, 100.0 * (c - cpu) / (w - wall)))
        wall, cpu = w, c


async def _watch_stop(run_id: str, pid_dir: str, task: asyncio.Task[Any]) -> None:
    while True:
        await asyncio.sleep(STOP_POLL_S)
        if stop_requested(run_id, pid_dir):
            task.cancel()
            return


async def _rep(run_id: str, d: dict[str, Any], pid_dir: str, ssl_context: Any) -> dict[str, Any]:
    from loom_bench.loadgen.native import run_open_loop

    loop = asyncio.get_running_loop()
    me = asyncio.current_task()
    assert me is not None
    # Not on Windows (the tests); the stop marker still works there.
    with contextlib.suppress(NotImplementedError, RuntimeError, AttributeError):
        loop.add_signal_handler(signal.SIGTERM, me.cancel)
    requests = prepared(d)
    transport = build_transport(d, int(d["max_inflight"]), ssl_context)
    duration, drain = float(d["duration_s"]), float(d["drain_timeout_s"])
    start_at = float(d.get("start_at_unix") or time.time())
    while time.time() < start_at:
        if stop_requested(run_id, pid_dir):
            raise asyncio.CancelledError
        await asyncio.sleep(min(STOP_POLL_S, max(0.0, start_at - time.time())))
    start_late_s = max(0.0, time.time() - start_at)
    t0_unix = time.time()
    tstart = time.perf_counter()
    cpu: list[tuple[float, float]] = []
    helpers = [
        asyncio.create_task(_cpu_slices(tstart, cpu)),
        asyncio.create_task(_watch_stop(run_id, pid_dir, me)),
    ]
    try:
        async with asyncio.timeout(duration + drain + DEADLINE_SLACK_S):
            result = await run_open_loop(
                str(d["url"]).rstrip("/") + "/v1",
                requests,
                [float(a) for a in d["arrivals"]],
                duration_s=duration,
                warmup_s=float(d["warmup_s"]),
                max_inflight=int(d["max_inflight"]),
                drain_timeout_s=drain,
                request_timeout_s=float(d["request_timeout_s"]),
                model=str(d["model"]),
                load_value=float(d["rate_req_s"]),
                transport=transport,
                loop_lag=True,
            )
    finally:
        for h in helpers:
            h.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)
        await transport.aclose()
    out = outcome(result, transport, tstart, d, cpu)
    out.update(t0_unix=round(t0_unix, 3), start_late_s=round(start_late_s, 3))
    return out


def run_rep(
    run_id: str, d: dict[str, Any], *, pid_dir: str = PID_DIR, ssl_context: Any = None
) -> dict[str, Any]:
    """One repetition (`c10-direct`): `{"stopped": true}` when stopped before or during
    it, else the outcome."""
    pid = pid_path(run_id, pid_dir)
    _write_private(pid, f"{os.getpid()}\n")
    try:
        if stop_requested(run_id, pid_dir):
            return {"stopped": True}
        try:
            return asyncio.run(_rep(run_id, d, pid_dir, ssl_context))
        except asyncio.CancelledError:
            return {"stopped": True}
    finally:
        for path in (pid, stop_path(run_id, pid_dir)):
            with contextlib.suppress(OSError):
                os.unlink(path)


async def _preflight(d: dict[str, Any], salt: str | None, ssl_context: Any) -> dict[str, Any]:
    from loom_bench.loadgen.native import run_closed_loop
    from loom_bench.metrics.summary import summarize_run

    data = dict(d, cache_salt=salt)
    transport = build_transport(data, 4, ssl_context)
    try:
        result = await run_closed_loop(
            str(d["url"]).rstrip("/") + "/v1",
            prepared(data),
            concurrency=1,
            num_requests=len(d["requests"]),
            request_timeout_s=float(d.get("request_timeout_s") or 60.0),
            model=str(d["model"]),
            transport=transport,
        )
    finally:
        await transport.aclose()
    summarize_run(result.records, window_s=1.0, gpus=1)  # the outcome's schema holds
    return {
        "statuses": [r.http_status for r in result.records],
        "ok": sum(1 for r in result.records if r.status.value == "ok"),
        "new_connections": (result.meta.get("connections") or {}).get("new_total"),
        "min_rtt_read": sum(1 for s in transport.samples if s.min_rtt_s is not None),
        "first_byte_read": sum(1 for s in transport.samples if s.first_byte is not None),
        # Usage with prompt_tokens_details.cached_tokens: the prefix-cache rule needs it.
        "cached_read": sum(1 for r in result.records if r.cached_prompt_tokens is not None),
        "requests": len(result.records),
    }


def preflight(run_id: str, d: dict[str, Any], *, ssl_context: Any = None) -> dict[str, Any]:
    """`c10-direct-preflight`: the requests one after the other with the repetition's
    salt, through the same code as a repetition. When the salted requests are refused with
    a 400, one more without the salt tells whether the salt was the reason."""
    from loom_bench.client import openai_stream
    from loom_bench.loadgen import native

    salt = d.get("cache_salt") or None
    out = asyncio.run(_preflight(d, salt, ssl_context))
    out["cache_salt"] = "accepted" if out["ok"] == out["requests"] else "unknown"
    if out["ok"] < out["requests"] and 400 in out["statuses"] and salt:
        bare = asyncio.run(_preflight(dict(d, requests=d["requests"][:1]), None, ssl_context))
        out["cache_salt"] = "refused" if bare["ok"] == 1 else "unknown"
    # The poolmgr image's bench must be this release's: the drain after [DONE] and the
    # keep-alive setting (an older one pays a handshake per request).
    out["bench_drains"] = hasattr(openai_stream, "DRAIN_AFTER_DONE_S")
    out["bench_keepalive"] = hasattr(native, "DEFAULT_KEEPALIVE_EXPIRY_S")
    return out


def _data_of(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TypeError("M4_DATA is not an object")
    return dict(data)


def main(argv: list[str], data: Any) -> int:
    if len(argv) != 2 or not RUN_ID.match(argv[1]):
        sys.stderr.write(
            "usage: python - c10-direct|c10-direct-preflight|c10-direct-stop <run id>\n"
        )
        return 2
    mode, run_id = argv
    try:
        if mode == "c10-direct-stop":
            out = stop(run_id)
        elif mode == "c10-direct":
            out = run_rep(run_id, _data_of(data))
        elif mode == "c10-direct-preflight":
            out = preflight(run_id, _data_of(data))
        else:
            sys.stderr.write(f"m4_c10_direct: unknown mode {mode!r}\n")
            return 2
    except Exception as e:  # never the message: it could quote a request
        sys.stderr.write(f"m4_c10_direct {mode}: failed: {type(e).__name__}\n")
        return 1
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], globals().get("M4_DATA")))
