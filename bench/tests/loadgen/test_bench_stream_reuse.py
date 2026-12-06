"""The streaming client keeps its connection after `[DONE]` (docs/phase1-m4-spec.md §9 Q10):
it reads the body on to its end, so httpcore puts the HTTP/1.1 connection back in its pool.
Leaving at `[DONE]` closed it, and every request paid a new TCP (and, to a pod, TLS)
handshake: M4's 8B session saw one connection per stream through the gateway.

Against a real HTTP/1.1 server on 127.0.0.1 (asyncio streams, chunked SSE, keep-alive)
that counts the connections it accepts; `httpx.MockTransport` has no connections to count.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from loom_bench.client import openai_stream
from loom_bench.client.openai_stream import PreparedRequest, send
from loom_bench.loadgen import native
from loom_bench.records import RequestStatus


def _event(obj: Any) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode()


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


@dataclass
class SseServer:
    """Serves every POST as a chat stream: two content events, a usage event, `[DONE]`,
    then the chunked terminator `end_delay_s` later. `error` sends an error event first
    (the client returns there and closes)."""

    end_delay_s: float = 0.0
    error: bool = False
    accepted: int = 0
    requests: int = 0
    _server: asyncio.Server | None = field(default=None, repr=False)
    _handlers: set[asyncio.Task[None]] = field(default_factory=set, repr=False)

    async def __aenter__(self) -> SseServer:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Ends the handlers still open (one may sleep in `end_delay_s`): since Python
        3.12.1 `wait_closed` waits for every connection, which would add that sleep to
        the test."""
        assert self._server is not None
        self._server.close()
        for task in self._handlers:
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        await self._server.wait_closed()

    @property
    def url(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/v1"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted += 1
        me = asyncio.current_task()
        assert me is not None
        self._handlers.add(me)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.decode().split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1])
                await reader.readexactly(length)
                self.requests += 1
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                    b"transfer-encoding: chunked\r\n\r\n"
                )
                events = []
                if self.error:
                    events.append(_event({"error": {"message": "engine died"}}))
                events += [
                    _event({"choices": [{"index": 0, "delta": {"content": "a"}}]}),
                    _event(
                        {
                            "choices": [
                                {"index": 0, "delta": {"content": "b"}, "finish_reason": "stop"}
                            ]
                        }
                    ),
                    _event({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}),
                    b"data: [DONE]\n\n",
                ]
                for e in events:
                    writer.write(_chunk(e))
                await writer.drain()
                if self.end_delay_s:
                    await asyncio.sleep(self.end_delay_s)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._handlers.discard(me)
            writer.close()


def req(i: int = 0) -> PreparedRequest:
    return PreparedRequest(f"r{i}", "chat", {"messages": [{"role": "user", "content": "hi"}]})


async def test_sequential_streams_share_one_connection() -> None:
    """Five streams one after the other: one connection (before the fix: five)."""
    async with SseServer() as srv, httpx.AsyncClient(trust_env=False) as http:
        t0 = time.perf_counter()
        recs = [await send(http, srv.url, req(i), t0, timeout_s=10) for i in range(5)]
    assert [r.status for r in recs] == [RequestStatus.OK] * 5
    assert all(r.completion_tokens == 2 and r.first_token_at_s is not None for r in recs)
    assert (srv.requests, srv.accepted) == (5, 1)


async def test_open_loop_opens_no_more_connections_than_requests_in_flight() -> None:
    """20 requests 50 ms apart against a fast server: the pool reuses its connections, so
    the server accepts at most as many as can be in flight at once (`max_inflight`, 8;
    before the fix: 20, one per request), and the generator counts the same
    connections. Usually 1 or 2; a stall of the shared event loop can put more requests
    in flight at once, so the bound is the pool's size, not the usual count."""
    async with SseServer() as srv:
        res = await native.run_open_loop(
            srv.url,
            [req(i) for i in range(20)],
            [0.05 * i for i in range(20)],
            duration_s=1.0,
            warmup_s=0.1,
            max_inflight=8,
            drain_timeout_s=5.0,
            request_timeout_s=10.0,
            loop_lag=True,
        )
    assert all(r.status is RequestStatus.OK for r in res.records)
    assert srv.requests == 20
    assert 1 <= srv.accepted <= 8  # never one per request (20)
    assert res.meta["connections"]["new_total"] == srv.accepted
    assert 0 <= res.meta["connections"]["new_in_window"] <= srv.accepted
    assert res.meta["peak_inflight_window"] >= 1
    lag = res.meta["loop_lag_ms"]
    assert lag["n"] > 10 and lag["p99"] is not None and lag["p99"] >= lag["p50"] >= 0


async def test_closed_loop_counts_one_connection_for_sequential_requests() -> None:
    async with SseServer() as srv:
        res = await native.run_closed_loop(
            srv.url,
            [req(i) for i in range(3)],
            concurrency=1,
            num_requests=3,
            request_timeout_s=10.0,
        )
    assert [r.status for r in res.records] == [RequestStatus.OK] * 3
    assert res.meta["connections"] == {"new_total": 1} and srv.accepted == 1


async def test_a_late_terminator_is_waited_for_at_most_the_drain_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record ends at `[DONE]`; the client waits for the rest of the body only
    `DRAIN_AFTER_DONE_S`, then closes as before: the next request opens a new
    connection."""
    monkeypatch.setattr(openai_stream, "DRAIN_AFTER_DONE_S", 0.2)
    async with SseServer(end_delay_s=3.0) as srv, httpx.AsyncClient(trust_env=False) as http:
        t0 = time.perf_counter()
        first = await send(http, srv.url, req(0), t0, timeout_s=10)
        took = time.perf_counter() - t0
        second = await send(http, srv.url, req(1), t0, timeout_s=10)
    assert first.status is RequestStatus.OK and second.status is RequestStatus.OK
    # The record ends at [DONE]; the 0.2 s drain after it is outside its latency.
    assert first.finished_at_s is not None and took - first.finished_at_s >= 0.15
    assert took < 2.5  # the 3 s terminator was not waited for
    assert srv.accepted == 2


async def test_the_request_timeout_during_the_drain_keeps_the_record_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`timeout_s` firing after `[DONE]`, while the client waits for the terminator,
    must not turn a complete answer into a TIMEOUT."""
    monkeypatch.setattr(openai_stream, "DRAIN_AFTER_DONE_S", 10.0)
    async with SseServer(end_delay_s=6.0) as srv, httpx.AsyncClient(trust_env=False) as http:
        t0 = time.perf_counter()
        rec = await send(http, srv.url, req(0), t0, timeout_s=2.0)
        took = time.perf_counter() - t0
    assert rec.status is RequestStatus.OK and rec.error is None
    assert rec.completion_tokens == 2
    assert took < 5.0  # the timeout ended the drain, not the 6 s terminator


async def test_an_error_event_still_closes_at_once() -> None:
    async with SseServer(error=True) as srv, httpx.AsyncClient(trust_env=False) as http:
        t0 = time.perf_counter()
        recs = [await send(http, srv.url, req(i), t0, timeout_s=10) for i in range(2)]
    assert [r.status for r in recs] == [RequestStatus.ERROR] * 2
    assert srv.accepted == 2  # not read to its end: the connection was not kept


async def test_keepalive_expiry_decides_whether_an_idle_connection_is_reused() -> None:
    """The default (4 s, below uvicorn's 5 s) keeps a connection idle for 0.3 s; an
    expiry of 0.05 s does not."""
    assert native.DEFAULT_KEEPALIVE_EXPIRY_S == 4.0
    for expiry, accepted in ((None, 1), (0.05, 2)):
        async with SseServer() as srv:
            async with native._client(4, 10.0, None, expiry) as http:
                t0 = time.perf_counter()
                await send(http, srv.url, req(0), t0, timeout_s=10)
                await asyncio.sleep(0.3)
                await send(http, srv.url, req(1), t0, timeout_s=10)
            assert srv.accepted == accepted, expiry
