"""Piped into the poolmgr container by `loom-m4-acceptance probe` (`m4_probe`, through
`PoolmgrExec.module`), never run on the driver's side. It reads the probe's own copies of
the pod's files in the manager's pod-log archive (`$LOOM_POOLMGR_STATE_DIR/pod-logs`,
written by `m4_pod_checks pod-logs` with the labels of `LABELS`: `probe-after-b`, the copy
right after the probe's step (b), and `probe`, its last copy, step (d)) and prints one JSON
object of numbers and facts, never a log line:

    python - read     # M4_DATA {copies: [{label, files: [archive names]}, ...] oldest
                      #          first, ready_at: epoch (the box's clock), theta_s: pod
                      #          clock - box clock (or null), windows: [[step, from, to],
                      #          ...] box epochs, until: box epoch}
                      # (`files: [names]` instead of `copies`: one copy, the names' label)

Each kind of file (engine log, sampler lines, compile guard, warm-up) is read from the
latest copy that holds a readable file of that kind, and `sources` names that copy's label
per kind (None: no copy has one), so every number below says which copy it came from: a
copy that failed, or a probe stopped before its last copy, leaves the earlier one's.

What it prints (diagnostic only; no rule reads it):

- `cause_a`: the pod fix's own reader (`loom_poolmgr.podlogs.compiles_after`, part 3 of
  the pod fix) over the compile guard's lines, the pod sampler's lines and the engine log,
  after `ready_at` (and per step window): counts of new files, files counted but not
  named, compiler-process seconds (and their distinct pids), flat-counter seconds,
  JIT-monitor lines (timed and untimed) and the guard's own signs;
- `records`: how much of the window the records cover (the guard's `start` and `summary`
  lines, the sampler's `s` and `pause` lines, first and last times), because a missing
  record gives no sign (`compiles_after`'s own note);
- `plugin`: the vLLM warm-up plugin's lines in the engine log (part 1 of the pod fix):
  per process its `registered` key count, per-kernel keys, `num_sm`, `max_num_seqs`, the
  vLLM version, whether CUDA was initialised, and its `done` keys and seconds;
- `warmup`: the traffic warm-up's and compile probe's `result` records (part 2): exit
  code, seconds and their numeric counts; the records per kind;
- `host`: the pod sampler's start-line facts (its VERSION 2): the GPU facts (uuid, PCI
  bus id, power limits, max SM clock), the host CPU (model, MHz), and the RunPod variables
  it was given (data center, pod, host name, GPU and CPU counts).

The archive names are checked (`NAME_RE`: no path, the probe's label only), the files are
read as regular files only, and nothing secret is in them (the pod logs hold no key or
token; prompts are never printed: only counts and the plugin's own fields). Standard
library plus `loom_poolmgr`, which the poolmgr image has.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

M4_DATA: Any  # defined by the driver above this text (m4_session.with_data)

# m4_pod_checks pod-logs writes `m4-<label>`; the probe's labels (`m4_probe`'s
# POD_LOGS_AFTER_B_LABEL and POD_LOGS_LABEL).
LABELS = ("probe", "probe-after-b")
KINDS = {
    "-engine.log": "engine",
    "-podstats.jsonl": "podstats",
    "-compile-guard.jsonl": "compile_guard",
    "-warmup.jsonl": "warmup",
}
NAME_RE = re.compile(
    r"^\d{8}T\d{6}Z-[A-Za-z0-9][A-Za-z0-9_-]{0,63}-m4-(?P<label>"
    + "|".join(re.escape(x) for x in sorted(LABELS, key=len, reverse=True))
    + r")-(engine\.log|podstats\.jsonl|compile-guard\.jsonl|warmup\.jsonl)$"
)
# Read caps, above the fetch's own (podlogs.POD_FILES: engine 32 MiB, podstats 2 x 40 MiB,
# guard 2 x 4 MiB, warm-up 4 MiB), so a copy is never cut here.
READ_CAP = 96 * 1024 * 1024

_LOADED = re.compile(
    r"loom-sampler-warmup plugin loaded pid=(\d+) vllm=(\S+) cuda_initialized_before=(\S+)"
    r" cuda_initialized_after=(\S+)"
)
_REGISTERED = re.compile(
    r"loom-sampler-warmup registered pid=(\d+) kernels=(\d+) keys=(\d+) per_kernel=(\S+)"
    r" num_sm=(\S+) max_num_seqs=(\S+) vllm=(\S+) cuda_initialized=(\S+)"
)
_DONE = re.compile(r"loom-sampler-warmup done pid=(\d+) keys=(\d+) seconds=([0-9.]+)")


def parse_name(name: str) -> tuple[str, str] | None:
    """(label, kind) of an archived probe copy's file, None for any other name
    (`NAME_RE`)."""
    m = NAME_RE.match(name)
    if not m:
        return None
    for suffix, kind in KINDS.items():
        if name.endswith(suffix):
            return m.group("label"), kind
    return None


def kind_of(name: str) -> str | None:
    """The kind of an archived probe copy, None for any other name (`NAME_RE`)."""
    got = parse_name(name)
    return None if got is None else got[1]


def copies_of(data: Mapping[str, Any]) -> list[tuple[str | None, list[str]]]:
    """The copies to read, oldest first: (label, archive names). `files` alone is one copy
    whose label is its names' own."""
    if data.get("copies") is not None:
        return [
            (str(c.get("label")), [str(n) for n in c.get("files") or []])
            for c in data.get("copies") or []
        ]
    return [(None, [str(n) for n in data.get("files") or []])]


def _int(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def plugin_facts(engine_log: str | Iterable[str]) -> dict[str, Any]:
    """The plugin's lines anywhere in an engine-log line (vLLM puts `(EngineCore pid=N) `
    before them): `loaded` per process, `registered` and `done` per process (pid as a
    string key), and the total of the `registered` keys over the processes."""
    lines = engine_log.splitlines() if isinstance(engine_log, str) else list(engine_log)
    loaded: list[dict[str, Any]] = []
    registered: dict[str, dict[str, Any]] = {}
    done: dict[str, dict[str, Any]] = {}
    for line in lines:
        m = _LOADED.search(line)
        if m:
            loaded.append(
                {
                    "pid": int(m.group(1)),
                    "vllm": m.group(2),
                    "cuda_initialized_before": m.group(3),
                    "cuda_initialized_after": m.group(4),
                }
            )
            continue
        m = _REGISTERED.search(line)
        if m:
            per: dict[str, int | None] = {}
            for part in m.group(4).split(","):
                name, _, n = part.partition(":")
                per[name] = _int(n)
            registered[m.group(1)] = {
                "kernels": int(m.group(2)),
                "keys": int(m.group(3)),
                "per_kernel": per,
                "num_sm": _int(m.group(5)),
                "max_num_seqs": _int(m.group(6)),
                "vllm": m.group(7),
                "cuda_initialized": m.group(8),
            }
            continue
        m = _DONE.search(line)
        if m:
            done[m.group(1)] = {"keys": int(m.group(2)), "seconds": float(m.group(3))}
    return {
        "loaded_lines": len(loaded),
        "loaded": loaded,
        "registered": registered,
        "done": done,
        "registered_keys": sum(r["keys"] for r in registered.values()),
        "done_seconds_max": max((d["seconds"] for d in done.values()), default=None),
    }


def json_lines(lines: Iterable[str]) -> list[dict[str, Any]]:
    """The JSON objects among `lines` (the manager's mark and cut lines are skipped)."""
    out: list[dict[str, Any]] = []
    for line in lines:
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _numbers(rec: Mapping[str, Any]) -> dict[str, Any]:
    """A record's numeric fields (ints and floats, not booleans)."""
    return {
        k: v
        for k, v in rec.items()
        if isinstance(v, int | float) and not isinstance(v, bool) and k != "t"
    }


def warmup_summary(lines: Iterable[str]) -> dict[str, Any]:
    """The warm-up's records (`pod_warmup.Recorder`): per phase (`warm`, `probe`) its
    `result` record's numbers (exit code, seconds, counts) and how many records of each
    kind it wrote; `items_not_200`: its `item` records whose status was not 200."""
    out: dict[str, Any] = {}
    for rec in json_lines(lines):
        phase = str(rec.get("phase") or "?")
        entry = out.setdefault(phase, {"records": {}, "items_not_200": 0, "result": None})
        kind = str(rec.get("kind") or "?")
        entry["records"][kind] = entry["records"].get(kind, 0) + 1
        if kind == "item" and rec.get("status") != 200:
            entry["items_not_200"] += 1
        if kind == "result":
            entry["result"] = _numbers(rec)
    return out


def host_facts(lines: Iterable[str]) -> dict[str, Any]:
    """The pod sampler's start line (VERSION 2): its version, `gpu_facts`, `gpu_facts_err`,
    `cpu` and `pod_env`; GPU facts that came late (in the first `s` line after them) are
    taken from there. None for each field the records do not hold."""
    start: dict[str, Any] | None = None
    late: Any = None
    for rec in json_lines(lines):
        if rec.get("kind") == "start" and start is None:
            start = rec
        elif rec.get("kind") == "s" and late is None and rec.get("gpu_facts") is not None:
            late = rec.get("gpu_facts")
    start = start or {}
    facts = start.get("gpu_facts")
    return {
        "sampler_version": start.get("version"),
        "gpu_facts": facts if facts is not None else late,
        "gpu_facts_late": facts is None and late is not None,
        "gpu_facts_err": start.get("gpu_facts_err"),
        "cpu": start.get("cpu"),
        "pod_env": start.get("pod_env"),
        "cpu_count": start.get("cpu_count"),
        "cpus_allowed": start.get("cpus_allowed"),
    }


def record_bounds(guard: Sequence[dict[str, Any]], podstats: Sequence[dict[str, Any]]) -> dict:
    """How much the records cover: the guard's kinds and first and last times, the
    sampler's `s` lines' first and last times and its pause lines."""

    def span(recs: Iterable[dict[str, Any]]) -> tuple[float | None, float | None]:
        ts = [
            float(r["t"])
            for r in recs
            if isinstance(r.get("t"), int | float) and not isinstance(r.get("t"), bool)
        ]
        return (min(ts), max(ts)) if ts else (None, None)

    g_first, g_last = span(guard)
    s_lines = [r for r in podstats if r.get("kind") == "s"]
    s_first, s_last = span(s_lines)
    return {
        "guard": {
            "lines": len(guard),
            "kinds": dict(Counter(str(r.get("kind")) for r in guard)),
            "first_t": g_first,
            "last_t": g_last,
        },
        "podstats": {
            "s_lines": len(s_lines),
            "first_t": s_first,
            "last_t": s_last,
            "pause_lines": sum(1 for r in podstats if r.get("kind") == "pause"),
            "start_lines": sum(1 for r in podstats if r.get("kind") == "start"),
        },
    }


def counts(c: Any) -> dict[str, int]:
    """A `podlogs.Compiles` as counts (no paths, no log text)."""
    return {
        "new_files": len(c.files),
        "files_not_listed": int(c.files_not_listed),
        "compiler_seconds": len(c.compiler_seconds),
        "compiler_pids": len({pid for _, pid, _ in c.compiler_seconds}),
        "flat_seconds": len(c.stall_seconds),
        "monitor_lines": len(c.monitor_lines),
        "monitor_untimed": len(c.monitor_untimed),
        "guard_signs": len(c.guard_signs),
        "signs": int(c.signs),
    }


def _read_text(path: Path) -> str:
    """A regular file's text (never through a link), at most `READ_CAP` bytes."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path.name}: not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(READ_CAP).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def read(data: Mapping[str, Any], archive: Path, podlogs: Any) -> dict[str, Any]:
    """`data` (module docstring) against the archive directory; `podlogs` is
    `loom_poolmgr.podlogs` (its `compiles_after`)."""
    # Per copy (oldest first) and kind, the texts read; then per kind the latest copy
    # that has one (`sources`).
    by_copy: list[dict[str, list[str]]] = []
    labels: list[str | None] = []
    files: list[dict[str, Any]] = []
    problems: list[str] = []
    for label, names in copies_of(data):
        got: dict[str, list[str]] = {}
        by_copy.append(got)
        for name in names:
            parsed = parse_name(name)
            if parsed is None:
                continue  # the copy's other kinds (proxy, sampler, kernel) are not read
            own, kind = parsed
            if label is not None and own != label:
                problems.append(f"{name}: listed in the copy {label!r}, named {own!r}")
                continue
            try:
                text = _read_text(archive / name)
            except OSError as e:
                problems.append(f"{name}: {type(e).__name__}")
                continue
            got.setdefault(kind, []).append(text)
            files.append({"name": name, "kind": kind, "copy": own, "bytes": len(text.encode())})
            label = own if label is None else label
        labels.append(label)
    texts: dict[str, list[str]] = {k: [] for k in KINDS.values()}
    sources: dict[str, str | None] = {k: None for k in KINDS.values()}
    for kind in KINDS.values():
        for i in range(len(by_copy) - 1, -1, -1):
            if by_copy[i].get(kind):
                texts[kind] = by_copy[i][kind]
                sources[kind] = labels[i]
                break
    theta = data.get("theta_s")
    shift = float(theta) if isinstance(theta, int | float) and not isinstance(theta, bool) else 0.0
    guard_lines = [ln for t in texts["compile_guard"] for ln in t.splitlines()]
    podstats_lines = [ln for t in texts["podstats"] for ln in t.splitlines()]
    engine = "\n".join(texts["engine"])
    ready = float(data["ready_at"]) + shift
    until = float(data["until"]) + shift if data.get("until") is not None else None
    after = podlogs.compiles_after(ready, guard_lines, podstats_lines, engine, until=until)
    by_step: dict[str, Any] = {}
    for step, t0, t1 in data.get("windows") or []:
        c = podlogs.compiles_after(
            float(t0) + shift, guard_lines, podstats_lines, engine, until=float(t1) + shift
        )
        by_step[str(step)] = counts(c)
    return {
        "files": files,
        "copies": labels,
        "sources": sources,
        "problems": problems,
        "clock_shift_s": shift,
        "clock_shift_measured": isinstance(theta, int | float) and not isinstance(theta, bool),
        "cause_a": {"after_ready": counts(after), "by_step": by_step},
        "records": record_bounds(json_lines(guard_lines), json_lines(podstats_lines)),
        "plugin": plugin_facts(engine),
        "warmup": warmup_summary(ln for t in texts["warmup"] for ln in t.splitlines()),
        "host": host_facts(podstats_lines),
    }


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    if cmd != "read":
        raise SystemExit(f"m4_probe_read: unknown command {cmd!r}")
    state = os.environ.get("LOOM_POOLMGR_STATE_DIR") or ""
    if not state:
        raise SystemExit("m4_probe_read: LOOM_POOLMGR_STATE_DIR is not set")
    podlogs = importlib.import_module("loom_poolmgr.podlogs")
    data: Any = globals().get("M4_DATA")
    print(json.dumps(read(data, Path(state) / "pod-logs", podlogs)))


if __name__ == "__main__":
    main(sys.argv[1:])
