"""A pod stream cut at the TCP level, through the whole gateway over real mTLS
(contracts §9 "Stream reading"; the upstream read path, loom_gateway.upstream_net).

The pod here is `CutPod`, a stand-in in a thread of its own with blocking sockets, so
how it cuts does not depend on the event loop under test. It answers a streamed chat
request with the role chunk and `tok1`..`tok3` (usage on every chunk, as vLLM with
`continuous_usage_stats`), then:

- `fin`: sends the TCP FIN with no TLS close_notify (a pod proxy or host that dies
  without closing TLS; uvicorn's own close, with close_notify, is the fake engine's
  `drop_after` in test_gateway_billing.py);
- `rst`: resets the connection (SO_LINGER 0);
- `stall`: sends nothing more and keeps the connection open;
- `burst`: no cut: sends the whole answer at once (`BURST_TOKENS` tokens of
  `BURST_TEXT` characters each, the final chunk, `[DONE]` and the body's end), more
  than the stream backlog limit plus what the gateway's connection buffers before it
  pauses reading.

The cut comes only once the client has read `tok3`, so every token reached the gateway
before it (a reset may drop bytes still in flight; here none are). A second replica,
the fake engine `e2`, is next in line.

Checked, each with the gateway's upstream pool on the loop backend (`loop`, production)
and, as the reference, on httpcore's own anyio backend (`anyio`, the gateway's backend
before upstream_net), which must give the same result:

- a cut after tokens: the client gets `tok1 tok2 tok3 `, then the `upstream_lost` error
  chunk and `[DONE]`; the request is billed as aborted with the 3 completion tokens the
  engine reported; it is never retried (e2 gets nothing); nothing stays reserved;
- a cut before the first event (headers only): retried on e2, which answers in full,
  billed `ok` once;
- a stall after tokens: cut at the request deadline (`request_timeout_s` 1) as
  `upstream_lost`, billed the 3 tokens, and the gateway closes the pod connection;
- a burst to a client that reads (loop backend): the gateway's first read of the pod's
  answer is held until its connection has paused reading (more than READ_HIGH_WATER
  buffered, the rest in the kernel), as a loop stall would hold it. The client still
  gets every token and `[DONE]`, no `client_too_slow` cut, billed `ok`; and the reader
  never takes more than READ_TURN_BYTES of the pod's bytes within one loop turn
  (contracts §9 "Stream reading", "The cut": one turn lets the writer send a burst from
  one network read, the bound anyio's 64 KiB reads gave).

tests/uvloop/test_gateway_uvloop_stack.py runs these same tests on uvloop.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import ssl
import struct
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import httpcore
import httpx
import pytest
from gateway_testkit import POD_TOKEN, Certs, ReadsPerTurn, replica, set_ready

from loom_gateway import routing
from loom_gateway.settings import GatewaySettings
from loom_gateway.upstream_net import (
    READ_HIGH_WATER,
    READ_TURN_BYTES,
    LoopBackend,
    LoopStream,
    _Conn,
)
from loom_platform.pricing import Price, cost_micros

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Count."}]
QWEN = Price(77_000, 77_000, 368_000)  # test_gateway_billing.QWEN: the 8B's price
PROMPT_TOKENS = 11
BOUND_S = 20.0  # failure bound for the pod's waits, never a timing check
BACKENDS = {"loop": LoopBackend, "anyio": httpcore.AnyIOBackend}
BURST_TOKENS = 2000
BURST_TEXT = 1000  # characters per token: the answer is about 2.4 MB


class CutPod:
    """A pod stand-in that cuts its streamed answer (see the module docstring). One
    thread per connection; `requests` holds each request body it read."""

    def __init__(self, certs: Certs, how: str, tokens: int) -> None:
        assert how in ("fin", "rst", "stall", "burst")
        self.how = how
        self.tokens = tokens
        self.ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(certs.ca))
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self.ctx.verify_mode = ssl.CERT_REQUIRED
        self.ctx.load_cert_chain(str(certs.server_cert), str(certs.server_key))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))  # kept open: this socket is the server's listener
        self.sock.listen(8)
        self.port: int = self.sock.getsockname()[1]
        self.cut = threading.Event()  # set by the test once the client has read tok3
        self.gateway_closed = threading.Event()  # the gateway closed its end
        self.requests: list[dict[str, Any]] = []
        self.errors: list[BaseException] = []
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._conns: list[socket.socket] = []

    def __enter__(self) -> CutPod:
        t = threading.Thread(target=self._accept, name="cut-pod-accept", daemon=True)
        self._threads.append(t)
        t.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self.cut.set()
        # Wakes a blocked accept or recv (Linux). socket.socket's own shutdown: an
        # SSLSocket's would drop its TLS state under the thread reading it.
        for s in [self.sock, *self._conns]:
            with contextlib.suppress(OSError):
                socket.socket.shutdown(s, socket.SHUT_RDWR)
        self.sock.close()
        for t in self._threads:
            t.join(BOUND_S)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            t = threading.Thread(target=self._serve, args=(raw,), daemon=True)
            self._threads.append(t)
            t.start()

    def _serve(self, raw: socket.socket) -> None:
        raw.settimeout(BOUND_S)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._conns.append(raw)
        try:
            conn = self.ctx.wrap_socket(raw, server_side=True)
        except OSError:  # ssl.SSLError included
            raw.close()
            return
        self._conns.append(conn)  # wrap_socket detached `raw`: `conn` holds the socket
        try:
            self._answer(conn)
        except BaseException as e:  # reported by the test (`errors`)
            self.errors.append(e)
        finally:
            conn.close()

    def _answer(self, conn: ssl.SSLSocket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            part = conn.recv(65536)
            if not part:
                return
            data += part
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, v in (h.split(":", 1) for h in lines[1:])}
        while len(body) < int(headers.get("content-length", "0")):
            part = conn.recv(65536)
            if not part:
                return
            body += part
        request = json.loads(body)
        self.requests.append(request)
        assert headers.get("x-loom-pod-token") == POD_TOKEN
        opts = request.get("stream_options") or {}
        continuous = bool(opts.get("include_usage") and opts.get("continuous_usage_stats"))
        rid = f"chatcmpl-{uuid.uuid4().hex}"
        out = [
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        ]

        def event(i: int, delta: dict[str, Any], finish: str | None = None) -> None:
            chunk: dict[str, Any] = {
                "id": rid,
                "object": "chat.completion.chunk",
                "created": 0,
                "model": request["model"],
                "choices": [
                    {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
                ],
            }
            if continuous:
                chunk["usage"] = {
                    "prompt_tokens": PROMPT_TOKENS,
                    "completion_tokens": i,
                    "total_tokens": PROMPT_TOKENS + i,
                }
            data = b"data: " + json.dumps(chunk, separators=(",", ":")).encode() + b"\n\n"
            out.append(f"{len(data):x}\r\n".encode() + data + b"\r\n")

        if self.how == "burst":
            event(0, {"role": "assistant", "content": ""})
            for i in range(1, BURST_TOKENS + 1):
                event(i, {"content": burst_token(i)})
            event(BURST_TOKENS, {}, finish="stop")
            done = b"data: [DONE]\n\n"
            out.append(f"{len(done):x}\r\n".encode() + done + b"\r\n0\r\n\r\n")
            conn.sendall(b"".join(out))
            self._wait_gateway_close(conn)
            return
        for i in range(self.tokens + 1 if self.tokens else 0):
            delta = {"role": "assistant", "content": ""} if i == 0 else {"content": f"tok{i} "}
            event(i, delta)
        conn.sendall(b"".join(out))
        if self.tokens:
            self.cut.wait(BOUND_S)
        if self.how == "rst":
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return  # the close in _serve resets the connection
        if self.how == "fin":
            # SSLSocket.shutdown drops the TLS state and sends the FIN: no close_notify.
            conn.shutdown(socket.SHUT_WR)
        self._wait_gateway_close(conn)

    def _wait_gateway_close(self, conn: ssl.SSLSocket) -> None:
        """Read (and drop) until the gateway closes its end (a FIN or a reset), or the
        bound (then `gateway_closed` stays unset)."""
        try:
            while conn.recv(65536):
                pass
        except TimeoutError:
            return
        except OSError:  # ssl.SSLError included: a reset or an abort is a close too
            pass
        self.gateway_closed.set()


def burst_token(i: int) -> str:
    return f"{i:05d}".ljust(BURST_TEXT, "x")


@contextlib.contextmanager
def cut_pod(certs: Certs, how: str, tokens: int) -> Iterator[CutPod]:
    with CutPod(certs, how, tokens) as pod:
        yield pod
    assert not pod.errors, pod.errors


async def _stream(stack: Any, key: str, pod: CutPod) -> tuple[int, list[Any]]:
    """Stream a chat through the gateway; tell the pod to cut once tok3 has arrived."""
    objs: list[Any] = []
    async with (
        httpx.AsyncClient(timeout=30) as c,
        c.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": stack.small, "messages": MESSAGES, "stream": True},
        ) as r,
    ):
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            p = line[6:]
            o = p if p == "[DONE]" else json.loads(p)
            objs.append(o)
            if _text([o]) == "tok3 ":
                pod.cut.set()
    return r.status_code, objs


def _text(objs: list[Any]) -> str:
    return "".join(
        o["choices"][0]["delta"].get("content") or ""
        for o in objs
        if isinstance(o, dict) and o.get("choices")
    )


async def _stack(
    make_stack: Any, monkeypatch: pytest.MonkeyPatch, backend: str, pod: CutPod, **kw: Any
) -> Any:
    monkeypatch.setattr(routing, "LoopBackend", BACKENDS[backend])
    stack = await make_stack(engines=("e2",), ready=False, **kw)
    # The cut pod first, e2 second in line (ties go to the first replica).
    await set_ready(
        stack.redis,
        stack.small,
        [replica("cut", pod.port), replica("e2", stack.ports["e2"])],
    )
    return stack


def _backend_in_use(stack: Any) -> type:
    transport = stack.gateway.client._transport
    assert isinstance(transport, routing.ReloadingTransport) and transport._gen.transport
    return type(transport._gen.transport._pool._network_backend)


@pytest.mark.parametrize("backend", ["loop", "anyio"])
@pytest.mark.parametrize("how", ["fin", "rst"])
async def test_a_pod_cut_mid_stream_is_upstream_lost_billed_and_not_retried(
    make_stack: Any, certs: Certs, monkeypatch: pytest.MonkeyPatch, how: str, backend: str
) -> None:
    with cut_pod(certs, how, tokens=3) as pod:
        stack = await _stack(make_stack, monkeypatch, backend, pod)
        t = await stack.tenant()
        status, objs = await _stream(stack, t.key, pod)
        assert status == 200
        assert _text(objs) == "tok1 tok2 tok3 "
        assert objs[-2]["error"]["code"] == "upstream_lost", objs[-2:]
        assert objs[-2]["error"]["type"] == "server_error"
        assert objs[-1] == "[DONE]"
        [event] = await stack.wait_events(1)
        assert event.status == "aborted"
        assert (event.prompt_tokens, event.completion_tokens) == (PROMPT_TOKENS, 3)
        assert event.cost_micros == cost_micros(QWEN, PROMPT_TOKENS, 3, 0)
        assert stack.engines["e2"].requests == []  # tokens had reached the client
        assert len(pod.requests) == 1
        assert await stack.reserved(t) == (0, 0)
        assert _backend_in_use(stack) is BACKENDS[backend]


@pytest.mark.parametrize("backend", ["loop", "anyio"])
@pytest.mark.parametrize("how", ["fin", "rst"])
async def test_a_pod_cut_before_the_first_event_is_retried(
    make_stack: Any, certs: Certs, monkeypatch: pytest.MonkeyPatch, how: str, backend: str
) -> None:
    with cut_pod(certs, how, tokens=0) as pod:
        stack = await _stack(make_stack, monkeypatch, backend, pod)
        t = await stack.tenant()
        status, objs = await _stream(stack, t.key, pod)
        assert status == 200
        assert _text(objs) == "tok1 tok2 tok3 tok4 tok5 "
        assert objs[-1] == "[DONE]"
        assert not any(isinstance(o, dict) and "error" in o for o in objs)
        assert len(pod.requests) == 1 and len(stack.engines["e2"].requests) == 1
        [event] = await stack.wait_events(1)  # billed once
        assert event.status == "ok" and event.completion_tokens == 5
        assert await stack.reserved(t) == (0, 0)
        assert _backend_in_use(stack) is BACKENDS[backend]


@pytest.mark.parametrize("backend", ["loop", "anyio"])
async def test_a_pod_that_stalls_mid_stream_is_cut_at_the_deadline(
    make_stack: Any, certs: Certs, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    with cut_pod(certs, "stall", tokens=3) as pod:
        stack = await _stack(make_stack, monkeypatch, backend, pod, request_timeout_s=1)
        t = await stack.tenant()
        status, objs = await _stream(stack, t.key, pod)
        assert status == 200
        assert _text(objs) == "tok1 tok2 tok3 "
        assert objs[-2]["error"]["code"] == "upstream_lost", objs[-2:]
        assert objs[-1] == "[DONE]"
        [event] = await stack.wait_events(1)
        assert event.status == "aborted"
        assert (event.prompt_tokens, event.completion_tokens) == (PROMPT_TOKENS, 3)
        assert event.cost_micros == cost_micros(QWEN, PROMPT_TOKENS, 3, 0)
        assert stack.engines["e2"].requests == []
        assert await stack.reserved(t) == (0, 0)
        assert _backend_in_use(stack) is BACKENDS[backend]
        # The gateway closed the pod connection (so a real engine would abort).
        assert pod.gateway_closed.wait(BOUND_S)


async def test_a_burst_to_a_client_that_reads_is_not_cut(
    make_stack: Any, certs: Certs, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = GatewaySettings.model_fields["stream_backlog_bytes"].default
    pause_bound = READ_HIGH_WATER + 1024 * 1024  # test_gateway_upstream_net.PAUSE_BOUND
    assert limit + pause_bound < BURST_TOKENS * BURST_TEXT
    paused = asyncio.Event()
    meter = ReadsPerTurn()
    received, read = _Conn.data_received, LoopStream.read
    held: set[int] = set()

    def watched(self: _Conn, data: bytes) -> None:
        received(self, data)
        if self.reading_paused:
            paused.set()

    async def watched_read(self: LoopStream, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        mine = self._raw.get_extra_info("peername")[1] == pod.port
        if mine and id(self) not in held:
            held.add(id(self))
            await paused.wait()  # a stalled loop: the pod's answer piles up unread
        data = await read(self, max_bytes, timeout)
        if mine:
            meter.add(len(data))
        return data

    with cut_pod(certs, "burst", tokens=0) as pod:
        stack = await _stack(make_stack, monkeypatch, "loop", pod)
        monkeypatch.setattr(_Conn, "data_received", watched)
        monkeypatch.setattr(LoopStream, "read", watched_read)
        t = await stack.tenant()
        with meter:
            status, objs = await _stream(stack, t.key, pod)
        assert paused.is_set() and held
        assert status == 200
        assert not [o for o in objs if isinstance(o, dict) and "error" in o], objs[-2:]
        assert _text(objs) == "".join(burst_token(i) for i in range(1, BURST_TOKENS + 1))
        assert objs[-1] == "[DONE]"
        [event] = await stack.wait_events(1)
        assert event.status == "ok"
        assert (event.prompt_tokens, event.completion_tokens) == (PROMPT_TOKENS, BURST_TOKENS)
        assert len(pod.requests) == 1 and stack.engines["e2"].requests == []
        assert await stack.reserved(t) == (0, 0)
        assert meter.reads > 0
        assert 0 < meter.most <= READ_TURN_BYTES, meter.most
