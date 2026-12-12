"""The gateway's record of every generation-2 garbage collection (`loom_gateway.loop_lag`,
`Gen2Log`; B1, the owner's decision of 2026-12-12: measure the gateway's generation-2
pauses in the free box rehearsal before any fix is named). Measurement only.

- One start/stop pair of generation 2 gives one record with every field: the wall-clock
  start, the wall time (monotonic clock), the collecting thread's and the process's CPU
  time, the thread's context-switch deltas, the counts at the start and the collector's
  own counts.
- Generations 0 and 1 give no record; a stop without its start is ignored.
- The buffer is bounded per window: what does not fit is counted, never dropped silently,
  and the sequence number still advances, so a gap in it is a counted drop.
- Without `RUSAGE_THREAD` (Windows) the context-switch fields are null and the rest stay.
- On a real loop: a collection gives one `gc gen2` line before its window's `event loop
  lag` line, which counts the window's drops; `stop()` emits what is still buffered.
- A nonzero drop count reaches the lines: the window line's `gc_gen2_dropped`, or the
  `gc gen2 dropped` line that `stop()` writes.
- A recorder that raises leaves the window's collection counts and pauses whole.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import gc
import json
import logging
import sys
import threading
import time
from typing import Any

import pytest

from loom_gateway.logs import JsonFormatter
from loom_gateway.loop_lag import (
    GEN2_MAX_RECORDS,
    GcTimer,
    Gen2Log,
    LoopLag,
    gen2_fields,
    thread_switches,
)

WAIT_S = 30.0  # a safety net for a broken monitor; the tests wait on events
GEN2_KEYS = (
    "gc_seq",
    "gc_start",
    "gc_wall_ms",
    "gc_thread_cpu_ms",
    "gc_process_cpu_ms",
    "gc_thread_vcsw",
    "gc_thread_ivcsw",
    "gc_main_thread",
    "gc_count_start",
    "gc_collected",
    "gc_uncollectable",
)


class Clocks:
    """Hand-driven clocks for a `Gen2Log`."""

    def __init__(self, switches: bool = True) -> None:
        self.wall = 1_796_000_000.123456
        self.mono = 50.0
        self.thread = 3.0
        self.process = 7.0
        self.sw: tuple[int, int] | None = (10, 2) if switches else None
        self.counts = (412, 3, 9)

    def log(self, **kw: Any) -> Gen2Log:
        return Gen2Log(
            wall=lambda: self.wall,
            clock=lambda: self.mono,
            thread_cpu=lambda: self.thread,
            process_cpu=lambda: self.process,
            switches=lambda: self.sw,
            counts=lambda: self.counts,
            **kw,
        )

    def collect(self, took_s: float, cpu_s: float, vol: int = 0, invol: int = 0) -> None:
        self.wall += took_s
        self.mono += took_s
        self.thread += cpu_s
        self.process += cpu_s + 0.001
        if self.sw is not None:
            self.sw = (self.sw[0] + vol, self.sw[1] + invol)


def test_a_generation_2_pair_gives_one_record_with_every_field() -> None:
    c = Clocks()
    g = c.log()
    g.start()
    c.collect(0.048, 0.002, vol=1, invol=4)  # the thread was mostly off the CPU
    g.stop({"generation": 2, "collected": 17, "uncollectable": 0})
    records, dropped = g.take()
    assert dropped == 0 and len(records) == 1
    r = records[0]
    assert tuple(r) == GEN2_KEYS
    assert r["gc_seq"] == 1
    assert r["gc_start"] == "2026-11-30T00:53:20.123456+00:00"
    assert r["gc_wall_ms"] == pytest.approx(48.0)
    assert r["gc_thread_cpu_ms"] == pytest.approx(2.0)
    assert r["gc_process_cpu_ms"] == pytest.approx(3.0)
    assert (r["gc_thread_vcsw"], r["gc_thread_ivcsw"]) == (1, 4)
    assert r["gc_main_thread"] is True  # this test runs on the main thread
    assert r["gc_count_start"] == [412, 3, 9]
    assert (r["gc_collected"], r["gc_uncollectable"]) == (17, 0)
    assert g.take() == ([], 0)


def test_the_start_is_on_the_clock_of_the_log_lines_ts() -> None:
    """`gc_start` is `time.time()` (the clock `logging` stamps a record's `created` with,
    which the JSON formatter prints as `ts`), to the microsecond."""
    before = time.time()
    g = Gen2Log()
    g.start()
    g.stop({"generation": 2, "collected": 0, "uncollectable": 0})
    after = time.time()
    (r,), _ = g.take()
    at = dt.datetime.fromisoformat(r["gc_start"]).timestamp()
    assert before - 1e-6 <= at <= after + 1e-6
    assert r["gc_start"].endswith("+00:00") and len(r["gc_start"].split(".")[1]) == 12


def test_generations_0_and_1_give_no_record_and_counts_stay_as_before() -> None:
    now = [100.0]
    c = Clocks()
    t = GcTimer(clock=lambda: now[0], gen2=c.log())
    for gen in (0, 1, 0, 2, 1):
        t("start", {"generation": gen})
        now[0] += 0.001
        c.collect(0.001, 0.001)
        t("stop", {"generation": gen, "collected": 0, "uncollectable": 0})
    records, dropped = t.gen2.take()
    assert len(records) == 1 and dropped == 0 and records[0]["gc_seq"] == 1
    assert t.take()["gc_collections"] == [2, 2, 1]


def test_a_stop_without_its_start_is_ignored() -> None:
    c = Clocks()
    g = c.log()
    g.stop({"generation": 2, "collected": 1, "uncollectable": 0})
    assert g.take() == ([], 0)
    t = GcTimer(gen2=c.log())
    t("stop", {"generation": 2, "collected": 1, "uncollectable": 0})
    assert t.gen2.take() == ([], 0)
    assert t.take()["gc_collections"] == [0, 0, 0]


def test_the_buffer_bound_counts_every_drop_and_the_sequence_shows_the_gap() -> None:
    c = Clocks()
    g = c.log(max_records=2)
    for _ in range(5):
        g.start()
        c.collect(0.01, 0.01)
        g.stop({"generation": 2, "collected": 0, "uncollectable": 0})
    records, dropped = g.take()
    assert [r["gc_seq"] for r in records] == [1, 2] and dropped == 3
    g.start()
    c.collect(0.01, 0.01)
    g.stop({"generation": 2, "collected": 0, "uncollectable": 0})
    records, dropped = g.take()
    assert [r["gc_seq"] for r in records] == [6] and dropped == 0  # drops counted once
    assert GEN2_MAX_RECORDS == 1000


def test_without_thread_rusage_the_switch_fields_are_null_and_the_rest_stay() -> None:
    c = Clocks(switches=False)
    g = c.log()
    g.start()
    c.collect(0.02, 0.019)
    g.stop({"generation": 2, "collected": 3, "uncollectable": 1})
    (r,), _ = g.take()
    assert r["gc_thread_vcsw"] is None and r["gc_thread_ivcsw"] is None
    assert r["gc_wall_ms"] == pytest.approx(20.0)
    assert r["gc_thread_cpu_ms"] == pytest.approx(19.0)
    assert (r["gc_collected"], r["gc_uncollectable"]) == (3, 1)


def test_thread_switches_reads_rusage_thread_on_linux_only() -> None:
    got = thread_switches()
    if sys.platform == "linux":
        assert got is not None and all(isinstance(n, int) and n >= 0 for n in got)
    else:
        assert got is None


def test_a_collection_on_another_thread_is_marked_so() -> None:
    c = Clocks()
    g = c.log()

    def collect() -> None:
        g.start()
        c.collect(0.001, 0.001)
        g.stop({"generation": 2, "collected": 0, "uncollectable": 0})

    th = threading.Thread(target=collect)
    th.start()
    th.join(WAIT_S)
    (r,), _ = g.take()
    assert r["gc_main_thread"] is False


def test_gen2_fields_rounds_to_the_microsecond() -> None:
    r = gen2_fields((4, 1_796_000_000.5, 0.0481234567, 0.0012345678, 0.00234567, (1, 2), True,
                     (1, 2, 3), 5, 0))  # fmt: skip
    assert r["gc_wall_ms"] == 48.123 and r["gc_thread_cpu_ms"] == 1.235
    assert r["gc_process_cpu_ms"] == 2.346 and r["gc_start"].endswith(".500000+00:00")


def _lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    fmt = JsonFormatter()
    return [json.loads(fmt.format(r)) for r in caplog.records if r.name == "loom_gateway.loop_lag"]


async def test_a_real_collection_gives_one_line_before_its_window_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="loom_gateway.loop_lag")
    seen = asyncio.Event()

    def on_window(fields: dict[str, Any]) -> None:
        if fields["gc_collections"][2]:
            seen.set()

    monitor = LoopLag(tick_s=0.01, window_s=0.3, on_window=on_window)
    monitor.start()
    try:
        await asyncio.sleep(0)
        t0 = time.time()
        gc.collect()  # a generation-2 collection: the stimulus
        await asyncio.wait_for(seen.wait(), WAIT_S)
    finally:
        await monitor.stop()
    lines = _lines(caplog)
    # The first line at or after t0: a spontaneous collection before it is not the stimulus.
    gen2 = [
        i
        for i, d in enumerate(lines)
        if d["msg"] == "gc gen2"
        and dt.datetime.fromisoformat(d["gc_start"]).timestamp() >= t0 - 1e-6
    ]
    assert gen2, "no gc gen2 line logged for the stimulus"
    first = lines[gen2[0]]
    for key in GEN2_KEYS:
        assert key in first, key
    assert first["gc_wall_ms"] >= 0 and first["gc_thread_cpu_ms"] >= 0
    assert isinstance(first["gc_collected"], int) and len(first["gc_count_start"]) == 3
    window = next(d for d in lines[gen2[0] :] if d["msg"] == "event loop lag")
    assert window["gc_gen2_dropped"] == 0 and window["gc_collections"][2] >= 1


async def test_stop_emits_what_is_still_buffered(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="loom_gateway.loop_lag")
    monitor = LoopLag(tick_s=0.01, window_s=600.0)
    monitor.start()
    try:
        await asyncio.sleep(0)
        gc.collect()
    finally:
        await monitor.stop()
    assert monitor.gc not in gc.callbacks
    assert any(d["msg"] == "gc gen2" for d in _lines(caplog))


def _start_bounded_monitor(window_s: float, **kw: Any) -> LoopLag:
    """A started monitor (call it in a running loop) whose generation-2 buffer holds one
    record and is fed by hand only. `start()` registers the monitor's own hook, which is
    taken off `gc.callbacks` and replaced before the task first runs; the hand-fed timer
    is never on `gc.callbacks`, so no real collection can reach it."""
    monitor = LoopLag(tick_s=0.01, window_s=window_s, **kw)
    monitor.start()
    gc.callbacks.remove(monitor.gc)
    monitor.gc = GcTimer(gen2=Clocks().log(max_records=1))
    return monitor


def _feed_gen2(timer: GcTimer, n: int) -> None:
    for _ in range(n):
        timer("start", {"generation": 2})
        timer("stop", {"generation": 2, "collected": 0, "uncollectable": 0})


async def test_drops_reach_the_window_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="loom_gateway.loop_lag")
    windows: list[dict[str, Any]] = []
    seen = asyncio.Event()

    def on_window(fields: dict[str, Any]) -> None:
        windows.append(fields)
        seen.set()

    monitor = _start_bounded_monitor(0.3, on_window=on_window)
    try:
        _feed_gen2(monitor.gc, 3)
        await asyncio.wait_for(seen.wait(), WAIT_S)
    finally:
        await monitor.stop()
    lines = _lines(caplog)
    first_window = next(i for i, d in enumerate(lines) if d["msg"] == "event loop lag")
    gen2 = [d for d in lines[:first_window] if d["msg"] == "gc gen2"]
    assert [d["gc_seq"] for d in gen2] == [1]
    assert lines[first_window]["gc_gen2_dropped"] == 2
    assert lines[first_window]["gc_collections"][2] == 3
    assert windows[0]["gc_gen2_dropped"] == 2
    assert not any(d["msg"] == "gc gen2 dropped" for d in lines)  # counted once


async def test_drops_at_stop_get_their_own_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="loom_gateway.loop_lag")
    monitor = _start_bounded_monitor(600.0)
    try:
        _feed_gen2(monitor.gc, 4)
    finally:
        await monitor.stop()
    lines = _lines(caplog)
    assert [d["gc_seq"] for d in lines if d["msg"] == "gc gen2"] == [1]
    (dropped,) = [d for d in lines if d["msg"] == "gc gen2 dropped"]
    assert dropped["gc_gen2_dropped"] == 3


class _Broken(Gen2Log):
    def __init__(self, fail: str) -> None:
        super().__init__()
        self.fail = fail

    def start(self) -> None:
        if self.fail == "start":
            raise RuntimeError("recorder start")
        super().start()

    def stop(self, info: dict[str, Any]) -> None:
        if self.fail == "stop":
            raise RuntimeError("recorder stop")
        super().stop(info)


@pytest.mark.parametrize("fail", ["start", "stop"])
def test_a_failing_recorder_leaves_the_window_counts_whole(fail: str) -> None:
    """The 10 s fields (`gc_collections`, `gc_ms`, `gc_max_ms`) are the 12-12 evidence:
    whatever the new recorder raises, they still count the collection."""
    now = [10.0]
    t = GcTimer(clock=lambda: now[0], gen2=_Broken(fail))
    with pytest.raises(RuntimeError, match=f"recorder {fail}"):
        t("start", {"generation": 2})
        now[0] += 0.05
        t("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
    if fail == "start":  # the raise left the stop undone: CPython goes on to it
        now[0] += 0.05
        t("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
    out = t.take()
    assert out["gc_collections"] == [0, 0, 1]
    assert out["gc_max_ms"] > 0 and out["gc_ms"] == out["gc_max_ms"]
