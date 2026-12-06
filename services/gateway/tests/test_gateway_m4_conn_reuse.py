"""Upstream connection reuse and per-request upstream timing (contracts §9 "Transport",
"Network timing", "Stream reading" End of body; .claude/m4-perf-investigation.md: the
M4 8B session opened one TCP+TLS connection to the pod per streamed request).

- A stream's upstream body is read to its end after the engine's [DONE], so its pod
  connection goes back to the pool: sequential and concurrent streams reuse
  connections, through the fake engine and through the real pod proxy (`loom_podproxy`).
- A cut stream (here a client that hangs up) still closes its upstream at once, so the
  engine aborts and the connection is never reused.
- The end of body never delays the client's response or the settle, and a late, hung or
  oversized one is bounded (`STREAM_DRAIN_S`, `STREAM_DRAIN_BYTES`).
- Idle pod connections live `UPSTREAM_KEEPALIVE_S` (60 s, below the pod proxy's 75 s),
  and the client speaks HTTP/1.1 only, so no request waits for another's handshake.
- The request log line carries the upstream timing fields; `upstream_connects` counts
  the context fit's `/tokenize` too.
- A pooled connection the pod closed is replaced, not written to (asyncio and uvloop);
  on Linux the pod connections carry the dead-peer socket options.
- The gateway's stop cancels the drains still running before its upstream pool closes.

Connections are counted with `loom_gateway_upstream_connect_seconds_count{phase="tcp"}`
(each TCP connect) and `loom_gateway_upstream_new_connections_total`. Every wait is
bounded; timings get lower bounds only, never upper ones (the policy of
test_gateway_m4_rtt_stack.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import redis
import uvloop
from gateway_m3_cert_kit import issue, new_ca
from gateway_testkit import (
    POD_TOKEN,
    Certs,
    FakeEngine,
    make_tenant,
    mtls_server_config,
    replica,
    serve,
    set_ready,
)
from redis.asyncio import Redis
from starlette.responses import Response

from loom_bench.mock.config import MockConfig
from loom_bench.mock.server import create_app as mock_app
from loom_bench.registry import Registry
from loom_gateway import proxy as proxy_module
from loom_gateway.app import create_app
from loom_gateway.routing import (
    UPSTREAM_KEEPALIVE_S,
    UPSTREAM_TCP_KEEPCNT,
    UPSTREAM_TCP_KEEPIDLE_S,
    UPSTREAM_TCP_KEEPINTVL_S,
    UPSTREAM_TCP_USER_TIMEOUT_MS,
    ReloadingTransport,
    upstream_socket_options,
)
from loom_gateway.settings import GatewaySettings
from loom_platform.pool import pool_key, wake_key
from loom_platform.testing import DEFAULT_REDIS, REDIS_ENV
from loom_podproxy.proxy import PodProxy, ProxyConfig, server_ssl_context

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Hello there."}]
WAIT_S = 5.0


# ------------------------------------------------------------------ helpers


def sample(stack: Any, name: str, **labels: str) -> float:
    v = stack.gateway.metrics.registry.get_sample_value(name, labels)
    return 0.0 if v is None else float(v)


def connects(stack: Any, rid: str = "e1", phase: str = "tcp") -> float:
    return sample(
        stack,
        "loom_gateway_upstream_connect_seconds_count",
        model=stack.small,
        replica=rid,
        phase=phase,
    )


def drains(stack: Any, result: str) -> float:
    return sample(stack, "loom_gateway_upstream_drains_total", model=stack.small, result=result)


async def wait_for(check: Callable[[], bool], timeout_s: float = WAIT_S) -> bool:
    """Poll `check` until it holds or `timeout_s` passes; returns its last value."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not check():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def wait_drained(stack: Any, n: int, result: str = "complete") -> None:
    """Wait for `n` drains with `result`. Never asserts: on a gateway without drains the
    test goes on and fails at its connection count."""
    await wait_for(lambda: drains(stack, result) >= n, 3.0)


async def stream_chat(stack: Any, client: Any, **kw: Any) -> list[Any]:
    kw.setdefault("max_tokens", 5)
    stream = await client.chat.completions.create(
        model=stack.small, messages=MESSAGES, stream=True, **kw
    )
    return [c async for c in stream]


async def stream_completion(stack: Any, client: Any) -> list[Any]:
    stream = await client.completions.create(
        model=stack.small, prompt="Once upon a time", max_tokens=5, stream=True
    )
    return [c async for c in stream]


async def chat(stack: Any, client: Any) -> None:
    await client.chat.completions.create(model=stack.small, messages=MESSAGES, max_tokens=5)


def request_fields(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The `request` log lines' fields, in settle order."""
    return [
        r.fields  # type: ignore[attr-defined]
        for r in caplog.records
        if r.name == "loom_gateway.request" and r.getMessage() == "request"
    ]


async def wait_logged(caplog: pytest.LogCaptureFixture, n: int) -> None:
    """Wait for `n` `request` lines. Call it inside the `caplog.at_level` block: a stream
    logs its line in its settle, which can end after the client has its last event (the
    openai SDK waits only 0.1 s for the end of body after [DONE]), and a line logged once
    the block has exited is dropped."""
    assert await wait_for(lambda: len(request_fields(caplog)) >= n), len(request_fields(caplog))


async def own_engine(stack: Any, certs: Certs, engine: FakeEngine, rid: str) -> None:
    """Serve `engine` over mTLS for the stack's lifetime as the small model's only replica.
    At teardown the gateway's upstream client closes first, so no pooled connection holds
    the engine's server in its graceful shutdown (speed only)."""
    port = await stack.track_server(serve(engine.app(), **mtls_server_config(certs)))
    stack.exit_stack.push_async_callback(stack.gateway.client.aclose)
    await set_ready(stack.redis, stack.small, [replica(rid, port)])


def behind_the_pod_proxy(app: Any) -> Any:
    """The fake engine as the pod proxy's upstream. The proxy checks the pod token and
    forwards only `Content-Type` and `Accept`, while `FakeEngine` checks the token
    itself: add it here, as if the proxy had passed it on."""
    token = (b"x-loom-pod-token", POD_TOKEN.encode())

    async def wrapped(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = {**scope, "headers": [*scope["headers"], token]}
        await app(scope, receive, send)

    return wrapped


@dataclass
class GatedEngine(FakeEngine):
    """`FakeEngine` whose streams wait for `gate` after their response headers, before
    their first event; `held` counts the streams that reached the gate. Makes a batch of
    streams overlap for certain."""

    gate: asyncio.Event = field(default_factory=asyncio.Event)
    held: int = 0

    def _stream(self, *args: Any, **kwargs: Any) -> Response:
        resp = super()._stream(*args, **kwargs)
        inner = resp.body_iterator  # type: ignore[attr-defined]

        async def gated() -> AsyncIterator[Any]:
            self.held += 1
            await self.gate.wait()
            async for part in inner:
                yield part

        resp.body_iterator = gated()  # type: ignore[attr-defined]
        return resp


class HoldFirst:
    """A TCP forwarder to `target` that holds its first connection (nothing forwarded
    either way) until `release` is set: a pod whose handshake stalls."""

    def __init__(self, target: int) -> None:
        self.target = target
        self.port = 0
        self.accepted = 0
        self.first_in = asyncio.Event()
        self.release = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.release.set()
        if self._server is not None:
            self._server.close()
        for w in list(self._writers):
            w.close()
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2)

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self._writers.add(w)
        self.accepted += 1
        if self.accepted == 1:
            self.first_in.set()
            await self.release.wait()
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", self.target)
        except OSError:
            w.close()
            return
        self._writers.add(uw)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                dst.close()

        await asyncio.gather(pipe(r, uw), pipe(ur, w), return_exceptions=True)


# ------------------------------------------------------------------ reuse


@pytest.mark.parametrize("endpoint", ["chat", "completions"])
async def test_sequential_streams_reuse_one_upstream_connection(
    stack: Any, endpoint: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Five streams one after another use one pod connection: each stream's body is
    read to its end after [DONE] (a drain `complete`), so httpcore pools the connection.
    Before the fix every stream opened its own (one TCP connect and TLS handshake each)."""
    client = stack.openai(await stack.tenant())
    send = stream_chat if endpoint == "chat" else stream_completion
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        for i in range(5):
            chunks = await send(stack, client)
            assert chunks
            await wait_drained(stack, i + 1)
        await wait_logged(caplog, 5)

    assert connects(stack) == 1
    assert connects(stack, phase="tls") == 1
    assert sample(stack, "loom_gateway_upstream_new_connections_total", model=stack.small) == 1
    assert drains(stack, "complete") == 5
    if sys.platform == "linux":
        rtt = sample(
            stack, "loom_gateway_upstream_rtt_seconds_count", model=stack.small, replica="e1"
        )
        assert rtt == 5
    fields = request_fields(caplog)
    assert [f["status"] for f in fields] == ["ok"] * 5
    assert [f["upstream_new_connection"] for f in fields] == [True] + [False] * 4
    assert [f["upstream_connects"] for f in fields] == [1, 0, 0, 0, 0]
    ports = {f["upstream_local_port"] for f in fields}
    assert len(ports) == 1 and isinstance(next(iter(ports)), int), ports
    # No response is left open on the transport once the bodies were read.
    transport = stack.gateway.client._transport
    assert isinstance(transport, ReloadingTransport)
    assert transport._gen.active == 0


async def test_concurrent_streams_then_more_reuse_the_pool(stack: Any, certs: Certs) -> None:
    """Four streams held open together need four connections; four more afterwards
    (overlapping or not) reuse them: no new connection."""
    engine = GatedEngine("g1")
    await own_engine(stack, certs, engine, "g1")
    client = stack.openai(await stack.tenant())

    first = [asyncio.create_task(stream_chat(stack, client)) for _ in range(4)]
    assert await wait_for(lambda: engine.held == 4), engine.held
    engine.gate.set()
    async with asyncio.timeout(30):
        await asyncio.gather(*first)
    assert connects(stack, "g1") == 4
    await wait_drained(stack, 4)

    async with asyncio.timeout(30):
        await asyncio.gather(*(stream_chat(stack, client) for _ in range(4)))
    await wait_drained(stack, 8)
    assert connects(stack, "g1") == 4
    assert drains(stack, "complete") == 8


async def test_stream_then_non_stream_share_a_connection(stack: Any) -> None:
    """A non-streamed request after a stream reuses the stream's connection. (The other
    order always did: a non-streamed body is read to its end.)"""
    client = stack.openai(await stack.tenant())
    await stream_chat(stack, client)
    await wait_drained(stack, 1)
    await chat(stack, client)
    assert connects(stack) == 1


async def test_streams_through_the_real_pod_proxy_reuse_one_connection(
    make_stack: Any, tmp_path: Path
) -> None:
    """Production's path: the gateway to `loom_podproxy` (mTLS, HTTP/1.1, which sends
    the end of body once the engine's response has ended) to the engine. Five streams
    use one connection. Then a client hangs up mid-stream: the gateway closes that
    upstream at once (not drained), the pod proxy closes the engine connection, the
    engine aborts, and the next request needs a new connection."""
    ca = new_ca()
    server, gw = issue(ca, server=True), issue(ca, server=False)
    ca_pem, srv_crt, srv_key, gw_pem = (
        tmp_path / n for n in ("ca.pem", "server.crt", "server.key", "gateway.pem")
    )
    ca_pem.write_bytes(ca.cert_pem())
    srv_crt.write_bytes(server.cert_pem())
    srv_key.write_bytes(server.key_pem())
    gw_pem.write_bytes(gw.combined())
    stack = await make_stack(
        gateway_client_cert=str(gw_pem), gateway_client_key=str(gw_pem), pod_ca_cert=str(ca_pem)
    )
    engine = FakeEngine("behind-proxy")
    engine_port = await stack.track_server(serve(behind_the_pod_proxy(engine.app())))
    pod = PodProxy(
        ProxyConfig(token=POD_TOKEN, upstream=f"http://127.0.0.1:{engine_port}"),
        server_ssl_context(srv_crt, srv_key, ca_pem),
    )
    pod_port = await pod.start("127.0.0.1", 0)
    try:
        await set_ready(stack.redis, stack.small, [replica("pp", pod_port)])
        t = await stack.tenant()
        client = stack.openai(t)
        for i in range(5):
            assert await stream_chat(stack, client)
            await wait_drained(stack, i + 1)
        assert connects(stack, "pp") == 1
        assert drains(stack, "complete") == 5

        engine.behavior.tokens, engine.behavior.token_delay_s = 50, 0.05
        received = 0
        async with (
            httpx.AsyncClient(timeout=30) as c,
            c.stream(
                "POST",
                f"{stack.url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {t.key}"},
                json={"model": stack.small, "messages": MESSAGES, "stream": True},
            ) as r,
        ):
            assert r.status_code == 200
            async for line in r.aiter_lines():
                if line.startswith("data: {"):
                    delta = json.loads(line[6:])["choices"][0]["delta"]
                    received += bool(delta.get("content"))
                if received == 2:
                    break  # leaving the block closes the connection mid-stream
        assert await wait_for(lambda: engine.aborted == 1), engine.aborted
        assert (
            sum(drains(stack, r) for r in ("complete", "timeout", "overflow", "error", "cancelled"))
            == 5
        )  # the cut stream was not drained

        engine.behavior.tokens, engine.behavior.token_delay_s = 5, 0.0
        assert await stream_chat(stack, client)
        assert connects(stack, "pp") == 2
    finally:
        await pod.close()


async def test_upstream_pool_keeps_idle_connections_60s_over_http11(stack: Any) -> None:
    """The pool: idle connections kept 60 s, below the pod proxy's 75 s idle timeout (so
    the gateway always drops one first); HTTP/1.1 only; the keep-alive cap equal to the
    connection cap (httpcore counts every connection against it)."""
    await chat(stack, stack.openai(await stack.tenant()))  # the TLS context is loaded
    transport = stack.gateway.client._transport
    assert isinstance(transport, ReloadingTransport)
    assert transport._gen.transport is not None
    pool = transport._gen.transport._pool
    assert UPSTREAM_KEEPALIVE_S == 60
    assert pool._keepalive_expiry == UPSTREAM_KEEPALIVE_S
    assert pool._keepalive_expiry < ProxyConfig(token="t").idle_timeout_s
    assert pool._http2 is False
    assert pool._max_keepalive_connections == pool._max_connections


async def test_an_idle_connection_outlives_httpx_default_expiry(stack: Any) -> None:
    """httpx's default keep-alive expiry is 5 s: a connection idle for 5.5 s is still
    reused now. (About 6 s: this file's one slow test.)"""
    client = stack.openai(await stack.tenant())
    await stream_chat(stack, client)
    await wait_drained(stack, 1)
    await asyncio.sleep(5.5)
    await chat(stack, client)
    assert connects(stack) == 1


async def test_a_slow_handshake_does_not_hold_up_other_requests(
    make_stack: Any,
) -> None:
    """A new connection whose handshake stalls delays only its own request. With
    HTTP/2 offered, httpcore would queue the second request behind the first
    connection's handshake (a connection being set up counts as able to multiplex):
    here the second request completes while the first is still held."""
    stack = await make_stack(upstream_connect_timeout_s=60)
    fwd = HoldFirst(stack.ports["e1"])
    await fwd.start()
    try:
        await set_ready(stack.redis, stack.small, [replica("e1", fwd.port)])
        client = stack.openai(await stack.tenant())
        first = asyncio.create_task(chat(stack, client))
        async with asyncio.timeout(WAIT_S):
            await fwd.first_in.wait()
        async with asyncio.timeout(20):  # a failure bound, not a timing check
            await chat(stack, client)
        assert not first.done()  # still in its handshake
        fwd.release.set()
        async with asyncio.timeout(20):
            await first
        assert connects(stack) == 2
    finally:
        await fwd.stop()


# ------------------------------------------------------------------ the end of body


async def test_a_late_end_of_body_never_delays_the_client_or_the_settle(
    stack: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's body ends 30 s after [DONE]. The client's stream still ends and the
    request settles `ok` at once; only the drain waits (its connection busy, so the next
    request opens another). `close_drains` cancels it (the gateway's real stop:
    test_the_gateway_stop_cancels_drains_before_the_pool_closes)."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 30.0)
    stack.engine.behavior.after_done_delay_s = 30.0
    t = await stack.tenant()
    client = stack.openai(t)
    # Plain httpx, read to the end of the gateway's body: the openai SDK stops waiting
    # 0.1 s after [DONE], so it would not see a held-back end of the response.
    body = b""
    async with (
        asyncio.timeout(10),  # a failure bound, not a timing check
        httpx.AsyncClient(timeout=30) as c,
        c.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {t.key}"},
            json={"model": stack.small, "messages": MESSAGES, "max_tokens": 5, "stream": True},
        ) as r,
    ):
        assert r.status_code == 200
        async for part in r.aiter_bytes():
            body += part
    assert body.rstrip().endswith(b"data: [DONE]")
    [event] = await stack.wait_events(1)
    assert event.status == "ok"
    assert drains(stack, "complete") == 0
    assert len(stack.gateway.proxy.drains) == 1

    stack.engine.behavior.after_done_delay_s = 0.0
    await chat(stack, client)
    assert connects(stack) == 2

    await stack.gateway.proxy.close_drains()
    assert drains(stack, "cancelled") == 1
    assert not stack.gateway.proxy.drains


async def test_a_hung_body_after_done_is_closed_at_the_drain_bound(
    stack: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No end of body within STREAM_DRAIN_S: the drain closes the connection (counted
    `timeout`, one INFO line), the request is unaffected, and the next request opens a
    new connection."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 0.3)
    stack.engine.behavior.after_done_delay_s = 5.0
    client = stack.openai(await stack.tenant())
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        await stream_chat(stack, client)
        assert await wait_for(lambda: drains(stack, "timeout") == 1)
    [event] = await stack.wait_events(1)
    assert event.status == "ok"
    [line] = [
        r for r in caplog.records if r.getMessage() == "upstream body did not end after [DONE]"
    ]
    assert line.fields["result"] == "timeout"  # type: ignore[attr-defined]
    assert line.fields["replica"] == "e1"  # type: ignore[attr-defined]

    stack.engine.behavior.after_done_delay_s = 0.0
    await chat(stack, client)
    assert connects(stack) == 2


async def test_data_after_done_is_capped(stack: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """More than STREAM_DRAIN_BYTES after [DONE]: the drain stops reading and closes the
    connection (`overflow`). The client got the normal events and the request is `ok`."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_BYTES", 1000)
    stack.engine.behavior.after_done_bytes = b"x" * 5000
    client = stack.openai(await stack.tenant())
    chunks = await stream_chat(stack, client)
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == "tok1 tok2 tok3 tok4 tok5 "
    assert await wait_for(lambda: drains(stack, "overflow") == 1)
    [event] = await stack.wait_events(1)
    assert event.status == "ok"


# ------------------------------------------------------------------ timing fields


async def test_request_log_has_upstream_timing(
    stack: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The request line's upstream fields, for a stream on a new connection and a
    non-streamed request on the same connection, with the engine waiting 1 s before its
    first byte. Lower bounds and orderings only."""
    stack.engine.behavior.first_token_delay_s = 1.0
    client = stack.openai(await stack.tenant())
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        await stream_chat(stack, client)
        await wait_drained(stack, 1)
        await wait_logged(caplog, 1)
        await chat(stack, client)
        await wait_logged(caplog, 2)
    s, n = request_fields(caplog)

    for f in (s, n):
        assert f["pre_dispatch_ms"] > 0
        assert f["upstream_sent_ms"] >= f["pre_dispatch_ms"]
        assert f["upstream_wait_ms"] >= 0
        assert 0 <= f["upstream_headers_ms"] <= f["upstream_first_byte_ms"]
        assert f["upstream_first_byte_ms"] >= 990  # the engine's 1 s, less timer slack
        if sys.platform == "linux":
            assert isinstance(f["upstream_min_rtt_us"], int) and f["upstream_min_rtt_us"] > 0
        else:
            assert f["upstream_min_rtt_us"] is None

    assert s["upstream_new_connection"] is True and s["upstream_connects"] == 1
    assert isinstance(s["upstream_connect_ms"], float) and s["upstream_connect_ms"] > 0
    assert s["upstream_wait_ms"] >= s["upstream_connect_ms"] - 0.002  # rounding
    assert s["upstream_first_token_ms"] >= s["upstream_first_byte_ms"]
    # Receipt to the first token sent = sent + wait + first token read + the gateway's
    # own time from reading it to sending it (>= 0); rounding to 0.001 ms aside.
    assert s["first_token_sent_ms"] >= (
        s["upstream_sent_ms"] + s["upstream_wait_ms"] + s["upstream_first_token_ms"] - 0.01
    )

    assert n["upstream_new_connection"] is False and n["upstream_connects"] == 0
    assert isinstance(s["upstream_local_port"], int)
    assert n["upstream_local_port"] == s["upstream_local_port"]  # the same connection
    assert n["upstream_connect_ms"] is None
    assert n["upstream_first_token_ms"] is None and n["first_token_sent_ms"] is None

    def phase(stream: str, name: str) -> float:
        return sample(
            stack,
            "loom_gateway_upstream_phase_seconds_count",
            model=stack.small,
            stream=stream,
            phase=name,
        )

    for stream in ("true", "false"):
        for name in ("wait", "headers", "first_byte"):
            assert phase(stream, name) == 1, (stream, name)
    assert phase("true", "first_token") == 1
    assert phase("false", "first_token") == 0


async def test_a_retry_counts_both_attempts_connects(
    make_stack: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The first replica answers 502 and closes; the retry on the second succeeds. The
    request made two connects; the fields describe the attempt that was used."""
    stack = await make_stack(engines=("e1", "e2"))
    stack.engines["e1"].behavior.fail_status = 502
    stack.engines["e1"].behavior.fail_close = True
    client = stack.openai(await stack.tenant())
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        assert await stream_chat(stack, client)
        await wait_logged(caplog, 1)
    [f] = request_fields(caplog)
    assert f["status"] == "ok"
    assert f["upstream_connects"] == 2
    assert f["upstream_new_connection"] is True
    assert f["upstream_sent_ms"] > f["pre_dispatch_ms"]


async def test_the_context_fit_tokenize_connects_are_counted(
    make_stack: Any, certs: Certs, caplog: pytest.LogCaptureFixture
) -> None:
    """`upstream_connects` counts every attempt, the context fit's `/tokenize` included.
    The engine (the bench's mock, which refuses a `max_tokens` that does not fit the
    context next to the prompt, as vLLM does) answers every request with
    `connection: close`, so each of the request's three upstream calls (the refused
    send, `/tokenize`, the resend) opens a connection: 3, where leaving `/tokenize` out
    would give 2."""
    stack = await make_stack(ready=False)
    cfg = MockConfig(models=[stack.small, stack.big], time_scale=0.01, max_model_len=32_768)
    port = await stack.track_server(
        serve(closing_every_response(mock_app(cfg)), **mtls_server_config(certs))
    )
    await set_ready(stack.redis, stack.small, [replica("mock", port)])
    t = await stack.tenant()
    messages = [{"role": "user", "content": " ".join(["word"] * 20_000)}]
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(
                f"{stack.url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {t.key}"},
                json={"model": stack.small, "messages": messages},
            )
        assert r.status_code == 200, r.text
        await wait_logged(caplog, 1)
    [f] = request_fields(caplog)
    assert f["status"] == "ok"
    assert f["upstream_connects"] == 3
    assert f["upstream_new_connection"] is True  # the resend's own connection
    assert f["upstream_sent_ms"] > f["pre_dispatch_ms"]  # the resend, not the first send
    assert connects(stack, "mock") == 3


def closing_every_response(app: Any) -> Any:
    """`app` with `connection: close` on every response: the server closes each
    connection after one response, and the client opens a new one for the next."""

    async def wrapped(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def closing_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"connection", b"close")]
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, closing_send)

    return wrapped


# ------------------------------------------------------------------ a pod that is gone


async def test_upstream_connections_detect_a_silent_dead_peer(stack: Any) -> None:
    """Reuse keeps connections open to pods that may vanish without a FIN or a reset.
    On Linux every pod connection has TCP keep-alive (5 s idle, every 5 s, 3 probes) and
    a 20 s TCP_USER_TIMEOUT, so the kernel fails a dead one in about 20 s instead of the
    request waiting for its 600 s read timeout. The effect needs a kernel-level blackhole
    (root), so this checks the options on the live socket; off Linux there are none."""
    await chat(stack, stack.openai(await stack.tenant()))
    transport = stack.gateway.client._transport
    assert isinstance(transport, ReloadingTransport)
    assert transport._gen.transport is not None
    pool = transport._gen.transport._pool
    assert pool._socket_options == upstream_socket_options()
    if sys.platform != "linux":
        assert upstream_socket_options() == []
        return
    [conn] = pool.connections
    sock = conn._connection._network_stream.get_extra_info("socket")  # type: ignore[attr-defined]
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    tcp = socket.IPPROTO_TCP
    assert sock.getsockopt(tcp, socket.TCP_KEEPIDLE) == UPSTREAM_TCP_KEEPIDLE_S == 5
    assert sock.getsockopt(tcp, socket.TCP_KEEPINTVL) == UPSTREAM_TCP_KEEPINTVL_S == 5
    assert sock.getsockopt(tcp, socket.TCP_KEEPCNT) == UPSTREAM_TCP_KEEPCNT == 3
    assert sock.getsockopt(tcp, socket.TCP_USER_TIMEOUT) == UPSTREAM_TCP_USER_TIMEOUT_MS
    assert UPSTREAM_TCP_USER_TIMEOUT_MS == 20_000


async def test_a_pooled_connection_the_pod_closed_is_replaced(
    make_stack: Any, certs: Certs
) -> None:
    """The engine's server closes idle connections after 1 s (a FIN). A stream after
    that idle gap must not be written to the closed connection: httpcore sees it
    readable when it takes it from the pool and opens a new one. The request is `ok`
    with no upstream failure or retry (with one replica, a failure would be a 502)."""
    stack = await make_stack(ready=False)
    engine = FakeEngine("k1")
    port = await stack.track_server(
        serve(engine.app(), timeout_keep_alive=1, **mtls_server_config(certs))
    )
    stack.exit_stack.push_async_callback(stack.gateway.client.aclose)
    await set_ready(stack.redis, stack.small, [replica("k1", port)])
    client = stack.openai(await stack.tenant())
    assert await stream_chat(stack, client)
    await wait_drained(stack, 1)
    # Past the engine's 1 s keep-alive, and until its close has reached the gateway's
    # socket, so the test never races the server's close (in production the pod proxy's
    # 75 s against the gateway's 60 s keeps that race away).
    await asyncio.sleep(1.0)
    assert await wait_for(lambda: peer_closed(stack.gateway))
    assert await stream_chat(stack, client)
    events = await stack.wait_events(2)
    assert [e.status for e in events] == ["ok", "ok"]
    assert connects(stack, "k1") == 2
    assert (
        sample(stack, "loom_gateway_upstream_failures_total", model=stack.small, replica="k1") == 0
    )
    assert sample(stack, "loom_gateway_upstream_retries_total", model=stack.small) == 0


def peer_closed(gateway: Any) -> bool:
    """Every pooled pod connection of `gateway` reads as closed by its peer (or expired):
    what httpcore checks when it takes a connection from the pool."""
    transport = gateway.client._transport
    assert isinstance(transport, ReloadingTransport) and transport._gen.transport is not None
    pool = transport._gen.transport._pool
    return all(c.has_expired() for c in pool.connections)


def _redis_url() -> str:
    explicit = os.environ.get(REDIS_ENV)
    url = explicit or DEFAULT_REDIS
    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).ping()
    except redis.ConnectionError as e:
        if explicit:
            raise
        pytest.skip(f"Redis not reachable: {e}")
    return url


async def _pod_closed_connection_under_uvloop(
    pg_url: str, redis_url: str, certs: Certs, registry: Registry
) -> dict[str, Any]:
    model = registry.models[0].id
    engine = FakeEngine("k1")
    rds = Redis.from_url(redis_url)
    stream = f"loom:test:usage:{uuid.uuid4().hex}"
    settings = GatewaySettings(
        database_url=pg_url,
        redis_url=redis_url,
        usage_stream=stream,
        pool_cache_ttl_s=0,
        log_level="WARNING",
        gateway_client_cert=str(certs.client_cert),
        gateway_client_key=str(certs.client_key),
        pod_ca_cert=str(certs.ca),
    )
    tenant = await make_tenant(pg_url, key_limits=None)
    body = {"model": model, "messages": MESSAGES, "max_tokens": 5, "stream": True}
    try:
        app = create_app(settings, registry=registry)
        async with (
            serve(engine.app(), timeout_keep_alive=1, **mtls_server_config(certs)) as port,
            serve(app) as gw_port,
            httpx.AsyncClient(timeout=30) as client,
        ):
            await set_ready(rds, model, [replica("k1", port)])
            url = f"http://127.0.0.1:{gw_port}/v1/chat/completions"
            auth = {"Authorization": f"Bearer {tenant.key}"}
            gw = app.state.gateway
            reg = gw.metrics.registry

            def sample(name: str, **labels: str) -> float:
                v = reg.get_sample_value(name, {"model": model, **labels})
                return 0.0 if v is None else float(v)

            texts, closed = [], False
            for i in range(2):
                r = await client.post(url, json=body, headers=auth)
                texts.append((r.status_code, r.text))
                await wait_for(
                    lambda n=i + 1: (
                        sample("loom_gateway_upstream_drains_total", result="complete") >= n
                    ),
                    3.0,
                )
                if i == 0:
                    await asyncio.sleep(1.0)  # past the engine's 1 s keep-alive
                    closed = await wait_for(lambda: peer_closed(gw))
            return {
                "responses": texts,
                "peer_closed_seen": closed,
                "connects": sample(
                    "loom_gateway_upstream_connect_seconds_count", replica="k1", phase="tcp"
                ),
                "failures": sample("loom_gateway_upstream_failures_total", replica="k1"),
                "retries": sample("loom_gateway_upstream_retries_total"),
            }
    finally:
        keys = [k async for k in rds.scan_iter(f"loom:org:{tenant.org_id}:*")]
        await rds.delete(stream, pool_key(model), wake_key(model), *keys)
        await rds.aclose()


def test_a_pooled_connection_the_pod_closed_is_replaced_under_uvloop(
    pg_url: str, certs: Certs, test_registry: Registry
) -> None:
    """The test above in production's event loop (uvloop, whose sockets behave
    differently; see T11 in test_gateway_m4_rtt_stack.py): both streams answer 200 and
    end with [DONE], two connects, no upstream failure or retry. Also shows the dead-peer
    socket options can be set on uvloop's sockets (a failure would fail the connect)."""
    r = uvloop.run(_pod_closed_connection_under_uvloop(pg_url, _redis_url(), certs, test_registry))
    assert r["peer_closed_seen"]  # uvloop's sockets show the engine's close to httpcore
    for status, text in r["responses"]:
        assert status == 200, text
        assert text.rstrip().endswith("data: [DONE]")
    assert r["connects"] == 2
    assert r["failures"] == 0
    assert r["retries"] == 0


# ------------------------------------------------------------------ the gateway's stop


async def test_the_gateway_stop_cancels_drains_before_the_pool_closes(
    make_stack: Any, test_registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway of its own (its lifespan ends inside the test) streams once; the engine
    holds its end of body back, so the drain is still running when the gateway stops.
    `Gateway.stop` cancels it (counted `cancelled`, the upstream closed) before the
    upstream client closes."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 30.0)
    stack = await make_stack()
    stack.engine.behavior.after_done_delay_s = 30.0
    t = await stack.tenant()
    app = create_app(
        stack.gateway.settings,
        registry=test_registry,
        cold_start_s=stack.gateway.cold_start_s,
    )
    gw = app.state.gateway
    order: list[str] = []
    async with serve(app) as port:
        proxy = gw.proxy
        close_drains, client_aclose = proxy.close_drains, gw.client.aclose

        async def spy_close_drains() -> None:
            await close_drains()
            order.append("close_drains")

        async def spy_client_aclose() -> None:
            order.append(f"client.aclose drains={len(proxy.drains)}")
            await client_aclose()

        monkeypatch.setattr(proxy, "close_drains", spy_close_drains)
        monkeypatch.setattr(gw.client, "aclose", spy_client_aclose)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                headers={"Authorization": f"Bearer {t.key}"},
                json={"model": stack.small, "messages": MESSAGES, "max_tokens": 5, "stream": True},
            )
        assert r.status_code == 200
        assert await wait_for(lambda: len(proxy.drains) == 1)
        [upstream] = proxy.drains.values()
    # The lifespan has ended: Gateway.stop ran.
    assert order == ["close_drains", "client.aclose drains=0"]
    assert not proxy.drains
    assert upstream.is_closed
    v = gw.metrics.registry.get_sample_value(
        "loom_gateway_upstream_drains_total", {"model": stack.small, "result": "cancelled"}
    )
    assert v == 1
