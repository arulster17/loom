"""The serving pod's compile guard (part 3 of the pod fix for the C10 FAIL of 2026-12-10
on release a0f7154, Cause A: vLLM 0.30.0 stopped every stream on the pod for 2.5 to 6.8 s
to JIT-compile Triton sampling kernels under traffic). Measurement only: it never fails,
stops or slows the engine, and no gate reads it.

serve_engine starts it once the pod is ready to serve (after the isolation checks and the
must-be-clean compile probe, `pod_warmup.py`), detached, as the engine uid
(loomengine), under `nice -n 19` (and `ionice -c 3` where there is one), in its own
session, with `python3 -I -c <this file>`: the image's own Python, standard library only.
Its source reaches the pod as serve_engine's `GUARD_B64` variable (`loom_poolmgr.scripts`).
Its baseline (`--since`, `--log-offset`) is the clean probe's `loom-warmup-mark` line: files
written since just before the probe's first look, the engine log from the probe's end; with
no such line, its own start.
It runs apart from the pod sampler (`pod_sampler.py`), so a run with the sampler paused or
off still has it.

It looks for four signs that the engine compiled something after ready:

- `file`: a file under the watched directories (the engine's home, where Triton, Inductor
  and FlashInfer keep their caches, and /tmp) written after the baseline, every
  `WALK_EVERY_S`. Any file counts, whatever its name; `KNOWN_FILES` (vLLM's
  `usage_stats.json`, rewritten every 10 minutes on 2026-12-10) are listed as `known`
  lines, never as signs. Each file is classed `binary` (by extension: `BINARY_EXTS`) or
  `other`, with the kernel name its file name gives when it sits in a Triton cache;
- `compiler`: a compiler process (`COMPILERS`, by `/proc/<pid>/stat`'s command name) in the
  engine's session, every `LOOK_EVERY_S`; one line per process, when first seen (a compile
  shorter than a look can be missed: on 2026-12-10 one wrote 8 files and no 1 s look saw
  its `ptxas`);
- `monitor` and `autotune`: a line of the engine log, read from its end every
  `LOOK_EVERY_S`, from vLLM's JIT monitor (`... during inference: <kernel>`; with
  `--jit-monitor-verbose`, its constants and key) or Triton's autotuning print
  (`Triton autotuning for function ...`);
- `stall`: the engine's `vllm:num_requests_running` above 0 and its
  `vllm:generation_tokens_total` unchanged between two scrapes a look apart, with every GPU
  at 0% utilisation by a one-off `nvidia-smi` (asked only then). On 2026-12-10 this fired
  only inside the five stops (11 seconds, from the pod sampler's lines). A flat counter
  whose GPU could not be read is a `flat` line, not a sign.

It writes one JSON object per line to `<out>/compile-guard.jsonl`: a `start` line (the
baseline, the watched paths, its uid and nice value), a `sign` line per sign (`t`, `sign`
and its fields), `known` and `flat` lines, a `summary` line every `SUMMARY_EVERY_S` (signs
so far, looks, walks, its own CPU), and a `stop` line when the engine is gone (it then
exits) or on SIGTERM. Bounded as the sampler's file: past `max_bytes` the file becomes
`compile-guard.jsonl.1` (the one before is dropped). Errors go to stderr (serve_engine
sends it to `compile-guard.log`), at most one line per kind of error.

Numbers: `WALK_EVERY_S` 5 s, `WALK_MAX_ENTRIES` and `SCRAPE_TIMEOUT_S` are copied from the
pod sampler (`WATCH_EVERY_S`, `WATCH_MAX_ENTRIES`, `SCRAPE_TIMEOUT_S`); the record needs
them, and seconds of delay do not matter there. `LOOK_EVERY_S` 1 s is the sampler's
`EVERY_S`. `SMI_TIMEOUT_S`, `SUMMARY_EVERY_S`, `MAX_BYTES` and `TEXT_MAX` are this file's
own choices, not measured: a one-off nvidia-smi answers well under a second on a healthy
pod (the sampler's 1 s loop kept its rows under a second old on 2026-12-10), so 5 s only
bounds a hung one; a summary a minute shows the guard was alive over a window; a clean pod
writes a few lines, so 4 MiB per file only bounds a pod that keeps compiling.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

VERSION = 1
FILE_NAME = "compile-guard.jsonl"
MAX_BYTES = 4 * 1024 * 1024
LOOK_EVERY_S = 1.0
WALK_EVERY_S = 5.0
SUMMARY_EVERY_S = 60.0
WALK_MAX_ENTRIES = 50_000
SCRAPE_TIMEOUT_S = 5.0
SMI_TIMEOUT_S = 5.0
LOG_READ_MAX = 1024 * 1024  # engine-log bytes read per look; the rest on the next look
TEXT_MAX = 4000  # characters kept of a monitor line (verbose lines carry the key)
KNOWN_FILES = frozenset({"usage_stats.json"})
COMPILERS = frozenset(
    {"ptxas", "nvcc", "cicc", "nvlink", "cc1", "cc1plus", "gcc", "g++", "ld", "ninja"}
)
BINARY_EXTS = (".cubin", ".ptx", ".so", ".o", ".hsaco", ".fatbin", ".bin")
MONITOR_MARK = " during inference: "
AUTOTUNE_MARK = "Triton autotuning for function"
# vLLM 0.30.0's jit_monitor message: "<backend> <event> during inference: <kernel>[ (<detail>)].
# This causes ..."; its events are "kernel JIT compilation" (Triton) and "JIT compilation"
# (CuTeDSL, TileLang). A line of another shape is still a sign, with its text only.
_MONITOR_RE = re.compile(
    r"(\S+) ((?:kernel )?JIT compilation) during inference: (\S+?)(?: \((.*)\))?\. This causes"
)
_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)")
_UNAVAILABLE = {"[N/A]", "N/A", "[Not Supported]", "[Unknown Error]", ""}


# ---------------------------------------------------------------------------- parsing


def parse_proc_stat(text: str) -> tuple[str, str, int] | None:
    """(comm, state, session) from `/proc/<pid>/stat` (comm may hold spaces and
    parentheses: split after the last `)`)."""
    open_at, close_at = text.find("("), text.rfind(")")
    if open_at < 0 or close_at < open_at:
        return None
    rest = text[close_at + 2 :].split()
    try:
        return text[open_at + 1 : close_at], rest[0], int(rest[3])
    except (IndexError, ValueError):
        return None


def engine_counters(text: str) -> tuple[float, float] | None:
    """(`vllm:num_requests_running`, `vllm:generation_tokens_total`) from Prometheus text,
    each summed over labels; None when either is missing."""
    running = gen = None
    for line in text.splitlines():
        if not line.startswith("vllm:"):
            continue
        m = _SAMPLE_RE.match(line)
        if m is None or m.group(1) not in (
            "vllm:num_requests_running",
            "vllm:generation_tokens_total",
        ):
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        if m.group(1) == "vllm:num_requests_running":
            running = (running or 0.0) + value
        else:
            gen = (gen or 0.0) + value
    if running is None or gen is None:
        return None
    return running, gen


def gpu_utils(text: str) -> list[int | None]:
    """`nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits`'s lines as
    integers (None when unavailable)."""
    out: list[int | None] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s in _UNAVAILABLE:
            out.append(None)
            continue
        try:
            out.append(int(float(s)))
        except ValueError:
            out.append(None)
    return out


def classify(path: str) -> tuple[str, str | None]:
    """A new file's class (`binary` by extension, else `other`) and, in a Triton cache, the
    kernel its name gives (`_topk_topp_kernel.cubin`, `__grp___topk_topp_kernel.json`)."""
    name = path.rsplit("/", 1)[-1]
    cls = "binary" if name.endswith(BINARY_EXTS) else "other"
    kernel = None
    if "/triton/" in path:
        kernel = name.split(".", 1)[0].removeprefix("__grp__") or None
    return cls, kernel


def monitor_sign(line: str) -> dict[str, Any] | None:
    """A sign from one engine-log line, or None: vLLM's JIT monitor (anywhere in the line:
    the engine process prefixes `(EngineCore pid=N) `) or Triton's autotuning print."""
    if MONITOR_MARK in line:
        m = _MONITOR_RE.search(line)
        out: dict[str, Any] = {"sign": "monitor", "text": line[:TEXT_MAX]}
        if m is not None:
            out["backend"], out["event"], out["kernel"] = m.group(1), m.group(2), m.group(3)
            if m.group(4):
                out["detail"] = m.group(4)[:TEXT_MAX]
        return out
    if AUTOTUNE_MARK in line:
        return {"sign": "autotune", "text": line[:TEXT_MAX]}
    return None


# ---------------------------------------------------------------------------- output


class Output:
    """`compile-guard.jsonl` in `out`: whole lines, one write each, no fsync; past
    `max_bytes` the file becomes `compile-guard.jsonl.1` and a new one starts."""

    def __init__(self, out: Path, max_bytes: int = MAX_BYTES) -> None:
        self.path = out / FILE_NAME
        self.max_bytes = max_bytes
        self._f: TextIO | None = None
        self._size = 0

    def _open(self) -> TextIO:
        f = self.path.open("a", encoding="ascii", newline="\n")
        self._size = f.tell()
        return f

    def write(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":"), default=str) + "\n"
        if self._f is None:
            self._f = self._open()
        if self._size and self._size + len(line) > self.max_bytes:
            self._f.close()
            os.replace(self.path, self.path.with_name(FILE_NAME + ".1"))
            self._f = self._open()
        self._f.write(line)
        self._f.flush()
        self._size += len(line)  # json.dumps escapes non-ASCII: characters are bytes

    def close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None


class Complaints:
    """One stderr line per kind of error (the first)."""

    def __init__(self, err: TextIO = sys.stderr) -> None:
        self.err = err
        self.seen: set[str] = set()

    def __call__(self, kind: str, e: BaseException | str) -> None:
        if kind in self.seen:
            return
        self.seen.add(kind)
        text = e if isinstance(e, str) else f"{type(e).__name__}: {e}"
        print(
            f"{time.time():.3f} pod_compile_guard {kind}: {text}"[:400], file=self.err, flush=True
        )


# ---------------------------------------------------------------------------- the looks


def read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def alive(pid: int, proc: str = "/proc") -> bool:
    """Whether `pid` runs: listed and neither a zombie nor dead."""
    text = read(f"{proc}/{pid}/stat")
    if text is None:
        return False
    got = parse_proc_stat(text)
    return got is None or got[1] not in ("Z", "X", "x")


def compilers(session: int, proc: str = "/proc") -> list[tuple[int, str]]:
    """(pid, comm) of every compiler process in the engine's session."""
    out: list[tuple[int, str]] = []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        text = read(f"{proc}/{pid}/stat")
        got = None if text is None else parse_proc_stat(text)
        if got is not None and got[2] == session and got[0] in COMPILERS:
            out.append((int(pid), got[0]))
    return sorted(out)


def walk(dirs: Sequence[str], since: float) -> tuple[list[tuple[float, int, str]], int, bool]:
    """Files under `dirs` written after `since` (mtime, size, path), the entries seen, and
    whether the walk stopped at `WALK_MAX_ENTRIES`."""
    found: list[tuple[float, int, str]] = []
    entries = 0
    stack = [d for d in dirs if d]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    entries += 1
                    if entries > WALK_MAX_ENTRIES:
                        return sorted(found), entries, True
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            if st.st_mtime > since:
                                found.append((st.st_mtime, st.st_size, e.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(found), entries, False


class LogTail:
    """The engine log's new whole lines since the last look (from `offset`; a file that
    shrank is read again from its start)."""

    def __init__(self, path: str, offset: int) -> None:
        self.path = path
        self.offset = offset
        self.partial = b""

    def lines(self) -> list[str]:
        try:
            with open(self.path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < self.offset:
                    self.offset, self.partial = 0, b""
                f.seek(self.offset)
                data = f.read(LOG_READ_MAX)
        except OSError:
            return []
        self.offset += len(data)
        data = self.partial + data
        *whole, self.partial = data.split(b"\n")
        if len(self.partial) > LOG_READ_MAX:
            self.partial = b""  # a line that never ends is dropped, not kept forever
        return [x.decode("utf-8", "replace") for x in whole]


def scrape(opener: urllib.request.OpenerDirector, url: str) -> tuple[float, float] | str:
    """The engine's counters, or the error's text."""
    try:
        with opener.open(url, timeout=SCRAPE_TIMEOUT_S) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as e:  # the engine may be busy or gone: recorded, never raised
        return f"{type(e).__name__}: {e}"[:200]
    got = engine_counters(text)
    return got if got is not None else "the counters are missing"


def gpu_util_once(smi: str) -> list[int | None] | str:
    """Every GPU's utilisation from one nvidia-smi, or why not. A call that does not answer
    within `SMI_TIMEOUT_S` is killed and left (never waited for: a call stuck in the driver
    cannot be reaped)."""
    argv = [smi, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"]
    try:
        p = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError as e:
        return f"{type(e).__name__}: {e}"[:200]
    try:
        out, _ = p.communicate(timeout=SMI_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        p.kill()
        return f"no answer within {SMI_TIMEOUT_S:g}s"
    if p.returncode != 0:
        return f"exit {p.returncode}"
    return gpu_utils(out)


# ---------------------------------------------------------------------------- the loop


def run(
    engine_pid: int,
    port: int,
    out_dir: Path,
    log_path: str,
    *,
    watch_dirs: Sequence[str] = (),
    since: float | None = None,
    log_offset: int | None = None,
    max_bytes: int = MAX_BYTES,
    smi: str = "nvidia-smi",
) -> int:
    complain = Complaints()
    out = Output(out_dir, max_bytes)
    state = {"stop": False}

    def on_term(*_: Any) -> None:
        state["stop"] = True  # a flag only: the loop sees it within a look

    signal.signal(signal.SIGTERM, on_term)
    start = time.time()
    since = start if since is None else since
    if log_offset is None:
        try:
            log_offset = os.path.getsize(log_path)
        except OSError:
            log_offset = 0
    tail = LogTail(log_path, log_offset)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{port}/metrics"
    try:
        nice: int | None = os.nice(0)
    except OSError:
        nice = None
    dirs = [d for d in watch_dirs if d]
    out.write(
        {
            "kind": "start",
            "t": round(start, 3),
            "version": VERSION,
            "engine_pid": engine_pid,
            "port": port,
            "since": round(since, 3),
            "log": log_path,
            "log_offset": log_offset,
            "watch": dirs,
            "uid": os.getuid(),
            "nice": nice,
            "look_every_s": LOOK_EVERY_S,
            "walk_every_s": WALK_EVERY_S,
            "max_bytes": max_bytes,
        }
    )
    signs = looks = walks = 0
    seen_compilers: set[int] = set()
    mark = since
    # A file written while a walk ran can be found by it and by the next (its mtime is
    # after the next walk's mark): the last walk's finds are not named twice.
    last_found: set[tuple[float, str]] = set()
    last_walk = last_summary = time.monotonic()
    prev: tuple[float, float, float] | None = None  # (time, running, generated) of the last scrape
    walk_ms_max = 0.0
    why = "stopped"

    def sign(obj: dict[str, Any]) -> None:
        nonlocal signs
        signs += 1
        out.write({"kind": "sign", "t": round(time.time(), 3), **obj})

    try:
        while not state["stop"]:
            if not alive(engine_pid):
                why = "the engine is gone"
                break
            woke = time.monotonic()
            looks += 1
            try:
                for line in tail.lines():
                    got = monitor_sign(line)
                    if got is not None:
                        sign(got)
                for pid, comm in compilers(engine_pid):
                    if pid not in seen_compilers:
                        seen_compilers.add(pid)
                        sign({"sign": "compiler", "pid": pid, "comm": comm})
                now = time.time()
                counters = scrape(opener, url)
                if isinstance(counters, str):
                    complain("scrape", counters)
                    prev = None
                else:
                    running, generated = counters
                    if prev is not None and running > 0 and generated == prev[2]:
                        util = gpu_util_once(smi)
                        flat = {
                            "running": running,
                            "generated": generated,
                            "gap_s": round(now - prev[0], 3),
                        }
                        numbers = (
                            [u for u in util if u is not None] if isinstance(util, list) else []
                        )
                        if numbers and all(u == 0 for u in numbers):
                            sign({"sign": "stall", "util": util, **flat})
                        else:
                            note = "GPU busy" if numbers else f"GPU not read: {util}"
                            out.write(
                                {
                                    "kind": "flat",
                                    "t": round(time.time(), 3),
                                    "util": util if isinstance(util, list) else None,
                                    "note": note,
                                    **flat,
                                }
                            )
                    prev = (now, running, generated)
                if time.monotonic() - last_walk >= WALK_EVERY_S:
                    last_walk = time.monotonic()
                    walk_t = time.time()
                    found, _, truncated = walk(dirs, mark)
                    walks += 1
                    walk_ms_max = max(walk_ms_max, (time.monotonic() - last_walk) * 1000)
                    mark = walk_t
                    if truncated:
                        complain("walk", f"stopped at {WALK_MAX_ENTRIES} entries")
                    new_found = {(mtime, path) for mtime, _, path in found}
                    found = [f for f in found if (f[0], f[2]) not in last_found]
                    last_found = new_found
                    for mtime, size, path in found:
                        base = {"path": path, "mtime": round(mtime, 3), "size": size}
                        if path.rsplit("/", 1)[-1] in KNOWN_FILES:
                            out.write({"kind": "known", "t": round(time.time(), 3), **base})
                            continue
                        cls, kernel = classify(path)
                        sign({"sign": "file", **base, "class": cls, "kernel": kernel})
                if time.monotonic() - last_summary >= SUMMARY_EVERY_S:
                    last_summary = time.monotonic()
                    t = os.times()
                    out.write(
                        {
                            "kind": "summary",
                            "t": round(time.time(), 3),
                            "signs": signs,
                            "looks": looks,
                            "walks": walks,
                            "walk_ms_max": round(walk_ms_max, 1),
                            "cpu_s": round(t.user + t.system, 3),
                            "children_cpu_s": round(t.children_user + t.children_system, 3),
                        }
                    )
            except OSError as e:
                complain("look", e)
            rest = LOOK_EVERY_S - (time.monotonic() - woke)
            if rest > 0:
                time.sleep(rest)
    finally:
        t = os.times()
        try:
            out.write(
                {
                    "kind": "stop",
                    "t": round(time.time(), 3),
                    "why": why,
                    "signs": signs,
                    "looks": looks,
                    "walks": walks,
                    "cpu_s": round(t.user + t.system, 3),
                }
            )
        except OSError as e:
            complain("write", e)
        out.close()
    return 0


USAGE = (
    "pod_compile_guard: --log FILE --engine-pid N --port N --out DIR [--watch D1,D2] "
    "[--since EPOCH] [--log-offset N] [--max-bytes N] [--smi PATH]"
)


def main(argv: Sequence[str]) -> int:
    args = dict(zip(argv[::2], argv[1::2], strict=False))
    try:
        log_path = args["--log"]
        engine_pid = int(args["--engine-pid"])
        port = int(args["--port"])
        out_dir = Path(args["--out"])
        since = float(args["--since"]) if "--since" in args else None
        log_offset = int(args["--log-offset"]) if "--log-offset" in args else None
        max_bytes = int(args.get("--max-bytes", MAX_BYTES))
    except (KeyError, ValueError):
        print(USAGE, file=sys.stderr)
        return 2
    return run(
        engine_pid,
        port,
        out_dir,
        log_path,
        watch_dirs=[d for d in args.get("--watch", "").split(",") if d],
        since=since,
        log_offset=log_offset,
        max_bytes=max_bytes,
        smi=args.get("--smi", "nvidia-smi"),
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
