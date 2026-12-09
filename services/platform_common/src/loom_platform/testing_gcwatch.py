"""Garbage-collection watch for the test suite (pytest plugin; measurement only).

Issues #74 and #86: under CI's `pytest -n auto`, the gateway's Redis timers expired while
one generation-2 collection of about 1.3 s ran on the test's event-loop thread. This
plugin records, in every pytest process (each xdist worker, the controller, or the one
process without xdist), what is needed to tell why such a collection is long and whether
it recurs:

Always on (see "Cost"):
- every generation-2 collection: wall time (`perf_counter`) and the collecting thread's
  CPU time (`thread_time`) between gc's "start" and "stop" callbacks, the thread (main
  or not), gc's own collected/uncollectable counts, pymalloc's allocated blocks before
  and after (`sys.getallocatedblocks()`), and the test and phase (setup, call, teardown,
  after) running at that moment; also any generation-0/1 collection of 0.05 s or longer.
  CPU close to wall: the collector itself (or finalizers and weakref callbacks it ran)
  took the time; CPU far below wall: the thread was not running (CPU starvation, or a
  finalizer that released the GIL).
- per test, the growth of `sys.getallocatedblocks()` from its logstart to its logfinish
  (a cheap proxy for what the test left in the heap; the first test of a module also
  carries its module fixtures); the 30 largest per process.
- printed only when some collection took `LOOM_TEST_GC_PRINT_S` (default 0.2) seconds
  or longer: one line each. Nothing is printed otherwise, so a normal run's output is
  unchanged.

With `LOOM_TEST_GC_REPORT=1` (the heavy part, off by default):
- checkpoints (after collection, then after a test when at least 50 tests and 100 times
  the previous checkpoint's own cost have passed, and at session end): `gc.get_count()`,
  the tracked objects per generation (`len(gc.get_objects(generation=g))`), the
  allocated blocks, and RSS (Linux only: `/proc/self/statm` now, `getrusage` peak).
- a census of the 40 most numerous tracked types, taken at a checkpoint whose tracked
  total is at least 1.5 times the last census's (so the kept one is from the largest
  heap seen, within that factor), with, for the 4 most numerous container types, what a
  sample of up to 200 of them holds (dict keys, item types, function names). Who holds
  them is not measured: `gc.get_referrers` over millions of objects costs seconds.
- the full report at the end of the terminal summary (under about 150 lines).

`LOOM_TEST_GC_JSON=<path>`: the controller (or the one process) writes everything
recorded, per process, as JSON there (with or without the report).

Why the tracked-object count is not taken at each collection: `gc.get_objects()` is a
full pass over the tracked objects plus a list of them, so inside the gc callback it would
lengthen the very pause being measured (and every gen-2 collection); it is taken only at
checkpoints, whose cost is itself recorded and kept near 1% of the run.

Cost: the gc callback reads two clocks at start and stop of each collection, and for
gen 2 the allocated-block count outside the timed span (a walk over pymalloc's pools:
about 0.1 ms on a heap of 9M blocks, measured on the PC with Python 3.12); each test
reads the allocated-block count twice. With the report: on a heap of 3M tracked objects
a checkpoint's three `get_objects` took about 50 ms and a census about 0.5 s (same PC),
so checkpoints wait at least 100 times the last one's cost. It never calls
`gc.collect()`, `gc.freeze()`, `gc.disable()` or changes thresholds. Checkpoints run
between tests, in the "gcwatch" phase, so a collection one of them triggers is labelled
as the plugin's.

Workers send their records to the controller through xdist's `workeroutput`.
"""

from __future__ import annotations

import gc
import heapq
import itertools
import json
import os
import sys
import threading
import time
import types
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

REPORT_ENV = "LOOM_TEST_GC_REPORT"
JSON_ENV = "LOOM_TEST_GC_JSON"
PRINT_ENV = "LOOM_TEST_GC_PRINT_S"
PRINT_S = 0.2  # collections this long are printed even without the report
SLOW_YOUNG_S = 0.05  # gen-0/1 collections this long are recorded too
CHECKPOINT_EVERY = 50  # tests at least between checkpoints
CHECKPOINT_SHARE = 0.01  # and at least cost / this many seconds since the last one
CENSUS_TOP = 40
CENSUS_GROWTH = 1.5
HINT_TYPES = 4
HINT_SAMPLE = 200
HINT_TOP = 5
GROWTH_TOP = 30
REPORT_LINES = 150
PRINT_TOP = 20
WORKEROUTPUT_KEY = "loom_gcwatch"
PLUGIN_NAME = "loom_gcwatch_state"

_CONTAINERS: tuple[type, ...] = (
    dict,
    list,
    tuple,
    set,
    frozenset,
    types.FunctionType,
    types.CellType,
    types.MethodType,
)


def _r(x: float, nd: int = 4) -> float:
    return round(x, nd)


def _num(n: float) -> str:
    n = float(n)
    for div, suffix in ((1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suffix}" if abs(n) < 100 * div else f"{n / div:.0f}{suffix}"
    return f"{n:.0f}"


def _rss() -> dict[str, int]:
    """Linux: the peak (`getrusage`, kB) and the current RSS (`/proc/self/statm`)."""
    out: dict[str, int] = {}
    if sys.platform != "linux":
        return out
    import resource

    out["maxrss_kb"] = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    try:
        pages = int(Path("/proc/self/statm").read_text().split()[1])
        out["rss_bytes"] = pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    return out


def _thread_name(ident: int) -> str:
    # No lock (threading.enumerate takes one): this runs outside gc, but cheaply.
    t = getattr(threading, "_active", {}).get(ident)
    return str(getattr(t, "name", f"thread {ident}"))


def _bucket(n: int) -> str:
    for hi, label in ((0, "0"), (1, "1"), (4, "2-4"), (16, "5-16"), (64, "17-64")):
        if n <= hi:
            return label
    return "65+"


def _signature(o: Any) -> str:
    """What a container holds, from type names, str dict keys and function names only
    (never repr or comparison of arbitrary objects)."""
    try:
        tp = type(o)
        if tp is dict:
            keys = [
                k[:30] if isinstance(k, str) else f"<{type(k).__name__}>"
                for k in itertools.islice(o, 6)
            ]
            more = len(o) - len(keys)
            return "{" + ", ".join(keys) + (f", +{more}" if more > 0 else "") + "}"
        if tp in (list, tuple, set, frozenset):
            items = ",".join(type(x).__name__ for x in itertools.islice(o, 3))
            return f"len {_bucket(len(o))} [{items}]"
        if tp is types.FunctionType:
            return f"{o.__module__}.{o.__qualname__}"
        if tp is types.CellType:
            try:
                return f"cell of {type(o.cell_contents).__name__}"
            except ValueError:
                return "empty cell"
        if tp is types.MethodType:
            func = getattr(o, "__func__", None)
            return f"method {getattr(func, '__qualname__', type(func).__name__)}"
    except Exception as e:  # a diagnostic never breaks a run
        return f"? ({type(e).__name__})"
    return tp.__name__


def _type_name(tp: type) -> str:
    return f"{getattr(tp, '__module__', '?')}.{getattr(tp, '__qualname__', tp.__name__)}"


def census(objs: list[Any]) -> dict[str, Any]:
    counts: Counter[type] = Counter(type(o) for o in objs)
    top = counts.most_common(CENSUS_TOP)
    chosen = [tp for tp, _ in counts.most_common() if tp in _CONTAINERS][:HINT_TYPES]
    stride = {tp: max(1, counts[tp] // HINT_SAMPLE) for tp in chosen}
    seen: Counter[type] = Counter()
    sigs: dict[type, Counter[str]] = {tp: Counter() for tp in chosen}
    for o in objs:
        tp = type(o)
        if tp in sigs:
            k = seen[tp]
            seen[tp] = k + 1
            if k % stride[tp] == 0 and k // stride[tp] < HINT_SAMPLE:
                sigs[tp][_signature(o)] += 1
    return {
        "total": len(objs),
        "types": [{"type": _type_name(tp), "count": n} for tp, n in top],
        "contents": [
            {
                "type": _type_name(tp),
                "sampled": sum(sigs[tp].values()),
                "top": [{"holds": s, "count": n} for s, n in sigs[tp].most_common(HINT_TOP)],
            }
            for tp in chosen
        ],
    }


class Watch:
    """One pytest process's records; registered as a plugin for the per-test hooks."""

    def __init__(self, config: pytest.Config, proc: str, heavy: bool) -> None:
        self.config = config
        self.proc = proc
        self.heavy = heavy
        self.runs_tests = True
        self.t0 = time.perf_counter()
        self.main_ident = threading.main_thread().ident
        self.test: str | None = None
        self.phase = "collection"
        self.tests_done = 0
        self.by_gen = [[0, 0.0], [0, 0.0], [0, 0.0]]  # count, wall seconds
        self.full: list[dict[str, Any]] = []
        self.slow_young: list[dict[str, Any]] = []
        self.callback_errors = 0
        self._named = (0, 0)  # records of full / slow_young whose thread is named
        self._start: tuple[float, float, int] | None = None
        self._growth: list[tuple[int, str]] = []  # min-heap of the largest
        self._blocks0: int | None = None
        self.checkpoints: list[dict[str, Any]] = []
        self.census: dict[str, Any] | None = None
        self._census_total = 0
        self._since_cp = 0
        self._last_cp_end = 0.0
        self._last_cp_cost = 0.0
        self.workers: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ gc callback

    def on_gc(self, phase: str, info: dict[str, Any]) -> None:
        try:
            if phase == "start":
                blocks = sys.getallocatedblocks() if info["generation"] == 2 else -1
                self._start = (time.perf_counter(), time.thread_time(), blocks)
                return
            end, cpu_end = time.perf_counter(), time.thread_time()
            start, self._start = self._start, None
            if start is None:
                return
            gen = int(info["generation"])
            wall = end - start[0]
            stats = self.by_gen[gen]
            stats[0] += 1
            stats[1] += wall
            if gen != 2 and wall < SLOW_YOUNG_S:
                return
            ident = threading.get_ident()
            rec = {
                "t_s": _r(start[0] - self.t0, 3),
                "at": _r(time.time() - wall, 3),
                "gen": gen,
                "wall_s": _r(wall),
                "cpu_s": _r(cpu_end - start[1]),
                "collected": int(info.get("collected", -1)),
                "uncollectable": int(info.get("uncollectable", -1)),
                "main_thread": ident == self.main_ident,
                "thread_ident": ident,
                "test": self.test,
                "phase": self.phase,
                "tests_done": self.tests_done,
            }
            if gen == 2:
                rec["blocks_before"] = start[2]
                rec["blocks_after"] = sys.getallocatedblocks()
                self.full.append(rec)
            else:
                self.slow_young.append(rec)
        except Exception:  # an exception here would be an unraisable warning in a test
            self.callback_errors += 1

    # ------------------------------------------------------------ pytest hooks

    @pytest.hookimpl(trylast=True)
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        if self.proc == "main" and self.config.pluginmanager.has_plugin("dsession"):
            self.proc = "controller"
            self.runs_tests = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session: pytest.Session) -> None:
        if self.heavy and self.runs_tests:
            self.checkpoint("after collection")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
        if self.runs_tests:
            self.test, self.phase = nodeid, "start"
            self._blocks0 = sys.getallocatedblocks()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        self.phase = "setup"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Item) -> None:
        self.phase = "call"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item, nextitem: pytest.Item | None) -> None:
        self.phase = "teardown"

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logfinish(self, nodeid: str, location: Any) -> None:
        if not self.runs_tests:
            return
        self.phase = "after"
        self.tests_done += 1
        self._name_threads()
        if self._blocks0 is not None:
            entry = (sys.getallocatedblocks() - self._blocks0, nodeid)
            if len(self._growth) < GROWTH_TOP:
                heapq.heappush(self._growth, entry)
            elif entry > self._growth[0]:
                heapq.heapreplace(self._growth, entry)
            self._blocks0 = None
        if self.heavy:
            self._since_cp += 1
            due = time.perf_counter() - self._last_cp_end >= self._last_cp_cost / CHECKPOINT_SHARE
            if self._since_cp >= CHECKPOINT_EVERY and due:
                self.checkpoint("periodic")

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self.heavy and self.runs_tests:
            self.checkpoint("session end")
        workeroutput = getattr(self.config, "workeroutput", None)
        if workeroutput is not None:
            workeroutput[WORKEROUTPUT_KEY] = json.dumps(self.record())

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        out = getattr(node, "workeroutput", None) or {}
        wid = str(getattr(node, "workerinput", {}).get("workerid", "?"))
        raw = out.get(WORKEROUTPUT_KEY)
        if raw is None:
            self.workers[wid] = {"proc": wid, "missing": True, "error": str(error)[:300]}
        else:
            self.workers[wid] = json.loads(raw)

    @pytest.hookimpl(trylast=True)
    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if self.config.option.collectonly:
            return
        procs = self.all_records()
        path = os.environ.get(JSON_ENV)
        written = None
        if path:
            try:
                p = Path(path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({"version": 1, "processes": procs}, indent=1))
                written = str(p)
            except OSError as e:
                written = f"not written: {e}"
        lines = render(procs, heavy=self.heavy, print_s=_print_s(), json_path=written)
        if lines:
            terminalreporter.write_sep("=", "gc watch (issues #74, #86)")
            for line in lines:
                terminalreporter.write_line(line)

    # ------------------------------------------------------------ records

    def checkpoint(self, why: str) -> None:
        phase, self.phase = self.phase, "gcwatch"
        t = time.perf_counter()
        try:
            sizes = [len(gc.get_objects(generation=g)) for g in range(3)]
            total = sum(sizes)
            took_census = False
            if total >= self._census_total * CENSUS_GROWTH:
                objs = gc.get_objects()
                try:
                    self.census = census(objs)
                finally:
                    del objs
                self.census["t_s"] = _r(t - self.t0, 1)
                self.census["tests_done"] = self.tests_done
                self._census_total = total
                took_census = True
            cost = time.perf_counter() - t
            self.checkpoints.append(
                {
                    "why": why,
                    "t_s": _r(t - self.t0, 1),
                    "tests_done": self.tests_done,
                    "gc_count": list(gc.get_count()),
                    "tracked": sizes,
                    "blocks": sys.getallocatedblocks(),
                    **_rss(),
                    "census": took_census,
                    "cost_s": _r(cost),
                }
            )
        finally:
            self.phase = phase
            self._since_cp = 0
            self._last_cp_end = time.perf_counter()
            self._last_cp_cost = self._last_cp_end - t

    def _name_threads(self) -> None:
        """Names the threads of the collections recorded since the last call (not in the
        gc callback; soon after, while the thread most likely still runs)."""
        full, young = self._named
        n_full, n_young = len(self.full), len(self.slow_young)  # a gc here appends more
        if full == n_full and young == n_young:
            return
        for rec in itertools.chain(self.full[full:n_full], self.slow_young[young:n_young]):
            rec["thread"] = _thread_name(rec["thread_ident"])
        self._named = (n_full, n_young)

    def record(self) -> dict[str, Any]:
        self._name_threads()
        return {
            "proc": self.proc,
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "heavy": self.heavy,
            "runs_tests": self.runs_tests,
            "tests": self.tests_done,
            "elapsed_s": _r(time.perf_counter() - self.t0, 1),
            "gc_threshold": list(gc.get_threshold()),
            "gc_stats": gc.get_stats(),
            "by_generation": [{"count": c, "wall_s": _r(w)} for c, w in self.by_gen],
            "full_collections": self.full,
            "slow_young_collections": self.slow_young,
            "callback_errors": self.callback_errors,
            "growth_top": [{"blocks": b, "test": n} for b, n in sorted(self._growth, reverse=True)],
            "checkpoints": self.checkpoints,
            "census": self.census,
            **_rss(),
        }

    def all_records(self) -> dict[str, dict[str, Any]]:
        procs = {self.proc: self.record()}
        for wid in sorted(self.workers, key=lambda w: (len(w), w)):
            procs[wid] = self.workers[wid]
        return procs


# ---------------------------------------------------------------- report


def _print_s() -> float:
    try:
        return float(os.environ.get(PRINT_ENV, PRINT_S))
    except ValueError:
        return PRINT_S


def _clock(at: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"


def _gc_line(prefix: str, r: dict[str, Any]) -> str:
    where = "main thread" if r.get("main_thread") else f"thread {r.get('thread', '?')}"
    blocks = ""
    if "blocks_before" in r:
        blocks = f" blocks {_num(r['blocks_before'])}->{_num(r['blocks_after'])}"
    return (
        f"{prefix}gen {r['gen']} {r['wall_s']:.3f} s (CPU {r['cpu_s']:.3f} s, {where})"
        f" at {_clock(r['at'])} +{r['t_s']:.1f}s, collected {r['collected']}"
        f" uncollectable {r['uncollectable']}{blocks}; test {r['test'] or '-'} [{r['phase']}]"
    )


def _chunks(items: list[str], per_line: int, indent: str) -> list[str]:
    return [indent + "; ".join(items[i : i + per_line]) for i in range(0, len(items), per_line)]


def _spread(points: list[dict[str, Any]], keep: int) -> list[dict[str, Any]]:
    if len(points) <= keep:
        return points
    biggest = max(range(len(points)), key=lambda i: sum(points[i]["tracked"]))
    idx = {round(i * (len(points) - 1) / (keep - 2)) for i in range(keep - 1)} | {biggest}
    return [points[i] for i in sorted(idx)]


def _proc_block(proc: str, d: dict[str, Any]) -> list[str]:
    if d.get("missing"):
        return [f"  {proc}: no records (worker lost: {d.get('error')})"]
    gens = d["by_generation"]
    head = (
        f"  {proc} (pid {d['pid']}, Python {d['python']}): {d['tests']} tests in"
        f" {d['elapsed_s']:.0f} s; collections gen 2: {gens[2]['count']}"
        f" ({gens[2]['wall_s']:.3f} s), gen 1: {gens[1]['count']} ({gens[1]['wall_s']:.3f} s),"
        f" gen 0: {gens[0]['count']} ({gens[0]['wall_s']:.3f} s)"
    )
    if "maxrss_kb" in d:
        head += f"; peak RSS {d['maxrss_kb'] / 1024:.0f} MB"
    if d.get("callback_errors"):
        head += f"; callback errors {d['callback_errors']}"
    out = [head]
    longest = sorted(d["full_collections"], key=lambda r: r["wall_s"], reverse=True)[:10]
    out += [_gc_line("    ", r) for r in longest]
    young = sorted(d["slow_young_collections"], key=lambda r: r["wall_s"], reverse=True)
    out += [_gc_line("    ", r) for r in young[:3]]
    cps = d.get("checkpoints") or []
    if cps:
        pts = [
            f"+{c['t_s']:.0f}s {c['tests_done']}t {'/'.join(_num(x) for x in c['tracked'])}"
            f" blk {_num(c['blocks'])}"
            + (f" rss {c['rss_bytes'] / 2**20:.0f}MB" if "rss_bytes" in c else "")
            for c in _spread(cps, 12)
        ]
        cost = sum(c["cost_s"] for c in cps)
        out.append(
            f"    heap (time, tests, tracked gen0/gen1/gen2, blocks, RSS), {len(cps)}"
            f" checkpoints costing {cost:.2f} s:"
        )
        out += _chunks(pts, 4, "      ")
    c = d.get("census")
    if c:
        out.append(
            f"    census at +{c['t_s']:.0f}s ({c['tests_done']} tests),"
            f" {_num(c['total'])} tracked; top types:"
        )
        out += _chunks([f"{t['type']} {_num(t['count'])}" for t in c["types"][:16]], 4, "      ")
        for h in c["contents"]:
            tops = ", ".join(f"{x['holds']} {x['count']}" for x in h["top"][:3])
            out.append(f"      {h['type']}, {h['sampled']} sampled: {tops}")
    growth = d.get("growth_top") or []
    if growth:
        out.append("    largest allocated-block growth per test:")
        out += [f"      +{_num(g['blocks'])} {g['test']}" for g in growth[:5]]
    return out


def render(
    procs: dict[str, dict[str, Any]],
    *,
    heavy: bool,
    print_s: float,
    json_path: str | None,
) -> list[str]:
    """The terminal report: empty unless heavy or a collection reached `print_s`."""
    tail = [f"  JSON: {json_path}"] if json_path else []
    if not heavy:
        slow = [
            (proc, r)
            for proc, d in procs.items()
            for r in itertools.chain(
                d.get("full_collections", []), d.get("slow_young_collections", [])
            )
            if r["wall_s"] >= print_s
        ]
        if not slow:
            return []
        slow.sort(key=lambda x: x[1]["wall_s"], reverse=True)
        lines = [f"  collections of {print_s} s or longer ({REPORT_ENV}=1 for the full report):"]
        lines += [_gc_line(f"  {proc} ", r) for proc, r in slow[:PRINT_TOP]]
        if len(slow) > PRINT_TOP:
            lines.append(f"  ... {len(slow) - PRINT_TOP} more")
        return lines + tail
    budget = max(8, (REPORT_LINES - 2 - len(tail)) // max(1, len(procs)))
    lines = []
    for proc, d in procs.items():
        block = _proc_block(proc, d)
        if len(block) > budget:
            block = [
                *block[: budget - 1],
                f"    ... {len(block) - budget + 1} lines more in the JSON",
            ]
        lines += block
    return lines + tail


# ---------------------------------------------------------------- plugin entry


def pytest_configure(config: pytest.Config) -> None:
    workerinput = getattr(config, "workerinput", None)
    proc = str(workerinput["workerid"]) if workerinput else "main"
    watch = Watch(config, proc, heavy=os.environ.get(REPORT_ENV, "") not in ("", "0"))
    config.pluginmanager.register(watch, PLUGIN_NAME)
    gc.callbacks.append(watch.on_gc)


def pytest_unconfigure(config: pytest.Config) -> None:
    watch = config.pluginmanager.get_plugin(PLUGIN_NAME)
    if isinstance(watch, Watch):
        if watch.on_gc in gc.callbacks:
            gc.callbacks.remove(watch.on_gc)
        config.pluginmanager.unregister(watch, PLUGIN_NAME)
