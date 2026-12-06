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
- The request log line carries the upstream timing fields.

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
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from gateway_m3_cert_kit import issue, new_ca
from gateway_testkit import (
    POD_TOKEN,
    Certs,
    FakeEngine,
    mtls_server_config,
    replica,
    serve,
    set_ready,
)
from starlette.responses import Response

from loom_gateway import proxy as proxy_module
from loom_gateway.routing import UPSTREAM_KEEPALIVE_S, ReloadingTransport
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
    request opens another). The gateway's stop cancels it (`close_drains`)."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 30.0)
    stack.engine.behavior.after_done_delay_s = 30.0
    client = stack.openai(await stack.tenant())
    async with asyncio.timeout(10):  # a failure bound, not a timing check
        chunks = await stream_chat(stack, client)
    assert chunks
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
        await chat(stack, client)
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
    [f] = request_fields(caplog)
    assert f["status"] == "ok"
    assert f["upstream_connects"] == 2
    assert f["upstream_new_connection"] is True
    assert f["upstream_sent_ms"] > f["pre_dispatch_ms"]
