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
  errors); when it cannot, `loom-log-missing kernel dmesg` and no file.

Retention is per kind, as for the proxy logs: the newest `ARCHIVE_KEEP_FILES` files within
`ARCHIVE_KEEP_BYTES`, the newest file always kept. On the wire each file is gzip'd and
base64'd on one line; the engine uid's files (the sampler's) are read as that uid, so a
link it planted never makes root copy a file it could not read itself; only regular files
are read (a link, FIFO or device is `refused`, a problem in the mark), and every read is
bounded by `head -c` at its cap, so the fetch's output stays under the caps' sum (about
130 MiB before gzip) whatever the files turn into.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import datetime as dt
import gzip
import logging
import os
import shlex
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PROXY_SUFFIX = "-proxy.log"
ENGINE_SUFFIX = "-engine.log"
PODSTATS_SUFFIX = "-podstats.jsonl"
SAMPLER_SUFFIX = "-sampler.log"
KERNEL_SUFFIX = "-kernel.log"
SUFFIXES: Mapping[str, str] = {
    "proxy": PROXY_SUFFIX,
    "engine": ENGINE_SUFFIX,
    "podstats": PODSTATS_SUFFIX,
    "sampler": SAMPLER_SUFFIX,
    "kernel": KERNEL_SUFFIX,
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
