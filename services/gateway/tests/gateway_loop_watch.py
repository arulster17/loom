"""What kept a test's shared event loop from running (issue #74).

The gateway tests run the gateway (uvicorn in-process), the fake engine and the test's
own clients on one event loop. redis-py times the gateway's Redis connect (1 s) and reads
(2 s) with asyncio timers, so a loop that runs nothing for a second fails a connect
whose server answered at once. `LoopWatch` records, per named window (a wave of
requests), what could have done that:

- loop lag: how late a 10 ms sleep woke, with the loop thread's CPU time over the same
  interval (`time.thread_time`). CPU close to the lag: the loop was busy running code;
  CPU far below it: the thread was not running (CPU starvation, or the GIL held by
  another thread).
- slow callbacks: each loop callback that ran 20 ms or longer, named by its task's
  coroutine and where that coroutine is suspended now (`asyncio.events.Handle._run` is
  wrapped while the watch is open, and restored after).
- garbage collections (`gc.callbacks`): count, total and the longest pauses.
- the default executor's queue (getaddrinfo runs there: redis-py's connect to
  `localhost` waits for it), its largest backlog at a tick.

It only records. A test prints `report()` with a failed assert and never asserts on the
numbers: a bound on loop lag would be a new flake.
"""

from __future__ import annotations

import asyncio
import gc
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

TICK_S = 0.01
SLOW_CALLBACK_S = 0.02
KEEP = 5  # the largest entries kept per list and window


@dataclass(frozen=True)
class Lag:
    start_s: float  # when the tick began, seconds from the window's start (< 0: before it)
    at_s: float  # when the late tick ended, seconds from the window's start
    lag_s: float  # how much later than asked it woke
    cpu_s: float  # the loop thread's CPU time over the tick


@dataclass(frozen=True)
class Slow:
    at_s: float  # when the callback started, seconds from the window's start
    took_s: float
    what: str


@dataclass(frozen=True)
class GcPause:
    at_s: float
    took_s: float
    generation: int


def _top(items: list[Any], item: Any, key: Callable[[Any], float]) -> None:
    items.append(item)
    items.sort(key=key, reverse=True)
    del items[KEEP:]


@dataclass
class Window:
    name: str
    t0: float = field(default_factory=time.perf_counter)
    wall0: float = field(default_factory=time.time)  # for log records' `created`
    end_s: float | None = None
    lags: list[Lag] = field(default_factory=list)
    slow: list[Slow] = field(default_factory=list)
    gc_pauses: list[GcPause] = field(default_factory=list)
    gc_count: int = 0
    gc_total_s: float = 0.0
    executor_backlog: int | None = None

    def contains(self, wall: float) -> bool:
        return wall >= self.wall0 and (self.end_s is None or wall <= self.wall0 + self.end_s)

    def describe(self) -> str:
        span = "open" if self.end_s is None else f"{self.end_s:.2f} s"
        lags = ", ".join(
            f"{x.start_s:+.2f}..{x.at_s:+.2f}s late {x.lag_s:.3f} s"
            f" (loop-thread CPU {x.cpu_s:.3f} s)"
            for x in self.lags
        )
        slow = "; ".join(f"{x.at_s:+.2f}s {x.took_s:.3f} s {x.what}" for x in self.slow)
        pauses = ", ".join(
            f"{x.at_s:+.2f}s {x.took_s:.3f} s gen {x.generation}" for x in self.gc_pauses
        )
        return (
            f"{self.name} ({span}):\n"
            f"  largest loop lags: {lags or 'none'}\n"
            f"  callbacks >= {SLOW_CALLBACK_S} s: {slow or 'none'}\n"
            f"  GC: {self.gc_count} collections, {self.gc_total_s:.3f} s in all;"
            f" longest: {pauses or 'none'}\n"
            f"  default executor backlog, largest seen: {self.executor_backlog}"
        )


def _innermost(obj: Any) -> FrameType | None:
    """The innermost frame of an await chain (coroutines, generators, async gens)."""
    frame = None
    for _ in range(100):
        f = (
            getattr(obj, "cr_frame", None)
            or getattr(obj, "gi_frame", None)
            or getattr(obj, "ag_frame", None)
        )
        if f is None:
            break
        frame = f
        obj = (
            getattr(obj, "cr_await", None)
            or getattr(obj, "gi_yieldfrom", None)
            or getattr(obj, "ag_await", None)
        )
        if obj is None:
            break
    return frame


def describe_callback(handle: asyncio.Handle) -> str:
    cb = getattr(handle, "_callback", None)
    task = getattr(cb, "__self__", None)
    if isinstance(task, asyncio.Task):
        coro = task.get_coro()
        name = getattr(coro, "__qualname__", repr(coro))
        frame = _innermost(coro)
        if frame is None:
            return f"task {name} (finished)"
        where = f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno} {frame.f_code.co_name}"
        return f"task {name} (now at {where})"
    return getattr(cb, "__qualname__", None) or repr(cb)


class LoopWatch:
    """`async with LoopWatch() as watch:` then `watch.window(name)` before each part to
    tell apart; `watch.report()` for the assert message."""

    def __init__(self) -> None:
        self.windows: list[Window] = []
        self._monitor: asyncio.Task[None] | None = None
        self._orig_run: Callable[[asyncio.Handle], None] | None = None
        self._gc_start: float | None = None

    @property
    def current(self) -> Window | None:
        return self.windows[-1] if self.windows else None

    def window(self, name: str) -> Window:
        if self.current is not None and self.current.end_s is None:
            self.current.end_s = time.perf_counter() - self.current.t0
        w = Window(name)
        self.windows.append(w)
        return w

    def window_at(self, wall: float) -> Window | None:
        """The window a log record's `created` time falls in."""
        for w in self.windows:
            if w.contains(wall):
                return w
        return None

    def report(self) -> str:
        return "\n".join(w.describe() for w in self.windows)

    # ------------------------------------------------------------ hooks

    async def __aenter__(self) -> LoopWatch:
        orig = asyncio.events.Handle._run
        self._orig_run = orig
        watch = self

        def _run(handle: asyncio.Handle) -> None:
            t = time.perf_counter()
            try:
                orig(handle)
            finally:
                took = time.perf_counter() - t
                w = watch.current
                if took >= SLOW_CALLBACK_S and w is not None and w.end_s is None:
                    try:
                        what = describe_callback(handle)
                    except Exception as e:  # a diagnostic never breaks the loop
                        what = f"? ({type(e).__name__})"
                    _top(w.slow, Slow(t - w.t0, took, what), lambda x: x.took_s)

        setattr(asyncio.events.Handle, "_run", _run)  # noqa: B010
        gc.callbacks.append(self._on_gc)
        self._monitor = asyncio.create_task(self._watch())
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if self.current is not None and self.current.end_s is None:
                self.current.end_s = time.perf_counter() - self.current.t0
            if self._monitor is not None:
                self._monitor.cancel()
                await asyncio.gather(self._monitor, return_exceptions=True)
        finally:
            if self._orig_run is not None:
                setattr(asyncio.events.Handle, "_run", self._orig_run)  # noqa: B010
            if self._on_gc in gc.callbacks:
                gc.callbacks.remove(self._on_gc)

    def _on_gc(self, phase: str, info: dict[str, Any]) -> None:
        now = time.perf_counter()
        if phase == "start":
            self._gc_start = now
            return
        start, self._gc_start = self._gc_start, None
        w = self.current
        if start is None or w is None or w.end_s is not None:
            return
        took = now - start
        w.gc_count += 1
        w.gc_total_s += took
        _top(w.gc_pauses, GcPause(start - w.t0, took, int(info["generation"])), lambda x: x.took_s)

    async def _watch(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            t, cpu = time.perf_counter(), time.thread_time()
            await asyncio.sleep(TICK_S)
            now = time.perf_counter()
            w = self.current
            if w is None or w.end_s is not None:
                continue
            lag = Lag(t - w.t0, now - w.t0, now - t - TICK_S, time.thread_time() - cpu)
            _top(w.lags, lag, lambda x: x.lag_s)
            queue = getattr(getattr(loop, "_default_executor", None), "_work_queue", None)
            if queue is not None:
                w.executor_backlog = max(w.executor_backlog or 0, queue.qsize())
