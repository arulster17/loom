"""Pod logs that outlive the pod: the archive in `$LOOM_POOLMGR_STATE_DIR/pod-logs` (on the
box `/var/lib/loom/poolmgr/pod-logs`, a host directory).

The local backend's proxy logs come first (B20's proxy half, `loom_poolmgr.local`): moved
there when the manager stops the pod. M4's decision D2 (2026-12-09: the next 8B session
records on the pod why the engine paused) adds a serving pod's own files, fetched over SSH
by the same `FETCH_SCRIPT` from two places:

- the manager (`PoolManager`, `pod_log_archive`), before it terminates a pod it can still
  reach (a drain, a failure, an admin stop): never for a pod RunPod already lost, which
  can no longer be read;
- the M4 driver (`m4_pod_checks pod-logs`), at the end of C9 (C10's windows) and of C12
  (just before C6 terminates the 8B's first pod from outside the manager).

Each kind is a file named `<UTC time>Z-<pod id>[-<label>]<suffix>` (mode 0600, the
directory 0700), ended by one line the manager writes (`fetched_mark`): when, why, and how
many of the pod's bytes were kept. A fetched log is the pod's file up to the fetch,
never known to be complete: the pod kept running until its termination.

The kinds (`POD_FILES`), each with its suffix, its files on the pod and what is kept:
- `proxy`, `-proxy.log`: `/opt/loom/proxy-venv.log` (the local backend archives its own);
  the first 1 MiB and the last 15 MiB;
- `engine`, `-engine.log`: `/var/log/loom/engine.log`; the first 2 MiB and the last 30 MiB;
- `podstats`, `-podstats.jsonl`: `/var/log/loom/podstats/podstats.jsonl.1`, then
  `podstats.jsonl` (`scripts/pod_sampler.py`); whole (the sampler keeps them under 64 MiB);
- `sampler`, `-sampler.log`: `/var/log/loom/sampler.log` (the sampler's errors); the last
  1 MiB;
- `kernel`, `-kernel.log`: when `dmesg` can be read on the pod (not known for RunPod's
  containers), a first line saying so and its last 500 `NVRM` / `Xid` lines (GPU driver
  errors); when it cannot, `loom-log-missing kernel dmesg` and no file;
- `compile_guard`, `-compile-guard.jsonl` (part 3 of the pod fix for the C10 FAIL of
  2026-12-10): `/var/log/loom/compile-guard/compile-guard.jsonl.1`, then
  `compile-guard.jsonl` (`scripts/pod_compile_guard.py`, the engine uid's); whole (the
  guard keeps each under 4 MiB);
- `warmup`, `-warmup.jsonl` (part 2 of the same fix, the traffic warm-up and compile
  probe before ready): `/var/log/loom/warmup.jsonl`, root's (serve_engine appends the
  warm-up's output to it), read as root like the engine log; the first 1 MiB and the
  last 3 MiB.

`compiles_after` reads the guard's, the sampler's and the engine's lines back: the signs
of a compile after a time (a new file, a compiler process, a second with the engine's
token counter flat while it runs and every GPU at 0%, a JIT-monitor line). It is a
reader for records and for the paid proof pod's pass rule (fixed before that run); no
gate calls it.

Retention is per kind, as for the proxy logs: the newest `ARCHIVE_KEEP_FILES` files within
`ARCHIVE_KEEP_BYTES`, the newest file always kept. On the wire each file is gzip'd and
base64'd on one line; the engine uid's files (the sampler's) are read as that uid, so a
link it planted never makes root copy a file it could not read itself; only regular files
are read (a link, FIFO or device is `refused`, a problem in the mark), and every read is
bounded by `head -c` at its cap, so the fetch's output stays under the caps' sum (about
142 MiB before gzip) whatever the files turn into.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import datetime as dt
import gzip
import json
import logging
import math
import os
import re
import shlex
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PROXY_SUFFIX = "-proxy.log"
ENGINE_SUFFIX = "-engine.log"
PODSTATS_SUFFIX = "-podstats.jsonl"
SAMPLER_SUFFIX = "-sampler.log"
KERNEL_SUFFIX = "-kernel.log"
COMPILE_GUARD_SUFFIX = "-compile-guard.jsonl"
WARMUP_SUFFIX = "-warmup.jsonl"
SUFFIXES: Mapping[str, str] = {
    "proxy": PROXY_SUFFIX,
    "engine": ENGINE_SUFFIX,
    "podstats": PODSTATS_SUFFIX,
    "sampler": SAMPLER_SUFFIX,
    "kernel": KERNEL_SUFFIX,
    "compile_guard": COMPILE_GUARD_SUFFIX,
    "warmup": WARMUP_SUFFIX,
}
ARCHIVE_KEEP_FILES = 200
ARCHIVE_KEEP_BYTES = 256 * 1024 * 1024
MIB = 1024 * 1024


@dataclass(frozen=True)
class PodFile:
    """One file `FETCH_SCRIPT` reads: its kind, path, the bytes kept (`cap`, of which
    `head` from the start and the rest from the end; 0 head: the end only), and whether
    it is read as the engine uid (its directory is that uid's)."""

    kind: str
    path: str
    cap: int
    head: int
    as_engine: bool = False


POD_FILES: tuple[PodFile, ...] = (
    PodFile("engine", "/var/log/loom/engine.log", 32 * MIB, 2 * MIB),
    PodFile("proxy", "/opt/loom/proxy-venv.log", 16 * MIB, 1 * MIB),
    PodFile("podstats", "/var/log/loom/podstats/podstats.jsonl.1", 40 * MIB, 0, True),
    PodFile("podstats", "/var/log/loom/podstats/podstats.jsonl", 40 * MIB, 0, True),
    PodFile("sampler", "/var/log/loom/sampler.log", 1 * MIB, 0),
    # Part 3 of the pod fix: the compile guard's files (its MAX_BYTES, 4 MiB each) and the
    # traffic warm-up's record (part 2).
    PodFile("compile_guard", "/var/log/loom/compile-guard/compile-guard.jsonl.1", 4 * MIB, 0, True),
    PodFile("compile_guard", "/var/log/loom/compile-guard/compile-guard.jsonl", 4 * MIB, 0, True),
    PodFile("warmup", "/var/log/loom/warmup.jsonl", 4 * MIB, 1 * MIB),
)
ENGINE_UID = 10003  # bootstrap.ENGINE_UID (imported there from here would be circular)

# Runs on the pod as root (`bash -s`). Per file: `loom-log <kind> <path> <size>` and the
# next line the kept bytes, gzip'd and base64'd, or `loom-log-missing <kind> <path>`, or
# `loom-log-refused <kind> <path>` for anything but a regular file (a link, a FIFO, a
# device: the engine uid owns the podstats directory and could put one there). A file
# over its cap keeps its head and its tail around a `[loom: <n> bytes cut here]` line.
# Every read goes through `head -c`, so what is sent per file is bounded by its cap
# whatever the file turns into after `stat` (the output's bound never depends on the
# file's owner).
_FETCH_HEAD = r"""set -u
as_root() { "$@"; }
as_engine() {
  setpriv --reuid=@ENGINE_UID@ --regid=@ENGINE_UID@ --clear-groups --no-new-privs "$@"
}
one() {
  local kind=$1 cap=$2 head=$3 run=$4 f=$5 st size
  if ! st=$("$run" stat -c '%F:%s' -- "$f" 2>/dev/null); then
    echo "loom-log-missing $kind $f"
    return 0
  fi
  case "$st" in
    "regular file:"* | "regular empty file:"*) size=${st##*:} ;;
    *)
      echo "loom-log-refused $kind $f"
      return 0
      ;;
  esac
  echo "loom-log $kind $f $size"
  {
    if [ "$size" -le "$cap" ]; then
      "$run" head -c "$cap" -- "$f"
    else
      [ "$head" -le 0 ] || "$run" head -c "$head" -- "$f"
      printf '\n[loom: %s bytes cut here]\n' "$((size - cap))"
      "$run" tail -c "$((cap - head))" -- "$f" | head -c "$((cap - head))"
    fi
  } 2>/dev/null | head -c "$((cap + 64))" | gzip -1 -c | base64 -w 0
  echo
}
kernel() {
  local k
  if ! k=$(dmesg 2>/dev/null); then
    echo "loom-log-missing kernel dmesg"
    return 0
  fi
  k="dmesg readable at $(date -u +%Y-%m-%dT%H:%M:%SZ); its last NVRM and Xid lines follow
$(printf '%s\n' "$k" | grep -E 'NVRM|Xid' | tail -n 500)"
  echo "loom-log kernel dmesg ${#k}"
  printf '%s\n' "$k" | gzip -1 -c | base64 -w 0
  echo
}
"""


def fetch_script(files: tuple[PodFile, ...] = POD_FILES, *, kernel: bool = True) -> str:
    """`FETCH_SCRIPT` for `files` (and the kernel's GPU driver lines)."""
    lines = [_FETCH_HEAD.replace("@ENGINE_UID@", str(ENGINE_UID))]
    for f in files:
        run = "as_engine" if f.as_engine else "as_root"
        lines.append(f"one {f.kind} {f.cap} {f.head} {run} {shlex.quote(f.path)}\n")
    if kernel:
        lines.append("kernel\n")
    lines.append("echo loom-log-end\n")
    return "".join(lines)


FETCH_SCRIPT = fetch_script()


@dataclass
class KindLog:
    """One kind's bytes as fetched, its files in order (path, size on the pod, or None
    when missing) and the problems reading them."""

    data: bytes = b""
    files: list[tuple[str, int | None]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def size_on_pod(self) -> int:
        return sum(s for _, s in self.files if s is not None)


def parse_fetch(stdout: str) -> tuple[dict[str, KindLog], bool]:
    """`FETCH_SCRIPT`'s output: per kind its bytes (files concatenated in the order sent)
    and whether the script's end line came (False: the output was cut)."""
    out: dict[str, KindLog] = {}
    lines = stdout.split("\n")
    ended = False
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if line == "loom-log-end":
            ended = True
            break
        parts = line.split(" ", 3)
        if parts[0] == "loom-log-missing" and len(parts) >= 3:
            out.setdefault(parts[1], KindLog()).files.append((parts[2], None))
        elif parts[0] == "loom-log-refused" and len(parts) >= 3:
            entry = out.setdefault(parts[1], KindLog())
            entry.files.append((parts[2], None))
            entry.problems.append(f"{parts[2]}: not a regular file, not read")
        elif parts[0] == "loom-log" and len(parts) == 4:
            kind, path = parts[1], parts[2]
            entry = out.setdefault(kind, KindLog())
            try:
                size: int | None = int(parts[3])
            except ValueError:
                size = None
            entry.files.append((path, size))
            payload = lines[i].strip() if i < len(lines) else ""
            i += 1
            try:
                entry.data += gzip.decompress(base64.b64decode(payload, validate=True))
            except (binascii.Error, OSError, EOFError, zlib.error) as e:
                entry.problems.append(f"{path}: {type(e).__name__}")
    return out, ended


def archive_name(now: dt.datetime, pod_id: str, kind: str, label: str | None = None) -> str:
    stem = f"{now:%Y%m%dT%H%M%S}Z-{pod_id}"
    if label:
        stem += f"-{label}"
    return stem + SUFFIXES[kind]


def log_stamp(now: dt.datetime) -> str:
    """The time as Python's logging writes it (`2026-12-09 00:55:57,590`)."""
    return now.strftime("%Y-%m-%d %H:%M:%S,") + f"{now.microsecond // 1000:03d}"


def fetched_mark(
    now: dt.datetime, pod_id: str, kind: str, entry: KindLog, kept: int, why: str
) -> str:
    """The last line of a fetched file: written by the manager, never by the pod."""
    files = ", ".join(f"{p} {'missing' if s is None else f'{s} bytes'}" for p, s in entry.files)
    problems = f"; problems: {'; '.join(entry.problems)}" if entry.problems else ""
    return (
        f"{log_stamp(now)} INFO {__name__} pod {pod_id}: {kind} log fetched over SSH "
        f"({why}); {kept} bytes kept of {files}{problems}; the pod ran on after this, so "
        "the file is not known to be complete\n"
    )


def write_archive(archive: Path, name: str, data: bytes) -> Path:
    """`data` as `archive/name` (0600; the directory made 0700), written to a temporary
    name first; then the kind's retention. Raises OSError."""
    archive.mkdir(parents=True, mode=0o700, exist_ok=True)
    dest = archive / name
    tmp = archive / f".{name}.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)
    suffix = next((s for s in SUFFIXES.values() if name.endswith(s)), None)
    if suffix is not None:
        prune_archive(archive, keep=dest, suffix=suffix)
    return dest


def archive_fetched(
    archive: Path,
    pod_id: str,
    stdout: str,
    *,
    why: str,
    label: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[list[Path], list[str]]:
    """Archive every kind `FETCH_SCRIPT` sent that has bytes, each ended by its mark.
    Returns the files written and the problems (a cut output, a payload that did not
    decode, a file that could not be written)."""
    now = now or dt.datetime.now(dt.UTC)
    kinds, ended = parse_fetch(stdout)
    problems: list[str] = [] if ended else ["the fetch's output ended early"]
    written: list[Path] = []
    for kind, entry in kinds.items():
        if kind not in SUFFIXES:
            problems.append(f"unknown kind {kind!r}")
            continue
        problems += [f"{kind}: {p}" for p in entry.problems]
        if not entry.data and not entry.problems:
            continue  # every file of the kind missing: nothing to keep
        data = entry.data
        if data and not data.endswith(b"\n"):
            data += b"\n"  # a line the pod had not finished
        mark = fetched_mark(now, pod_id, kind, entry, len(entry.data), why)
        try:
            written.append(
                write_archive(archive, archive_name(now, pod_id, kind, label), data + mark.encode())
            )
        except OSError as e:
            problems.append(f"{kind}: not written ({type(e).__name__}: {e})")
    return written, problems


def prune_archive(
    archive: Path,
    *,
    keep: Path | None = None,
    max_files: int = ARCHIVE_KEEP_FILES,
    max_bytes: int = ARCHIVE_KEEP_BYTES,
    suffix: str = PROXY_SUFFIX,
) -> list[Path]:
    """Delete the oldest archived files of one kind (`suffix`; by name: the time comes
    first) beyond `max_files` or `max_bytes`; `keep` (the file just archived) and the
    newest file are never deleted. Returns the deleted files."""
    try:
        files = sorted(
            (p for p in archive.iterdir() if p.name.endswith(suffix) and p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError as e:
        log.warning("pod log archive %s not pruned: %s", archive, e)
        return []
    deleted: list[Path] = []
    count = total = 0
    for i, p in enumerate(files):
        try:
            size = p.stat().st_size
        except OSError:
            continue
        count += 1
        total += size
        if i == 0 or p == keep or (count <= max_files and total <= max_bytes):
            continue
        with contextlib.suppress(OSError):
            p.unlink()
            deleted.append(p)
            count -= 1
            total -= size
    return deleted


# ---------------------------------------------------------------------------- compiles_after

# The same lists as `scripts/pod_compile_guard.py` (which runs on the pod from its own
# source and cannot import this module).
COMPILER_COMMS = frozenset(
    {"ptxas", "nvcc", "cicc", "nvlink", "cc1", "cc1plus", "gcc", "g++", "ld", "ninja"}
)
KNOWN_FILES = frozenset({"usage_stats.json"})
MONITOR_MARKS = (" during inference: ", "Triton autotuning for function")
_LOG_TIME_RE = re.compile(r"\b(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)\b")


@dataclass
class Compiles:
    """The signs of a compile in a window (`compiles_after`), each with its time:

    - `files`: files the pod sampler's walk found written (mtime, size, path), the known
      ones (`KNOWN_FILES`) left out; `files_not_listed`: files its walks counted but did
      not name (it names the newest 20 per walk), in walks that named one in the window;
    - `compiler_seconds`: sampler lines with a compiler process in the engine's session
      (line time, pid, command name);
    - `stall_seconds`: sampler line times whose engine scrape is new, shows requests
      running and the generated-token counter unchanged since the line before, while
      every GPU row of the line reads 0% (a line after a `start`, `pause` or `stop` line,
      or after a line with no scrape, has nothing to compare with and never counts);
    - `monitor_lines`: engine-log lines of vLLM's JIT monitor or Triton's autotuning print,
      by the second in their prefix; `monitor_untimed`: such lines with no time (Triton
      prints autotuning without one), whatever the window;
    - `guard_signs`: the compile guard's `sign` lines.
    """

    files: list[tuple[float, int, str]] = field(default_factory=list)
    files_not_listed: int = 0
    compiler_seconds: list[tuple[float, int, str]] = field(default_factory=list)
    stall_seconds: list[float] = field(default_factory=list)
    monitor_lines: list[str] = field(default_factory=list)
    monitor_untimed: list[str] = field(default_factory=list)
    guard_signs: list[dict[str, object]] = field(default_factory=list)

    @property
    def signs(self) -> int:
        """Every sign counted once per entry (a file, a sampler second, a log line, a guard
        line): 0 only when none of the records shows a compile in the window."""
        return (
            len(self.files)
            + self.files_not_listed
            + len(self.compiler_seconds)
            + len(self.stall_seconds)
            + len(self.monitor_lines)
            + len(self.monitor_untimed)
            + len(self.guard_signs)
        )


def _json_lines(lines: Iterable[str | Mapping[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for line in lines:
        if isinstance(line, Mapping):
            out.append(dict(line))
            continue
        text = line.strip()
        if not text.startswith("{"):
            continue  # the manager's mark, a cut line
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _in(t: object, after: float, until: float | None) -> bool:
    return (
        isinstance(t, int | float)
        and not isinstance(t, bool)
        and t > after
        and (until is None or t <= until)
    )


def _number(x: object) -> float | None:
    if isinstance(x, int | float) and not isinstance(x, bool):
        return float(x)
    return None


def _flat_second(prev: Mapping[str, object], cur: Mapping[str, object]) -> bool:
    pv, cv = prev.get("vllm"), cur.get("vllm")
    if not isinstance(pv, Mapping) or not isinstance(cv, Mapping):
        return False
    if prev.get("vllm_t") is not None and prev.get("vllm_t") == cur.get("vllm_t"):
        return False  # the same scrape twice: not a new reading
    running = _number(cv.get("num_requests_running"))
    gen, gen_before = (
        _number(cv.get("generation_tokens_total")),
        _number(pv.get("generation_tokens_total")),
    )
    if running is None or running <= 0 or gen is None or gen_before is None:
        return False
    rows = cur.get("gpu")
    if not isinstance(rows, list):
        return False
    utils = [_number(r.get("util")) for r in rows if isinstance(r, Mapping)]
    known = [u for u in utils if u is not None]
    return bool(known) and all(u == 0 for u in known) and gen == gen_before


def compiles_after(
    t: float,
    guard_lines: Iterable[str | Mapping[str, object]],
    podstats_lines: Iterable[str | Mapping[str, object]],
    engine_log: str | Iterable[str],
    *,
    until: float | None = None,
) -> Compiles:
    """The signs of a compile after epoch `t` (and up to `until`, when given) in a pod's
    records: the compile guard's `compile-guard.jsonl` lines, the pod sampler's
    `podstats.jsonl` lines (`scripts/pod_sampler.py`) and the engine log (text or lines).
    Records from the pod's clock. The engine log's `MM-DD HH:MM:SS` is read as UTC, in
    the year of `until` (else of `t`): on 2026-12-10 its monitor lines fell inside the
    stops that the sampler's UTC times show. A record (the guard's or the sampler's) that
    is missing gives no sign: whether the window was watched is the caller's to check (the
    guard's `start` and `summary` lines, the sampler's line times)."""
    out = Compiles()
    for g in _json_lines(guard_lines):
        if g.get("kind") == "sign" and _in(g.get("t"), t, until):
            out.guard_signs.append(g)
    prev: dict[str, object] | None = None
    for line in _json_lines(podstats_lines):
        if line.get("kind") != "s":
            prev = None  # a start, pause or stop line: the next line has nothing before it
            continue
        when = line.get("t")
        if _in(when, t, until):
            assert isinstance(when, int | float)
            if prev is not None and _flat_second(prev, line):
                out.stall_seconds.append(float(when))
            procs = line.get("procs")
            for p in procs if isinstance(procs, list) else []:
                if isinstance(p, list) and len(p) >= 2 and p[1] in COMPILER_COMMS:
                    out.compiler_seconds.append((float(when), int(p[0]), str(p[1])))
        nf = line.get("new_files")
        if isinstance(nf, Mapping):
            newest = nf.get("newest")
            named = (
                [e for e in newest if isinstance(e, list) and len(e) == 3]
                if isinstance(newest, list)
                else []
            )
            hit = False
            for mtime, size, path in named:
                if not _in(mtime, t, until):
                    continue
                if str(path).rsplit("/", 1)[-1] in KNOWN_FILES:
                    continue
                hit = True
                out.files.append((float(mtime), int(size), str(path)))
            n = nf.get("n")
            if hit and isinstance(n, int) and n > len(named):
                out.files_not_listed += n - len(named)
        prev = line if isinstance(line.get("vllm"), Mapping) else None
    lines = engine_log.splitlines() if isinstance(engine_log, str) else list(engine_log)
    year = dt.datetime.fromtimestamp(t if until is None else until, dt.UTC).year
    floor_t = math.floor(t)
    for raw in lines:
        if not any(m in raw for m in MONITOR_MARKS):
            continue
        m = _LOG_TIME_RE.search(raw)
        if m is None:
            out.monitor_untimed.append(raw)
            continue
        mo, day, hh, mi, ss = (int(x) for x in m.groups())
        try:
            when_s = dt.datetime(year, mo, day, hh, mi, ss, tzinfo=dt.UTC).timestamp()
        except ValueError:
            out.monitor_untimed.append(raw)
            continue
        # Second resolution: a line in the second `t` falls in counts.
        if when_s >= floor_t and (until is None or when_s <= until):
            out.monitor_lines.append(raw)
    return out
