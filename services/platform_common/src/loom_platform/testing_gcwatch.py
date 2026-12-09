"""Garbage-collection watch for the test suite (pytest plugin; measurement, plus an
optional heap-size pass rule, the "heap gate" below).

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
- on Linux, for every generation-2 collection, what the kernel counted for the
  collecting thread over it (`getrusage(RUSAGE_THREAD)`: user and system CPU, minor and
  major page faults, voluntary and involuntary context switches; its run-queue wait from
  `/proc/thread-self/schedstat`) and the machine's steal time (`/proc/stat`, all CPUs).
  These tell a slow collector (user CPU) from page faults and memory work (system CPU,
  faults), from waiting for a CPU (run-queue wait) and from the VM losing its CPUs (steal).
  They are read outside the timed span.
- per test, the growth of `sys.getallocatedblocks()` from its logstart to its logfinish
  (a cheap proxy for what the test left in the heap; the first test of a module also
  carries its module fixtures); the 30 largest per process.
- printed only when some collection took `LOOM_TEST_GC_PRINT_S` (default 0.2) seconds
  or longer: one line each. Nothing is printed otherwise, so a normal run's output is
  unchanged.

With `LOOM_TEST_GC_REPORT=1` (the heavy part, off by default):
- checkpoints: after collection; after the freeze, if `loom_platform.testing_gcfreeze`
  froze the heap at the end of collection (this plugin's `pytest_collection_finish` is a
  wrapper: "after collection" is taken before the freeze, "after freeze" after it); at
  the next test boundary after a generation-2 collection (while the heap gate is on,
  after every one; otherwise always after one of 0.1 s or longer, up to 60 per process,
  and after a shorter one only while all checkpoints so far have cost under 2% of the
  run), so each
  generation-2 collection gets the tracked-object count at the boundary after it
  (`tracked_next_boundary`; the session-end checkpoint fills in any left); periodically
  after a test when at least 50 tests and 100 times the previous checkpoint's own cost
  have passed; and at session end. Each records `gc.get_count()`, the tracked objects
  per generation (`len(gc.get_objects(generation=g))`), the frozen objects
  (`gc.get_freeze_count()`: `gc.get_objects()` does not return them, so after a freeze
  the tracked counts are the unfrozen heap and tracked plus frozen is the whole tracked
  heap), the allocated blocks, and RSS (Linux only: `/proc/self/statm` now, `getrusage`
  peak).
- a census of the 100 most numerous tracked types, taken after collection, after the
  freeze, at every checkpoint whose tracked plus frozen total is at least 1.5 times the
  last census's, and at session end; all are kept, and the report shows the largest and
  what grew from the first census of the same scope to it. A census sees the objects
  `gc.get_objects()` returns: after the freeze, the unfrozen ones only (it records the
  frozen count), so growth after a freeze is measured from the "after freeze" census.
  Each census also counts a fixed list of types that hold loops, tasks, sockets,
  servers and clients (`WATCH_TYPES`, by class name), the objects whose type has a
  `__del__` (finalizers run inside a collection), and, for the 4 most numerous container
  types, what a sample of up to 200 of them holds (dict keys, item types, function
  names). Who holds them is not measured: `gc.get_referrers` over millions of objects
  costs seconds.
- the full report at the end of the terminal summary (about 60 lines per worker).

`LOOM_TEST_GC_JSON=<path>`: the controller (or the one process) writes everything
recorded, per process, as JSON there (with or without the report). A relative path is
taken from the directory pytest started in.

Why the tracked-object count is not taken inside the gc callback: `gc.get_objects()` is
a full pass over the tracked objects plus a list of them, so there it would lengthen the
very pause being measured; it is taken at the next test boundary instead.

Cost: the gc callback reads two clocks at start and stop of each collection, and for
gen 2 the allocated-block count, one `getrusage` and two small /proc reads, all outside
the timed span (the block count is a walk over pymalloc's pools: about 0.1 ms on a heap
of 9M blocks, measured on the PC with Python 3.12); each test reads the allocated-block
count twice. With the report: on a heap of 3M tracked objects a checkpoint's three
`get_objects` took about 50 ms and a census about 0.5 s (same PC); every checkpoint's
cost is recorded (`cost_s`). This plugin never calls `gc.collect()`, `gc.freeze()`,
`gc.disable()` or changes thresholds (the freeze, and its one `gc.collect()`, are
`loom_platform.testing_gcfreeze`'s; each process's record carries what that plugin did,
under "freeze"). Checkpoints run between tests, in the "gcwatch"
phase, so a collection one of them triggers is labelled as the plugin's. An error in a
measurement is counted and recorded, never raised into pytest.

Workers send their records to the controller through xdist's `workeroutput`; a worker
that dies loses its records (the controller lists it as lost).

Heap gate (`LOOM_TEST_GC_HEAP_LIMIT=<objects>`, the user's decision of 2026-12-09, "gate
on heap size"; off when unset): a pass rule on how large each test process's heap grows.
It needs `LOOM_TEST_GC_REPORT=1` (set without it, the run stops at once with a usage
error rather than passing unmeasured), and while it is on every generation-2 collection
gets its checkpoint at the next test boundary. The quantity, per process that ran tests:
the largest `tracked + frozen` count read at most one test boundary after a full
collection that the plugin's own checkpoints did not trigger (`heap_samples`). Right
after a full collection the heap holds almost only live objects (plus what the rest of
that test left), so the reading does not depend on when collections happen to run the
way a count at an arbitrary boundary does (that one includes uncollected garbage).
Tracked plus frozen is the whole tracked heap with or without the freeze; with it, the
count also keeps any frozen object that has since become cyclic garbage (a freeze keeps
those for good). Which tests run in
which xdist worker still varies between runs (`--dist loadgroup` hands tests out as
workers become free), so a worker's reading depends on its share of the suite. At
session end the controller (or the one process) compares each process's reading with the
limit. A reading over it, a worker that came up and sent no record, or a process with no
reading at all fails the gate; so does an error in the gate itself. A failed gate prints
one block in the terminal summary (each process's reading; for one over the limit, the
types that grew by census and the tests with the largest allocated-block growth) and
turns an exit status of 0 into 1; a run that failed already keeps its own status. A
passed gate prints its readings too. Not applied under `--collect-only`. The JSON (with
`LOOM_TEST_GC_JSON`) carries the verdict under "heap_gate".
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
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

REPORT_ENV = "LOOM_TEST_GC_REPORT"
JSON_ENV = "LOOM_TEST_GC_JSON"
PRINT_ENV = "LOOM_TEST_GC_PRINT_S"
HEAP_LIMIT_ENV = "LOOM_TEST_GC_HEAP_LIMIT"
PRINT_S = 0.2  # collections this long are printed even without the report
SLOW_YOUNG_S = 0.05  # gen-0/1 collections this long are recorded too
CHECKPOINT_EVERY = 50  # tests at least between periodic checkpoints
CHECKPOINT_SHARE = 0.01  # and at least cost / this many seconds since the last one
GEN2_CP_ALWAYS_S = 0.1  # a gen-2 collection this long always gets a checkpoint after it
GEN2_CP_MAX = 60  # at most this many of those per process
CHECKPOINT_BUDGET = 0.02  # after a shorter one, only while checkpoints cost under this
CENSUS_TOP = 100
CENSUS_PRINT = 16
CENSUS_GROWTH = 1.5
HINT_TYPES = 4
HINT_SAMPLE = 200
HINT_TOP = 5
GROWTH_TOP = 30
REPORT_LINES = 320
PROC_LINES_MIN = 12
PRINT_TOP = 20
ALL_GEN2_PRINT = 60
WORKEROUTPUT_KEY = "loom_gcwatch"
PLUGIN_NAME = "loom_gcwatch_state"
FREEZE_PLUGIN = "loom_platform.testing_gcfreeze"
PROBE_FIELDS = (
    "user_s",
    "sys_s",
    "minflt",
    "majflt",
    "vol_cs",
    "invol_cs",
    "runq_wait_s",
    "steal_s",
)

# Types counted in every census whatever their rank, by class name (`__qualname__`):
# what a leaked test stack (loop, tasks, servers, clients, sockets) would leave alive.
WATCH_TYPES = frozenset(
    {
        "Task",
        "Future",
        "coroutine",
        "async_generator",
        "frame",
        "traceback",
        "TimerHandle",
        "Handle",
        "_UnixSelectorEventLoop",
        "SelectorEventLoop",
        "ProactorEventLoop",
        "socket",
        "SSLContext",
        "SSLObject",
        "SSLSocket",
        "_SSLProtocolTransport",
        "Thread",
        "FastAPI",
        "Starlette",
        "Server",
        "Config",
        "AsyncClient",
        "Client",
        "Redis",
        "ConnectionPool",
        "Connection",
        "Engine",
        "LogRecord",
        "BenchRun",
    }
)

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

if sys.platform == "linux":
    import resource

    _CLK_TCK = float(os.sysconf("SC_CLK_TCK"))


def _freeze_state(config: pytest.Config | None) -> dict[str, Any]:
    """What `loom_platform.testing_gcfreeze` did in this process ({} if not loaded). Read
    through the plugin manager, not imported: importing it here, before `-p` loads it,
    would keep pytest from rewriting its asserts (a PytestAssertRewriteWarning)."""
    plugin = config.pluginmanager.get_plugin(FREEZE_PLUGIN) if config is not None else None
    get = getattr(plugin, "state", None)
    found = get(config) if callable(get) else None
    return dict(found) if isinstance(found, dict) else {}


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
    if sys.platform == "linux":  # a branch, not an early return: mypy checks it on Linux only
        out["maxrss_kb"] = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        try:
            pages = int(Path("/proc/self/statm").read_text().split()[1])
            out["rss_bytes"] = pages * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
    return out


def _head(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.read(fd, 512)
    finally:
        os.close(fd)


def _probe() -> tuple[float | None, ...] | None:
    """Linux: the calling thread's kernel counters and the machine's steal time, in the
    order of `PROBE_FIELDS` (None for a counter that could not be read)."""
    if sys.platform != "linux":
        return None
    else:  # a branch, not an early return: mypy checks it on Linux only
        ru = resource.getrusage(resource.RUSAGE_THREAD)
        out: list[float | None] = [
            ru.ru_utime,
            ru.ru_stime,
            ru.ru_minflt,
            ru.ru_majflt,
            ru.ru_nvcsw,
            ru.ru_nivcsw,
        ]
        try:  # "time on CPU (ns), time waiting on a run queue (ns), timeslices"
            out.append(int(_head("/proc/thread-self/schedstat").split()[1]) / 1e9)
        except (OSError, ValueError, IndexError):
            out.append(None)
        try:  # "cpu  user nice system idle iowait irq softirq steal ...", in clock ticks
            out.append(int(_head("/proc/stat").split(b"\n", 1)[0].split()[8]) / _CLK_TCK)
        except (OSError, ValueError, IndexError):
            out.append(None)
        return tuple(out)


def _probe_delta(
    before: tuple[float | None, ...], after: tuple[float | None, ...] | None
) -> dict[str, float | None]:
    if after is None:
        return {}
    return {
        k: None if a is None or b is None else _r(b - a)
        for k, a, b in zip(PROBE_FIELDS, before, after, strict=True)
    }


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


def _qualname(tp: type) -> str:
    # type's own descriptor: a metaclass cannot make this run other code
    return str(type.__dict__["__qualname__"].__get__(tp))


def _type_name(tp: type) -> str:
    try:
        return f"{type.__dict__['__module__'].__get__(tp)}.{_qualname(tp)}"
    except Exception:
        return f"?.{type.__dict__['__name__'].__get__(tp)}"


def _has_del(tp: type) -> bool:
    """Whether instances have a finalizer gc runs (`__del__`, also generators and
    coroutines), from the class dicts only (no attribute lookup that could run code)."""
    try:
        return any("__del__" in vars(k) for k in type.__dict__["__mro__"].__get__(tp))
    except Exception:
        return False


def census(objs: list[Any]) -> dict[str, Any]:
    counts: Counter[type] = Counter(map(type, objs))
    top = counts.most_common(CENSUS_TOP)
    watch: Counter[str] = Counter()
    finalizable: Counter[str] = Counter()
    for tp, n in counts.items():
        if _qualname(tp) in WATCH_TYPES:
            watch[_type_name(tp)] += n
        if _has_del(tp):
            finalizable[_type_name(tp)] += n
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
        "distinct_types": len(counts),
        "types": [{"type": _type_name(tp), "count": n} for tp, n in top],
        "watch": [{"type": t, "count": n} for t, n in watch.most_common()],
        "finalizable": {
            "objects": sum(finalizable.values()),
            "types": [{"type": t, "count": n} for t, n in finalizable.most_common(10)],
        },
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

    def __init__(
        self,
        config: pytest.Config,
        proc: str,
        heavy: bool,
        json_path: str | None = None,
        heap_limit: int | None = None,
    ) -> None:
        self.config = config
        self.proc = proc
        self.heavy = heavy
        self.json_path = json_path
        self.heap_limit = heap_limit
        self.gate = heavy and heap_limit is not None
        self.gate_result: dict[str, Any] | None = None
        self.ready: set[str] = set()  # xdist workers that came up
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
        self.errors: list[str] = []  # the plugin's own errors outside the gc callback
        self._named = (0, 0)  # records of full / slow_young whose thread is named
        self._start: tuple[float, float, int, tuple[float | None, ...] | None] | None = None
        self._growth: list[tuple[int, str]] = []  # min-heap of the largest
        self._blocks0: int | None = None
        self.checkpoints: list[dict[str, Any]] = []
        self.censuses: list[dict[str, Any]] = []
        self._census_total = 0
        self._since_cp = 0
        self._last_cp_end = 0.0
        self._last_cp_cost = 0.0
        self._cp_cost_total = 0.0
        self._cp_full = 0  # gen-2 records before this index have their boundary count
        self._gen2_cps = 0
        self.workers: dict[str, dict[str, Any]] = {}

    def _error(self, where: str, e: BaseException) -> None:
        if len(self.errors) < 20:
            self.errors.append(f"{where}: {type(e).__name__}: {e}"[:300])

    # ------------------------------------------------------------ gc callback

    def on_gc(self, phase: str, info: dict[str, Any]) -> None:
        try:
            if phase == "start":
                if info["generation"] == 2:
                    blocks, probe = sys.getallocatedblocks(), _probe()
                else:
                    blocks, probe = -1, None
                self._start = (time.perf_counter(), time.thread_time(), blocks, probe)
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
            rec: dict[str, Any] = {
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
                if start[3] is not None:
                    rec["probe"] = _probe_delta(start[3], _probe())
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

    @pytest.hookimpl(wrapper=True)
    def pytest_collection_finish(self, session: pytest.Session) -> Generator[None, None, None]:
        # A wrapper: the first checkpoint comes before every plugin's hook here (the
        # freeze's included), the second after them, only if the heap was frozen then.
        heavy = self.heavy and self.runs_tests
        frozen = gc.get_freeze_count()
        if heavy:
            self.checkpoint("after collection")
        result = yield
        if heavy and gc.get_freeze_count() > frozen:
            self.checkpoint("after freeze")
        return result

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
        try:
            self._name_threads()
            if self._blocks0 is not None:
                entry = (sys.getallocatedblocks() - self._blocks0, nodeid)
                if len(self._growth) < GROWTH_TOP:
                    heapq.heappush(self._growth, entry)
                elif entry > self._growth[0]:
                    heapq.heapreplace(self._growth, entry)
                self._blocks0 = None
        except Exception as e:
            self._error("logfinish", e)
        if self.heavy:
            self._since_cp += 1
            now = time.perf_counter()
            # A collection the plugin's own checkpoint triggered does not ask for another.
            new = [r for r in self.full[self._cp_full :] if r["phase"] != "gcwatch"]
            if new:
                slow = self._gen2_cps < GEN2_CP_MAX and any(
                    r["wall_s"] >= GEN2_CP_ALWAYS_S for r in new
                )
                # The heap gate reads every one (no budget: which readings exist must not
                # depend on how fast the machine is).
                if slow or self.gate or self._cp_cost_total <= CHECKPOINT_BUDGET * (now - self.t0):
                    self._gen2_cps += slow
                    self.checkpoint("after gen 2")
                    return
            due = now - self._last_cp_end >= self._last_cp_cost / CHECKPOINT_SHARE
            if self._since_cp >= CHECKPOINT_EVERY and due:
                self.checkpoint("periodic")

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self.heavy and self.runs_tests:
            self.checkpoint("session end")
        workeroutput = getattr(self.config, "workeroutput", None)
        if workeroutput is not None:
            try:
                workeroutput[WORKEROUTPUT_KEY] = json.dumps(self.record())
            except Exception as e:
                workeroutput[WORKEROUTPUT_KEY] = json.dumps(
                    {"proc": self.proc, "missing": True, "error": f"record failed: {e!r}"[:300]}
                )
            return
        if self.gate and self.heap_limit is not None and not self.config.option.collectonly:
            try:
                self.gate_result = heap_gate(self.all_records(), self.heap_limit)
            except Exception as e:  # the gate could not decide: not a pass
                self.gate_result = {
                    "limit": self.heap_limit,
                    "passed": False,
                    "processes": {},
                    "problems": [f"the heap gate failed: {type(e).__name__}: {e}"[:300]],
                }
            if not self.gate_result["passed"] and session.exitstatus == pytest.ExitCode.OK:
                session.exitstatus = pytest.ExitCode.TESTS_FAILED

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodeready(self, node: Any) -> None:
        self.ready.add(str(getattr(node, "workerinput", {}).get("workerid", "?")))

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        wid = "?"
        try:
            out = getattr(node, "workeroutput", None) or {}
            wid = str(getattr(node, "workerinput", {}).get("workerid", "?"))
            raw = out.get(WORKEROUTPUT_KEY)
            if raw is None:
                self.workers[wid] = {"proc": wid, "missing": True, "error": str(error)[:300]}
            else:
                self.workers[wid] = json.loads(raw)
        except Exception as e:
            self.workers[wid] = {"proc": wid, "missing": True, "error": f"unreadable: {e!r}"}

    @pytest.hookimpl(trylast=True)
    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        # Workers run this hook too (their terminal goes nowhere): only the controller or
        # the one process writes the JSON and prints.
        if self.config.option.collectonly or hasattr(self.config, "workerinput"):
            return
        if self.gate_result is not None:
            ok = self.gate_result["passed"]
            terminalreporter.write_sep(
                "=", f"heap gate {'passed' if ok else 'FAILED'} (issues #74, #86)", red=not ok
            )
            for line in gate_lines(self.gate_result):
                terminalreporter.write_line(line, red=not ok)
        try:
            procs = self.all_records()
            written = None
            if self.json_path:
                doc: dict[str, Any] = {"version": 2, "processes": procs}
                if self.gate_result is not None:
                    doc["heap_gate"] = self.gate_result
                try:
                    p = Path(self.json_path)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(json.dumps(doc, indent=1))
                    written = str(p)
                except (OSError, ValueError, TypeError) as e:
                    written = f"not written: {e}"
            lines = render(procs, heavy=self.heavy, print_s=_print_s(), json_path=written)
        except Exception as e:
            lines = [f"  gc watch failed: {type(e).__name__}: {e}"]
        if lines:
            terminalreporter.write_sep("=", "gc watch (issues #74, #86)")
            for line in lines:
                terminalreporter.write_line(line)

    # ------------------------------------------------------------ records

    def checkpoint(self, why: str) -> None:
        phase, self.phase = self.phase, "gcwatch"
        t = time.perf_counter()
        n_full = len(self.full)  # a collection during this one is linked at the next
        try:
            sizes = [len(gc.get_objects(generation=g)) for g in range(3)]
            frozen = gc.get_freeze_count()
            total = sum(sizes)
            for rec in self.full[self._cp_full : n_full]:
                rec["tracked_next_boundary"] = total
                rec["frozen_next_boundary"] = frozen
                rec["boundary_tests_later"] = self.tests_done - rec["tests_done"]
            self._cp_full = n_full
            took_census = False
            if why in ("session end", "after freeze") or (
                total + frozen >= self._census_total * CENSUS_GROWTH
            ):
                objs = gc.get_objects()
                try:
                    c = census(objs)
                finally:
                    del objs
                c.update(why=why, t_s=_r(t - self.t0, 1), tests_done=self.tests_done, frozen=frozen)
                self.censuses.append(c)
                self._census_total = max(self._census_total, total + frozen)
                took_census = True
            cost = time.perf_counter() - t
            self.checkpoints.append(
                {
                    "why": why,
                    "t_s": _r(t - self.t0, 1),
                    "tests_done": self.tests_done,
                    "gc_count": list(gc.get_count()),
                    "tracked": sizes,
                    "frozen": frozen,
                    "blocks": sys.getallocatedblocks(),
                    **_rss(),
                    "census": took_census,
                    "cost_s": _r(cost),
                }
            )
        except Exception as e:  # a diagnostic never breaks a run
            self._error(f"checkpoint {why}", e)
        finally:
            self.phase = phase
            self._since_cp = 0
            self._last_cp_end = time.perf_counter()
            self._last_cp_cost = self._last_cp_end - t
            self._cp_cost_total += self._last_cp_cost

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
            "freeze": _freeze_state(self.config),
            "frozen_now": gc.get_freeze_count(),
            "by_generation": [{"count": c, "wall_s": _r(w)} for c, w in self.by_gen],
            "full_collections": self.full,
            "slow_young_collections": self.slow_young,
            "callback_errors": self.callback_errors,
            "errors": self.errors,
            "growth_top": [{"blocks": b, "test": n} for b, n in sorted(self._growth, reverse=True)],
            "checkpoints": self.checkpoints,
            "checkpoint_cost_s": _r(self._cp_cost_total, 3),
            "censuses": self.censuses,
            **_rss(),
        }

    def all_records(self) -> dict[str, dict[str, Any]]:
        procs = {self.proc: self.record()}
        lost = {
            wid: {"proc": wid, "missing": True, "error": "came up but never reported back"}
            for wid in self.ready - set(self.workers)
        }
        workers = {**lost, **self.workers}
        for wid in sorted(workers, key=lambda w: (len(w), w)):
            procs[wid] = workers[wid]
        return procs


# ---------------------------------------------------------------- report


def _print_s() -> float:
    try:
        return float(os.environ.get(PRINT_ENV, PRINT_S))
    except ValueError:
        return PRINT_S


def _clock(at: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"


def _probe_text(p: dict[str, Any]) -> str:
    def f(k: str, fmt: str) -> str:
        v = p.get(k)
        return "?" if v is None else format(v, fmt)

    return (
        f"; thread user {f('user_s', '.3f')} sys {f('sys_s', '.3f')} s, run-queue wait"
        f" {f('runq_wait_s', '.3f')} s, faults {f('minflt', '.0f')}/{f('majflt', '.0f')},"
        f" ctx switches {f('vol_cs', '.0f')}/{f('invol_cs', '.0f')},"
        f" steal {f('steal_s', '.2f')} s (all CPUs)"
    )


def _gc_line(prefix: str, r: dict[str, Any]) -> str:
    where = "main thread" if r.get("main_thread") else f"thread {r.get('thread', '?')}"
    extra = ""
    if "blocks_before" in r:
        extra = f" blocks {_num(r['blocks_before'])}->{_num(r['blocks_after'])}"
    if "tracked_next_boundary" in r:
        extra += (
            f", tracked {_num(r['tracked_next_boundary'])} {r['boundary_tests_later']} tests later"
        )
    if r.get("probe"):
        extra += _probe_text(r["probe"])
    return (
        f"{prefix}gen {r['gen']} {r['wall_s']:.3f} s (CPU {r['cpu_s']:.3f} s, {where})"
        f" at {_clock(r['at'])} +{r['t_s']:.1f}s, collected {r['collected']}"
        f" uncollectable {r['uncollectable']}{extra}; test {r['test'] or '-'} [{r['phase']}]"
    )


def _chunks(items: list[str], per_line: int, indent: str) -> list[str]:
    return [indent + "; ".join(items[i : i + per_line]) for i in range(0, len(items), per_line)]


def _spread(points: list[dict[str, Any]], keep: int) -> list[dict[str, Any]]:
    if len(points) <= keep:
        return points
    biggest = max(range(len(points)), key=lambda i: heap_total(points[i]))
    idx = {round(i * (len(points) - 1) / (keep - 2)) for i in range(keep - 1)} | {biggest}
    return [points[i] for i in sorted(idx)]


def heap_total(c: dict[str, Any]) -> int:
    """Tracked plus frozen objects of a checkpoint (records from before the freeze
    existed have no "frozen": nothing was frozen then)."""
    return int(sum(c["tracked"])) + int(c.get("frozen", 0))


def _grew(censuses: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """The largest census, the first census of the same scope (the first census, or the
    "after freeze" census if the largest came after it: a census sees only the unfrozen
    heap), and the types that grew from one to the other, largest growth first."""
    big = max(censuses, key=lambda c: c["total"] + c.get("frozen", 0))
    first = censuses[0]
    for c in censuses:
        if c is big:
            break
        if c["why"] == "after freeze":
            first = c
    if first is big:
        return big, first, []
    before = {t["type"]: t["count"] for t in first["types"]}
    floor = first["types"][-1]["count"] if first["types"] else 0
    grew = sorted(
        ((t["count"] - before.get(t["type"], 0), t) for t in big["types"]),
        key=lambda x: x[0],
        reverse=True,
    )[:8]
    items = [
        f"{t['type']} +{_num(d)}"
        + ("" if t["type"] in before or not first["types"] else f" (was < {_num(floor)})")
        for d, t in grew
        if d > 0
    ]
    return big, first, items


def _census_lines(censuses: list[dict[str, Any]]) -> list[str]:
    big, first, grew = _grew(censuses)
    frozen = f" (+{_num(big['frozen'])} frozen, not in the census)" if big.get("frozen") else ""
    out = [
        f"    census at +{big['t_s']:.0f}s ({big['tests_done']} tests, {big['why']}, the"
        f" largest of {len(censuses)}), {_num(big['total'])} tracked{frozen}; top types:"
    ]
    top = big["types"][:CENSUS_PRINT]
    out += _chunks([f"{t['type']} {_num(t['count'])}" for t in top], 4, "      ")
    if first is not big:
        out.append(
            f"    grew from +{first['t_s']:.0f}s ({first['why']}, {_num(first['total'])}"
            f" tracked) to +{big['t_s']:.0f}s:"
        )
        out += _chunks(grew, 4, "      ")
    for h in big["contents"]:
        tops = ", ".join(f"{x['holds']} {x['count']}" for x in h["top"][:3])
        out.append(f"      {h['type']}, {h['sampled']} sampled: {tops}")
    watch = [f"{w['type']} {_num(w['count'])}" for w in big.get("watch", [])]
    if watch:
        out.append("    watched types:")
        out += _chunks(watch, 6, "      ")
    fin = big.get("finalizable")
    if fin:
        types_ = ", ".join(f"{t['type']} {_num(t['count'])}" for t in fin["types"][:5])
        out.append(f"    with __del__: {_num(fin['objects'])} objects; {types_}")
    return out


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
    if d.get("errors"):
        head += f"; plugin errors {len(d['errors'])}: {d['errors'][0]}"
    out = [head]
    fz = d.get("freeze") or {}
    if fz.get("froze"):
        out.append(
            f"    freeze after collection: {_num(fz.get('frozen', 0))} objects frozen (its"
            f" gc.collect() freed {fz.get('collected', '?')}, {fz.get('seconds', 0):.3f} s);"
            f" {_num(d.get('frozen_now', 0))} still frozen at the end"
        )
    elif fz.get("skipped"):
        out.append(f"    freeze after collection: not done, {fz['skipped']}")
    elif fz.get("enabled") is False:
        out.append("    freeze after collection: off (LOOM_TEST_GC_FREEZE=0)")
    longest = sorted(d["full_collections"], key=lambda r: r["wall_s"], reverse=True)[:10]
    out += [_gc_line("    ", r) for r in longest]
    young = sorted(d["slow_young_collections"], key=lambda r: r["wall_s"], reverse=True)
    out += [_gc_line("    ", r) for r in young[:3]]
    full = d["full_collections"]
    if full:
        out.append(
            "    every gen-2 collection (start, wall/CPU s, tracked at the next test boundary):"
        )
        items = [
            f"+{r['t_s']:.0f}s {r['wall_s']:.3f}/{r['cpu_s']:.3f}"
            + (f" {_num(r['tracked_next_boundary'])}" if "tracked_next_boundary" in r else "")
            for r in full[:ALL_GEN2_PRINT]
        ]
        out += _chunks(items, 6, "      ")
        if len(full) > ALL_GEN2_PRINT:
            out.append(f"      ... {len(full) - ALL_GEN2_PRINT} more in the JSON")
    cps = d.get("checkpoints") or []
    if cps:
        pts = [
            f"+{c['t_s']:.0f}s {c['tests_done']}t {'/'.join(_num(x) for x in c['tracked'])}"
            f" fz {_num(c.get('frozen', 0))} blk {_num(c['blocks'])}"
            + (f" rss {c['rss_bytes'] / 2**20:.0f}MB" if "rss_bytes" in c else "")
            for c in _spread(cps, 12)
        ]
        cost = sum(c["cost_s"] for c in cps)
        out.append(
            f"    heap (time, tests, tracked gen0/gen1/gen2, frozen, blocks, RSS), {len(cps)}"
            f" checkpoints costing {cost:.2f} s:"
        )
        out += _chunks(pts, 4, "      ")
    if d.get("censuses"):
        out += _census_lines(d["censuses"])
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
    blocks = {proc: _proc_block(proc, d) for proc, d in procs.items()}
    # The controller's block (no tests) is short and not cut; the processes that ran
    # tests (and lost workers) share the rest.
    sharing = [p for p, d in procs.items() if d.get("runs_tests", True) or d.get("missing")]
    fixed = sum(len(b) for p, b in blocks.items() if p not in sharing)
    budget = max(PROC_LINES_MIN, (REPORT_LINES - fixed - len(tail)) // max(1, len(sharing)))
    lines = []
    for proc, block in blocks.items():
        if proc in sharing and len(block) > budget:
            block = [
                *block[: budget - 1],
                f"    ... {len(block) - budget + 1} lines more in the JSON",
            ]
        lines += block
    return lines + tail


# ---------------------------------------------------------------- heap gate


def heap_samples(d: dict[str, Any]) -> list[dict[str, Any]]:
    """A process's heap readings right after full collections: the generation-2
    collections whose tracked count was read at most one test boundary later (`tracked +
    frozen` objects then), not counting those the plugin's own checkpoints triggered."""
    return [
        r
        for r in d.get("full_collections") or []
        if "tracked_next_boundary" in r
        and r.get("boundary_tests_later", 2) <= 1
        and r.get("phase") != "gcwatch"
    ]


def heap_after_full(r: dict[str, Any]) -> int:
    return int(r["tracked_next_boundary"]) + int(r.get("frozen_next_boundary", 0))


def heap_gate(procs: dict[str, dict[str, Any]], limit: int) -> dict[str, Any]:
    """The gate's verdict over every process that ran tests (or was lost): for each, the
    largest heap read right after a full collection, against `limit`. A process with no
    record or no reading is "not measured", which is not a pass."""
    out: dict[str, Any] = {"limit": limit, "processes": {}, "problems": []}
    for proc, d in procs.items():
        if not d.get("missing") and not d.get("runs_tests", True):
            continue  # the xdist controller runs no tests
        if d.get("missing"):
            why = f"not measured: no record from this worker ({d.get('error')})"
            out["processes"][proc] = {"status": "not measured", "why": why}
            out["problems"].append(f"{proc}: {why}")
            continue
        samples = heap_samples(d)
        if not samples:
            why = "not measured: no full collection was followed by a heap reading"
            out["processes"][proc] = {"status": "not measured", "why": why}
            out["problems"].append(f"{proc}: {why}")
            continue
        r = max(samples, key=heap_after_full)
        peak = heap_after_full(r)
        entry: dict[str, Any] = {
            "status": "over" if peak > limit else "ok",
            "objects": peak,
            "tracked": r["tracked_next_boundary"],
            "frozen": r.get("frozen_next_boundary", 0),
            "samples": len(samples),
            "at": {k: r.get(k) for k in ("t_s", "test", "phase", "tests_done", "wall_s")},
        }
        if peak > limit:
            _, first, grew = _grew(d["censuses"]) if d.get("censuses") else ({}, {}, [])
            entry["grew"] = grew
            entry["grew_from"] = {k: first.get(k) for k in ("why", "t_s", "tests_done")}
            entry["growth_top"] = (d.get("growth_top") or [])[:5]
            out["problems"].append(f"{proc}: {_num(peak)} objects, over the limit {limit}")
        out["processes"][proc] = entry
    if not out["processes"]:
        out["problems"].append("not measured: no process that ran tests sent a record")
    out["passed"] = not out["problems"]
    return out


def gate_lines(g: dict[str, Any]) -> list[str]:
    """The heap gate's block in the terminal summary."""
    lines = [
        f"  {HEAP_LIMIT_ENV}={g['limit']}: per process, the largest count of tracked plus"
        " frozen objects read at the first test boundary after a full collection"
    ]
    for proc, e in g["processes"].items():
        if e["status"] == "not measured":
            lines.append(f"  {proc}: {e['why']}")
            continue
        at = e["at"]
        lines.append(
            f"  {proc}: {e['objects']} objects ({e['tracked']} tracked + {e['frozen']} frozen),"
            f" {'OVER' if e['status'] == 'over' else 'within'} the limit {g['limit']}; after"
            f" the full collection at +{at['t_s']:.0f}s in {at['test'] or '-'} [{at['phase']}]"
            f" ({e['samples']} readings)"
        )
        if e["status"] == "over":
            src = e.get("grew_from") or {}
            if e.get("grew"):
                lines.append(
                    f"    types that grew since +{src.get('t_s', 0):.0f}s ({src.get('why')}),"
                    " by census:"
                )
                lines += _chunks(e["grew"], 4, "      ")
            if e.get("growth_top"):
                lines.append("    tests with the largest allocated-block growth:")
                lines += [f"      +{_num(t['blocks'])} {t['test']}" for t in e["growth_top"]]
    for problem in g["problems"]:
        if not problem.startswith(tuple(f"{p}: " for p in g["processes"])):
            lines.append(f"  {problem}")
    if not g["passed"]:
        lines.append(
            "  The run fails for this: an exit status of 0 becomes 1 (a run that failed"
            " already keeps its own status)."
        )
    return lines


def heap_limit_from_env() -> int | None:
    raw = os.environ.get(HEAP_LIMIT_ENV, "").strip()
    if not raw:
        return None
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit <= 0:
        raise pytest.UsageError(f"{HEAP_LIMIT_ENV} must be a positive integer, not {raw!r}")
    return limit


# ---------------------------------------------------------------- plugin entry


def pytest_configure(config: pytest.Config) -> None:
    workerinput = getattr(config, "workerinput", None)
    proc = str(workerinput["workerid"]) if workerinput else "main"
    path = os.environ.get(JSON_ENV)
    heavy = os.environ.get(REPORT_ENV, "") not in ("", "0")
    limit = heap_limit_from_env()
    if limit is not None and not heavy:
        raise pytest.UsageError(
            f"{HEAP_LIMIT_ENV} is set but {REPORT_ENV}=1 is not: the heap gate needs the"
            " report's heap readings, and without them it would pass unmeasured"
        )
    watch = Watch(
        config,
        proc,
        heavy=heavy,
        json_path=str(Path(path).resolve()) if path else None,
        heap_limit=limit,
    )
    config.pluginmanager.register(watch, PLUGIN_NAME)
    gc.callbacks.append(watch.on_gc)


def pytest_unconfigure(config: pytest.Config) -> None:
    watch = config.pluginmanager.get_plugin(PLUGIN_NAME)
    if isinstance(watch, Watch):
        if watch.on_gc in gc.callbacks:
            gc.callbacks.remove(watch.on_gc)
        config.pluginmanager.unregister(watch, PLUGIN_NAME)
