"""C10's direct path (`loom_devstack.m4_c10_direct`, docs/phase1-m4-spec.md §5, §9 Q10), the
script piped into the poolmgr container: the gateway's upstream body, a repetition and
the preflight against a local HTTP/1.1 SSE server (plain HTTP here: the TLS context is
the only part not run, and the token header, the server name and the timing are), the pid
file and the stop marker, and what it prints (never the token or a request's text).
"""

from __future__ import annotations

import asyncio
import contextlib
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
SECRET_PROMPT = "the quick secret prompt text"


def _event(obj: Any) -> bytes:
    data = f"data: {json.dumps(obj)}\n\n".encode()
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


class Server:
    """An HTTP/1.1 server on 127.0.0.1 in its own thread: chat streams with usage on
    every chunk, `[DONE]`, the chunked terminator, keep-alive. `refuse_salt` answers 400
    to a body with `cache_salt`. Records accepted connections, headers and bodies.

    Leaving the `with` block shuts it down completely: the listener closed, every
    connection's handler finished (a handler still waiting on its connection, as a
    kept-alive one whose client has gone but whose EOF the loop has not yet delivered, is
    cancelled, and its `finally` closes the connection), every connection closed, the loop
    closed and the thread ended. A thread that has not ended, a failed shutdown or a
    handler that died of an unexpected exception fails the test there, unless the block
    already raised (that exception is the test's failure and goes on unchanged)."""

    def __init__(self, *, refuse_salt: bool = False) -> None:
        self.refuse_salt = refuse_salt
        self.accepted = 0
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.handlers: list[asyncio.Task[None]] = []  # one per accepted connection
        self.transports: list[asyncio.BaseTransport] = []
        self.error: BaseException | None = None  # the server thread's own failure
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.port = 0
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Server:
        self.thread.start()
        assert self.ready.wait(10)
        if self.error is not None:  # the server did not start
            raise self.error
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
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

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            server = self.loop.run_until_complete(
                asyncio.start_server(self._handle, "127.0.0.1", 0)
            )
            self.port = server.sockets[0].getsockname()[1]
            self.ready.set()
            self.loop.run_forever()
            self.loop.run_until_complete(self._shutdown(server))
        except BaseException as e:  # raised by __exit__ in the test's thread
            self.error = e
        finally:
            self.loop.close()
            asyncio.set_event_loop(None)
            self.ready.set()  # a failed start is told at once, not after the wait

    async def _shutdown(self, server: asyncio.Server) -> None:
        """Runs once `stop` has ended `run_forever`; a handler may then be finished, or
        suspended in a read or a write (its wake-up possibly already due). Each one not
        finished is cancelled and awaited, until none is left (a connection accepted
        while stopping gets its handler late), so each ran its `finally`; then
        `wait_closed` returns once every connection's transport is closed."""
        server.close()
        me = asyncio.current_task()
        while pending := asyncio.all_tasks() - {me}:
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted += 1
        me = asyncio.current_task()
        assert me is not None
        self.handlers.append(me)
        self.transports.append(writer.transport)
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
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                    b"transfer-encoding: chunked\r\n\r\n"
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
    assert srv.accepted == len(srv.handlers) == len(srv.transports) == 1
    assert len(srv.bodies) == 1 and srv.bodies[0]["messages"]
    assert all(t.done() for t in srv.handlers), srv.handlers
    assert all(t.is_closing() for t in srv.transports)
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
    assert not srv.thread.is_alive() and srv.loop.is_closed()
    own = KeyError("the block's own")
    with pytest.raises(KeyError) as raised, Server() as srv:
        raise own
    assert raised.value is own
    assert not srv.thread.is_alive() and srv.loop.is_closed()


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
    with Server() as srv:
        out = direct.run_rep(RUN_ID, rep_data(srv.url), pid_dir=str(tmp_path))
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
    assert out["loop_lag_ms"]["n"] > 0 and out["start_late_s"] < 2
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


def test_a_stop_marker_before_the_start_means_no_run(tmp_path: Path) -> None:
    Path(direct.stop_path(RUN_ID, str(tmp_path))).write_text("stop\n")
    with Server() as srv:
        out = direct.run_rep(
            RUN_ID, rep_data(srv.url, start_at_unix=time.time() + 30), pid_dir=str(tmp_path)
        )
    assert out == {"stopped": True} and srv.accepted == 0
    assert not Path(direct.stop_path(RUN_ID, str(tmp_path))).exists()


def test_a_stop_marker_during_the_run_stops_it(tmp_path: Path) -> None:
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
    if sys.platform == "linux":
        assert out["min_rtt_read"] == 3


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
