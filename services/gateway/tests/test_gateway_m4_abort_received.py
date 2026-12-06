"""Streams are billed what the gateway received from the engine, not what the client read
(the user's M4 decision Q4, docs/phase1-m4-spec.md §9; docs/phase1-contracts.md §9
"Stream reading").

`StreamResponse` without a stack: a fake ASGI `send` that can block (as uvicorn's does
for a client that stopped reading), a fake `receive` that reports a disconnect on
command, an upstream whose raw body bytes are fed from a queue the test controls (parsed
by the gateway's own `sse_payloads`, as in production), and the settle captured from a
fake limiter. Every wait is on an event or a queue, bounded by `WAIT_S`; no sleeps.

Also the end of body (contracts §9 "Stream reading", End of body): once the engine's
[DONE] was read, the rest of the upstream body is read in the background (`_drain`,
bounded by STREAM_DRAIN_S and STREAM_DRAIN_BYTES) so the pod connection can go back to the
pool; every other end closes the upstream at once.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
import tracemalloc
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from loom_gateway import proxy as proxy_module
from loom_gateway.metrics import GatewayMetrics
from loom_gateway.proxy import STREAM_FLUSH_S, Proxy, RequestCtx, StreamResponse
from loom_gateway.request_body import prepare
from loom_gateway.settings import GatewaySettings
from loom_gateway.sse import sse_payloads
from loom_platform import errors
from loom_platform.auth import AuthRecord
from loom_platform.pool import PoolState, Replica
from loom_platform.pricing import Price
from loom_platform.usage import UsageEvent

MODEL = "m-abort"
PRICE = Price(77_000, 77_000, 368_000)
PROMPT = 11
WAIT_S = 5.0
DONE = b"data: [DONE]\n\n"


# ------------------------------------------------------------------ fakes


class FakeLimiter:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []
        self.settled = asyncio.Event()

    async def settle(self, event: UsageEvent) -> None:
        self.events.append(event)
        self.settled.set()


class FakeRouter:
    def __init__(self) -> None:
        self.released: list[tuple[str, bool]] = []

    def release(self, replica: Replica, *, failed: bool = False) -> None:
        self.released.append((replica.id, failed))


@dataclass(frozen=True)
class Raw:
    """Bytes the engine side sends as they are, not framed as an SSE event."""

    data: bytes


Item = bytes | Raw | BaseException | None


class Upstream:
    """The engine side: `body` yields the upstream's raw bytes from what the test puts on
    the queue: bytes as one SSE event (`data: <bytes>` and a blank line), `Raw` as it is;
    an exception instance is raised instead; None ends the body (the HTTP end of body).
    `taken` counts the items the gateway has pulled."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Item] = asyncio.Queue()
        self.taken = 0
        self.closed = asyncio.Event()
        self._changed = asyncio.Event()

    def feed(self, *items: Item) -> None:
        for item in items:
            self.queue.put_nowait(item)

    async def body(self) -> Any:
        while True:
            item = await self.queue.get()
            self.taken += 1
            self._changed.set()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item.data if isinstance(item, Raw) else b"data: " + item + b"\n\n"

    async def wait_taken(self, n: int) -> None:
        async with asyncio.timeout(WAIT_S):
            while self.taken < n:
                self._changed.clear()
                await self._changed.wait()

    async def aclose(self) -> None:
        self.closed.set()


class Client:
    """The ASGI side. `send` records body messages; once `budget` body messages have
    been recorded, the next one blocks until `gate` is set (like uvicorn, which waits
    for the transport to drain before writing, so a cancelled send wrote nothing)."""

    def __init__(self, budget: int | None) -> None:
        self.budget = budget
        self.bodies: list[dict[str, Any]] = []
        self.gate = asyncio.Event()
        self.blocked = asyncio.Event()
        self.gone = asyncio.Event()

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            return
        if self.budget is not None and len(self.bodies) >= self.budget:
            self.blocked.set()
            await self.gate.wait()
        self.bodies.append(message)

    async def receive(self) -> dict[str, Any]:
        await self.gone.wait()
        return {"type": "http.disconnect"}

    @property
    def data(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.bodies)

    @property
    def ended(self) -> bool:
        return bool(self.bodies) and self.bodies[-1].get("more_body") is False

    def events(self) -> list[Any]:
        out: list[Any] = []
        for e in self.data.split(b"\n\n"):
            if e.startswith(b"data: "):
                p = e[6:]
                out.append("[DONE]" if p == b"[DONE]" else json.loads(p))
        return out


def chunk(completion: int, *, index: int = 0, text: str = "tok ", usage: bool = True) -> bytes:
    obj: dict[str, Any] = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": MODEL,
        "choices": [{"index": index, "delta": {"content": text}, "finish_reason": None}],
    }
    if usage:
        obj["usage"] = {
            "prompt_tokens": PROMPT,
            "completion_tokens": completion,
            "total_tokens": PROMPT + completion,
        }
    return json.dumps(obj, separators=(",", ":")).encode()


def final_usage(completion: int, cached: int) -> bytes:
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": MODEL,
            "choices": [],
            "usage": {
                "prompt_tokens": PROMPT,
                "completion_tokens": completion,
                "total_tokens": PROMPT + completion,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        },
        separators=(",", ":"),
    ).encode()


class Harness:
    def __init__(
        self, *, budget: int | None, backlog: int = 262_144, timeout_s: int = 600, **body: Any
    ) -> None:
        self.settings = GatewaySettings(stream_backlog_bytes=backlog, request_timeout_s=timeout_s)
        self.limiter = FakeLimiter()
        self.router = FakeRouter()
        self.metrics = GatewayMetrics()
        self.proxy = Proxy(
            self.settings,
            self.limiter,  # type: ignore[arg-type]
            self.router,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            self.metrics,
        )
        data = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True}
        data |= {"stream_options": {"include_usage": True, "continuous_usage_stats": True}}
        data |= body
        raw = json.dumps(data).encode()
        prep = prepare(
            "chat",
            json.loads(raw),
            body_bytes=len(raw),
            model_id=MODEL,
            price=PRICE,
            max_context=32768,
            max_tokens_cap=16384,
        )
        self.replica = Replica("r1", "http://r1", "s", "t")
        self.ctx = RequestCtx(
            request_id=uuid.uuid4(),
            received_at=dt.datetime.now(dt.UTC),
            t0=time.perf_counter(),
            record=AuthRecord(
                key_id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                org_status="active",
                revoked=False,
                scopes=("inference",),
                spend_limit_micros=None,
                key_rpm=None,
                key_tpm=None,
                key_concurrency=None,
                org_rpm=None,
                org_tpm=None,
                org_concurrency=None,
            ),
            price=PRICE,
            prep=prep,
            pool=PoolState(MODEL, "ready", 0, (self.replica,)),
            headers={},
        )
        self.upstream = Upstream()
        self.client = Client(budget)
        self.task: asyncio.Task[None] | None = None
        self.resp: StreamResponse | None = None

    def start(self, first: bytes) -> StreamResponse:
        body = self.upstream.body()
        self.resp = StreamResponse(
            self.proxy,
            self.ctx,
            self.replica,
            self.upstream,  # type: ignore[arg-type]
            sse_payloads(body),
            first,
            raw_body=body,
        )
        scope = {"type": "http"}
        self.task = asyncio.create_task(self.resp(scope, self.client.receive, self.client.send))
        return self.resp

    async def settled(self) -> UsageEvent:
        async with asyncio.timeout(WAIT_S):
            await self.limiter.settled.wait()
        [event] = self.limiter.events
        return event

    async def ended(self, timeout_s: float = WAIT_S) -> None:
        assert self.task is not None
        async with asyncio.timeout(timeout_s):
            await self.task

    async def drained(self) -> None:
        """Wait for the drain after [DONE] to end."""
        assert self.resp is not None and self.resp.drain is not None
        async with asyncio.timeout(WAIT_S):
            await asyncio.wait({self.resp.drain})

    async def close(self) -> None:
        """What `Gateway.stop` does: cancel the drains still running."""
        await self.proxy.close_drains()

    def drains(self, result: str | None = None) -> float:
        """Drains ended with `result` (all results when None)."""
        if result is not None:
            return self.sample("loom_gateway_upstream_drains_total", result=result)
        return sum(
            self.sample("loom_gateway_upstream_drains_total", result=r)
            for r in ("complete", "timeout", "overflow", "error", "cancelled")
        )

    def assert_closed_at_once(self) -> None:
        """A cut stream: the upstream was closed by the stream itself, never drained."""
        assert self.upstream.closed.is_set()
        assert self.resp is not None and self.resp.drain is None
        assert not self.proxy.drains
        assert self.drains() == 0

    def sample(self, name: str, **labels: str) -> float:
        v = self.metrics.registry.get_sample_value(name, {"model": MODEL, **labels})
        return 0.0 if v is None else v

    def aborts(self, reason: str) -> float:
        return self.sample("loom_gateway_stream_aborts_total", reason=reason)

    @property
    def unforwarded(self) -> float:
        return self.sample("loom_gateway_unforwarded_completion_tokens_total")

    @property
    def backlog_gauge(self) -> float:
        v = self.metrics.registry.get_sample_value("loom_gateway_stream_backlog_bytes")
        return 0.0 if v is None else v


def counts(event: UsageEvent) -> tuple[int, int, int]:
    return event.prompt_tokens, event.completion_tokens, event.cached_prompt_tokens


# ------------------------------------------------------------------ tests


async def test_slow_reader_then_hang_up_bills_every_chunk_received() -> None:
    """The client reads one chunk, stops reading, then hangs up. The gateway has read
    all 30 chunks meanwhile: billed 30, not 1."""
    h = Harness(budget=1)
    h.start(chunk(1))
    h.upstream.feed(*(chunk(i) for i in range(2, 31)))
    await h.upstream.wait_taken(29)
    async with asyncio.timeout(WAIT_S):
        await h.client.blocked.wait()
    h.client.gone.set()
    event = await h.settled()
    await h.ended()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 30, 0)
    h.assert_closed_at_once()
    assert len(h.client.bodies) == 1  # one chunk forwarded
    assert h.unforwarded == 29
    assert h.aborts("client_gone") == 1
    assert h.router.released == [("r1", False)]
    assert h.backlog_gauge == 0


async def test_backlog_over_the_limit_cuts_the_stream(caplog: pytest.LogCaptureFixture) -> None:
    """With the client not reading, the reader stops at the event that takes the backlog
    over LOOM_STREAM_BACKLOG_BYTES, closes the upstream and settles `aborted` for what it
    received. Once the client reads again it gets every received event, the
    `client_too_slow` chunk and [DONE]."""
    limit = 4096
    h = Harness(budget=0, backlog=limit)
    text = "x" * 900
    payloads = [chunk(i, text=text) for i in range(1, 21)]
    size = len(b"data: " + payloads[0] + b"\n\n")
    crossing = limit // size + 1  # the first event that takes the backlog over the limit
    caplog.set_level(logging.WARNING, logger="loom_gateway.request")
    h.start(payloads[0])
    h.upstream.feed(*payloads[1:])
    event = await h.settled()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, crossing, 0)
    [cut] = [r for r in caplog.records if r.getMessage() == "stream cut: client too slow"]
    fields = cut.fields  # type: ignore[attr-defined]
    assert fields["received_bytes"] == fields["backlog_bytes"] == crossing * size
    assert fields["completion_tokens_received"] == crossing
    h.assert_closed_at_once()
    assert h.upstream.taken == crossing - 1  # `first` is not taken from the iterator
    assert h.upstream.queue.qsize() == 20 - crossing  # the next event was never read
    assert h.aborts("client_too_slow") == 1
    assert h.client.bodies == []

    h.client.gate.set()
    await h.ended(STREAM_FLUSH_S + 1)
    events = h.client.events()
    assert [e["usage"]["completion_tokens"] for e in events[:-2]] == list(range(1, crossing + 1))
    assert events[-2] == errors.client_too_slow().body()
    assert events[-1] == "[DONE]"
    assert h.client.ended
    # Counted at the settle, when none of them had reached the client.
    assert h.unforwarded == crossing
    assert h.backlog_gauge == 0


async def test_a_burst_to_a_client_that_reads_is_not_cut() -> None:
    """Several events read without the loop turning (one network read holds many) can
    pass the limit for a moment; a client that is reading is not cut for it."""
    limit = 4096
    h = Harness(budget=None, backlog=limit)
    payloads = [chunk(i, text="x" * 900) for i in range(1, 21)]
    # All queued before the reader starts: it reads them back to back.
    h.upstream.feed(*payloads[1:], final_usage(20, 0), b"[DONE]", None)
    h.start(payloads[0])
    await h.ended()
    event = await h.settled()
    assert event.status == "ok"
    assert counts(event) == (PROMPT, 20, 0)
    assert h.aborts("client_too_slow") == 0
    assert h.client.events()[-1] == "[DONE]"
    await h.drained()
    assert h.drains("complete") == 1


async def test_done_received_but_not_delivered_bills_the_final_usage() -> None:
    """The engine finished (final usage with cached tokens, then [DONE]) while the client
    was not reading; the client hangs up. Billed the engine's final usage, `aborted`."""
    h = Harness(budget=1)
    h.start(chunk(1))
    h.upstream.feed(*(chunk(i) for i in range(2, 6)), final_usage(5, 3), b"[DONE]", None)
    await h.upstream.wait_taken(6)
    async with asyncio.timeout(WAIT_S):
        await h.client.blocked.wait()
    h.client.gone.set()
    event = await h.settled()
    await h.ended()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 5, 3)
    assert h.aborts("client_gone") == 1
    # The engine had finished: its body is read to the end, whatever the client did.
    await h.drained()
    assert h.drains("complete") == 1
    assert h.upstream.closed.is_set()


async def test_upstream_lost_behind_a_slow_reader() -> None:
    """The pod is lost after 10 chunks while the client is behind. The request settles
    (10, aborted) before any trailing write; the client then gets all 10 chunks,
    `upstream_lost` and [DONE], and was billed the last usage it saw."""
    h = Harness(budget=1)
    h.start(chunk(1))
    h.upstream.feed(*(chunk(i) for i in range(2, 11)), httpx.ReadError("pod gone"))
    event = await h.settled()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 10, 0)
    assert len(h.client.bodies) == 1  # settled before the trailing writes
    assert h.aborts("upstream_lost") == 1
    assert h.router.released == [("r1", True)]
    h.assert_closed_at_once()

    h.client.gate.set()
    await h.ended()
    events = h.client.events()
    assert events[-2]["error"]["code"] == "upstream_lost"
    assert events[-1] == "[DONE]"
    seen = [e["usage"]["completion_tokens"] for e in events[:-2]]
    assert seen == list(range(1, 11))
    assert event.completion_tokens == seen[-1]  # C6: the last per-chunk usage seen
    assert h.client.ended


async def test_an_unexpected_reader_error_ends_the_stream_as_upstream_lost() -> None:
    """Not a client hang-up: the request settles for what was received and the client
    gets `upstream_lost` and [DONE]."""
    h = Harness(budget=None)
    h.start(chunk(1))
    h.upstream.feed(chunk(2), chunk(3), ValueError("unexpected"))
    await h.ended()
    event = await h.settled()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 3, 0)
    assert h.aborts("upstream_lost") == 1 and h.aborts("client_gone") == 0
    events = h.client.events()
    assert events[-2]["error"]["code"] == "upstream_lost"
    assert events[-1] == "[DONE]"


async def test_shutdown_with_a_slow_reader_bills_what_was_received() -> None:
    h = Harness(budget=1)
    h.start(chunk(1))
    h.upstream.feed(*(chunk(i) for i in range(2, 9)))
    await h.upstream.wait_taken(7)
    assert h.resp is not None
    h.resp.abort()
    event = await h.settled()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 8, 0)
    h.assert_closed_at_once()
    assert h.aborts("shutdown") == 1
    h.client.gate.set()
    await h.ended()
    events = h.client.events()
    assert [e["usage"]["completion_tokens"] for e in events[:-2]] == list(range(1, 9))
    assert events[-2]["error"]["code"] == "server_shutdown"
    assert events[-1] == "[DONE]"


async def test_request_deadline_with_a_slow_reader_bills_what_was_received() -> None:
    # The deadline (request_timeout_s = 1, from receipt) falls about 0.3 s from now.
    h = Harness(budget=1, timeout_s=1)
    h.ctx.t0 = time.perf_counter() - 0.7
    h.start(chunk(1))
    h.upstream.feed(*(chunk(i) for i in range(2, 7)))  # then the engine stalls
    event = await h.settled()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 6, 0)
    h.assert_closed_at_once()
    assert h.aborts("timeout") == 1
    h.client.gate.set()
    await h.ended()
    events = h.client.events()
    assert events[-2]["error"]["code"] == "upstream_lost"
    assert events[-1] == "[DONE]"


async def test_a_finished_engine_backlog_is_held_until_the_deadline() -> None:
    """The cut applies only while the upstream is open. Once the engine has finished
    ([DONE] read), the backlog of a client that is not reading stays queued, and the
    stream keeps its replica slot and stays unsettled (its concurrency slot held), until
    the client reads, leaves or the request deadline passes (contracts §9 "Stream
    reading", Memory). The upstream itself is not held: its body is read to the end and
    closed at once (End of body), so the pod connection is free for other requests."""
    # The deadline (2 s from now) leaves room for the reads below on a loaded runner.
    h = Harness(budget=0, backlog=4096, timeout_s=2)
    payloads = [chunk(i, text="x" * 900) for i in range(1, 4)]  # under the limit
    h.start(payloads[0])
    h.upstream.feed(*payloads[1:], final_usage(3, 0), b"[DONE]", None)
    await h.upstream.wait_taken(4)
    assert h.resp is not None
    await asyncio.sleep(0)  # one loop turn: the reader has returned
    assert h.resp.done_received
    assert h.resp.backlog_bytes > 0
    assert h.backlog_gauge == h.resp.backlog_bytes
    await h.drained()
    assert h.drains("complete") == 1
    assert h.upstream.closed.is_set()
    assert h.upstream.taken == 5  # the end of body (None) was read
    assert not h.limiter.settled.is_set()
    assert h.router.released == []
    event = await h.settled()  # the deadline
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 3, 0)
    assert h.aborts("timeout") == 1 and h.aborts("client_too_slow") == 0
    h.client.gate.set()
    await h.ended()
    assert h.backlog_gauge == 0


async def test_a_full_backlog_costs_a_small_multiple_of_its_bytes() -> None:
    """Process memory of a full default backlog (256 KiB) of plain chunks, as tracemalloc
    sees it: each queued event also holds its `Processed`, its usage dict and a tuple,
    about 0.6-0.7 kB per event, so memory is 3.5-4 times the bytes counted for these
    ~230-byte chunks (about 1 MiB in all). Contracts §9 "Stream reading", Memory, quotes
    this test."""
    limit = 262_144
    h = Harness(budget=0, backlog=limit)
    payloads = [chunk(i) for i in range(1, 3000)]
    size = len(b"data: " + payloads[0] + b"\n\n")
    h.upstream.feed(*payloads[1:])  # allocated before tracing: not counted
    tracemalloc.start()
    try:
        h.start(payloads[0])
        await h.settled()  # the cut
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert h.resp is not None
    queued = h.resp.backlog_bytes
    assert limit < queued <= limit + size
    events = len(h.resp.backlog)
    # Bounds with room for one-time allocations (the first cut's log line and the like).
    assert held - queued <= 1024 * events, (held, queued, events)
    assert held <= 5 * queued, (held, queued, events)
    h.client.gate.set()
    await h.ended(STREAM_FLUSH_S + 1)


async def test_n_choices_received_but_not_forwarded() -> None:
    """n = 3, choices interleaved, none forwarded: the prompt once plus each choice's
    highest running count received."""
    h = Harness(budget=0, n=3)
    plan = [(0, 1), (1, 1), (2, 1), (0, 2), (2, 2), (0, 3), (1, 2), (0, 4)]
    payloads = [chunk(c, index=i) for i, c in plan]
    h.start(payloads[0])
    h.upstream.feed(*payloads[1:])
    await h.upstream.wait_taken(len(plan) - 1)
    h.client.gone.set()
    event = await h.settled()
    await h.ended()
    assert event.status == "aborted"
    assert counts(event) == (PROMPT, 4 + 2 + 2, 0)
    assert event.ttft_ms is None  # nothing was sent to the client
    assert h.unforwarded == 8


async def test_fast_reader_bytes_are_unchanged() -> None:
    """A client that reads everything gets the same bytes as before the change (each
    event as the rewriter makes it, then [DONE]), settled `ok` with the final usage."""
    h = Harness(budget=None)
    payloads = [chunk(i) for i in range(1, 6)] + [final_usage(5, 3)]
    h.start(payloads[0])
    h.upstream.feed(*payloads[1:], b"[DONE]", None)
    await h.ended()
    event = await h.settled()
    assert event.status == "ok"
    assert counts(event) == (PROMPT, 5, 3)
    assert event.ttft_ms is not None
    assert h.resp is not None
    expected: deque[bytes] = deque()
    for p in payloads:
        out = h.resp.rewriter.process(p).out
        assert out is not None
        expected.append(out)
    assert h.client.data == b"".join(expected) + DONE
    assert h.client.ended
    assert h.unforwarded == 0
    assert h.backlog_gauge == 0
    assert sum(h.aborts(r) for r in ("client_gone", "client_too_slow", "upstream_lost")) == 0
    await h.drained()
    assert h.drains("complete") == 1


# ------------------------------------------------------------------ end of body


async def test_after_done_the_upstream_is_read_to_its_end_then_closed() -> None:
    """U1: after [DONE] the rest of the upstream body is read up to its end (the None
    here, the chunked terminator on a real connection), so httpcore can pool the
    connection; then the upstream is closed (a no-op on a real response that ended)."""
    h = Harness(budget=None)
    h.start(chunk(1))
    h.upstream.feed(chunk(2), final_usage(2, 0), b"[DONE]", None)
    await h.ended()
    event = await h.settled()
    await h.drained()
    assert event.status == "ok"
    assert h.upstream.taken == 4  # the end of body was read
    assert h.upstream.closed.is_set()
    assert h.drains("complete") == 1 and h.drains() == 1
    assert h.router.released == [("r1", False)]
    assert not h.proxy.drains


async def test_a_late_end_of_body_does_not_delay_the_end_or_the_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """U2: the end of body does not come. The client's response still ends and the
    request settles `ok` at once; only the drain waits, and the gateway's stop cancels
    it, which closes the upstream."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 30.0)
    h = Harness(budget=None)
    h.start(chunk(1))
    h.upstream.feed(final_usage(1, 0), b"[DONE]")
    await h.ended()
    event = await h.settled()
    assert event.status == "ok"
    assert h.client.ended
    assert h.router.released == [("r1", False)]
    assert h.resp is not None and h.resp.drain is not None
    assert not h.resp.drain.done()
    assert not h.upstream.closed.is_set()
    await h.close()
    assert h.upstream.closed.is_set()
    assert h.drains("cancelled") == 1 and h.drains() == 1
    assert not h.proxy.drains


async def test_a_hung_body_is_closed_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """U3: no end of body within STREAM_DRAIN_S: the drain gives up and closes the
    upstream (httpcore then closes the connection instead of pooling it)."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_S", 0.2)
    h = Harness(budget=None)
    begun = time.perf_counter()
    h.start(chunk(1))
    h.upstream.feed(final_usage(1, 0), b"[DONE]")
    await h.ended()
    await h.drained()
    assert time.perf_counter() - begun >= 0.19  # a lower bound only
    assert h.drains("timeout") == 1 and h.drains() == 1
    assert h.upstream.closed.is_set()
    assert (await h.settled()).status == "ok"


async def test_data_after_done_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """U4: more than STREAM_DRAIN_BYTES after [DONE] (no event separators, so the SSE
    parser would buffer it all): the drain stops reading and closes the upstream. The
    client got exactly the events up to [DONE]."""
    monkeypatch.setattr(proxy_module, "STREAM_DRAIN_BYTES", 100)
    h = Harness(budget=None)
    h.start(chunk(1))
    h.upstream.feed(b"[DONE]", *(Raw(b"x" * 50) for _ in range(10)))
    await h.ended()
    await h.drained()
    assert h.drains("overflow") == 1 and h.drains() == 1
    assert h.upstream.closed.is_set()
    assert h.upstream.taken == 4  # [DONE], then 50 + 50 + 50 bytes: over 100, stopped
    assert h.upstream.queue.qsize() == 7
    assert h.client.events()[-1] == "[DONE]"
    assert len(h.client.events()) == 2
    assert (await h.settled()).status == "ok"


async def test_an_error_after_done_changes_nothing() -> None:
    """U5: the connection fails after [DONE]: the drain ends `error` and closes the
    upstream; the request stays `ok`, no abort, and the replica is not penalised."""
    h = Harness(budget=None)
    h.start(chunk(1))
    h.upstream.feed(final_usage(1, 0), b"[DONE]", httpx.ReadError("reset"))
    await h.ended()
    await h.drained()
    event = await h.settled()
    assert h.drains("error") == 1 and h.drains() == 1
    assert h.upstream.closed.is_set()
    assert event.status == "ok"
    assert h.aborts("upstream_lost") == 0
    assert h.router.released == [("r1", False)]


async def test_a_drain_that_cannot_start_closes_at_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Creating the drain fails: the completed stream is not turned into a failure (no
    `stream task failed`, no abort, no penalty); the upstream is closed at once, as
    before the drain existed."""
    h = Harness(budget=None)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no drain")

    monkeypatch.setattr(h.proxy, "start_drain", broken)
    h.start(chunk(1))
    h.upstream.feed(final_usage(1, 0), b"[DONE]", None)
    await h.ended()
    event = await h.settled()
    assert event.status == "ok"
    assert h.upstream.closed.is_set()
    assert h.resp is not None and h.resp.drain is None
    assert h.aborts("upstream_lost") == 0
    assert h.router.released == [("r1", False)]
    assert not [r for r in caplog.records if r.getMessage() == "stream task failed"]


async def test_after_the_gateway_stop_no_drain_starts() -> None:
    """A stream that reads [DONE] after `close_drains` (the gateway is stopping) closes
    its upstream at once: no drain is left behind the closing client."""
    h = Harness(budget=None)
    await h.close()
    h.start(chunk(1))
    h.upstream.feed(final_usage(1, 0), b"[DONE]")
    await h.ended()
    assert (await h.settled()).status == "ok"
    h.assert_closed_at_once()


async def test_a_drain_stopped_before_its_first_step_still_closes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`close_drains` right after a drain was created, before the task ran at all.
    Cancelling a task before its first step never enters its coroutine (its `finally`
    would not run); the stop still closes the upstream, counts `cancelled` and logs."""
    h = Harness(budget=None)
    body = h.upstream.body()
    task = h.proxy.start_drain(
        h.upstream,  # type: ignore[arg-type]
        body,
        sse_payloads(body),
        model=MODEL,
        request_id="r",
        replica_id="r1",
    )
    assert task is not None and h.proxy.drains
    with caplog.at_level(logging.INFO, logger="loom_gateway"):
        async with asyncio.timeout(WAIT_S):
            await h.close()
    assert task.cancelled()
    assert h.upstream.closed.is_set()
    assert h.drains("cancelled") == 1 and h.drains() == 1
    assert not h.proxy.drains
    [line] = [
        r for r in caplog.records if r.getMessage() == "upstream body did not end after [DONE]"
    ]
    assert line.fields["result"] == "cancelled"  # type: ignore[attr-defined]


@pytest.mark.parametrize("limit", [4095, 0])
def test_backlog_setting_has_a_floor(limit: int) -> None:
    with pytest.raises(ValueError):
        GatewaySettings(stream_backlog_bytes=limit)


def test_backlog_setting_default() -> None:
    assert GatewaySettings().stream_backlog_bytes == 262_144
