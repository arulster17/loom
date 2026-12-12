"""C10's direct path (`loom_devstack.m4_c10_direct`, docs/phase1-m4-spec.md §5, §9 Q10), the
script piped into the poolmgr container: the gateway's upstream body, a repetition and
the preflight against a local HTTP/1.1 SSE server (plain HTTP here: the TLS context is
the only part not run, and the token header, the server name and the timing are), the pid
file and the stop marker, and what it prints (never the token or a request's text).
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from loom_devstack import m4_c10_direct as direct

TOKEN = "podtoken-direct-secret"
KEY = "loom_sk_gatewaypathsecret"
SECRET_PROMPT = "the quick secret prompt text"


def _event(obj: Any) -> bytes:
    data = f"data: {json.dumps(obj)}\n\n".encode()
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


class Connection(asyncio.StreamReaderProtocol):
    """One connection the test server accepted: the stream protocol `asyncio.start_server`
    uses, plus a record of its transport and of its end. The server's protocol factory
    makes it when the connection is accepted (before `connection_made`, so before its
    handler task exists). `lost` is set when asyncio calls `connection_lost`, which it
    does when it closes the transport; its result is the connection's error, or None (a
    client's reset is a normal end here, not a failure)."""

    def __init__(self, handle: Any) -> None:
        super().__init__(asyncio.StreamReader(), handle)
        self.transport: asyncio.BaseTransport | None = None
        self.lost: asyncio.Future[Exception | None] = asyncio.get_running_loop().create_future()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport
        super().connection_made(transport)

    def connection_lost(self, exc: Exception | None) -> None:
        try:
            super().connection_lost(exc)
        finally:
            # Once: after the proactor's failed close (see `Server._shutdown`) the transport
            # still counts the connection as not lost, and an abort() calls this again.
            if not self.lost.done():
                self.lost.set_result(exc)


class Server:
    """An HTTP/1.1 server on 127.0.0.1 in its own thread: chat streams with usage on
    every chunk, `[DONE]`, the chunked terminator, keep-alive. `refuse_salt` answers 400
    to a body with `cache_salt`. Records every accepted connection (`connections`, from
    its acceptance), each handler task, the headers and the bodies; `accepted` counts the
    handlers that started.

    Leaving the `with` block shuts it down completely: the listener closed, every
    handler finished (one still waiting on its connection, as a kept-alive one whose
    client has gone but whose EOF the loop has not yet delivered, is cancelled, and its
    `finally` closes the connection), every accepted connection's `connection_lost` run
    (asyncio's close of its transport), the loop closed and the thread ended. A failed
    start fails `__enter__` at once with its error. A thread that has not ended, a failure
    of the server thread (its shutdown or the loop's close included) or a handler that
    died of an unexpected exception fails the test in `__exit__`, unless the block already
    raised (that exception is the test's failure and goes on unchanged)."""

    def __init__(self, *, refuse_salt: bool = False, request_ids: bool = False) -> None:
        self.refuse_salt = refuse_salt
        self.request_ids = request_ids  # answer `X-Loom-Request-Id: gw-<n>`, as the gateway
        self.accepted = 0
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.connections: list[Connection] = []  # one per accepted connection
        self.handlers: list[asyncio.Task[None]] = []  # one per handler that started
        self.error: BaseException | None = None  # the server thread's first failure
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.port = 0
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Server:
        self.thread.start()
        assert self.ready.wait(10), "the test server did not start"
        if self.error is not None:  # the server did not start; the thread is ending
            self.thread.join(10)
            raise self.error
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        # A closed loop here means the server thread already failed: its error is raised
        # below, after the join.
        with contextlib.suppress(RuntimeError):
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        if exc_type is not None:
            return  # the block's own exception is the test's failure
        assert not self.thread.is_alive(), "the test server's loop did not shut down"
        if self.error is not None:
            raise self.error
        failed = [t.exception() for t in self.handlers if not t.cancelled() and t.exception()]
        assert not failed, f"a connection handler failed: {failed!r}"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _connection(self) -> Connection:
        conn = Connection(self._handle)
        self.connections.append(conn)
        return conn

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            server = self.loop.run_until_complete(
                self.loop.create_server(self._connection, "127.0.0.1", 0)
            )
            self.port = server.sockets[0].getsockname()[1]
            self.ready.set()
            self.loop.run_forever()
            self.loop.run_until_complete(self._shutdown(server))
        except BaseException as e:  # raised by __enter__ or __exit__ in the test's thread
            self.error = e
        finally:
            self.ready.set()  # a failed start is told at once, whatever follows
            try:
                self.loop.close()
            except BaseException as e:
                if self.error is None:  # an earlier failure stays the one raised
                    self.error = e
            finally:
                asyncio.set_event_loop(None)

    async def _shutdown(self, server: asyncio.Server) -> None:
        """Runs once `stop` has ended `run_forever`. Closes the listener. A handler may
        then be finished, or suspended in a read or a write (its wake-up possibly already
        due): each one not finished is cancelled and awaited, until no task is left (a
        connection accepted while stopping gets its handler late), so each ran its
        `finally` and closed its connection; a handler cancelled before its first step
        never ran it, and asyncio's callback for the cancelled task closes the transport
        instead. Then it waits for every accepted connection's `connection_lost`.

        Not `server.wait_closed()`: on Windows' proactor loop (Python 3.12), when a
        transport is closed after the client's reset arrived but before asyncio read it,
        its `shutdown()` raises ConnectionResetError after `connection_lost` and before
        the socket's close and the lowering of the server's count of open connections,
        so that wait never ends (and that socket stays open until the transport is
        finalized). A transport that never calls `connection_lost` keeps this wait, and
        the thread, running: `__exit__` fails on the thread."""
        server.close()
        me = asyncio.current_task()
        while pending := asyncio.all_tasks() - {me}:
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(*(c.lost for c in self.connections))

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted += 1
        me = asyncio.current_task()
        assert me is not None
        self.handlers.append(me)
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                hdrs = {}
                for line in head.split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                body = json.loads(await reader.readexactly(int(hdrs.get("content-length", 0))))
                self.headers.append(hdrs)
                self.bodies.append(body)
                if self.refuse_salt and "cache_salt" in body:
                    msg = b'{"error": {"message": "cache_salt"}}'
                    writer.write(
                        b"HTTP/1.1 400 Bad Request\r\ncontent-type: application/json\r\n"
                        + f"content-length: {len(msg)}\r\n\r\n".encode()
                        + msg
                    )
                    await writer.drain()
                    continue
                rid = f"x-loom-request-id: gw-{len(self.bodies)}\r\n" if self.request_ids else ""
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                    + rid.encode()
                    + b"transfer-encoding: chunked\r\n\r\n"
                )
                await asyncio.sleep(0.01)
                for i, text in enumerate(("a", "b", "c")):
                    usage = {"prompt_tokens": 5, "completion_tokens": i + 1,
                             "prompt_tokens_details": {"cached_tokens": 0}}  # fmt: skip
                    choice = {"index": 0, "delta": {"content": text},
                              "finish_reason": "stop" if i == 2 else None}  # fmt: skip
                    writer.write(_event({"choices": [choice], "usage": usage}))
                    await writer.drain()
                    await asyncio.sleep(0.002)
                data = b"data: [DONE]\n\n"
                writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            writer.close()


def request(i: int, endpoint: str = "chat") -> dict[str, Any]:
    payload: dict[str, Any] = (
        {"messages": [{"role": "user", "content": f"{SECRET_PROMPT} {i}"}], "max_tokens": 3}
        if endpoint == "chat"
        else {"prompt": f"{SECRET_PROMPT} {i}", "max_tokens": 3}
    )
    return {"request_id": f"r{i}", "endpoint": endpoint, "payload": payload,
            "expected_prompt_tokens": 5, "max_tokens": 3, "meta": {}}  # fmt: skip


def rep_data(url: str, n: int = 12, **over: Any) -> dict[str, Any]:
    d = {
        "url": url,
        "server_name": "pod1",
        "token": TOKEN,
        "model": "qwen3-8b",
        "requests": [request(i) for i in range(n)],
        "arrivals": [0.1 * i for i in range(n)],
        "duration_s": 0.1 * n + 0.05,
        "warmup_s": 0.3,
        "drain_timeout_s": 5.0,
        "request_timeout_s": 10.0,
        "max_inflight": 16,
        "rate_req_s": 10.0,
        "gpus": 1,
        "cache_salt": "0123456789abcdef",
        "start_at_unix": time.time(),
    }
    d.update(over)
    return d


RUN_ID = "c10-0123456789abcdef"

# Every import inside m4_c10_direct's functions, as (module, names of `from module import
# names`, or () for `import module`): the client's, done on first use so that a real run's
# pid file comes first. A full-suite session has them loaded at collection (the bench's
# tests import them); a session of this file alone does not, and on a fresh runner a first
# import also compiles the bytecode (about 2 s for loom_bench.loadgen.native, its numpy and
# scipy.stats, cold on a PC). `test_the_client_warm_up_is_every_lazy_import_of_the_module`
# keeps this list equal to the module's.
CLIENT_IMPORTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("httpx", ()),  # _transport_classes, build_transport
    ("loom_bench.client.openai_stream", ("CURRENT_RECORD",)),  # _transport_classes
    ("ssl", ()),  # tls_context
    ("loom_bench.client.openai_stream", ("PreparedRequest",)),  # prepared
    ("loom_bench.metrics.summary", ("summarize_run",)),  # outcome, _preflight
    ("loom_bench.stats", ("percentile",)),  # outcome
    ("loom_bench.loadgen.native", ("run_open_loop",)),  # _rep
    ("loom_bench.loadgen.native", ("run_closed_loop",)),  # _preflight
    ("loom_bench.client", ("openai_stream",)),  # preflight
    ("loom_bench.loadgen", ("native",)),  # preflight
)
# How far ahead a repetition test stamps `start_at_unix` (the driver: 20 s,
# DIRECT_START_LEAD_S): the run's own setup (its requests and its transport, whose TLS
# defaults load a CA bundle) falls inside it, and the run waits for its start.
START_LEAD_S = 0.5


def _load_the_client() -> None:
    """Does the client's lazy imports (`CLIENT_IMPORTS`, as the `import` statements do),
    then builds and closes the module's transport once: httpx imports httpcore (with h11,
    h2 and certifi) only when a transport is built, and loads the CA bundle then. So a
    test that times the client takes its first time after them and times the client, not
    a first import."""
    for module, names in CLIENT_IMPORTS:
        mod = importlib.import_module(module)
        for name in names:  # an attribute of the module, else its submodule (as `from`)
            if not hasattr(mod, name):
                importlib.import_module(f"{module}.{name}")
            getattr(mod, name)
    data = {"url": "http://127.0.0.1", "server_name": "pod1", "token": TOKEN}
    asyncio.run(direct.build_transport(data, 1).aclose())


# ---------------------------------------------------------------------------- the test server


@pytest.mark.parametrize("client_closes_first", [False, True])
def test_the_server_shuts_down_with_a_kept_alive_connection(client_closes_first: bool) -> None:
    """One request on a kept-alive connection, then the block ends with the connection
    still open (its handler waits for the next request, and nothing but the shutdown can
    end it) or just closed by the client (its handler may not have seen the EOF yet).
    Either way nothing of the server is left after the block: no handler pending to be
    destroyed later by the garbage collector on a closed loop, no connection open."""
    body = json.dumps(request(0)["payload"]).encode()
    with contextlib.ExitStack() as stack, Server() as srv:
        sock = stack.enter_context(socket.create_connection(("127.0.0.1", srv.port), 10))
        sock.sendall(
            b"POST /v1/chat/completions HTTP/1.1\r\nhost: pod1\r\n"
            + f"content-length: {len(body)}\r\n\r\n".encode()
            + body
        )
        got = b""
        while not got.endswith(b"data: [DONE]\n\n\r\n0\r\n\r\n"):
            chunk = sock.recv(65536)
            assert chunk, got
            got += chunk
        assert got.startswith(b"HTTP/1.1 200 OK\r\n")
        if client_closes_first:
            sock.close()
        # Leaving the block: the server shuts down first, then the stack closes the
        # client's socket (when it is still open).
    assert srv.accepted == len(srv.connections) == len(srv.handlers) == 1
    assert len(srv.bodies) == 1 and srv.bodies[0]["messages"]
    assert all(t.done() for t in srv.handlers), srv.handlers
    _assert_all_closed(srv)


def _assert_all_closed(srv: Server) -> None:
    """Every accepted connection lost, its transport closing and its socket closed (the
    client here never resets: see `Server._shutdown` for the proactor's reset case); the
    thread ended and the loop closed."""
    for c in srv.connections:
        assert c.lost.done() and c.transport is not None and c.transport.is_closing(), c
        assert c.transport.get_extra_info("socket").fileno() == -1, c.transport
    assert not srv.thread.is_alive() and srv.loop.is_closed()


def test_the_server_tells_a_failed_handler_and_keeps_the_blocks_own_failure() -> None:
    """A handler that died of an unexpected exception fails the test when the block ends
    (before, the loop only logged it); an exception raised in the block goes on unchanged,
    and the server still shuts down."""
    srv = Server()
    failed = r"a connection handler failed: \[AttributeError\("
    with pytest.raises(AssertionError, match=failed), srv:
        srv.headers = None  # type: ignore[assignment]  # the handler's append fails
        with socket.create_connection(("127.0.0.1", srv.port), 10) as sock:
            sock.sendall(b"POST / HTTP/1.1\r\ncontent-length: 2\r\n\r\n{}")
            assert sock.recv(1) == b""  # the failed handler's connection was closed
    assert srv.accepted == len(srv.connections) == len(srv.handlers) == 1
    _assert_all_closed(srv)
    own = KeyError("the block's own")
    with pytest.raises(KeyError) as raised, Server() as srv:
        raise own
    assert raised.value is own
    assert srv.connections == []
    _assert_all_closed(srv)


def test_the_server_tells_a_failed_start_and_a_failed_loop_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed start fails `__enter__` with its own error (not after the wait for the
    start, and not replaced by a later failure of the loop's close); a loop whose close
    failed after a good run fails `__exit__` with that error."""
    start_failed = OSError("the start failed")
    close_failed = RuntimeError("the loop's close failed")

    async def no_server(*args: Any, **kwargs: Any) -> asyncio.Server:
        raise start_failed

    def failing_close(real: Any) -> Any:
        def close() -> None:
            real()
            raise close_failed

        return close

    srv = Server()
    monkeypatch.setattr(srv.loop, "create_server", no_server)
    monkeypatch.setattr(srv.loop, "close", failing_close(srv.loop.close))
    with pytest.raises(OSError) as raised, srv:
        pytest.fail("the block ran without a server")
    assert raised.value is start_failed
    assert not srv.thread.is_alive() and srv.loop.is_closed()
    srv = Server()
    monkeypatch.setattr(srv.loop, "close", failing_close(srv.loop.close))
    with pytest.raises(RuntimeError) as raised_close, srv:
        pass
    assert raised_close.value is close_failed
    _assert_all_closed(srv)


# ---------------------------------------------------------------------------- the body


def test_upstream_payload_is_the_gateways_streamed_body() -> None:
    chat = {"model": "m", "messages": [], "max_tokens": 400, "max_completion_tokens": 300,
            "stream_options": {"include_usage": False}, "ignore_eos": True}  # fmt: skip
    out = direct.upstream_payload(chat, "chat", "salt")
    assert out["max_tokens"] == out["max_completion_tokens"] == 300
    assert out["stream"] is True and out["cache_salt"] == "salt" and out["ignore_eos"]
    assert out["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
    comp = direct.upstream_payload({"prompt": "x", "max_tokens": 7}, "completions")
    assert comp["max_tokens"] == 7 and "cache_salt" not in comp
    for bad, endpoint in (({"messages": []}, "chat"), ({"prompt": "x"}, "completions"),
                          ({"prompt": "x", "max_tokens": True}, "completions")):  # fmt: skip
        with pytest.raises(ValueError, match="without max_tokens"):
            direct.upstream_payload(bad, endpoint)


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [
        ("chat", {"model": "qwen3-8b", "messages": [{"role": "user", "content": "hi"}],
                  "max_tokens": 400, "ignore_eos": True}),
        ("chat", {"model": "qwen3-8b", "messages": [{"role": "user", "content": "hi"}],
                  "max_tokens": 400, "max_completion_tokens": 50}),
        ("completions", {"model": "llama", "prompt": "x" * 50, "max_tokens": 1024,
                         "ignore_eos": True}),
    ],
)  # fmt: skip
def test_upstream_payload_equals_what_the_gateway_sends(
    endpoint: str, body: dict[str, Any]
) -> None:
    rb = pytest.importorskip("loom_gateway.request_body")
    from loom_platform.pricing import Price

    data = dict(body, stream=True, stream_options={"include_usage": True})
    prep = rb.prepare(
        endpoint,
        data,
        body_bytes=len(json.dumps(data)),
        model_id=body["model"],
        price=Price(100, 50, 200),
        max_context=32768,
        max_tokens_cap=16384,
    )
    sent = json.loads(prep.upstream_body)
    ours = direct.upstream_payload(dict(body, stream_options={"include_usage": True}), endpoint)
    assert ours == sent


# ---------------------------------------------------------------------------- a repetition


def test_a_repetition_counts_its_connections_and_times_each_request(tmp_path: Path) -> None:
    _load_the_client()
    with Server() as srv:
        data = rep_data(srv.url, start_at_unix=time.time() + START_LEAD_S)
        out = direct.run_rep(RUN_ID, data, pid_dir=str(tmp_path))
    assert "stopped" not in out, out
    s = out["summary"]
    assert s["counts"]["ok"] == len([a for a in range(12) if 0.1 * a >= 0.3])
    # 100 ms apart on a ~30 ms answer: usually one kept-alive connection; a stall of
    # the loop can overlap a few requests, never one connection per request (12).
    conns = out["connections"]
    assert srv.accepted == conns["new_total"] and 1 <= conns["new_total"] <= 3
    assert 0 <= conns["new_in_window"] <= conns["new_total"] - 1  # the first is in warm-up
    assert out["requests_in_window"] == 9 and len(out["headers_ms"]) >= 8
    assert len(out["first_byte_ms"]) == len(out["headers_ms"])
    assert all(f >= h for h, f in zip(out["headers_ms"], out["first_byte_ms"], strict=True))
    # The start: how late after `start_at_unix` (the wait's wake-up; the setup was inside
    # the lead), and never before it (t0_unix is taken after the wait and rounded to the
    # ms, and rounding keeps the order).
    assert out["loop_lag_ms"]["n"] > 0 and out["start_late_s"] < 2
    assert out["t0_unix"] >= round(data["start_at_unix"], 3)
    assert out["cached_prompt_fraction"] == 0.0
    # §9 Q11: what the driver needs to tell "measured" from "missing": the send lag (None
    # without samples, never 0.0) with its sample count, and each CPU slice's time.
    assert out["send_lag_samples"] == out["requests_in_window"]
    assert isinstance(out["send_lag_p99_ms"], float)
    assert len(out["cpu_t"]) == len(out["cpu_pct"])
    # The pod's token and server name on every request, the gateway's body with the salt.
    assert all(h["x-loom-pod-token"] == TOKEN and h["x-loom-request-id"] for h in srv.headers)
    assert all(b["cache_salt"] == "0123456789abcdef" for b in srv.bodies)
    assert all(b["stream_options"]["continuous_usage_stats"] for b in srv.bodies)
    assert all(b["model"] == "qwen3-8b" for b in srv.bodies)
    text = json.dumps(out)
    assert TOKEN not in text and SECRET_PROMPT not in text
    # The pid file is gone after the run.
    assert not Path(direct.pid_path(RUN_ID, str(tmp_path))).exists()
    if sys.platform == "linux":
        assert len(out["rtt_per_request_ms"]) == len(out["headers_ms"])
        assert all(v > 0 for v in out["rtt_per_request_ms"])
        assert 1 <= len(out["rtt_per_connection_ms"]) <= conns["new_total"]
    # A row per request, its transport times next to its record's (C10's rule c2): the
    # request id the client sent, each time in order from the send to the end.
    rows = _rows(out)
    assert out["path"] == "direct" and out["requests"]["joined"] == 12 == len(rows)
    assert [r["request_id"] for r in rows] == [f"r{i}" for i in range(12)]
    sent_ids = [h["x-loom-request-id"] for h in srv.headers]
    assert sorted(r["x_request_id"] for r in rows) == sorted(sent_ids)
    _check_rows(rows)


def _rows(out: dict[str, Any]) -> list[dict[str, Any]]:
    table = out["requests"]
    assert table["fields"] == list(direct.REQUEST_FIELDS)
    return [dict(zip(table["fields"], row, strict=True)) for row in table["rows"]]


def _check_rows(rows: list[dict[str, Any]]) -> None:
    for r in rows:
        assert r["status"] == "ok" and r["http_status"] == 200, r
        order = [r[k] for k in ("sent_ms", "wire_ms", "headers_ms", "first_byte_ms")]
        assert all(v is not None for v in order), r
        assert order == sorted(order), r
        assert r["first_byte_ms"] <= r["first_token_ms"] <= r["last_token_ms"] <= r["done_ms"]
        assert r["completion_tokens"] == 3 and r["prompt_tokens"] == 5
        assert r["warmup"] == (r["scheduled_ms"] < 300.0)
        # The client's TTFT holds the pod round trip from the wire: what c2 subtracts.
        ttft = r["first_token_ms"] - r["sent_ms"]
        assert ttft >= r["first_byte_ms"] - r["wire_ms"] >= 0
        # The connection's min_rtt at the headers: read on Linux only (TCP_INFO).
        if sys.platform == "linux":
            assert isinstance(r["min_rtt_ms"], float) and r["min_rtt_ms"] > 0, r
        else:
            assert r["min_rtt_ms"] is None, r


# ---------------------------------------------------------------------------- min_rtt per row


def _record(rid: str, sent_s: float) -> Any:
    """The fields of a bench record `request_rows` reads."""
    from types import SimpleNamespace

    return SimpleNamespace(
        request_id=rid, status=SimpleNamespace(value="ok"), http_status=200, warmup=False,
        scheduled_at_s=sent_s, sent_at_s=sent_s, first_token_at_s=sent_s + 0.3,
        itl_s=[0.03, 0.03], finished_at_s=sent_s + 0.36, prompt_tokens=5,
        completion_tokens=3, cached_prompt_tokens=0,
    )  # fmt: skip


def _row_of(table: dict[str, Any], rid: str) -> dict[str, Any]:
    rows = [dict(zip(table["fields"], r, strict=True)) for r in table["rows"]]
    (row,) = [r for r in rows if r["request_id"] == rid]
    return row


def test_a_rows_min_rtt_is_its_samples_min_rtt_in_ms() -> None:
    """Each row carries the min_rtt its connection had when the headers arrived (the
    sample's `min_rtt_s`), in ms rounded to the µs: information only, never a rule
    input (the 2026-12-11 records change; the decision note on rule (a))."""
    from types import SimpleNamespace

    recs = [_record("a", 1.0), _record("b", 2.0), _record("c", 3.0)]
    samples = [
        direct.Sample(sent=101.0, headers=101.2, min_rtt_s=0.0304867, conn=0, record=recs[0]),
        direct.Sample(sent=102.0, headers=102.2, min_rtt_s=0.048221, conn=1, record=recs[1]),
        direct.Sample(sent=103.0, headers=103.2, min_rtt_s=None, conn=1, record=recs[2]),
    ]
    table = direct.request_rows(recs, SimpleNamespace(samples=samples))
    assert table["fields"][-1] == "min_rtt_ms"
    assert _row_of(table, "a")["min_rtt_ms"] == round(0.0304867 * 1000, 3) == 30.487
    assert _row_of(table, "b")["min_rtt_ms"] == round(0.048221 * 1000, 3) == 48.221
    # Not read (off Linux, no socket, no sample yet): None, never 0.
    assert _row_of(table, "c")["min_rtt_ms"] is None


def test_a_row_without_its_sample_has_no_min_rtt() -> None:
    """A record the transport never saw (a cancelled send, a refused pool) has no sample:
    its min_rtt is None like its other transport fields."""
    from types import SimpleNamespace

    recs = [_record("seen", 1.0), _record("unseen", 2.0)]
    samples = [direct.Sample(sent=101.0, headers=101.2, min_rtt_s=0.031, conn=0, record=recs[0])]
    table = direct.request_rows(recs, SimpleNamespace(samples=samples))
    assert table["joined"] == 1
    assert _row_of(table, "seen")["min_rtt_ms"] == 31.0
    unseen = _row_of(table, "unseen")
    assert unseen["min_rtt_ms"] is None and unseen["headers_ms"] is None
    assert unseen["conn"] is None


def test_a_gateway_repetition_is_the_same_client_through_the_gateway(tmp_path: Path) -> None:
    """c3 (the user's decision D3, 2026-12-09): the gateway path runs the same program,
    the same open loop and transport, with the key in its `Authorization`, the set's own
    bodies (the gateway prepares them: no salt, no usage options of ours), no pod token
    and no request id of its own; each row carries the id the gateway answered with."""
    _load_the_client()
    with Server(request_ids=True) as srv:
        data = rep_data(srv.url, start_at_unix=time.time() + START_LEAD_S)
        for k in ("url", "server_name", "token", "cache_salt"):
            data.pop(k)
        data.update(base_url=srv.url + "/v1", api_key=KEY)
        out = direct.run_rep(RUN_ID, data, pid_dir=str(tmp_path))
    assert "stopped" not in out, out
    assert out["path"] == "gateway"
    assert out["summary"]["counts"]["ok"] == 9 and out["requests_in_window"] == 9
    assert 1 <= out["connections"]["new_total"] <= 3 and out["loop_lag_ms"]["n"] > 0
    assert isinstance(out["send_lag_p99_ms"], float) and len(out["cpu_t"]) == len(out["cpu_pct"])
    assert all(h["authorization"] == f"Bearer {KEY}" for h in srv.headers)
    assert all("x-loom-pod-token" not in h and "x-loom-request-id" not in h for h in srv.headers)
    assert all("cache_salt" not in b and "continuous_usage_stats" not in str(b) for b in srv.bodies)
    # As a multiset: a loop stall can overlap two requests on two connections, and the
    # server may then read them in either order.
    assert sorted(json.dumps(b["messages"]) for b in srv.bodies) == sorted(
        json.dumps(request(i)["payload"]["messages"]) for i in range(12)
    )
    rows = _rows(out)
    assert out["requests"]["joined"] == 12 == len(rows)
    assert sorted(r["x_request_id"] for r in rows) == sorted(f"gw-{i}" for i in range(1, 13))
    _check_rows(rows)
    text = json.dumps(out)
    assert KEY not in text and SECRET_PROMPT not in text


def test_a_mode_refuses_the_other_paths_data(capsys: pytest.CaptureFixture[str]) -> None:
    """A direct mode with the gateway's data (or the other way round) is refused before
    any request: the driver can never swap the two paths."""
    gw = {"base_url": "http://gateway:8080/v1", "api_key": KEY, "requests": []}
    assert direct.main(["c10-direct", RUN_ID], gw) == 1
    assert direct.main(["c10-gateway-preflight", RUN_ID], {"url": "https://x"}) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.count("failed: ValueError") == 2 and KEY not in err


def test_a_stop_marker_before_the_start_means_no_run(tmp_path: Path) -> None:
    Path(direct.stop_path(RUN_ID, str(tmp_path))).write_text("stop\n")
    with Server() as srv:
        out = direct.run_rep(
            RUN_ID, rep_data(srv.url, start_at_unix=time.time() + 30), pid_dir=str(tmp_path)
        )
    assert out == {"stopped": True} and srv.accepted == 0
    assert not Path(direct.stop_path(RUN_ID, str(tmp_path))).exists()


def test_a_stop_marker_during_the_run_stops_it(tmp_path: Path) -> None:
    _load_the_client()  # before the marker's 0.8 s and the bound's t0

    def mark() -> None:
        time.sleep(0.8)
        Path(direct.stop_path(RUN_ID, str(tmp_path))).write_text("stop\n")

    threading.Thread(target=mark, daemon=True).start()
    with Server() as srv:
        t0 = time.monotonic()
        data = rep_data(srv.url, n=300, duration_s=30.05)  # 30 s planned
        out = direct.run_rep(RUN_ID, data, pid_dir=str(tmp_path))
    assert out == {"stopped": True}
    assert time.monotonic() - t0 < 10


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_pid_file_is_private(tmp_path: Path) -> None:
    seen: dict[str, int] = {}
    real = direct.stop_requested

    def peek(run_id: str, pid_dir: str = direct.PID_DIR) -> bool:
        path = Path(direct.pid_path(run_id, pid_dir))
        seen["mode"] = stat.S_IMODE(path.stat().st_mode)
        seen["pid"] = int(path.read_text())
        return real(run_id, pid_dir)

    direct.stop_requested = peek  # type: ignore[assignment]
    try:
        Path(direct.stop_path(RUN_ID, str(tmp_path))).write_text("stop\n")
        direct.run_rep(RUN_ID, {}, pid_dir=str(tmp_path))
    finally:
        direct.stop_requested = real  # type: ignore[assignment]
    assert seen == {"mode": 0o600, "pid": os.getpid()}


@pytest.mark.skipif(sys.platform != "linux", reason="/proc and signals")
def test_stop_signals_only_the_process_of_that_run(tmp_path: Path) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", RUN_ID])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "other"])
    try:
        Path(direct.pid_path(RUN_ID, str(tmp_path))).write_text(f"{other.pid}\n")
        assert direct.stop(RUN_ID, str(tmp_path))["found"] is False  # not this run's
        assert other.poll() is None
        Path(direct.pid_path(RUN_ID, str(tmp_path))).write_text(f"{proc.pid}\n")
        out = direct.stop(RUN_ID, str(tmp_path), wait_s=5)
        assert out["found"] and out["signalled"]
        assert proc.wait(5) == -signal.SIGTERM
        assert Path(direct.stop_path(RUN_ID, str(tmp_path))).exists()
    finally:
        for p in (proc, other):
            p.kill()
            p.wait()


def test_stop_without_a_running_repetition_leaves_only_the_marker(tmp_path: Path) -> None:
    assert direct.stop(RUN_ID, str(tmp_path)) == {
        "found": False, "signalled": False, "killed": False,
    }  # fmt: skip
    assert Path(direct.stop_path(RUN_ID, str(tmp_path))).exists()


# ---------------------------------------------------------------------------- the preflight


def test_the_preflight_sees_one_connection_and_the_salt_accepted() -> None:
    with Server() as srv:
        out = direct.preflight(RUN_ID, rep_data(srv.url, n=3))
    assert out["ok"] == out["requests"] == 3 and out["statuses"] == [200, 200, 200]
    assert out["new_connections"] == 1 and srv.accepted == 1
    assert out["cache_salt"] == "accepted" and out["first_byte_read"] == 3
    assert out["cached_read"] == 3  # usage carries prompt_tokens_details.cached_tokens
    assert out["bench_drains"] is True and out["bench_keepalive"] is True
    assert out["bench_records"] is True and out["records_joined"] == 3
    assert out["request_id_read"] == 3 and out["path"] == "direct"
    if sys.platform == "linux":
        assert out["min_rtt_read"] == 3


def test_the_gateway_preflight_reads_the_gateways_request_ids() -> None:
    with Server(request_ids=True) as srv:
        data = {"base_url": srv.url + "/v1", "api_key": KEY, "model": "qwen3-8b",
                "requests": [request(i) for i in range(3)], "request_timeout_s": 10.0}  # fmt: skip
        out = direct.preflight(RUN_ID, data)
    assert out["ok"] == 3 and out["new_connections"] == 1 and out["path"] == "gateway"
    assert out["records_joined"] == 3 and out["request_id_read"] == 3
    assert sorted(out["request_ids"]) == ["gw-1", "gw-2", "gw-3"]  # the driver looks them up
    assert all(h["authorization"] == f"Bearer {KEY}" for h in srv.headers)
    with Server() as srv:  # a gateway that does not answer with its request id
        out = direct.preflight(RUN_ID, dict(data, base_url=srv.url + "/v1"))
    assert out["ok"] == 3 and out["request_id_read"] == 0


def test_the_preflight_tells_a_refused_salt() -> None:
    with Server(refuse_salt=True) as srv:
        out = direct.preflight(RUN_ID, rep_data(srv.url, n=3))
    assert out["ok"] == 0 and out["cache_salt"] == "refused"
    assert "cache_salt" not in srv.bodies[-1]


# ---------------------------------------------------------------------------- main


def test_main_prints_only_the_exception_type(capsys: pytest.CaptureFixture[str]) -> None:
    data = {"requests": [{"payload": {"messages": SECRET_PROMPT}}], "url": "http://x"}
    assert direct.main(["c10-direct-preflight", RUN_ID], data) == 1
    out, err = capsys.readouterr()
    assert out == "" and "failed: KeyError" in err and SECRET_PROMPT not in err
    assert direct.main(["c10-direct", "BAD ID"], {}) == 2
    assert direct.main(["nope", RUN_ID], {}) == 2


def test_importing_the_module_reads_no_data() -> None:
    """The module is imported by the tests and piped by the driver; only `__main__` reads
    `M4_DATA`."""
    assert not hasattr(direct, "M4_DATA")
    src = Path(direct.__file__).read_text(encoding="utf-8")
    main_block = src[src.index('if __name__ == "__main__":') :]
    assert 'globals().get("M4_DATA")' in main_block


def test_the_client_warm_up_is_every_lazy_import_of_the_module() -> None:
    """`CLIENT_IMPORTS` is exactly the module's imports inside its functions, so a test
    that calls `_load_the_client` before its first time has no first import in what it
    times."""
    tree = ast.parse(Path(direct.__file__).read_text(encoding="utf-8"))
    lazy: set[tuple[str, tuple[str, ...]]] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.Import):
                    lazy |= {(a.name, ()) for a in node.names}
                elif isinstance(node, ast.ImportFrom):
                    assert node.level == 0 and node.module, ast.dump(node)
                    lazy.add((node.module, tuple(a.name for a in node.names)))
    assert lazy == set(CLIENT_IMPORTS)
