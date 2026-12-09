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
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import gc
import logging
import math
import time
from collections.abc import Callable, Sequence
from typing import Any

TICK_S = 0.1
WINDOW_S = 10.0

log = logging.getLogger("loom_gateway.loop_lag")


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


class GcTimer:
    """Garbage collections between `take()` calls (`gc.callbacks`): count per generation,
    total and longest pause. The callbacks run in the thread that collects."""

    def __init__(self, clock: Callable[[], float] = time.perf_counter) -> None:
        self.clock = clock
        self._start: float | None = None
        self.counts = [0, 0, 0]
        self.total_s = 0.0
        self.max_s = 0.0

    def __call__(self, phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            self._start = self.clock()
        elif phase == "stop" and self._start is not None:
            took = self.clock() - self._start
            self._start = None
            gen = int(info.get("generation", 0))
            if 0 <= gen < 3:
                self.counts[gen] += 1
            self.total_s += took
            self.max_s = max(self.max_s, took)

    def take(self) -> dict[str, Any]:
        out = {
            "gc_collections": list(self.counts),
            "gc_ms": round(self.total_s * 1000, 3),
            "gc_max_ms": round(self.max_s * 1000, 3),
        }
        self.counts = [0, 0, 0]
        self.total_s = 0.0
        self.max_s = 0.0
        return out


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
                fields = window_fields(lags, worst_at, now - start, cpu - cpu0)
                fields.update(self.gc.take())
                log.info("event loop lag", extra={"fields": fields})
                if self.on_window is not None:
                    self.on_window(fields)
                lags = []
                worst, worst_at = -1.0, None
                start, cpu0 = now, cpu


__all__ = ["TICK_S", "WINDOW_S", "GcTimer", "LoopLag", "percentile", "window_fields"]
