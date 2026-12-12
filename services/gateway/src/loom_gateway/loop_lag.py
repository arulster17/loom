"""The gateway's own event-loop lag, logged (M4 decision D2, 2026-12-09: the next 8B
session shows where gateway time goes; measurement only, no gate reads it).

A task sleeps `TICK_S` (100 ms) at a time and records how much later than asked each
sleep ended: the time the loop could not run it because something else held it (a
callback running long, a garbage collection, the process not scheduled). Every `WINDOW_S`
(10 s) it logs one line, `event loop lag`, with the window's tick count and the lag's
p50, p95 and max in ms, when the worst tick ended, the process's CPU time over the window
(`cpu_pct`, 100 = one core: high CPU with high lag is the gateway's own work, low CPU
with high lag is the host not running it) and the window's garbage collections
(`gc.callbacks`: count per generation, total and longest pause in ms).

Cost. Measured on the PR's machine (an x86 laptop, Windows, CPython 3.12; not on the box):
the monitor's bookkeeping plus one trip through the loop is 2.2 µs a tick (2.2 million
ticks of `sleep(0)` in 4.94 s of CPU). A timer sleep adds a timer-heap push and pop and,
when the loop has nothing else to do, one `select` call; Windows' 15.6 ms timer and CPU
clock could not resolve that part, so it is not measured. Estimated, not measured: under
20 µs a tick, so 10 ticks a second stay under 0.02% of one core, plus one log line every
10 s. The garbage-collection hook (`GcTimer` in `gc.callbacks`) runs twice per
collection, generation 0 included: measured on the same machine, 0.69 µs per collection
(200,000 `gc.collect(0)` calls, median of 7 runs: 0.068 µs without the hook, 0.760 µs
with it). How many collections the gateway runs a second under C10's load is not known;
each line's `gc_collections` gives it, so the hook's cost in a window is that count times
about 0.7 µs (at 1,000 collections a second, 0.07% of one core). Neither part was
measured on the box. It is always on: a switch would be one more setting in
docs/phase1-contracts.md §2.

Every generation-2 collection (B1, the owner's decision of 2026-12-12: measure the
gateway's generation-2 pauses before any fix is named) also gets one `gc gen2` line of its
own (`Gen2Log`), logged by this task at the end of the window it fell in, before that
window's `event loop lag` line: `gc_seq` (1, 2, ... per process; a gap is a counted drop),
`gc_start` (wall clock, `time.time()`, UTC to the µs: the clock of every line's `ts`),
`gc_wall_ms` (monotonic), `gc_thread_cpu_ms` (the collecting thread's CPU time over it:
about equal to `gc_wall_ms` reads collection work, far below it reads the thread off the
CPU), `gc_process_cpu_ms`, `gc_thread_vcsw` and `gc_thread_ivcsw` (that thread's voluntary
and involuntary context switches over it; Linux `RUSAGE_THREAD`, null elsewhere),
`gc_main_thread`, `gc_count_start` (`gc.get_count()` at the start) and the collector's
`gc_collected` and `gc_uncollectable`. At most `GEN2_MAX_RECORDS` per window are held;
the rest are counted in the window line's `gc_gen2_dropped`. On CPython 3.12 (the
gateway image, `python:3.12-slim`) generation 2 is the oldest generation: a generation-2
collection is a full collection of every object not frozen. Cost, measured on this
change's machine (an x86 PC, Windows, CPython 3.12.15) on the hook and recorder of commit
1cea627, against the hook of 6277006 (two runs; each figure the median of 7; callback
pairs called directly, 100,000 a run, no real collection): 1.29 and 1.32 µs more per
generation-2 collection (1.642 and 1.688 µs against 0.352 and 0.365 µs); 0.030 and 0.012 µs
more per generation-0 or -1 collection; 200,000 `gc.collect(0)` a run, 0.020 and 0.106 µs
more a call (0.772 against 0.752 µs, 0.915 against 0.809 µs: the two runs differ more than
the hook adds); building and formatting one `gc gen2` line, outside the collection, 7.1 and
7.7 µs. Windows has no `RUSAGE_THREAD`, so the two `getrusage` calls are not in that
figure; not measured on Linux or on the box. Against pauses of 41 to 56 ms it is about
0.003%.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import gc
import logging
import math
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

TICK_S = 0.1
WINDOW_S = 10.0
# Generation-2 records held between two emissions (one window). Who needs the bound: the
# gateway's memory, so a process that collects without end cannot grow the buffer. From:
# the gateway's 10 s lines of 2026-12-12 hold 4 generation-2 collections in about 30
# minutes of the 8B session, so 1,000 per 10 s is far above any measured rate; over it,
# each further collection is counted in `gc_gen2_dropped`, never dropped silently.
GEN2_MAX_RECORDS = 1000

log = logging.getLogger("loom_gateway.loop_lag")

if sys.platform == "linux":
    import resource

    def thread_switches() -> tuple[int, int] | None:
        """The calling thread's voluntary and involuntary context switches so far
        (`getrusage(RUSAGE_THREAD)`, Linux only)."""
        r = resource.getrusage(resource.RUSAGE_THREAD)
        return r.ru_nvcsw, r.ru_nivcsw

else:

    def thread_switches() -> tuple[int, int] | None:
        """No `RUSAGE_THREAD` off Linux: the switch fields are then null."""
        return None


def percentile(values: Sequence[float], q: float) -> float:
    """The `q` quantile (0-1) with linear interpolation between sorted values (numpy's
    default); `values` not empty."""
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


# seq, wall start, wall s, thread CPU s, process CPU s, switches, main thread, counts,
# collected, uncollectable.
Gen2Record = tuple[
    int, float, float, float, float, tuple[int, int] | None, bool, tuple[int, ...], Any, Any
]


def gen2_fields(r: Gen2Record) -> dict[str, Any]:
    """One `gc gen2` line's fields from a stored record (times in ms, to the µs)."""
    seq, wall, took, thread_cpu, process_cpu, switches, main, counts, collected, uncoll = r
    return {
        "gc_seq": seq,
        "gc_start": dt.datetime.fromtimestamp(wall, dt.UTC).isoformat(timespec="microseconds"),
        "gc_wall_ms": round(took * 1000, 3),
        "gc_thread_cpu_ms": round(thread_cpu * 1000, 3),
        "gc_process_cpu_ms": round(process_cpu * 1000, 3),
        "gc_thread_vcsw": None if switches is None else switches[0],
        "gc_thread_ivcsw": None if switches is None else switches[1],
        "gc_main_thread": main,
        "gc_count_start": list(counts),
        "gc_collected": collected,
        "gc_uncollectable": uncoll,
    }


class Gen2Log:
    """Every generation-2 collection, one record each (B1, 2026-12-12). `GcTimer` calls
    `start()` and `stop(info)` from the collecting thread for generation 2 only; `take()`
    returns the records since the last call as line fields, and the drops since then.

    At the start: `gc.get_count()`, the thread's context switches, the process's and the
    thread's CPU time, the wall clock (`time.time()`, the clock of each log line's `ts`),
    then the monotonic clock last; at the stop the monotonic clock first. So the wall time
    holds the collection and almost none of the recorder's own reads. Nothing here walks
    the heap: `gc.get_freeze_count()` walks the frozen list on 3.12, so it is not read (the
    gateway never calls `gc.freeze()`)."""

    def __init__(
        self,
        *,
        wall: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.perf_counter,
        thread_cpu: Callable[[], float] = time.thread_time,
        process_cpu: Callable[[], float] = time.process_time,
        switches: Callable[[], tuple[int, int] | None] = thread_switches,
        counts: Callable[[], tuple[int, ...]] = gc.get_count,
        max_records: int = GEN2_MAX_RECORDS,
    ) -> None:
        self.wall = wall
        self.clock = clock
        self.thread_cpu = thread_cpu
        self.process_cpu = process_cpu
        self.switches = switches
        self.counts = counts
        self.max_records = max_records
        self._main = threading.main_thread().ident
        self._start: tuple[Any, ...] | None = None
        self.records: list[Gen2Record] = []
        self.seq = 0  # generation-2 collections seen, the dropped ones included
        self.dropped = 0  # all drops so far; `take()` reports the new ones
        self._dropped_taken = 0

    def start(self) -> None:
        counts = self.counts()
        sw = self.switches()
        p0 = self.process_cpu()
        t0 = self.thread_cpu()
        wall = self.wall()
        self._start = (counts, sw, p0, t0, wall, self.clock())

    def stop(self, info: dict[str, Any]) -> None:
        end = self.clock()
        if self._start is None:
            return
        t1 = self.thread_cpu()
        p1 = self.process_cpu()
        sw1 = self.switches()
        counts, sw0, p0, t0, wall, c0 = self._start
        self._start = None
        self.seq += 1
        if len(self.records) >= self.max_records:
            self.dropped += 1
            return
        switches = None if sw0 is None or sw1 is None else (sw1[0] - sw0[0], sw1[1] - sw0[1])
        self.records.append(
            (
                self.seq,
                wall,
                end - c0,
                t1 - t0,
                p1 - p0,
                switches,
                threading.get_ident() == self._main,
                counts,
                info.get("collected"),
                info.get("uncollectable"),
            )
        )

    def take_records(self) -> tuple[list[Gen2Record], int]:
        """The records since the last take, unformatted, and the drops since then."""
        # The swap holds the old list: a collection during it appends to that list, kept.
        records, self.records = self.records, []
        dropped = self.dropped - self._dropped_taken
        self._dropped_taken += dropped
        return records, dropped

    def take(self) -> tuple[list[dict[str, Any]], int]:
        records, dropped = self.take_records()
        return [gen2_fields(r) for r in records], dropped


class GcTimer:
    """Garbage collections between `take()` calls (`gc.callbacks`): count per generation,
    total and longest pause; and every generation-2 collection to `gen2` (`Gen2Log`). The
    callbacks run in the thread that collects."""

    def __init__(
        self, clock: Callable[[], float] = time.perf_counter, gen2: Gen2Log | None = None
    ) -> None:
        self.clock = clock
        self.gen2 = Gen2Log() if gen2 is None else gen2
        self._start: float | None = None
        self.counts = [0, 0, 0]
        self.total_s = 0.0
        self.max_s = 0.0

    def __call__(self, phase: str, info: dict[str, Any]) -> None:
        # The recorder's reads stay outside this timer's span, and `finally` keeps the
        # counts and pauses below whatever the recorder raises (CPython reports it).
        if phase == "start":
            try:
                if info.get("generation") == 2:
                    self.gen2.start()
            finally:
                self._start = self.clock()
        elif phase == "stop" and self._start is not None:
            took = self.clock() - self._start
            self._start = None
            gen = int(info.get("generation", 0))
            try:
                if gen == 2:
                    self.gen2.stop(info)
            finally:
                if 0 <= gen < 3:
                    self.counts[gen] += 1
                self.total_s += took
                self.max_s = max(self.max_s, took)

    def take(self) -> dict[str, Any]:
        counts, self.counts = self.counts, [0, 0, 0]
        total_s, self.total_s = self.total_s, 0.0
        max_s, self.max_s = self.max_s, 0.0
        return {
            "gc_collections": counts,
            "gc_ms": round(total_s * 1000, 3),
            "gc_max_ms": round(max_s * 1000, 3),
        }


def window_fields(
    lags_s: Sequence[float],
    worst_at: float | None,
    window_s: float,
    cpu_s: float,
) -> dict[str, Any]:
    """One window's line: ticks, lag p50/p95/max (ms), when the worst tick ended (UTC),
    the window's length and the process's CPU over it (`cpu_pct`, 100 = one core)."""
    out: dict[str, Any] = {"window_s": round(window_s, 3), "ticks": len(lags_s)}
    if lags_s:
        out.update(
            lag_p50_ms=round(percentile(lags_s, 0.50) * 1000, 3),
            lag_p95_ms=round(percentile(lags_s, 0.95) * 1000, 3),
            lag_max_ms=round(max(lags_s) * 1000, 3),
        )
    if worst_at is not None:
        out["lag_max_at"] = dt.datetime.fromtimestamp(worst_at, dt.UTC).isoformat(
            timespec="milliseconds"
        )
    out["cpu_pct"] = round(100 * cpu_s / window_s, 2) if window_s > 0 else None
    return out


class LoopLag:
    """The monitor (module docstring). `start()` in the running loop, `stop()` to end it;
    `on_window` (tests) receives each line's fields after it is logged."""

    def __init__(
        self,
        tick_s: float = TICK_S,
        window_s: float = WINDOW_S,
        on_window: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.tick_s = tick_s
        self.window_s = window_s
        self.on_window = on_window
        self.gc = GcTimer()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        gc.callbacks.append(self.gc)
        self._task = asyncio.create_task(self._run(), name="loop-lag")

    async def stop(self) -> None:
        with contextlib.suppress(ValueError):
            gc.callbacks.remove(self.gc)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        # The last window's generation-2 records and drops, not lost at shutdown.
        records, dropped = self.gc.gen2.take_records()
        self._emit_gen2(records)
        if dropped:
            log.info("gc gen2 dropped", extra={"fields": {"gc_gen2_dropped": dropped}})

    def _take_window(self) -> tuple[list[Gen2Record], int, dict[str, Any]]:
        """The window's generation-2 records and drops and its collection counts, taken
        together with automatic collection held off, so a collection at the boundary is
        counted and recorded in the same window. `gc.disable()` is process-wide: for that
        span it also defers a collection another thread would start. The span (two swaps
        and a small dict) was not measured."""
        enabled = gc.isenabled()
        gc.disable()
        try:
            records, dropped = self.gc.gen2.take_records()
            counts = self.gc.take()
        finally:
            if enabled:
                gc.enable()
        return records, dropped, counts

    @staticmethod
    def _emit_gen2(records: list[Gen2Record]) -> None:
        """Log one `gc gen2` line per record. Emitted here, every window, not in the gc
        callback: logging there would format and write inside the collection and lengthen
        the pause it measures."""
        for r in records:
            log.info("gc gen2", extra={"fields": gen2_fields(r)})

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        lags: list[float] = []
        worst, worst_at = -1.0, None
        start, cpu0 = loop.time(), time.process_time()
        while True:
            t0 = loop.time()
            await asyncio.sleep(self.tick_s)
            now = loop.time()
            lag = max(0.0, now - t0 - self.tick_s)
            lags.append(lag)
            if lag > worst:
                worst, worst_at = lag, time.time()
            if now - start >= self.window_s:
                cpu = time.process_time()
                records, dropped, counts = self._take_window()
                fields = window_fields(lags, worst_at, now - start, cpu - cpu0)
                fields.update(counts)
                fields["gc_gen2_dropped"] = dropped
                self._emit_gen2(records)
                log.info("event loop lag", extra={"fields": fields})
                if self.on_window is not None:
                    self.on_window(fields)
                lags = []
                worst, worst_at = -1.0, None
                start, cpu0 = now, cpu


__all__ = [
    "GEN2_MAX_RECORDS",
    "TICK_S",
    "WINDOW_S",
    "GcTimer",
    "Gen2Log",
    "LoopLag",
    "gen2_fields",
    "percentile",
    "thread_switches",
    "window_fields",
]
