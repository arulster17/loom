"""The gateway's per-chunk fast paths change no byte the client receives and no billed
number (docs/phase1-contracts.md §9 "Request rewriting", "Per-chunk usage", "Stream
reading").

Streams shaped like vLLM's (and odd ones) are replayed, split across network reads in
many ways, through the gateway's code and through `gateway_sse_reference` (the SSE code
as it was before the fast paths, kept verbatim), and compared: the payloads split out of
the bytes, each event's rewrite for the client (bytes), its usage, flags and choice
indices, the usage billed after every prefix of the stream, and, through a whole
`StreamResponse`, the bytes the client gets and the usage event settled. The writer
change (sends start in the reader's turn of the loop) is checked through
`StreamResponse` with fakes; every wait is on an event or a queue, bounded by `WAIT_S`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import gateway_sse_reference as ref
import pytest

from loom_gateway import sse
from loom_gateway.metrics import GatewayMetrics
from loom_gateway.proxy import Proxy, RequestCtx, StreamResponse
from loom_gateway.request_body import prepare
from loom_gateway.settings import GatewaySettings
from loom_platform import errors
from loom_platform.auth import AuthRecord
from loom_platform.pool import PoolState, Replica
from loom_platform.pricing import Price, cost_micros
from loom_platform.usage import UsageEvent

MODEL = "m-replay"
PRICE = Price(77_000, 77_000, 368_000)
PROMPT = 523
WAIT_S = 5.0
# (include_usage, continuous_usage): the client asked for no usage, the final usage chunk
# (the bench's and C10's gateway client), or per-chunk usage too.
FLAGS = [(False, False), (True, False), (True, True)]


def _cost(u: dict[str, Any]) -> int:
    return cost_micros(PRICE, *sse.token_counts(u))


# ------------------------------------------------------------------ recorded streams


def _vllm(obj: dict[str, Any]) -> bytes:
    """One event as vLLM writes it: compact JSON, non-ASCII as UTF-8 (pydantic's JSON)."""
    return b"data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"


def _head(i: int = 0) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{i:032x}",
        "object": "chat.completion.chunk",
        "created": 1765300000,
        "model": "qwen3-8b",
    }


def _usage(completion: int, prompt: int = PROMPT) -> dict[str, int]:
    return {
        "prompt_tokens": prompt,
        "total_tokens": prompt + completion,
        "completion_tokens": completion,
    }


def _choice(delta: dict[str, Any], finish: str | None = None, index: int = 0) -> dict[str, Any]:
    return {"index": index, "delta": delta, "logprobs": None, "finish_reason": finish}


def _text_stream(words: list[str], *, final: bool = True, done: bool = True) -> list[bytes]:
    """vLLM's streamed chat answer with continuous usage: the role chunk (0 tokens), one
    chunk per token, the finish on the last, the usage-only chunk and [DONE]."""
    out = [
        _vllm(
            {
                **_head(),
                "choices": [_choice({"role": "assistant", "content": ""})],
                "usage": _usage(0),
            }
        )
    ]
    for n, w in enumerate(words, 1):
        finish = "length" if n == len(words) else None
        out.append(
            _vllm({**_head(), "choices": [_choice({"content": w}, finish)], "usage": _usage(n)})
        )
    if final:
        last = _usage(len(words))
        out.append(
            _vllm(
                {
                    **_head(),
                    "choices": [],
                    "usage": {**last, "prompt_tokens_details": {"cached_tokens": 128}},
                }
            )
        )
    if done:
        out.append(b"data: [DONE]\n\n")
    return out


def _tool_stream() -> list[bytes]:
    call = {
        "index": 0,
        "id": "chatcmpl-tool-1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": ""},
    }
    parts = ['{"city": ', '"Z\\u00fcrich', ' \\"old', ' town\\""', ', "days": 3}']
    out = [
        _vllm(
            {
                **_head(),
                "choices": [_choice({"role": "assistant", "content": None})],
                "usage": _usage(0),
            }
        )
    ]
    out.append(_vllm({**_head(), "choices": [_choice({"tool_calls": [call]})], "usage": _usage(1)}))
    for n, a in enumerate(parts, 2):
        delta = {"tool_calls": [{"index": 0, "function": {"arguments": a}}]}
        out.append(_vllm({**_head(), "choices": [_choice(delta)], "usage": _usage(n)}))
    out.append(_vllm({**_head(), "choices": [_choice({}, "tool_calls")], "usage": _usage(7)}))
    out.append(_vllm({**_head(), "choices": [], "usage": _usage(7)}))
    out.append(b"data: [DONE]\n\n")
    return out


def _logprob_stream() -> list[bytes]:
    """Logprobs written the way other JSON writers do (exponents, trailing zeros, -0),
    which json re-writes when the gateway rewrites a chunk."""
    floats = [
        b"-0.0",
        b"-1.1920928955078125e-7",
        b"1E+2",
        b"0.1000",
        b"-0",
        b"1.5e300",
        b"-2.384185791015625e-07",
        b"123456789012345678901234567890",
        b"3",
    ]
    out = []
    for n, f in enumerate(floats, 1):
        out.append(
            b'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,'
            b'"delta":{"content":"t"},"logprobs":{"content":[{"token":"t","logprob":'
            + f
            + b',"bytes":[116],"top_logprobs":[]}]},"finish_reason":null}],'
            b'"usage":{"prompt_tokens":9,"total_tokens":'
            + str(9 + n).encode()
            + b',"completion_tokens":'
            + str(n).encode()
            + b"}}\n\n"
        )
    out.append(
        b'data: {"id":"c","choices":[],"usage":{"prompt_tokens":9,"completion_tokens":9}}\n\n'
    )
    out.append(b"data: [DONE]\n\n")
    return out


def _n3_stream() -> list[bytes]:
    plan = [(0, 0), (1, 0), (2, 0), (0, 1), (2, 1), (0, 2), (1, 1), (2, 2), (0, 3)]
    out = []
    for index, completion in plan:
        out.append(
            _vllm(
                {
                    **_head(),
                    "choices": [_choice({"content": "x"}, index=index)],
                    "usage": _usage(completion, 40),
                }
            )
        )
    out.append(_vllm({**_head(), "choices": [], "usage": _usage(8, 40)}))
    out.append(b"data: [DONE]\n\n")
    return out


ODD_EVENTS = [
    b": keep-alive comment\n\n",
    b"event: ping\nid: 7\nretry: 100\n\n",
    b'data:{"id":"nospace","choices":[{"index":0,"delta":{"content":"a"}}],"usage":'
    b'{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\n\n',
    b'data: {"id":"multi",\ndata: "choices":[{"index":0,"delta":{"content":"b"}}],\n'
    b'data: "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n',
    b"data: not json at all\n\n",
    b"data: [1, 2, 3]\n\n",
    b"data: 42\n\n",
    b'data: "a string"\n\n',
    b"data: null\n\n",
    b"data: \n\n",
    b"data:\n\n",
    b'data:  {"id":"leading-space","choices":[],"usage":{"prompt_tokens":3}}\n\n',
    b'data: {"id":"trailing-ws","choices":[{"index":0,"delta":{}}]} \t \n\n',
    b'data: {"id":"spaced", "choices": [ {"index": 0, "delta": {"content": "c"}} ], '
    b'"usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}}\n\n',
    b'data: {"a":1,"a":2,"choices":[{"index":0,"delta":{"content":"dup"}}],"usage":'
    b'{"prompt_tokens":3,"completion_tokens":4,"total_tokens":7}}\n\n',
    b'data: {"choices":[{"index":true,"delta":{}},{"index":"1"},{"index":2},5],"usage":'
    b'{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}\n\n',
    b'data: {"choices":{"index":0},"usage":{"prompt_tokens":3,"completion_tokens":6}}\n\n',
    b'data: {"choices":[],"usage":null}\n\n',
    b'data: {"choices":[]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"no usage"}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"usage null"}}],"usage":null}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"\\u00e9\\ud83d\\ude00\\/\\u2028 '
    b'\\"q\\" \\\\ \\n\\t\\u0000"}}],"usage":{"prompt_tokens":3,"completion_tokens":7}}\n\n',
    'data: {"choices":[{"index":0,"delta":{"content":"é 中文 😀 \u2028"}}],'
    '"usage":{"prompt_tokens":3,"completion_tokens":8}}\n\n'.encode(),
    b'data: {"choices":[{"index":0,"delta":{"content":"\\ud800 lone"}}],'
    b'"usage":{"prompt_tokens":3,"completion_tokens":9}}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"\xff bad utf8"}}],"usage":{}}\n\n',
    b'data: \xef\xbb\xbf{"choices":[],"usage":{"prompt_tokens":3}}\n\n',
    b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":-1,'
    b'"prompt_tokens_details":{"cached_tokens":99}}}\n\n',
    b'data: {"usage":{"prompt_tokens":true,"completion_tokens":2.5},"choices":[{"delta":{}}]}\n\n',
    b'data: {"error":{"message":"engine overloaded","code":503}}\n\n',
    b'data: {"error":"x","choices":[{"index":0,"delta":{"content":"err+choices"}}]}\n\n',
    b'data: {"x":NaN,"y":Infinity,"choices":[{"index":0,"delta":{}}],'
    b'"usage":{"prompt_tokens":3}}\n\n',
    b'data: {"choices":[{"index":0,"delta":{}}]}{"extra":1}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"crlf"}}],"usage":'
    b'{"prompt_tokens":3,"completion_tokens":10,"total_tokens":13}}\r\n\r\n',
    b"data:  [DONE]  \n\n",
]


def _odd_stream() -> list[bytes]:
    return [*ODD_EVENTS, b"data: [DONE]\n\n"]


STREAMS: dict[str, list[bytes]] = {
    "text": _text_stream(["Hello", ",", " world", "!", " é", " 中文", " 😀", "\n", ' "q"']),
    "tools": _tool_stream(),
    "logprobs": _logprob_stream(),
    "n3": _n3_stream(),
    "odd": _odd_stream(),
    # Cut: the engine's body ends without [DONE]; the last event has no blank line.
    "cut": [*_text_stream(["a", "b", "c"], final=False, done=False), b'data: {"tail":1}'],
    "cut_after_usage": _text_stream(["a", "b"], final=True, done=False),
    "crlf": [e.replace(b"\n", b"\r\n") for e in _text_stream(["x", "y", "z"])],
    "error_midstream": [
        *_text_stream(["a", "b"], final=False, done=False),
        b'data: {"error":{"message":"boom","type":"internal_error"}}\n\n',
        b"data: [DONE]\n\n",
    ],
}


def _splits(name: str, events: list[bytes]) -> dict[str, list[bytes]]:
    """Ways one stream's bytes arrive in network reads."""
    data = b"".join(events)
    out = {"per_event": list(events), "one_read": [data]}
    if len(data) <= 6000:
        out["per_byte"] = [data[i : i + 1] for i in range(len(data))]
    out["pairs"] = [b"".join(events[i : i + 2]) for i in range(0, len(events), 2)]
    # Each event's last byte starts the next read (the blank line split across reads).
    shifted, carry = [], b""
    for e in events:
        shifted.append(carry + e[:-1])
        carry = e[-1:]
    out["shifted"] = [*shifted, carry]
    rng = random.Random(f"{name}-reads")
    for k in range(8):
        cuts = sorted(rng.sample(range(1, len(data)), min(len(data) - 1, rng.randint(1, 40))))
        out[f"random{k}"] = [data[a:b] for a, b in zip([0, *cuts], [*cuts, len(data)], strict=True)]
    return out


CASES = [
    (name, split, reads)
    for name, ev in STREAMS.items()
    for split, reads in _splits(name, ev).items()
]


async def _aiter(reads: list[bytes]) -> AsyncIterator[bytes]:
    for r in reads:
        yield r


async def _old_payloads(reads: list[bytes]) -> list[bytes]:
    return [p async for p in ref.sse_payloads(_aiter(reads))]


def _outcome(fn: Callable[[], Any]) -> tuple[str, Any]:
    try:
        return "ok", fn()
    except Exception as e:  # the same failure must come from both
        return "raised", type(e)


def _fields(p: Any) -> tuple[Any, ...]:
    return (p.out, p.usage, p.done, p.content, p.error, p.indices)


def _processed(rw: Any, payload: bytes) -> tuple[str, Any]:
    """The rewrite of one payload by `rw`, or the exception type it raised."""
    return _outcome(lambda: _fields(rw.process(payload)))


# ------------------------------------------------------------------ the parser


@pytest.mark.parametrize(("name", "split", "reads"), CASES, ids=[f"{n}-{s}" for n, s, _ in CASES])
async def test_payloads_are_the_reference_payloads(
    name: str, split: str, reads: list[bytes]
) -> None:
    """Event by event (the async iterator, as `_stream` reads the first event) and read
    by read (the batches `StreamResponse` takes), the same payloads in the same order."""
    expected = await _old_payloads(reads)
    assert [p async for p in sse.sse_payloads(_aiter(reads))] == expected
    parser = sse.SSEPayloads(_aiter(reads))
    batched: list[bytes] = []
    async for chunk in parser.source():
        batched += parser.feed(chunk)
    batched += parser.end()
    assert batched == expected
    assert parser.end() == []  # the end is taken once


async def test_a_failed_byte_stream_ends_the_parser_as_it_ended_the_generator() -> None:
    async def failing() -> AsyncIterator[bytes]:
        yield b"data: 1\n\ndata: 2\n\nda"
        raise ValueError("pod gone")

    for make in (ref.sse_payloads, sse.sse_payloads):
        it = make(failing())
        assert [await anext(it), await anext(it)] == [b"1", b"2"]
        with pytest.raises(ValueError):
            await anext(it)
        with pytest.raises(StopAsyncIteration):  # finished: the partial event is dropped
            await anext(it)


async def test_the_first_event_then_the_rest_of_its_read() -> None:
    """`_stream` takes the first event with `anext`; the reader then takes the events
    already split from that read, then reads on."""
    parser = sse.sse_payloads(_aiter([b"data: a\n\ndata: b\n\ndata: c", b"\n\ndata: d\n\n"]))
    assert await anext(parser) == b"a"
    assert parser.take_ready() == [b"b"]
    assert parser.take_ready() == []
    assert parser.feed(await anext(parser.source())) == [b"c", b"d"]
    await parser.aclose()
    with pytest.raises(StopAsyncIteration):
        await anext(parser)


# ------------------------------------------------------------------ rewrite and usage


@pytest.mark.parametrize(("include_usage", "continuous"), FLAGS)
@pytest.mark.parametrize("name", list(STREAMS))
async def test_each_event_and_the_billed_usage_are_the_reference(
    name: str, include_usage: bool, continuous: bool
) -> None:
    """Every payload of the stream, rewritten for the client by both: the same bytes (or
    the same exception), usage, flags and choice indices; and the same billed usage after
    every prefix of the stream (`UsageTracker`, what a cut at that point bills)."""
    payloads = await _old_payloads(STREAMS[name])
    old = ref.ChunkRewriter(include_usage=include_usage, continuous_usage=continuous, cost_of=_cost)
    new = sse.ChunkRewriter(include_usage=include_usage, continuous_usage=continuous, cost_of=_cost)
    old_billed, new_billed = ref.UsageTracker(), sse.UsageTracker()
    for payload in payloads:
        a = _processed(old, payload)
        assert _processed(new, payload) == a, payload
        if a[0] == "ok":
            old_billed.add(old.process(payload))
            new_billed.add(new.process(payload))
        assert new_billed.usage == old_billed.usage
        assert sse.token_counts(new_billed.usage) == ref.token_counts(old_billed.usage)


def test_odd_payloads_raise_where_the_reference_raises() -> None:
    """A lone surrogate cannot be written back as UTF-8: both fail on the rewrite (and
    pass it through untouched when nothing must change)."""
    lone = b'{"choices":[{"index":0,"delta":{"content":"\\ud800"}}],"usage":{"prompt_tokens":1}}'
    for include_usage, continuous in FLAGS:
        old = ref.ChunkRewriter(
            include_usage=include_usage, continuous_usage=continuous, cost_of=_cost
        )
        new = sse.ChunkRewriter(
            include_usage=include_usage, continuous_usage=continuous, cost_of=_cost
        )
        want = _processed(old, lone)
        assert want[0] == ("ok" if continuous else "raised")
        assert _processed(new, lone) == want
    deep = b'{"choices":' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    assert _outcome(lambda: json.loads(deep)) == _outcome(lambda: sse._loads(deep))


def _random_json(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(9 if depth < 4 else 6)
    if kind == 0:
        return rng.randint(-(10**30), 10**30)
    if kind == 1:
        return rng.choice(
            [0.0, -0.0, 1e-7, 1e16, 1.5e300, 0.1, -2.5, rng.random() * 10 ** rng.randint(-30, 30)]
        )
    if kind == 2:
        alphabet = 'ab "\\/\n\t\r\x00\x1f\x7fé中😀\u2028\u2029\ufeff'
        return "".join(rng.choice(alphabet) for _ in range(rng.randrange(8)))
    if kind == 3:
        return rng.choice([True, False, None])
    if kind == 4:
        return float(rng.choice(["nan", "inf", "-inf"]))
    if kind == 5:
        return rng.randrange(100)
    if kind == 6:
        return [_random_json(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {
        f"k{rng.randrange(5)}{rng.choice('éa😀')}": _random_json(rng, depth + 1)
        for _ in range(rng.randrange(5))
    }


def test_json_fast_paths_are_json() -> None:
    """`sse._loads` and `sse._dumps` against json.loads and json.dumps(ensure_ascii=False,
    separators=(",", ":")).encode(), on generated objects written both compactly and
    with spaces and escapes, and on the recorded streams' payloads."""
    rng = random.Random("json-fast-paths")
    texts: list[bytes] = []
    for _ in range(3000):
        obj = {"choices": [_random_json(rng)], "usage": _random_json(rng)}
        compact = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        spaced = json.dumps(obj, ensure_ascii=True, indent=rng.choice([None, 1])).encode()
        texts += [compact, spaced, b" " + spaced + b"\r\n", compact + b" \t\n", compact + b"x"]
    for events in STREAMS.values():
        texts += [e[6:].rstrip(b"\r\n") for e in events]
    for text in texts:
        want = _outcome(lambda text=text: json.loads(text))
        got = _outcome(lambda text=text: sse._loads(text))
        assert got[0] == want[0], text
        if want[0] == "raised":
            assert got[1] == want[1], text
            continue
        obj = want[1]
        assert json.dumps(got[1]) == json.dumps(obj), text  # (NaN != NaN, so not ==)
        assert _outcome(lambda obj=obj: sse._dumps(obj)) == _outcome(
            lambda obj=obj: json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        ), text


# ------------------------------------------------------------------ through StreamResponse


class FakeLimiter:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []
        self.settled = asyncio.Event()

    async def settle(self, event: UsageEvent) -> None:
        self.events.append(event)
        self.settled.set()


class FakeRouter:
    def release(self, replica: Replica, *, failed: bool = False) -> None:
        pass


class Upstream:
    """The engine side: yields the reads the test gives, as they are, then ends the body
    (`end`), or raises `fail`, or waits for more (`end=False`: the test feeds `queue`)."""

    def __init__(
        self, reads: list[bytes], *, end: bool = True, fail: BaseException | None = None
    ) -> None:
        self.queue: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue()
        for r in reads:
            self.queue.put_nowait(r)
        if fail is not None:
            self.queue.put_nowait(fail)
        elif end:
            self.queue.put_nowait(None)
        self.taken = 0
        self.changed = asyncio.Event()

    async def body(self) -> AsyncIterator[bytes]:
        while True:
            item = await self.queue.get()
            self.taken += 1
            self.changed.set()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def aclose(self) -> None:
        pass


class Client:
    """The ASGI side: records body messages; raises on body message `fail_at` if set."""

    def __init__(self, fail_at: int | None = None) -> None:
        self.bodies: list[bytes] = []
        self.fail_at = fail_at
        self.gone = asyncio.Event()

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] != "http.response.body":
            return
        if self.fail_at is not None and len(self.bodies) == self.fail_at:
            raise RuntimeError("client write failed")
        self.bodies.append(message.get("body", b""))

    async def receive(self) -> dict[str, Any]:
        await self.gone.wait()
        return {"type": "http.disconnect"}


def _ctx(include_usage: bool, continuous: bool) -> RequestCtx:
    data: dict[str, Any] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    if include_usage:
        data["stream_options"] = {"include_usage": True, "continuous_usage_stats": continuous}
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
    replica = Replica("r1", "http://r1", "s", "t")
    return RequestCtx(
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
        pool=PoolState(MODEL, "ready", 0, (replica,)),
        headers={},
    )


async def _replay(
    reads: list[bytes],
    include_usage: bool,
    continuous: bool,
    *,
    client: Client | None = None,
    end: bool = True,
) -> tuple[Client, UsageEvent, StreamResponse, Proxy]:
    """One stream through `StreamResponse`, its first event taken as `Proxy._stream`
    takes it (`anext` on the parser)."""
    limiter = FakeLimiter()
    proxy = Proxy(GatewaySettings(), limiter, FakeRouter(), None, GatewayMetrics())  # type: ignore[arg-type]
    ctx = _ctx(include_usage, continuous)
    upstream = Upstream(reads, end=end)
    body = upstream.body()
    payloads = sse.sse_payloads(body)
    first = await anext(payloads)
    resp = StreamResponse(
        proxy,
        ctx,
        ctx.pool.replicas[0],
        upstream,  # type: ignore[arg-type]
        payloads,
        first,
        raw_body=body,
    )
    client = client or Client()
    async with asyncio.timeout(WAIT_S):
        await resp({"type": "http"}, client.receive, client.send)
        await proxy.close_drains()
    [event] = limiter.events
    return client, event, resp, proxy


async def _expected(
    reads: list[bytes], include_usage: bool, continuous: bool
) -> tuple[bytes, tuple[int, int, int], str]:
    """What the gateway sent and billed before the fast paths, from the reference, for
    the same network reads (a CRLF split across two reads is not a line end there):
    each event's rewrite up to [DONE]; if the body ends first (or a rewrite fails), the
    `upstream_lost` chunk and [DONE]. Billed: the usage of the events read."""
    rw = ref.ChunkRewriter(include_usage=include_usage, continuous_usage=continuous, cost_of=_cost)
    billed = ref.UsageTracker()
    out: list[bytes] = []
    done = engine_error = False
    for payload in await _old_payloads(reads):
        try:
            p = rw.process(payload)
        except UnicodeEncodeError:  # a lone surrogate written back: the reader fails here
            break
        billed.add(p)
        engine_error = engine_error or p.error
        if p.done:
            out.append(ref.DONE_EVENT)
            done = True
            break
        if p.out is not None:
            out.append(p.out)
    if not done:
        out.append(errors.upstream_lost().sse_chunk() + ref.DONE_EVENT)
    status = "error" if engine_error else "ok" if done else "aborted"
    return b"".join(out), ref.token_counts(billed.usage), status


@pytest.mark.parametrize(("include_usage", "continuous"), FLAGS)
@pytest.mark.parametrize(
    "split", ["per_event", "one_read", "pairs", "shifted", "random0", "random1"]
)
@pytest.mark.parametrize("name", list(STREAMS))
async def test_stream_bytes_and_bill_are_the_reference(
    name: str, split: str, include_usage: bool, continuous: bool
) -> None:
    """The whole response: the client's bytes, the usage event's counts, cost and status
    are what the reference gives (the odd stream included: comments, non-JSON, CRLF, an
    engine error chunk, a rewrite that fails)."""
    reads = _splits(name, STREAMS[name])[split]
    want_bytes, want_counts, want_status = await _expected(reads, include_usage, continuous)
    client, event, _, _ = await _replay(reads, include_usage, continuous)
    assert b"".join(client.bodies) == want_bytes
    assert client.bodies[-1] == b""  # the response's end (more_body false)
    assert (event.prompt_tokens, event.completion_tokens, event.cached_prompt_tokens) == want_counts
    assert event.status == want_status
    assert event.cost_micros == cost_micros(PRICE, *want_counts)


async def test_the_send_happens_in_the_readers_turn() -> None:
    """The writer runs eagerly: an event read is with the client before any other task
    runs (before the fast paths, the writer task ran later in the loop, behind the tasks
    already queued, such as this test's)."""
    limiter = FakeLimiter()
    proxy = Proxy(GatewaySettings(), limiter, FakeRouter(), None, GatewayMetrics())  # type: ignore[arg-type]
    ctx = _ctx(True, False)
    events = _text_stream(["a", "b", "c"])  # role, a, b, c, the usage chunk, [DONE]
    upstream = Upstream([], end=False)
    body = upstream.body()
    resp = StreamResponse(
        proxy,
        ctx,
        ctx.pool.replicas[0],
        upstream,  # type: ignore[arg-type]
        sse.sse_payloads(body),
        events[0][6:-2],
        raw_body=body,
    )
    client = Client()
    task = asyncio.create_task(resp({"type": "http"}, client.receive, client.send))
    try:
        for n, e in enumerate(events[1:-1], 1):
            upstream.changed.clear()
            upstream.queue.put_nowait(e)
            async with asyncio.timeout(WAIT_S):
                await upstream.changed.wait()
            # `changed` is set as the reader takes the read, and this task runs right
            # after the reader's turn: the event (and every one before it) is sent.
            assert len(client.bodies) == n + 1
        upstream.queue.put_nowait(events[-1])
        upstream.queue.put_nowait(None)
        async with asyncio.timeout(WAIT_S):
            await task
        assert (await _expected(events, True, False))[0] == b"".join(client.bodies)
    finally:
        task.cancel()
        await proxy.close_drains()


async def test_a_failed_client_write_ends_the_stream_as_upstream_lost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A send that raises (not a disconnect: uvicorn's send drops data silently after
    one) ends the stream as a failed writer task did before: logged, `upstream_lost`,
    billed what was received, the client not counted as gone, the upstream closed."""
    caplog.set_level(logging.ERROR, logger="loom_gateway.request")
    events = _text_stream(["a", "b", "c", "d"], final=False, done=False)
    client, event, resp, proxy = await _replay(
        events, True, True, client=Client(fail_at=2), end=False
    )
    assert [r for r in caplog.records if r.getMessage() == "stream task failed"]
    assert event.status == "aborted"
    assert not resp.client_gone and resp.lost == "upstream_lost"
    assert resp.drain is None
    v = proxy.metrics.registry.get_sample_value(
        "loom_gateway_stream_aborts_total", {"model": MODEL, "reason": "upstream_lost"}
    )
    assert v == 1
    assert event.completion_tokens == 4  # every event read before the stream ended
    assert len(client.bodies) == 2
