"""A stand-in engine for the gateway profile (measurement only, never shipped).

An OpenAI-style `/v1/chat/completions` that streams like vLLM under C10's load: every
running stream gets one token per engine step (one global step clock, so the chunks of
all streams leave together, as a batched decode step sends them; a first token leaves
with the first step after the request's prefill time), each chunk carries
usage (`continuous_usage_stats`), then a final usage-only chunk and `[DONE]`. Each
request's first token waits the time the 8B session's pod took for that request
(`pod_first_token_ms` in the shape file), read from a marker at the start of the prompt:

    [[gwp i=<index> p=<prompt tokens> n=<completion tokens> t=<first token ms>]]

It logs one JSON line per request (marker index, the gateway's X-Loom-Request-Id, when
the request arrived and when its first chunk was queued, wall clock) to `--log`.

    python gwp_engine.py --port 8000 --step-ms 37.75 --log engine.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import random
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

MARKER = re.compile(rb"\[\[gwp i=(\d+) p=(\d+) n=(\d+) t=([0-9.]+)\]\]")
WORDS = [" the", " model", " answer", " is", " here", " and", " we", " can", " see", " it"]
DONE = b"data: [DONE]\n\n"


def sse(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"


class Stream:
    """One request's queue of SSE events, fed by the step clock."""

    def __init__(self, i: int, model: str, prompt: int, n: int) -> None:
        self.i = i
        self.id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.model = model
        self.prompt = prompt
        self.n = max(1, n)
        self.sent = 0
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.ready = asyncio.Event()  # the first token is queued
        self.first_at = 0.0

    def _chunk(self, delta: dict[str, Any], finish: str | None) -> bytes:
        return sse(
            {
                "id": self.id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [
                    {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
                ],
                "usage": {
                    "prompt_tokens": self.prompt,
                    "total_tokens": self.prompt + self.sent,
                    "completion_tokens": self.sent,
                },
            }
        )

    def first(self) -> bool:
        """vLLM's first iteration: the role chunk, then the first token; True once the
        stream has ended (a one-token answer)."""
        self.queue.put_nowait(self._chunk({"role": "assistant", "content": ""}, None))
        return self.token()

    def token(self) -> bool:
        """One decode step; True once the stream has ended."""
        self.sent += 1
        word = WORDS[self.sent % len(WORDS)]
        if self.sent < self.n:
            self.queue.put_nowait(self._chunk({"content": word}, None))
            return False
        self.queue.put_nowait(self._chunk({"content": word}, "length"))
        self.queue.put_nowait(
            sse(
                {
                    "id": self.id,
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.model,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": self.prompt,
                        "total_tokens": self.prompt + self.sent,
                        "completion_tokens": self.sent,
                    },
                }
            )
        )
        self.queue.put_nowait(DONE)
        self.queue.put_nowait(None)
        return True


class Engine:
    def __init__(self, step_s: float, log_path: str) -> None:
        self.step_s = step_s
        self.active: set[Stream] = set()
        self.waiting: dict[Stream, float] = {}  # prefill done at (unix s)
        self.log = open(log_path, "a", buffering=1)  # noqa: SIM115 (lives with the process)

    async def steps(self) -> None:
        """The global decode clock: every step, one token for every running stream, and
        the first token of every stream whose prefill time has passed (continuous
        batching: a first token leaves with the step's other tokens, not on its own).
        The order within a step is shuffled."""
        loop = asyncio.get_running_loop()
        due = loop.time()
        rng = random.Random(0)
        while True:
            due += self.step_s
            await asyncio.sleep(max(0.0, due - loop.time()))
            now = time.time()
            batch = [(s, False) for s in self.active]
            batch += [(s, True) for s, at in self.waiting.items() if at <= now]
            rng.shuffle(batch)
            for s, first in batch:
                if first:
                    del self.waiting[s]
                    ended = s.first()
                    s.first_at = time.time()
                    s.ready.set()
                    if not ended:
                        self.active.add(s)
                elif s.token():
                    self.active.discard(s)

    async def chat(self, request: Request) -> Response:
        recv = time.time()
        body = await request.body()
        m = MARKER.search(body[:4096])
        data = json.loads(body)
        if m is None:
            return JSONResponse({"error": {"message": "no gwp marker"}}, status_code=400)
        i, prompt, n, first_ms = int(m[1]), int(m[2]), int(m[3]), float(m[4])
        cap = data.get("max_tokens")
        if isinstance(cap, int):
            n = min(n, cap)
        stream = Stream(i, str(data.get("model") or "mock"), prompt, n)
        rid = request.headers.get("x-loom-request-id")

        async def events() -> AsyncIterator[bytes]:
            self.waiting[stream] = recv + first_ms / 1000
            await stream.ready.wait()
            self.log.write(
                json.dumps(
                    {"i": i, "rid": rid, "recv": round(recv, 6), "first": round(stream.first_at, 6)}
                )
                + "\n"
            )
            while (item := await stream.queue.get()) is not None:
                yield item

        return StreamingResponse(events(), media_type="text/event-stream")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--step-ms", type=float, required=True)
    p.add_argument("--log", required=True)
    args = p.parse_args()
    engine = Engine(args.step_ms / 1000, args.log)

    async def health(_: Request) -> Response:
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        task = asyncio.create_task(engine.steps())
        yield
        task.cancel()

    app = Starlette(
        routes=[
            Route("/v1/chat/completions", engine.chat, methods=["POST"]),
            Route("/health", health),
        ],
        lifespan=lifespan,
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        loop="uvloop",
        http="httptools",
        log_level="warning",
        access_log=False,
        timeout_keep_alive=75,
    )


if __name__ == "__main__":
    main()
