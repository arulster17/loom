"""The pod proxy and an engine that resets a reused keep-alive connection.

The case these tests reproduce: the pod proxy reuses a kept-alive engine connection, and
the engine closes it while the proxy's request sits in the engine's socket buffer,
unread. Closing a socket with unread data makes the kernel send a TCP reset, not a clean
close. Up to release 2bf3a65 the proxy then answers 502 `upstream_unavailable` and logs
`engine unreachable: ReadError: `.

The owner's answer of 2026-12-12 to question 8 of the direct-path decision: "8. The pod
proxy's 502: fix it in the next release." The terms: a free CI test makes the 502 first,
on the unfixed code, and the fix stops the case that test reproduces. What caused the
three 502s of the probe pod of 2026-12-11 (release 2bf3a65) is not measured; these tests
reproduce one case only.

`RawEngine` is a stand-in engine on blocking sockets. Its plan maps (connection no.,
request no.), both counted from 1 in accept and arrival order, to what it does with that
request: `serve` (the default) reads it and answers 200 `{"ok":true}`, keeping the
connection; `reset_unread` waits, with MSG_PEEK only, until the whole request is in its
buffer, then closes with SO_LINGER 0 without reading it (a reset); `close_after_read`
reads the whole request, then closes normally with no answer (a clean close);
`serve_stream` answers 200 with a chunked event stream; `head_then_reset` answers a
response head and part of the body, waits for the test's `go`, then resets;
`read_then_hang` reads the request and never answers. Every proxy here allows one engine
connection (`max_upstream_connections=1`), so a second request must wait for the first
one's connection and reuse it: the reuse is forced, not timed.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from podproxy_testlib import gateway_client, pod_ext, token

from loom_platform import testing_ports
from loom_podproxy.proxy import CAUSE_DEPTH, _reset_cause

CHAT = "/v1/chat/completions"
SERVE = "serve"
RESET_UNREAD = "reset_unread"
CLOSE_AFTER_READ = "close_after_read"
SERVE_STREAM = "serve_stream"
HEAD_THEN_RESET = "head_then_reset"
READ_THEN_HANG = "read_then_hang"
RETRY_LINE = "engine reset a connection before the response head was complete"
UNREACHABLE = "engine unreachable"
OK_BODY = b'{"ok":true}'
OK_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"content-type: application/json\r\n"
    b"content-length: %d\r\n"
    b"\r\n%s" % (len(OK_BODY), OK_BODY)
)
EVENTS = [b'data: {"n":%d}\n\n' % n for n in range(3)] + [b"data: [DONE]\n\n"]
STREAM_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"content-type: text/event-stream\r\n"
    b"transfer-encoding: chunked\r\n"
    b"\r\n" + b"".join(b"%x\r\n%s\r\n" % (len(e), e) for e in EVENTS) + b"0\r\n\r\n"
)
PARTIAL_BODY = b"0123456789"
PARTIAL_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"content-type: application/json\r\n"
    b"content-length: 100\r\n"
    b"\r\n" + PARTIAL_BODY
)
# struct linger: two ints on Linux and macOS, two unsigned shorts on Windows.
LINGER_ZERO = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
WAIT_S = 10.0  # bound on any one wait in the stand-in; only stops a hang
POLL_S = 0.05  # socket timeout, so the stand-in's threads see the stop flag


def chat_body(n: int) -> bytes:
    return b'{"messages":[{"role":"user","content":"hi"}],"stream":false,"marker":%d}' % n


def parse_request(buf: bytes) -> tuple[int, dict[str, Any]] | None:
    """(length in bytes, request) when `buf` starts with a whole request, else None."""
    end = buf.find(b"\r\n\r\n")
    if end < 0:
        return None
    lines = buf[:end].decode("latin-1").split("\r\n")
    method, path, _ = lines[0].split(" ", 2)
    length = 0
    for line in lines[1:]:
        name, _, value = line.partition(":")
        name = name.strip().lower()
        if name == "transfer-encoding":
            raise AssertionError(f"the stand-in reads Content-Length bodies only: {line!r}")
        if name == "content-length":
            length = int(value.strip())
    total = end + 4 + length
    if len(buf) < total:
        return None
    return total, {"method": method, "path": path, "body": buf[end + 4 : total]}


class RawEngine:
    """A scripted HTTP/1.1 engine on blocking sockets: one thread accepts, one thread per
    connection. Records connections accepted, each request it read and each reset it made;
    every record is written before the stand-in answers or closes."""

    def __init__(self, plan: dict[tuple[int, int], str]) -> None:
        self.plan = dict(plan)
        self.connections = 0
        self.requests: list[dict[str, Any]] = []
        self.resets: list[dict[str, Any]] = []
        self.errors: list[str] = []
        # Connections the proxy closed (the stand-in read end of stream on them).
        self.peer_closed: list[int] = []
        # `head_then_reset` resets only once this is set (by the test).
        self.go = threading.Event()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(POLL_S)
        self.port: int = self._listener.getsockname()[1]
        self._acceptor = threading.Thread(target=self._accept_loop, daemon=True)
        self._acceptor.start()

    def record(self) -> str:
        with self._lock:
            return (
                f"connections={self.connections} requests={self.requests!r} "
                f"resets={self.resets!r} peer_closed={self.peer_closed!r} "
                f"errors={self.errors!r}"
            )

    def stop(self) -> None:
        self._stop.set()
        self._acceptor.join(WAIT_S)
        with self._lock:
            threads = list(self._threads)
            conns = list(self._conns)
        for thread in threads:
            thread.join(WAIT_S)
        for conn in conns:
            conn.close()
        self._listener.close()

    def _error(self, text: str) -> None:
        with self._lock:
            self.errors.append(text)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError as e:
                if not self._stop.is_set():
                    self._error(f"accept failed: {e!r}")
                return
            conn.settimeout(POLL_S)
            with self._lock:
                self.connections += 1
                thread = threading.Thread(
                    target=self._connection, args=(conn, self.connections), daemon=True
                )
                self._conns.append(conn)
                self._threads.append(thread)
            thread.start()

    def _recv(self, conn: socket.socket, flags: int = 0) -> bytes | None:
        """Data (b"" at end of stream), or None once the stop flag is set."""
        while not self._stop.is_set():
            try:
                return conn.recv(65536, flags)
            except TimeoutError:
                continue
        return None

    def _connection(self, conn: socket.socket, conn_no: int) -> None:
        buf = b""
        req_no = 0
        try:
            while not self._stop.is_set():
                req_no += 1
                action = self.plan.get((conn_no, req_no), SERVE)
                if action == RESET_UNREAD:
                    self._reset_unread(conn, conn_no, req_no)
                    return
                deadline: float | None = None
                while (parsed := parse_request(buf)) is None:
                    if buf and deadline is None:
                        deadline = time.monotonic() + WAIT_S
                    if deadline is not None and time.monotonic() > deadline:
                        self._error(f"request {conn_no}.{req_no} incomplete after {WAIT_S}s")
                        return
                    data = self._recv(conn)
                    if not data:  # the proxy closed the connection, or the test stops
                        if data == b"":
                            with self._lock:
                                self.peer_closed.append(conn_no)
                        return
                    buf += data
                total, request = parsed
                buf = buf[total:]
                with self._lock:
                    self.requests.append({"conn": conn_no, "req": req_no, **request})
                if action == CLOSE_AFTER_READ:
                    conn.close()  # a clean close: FIN, nothing unread, no answer
                    return
                if action == HEAD_THEN_RESET:
                    self._head_then_reset(conn)
                    return
                if action == READ_THEN_HANG:
                    while (data := self._recv(conn)) is not None and data:
                        pass  # never answer; return once the proxy closes or the test stops
                    return
                conn.sendall(STREAM_RESPONSE if action == SERVE_STREAM else OK_RESPONSE)
        except OSError as e:
            if not self._stop.is_set():
                self._error(f"connection {conn_no} request {req_no}: {e!r}")

    def _reset_unread(self, conn: socket.socket, conn_no: int, req_no: int) -> None:
        """Wait until the whole request is buffered, without reading it, then reset."""
        deadline: float | None = None
        while True:
            data = self._recv(conn, socket.MSG_PEEK)
            if not data:  # the proxy closed first, or the test stops: no reset made
                return
            parsed = parse_request(data)
            if parsed is not None:
                break
            if deadline is None:
                deadline = time.monotonic() + WAIT_S
            if time.monotonic() > deadline:
                self._error(f"request {conn_no}.{req_no} incomplete after {WAIT_S}s")
                return
            time.sleep(0.001)
        total, request = parsed
        with self._lock:
            self.resets.append(
                {
                    "conn": conn_no,
                    "req": req_no,
                    **request,
                    "peeked_bytes": len(data),
                    "request_bytes": total,
                }
            )
        # Unread data alone makes close() send a reset; linger 0 makes it certain.
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_ZERO)
        conn.close()

    def _head_then_reset(self, conn: socket.socket) -> None:
        """A response head and part of its body, then, once the test sets `go`, a reset."""
        conn.sendall(PARTIAL_RESPONSE)
        deadline = time.monotonic() + WAIT_S
        while not self.go.wait(POLL_S):
            if self._stop.is_set():
                return
            if time.monotonic() > deadline:
                self._error(f"go not set after {WAIT_S}s")
                return
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_ZERO)
        conn.close()


@pytest.fixture
def raw_engine() -> Iterator[Callable[..., RawEngine]]:
    """`raw_engine(plan)` -> a started RawEngine, stopped after the test."""
    engines: list[RawEngine] = []

    def start(plan: dict[tuple[int, int], str] | None = None) -> RawEngine:
        engine = RawEngine(plan or {})
        engines.append(engine)
        return engine

    yield start
    for engine in engines:
        engine.stop()


def proxy_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "loom_podproxy" and r.levelno >= logging.WARNING
    ]


def state(r: httpx.Response, caplog: pytest.LogCaptureFixture, engine: RawEngine | None) -> str:
    """What an assertion message shows: the answer, the proxy's warnings, the engine's
    record."""
    out = f"\nstatus={r.status_code} body={r.content!r}\nproxy warnings={proxy_lines(caplog)!r}"
    if engine is not None:
        out += f"\nengine: {engine.record()}"
    return out


async def send(
    http: httpx.AsyncClient, certs: Any, method: str, path: str, body: bytes | None
) -> httpx.Response:
    headers = {"X-Loom-Pod-Token": token(certs)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return await http.request(method, path, content=body, headers=headers, extensions=pod_ext())


def read(conn: int, req: int, method: str, path: str, body: bytes | None) -> dict[str, Any]:
    return {"conn": conn, "req": req, "method": method, "path": path, "body": body or b""}


ROUTES = [
    pytest.param("POST", CHAT, chat_body(1), chat_body(2), id="chat"),
    pytest.param("GET", "/health", None, None, id="health"),
]


@pytest.mark.parametrize(("method", "path", "body1", "body2"), ROUTES)
async def test_engine_reset_on_reused_connection_is_sent_again(
    certs, raw_engine, start_proxy, caplog, method, path, body1, body2
):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 2): RESET_UNREAD})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        first = await send(http, certs, method, path, body1)
        second = await send(http, certs, method, path, body2)
    why = state(second, caplog, engine)

    # Before the fix and after it: request 1 was served on connection 1, and the engine
    # reset that connection, reused, with all of request 2 in its buffer, unread.
    assert first.status_code == 200 and first.content == OK_BODY, state(first, caplog, engine)
    assert engine.requests[:1] == [read(1, 1, method, path, body1)], why
    assert len(engine.resets) == 1, why
    reset = engine.resets[0]
    assert (reset["conn"], reset["req"]) == (1, 2), why
    assert {k: reset[k] for k in ("method", "path", "body")} == {
        "method": method,
        "path": path,
        "body": body2 or b"",
    }, why
    assert reset["peeked_bytes"] == reset["request_bytes"], why

    # The client gets the engine's answer, from request 2 sent once more on a new
    # connection and read there exactly once.
    assert second.status_code == 200 and second.content == OK_BODY, why
    assert engine.connections == 2, why
    assert engine.requests == [
        read(1, 1, method, path, body1),
        read(2, 1, method, path, body2),
    ], why
    lines = proxy_lines(caplog)
    retries = [line for line in lines if line.startswith(RETRY_LINE)]
    assert len(retries) == 1, why
    assert "ConnectionResetError" in retries[0] or "BrokenPipeError" in retries[0], why
    assert retries[0].endswith(f"; sending {method} {path} once more on a new connection"), why
    assert not [line for line in lines if UNREACHABLE in line], why
    assert engine.errors == [], why


async def test_second_reset_answers_502_and_stops(certs, raw_engine, start_proxy, caplog):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 2): RESET_UNREAD, (2, 1): RESET_UNREAD})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        first = await send(http, certs, "POST", CHAT, chat_body(1))
        second = await send(http, certs, "POST", CHAT, chat_body(2))
    why = state(second, caplog, engine)

    assert first.status_code == 200 and first.content == OK_BODY, state(first, caplog, engine)
    assert second.status_code == 502, why
    assert second.json()["error"]["code"] == "upstream_unavailable", why
    assert second.headers.get("connection") == "close", why
    assert engine.connections == 2, why
    assert [(x["conn"], x["req"]) for x in engine.resets] == [(1, 2), (2, 1)], why
    assert engine.requests == [read(1, 1, "POST", CHAT, chat_body(1))], why  # request 2: never
    lines = proxy_lines(caplog)
    retries = [i for i, line in enumerate(lines) if line.startswith(RETRY_LINE)]
    unreachable = [i for i, line in enumerate(lines) if UNREACHABLE in line]
    assert len(retries) == 1 and len(unreachable) == 1, why
    assert retries[0] < unreachable[0], why
    assert lines[unreachable[0]] == "engine unreachable: ReadError: ", why
    assert engine.errors == [], why


async def test_clean_close_after_read_is_not_sent_again(certs, raw_engine, start_proxy, caplog):
    """A clean close after the engine read the request: it may have acted on it, so the
    proxy must not send it again."""
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 2): CLOSE_AFTER_READ})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        first = await send(http, certs, "POST", CHAT, chat_body(1))
        second = await send(http, certs, "POST", CHAT, chat_body(2))
    why = state(second, caplog, engine)

    assert first.status_code == 200 and first.content == OK_BODY, state(first, caplog, engine)
    assert second.status_code == 502, why
    assert second.json()["error"]["code"] == "upstream_unavailable", why
    assert engine.connections == 1, why
    assert engine.resets == [], why
    assert engine.requests == [
        read(1, 1, "POST", CHAT, chat_body(1)),
        read(1, 2, "POST", CHAT, chat_body(2)),
    ], why
    lines = proxy_lines(caplog)
    assert [line for line in lines if UNREACHABLE in line] == [
        "engine unreachable: RemoteProtocolError: Server disconnected without sending a response."
    ], why
    assert not [line for line in lines if line.startswith(RETRY_LINE)], why
    assert engine.errors == [], why


async def test_refused_engine_is_not_sent_again(certs, start_proxy, caplog):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    _, port = await start_proxy(testing_ports.refused_port(), max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        r = await send(http, certs, "POST", CHAT, chat_body(1))
    why = state(r, caplog, None)

    assert r.status_code == 502, why
    assert r.json()["error"]["code"] == "upstream_unavailable", why
    lines = proxy_lines(caplog)
    unreachable = [line for line in lines if UNREACHABLE in line]
    assert len(unreachable) == 1, why
    assert unreachable[0].startswith("engine unreachable: ConnectError"), why
    assert not [line for line in lines if line.startswith(RETRY_LINE)], why


async def test_normal_requests_keep_one_engine_connection(certs, raw_engine, start_proxy, caplog):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine()
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        answers = [await send(http, certs, "POST", CHAT, chat_body(n)) for n in range(1, 6)]
    why = "".join(state(r, caplog, engine) for r in answers)

    assert [(r.status_code, r.content) for r in answers] == [(200, OK_BODY)] * 5, why
    assert engine.connections == 1, why
    assert engine.requests == [read(1, n, "POST", CHAT, chat_body(n)) for n in range(1, 6)], why
    assert engine.resets == [], why
    lines = proxy_lines(caplog)
    assert not [line for line in lines if line.startswith(RETRY_LINE)], why
    assert not [line for line in lines if UNREACHABLE in line], why
    assert engine.errors == [], why


async def wait_for(check: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while not check():
        assert time.monotonic() < deadline, what
        await asyncio.sleep(0.01)


async def test_reset_on_a_new_connection_is_sent_again(certs, raw_engine, start_proxy, caplog):
    """No check of whether the connection was reused (that would cost every request): a
    reset on a never-used connection is the same evidence and gets the same one retry. The
    retry's connection is closed after use."""
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 1): RESET_UNREAD})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    async with gateway_client(certs, port) as http:
        r = await send(http, certs, "POST", CHAT, chat_body(1))
    why = state(r, caplog, engine)

    assert r.status_code == 200 and r.content == OK_BODY, why
    assert [(x["conn"], x["req"]) for x in engine.resets] == [(1, 1)], why
    assert engine.connections == 2, why
    assert engine.requests == [read(2, 1, "POST", CHAT, chat_body(1))], why
    lines = proxy_lines(caplog)
    assert len([line for line in lines if line.startswith(RETRY_LINE)]) == 1, why
    assert not [line for line in lines if UNREACHABLE in line], why
    await wait_for(lambda: 2 in engine.peer_closed, f"retry connection kept open{why}")
    assert engine.errors == [], why


async def test_streamed_request_reset_is_sent_again(certs, raw_engine, start_proxy, caplog):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 2): RESET_UNREAD, (2, 1): SERVE_STREAM})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    body = b'{"messages":[{"role":"user","content":"hi"}],"stream":true}'
    headers = {"X-Loom-Pod-Token": token(certs), "Content-Type": "application/json"}
    async with gateway_client(certs, port) as http:
        first = await send(http, certs, "POST", CHAT, chat_body(1))
        async with http.stream(
            "POST", CHAT, content=body, headers=headers, extensions=pod_ext()
        ) as second:
            streamed = b"".join([chunk async for chunk in second.aiter_raw()])
    why = (
        f"\nstatus={second.status_code} streamed={streamed!r}"
        f"\nproxy warnings={proxy_lines(caplog)!r}\nengine: {engine.record()}"
    )

    assert first.status_code == 200 and first.content == OK_BODY, why
    assert second.status_code == 200, why
    assert second.headers.get("content-type") == "text/event-stream", why
    assert streamed == b"".join(EVENTS), why
    assert [(x["conn"], x["req"]) for x in engine.resets] == [(1, 2)], why
    assert engine.connections == 2, why
    assert engine.requests == [
        read(1, 1, "POST", CHAT, chat_body(1)),
        read(2, 1, "POST", CHAT, body),
    ], why
    lines = proxy_lines(caplog)
    assert len([line for line in lines if line.startswith(RETRY_LINE)]) == 1, why
    assert not [line for line in lines if UNREACHABLE in line], why
    await wait_for(lambda: 2 in engine.peer_closed, f"retry connection kept open{why}")
    assert engine.errors == [], why


async def test_reset_after_the_response_head_is_not_sent_again(
    certs, raw_engine, start_proxy, caplog
):
    """Once the engine's response head has arrived, the head has gone to the client and the
    engine has read the request: a reset then drops the client, never a second send."""
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 1): HEAD_THEN_RESET})
    _, port = await start_proxy(engine.port, max_upstream_connections=1)
    headers = {"X-Loom-Pod-Token": token(certs), "Content-Type": "application/json"}
    async with (
        gateway_client(certs, port) as http,
        http.stream("POST", CHAT, content=chat_body(1), headers=headers, extensions=pod_ext()) as r,
    ):
        status = r.status_code
        engine.go.set()  # the head reached the client: now the engine resets
        with pytest.raises(httpx.TransportError):
            await r.aread()
    why = f"\nstatus={status}\nproxy warnings={proxy_lines(caplog)!r}\nengine: {engine.record()}"

    assert status == 200, why
    assert engine.connections == 1, why
    assert engine.requests == [read(1, 1, "POST", CHAT, chat_body(1))], why
    lines = proxy_lines(caplog)
    assert [line for line in lines if line.startswith("engine lost mid-response")] == [
        "engine lost mid-response: ReadError: "
    ], why
    assert not [line for line in lines if line.startswith(RETRY_LINE)], why
    assert not [line for line in lines if UNREACHABLE in line], why
    assert engine.errors == [], why


async def test_read_timeout_is_not_sent_again(certs, raw_engine, start_proxy, caplog):
    caplog.set_level(logging.WARNING, logger="loom_podproxy")
    engine = raw_engine({(1, 1): READ_THEN_HANG})
    _, port = await start_proxy(
        engine.port, max_upstream_connections=1, upstream_read_timeout_s=0.5
    )
    async with gateway_client(certs, port) as http:
        r = await send(http, certs, "POST", CHAT, chat_body(1))
    why = state(r, caplog, engine)

    assert r.status_code == 502, why
    assert r.json()["error"]["code"] == "upstream_unavailable", why
    assert engine.connections == 1, why
    assert engine.requests == [read(1, 1, "POST", CHAT, chat_body(1))], why
    lines = proxy_lines(caplog)
    assert [line for line in lines if UNREACHABLE in line] == [
        "engine unreachable: ReadTimeout: "
    ], why
    assert not [line for line in lines if line.startswith(RETRY_LINE)], why
    assert engine.errors == [], why


def chain(*links: BaseException) -> BaseException:
    """links[0] raised from links[1], raised from links[2], ..."""
    for top, below in itertools.pairwise(links):
        top.__cause__ = below
    return links[0]


def pool_chain(reset: BaseException) -> httpx.HTTPError:
    """The chain httpx and httpcore build for a reset on a read, with the link httpcore's
    pool cuts (`raise exc from None`: no `__cause__`, the `__context__` kept)."""
    import anyio
    import httpcore

    core = httpcore.ReadError("")
    broken = chain(anyio.BrokenResourceError(), reset)
    core.__context__ = broken
    core.__suppress_context__ = True
    top = httpx.ReadError("")
    top.__cause__ = core
    return top


@pytest.mark.parametrize("cls", [ConnectionResetError, BrokenPipeError])
def test_reset_cause_finds_a_reset_or_broken_pipe(cls):
    reset = cls(104, "Connection reset by peer")
    assert _reset_cause(pool_chain(reset)) is reset
    assert _reset_cause(chain(httpx.ReadError(""), reset)) is reset


@pytest.mark.parametrize(
    "err",
    [
        pytest.param(lambda: httpx.ReadError(""), id="read-error-no-cause"),
        pytest.param(lambda: pool_chain(OSError(5, "I/O error")), id="read-error-other-oserror"),
        pytest.param(lambda: pool_chain(ConnectionAbortedError(103, "aborted")), id="aborted"),
        pytest.param(
            lambda: chain(httpx.RemoteProtocolError("x"), ConnectionResetError()),
            id="remote-protocol-error",
        ),
        pytest.param(
            lambda: chain(httpx.ReadTimeout("x"), ConnectionResetError()), id="read-timeout"
        ),
        pytest.param(
            lambda: chain(httpx.ConnectError("x"), ConnectionResetError()), id="connect-error"
        ),
        pytest.param(lambda: chain(httpx.WriteError("x"), BrokenPipeError()), id="write-error"),
    ],
)
def test_reset_cause_ignores_everything_else(err):
    assert _reset_cause(err()) is None


def test_reset_cause_stops_after_its_depth():
    links: list[BaseException] = [httpx.ReadError("")]
    links += [OSError(5, "I/O error") for _ in range(CAUSE_DEPTH)]
    links.append(ConnectionResetError())
    assert _reset_cause(chain(*links)) is None
    assert _reset_cause(chain(*links[:1], *links[2:])) is links[-1]
