"""The serving pod's traffic warm-up and compile probe, before the pod is ready (part 2 of
the Cause A fix of the C10 FAIL of 2026-12-10, release a0f7154; the plan's PR 2).

Cause A (measured on 2026-12-10): vLLM 0.30.0's engine stopped five times, 2.5 to 6.8 s
each, to JIT-compile Triton sampling kernels the first time a sampled request shared a
batch with greedy ones, because every pod starts with an empty compile cache. Part 1 (a
vLLM plugin) registers the four top-k/top-p kernels with vLLM's own warm-up. This file
sends what that warm-up does not cover, then shows that customer-like traffic compiles
nothing more before the manager may route to the pod.

serve_engine runs it twice, after the isolation checks, as the engine uid, with the
image's `python3 -I -c <this file>` (standard library only; its source reaches the pod as
serve_engine's `WARMUP_B64`), on `127.0.0.1:<port>`, straight to the engine (never
through the proxy or the gateway):

1. `warm` (stage `traffic_warm`): W1, W2, W3 below. It may compile; each file it makes
   under the watched directories is recorded with its kernel name (information).
   - W1, the Gumbel mix, co-scheduled: a greedy stream G (`temperature 0`, `ignore_eos`,
     `max_tokens` 4096) runs while each sampled item is sent, one at a time, streamed.
     Per item all three must hold, else exit 3 naming the item: (a) G sent a chunk
     before the item was sent and another after the item's reply, and has not ended;
     (b) a `/metrics` read made while the item still streamed shows
     `vllm:num_requests_running >= 2`; (c) `vllm:num_preemptions_total` did not move.
   - W2, the logprobs classes: chat `logprobs true` with each `top_logprobs` class,
     completions `logprobs` with the same, completions `echo` with `logprobs 1` (a 4xx
     answer to echo is recorded as refused).
   - W3, each other sampling field the gateway lets through, alone and once beside a
     running greedy stream (beside or not is recorded, not judged).
2. `probe` (stage `compile_probe`), P: it must compile nothing. A snapshot of every file
   under the watched directories (the engine's home and /tmp), the engine log's size and
   the compiler processes of the engine's session; then rounds of requests all in flight
   at once (1 greedy + B-1 default-sampled at each B of the probe's sizes, k-only and
   p-only beside a greedy row, all-seeded) and one replay of W1, W2 and W3. It passes
   only when no file under the watched directories is new or changed (except
   `usage_stats.json`, vLLM's own usage report), no compiler process of the engine's
   session was seen at any 1 s look, and the engine log gained no "during inference" JIT
   monitor line. It is never retried: a compile in P fills the pod's cache, so a second
   P would pass by construction and hide the missed key.

Exit codes (serve_engine names each in its `loom-error`): 0 clean; 2 a compile in P;
3 co-scheduling not shown (W1); 4 an engine error (a non-200 answer where 200 is needed,
a broken stream, no answer within the stall bound, requests still running at the end);
5 the start's deadline reached; 6 P could not check (its file walk stopped at its bound,
the engine log unreadable); 64 a usage error. An uncaught error exits 1 with Python's
traceback.

Output: one JSON object per line on stdout (serve_engine appends it to
`$LOG_DIR/warmup.jsonl`, root's file): `start`, `item`, `round`, `files`, `result` (see
`Recorder`); on stderr (serve_engine keeps it in `$LOG_DIR/warmup.log`) one progress line
per step, then `loom-sys traffic_warm ...` or `loom-sys compile_probe clean ...` on
success (a clean P first writes `loom-warmup-mark since=<epoch> log_offset=<bytes>`: the
time before its first file look and the engine log's size at its end, where serve_engine
starts the compile guard's watch), or `loom-warmup-error <reason>` on failure. Never a
prompt or a completion's text: names, sampling fields, status, timings and counts only.

Time: everything ends by `--deadline` (serve_engine's own start deadline: no new number);
each request and each wait is bounded by `--stall-s` (serve_engine's ENGINE_STALL_S, the
bound it already gives the engine's first completion) or what is left before the
deadline, whichever is shorter.
"""

from __future__ import annotations

import contextlib
import http.client
import itertools
import json
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

VERSION = 1

EXIT_CLEAN = 0
EXIT_COMPILE = 2
EXIT_COSCHED = 3
EXIT_ENGINE = 4
EXIT_DEADLINE = 5
EXIT_UNCHECKED = 6
EXIT_USAGE = 64

# The fixed synthetic prompt (never logged).
PROMPT = "Hello"
# G, the greedy stream (the plan's numbers): far from its end while the items run, so the
# scheduler never skips it near max_tokens.
G_MAX_TOKENS = 4096
# G is running before W1 starts: this many chunks seen (design 2's "5 tokens").
G_MIN_CHUNKS = 5
# W1's items stream this many tokens (ignore_eos), so a /metrics read made after the
# first chunk lands while the item still runs (about 1.4 s at the 12-10 pod's ~43 ms per
# token, INFERRED). Who needs it: check (b).
W1_MAX_TOKENS = 32
W2_MAX_TOKENS = 2  # the plan's number: the logprobs key does not depend on length
W3_MAX_TOKENS = 8  # design 2's sampled items' length
# A required tool call shorter than this completes, so vLLM's parse of the call does not
# fail on truncated JSON (INFERRED; the item may still be refused, and is then recorded).
TOOLS_MAX_TOKENS = 128
P_MAX_TOKENS = 12  # the plan's number
# The probe's batch sizes (the plan, from design 2): Triton's integer classes (1, a
# multiple of 16, other), the edges of the split pipeline's S classes on 142 SMs, and
# its 64-row edge. The S edges are also recomputed from the SM count the engine logs
# (part 1's `loom-sampler-warmup registered ... num_sm=N` line), `probe_sizes`.
BASE_SIZES = (1, 2, 3, 4, 5, 8, 9, 16, 17, 18, 32, 35, 36, 48, 64, 65, 80)
K_ONLY_SIZES = (1, 16, 65, 80)
P_ONLY_SIZES = (1, 5, 65, 80)
SEEDED_SIZES = (1, 16, 65)
# vLLM 0.30.0 `v1/sample/ops/topk_topp_triton.py:983-984` and `_topp_split_count` (:992).
SPLIT_MAX_BATCH = 64
SPLIT_MAX_SPLITS = 32
# Every (integer class, block) pair of the logprobs kernel up to vLLM's max_logprobs 20:
# the plan's union of both designs' lists.
LOGPROB_CLASSES = (0, 1, 2, 3, 4, 7, 8, 14, 15, 16, 20)
# A walk past this many entries stops, and P then cannot pass: copied from the pod
# sampler's WATCH_MAX_ENTRIES (pod_sampler.py).
WATCH_MAX_ENTRIES = 50_000
# The compiler processes P looks for in the engine's session (the plan, design 2's list).
COMPILERS = frozenset(
    {"ptxas", "nvcc", "cicc", "nvlink", "cc1", "cc1plus", "gcc", "g++", "ld", "ninja"}
)
# The one file the engine writes after start-up that is not a compile (MEASURED on
# 2026-12-10: vLLM's usage report, 20:29:45 and 20:49:45).
ALLOWED_FILES = frozenset({"usage_stats.json"})
# How often P looks for compiler processes (the plan: "at any 1-s look").
PROC_EVERY_S = 1.0
# How often the end-of-phase wait reads /metrics for an idle engine: copied from the M4
# driver's wait_engine_idle (m4_items_usage.py, 0.5 s).
IDLE_POLL_S = 0.5

# Every request says who sent it (the engine's access log, stand-ins in tests).
USER_AGENT = f"loom-pod-warmup/{VERSION}"
# A clean P's stderr line for serve_engine, which hands it to the compile guard (part 3):
# `loom-warmup-mark since=<epoch> log_offset=<bytes>`.
MARK_PREFIX = "loom-warmup-mark "

INFERENCE_RE = re.compile(r"during inference: ([A-Za-z0-9_.:\-]+)")
PLUGIN_RE = re.compile(r"loom-sampler-warmup registered\b(.*)")
_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)")
RUNNING = "vllm:num_requests_running"
WAITING = "vllm:num_requests_waiting"
PREEMPTIONS = "vllm:num_preemptions_total"


_ticks = itertools.count(1)
_ticks_lock = threading.Lock()


def tick() -> int:
    """The next number of one process-wide sequence: the order in which this side saw
    events (a chunk read, a stream's end, a request sent, a /metrics read started).
    Exact where a clock is not (Windows' monotonic clock moves in ~15 ms steps)."""
    with _ticks_lock:
        return next(_ticks)


class Deadline(Exception):
    """The start's deadline was reached."""


class EngineError(Exception):
    """The engine answered wrong or not at all."""


class NotShown(Exception):
    """W1 could not show an item ran beside the greedy stream."""


class CompileFound(Exception):
    """P saw a compile."""


class Unchecked(Exception):
    """P could not make one of its checks."""


# ---------------------------------------------------------------------------- the matrix


@dataclass(frozen=True)
class Item:
    """One request: its name (records, errors), endpoint, the fields beside model,
    prompt or messages and max_tokens, its max_tokens, and whether a 4xx answer is
    recorded as refused instead of failing."""

    name: str
    endpoint: str  # "completions" or "chat"
    fields: dict[str, Any]
    max_tokens: int
    may_refuse: bool = False


GREEDY: dict[str, Any] = {"temperature": 0}
# W1: the sampled items the greedy stream runs beside (the plan's list).
W1_ITEMS: tuple[Item, ...] = tuple(
    Item(f"w1_{name}", "completions", fields, W1_MAX_TOKENS)
    for name, fields in (
        ("default", {}),  # the model's own sampling (generation_config)
        ("seed", {"seed": 1234}),
        ("temp07", {"temperature": 0.7, "top_p": 1, "top_k": -1}),
        ("greedy_presence", {"temperature": 0, "presence_penalty": 0.5}),
        ("p_only", {"top_k": -1, "top_p": 0.9}),
        ("k_only", {"top_k": 20, "top_p": 1}),
    )
)
W2_ITEMS: tuple[Item, ...] = (
    *(
        Item(
            f"w2_chat_top_logprobs_{k}",
            "chat",
            {"logprobs": True, "top_logprobs": k},
            W2_MAX_TOKENS,
        )
        for k in LOGPROB_CLASSES
    ),
    *(
        Item(f"w2_completions_logprobs_{k}", "completions", {"logprobs": k}, W2_MAX_TOKENS)
        for k in LOGPROB_CLASSES
    ),
    Item(
        "w2_completions_echo_logprobs_1",
        "completions",
        {"echo": True, "logprobs": 1},
        W2_MAX_TOKENS,
        may_refuse=True,
    ),
)
_SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
W3_ITEMS: tuple[Item, ...] = (
    Item("w3_min_p", "completions", {"min_p": 0.1}, W3_MAX_TOKENS),
    Item("w3_frequency_penalty", "completions", {"frequency_penalty": 0.5}, W3_MAX_TOKENS),
    Item("w3_presence_penalty", "completions", {"presence_penalty": 0.5}, W3_MAX_TOKENS),
    Item("w3_repetition_penalty", "completions", {"repetition_penalty": 1.1}, W3_MAX_TOKENS),
    Item("w3_logit_bias", "completions", {"logit_bias": {"0": -1}}, W3_MAX_TOKENS),
    Item(
        "w3_min_tokens_stop_token_ids",
        "completions",
        {"min_tokens": 2, "stop_token_ids": [0]},
        W3_MAX_TOKENS,
    ),
    Item("w3_n4", "completions", {"n": 4}, W3_MAX_TOKENS),
    Item("w3_n16", "completions", {"n": 16}, W3_MAX_TOKENS),
    Item("w3_json_object", "chat", {"response_format": {"type": "json_object"}}, W3_MAX_TOKENS),
    Item(
        "w3_json_schema",
        "chat",
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "city", "schema": _SCHEMA},
            }
        },
        W3_MAX_TOKENS,
    ),
    Item(
        "w3_tools_required",
        "chat",
        {
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "The weather in a city.",
                        "parameters": _SCHEMA,
                    },
                }
            ],
            "tool_choice": "required",
        },
        TOOLS_MAX_TOKENS,
        may_refuse=True,
    ),
    Item("w3_temp13", "completions", {"temperature": 1.3, "top_k": -1, "top_p": 1}, W3_MAX_TOKENS),
)
PATHS = {"completions": "/v1/completions", "chat": "/v1/chat/completions"}


def body(model: str, item: Item, **extra: Any) -> dict[str, Any]:
    """The request body: the model, the fixed prompt (or one user message), max_tokens,
    the item's fields, then `extra`."""
    out: dict[str, Any] = {"model": model, "max_tokens": item.max_tokens}
    if item.endpoint == "chat":
        out["messages"] = [{"role": "user", "content": PROMPT}]
    else:
        out["prompt"] = PROMPT
    out.update(item.fields)
    out.update(extra)
    return out


def recorded_fields(b: dict[str, Any]) -> dict[str, Any]:
    """What a record keeps of a body: everything but the model and the prompt text."""
    return {k: v for k, v in b.items() if k not in ("model", "prompt", "messages")}


# ---------------------------------------------------------------------------- probe sizes


def split_count(batch: int, num_sm: int) -> int:
    """vLLM 0.30.0's `_topp_split_count` (topk_topp_triton.py:992-996): S for a batch."""
    splits = 1
    while splits < SPLIT_MAX_SPLITS and splits * 2 * batch <= num_sm:
        splits *= 2
    return splits


def probe_sizes(num_sms: Iterable[int]) -> list[int]:
    """BASE_SIZES plus, for each SM count, both sides of every edge where S changes up to
    the split pipeline's 64-row edge."""
    sizes = set(BASE_SIZES)
    for num_sm in num_sms:
        prev: int | None = split_count(1, num_sm)
        for b in range(2, SPLIT_MAX_BATCH + 2):
            cur = split_count(b, num_sm) if b <= SPLIT_MAX_BATCH else None
            if cur != prev:
                sizes.update((b - 1, b))
            prev = cur
    return sorted(sizes)


def plugin_facts(text: str) -> dict[str, list[int]]:
    """`num_sm` and `max_num_seqs` from part 1's `loom-sampler-warmup registered` lines,
    found anywhere in a line (the engine prefixes each, `(EngineCore pid=N) `; one line
    per tensor-parallel rank)."""
    out: dict[str, list[int]] = {"num_sm": [], "max_num_seqs": []}
    for line in text.splitlines():
        m = PLUGIN_RE.search(line)
        if m is None:
            continue
        for key in out:
            k = re.search(rf"\b{key}=(\d+)", m.group(1))
            if k is not None and int(k.group(1)) not in out[key]:
                out[key].append(int(k.group(1)))
    return out


# ---------------------------------------------------------------------------- the engine


def parse_metrics(text: str) -> dict[str, float]:
    """Prometheus text as {name: value}, summed over labels (every `vllm:` sample)."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line.startswith("vllm:"):
            continue
        m = _SAMPLE_RE.match(line)
        if m is None:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        out[m.group(1)] = out.get(m.group(1), 0.0) + value
    return out


@dataclass
class Engine:
    """The engine on loopback, every call bounded by `stall_s` and the deadline."""

    port: int
    deadline: float  # epoch seconds
    stall_s: float

    def timeout(self) -> float:
        left = self.deadline - time.time()
        if left <= 0:
            raise Deadline("the start's deadline was reached")
        return min(self.stall_s, left)

    def connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout())

    def _call(self, method: str, path: str, data: dict[str, Any] | None) -> tuple[int, bytes]:
        conn = self.connect()
        try:
            payload = None if data is None else json.dumps(data).encode()
            headers = {"User-Agent": USER_AGENT}
            if data is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        except TimeoutError as e:
            self.timeout()  # a Deadline when that is why
            raise EngineError(f"{method} {path}: no answer within {self.stall_s:g}s") from e
        except OSError as e:
            raise EngineError(f"{method} {path}: {type(e).__name__}: {e}"[:200]) from e
        finally:
            conn.close()

    def metrics(self) -> dict[str, float]:
        status, raw = self._call("GET", "/metrics", None)
        if status != 200:
            raise EngineError(f"GET /metrics: HTTP {status}")
        return parse_metrics(raw.decode("utf-8", "replace"))

    def post(self, endpoint: str, data: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """POST a non-streamed request: (status, the JSON answer or None)."""
        status, raw = self._call("POST", PATHS[endpoint], data)
        try:
            doc = json.loads(raw)
        except ValueError:
            return status, None
        return status, doc if isinstance(doc, dict) else None


def error_text(doc: dict[str, Any] | None) -> str:
    """The engine's error message (never a completion), short."""
    if not doc:
        return ""
    err = doc.get("error", doc.get("message", ""))
    if isinstance(err, dict):
        err = err.get("message", "")
    return str(err)[:200]


def completion_tokens(doc: dict[str, Any] | None) -> int | None:
    usage = (doc or {}).get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
        return int(usage["completion_tokens"])
    return None


class Stream(threading.Thread):
    """One streamed request read in its own thread: when each chunk came (`tick()`),
    whether `[DONE]` came, when it ended, its status and error. Never keeps a chunk's
    text."""

    def __init__(self, engine: Engine, endpoint: str, data: dict[str, Any], name: str) -> None:
        super().__init__(name=f"stream-{name}", daemon=True)
        self.engine = engine
        self.endpoint = endpoint
        self.data = data
        self.label = name
        self.cond = threading.Condition()
        self.chunks: list[int] = []  # tick() of each chunk
        self.done = False  # [DONE] seen
        self.ended_at: int | None = None  # tick() of its end
        self.status: int | None = None
        self.error: str | None = None
        self._conn: http.client.HTTPConnection | None = None
        # The request's socket, kept apart from `_conn`: http.client hands it to the
        # response and drops `_conn.sock` when the answer closes the connection (HTTP/1.0,
        # `Connection: close`), and `close()` must still reach it.
        self._sock: socket.socket | None = None
        self._closing = False

    def run(self) -> None:
        try:
            conn = self.engine.connect()
            self._conn = conn
            conn.request(
                "POST",
                PATHS[self.endpoint],
                body=json.dumps(self.data).encode(),
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            )
            self._sock = conn.sock
            if self._closing:  # dropped while it was being sent
                self.close()
            resp = conn.getresponse()
            self.status = resp.status
            if resp.status != 200:
                try:
                    doc = json.loads(resp.read())
                except ValueError:
                    doc = None
                self.error = (
                    f"HTTP {resp.status} {error_text(doc if isinstance(doc, dict) else None)}"
                )
                return
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                if line[5:].strip() == b"[DONE]":
                    self.done = True
                    break
                with self.cond:
                    self.chunks.append(tick())
                    self.cond.notify_all()
        except Exception as e:  # a closed G, a timeout, a reset: recorded, judged by the caller
            if not self._closing:
                self.error = f"{type(e).__name__}: {e}"[:200]
        finally:
            with self.cond:
                self.ended_at = tick()
                self.cond.notify_all()
            if self._conn is not None:
                self._conn.close()

    def _wait(self, pred: Callable[[], bool], timeout: float) -> bool:
        with self.cond:
            return self.cond.wait_for(pred, timeout=timeout)

    def wait_chunks(self, n: int, timeout: float) -> bool:
        """Until `n` chunks came or the stream ended; whether `n` came."""
        self._wait(lambda: len(self.chunks) >= n or self.ended_at is not None, timeout)
        return len(self.chunks) >= n

    def chunk_before(self, t: int) -> bool:
        with self.cond:
            return any(c < t for c in self.chunks)

    def wait_chunk_after(self, t: int, timeout: float) -> bool:
        """Until a chunk came after `t` (a `tick()`) or the stream ended; whether one came
        while the stream was still open."""

        def after() -> bool:
            return bool(self.chunks) and self.chunks[-1] > t

        self._wait(lambda: after() or self.ended_at is not None, timeout)
        with self.cond:
            return after() and self.ended_at is None

    def close(self) -> None:
        """Drop the connection: the engine aborts the request."""
        self._closing = True
        sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def finish(self, timeout: float) -> None:
        self.join(timeout)
        if self.is_alive():
            self.close()
            self.join(timeout)


# ---------------------------------------------------------------------------- files, procs, log


@dataclass
class Walk:
    """Every file under some directories: path -> (mtime_ns, size, inode)."""

    files: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    entries: int = 0
    truncated: bool = False
    unreadable: int = 0  # directories the walk could not list


def walk(dirs: Sequence[str], limit: int | None = None) -> Walk:
    """Every regular file and link under `dirs` (not followed); stops past `limit`
    (`WATCH_MAX_ENTRIES` when None)."""
    limit = WATCH_MAX_ENTRIES if limit is None else limit
    out = Walk()
    stack = [d for d in dirs if d]
    while stack and not out.truncated:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    out.entries += 1
                    if out.entries > limit:
                        out.truncated = True
                        break
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False) or e.is_symlink():
                            st = e.stat(follow_symlinks=False)
                            out.files[e.path] = (st.st_mtime_ns, st.st_size, st.st_ino)
                    except OSError:
                        continue
        except FileNotFoundError:
            continue
        except OSError:
            out.unreadable += 1
    return out


def written(before: Walk, after: Walk) -> list[str]:
    """Files in `after` that are new or changed since `before`, sorted."""
    return sorted(p for p, v in after.files.items() if before.files.get(p) != v)


def offending(paths: Iterable[str]) -> list[str]:
    """`written` paths minus the allowed ones (`ALLOWED_FILES`, by base name)."""
    return [p for p in paths if os.path.basename(p) not in ALLOWED_FILES]


def kernel_name(path: str) -> str:
    """A compile cache file's kernel name (Triton names each file after its kernel)."""
    name = os.path.basename(path)
    stem = name.split(".", 1)[0] or name
    return stem.removeprefix("__grp__")


def kernel_names(paths: Iterable[str]) -> list[str]:
    return sorted({kernel_name(p) for p in paths})


def proc_stat(text: str) -> tuple[str, int] | None:
    """(comm, session) from `/proc/<pid>/stat` (comm may hold spaces and parentheses)."""
    open_at, close_at = text.find("("), text.rfind(")")
    if open_at < 0 or close_at < open_at:
        return None
    rest = text[close_at + 2 :].split()
    try:
        return text[open_at + 1 : close_at], int(rest[3])
    except (IndexError, ValueError):
        return None


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def session_of(pid: int, proc: str) -> int:
    """The session of `pid` (the engine leads its own: serve_engine starts it under
    setsid), or `pid` when /proc cannot say."""
    got = proc_stat(_read(f"{proc}/{pid}/stat") or "")
    return pid if got is None else got[1]


def compilers(session: int, proc: str) -> list[tuple[int, str]]:
    """The compiler processes (`COMPILERS`) of a session: (pid, comm)."""
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return []
    out = []
    for pid in pids:
        got = proc_stat(_read(f"{proc}/{pid}/stat") or "")
        if got is not None and got[1] == session and got[0] in COMPILERS:
            out.append((int(pid), got[0]))
    return sorted(out)


class ProcWatch(threading.Thread):
    """Every PROC_EVERY_S, the session's compiler processes, kept (first seen)."""

    def __init__(self, session: int, proc: str) -> None:
        super().__init__(name="procwatch", daemon=True)
        self.session = session
        self.proc = proc
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.seen: dict[int, str] = {}
        self.looks = 0

    def look(self) -> None:
        found = compilers(self.session, self.proc)
        with self.lock:
            self.looks += 1
            for pid, comm in found:
                self.seen.setdefault(pid, comm)

    def run(self) -> None:
        while not self.stopping.is_set():
            self.look()
            self.stopping.wait(PROC_EVERY_S)

    def stop(self) -> None:
        self.stopping.set()
        self.join()
        self.look()  # one last look at the end of P


def log_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError as e:
        raise Unchecked(f"cannot read the engine log {path}: {type(e).__name__}") from e


def inference_lines(path: str, offset: int) -> list[str]:
    """The kernel names of the JIT monitor's "during inference" lines after `offset`."""
    names: list[str] = []
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for raw in f:
                m = INFERENCE_RE.search(raw.decode("utf-8", "replace"))
                if m is not None:
                    names.append(m.group(1).rstrip("."))
    except OSError as e:
        raise Unchecked(f"cannot read the engine log {path}: {type(e).__name__}") from e
    return names


# ---------------------------------------------------------------------------- records


class Recorder:
    """The JSON lines on `out` (warmup.jsonl) and the progress lines on `err`.

    Every line has `kind`, `phase` (`warm` or `probe`) and `t` (epoch seconds). Kinds:
    `start` (version, port, model, engine pid and session, uid, deadline, stall bound,
    watched directories); `sizes` (P: the batch sizes, `num_sm` and `max_num_seqs` as
    the engine logged them, and where the sizes came from); `g` (a greedy stream: name,
    chunks, error); `item` (group `W1`/`W2`/`W3`, name, endpoint, fields, status, ms,
    tokens or chunks, refused, error; W1's carry `cosched`: `g_chunk_before`,
    `g_chunk_after`, `read_during_item`, `running`, `preemptions_moved`); `beside` (W3:
    name, `beside_g`); `round` (P: name, `b`, statuses, ms); `files` (the new or changed
    files and their kernel names; P adds `offending`, `inference`, `compilers`,
    `proc_looks`, and the compile guard's baseline `guard_since` and `log_end`); `result`
    (ok, exit, reason, seconds, counts)."""

    def __init__(self, out: TextIO, err: TextIO, phase: str) -> None:
        self.out = out
        self.err = err
        self.phase = phase

    def write(self, kind: str, **fields: Any) -> None:
        obj = {"kind": kind, "phase": self.phase, "t": round(time.time(), 3), **fields}
        self.out.write(json.dumps(obj, separators=(",", ":"), default=str) + "\n")
        self.out.flush()

    def say(self, text: str) -> None:
        self.err.write(f"{time.time():.3f} pod_warmup {self.phase}: {text}\n")
        self.err.flush()

    def line(self, text: str) -> None:
        self.err.write(text + "\n")
        self.err.flush()


@dataclass
class Config:
    mode: str
    port: int
    model: str
    engine_pid: int
    engine_log: str
    watch: list[str]
    deadline: float
    stall_s: float
    proc: str = "/proc"


# ---------------------------------------------------------------------------- the steps


@dataclass
class Counts:
    items: int = 0
    refused: list[str] = field(default_factory=list)
    beside: int = 0


def send(
    eng: Engine, rec: Recorder, cfg: Config, item: Item, group: str, counts: Counts, **extra: Any
) -> None:
    """One non-streamed request: 200, or a recorded refusal for a `may_refuse` item;
    anything else is an EngineError naming it."""
    data = body(cfg.model, item, **extra)
    t0 = time.monotonic()
    status, doc = eng.post(item.endpoint, data)
    ms = round((time.monotonic() - t0) * 1000, 1)
    refused = status != 200 and item.may_refuse and 400 <= status < 500
    rec.write(
        "item",
        group=group,
        name=item.name,
        endpoint=item.endpoint,
        fields=recorded_fields(data),
        status=status,
        ms=ms,
        tokens=completion_tokens(doc),
        refused=refused,
        **({"error": error_text(doc)} if status != 200 else {}),
    )
    counts.items += 1
    if refused:
        counts.refused.append(item.name)
        rec.say(f"{item.name} refused: HTTP {status}")
        return
    if status != 200:
        raise EngineError(f"{item.name}: HTTP {status} {error_text(doc)}".strip())


def start_g(eng: Engine, cfg: Config, name: str) -> Stream:
    """Start the greedy stream G and wait until it runs (G_MIN_CHUNKS chunks)."""
    g_item = Item(name, "completions", {**GREEDY, "ignore_eos": True, "stream": True}, G_MAX_TOKENS)
    g = Stream(eng, "completions", body(cfg.model, g_item), name)
    g.start()
    if not g.wait_chunks(G_MIN_CHUNKS, eng.timeout()):
        g.close()
        eng.timeout()
        raise EngineError(f"{name}: no {G_MIN_CHUNKS} chunks ({g.error or 'ended'})")
    return g


def w1(eng: Engine, rec: Recorder, cfg: Config, counts: Counts, *, judge: bool) -> None:
    """W1: each sampled item streamed beside G. `judge`: a failed check is NotShown
    (warm); otherwise only recorded (P's replay)."""
    g = start_g(eng, cfg, "w1_g")
    try:
        m = eng.metrics()
        if m.get(RUNNING, 0.0) < 1:
            fail = f"G not counted as running ({RUNNING} {m.get(RUNNING, 0.0):g})"
            if judge:
                raise NotShown(fail)
            rec.say(fail)
        for item in W1_ITEMS:
            w1_item(eng, rec, cfg, g, item, counts, judge=judge)
    finally:
        end_g(rec, g, eng)


def end_g(rec: Recorder, g: Stream, eng: Engine) -> None:
    """Drop G (the engine aborts it) and record it."""
    g.close()
    g.finish(eng.stall_s)
    rec.write("g", name=g.label, chunks=len(g.chunks), error=g.error)


def w1_item(
    eng: Engine, rec: Recorder, cfg: Config, g: Stream, item: Item, counts: Counts, *, judge: bool
) -> None:
    m0 = eng.metrics()
    if PREEMPTIONS not in m0:
        raise NotShown(f"{item.name}: the engine exposes no {PREEMPTIONS}")
    p0 = m0[PREEMPTIONS]
    t_sent, sent_at = tick(), time.perf_counter()
    before = g.chunk_before(t_sent) and g.ended_at is None
    data = body(cfg.model, item, ignore_eos=True, stream=True)
    s = Stream(eng, item.endpoint, data, item.name)
    s.start()
    if not s.wait_chunks(1, eng.timeout()):
        s.finish(eng.timeout())
        raise EngineError(f"{item.name}: no first chunk ({s.error or 'ended'})")
    # The read is during the item when it was sent before the item's stream ended (as
    # this side saw it); the running count it gets is the proof (b) rests on.
    t_read = tick()
    running = eng.metrics().get(RUNNING, 0.0)
    s.finish(eng.timeout())
    if s.is_alive():
        raise EngineError(f"{item.name}: the stream did not end within {eng.stall_s:g}s")
    if s.status != 200 or s.error is not None or not s.done:
        raise EngineError(f"{item.name}: {s.error or 'no [DONE]'}")
    assert s.ended_at is not None
    during = s.ended_at > t_read
    after = g.wait_chunk_after(s.ended_at, eng.timeout())
    p2 = eng.metrics().get(PREEMPTIONS, p0)
    cosched = {
        "g_chunk_before": before,
        "g_chunk_after": after,
        "read_during_item": during,
        "running": running,
        "preemptions_moved": p2 - p0,
    }
    rec.write(
        "item",
        group="W1",
        name=item.name,
        endpoint=item.endpoint,
        fields=recorded_fields(data),
        status=s.status,
        ms=round((time.perf_counter() - sent_at) * 1000, 1),
        chunks=len(s.chunks),
        cosched=cosched,
    )
    counts.items += 1
    problems = []
    if not before:
        problems.append("G sent no chunk before it was sent")
    if not after:
        problems.append("G ended or sent no chunk after its reply")
    if not during:
        problems.append("it ended before the /metrics read")
    elif running < 2:
        problems.append(f"{RUNNING} was {running:g} during it")
    if p2 != p0:
        problems.append(f"{PREEMPTIONS} moved by {p2 - p0:g}")
    if problems:
        text = f"{item.name}: " + "; ".join(problems)
        if judge:
            raise NotShown(text)
        rec.say(f"replay, not judged: {text}")


def w2(eng: Engine, rec: Recorder, cfg: Config, counts: Counts) -> None:
    for item in W2_ITEMS:
        send(eng, rec, cfg, item, "W2", counts)


def w3(eng: Engine, rec: Recorder, cfg: Config, counts: Counts) -> None:
    """Each item alone, then each beside a running G (recorded, not judged)."""
    for item in W3_ITEMS:
        send(eng, rec, cfg, item, "W3", counts)
    g = start_g(eng, cfg, "w3_g")
    try:
        for item in W3_ITEMS:
            beside_item = Item(
                f"{item.name}@g", item.endpoint, item.fields, item.max_tokens, item.may_refuse
            )
            t0 = tick()
            before = g.chunk_before(t0) and g.ended_at is None
            send(eng, rec, cfg, beside_item, "W3", counts)
            beside = before and g.wait_chunk_after(tick(), eng.timeout())
            rec.write("beside", name=beside_item.name, beside_g=beside)
            counts.beside += int(beside)
    finally:
        end_g(rec, g, eng)


def wait_idle(eng: Engine) -> None:
    """Until the engine runs and queues no request (G's abort included), within the stall
    bound: the manager must not see warm-up requests as demand once the pod is ready."""
    limit = time.monotonic() + eng.timeout()
    while True:
        m = eng.metrics()
        if m.get(RUNNING, 0.0) == 0 and m.get(WAITING, 0.0) == 0:
            return
        if time.monotonic() >= limit:
            raise EngineError(
                f"the engine still runs {m.get(RUNNING, 0.0):g} and queues "
                f"{m.get(WAITING, 0.0):g} warm-up requests after {eng.stall_s:g}s"
            )
        time.sleep(IDLE_POLL_S)


def round_requests(model: str, kind: str, b: int) -> list[tuple[str, dict[str, Any]]]:
    """One P round of `b` requests: `mix` 1 greedy + (b-1) default-sampled; `k_only` /
    `p_only` 1 greedy + (b-1) of that kind; `seeded` b seeded default-sampled. A round
    of one is that kind's sampled request alone (a lone greedy row compiles nothing the
    first token did not)."""
    sampled: dict[str, dict[str, Any]] = {
        "mix": {},
        "k_only": {"top_k": 20, "top_p": 1},
        "p_only": {"top_k": -1, "top_p": 0.9},
    }
    base = {"model": model, "prompt": PROMPT, "max_tokens": P_MAX_TOKENS, "ignore_eos": True}
    if kind == "seeded":
        return [("completions", {**base, "seed": 1234 + i}) for i in range(b)]
    rows = [("completions", {**base, **sampled[kind]}) for _ in range(b)]
    if b > 1:
        rows[0] = ("completions", {**base, **GREEDY})
    return rows


def run_round(
    eng: Engine, rec: Recorder, name: str, b: int, reqs: list[tuple[str, dict[str, Any]]]
) -> None:
    """All of `reqs` in flight at once (one thread each, released together)."""
    results: list[tuple[int, str] | None] = [None] * len(reqs)
    gate = threading.Barrier(len(reqs))
    timeout = eng.timeout()

    def one(i: int, endpoint: str, data: dict[str, Any]) -> None:
        try:
            gate.wait(timeout)
            status, doc = eng.post(endpoint, data)
            results[i] = (status, error_text(doc) if status != 200 else "")
        except Deadline:
            results[i] = (-2, "deadline")
        except Exception as e:  # recorded and judged below
            results[i] = (-1, f"{type(e).__name__}: {e}"[:200])

    t0 = time.monotonic()
    threads = [
        threading.Thread(target=one, args=(i, ep, d), daemon=True) for i, (ep, d) in enumerate(reqs)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, timeout - (time.monotonic() - t0)) + 1.0)
    statuses: dict[str, int] = {}
    bad: list[str] = []
    for r in results:
        key = "none" if r is None else str(r[0])
        statuses[key] = statuses.get(key, 0) + 1
        if r is None or r[0] != 200:
            bad.append("no answer" if r is None else (r[1] or f"HTTP {r[0]}"))
    rec.write(
        "round", name=name, b=b, statuses=statuses, ms=round((time.monotonic() - t0) * 1000, 1)
    )
    if any(r is not None and r[0] == -2 for r in results):
        raise Deadline("the start's deadline was reached")
    if bad:
        raise EngineError(f"probe round {name} b={b}: {len(bad)} of {len(reqs)} failed: {bad[0]}")


# ---------------------------------------------------------------------------- the phases


def run_warm(cfg: Config, eng: Engine, rec: Recorder) -> tuple[int, str, dict[str, Any]]:
    counts = Counts()
    before = walk(cfg.watch)
    w1(eng, rec, cfg, counts, judge=True)
    wait_idle(eng)
    w2(eng, rec, cfg, counts)
    w3(eng, rec, cfg, counts)
    wait_idle(eng)
    after = walk(cfg.watch)
    new = written(before, after)
    kernels = kernel_names(offending(new))
    rec.write(
        "files", new=new, kernels=kernels, truncated=after.truncated, unreadable=after.unreadable
    )
    shown = ",".join(kernels[:10]) + (f",+{len(kernels) - 10}" if len(kernels) > 10 else "")
    rec.line(
        f"loom-sys traffic_warm ok items={counts.items} refused={len(counts.refused)}"
        f" beside={counts.beside} new_files={len(new)} kernels={shown or 'none'}"
    )
    return EXIT_CLEAN, "", {"items": counts.items, "refused": counts.refused, "new_files": len(new)}


def run_probe(cfg: Config, eng: Engine, rec: Recorder) -> tuple[int, str, dict[str, Any]]:
    facts = plugin_facts(_read_or_fail(cfg.engine_log))
    sizes = probe_sizes(facts["num_sm"])
    rec.write(
        "sizes",
        sizes=sizes,
        num_sm=facts["num_sm"] or None,
        max_num_seqs=facts["max_num_seqs"] or None,
        sizes_from="engine log num_sm" if facts["num_sm"] else "fixed list (no plugin line)",
    )
    session = session_of(cfg.engine_pid, cfg.proc)
    # The compile guard's file baseline (part 3): taken before P's first look, so a file
    # written after it is either P's (P fails) or the guard's (its mtime is later).
    guard_since = time.time()
    snap = walk(cfg.watch)
    offset = log_size(cfg.engine_log)
    watch = ProcWatch(session, cfg.proc)
    watch.start()
    rounds = 0
    counts = Counts()
    try:
        plan = [("mix", b) for b in sizes]
        plan += [("k_only", b) for b in K_ONLY_SIZES]
        plan += [("p_only", b) for b in P_ONLY_SIZES]
        plan += [("seeded", b) for b in SEEDED_SIZES]
        for kind, b in plan:
            run_round(eng, rec, kind, b, round_requests(cfg.model, kind, b))
            rounds += 1
        w1(eng, rec, cfg, counts, judge=False)
        wait_idle(eng)
        w2(eng, rec, cfg, counts)
        w3(eng, rec, cfg, counts)
        wait_idle(eng)
    finally:
        watch.stop()
    after = walk(cfg.watch)
    # The guard's engine-log baseline: taken before P reads its last lines, so a line
    # written after it is read by P, by the guard, or by both.
    log_end = log_size(cfg.engine_log)
    names = inference_lines(cfg.engine_log, offset)
    files = offending(written(snap, after))
    procs = sorted(set(watch.seen.values()))
    rec.write(
        "files",
        new=written(snap, after),
        offending=files,
        kernels=kernel_names(files),
        inference=names,
        compilers=procs,
        proc_looks=watch.looks,
        truncated=after.truncated or snap.truncated,
        unreadable=after.unreadable,
        guard_since=round(guard_since, 6),
        log_end=log_end,
    )
    if snap.truncated or after.truncated:
        raise Unchecked(f"the file walk passed {WATCH_MAX_ENTRIES} entries: not shown clean")
    if files or names or procs:
        kernels = sorted(set(names) | set(kernel_names(files)))
        parts = []
        if kernels:
            parts.append("kernels " + ",".join(kernels))
        if files:
            parts.append(f"{len(files)} files, first {files[0]}")
        if procs:
            parts.append("compiler processes " + ",".join(procs))
        raise CompileFound("; ".join(parts)[:300])
    # Where the compile guard starts watching (serve_engine passes it on as `--since` and
    # `--log-offset`), so nothing falls between P and the guard.
    rec.line(f"{MARK_PREFIX}since={guard_since:.6f} log_offset={log_end}")
    return EXIT_CLEAN, "", {"rounds": rounds, "items": counts.items, "sizes": len(sizes)}


def _read_or_fail(path: str) -> str:
    text = _read(path)
    if text is None:
        raise Unchecked(f"cannot read the engine log {path}")
    return text


def run(cfg: Config, out: TextIO, err: TextIO) -> int:
    rec = Recorder(out, err, cfg.mode)
    eng = Engine(cfg.port, cfg.deadline, cfg.stall_s)
    rec.write(
        "start",
        version=VERSION,
        port=cfg.port,
        model=cfg.model,
        engine_pid=cfg.engine_pid,
        session=session_of(cfg.engine_pid, cfg.proc),
        uid=os.getuid() if hasattr(os, "getuid") else None,
        deadline=cfg.deadline,
        stall_s=cfg.stall_s,
        watch=cfg.watch,
    )
    t0 = time.monotonic()
    code, reason = EXIT_ENGINE, ""
    extra: dict[str, Any] = {}
    try:
        if cfg.mode == "warm":
            code, reason, extra = run_warm(cfg, eng, rec)
        else:
            code, reason, extra = run_probe(cfg, eng, rec)
            took = round(time.monotonic() - t0, 1)
            rec.line(f"loom-sys compile_probe clean rounds={extra['rounds']} seconds={took}")
    except Deadline as e:
        code, reason = EXIT_DEADLINE, str(e)
    except CompileFound as e:
        code, reason = EXIT_COMPILE, str(e)
    except NotShown as e:
        code, reason = EXIT_COSCHED, str(e)
    except Unchecked as e:
        code, reason = EXIT_UNCHECKED, str(e)
    except EngineError as e:
        code, reason = EXIT_ENGINE, str(e)
    seconds = round(time.monotonic() - t0, 1)
    rec.write(
        "result", ok=code == EXIT_CLEAN, exit=code, reason=reason or None, seconds=seconds, **extra
    )
    if code != EXIT_CLEAN:
        rec.say(f"exit {code}: {reason}")
        rec.line("loom-warmup-error " + " ".join(reason.split()))
    else:
        rec.say(f"done in {seconds}s")
    return code


USAGE = (
    "pod_warmup: warm|probe --port N --model NAME --engine-pid N --engine-log PATH"
    " --watch D1,D2 --deadline EPOCH --stall-s N [--proc DIR]"
)


def parse_args(argv: Sequence[str]) -> Config | None:
    if not argv or argv[0] not in ("warm", "probe") or len(argv[1:]) % 2:
        return None
    args = dict(zip(argv[1::2], argv[2::2], strict=True))
    try:
        return Config(
            mode=argv[0],
            port=int(args["--port"]),
            model=args["--model"],
            engine_pid=int(args["--engine-pid"]),
            engine_log=args["--engine-log"],
            watch=[d for d in args["--watch"].split(",") if d],
            deadline=float(args["--deadline"]),
            stall_s=float(args["--stall-s"]),
            proc=args.get("--proc", "/proc"),
        )
    except (KeyError, ValueError):
        return None


def main(argv: Sequence[str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    cfg = parse_args(argv)
    if cfg is None:
        err.write(USAGE + "\n")
        err.write("loom-warmup-error usage: " + " ".join(argv[:1]) + "\n")
        return EXIT_USAGE
    return run(cfg, out, err)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
