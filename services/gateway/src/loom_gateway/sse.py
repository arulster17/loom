"""Server-sent events from the engine: splitting, usage tracking, client rewriting.

The engine sends usage on every chunk (the gateway forces `continuous_usage_stats`) and
a final usage-only chunk (`choices: []`). The gateway tracks the usage of what it
received from the engine (`UsageTracker`), whether or not it reached the client, so a
stream cut at any point is billed the engine's own counts, and shows the client only
what it asked for (contracts §9): no usage at all, the final usage chunk
(`include_usage`, with `cost_micros` added, §12), or per-chunk usage as well.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from json import encoder as _json_encoder
from typing import Any

DONE = b"[DONE]"
DONE_EVENT = b"data: [DONE]\n\n"


class SSEPayloads:
    """`data:` payloads of an SSE byte stream, one per event (comments and other fields
    dropped; multi-line data joined with newlines). An async iterator, as the async
    generator it replaces was; a reader may also take every payload of one network read
    at once (`source`, `feed`, `end`, `take_ready`), which `StreamResponse` does so that
    one read holding several events costs one await, not one per event.

    The split is the one the gateway always made: `\\r\\n` becomes `\\n` within each read
    (a pair split across two reads stays as it is), events end at a blank line (`\\n\\n`),
    and a last event without one is kept when the body ends."""

    __slots__ = ("_buf", "_chunks", "_ended", "_ready", "_source")

    def __init__(self, chunks: AsyncIterable[bytes]) -> None:
        self._chunks = chunks
        self._source: AsyncIterator[bytes] | None = None
        self._buf = b""
        self._ready: deque[bytes] = deque()
        self._ended = False

    @property
    def ended(self) -> bool:
        """The byte stream ended, failed or was closed: no more reads."""
        return self._ended

    def source(self) -> AsyncIterator[bytes]:
        """The byte iterator under the parser (its `__aiter__`, taken once)."""
        if self._source is None:
            self._source = self._chunks.__aiter__()
        return self._source

    def feed(self, chunk: bytes) -> list[bytes]:
        """The payloads completed by one network read, in order."""
        if b"\r" in chunk:
            chunk = chunk.replace(b"\r\n", b"\n")
        buf = self._buf
        if not buf:
            # The common read: exactly one single-line `data:` event.
            n = len(chunk)
            if chunk[:5] == b"data:" and chunk.find(b"\n") == n - 2 and chunk[n - 1 :] == b"\n":
                return [chunk[6 : n - 2] if chunk[5:6] == b" " else chunk[5 : n - 2]]
            buf = chunk
        else:
            buf += chunk
        out: list[bytes] = []
        start = 0
        find = buf.find
        while (end := find(b"\n\n", start)) >= 0:
            payload = _data(buf[start:end])
            if payload is not None:
                out.append(payload)
            start = end + 2
        self._buf = buf[start:] if start else buf
        return out

    def end(self) -> list[bytes]:
        """The byte stream ended: the last event if it had no blank line after it."""
        self._ended = True
        buf, self._buf = self._buf, b""
        if buf.strip():
            payload = _data(buf)
            if payload is not None:
                return [payload]
        return []

    def fail(self) -> None:
        """The byte stream raised: nothing more comes from it (as a failed generator)."""
        self._ended = True
        self._buf = b""

    def take_ready(self) -> list[bytes]:
        """Payloads already split and not yet taken by `__anext__`."""
        if not self._ready:
            return []
        out = list(self._ready)
        self._ready.clear()
        return out

    def __aiter__(self) -> SSEPayloads:
        return self

    async def __anext__(self) -> bytes:
        ready = self._ready
        while not ready:
            if self._ended:
                raise StopAsyncIteration
            source = self.source()
            try:
                chunk = await source.__anext__()
            except StopAsyncIteration:
                ready.extend(self.end())
                continue
            except BaseException:
                self.fail()
                raise
            ready.extend(self.feed(chunk))
        return ready.popleft()

    async def aclose(self) -> None:
        """Stop parsing (what closing the generator did; the byte stream is the caller's)."""
        self._ended = True
        self._buf = b""
        self._ready.clear()


def sse_payloads(chunks: AsyncIterable[bytes]) -> SSEPayloads:
    """`data:` payloads of an SSE byte stream, one per event (`SSEPayloads`)."""
    return SSEPayloads(chunks)


def _data(event: bytes) -> bytes | None:
    lines = [ln for ln in event.split(b"\n") if ln.startswith(b"data:")]
    if not lines:
        return None
    parts = [ln[5:][1:] if ln[5:6] == b" " else ln[5:] for ln in lines]
    return b"\n".join(parts)


# json.loads and json.dumps(obj, ensure_ascii=False, separators=(",", ":")) without their
# per-call Python layers: the same C scanner and encoder, built once. Their results are the
# same as json's (`test_gateway_sse_replay.py` compares them on every input it replays).
_DECODER = json.JSONDecoder()
# The decoder's own scanner (json.loads's `_default_decoder` has the same one).
_SCAN: Callable[[str, int], tuple[Any, int]] = _DECODER.scan_once  # type: ignore[attr-defined]
_WS = " \t\n\r"  # json.decoder.WHITESPACE
_C_ENCODER = getattr(_json_encoder, "c_make_encoder", None)
_ENCODE: Callable[[Any, int], Any] | None = (
    None
    if _C_ENCODER is None
    else _C_ENCODER(
        None,  # no circular check: the objects come from json.loads, never circular
        json.JSONEncoder().default,
        _json_encoder.encode_basestring,  # ensure_ascii=False
        None,
        ":",
        ",",
        False,
        False,
        True,
    )
)


def _loads(payload: bytes) -> Any:
    """json.loads(payload). Raises ValueError where json.loads does (and whatever else it
    raises, such as RecursionError, as it does)."""
    if payload[:1] != b"{" or payload[1:2] == b"\x00":
        # json.loads picks the encoding from the first bytes; an object starting with
        # `{` and no NUL after it is UTF-8 there. Anything else: json.loads itself.
        return json.loads(payload)
    s = payload.decode("utf-8", "surrogatepass")
    try:
        obj, end = _SCAN(s, 0)
    except StopIteration as e:
        raise json.JSONDecodeError("Expecting value", s, e.value) from None
    if end != len(s) and s[end:].strip(_WS):
        raise json.JSONDecodeError("Extra data", s, end)
    return obj


def _dumps(obj: Any) -> bytes:
    """json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()."""
    if _ENCODE is None:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    return "".join(_ENCODE(obj, 0)).encode()


def event_bytes(obj: Any) -> bytes:
    return b"".join((b"data: ", _dumps(obj), b"\n\n"))


def _raw_event(payload: bytes) -> bytes:
    return b"".join((b"data: ", payload, b"\n\n"))


@dataclass(slots=True)
class Processed:
    out: bytes | None  # the event to send to the client, None to drop it
    usage: dict[str, Any] | None  # engine usage carried by this chunk
    done: bool = False  # the [DONE] marker
    content: bool = False  # a chunk with choices (a token, role or finish)
    error: bool = False  # an in-stream engine error
    indices: tuple[int, ...] = ()  # the choices this chunk carries (content chunks)


class ChunkRewriter:
    def __init__(
        self,
        *,
        include_usage: bool,
        continuous_usage: bool,
        cost_of: Callable[[dict[str, Any]], int],
    ) -> None:
        self.include_usage = include_usage
        self.continuous_usage = continuous_usage
        self.cost_of = cost_of

    def process(self, payload: bytes) -> Processed:
        # A JSON object starts with `{`, which strip() keeps: only other payloads can be
        # the [DONE] marker.
        if payload[:1] != b"{" and payload.strip() == DONE:
            return Processed(DONE_EVENT, None, done=True)
        try:
            obj = _loads(payload)
        except ValueError:
            # Not JSON: pass through untouched; it carries no usage.
            return Processed(_raw_event(payload), None)
        if not isinstance(obj, dict):
            return Processed(_raw_event(payload), None)
        usage = obj.get("usage")
        usage = usage if isinstance(usage, dict) else None
        choices = obj.get("choices")
        if "error" in obj and not choices:
            return Processed(event_bytes(obj), usage, error=True)
        if not choices:
            # The final usage chunk (or an empty keep-alive chunk).
            if usage is None:
                return Processed(_raw_event(payload), None)
            if not self.include_usage:
                return Processed(None, usage)
            obj["usage"] = client_usage(usage, self.cost_of(usage))
            return Processed(event_bytes(obj), usage)
        indices = _choice_indices(choices)
        if "usage" not in obj or self.continuous_usage:
            return Processed(_raw_event(payload), usage, content=True, indices=indices)
        if self.include_usage:
            obj["usage"] = None  # OpenAI: usage is null on every chunk but the last
        else:
            del obj["usage"]
        return Processed(event_bytes(obj), usage, content=True, indices=indices)


def _choice_indices(choices: Any) -> tuple[int, ...]:
    if type(choices) is list and len(choices) == 1:
        # One choice (n = 1), the common chunk: its index if it is an int (not a bool).
        c = choices[0]
        if type(c) is dict:
            i = c.get("index", 0)
            if type(i) is int:
                return (i,)
    if not isinstance(choices, list):
        return (0,)
    out = []
    for c in choices:
        i = c.get("index", 0) if isinstance(c, dict) else 0
        out.append(i if isinstance(i, int) and not isinstance(i, bool) else 0)
    return tuple(dict.fromkeys(out)) or (0,)


class UsageTracker:
    """The engine usage of a set of events: the gateway keeps one for every event
    received from the engine (what is billed) and one for those sent to the client.

    The final usage chunk (no choices) is the engine's total and wins once seen. Before
    it, vLLM's continuous usage on a chunk counts the prompt and **that chunk's own
    choice** only (with `n > 1` the choices interleave, each with its own running
    count), so a stream cut early is billed the prompt once plus, per choice index, the
    highest count received. Cached tokens are only in the final chunk (0 before it).
    """

    __slots__ = ("final", "per_choice", "prompt")

    def __init__(self) -> None:
        self.final: dict[str, Any] | None = None
        self.prompt = 0
        self.per_choice: dict[int, int] = {}

    def add(self, p: Processed) -> None:
        usage = p.usage
        if usage is None:
            return
        indices = p.indices
        if not indices:
            self.final = usage
            return
        prompt = _as_int(usage.get("prompt_tokens"))
        completion = _as_int(usage.get("completion_tokens"))
        if prompt > self.prompt:
            self.prompt = prompt
        per_choice = self.per_choice
        for i in indices:
            # Every choice seen gets an entry, a count of 0 included.
            seen = per_choice.get(i)
            if seen is None or completion > seen:
                per_choice[i] = completion

    @property
    def usage(self) -> dict[str, Any] | None:
        if self.final is not None:
            return self.final
        if not self.per_choice:
            return None
        completion = sum(self.per_choice.values())
        return {
            "prompt_tokens": self.prompt,
            "completion_tokens": completion,
            "total_tokens": self.prompt + completion,
        }


def _as_int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def token_counts(usage: dict[str, Any] | None) -> tuple[int, int, int]:
    """(prompt, completion, cached prompt) from an engine usage object; zeros if absent."""
    if not usage:
        return 0, 0, 0
    prompt = _as_int(usage.get("prompt_tokens"))
    completion = _as_int(usage.get("completion_tokens"))
    details = usage.get("prompt_tokens_details")
    cached = _as_int(details.get("cached_tokens")) if isinstance(details, dict) else 0
    return prompt, completion, min(cached, prompt)


def client_usage(usage: dict[str, Any], cost: int) -> dict[str, Any]:
    """The usage object the client sees: OpenAI's fields, cached tokens always present,
    and the charge in micro-dollars (contracts §12)."""
    prompt, completion, cached = token_counts(usage)
    out = dict(usage)
    out["prompt_tokens"] = prompt
    out["completion_tokens"] = completion
    out["total_tokens"] = prompt + completion
    details = out.get("prompt_tokens_details")
    out["prompt_tokens_details"] = {
        **(details if isinstance(details, dict) else {}),
        "cached_tokens": cached,
    }
    out["cost_micros"] = cost
    return out
