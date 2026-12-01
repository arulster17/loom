"""G1 (R1): a stream past its deadline settles even if the client stopped reading
(docs/m3-review-fixes-spec.md, "Gateway")."""

from __future__ import annotations

import asyncio
import json
import time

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

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

TIMEOUT_S = 2
# "within about 1 s of the deadline": the request settles before the trailing writes,
# plus some room for the settle itself on a loaded machine.
SLACK_S = 2.0
# The engine sends 64 chunks of 32 KiB (2 MiB), well under this backlog limit, then
# hangs: the deadline, not the slow-reader cut (contracts §9 "Stream reading"), ends it.
CHUNKS = 64
BACKLOG_BYTES = 64 * 1024 * 1024


async def test_g1_stream_to_a_client_that_stopped_reading_settles_at_the_deadline(
    make_stack,
):
    """Done when: a client that stops reading mid-stream (its socket buffer full) gets
    its usage event, `aborted`, within about 1 s of the deadline, billed for every chunk
    the gateway received (all the engine sent), and the reservation and in-flight
    counts are released by then."""
    stack = await make_stack(
        tls=False, request_timeout_s=TIMEOUT_S, stream_backlog_bytes=BACKLOG_BYTES
    )
    engine = FloodEngine(max_chunks=CHUNKS)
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

    sock, t_send = await open_stalled_stream(stack.url, t.key, body)
    try:
        # The gateway received the request no earlier than t_send, so its deadline is
        # no earlier than t_send + TIMEOUT_S.
        budget = t_send + TIMEOUT_S + SLACK_S - time.perf_counter()
        events = await stack.wait_events(1, timeout_s=max(budget, 0.0))
        assert events, (
            f"no usage event within {SLACK_S} s of the {TIMEOUT_S} s deadline while the "
            "client stopped reading (the trailing writes are not bounded)"
        )
        assert engine.sent == CHUNKS
        # Released by the time the event exists.
        assert await held(stack, t) == (0, 0, 0)
        assert stack.gateway.router.inflight(rep) == 0
        [event] = events
        assert event.status == "aborted"
        assert event.prompt_tokens == engine.prompt_tokens
        # Billed for every chunk received, not only those the client took.
        assert event.completion_tokens == engine.sent
        assert event.cost_micros > 0
        assert await stack.usage(t) == event.cost_micros
        labels = {"model": stack.small, "reason": "timeout"}

        async def counted() -> bool:
            return sample(stack, "loom_gateway_stream_aborts_total", labels) == 1

        assert await wait_until(counted, 2.0)
    finally:
        sock.close()
    # Exactly one event, even once the connection is gone.
    await asyncio.sleep(0.3)
    assert len(await stack.events()) == 1
