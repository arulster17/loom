"""Through a running gateway: a stream whose client stopped reading is cut once the
gateway's backlog for it would pass LOOM_STREAM_BACKLOG_BYTES, and billed what the
engine sent; a non-streaming request is billed the engine's total even if the client
hung up first (the user's M4 decision Q4; docs/phase1-contracts.md §9 "Stream
reading")."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

import httpx
import pytest
from gateway_m3_kit import (
    MESSAGES,
    FloodEngine,
    held,
    open_stalled_stream,
    route_to,
    sample,
    wait_until,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

BACKLOG_BYTES = 64 * 1024
# Well before the request deadline (600 s): the cut, not the deadline, ends the stream.
CUT_WITHIN_S = 10.0


async def test_stream_behind_a_client_that_stopped_reading_is_cut(make_stack) -> None:
    """The engine floods 32 KiB chunks; the client reads the response head and nothing
    more. The usage event appears while the client is still connected: `aborted`, for
    what the gateway received (at most what the engine sent), the cut counted, the
    reservation and in-flight counts released, and the engine stopped."""
    stack = await make_stack(tls=False, stream_backlog_bytes=BACKLOG_BYTES)
    engine = FloodEngine()
    rep = await route_to(stack, engine.app(), stack.small, "flood")
    t = await stack.tenant()
    body = json.dumps(
        {
            "model": stack.small,
            "messages": MESSAGES,
            "stream": True,
            "max_tokens": 10_000,
            "stream_options": {"include_usage": True, "continuous_usage_stats": True},
        }
    ).encode()
    sock, _ = await open_stalled_stream(stack.url, t.key, body)
    try:
        events = await stack.wait_events(1, timeout_s=CUT_WITHIN_S)
        assert events, "no usage event while the client was connected and not reading"
        [event] = events
        assert event.status == "aborted"
        assert event.prompt_tokens == engine.prompt_tokens
        assert 1 <= event.completion_tokens <= engine.sent
        assert await held(stack, t) == (0, 0, 0)
        assert stack.gateway.router.inflight(rep) == 0
        cut = {"model": stack.small, "reason": "client_too_slow"}

        async def cut_counted() -> bool:
            return sample(stack, "loom_gateway_stream_aborts_total", cut) == 1

        assert await wait_until(cut_counted, 2.0)
        # The gateway closed the upstream: the engine stops well short of its 5,000.
        sent = engine.sent
        await asyncio.sleep(0.3)
        assert engine.sent - sent <= 1
        assert engine.sent < engine.max_chunks
        # Billed and never sent: counted at the settle.
        name = "loom_gateway_unforwarded_completion_tokens_total"
        assert sample(stack, name, {"model": stack.small}) > 0
    finally:
        sock.close()

    async def backlog_empty() -> bool:
        return sample(stack, "loom_gateway_stream_backlog_bytes", {}) == 0

    assert await wait_until(backlog_empty, 2.0)
    assert len(await stack.events()) == 1


class GatedEngine:
    """A non-streaming chat engine that answers once `gate` is set; `arrived` is set
    when the request reaches it."""

    def __init__(self) -> None:
        self.arrived = asyncio.Event()
        self.gate = asyncio.Event()

    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/v1/chat/completions", self._chat, methods=["POST"]),
                Route("/health", lambda r: Response(), methods=["GET"]),
            ]
        )

    async def _chat(self, request: Request) -> Response:
        body: dict[str, Any] = json.loads(await request.body())
        self.arrived.set()
        await self.gate.wait()
        return JSONResponse(
            {
                "id": "chatcmpl-gated",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "done"},
                        "logprobs": None,
                        "finish_reason": "length",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 40,
                    "total_tokens": 49,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            }
        )


async def test_non_stream_client_gone_is_billed_the_engine_total(make_stack) -> None:
    """A non-streaming request whose client hangs up before the answer is still billed
    the engine's full usage, `ok`: the gateway reads the whole engine body whatever the
    client does."""
    stack = await make_stack(tls=False)
    engine = GatedEngine()
    await route_to(stack, engine.app(), stack.small, "gated")
    t = await stack.tenant()

    async def call() -> None:
        async with httpx.AsyncClient(timeout=30) as c:
            await c.post(
                f"{stack.url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {t.key}"},
                json={"model": stack.small, "messages": MESSAGES, "max_tokens": 64},
            )

    task = asyncio.create_task(call())
    async with asyncio.timeout(10):
        await engine.arrived.wait()
    task.cancel()  # closes the client's connection before the answer
    with contextlib.suppress(asyncio.CancelledError):
        await task
    t_gone = time.perf_counter()
    engine.gate.set()
    [event] = await stack.wait_events(1, timeout_s=10)
    assert event.status == "ok"
    assert (event.prompt_tokens, event.completion_tokens, event.cached_prompt_tokens) == (
        9,
        40,
        2,
    )
    assert event.cost_micros > 0
    assert await held(stack, t) == (0, 0, 0)
    assert time.perf_counter() - t_gone < 10
