"""The upstream client's network backend (loom_gateway.upstream_net: httpcore over the
event loop's own transports, in place of httpcore's anyio default).

- Reads: data already received is returned at once, with no timer; a read that waits
  fails with `ReadTimeout` at its own timeout, counted from its own start, whatever
  earlier reads did (the per-read rule anyio's `fail_after` enforced); `max_bytes`
  holds; received bytes come before the end; a connection lost with an error raises
  `ReadError` around it, which `upstream_error.describe` still reads (a TLS alert is a
  trust failure); reading pauses above the high-water mark and resumes below the low one;
  reads of buffered data give up the loop at least every `READ_TURN_BYTES` (as anyio's
  64 KiB socket reads did; the stream cut relies on it), and small reads take no turn
  while the total read since the reader last gave up the loop stays within it;
  a read across buffered chunks returns the same bytes as one joined buffer.
- Writes: to the transport; a full transport is waited for within the write timeout
  (`WriteTimeout`); a lost connection is a `WriteError`.
- Close cancels the timer and closes the TCP transport.
- `is_readable` (httpcore's check of an idle pooled connection).
- Real sockets, under asyncio and under uvloop (production's loop): mTLS to a pod
  stand-in with the gateway's TLS settings, a stream and a non-streamed request on one
  connection (the trace's connect events once), the socket (local port, min_rtt on
  Linux) and the TLS object (TLS 1.3, never h2); a read timeout; a refused
  connect; an untrusted pod certificate (`verify_failed`, trust); a pod that refuses the
  client certificate (the request fails, nothing reaches the engine); a reader that
  stops reading: the connection's buffer stays bounded, then every byte arrives, the
  sender's TCP end (no close_notify) included, with a loop turn at least every
  `READ_TURN_BYTES` read.
- The gateway's own upstream pool runs on this backend.
- Cuts, certificate reload and the rest through the whole gateway, on both loops:
  test_gateway_upstream_cuts.py and tests/uvloop/test_gateway_uvloop_stack.py.

The timer tests use a clock the test moves by hand (`ClockLoop`): no sleeps, no timing
bounds. The real-socket tests check outcomes only; their time limits are failure bounds.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpcore
import httpx
import pytest
import uvloop
from gateway_m3_cert_kit import issue, new_ca
from gateway_testkit import (
    POD_TOKEN,
    SERVER_NAME,
    Certs,
    FakeEngine,
    ReadsPerTurn,
    mtls_server_config,
    serve,
)

from loom_gateway.routing import ReloadingTransport, pod_transport, upstream_socket_options
from loom_gateway.upstream_error import describe
from loom_gateway.upstream_net import (
    READ_HIGH_WATER,
    READ_LOW_WATER,
    READ_TURN_BYTES,
    LoopBackend,
    LoopStream,
    _Conn,
)
from loom_gateway.upstream_timing import local_port, min_rtt_s
from loom_platform.testing_ports import refused_port

MESSAGES = [{"role": "user", "content": "Hello there."}]
BOUND_S = 20.0  # failure bound for the real-socket tests, never a timing check


# ------------------------------------------------------------------ a clock moved by hand


@dataclass
class _Timer:
    when: float
    callback: Callable[[], None]
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True


@dataclass
class ClockLoop:
    """The running loop's futures, with a clock and timers the test moves by hand."""

    loop: asyncio.AbstractEventLoop
    now: float = 0.0
    timers: list[_Timer] = field(default_factory=list)

    def time(self) -> float:
        return self.now

    def create_future(self) -> asyncio.Future[Any]:
        return self.loop.create_future()

    def call_at(self, when: float, callback: Callable[[], None]) -> _Timer:
        t = _Timer(when, callback)
        self.timers.append(t)
        return t

    def live(self) -> list[_Timer]:
        return [t for t in self.timers if not t.cancelled]

    def advance(self, to: float) -> None:
        """Move the clock to `to` and run every timer due by then, in time order (a
        callback may arm another timer that is also due)."""
        self.now = to
        while True:
            due = sorted((t for t in self.live() if t.when <= to), key=lambda t: t.when)
            if not due:
                return
            t = due[0]
            self.timers.remove(t)
            t.callback()


@dataclass
class FakeTransport:
    sock: Any = None
    written: list[bytes] = field(default_factory=list)
    paused: int = 0
    resumed: int = 0
    closing: bool = False
    calls: list[str] = field(default_factory=list)

    def pause_reading(self) -> None:
        self.paused += 1

    def resume_reading(self) -> None:
        self.resumed += 1

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def is_closing(self) -> bool:
        return self.closing

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return self.sock if name == "socket" else default

    def write_eof(self) -> None:
        self.calls.append("write_eof")

    def close(self) -> None:
        self.calls.append("close")
        self.closing = True

    def abort(self) -> None:
        self.calls.append("abort")


@dataclass
class Rig:
    stream: LoopStream
    conn: _Conn
    clock: ClockLoop
    transport: FakeTransport


def rig() -> Rig:
    clock = ClockLoop(asyncio.get_running_loop())
    conn = _Conn(cast(asyncio.AbstractEventLoop, clock))
    t = FakeTransport()
    conn.connection_made(cast(asyncio.Transport, t))
    return Rig(LoopStream(conn, cast(asyncio.Transport, t)), conn, clock, t)


async def until(check: Callable[[], bool]) -> None:
    """Let other tasks run until `check` holds (bounded by loop turns, not time)."""
    for _ in range(1000):
        if check():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


async def waiting_read(r: Rig, limit_s: float | None) -> asyncio.Task[bytes]:
    task = asyncio.create_task(r.stream.read(65536, timeout=limit_s))
    await until(lambda: r.conn.waiter is not None)
    return task


# ------------------------------------------------------------------ reads


async def test_data_already_received_is_read_at_once_with_no_timer() -> None:
    r = rig()
    r.conn.data_received(b"abc")
    r.conn.data_received(b"de")
    assert await r.stream.read(65536, timeout=10) == b"abcde"
    assert r.clock.timers == [] and r.conn.timer is None


async def test_a_read_that_waits_past_its_timeout_fails() -> None:
    r = rig()
    task = await waiting_read(r, 10)
    r.clock.advance(9.999)
    await asyncio.sleep(0)
    assert not task.done()
    r.clock.advance(10.0)
    with pytest.raises(httpcore.ReadTimeout):
        await task


async def test_a_read_woken_by_data_returns_it() -> None:
    r = rig()
    task = await waiting_read(r, 10)
    r.clock.advance(5)
    r.conn.data_received(b"chunk")
    assert await task == b"chunk"
    assert r.conn.waiter is None and r.conn.deadline is None


async def test_each_read_gets_its_full_timeout_from_its_own_start() -> None:
    """The timer armed by the first read (due at 10) must not cut the second read,
    which started at 8 and is due at 18: it re-arms for 18."""
    r = rig()
    first = await waiting_read(r, 10)
    r.clock.advance(8)
    r.conn.data_received(b"a")
    assert await first == b"a"

    second = await waiting_read(r, 10)
    r.clock.advance(10)  # the first read's timer fires
    await asyncio.sleep(0)
    assert not second.done()
    assert [t.when for t in r.clock.live()] == [18]
    r.clock.advance(17.999)
    await asyncio.sleep(0)
    assert not second.done()
    r.clock.advance(18)
    with pytest.raises(httpcore.ReadTimeout):
        await second


async def test_a_shorter_timeout_moves_the_timer_earlier() -> None:
    r = rig()
    first = await waiting_read(r, 600)
    r.conn.data_received(b"a")
    assert await first == b"a"
    short = await waiting_read(r, 1)
    assert [t.when for t in r.clock.live()] == [1]
    r.clock.advance(1)
    with pytest.raises(httpcore.ReadTimeout):
        await short


async def test_a_read_without_timeout_never_times_out() -> None:
    r = rig()
    first = await waiting_read(r, 10)
    r.conn.data_received(b"a")
    assert await first == b"a"
    task = await waiting_read(r, None)
    r.clock.advance(1e6)  # the earlier read's timer fires: no read with a deadline
    await asyncio.sleep(0)
    assert not task.done()
    r.conn.data_received(b"b")
    assert await task == b"b"


async def test_max_bytes_is_respected() -> None:
    r = rig()
    r.conn.data_received(b"0123")
    r.conn.data_received(b"456789")
    assert await r.stream.read(3) == b"012"
    assert await r.stream.read(4) == b"3456"
    assert await r.stream.read(100) == b"789"
    assert r.conn.size == 0


async def test_received_bytes_come_before_the_end() -> None:
    r = rig()
    r.conn.data_received(b"tail")
    assert r.conn.eof_received() is True  # plain TCP: the write side stays open
    assert await r.stream.read(65536) == b"tail"
    assert await r.stream.read(65536) == b""
    assert await r.stream.read(65536) == b""


async def test_over_tls_the_end_lets_the_transport_close() -> None:
    r = rig()
    r.conn.tls = True
    assert r.conn.eof_received() is False


async def test_a_waiting_read_is_woken_by_the_close() -> None:
    r = rig()
    task = await waiting_read(r, 10)
    r.conn.connection_lost(None)
    assert await task == b""
    assert r.conn.timer is None  # the close cancelled it


async def test_a_lost_connection_raises_read_error_around_its_cause() -> None:
    """After the bytes received, the error that ended the connection: a TLS alert from
    the pod (here, it refused the client certificate) still reads as a trust failure."""
    r = rig()
    alert = ssl.SSLError(1, "[SSL: TLSV1_ALERT_UNKNOWN_CA] tlsv1 alert unknown ca (_ssl.c:2580)")
    r.conn.data_received(b"x")
    r.conn.connection_lost(alert)
    assert await r.stream.read(65536) == b"x"
    with pytest.raises(httpcore.ReadError) as err:
        await r.stream.read(65536)
    assert err.value.__cause__ is alert
    f = describe(err.value)
    assert f.tls == "peer_alert" and f.tls_reason == "TLSV1_ALERT_UNKNOWN_CA" and f.trust


async def test_reading_pauses_above_high_water_and_resumes_below_low_water() -> None:
    r = rig()
    r.conn.data_received(b"x" * READ_HIGH_WATER)
    assert r.transport.paused == 0  # at the mark, not above it
    r.conn.data_received(b"x")
    assert r.transport.paused == 1
    r.conn.data_received(b"x")
    assert r.transport.paused == 1  # once
    read = 0
    while r.conn.size > READ_LOW_WATER:
        assert r.transport.resumed == 0
        read += len(await r.stream.read(65536))
    assert r.transport.resumed == 1
    while r.conn.size:
        read += len(await r.stream.read(65536))
    assert read == READ_HIGH_WATER + 2
    assert r.transport.resumed == 1


async def test_a_small_buffered_read_takes_no_loop_turn() -> None:
    """The saving this backend exists for: data already received is returned with no
    turn of the loop, read after read, while the total stays within READ_TURN_BYTES."""
    r = rig()
    with ReadsPerTurn() as meter:
        r.conn.data_received(b"x" * 600)
        first = meter.turns
        for _ in range(100):  # 100 SSE-sized reads, 60 KB in all
            r.conn.data_received(b"y" * 600)
            assert len(await r.stream.read(65536)) in (600, 1200)
        assert meter.turns == first


@pytest.mark.parametrize("max_bytes", [65536, 4096, 1000])
async def test_buffered_reads_give_up_the_loop_every_read_turn_bytes(max_bytes: int) -> None:
    """A reader that works through a full buffer (here 1 MiB in deliveries of mixed
    sizes) takes a loop turn before the reads since its last turn would pass
    READ_TURN_BYTES, as anyio's turn per 64 KiB socket read did: so one turn of the
    loop never lets a stream's reader queue more than that for its writer (contracts §9
    "Stream reading", "The cut")."""
    r = rig()
    sizes = [1, 700, 16 * 1024, 100_000, 3, 65536, 250_000]
    sent = bytearray()
    i = 0
    while len(sent) < 1024 * 1024:
        part = bytes([i % 251]) * sizes[i % len(sizes)]
        sent += part
        r.conn.data_received(part)
        i += 1
    got = bytearray()
    with ReadsPerTurn() as meter:
        while r.conn.size:
            data = await r.stream.read(max_bytes)
            assert 0 < len(data) <= max_bytes
            meter.add(len(data))
            got += data
    assert bytes(got) == bytes(sent)
    assert 0 < meter.most <= READ_TURN_BYTES, meter.most
    assert meter.turns >= len(sent) // READ_TURN_BYTES


def _reference_reads(parts: list[bytes], sizes: list[int]) -> list[bytes]:
    joined, out = b"".join(parts), []
    for n in sizes:
        out.append(joined[:n])
        joined = joined[n:]
    return out


async def test_a_read_across_chunks_returns_the_joined_bytes() -> None:
    """take() joins only the chunks a read needs; what it returns is what slicing the
    whole buffer would give, for every split of chunks and read sizes tried."""
    parts = [bytes([i % 256]) * n for i, n in enumerate([5, 1, 64, 7, 300, 2, 2, 1000, 9])]
    total = sum(map(len, parts))
    for sizes in ([1] * total, [3, 5, 64, 1, 7, 300, 2000], [6, 6, 70, 299, 1000, 9], [total]):
        r = rig()
        for p in parts:
            r.conn.data_received(p)
        reads = []
        for n in sizes:
            if not r.conn.size:
                break
            reads.append(await r.stream.read(n))
            assert sum(map(len, r.conn.chunks)) == r.conn.size
        assert reads == _reference_reads(parts, sizes)[: len(reads)]
        assert b"".join(reads) == b"".join(parts) and r.conn.size == 0


# ------------------------------------------------------------------ writes and close


async def test_a_write_goes_to_the_transport() -> None:
    r = rig()
    await r.stream.write(b"GET / HTTP/1.1\r\n\r\n", timeout=30)
    await r.stream.write(b"", timeout=30)
    assert r.transport.written == [b"GET / HTTP/1.1\r\n\r\n"]


async def test_a_write_to_a_full_transport_waits_for_room() -> None:
    r = rig()
    r.conn.pause_writing()
    task = asyncio.create_task(r.stream.write(b"body", timeout=30))
    await until(lambda: r.conn.drain is not None)
    assert not task.done()
    r.conn.resume_writing()
    await task
    assert r.transport.written == [b"body"] and r.conn.drain is None


async def test_a_write_that_finds_no_room_within_its_timeout_fails() -> None:
    r = rig()
    r.conn.pause_writing()
    with pytest.raises(httpcore.WriteTimeout):
        await r.stream.write(b"body", timeout=0.01)


async def test_a_write_after_the_connection_was_lost_fails() -> None:
    r = rig()
    reset = ConnectionResetError("reset by peer")
    r.conn.connection_lost(reset)
    with pytest.raises(httpcore.WriteError):
        await r.stream.write(b"body", timeout=30)
    assert r.transport.written == []


async def test_a_write_whose_connection_is_lost_while_waiting_fails() -> None:
    r = rig()
    r.conn.pause_writing()
    task = asyncio.create_task(r.stream.write(b"body", timeout=30))
    await until(lambda: r.conn.drain is not None)
    r.conn.connection_lost(ConnectionResetError("reset by peer"))
    with pytest.raises(httpcore.WriteError):
        await task


async def test_close_cancels_the_timer_and_closes_the_tcp_transport() -> None:
    r = rig()
    first = await waiting_read(r, 10)
    r.conn.data_received(b"a")
    assert await first == b"a"
    assert r.clock.live()
    await r.stream.aclose()
    assert not r.clock.live() and r.conn.timer is None
    assert r.transport.calls == ["write_eof", "close", "abort"]
    await r.stream.aclose()  # already closing: nothing more
    assert r.transport.calls == ["write_eof", "close", "abort"]


# ------------------------------------------------------------------ is_readable


async def test_is_readable_on_an_idle_connection() -> None:
    a, b = socket.socketpair()
    with a, b:
        r = rig()
        r.transport.sock = a
        assert r.stream.get_extra_info("is_readable") is False
        b.send(b"x")  # bytes in the kernel, not yet seen by the loop
        assert r.stream.get_extra_info("is_readable") is True
    r = rig()
    r.transport.sock = None
    r.conn.data_received(b"x")
    assert r.stream.get_extra_info("is_readable") is True
    r = rig()
    r.conn.eof_received()
    assert r.stream.get_extra_info("is_readable") is True
    r = rig()
    r.conn.connection_lost(None)
    assert r.stream.get_extra_info("is_readable") is True


# ------------------------------------------------------------------ real sockets


def gateway_tls(certs: Certs, *, rogue: bool = False) -> ssl.SSLContext:
    """The gateway's upstream context (routing.TlsSource._build)."""
    ctx = ssl.create_default_context(cafile=str(certs.ca))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    if rogue:
        ctx.load_cert_chain(str(certs.rogue_client_cert), str(certs.rogue_client_key))
    else:
        ctx.load_cert_chain(str(certs.client_cert), str(certs.client_key))
    return ctx


def client(ctx: ssl.SSLContext, read_s: float = BOUND_S) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=8, max_keepalive_connections=8, keepalive_expiry=60)
    return httpx.AsyncClient(
        transport=pod_transport(ctx, limits),
        timeout=httpx.Timeout(connect=BOUND_S, read=read_s, write=BOUND_S, pool=BOUND_S),
        trust_env=False,
    )


async def _round_trips(certs: Certs) -> dict[str, Any]:
    engine = FakeEngine("net")
    events: list[str] = []

    async def trace(name: str, info: dict[str, Any]) -> None:
        events.append(name)

    ext = {"sni_hostname": SERVER_NAME, "trace": trace}
    headers = {"X-Loom-Pod-Token": POD_TOKEN}
    body = {"model": "m", "messages": MESSAGES, "max_tokens": 5}
    out: dict[str, Any] = {}
    async with (
        asyncio.timeout(BOUND_S),
        serve(engine.app(), **mtls_server_config(certs)) as port,
        client(gateway_tls(certs)) as c,
    ):
        url = f"https://127.0.0.1:{port}/v1/chat/completions"
        async with c.stream(
            "POST", url, json={**body, "stream": True}, headers=headers, extensions=ext
        ) as r:
            stream = r.extensions["network_stream"]
            out["backend"] = type(stream).__name__
            out["port"] = local_port(r)
            out["rtt"] = min_rtt_s(r)
            tls = stream.get_extra_info("ssl_object")
            out["tls"] = (tls.version(), tls.selected_alpn_protocol())
            out["stream_status"] = r.status_code
            out["stream_body"] = b"".join([part async for part in r.aiter_bytes()])
        r2 = await c.post(url, json=body, headers=headers, extensions=ext)
        out["plain"] = (r2.status_code, r2.json()["choices"][0]["message"]["content"])
        out["port2"] = local_port(r2)
        out["events"] = events
    return out


def _check_round_trips(out: dict[str, Any]) -> None:
    assert out["backend"] == "LoopStream"
    assert out["stream_status"] == 200
    assert out["stream_body"].rstrip().endswith(b"data: [DONE]")
    assert b"tok5" in out["stream_body"]
    assert out["plain"] == (200, "tok1 tok2 tok3 tok4 tok5 ")
    assert isinstance(out["port"], int) and out["port"] == out["port2"]  # one connection
    assert out["events"].count("connection.connect_tcp.complete") == 1
    assert out["events"].count("connection.start_tls.complete") == 1
    assert out["events"].count("http11.send_request_headers.started") == 2
    # TLS 1.3; never h2 (the client offers only http/1.1; the stand-in sets no ALPN).
    assert out["tls"][0] == "TLSv1.3" and out["tls"][1] in (None, "http/1.1")
    if sys.platform == "linux":
        assert isinstance(out["rtt"], float) and 0 < out["rtt"] < 1
    else:
        assert out["rtt"] is None


async def test_mtls_stream_and_request_share_one_connection(certs: Certs) -> None:
    _check_round_trips(await _round_trips(certs))


def test_mtls_stream_and_request_share_one_connection_under_uvloop(certs: Certs) -> None:
    _check_round_trips(uvloop.run(_round_trips(certs)))


async def _read_timeout(certs: Certs) -> BaseException | None:
    engine = FakeEngine("slow")
    engine.behavior.first_token_delay_s = 30.0
    async with (
        asyncio.timeout(BOUND_S),
        serve(engine.app(), **mtls_server_config(certs)) as port,
        client(gateway_tls(certs), read_s=0.2) as c,
    ):
        try:
            await c.post(
                f"https://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "messages": MESSAGES, "max_tokens": 5},
                headers={"X-Loom-Pod-Token": POD_TOKEN},
                extensions={"sni_hostname": SERVER_NAME},
            )
        except httpx.HTTPError as e:
            return e
    return None


async def test_a_pod_that_does_not_answer_hits_the_read_timeout(certs: Certs) -> None:
    assert isinstance(await _read_timeout(certs), httpx.ReadTimeout)


def test_a_pod_that_does_not_answer_hits_the_read_timeout_under_uvloop(certs: Certs) -> None:
    assert isinstance(uvloop.run(_read_timeout(certs)), httpx.ReadTimeout)


async def _failure(certs: Certs, port: int, *, rogue: bool = False) -> httpx.HTTPError:
    async with asyncio.timeout(BOUND_S), client(gateway_tls(certs, rogue=rogue)) as c:
        try:
            await c.get(
                f"https://127.0.0.1:{port}/health",
                headers={"X-Loom-Pod-Token": POD_TOKEN},
                extensions={"sni_hostname": SERVER_NAME},
            )
        except httpx.HTTPError as e:
            return e
    raise AssertionError("the request succeeded")


async def _refused(certs: Certs, port: int) -> httpx.HTTPError:
    return await _failure(certs, port)


def _check_refused(e: httpx.HTTPError) -> None:
    assert type(e).__name__ == "ConnectError"
    f = describe(e)
    assert f.tls is None and f.trust is False, f
    assert "ConnectionRefusedError" in f.reason, f.reason


async def test_a_refused_connect_is_a_connect_error(certs: Certs) -> None:
    _check_refused(await _refused(certs, refused_port()))


def test_a_refused_connect_is_a_connect_error_under_uvloop(certs: Certs) -> None:
    _check_refused(uvloop.run(_refused(certs, refused_port())))


def untrusted_files(directory: Path) -> tuple[Path, Path]:
    """A pod server certificate (SAN mock-pod-1, 127.0.0.1) from a CA nobody trusts."""
    leaf = issue(new_ca("loom-net-untrusted"), server=True)
    directory.mkdir(parents=True, exist_ok=True)
    crt, key = directory / "untrusted.crt", directory / "untrusted.key"
    crt.write_bytes(leaf.cert_pem())
    key.write_bytes(leaf.key_pem())
    return crt, key


async def _untrusted(certs: Certs, files: tuple[Path, Path]) -> httpx.HTTPError:
    crt, key = files
    async with serve(
        FakeEngine("untrusted").app(),
        ssl_certfile=str(crt),
        ssl_keyfile=str(key),
        ssl_ca_certs=str(certs.ca),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
    ) as port:
        return await _failure(certs, port)


def _check_untrusted(e: httpx.HTTPError) -> None:
    assert type(e).__name__ == "ConnectError"
    f = describe(e)
    assert f.tls == "verify_failed" and f.tls_reason == "CERTIFICATE_VERIFY_FAILED", f
    assert f.trust is True, f


async def test_an_untrusted_pod_certificate_is_a_trust_failure(
    certs: Certs, tmp_path: Path
) -> None:
    _check_untrusted(await _untrusted(certs, untrusted_files(tmp_path)))


def test_an_untrusted_pod_certificate_is_a_trust_failure_under_uvloop(
    certs: Certs, tmp_path: Path
) -> None:
    _check_untrusted(uvloop.run(_untrusted(certs, untrusted_files(tmp_path))))


async def _rogue_client(certs: Certs) -> tuple[httpx.HTTPError, int]:
    engine = FakeEngine("strict")
    async with serve(engine.app(), **mtls_server_config(certs)) as port:
        return await _failure(certs, port, rogue=True), len(engine.requests)


def _check_rogue(result: tuple[httpx.HTTPError, int]) -> None:
    """TLS 1.3: the pod refuses the client certificate after the client's side of the
    handshake has completed, so the failure comes with the first read (the alert, or a
    reset if the pod's close overtakes it). Whether the alert is read first depends on
    the kernel, so only the failure itself is checked here; the alert's classification
    is checked above (test_a_lost_connection_raises_read_error_around_its_cause)."""
    e, requests = result
    assert isinstance(e, httpx.TransportError), e
    assert requests == 0  # nothing reached the engine


async def test_a_pod_that_refuses_the_client_certificate_fails_the_request(
    certs: Certs,
) -> None:
    _check_rogue(await _rogue_client(certs))


def test_a_pod_that_refuses_the_client_certificate_fails_the_request_under_uvloop(
    certs: Certs,
) -> None:
    _check_rogue(uvloop.run(_rogue_client(certs)))


PAUSE_TOTAL = 8 * 1024 * 1024  # bytes the sender sends: 32 times the high-water mark
# What may sit in a connection's buffer at most: the mark, plus the one delivery that
# crossed it. The loop's SSL transport delivers what it decrypted from its own read
# buffer at once (asyncio's and uvloop's: 256 KiB by default, plus one socket read of up
# to 256 KiB); 1 MiB bounds that with room, and stays far below PAUSE_TOTAL.
PAUSE_BOUND = READ_HIGH_WATER + 1024 * 1024


def _pattern(n: int) -> bytes:
    return bytes(range(256)) * (n // 256)


class _Sender:
    """A TLS server in a thread (blocking sockets): sends PAUSE_TOTAL bytes to the one
    client it accepts, then the FIN, and reads until the client's close."""

    def __init__(self, certs: Certs) -> None:
        self.ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(certs.ca))
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self.ctx.verify_mode = ssl.CERT_REQUIRED
        self.ctx.load_cert_chain(str(certs.server_cert), str(certs.server_key))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))  # kept open: the server's listener
        self.sock.listen(1)
        self.port: int = self.sock.getsockname()[1]
        self.errors: list[BaseException] = []
        self.thread = threading.Thread(target=self._run, name="sender", daemon=True)

    def __enter__(self) -> _Sender:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)  # wakes the accept if nobody came
        self.sock.close()
        self.thread.join(BOUND_S)

    def _run(self) -> None:
        try:
            raw, _ = self.sock.accept()
        except OSError:
            return
        raw.settimeout(BOUND_S)
        try:
            conn = self.ctx.wrap_socket(raw, server_side=True)
        except OSError as e:  # ssl.SSLError included
            self.errors.append(e)
            raw.close()
            return
        with conn:
            try:
                conn.sendall(_pattern(PAUSE_TOTAL))
                conn.shutdown(socket.SHUT_WR)  # the end (no close_notify, as a cut pod)
            except OSError as e:
                self.errors.append(e)
                return
            with contextlib.suppress(OSError):  # the client's close: a FIN or a reset
                while conn.recv(65536):
                    pass


async def _paused_reads(certs: Certs, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    peak = 0
    paused = asyncio.Event()
    received = _Conn.data_received

    def watched(self: _Conn, data: bytes) -> None:
        nonlocal peak
        was = self.reading_paused
        received(self, data)
        peak = max(peak, self.size)
        if self.reading_paused and not was:
            paused.set()

    monkeypatch.setattr(_Conn, "data_received", watched)
    meter = ReadsPerTurn()
    with _Sender(certs) as sender:
        async with asyncio.timeout(BOUND_S):
            tcp = await LoopBackend().connect_tcp("127.0.0.1", sender.port, timeout=BOUND_S)
            stream = await tcp.start_tls(
                gateway_tls(certs), server_hostname=SERVER_NAME, timeout=BOUND_S
            )
            assert isinstance(stream, LoopStream)
            await paused.wait()  # nothing read yet: the buffer passed the mark
            at_pause = stream._conn.size
            got = bytearray()
            with meter:
                while chunk := await stream.read(65536, timeout=BOUND_S):
                    meter.add(len(chunk))
                    got += chunk
            await stream.aclose()
    return {
        "at_pause": at_pause,
        "peak": peak,
        "all_bytes": bytes(got) == _pattern(PAUSE_TOTAL),
        "received": len(got),
        "most_per_turn": meter.most,
        "sender_errors": sender.errors,
    }


def _check_paused_reads(r: dict[str, Any]) -> None:
    assert r["sender_errors"] == []
    assert READ_HIGH_WATER < r["at_pause"] <= PAUSE_BOUND, r
    # Paused while the reader did not read, so the rest stayed out of the connection's
    # buffer; resumed as it read: every byte arrived, in order.
    assert r["peak"] <= PAUSE_BOUND, r
    assert r["received"] == PAUSE_TOTAL and r["all_bytes"], r
    # The reader started on a buffer of more than READ_HIGH_WATER and still gave up the
    # loop at least every READ_TURN_BYTES.
    assert 0 < r["most_per_turn"] <= READ_TURN_BYTES, r


async def test_a_reader_that_stops_reading_bounds_the_buffer_on_a_real_connection(
    certs: Certs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause and resume of the fake-transport test above, on a real mTLS connection:
    a sender of 8 MiB then a TCP end with no close_notify, a reader that reads nothing
    until the transport has paused. The connection's buffer never holds more than
    PAUSE_BOUND; then every byte is read, in order, before the end. (Under uvloop, with
    the TLS transport paused instead of the TCP one, 32-48 KiB went missing in 17 of 20
    runs: uvloop's SSL protocol drops what it holds at a TCP end; see upstream_net.)"""
    _check_paused_reads(await _paused_reads(certs, monkeypatch))


def test_a_reader_that_stops_reading_bounds_the_buffer_on_a_real_connection_under_uvloop(
    certs: Certs, monkeypatch: pytest.MonkeyPatch
) -> None:
    _check_paused_reads(uvloop.run(_paused_reads(certs, monkeypatch)))


async def test_connect_timeout_is_a_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TCP connect that does not finish within the connect timeout."""
    loop = asyncio.get_running_loop()
    hang = asyncio.Event()

    async def never(*args: Any, **kwargs: Any) -> Any:
        await hang.wait()

    monkeypatch.setattr(loop, "create_connection", never)
    with pytest.raises(httpcore.ConnectTimeout):
        await LoopBackend().connect_tcp("127.0.0.1", 9, timeout=0.01)


# ------------------------------------------------------------------ the gateway's pool


async def test_the_gateway_upstream_pool_runs_on_the_loop_backend(stack: Any) -> None:
    client_ = stack.openai(await stack.tenant())
    await client_.chat.completions.create(model=stack.small, messages=MESSAGES, max_tokens=5)
    transport = stack.gateway.client._transport
    assert isinstance(transport, ReloadingTransport) and transport._gen.transport is not None
    pool = transport._gen.transport._pool
    assert isinstance(pool._network_backend, LoopBackend)
    assert pool._socket_options == upstream_socket_options()
    [conn] = pool.connections
    assert isinstance(conn._connection._network_stream, LoopStream)  # type: ignore[attr-defined]
