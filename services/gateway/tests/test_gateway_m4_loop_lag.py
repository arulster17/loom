"""The gateway's event-loop lag line (`loom_gateway.loop_lag`; M4 decision D2,
2026-12-09: the next 8B session shows where gateway time goes). Measurement only.

- The window's numbers: p50/p95 by linear interpolation, max, the worst tick's time, CPU.
- Garbage collections between windows: count per generation, total and longest pause.
- On a real loop: a callback that holds the loop shows as that much lag in the next
  window's line (a lower bound only: the line is never asserted to be small, which would
  be a flake), and a collection run inside a window is counted. The test waits for the
  line itself (an event set by `on_window`), never for a time.
- The gateway starts the monitor with itself and removes its `gc` callback on stop.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import time
from typing import Any

import pytest

from loom_bench.registry import load_registry
from loom_gateway.app import Gateway
from loom_gateway.logs import JsonFormatter
from loom_gateway.loop_lag import TICK_S, WINDOW_S, GcTimer, LoopLag, percentile, window_fields
from loom_gateway.metrics import GatewayMetrics
from loom_gateway.settings import GatewaySettings

WAIT_S = 30.0  # a safety net for a broken monitor; the tests wait on events


def test_percentile_interpolates_as_numpy() -> None:
    assert percentile([5.0], 0.95) == 5.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert percentile([4.0, 1.0, 3.0, 2.0], 0.95) == pytest.approx(3.85)


def test_window_fields_are_ms_and_name_the_worst_tick() -> None:
    f = window_fields([0.001, 0.002, 0.010], 1_796_000_000.25, 10.0, 0.5)
    assert f["ticks"] == 3
    assert f["lag_p50_ms"] == 2.0
    assert f["lag_p95_ms"] == pytest.approx(9.2)
    assert f["lag_max_ms"] == 10.0
    assert f["lag_max_at"].endswith("+00:00") and ".250" in f["lag_max_at"]
    assert f["window_s"] == 10.0 and f["cpu_pct"] == 5.0
    empty = window_fields([], None, 10.0, 0.0)
    assert empty["ticks"] == 0 and "lag_p95_ms" not in empty and "lag_max_at" not in empty


def test_gc_timer_counts_each_generation_and_resets() -> None:
    now = [100.0]
    t = GcTimer(clock=lambda: now[0])
    for gen, took in ((0, 0.001), (2, 0.040), (0, 0.002)):
        t("start", {"generation": gen})
        now[0] += took
        t("stop", {"generation": gen})
    out = t.take()
    assert out["gc_collections"] == [2, 0, 1]
    assert out["gc_ms"] == pytest.approx(43.0)
    assert out["gc_max_ms"] == pytest.approx(40.0)
    assert t.take() == {"gc_collections": [0, 0, 0], "gc_ms": 0.0, "gc_max_ms": 0.0}


def test_the_defaults_are_100_ms_ticks_and_10_s_windows() -> None:
    assert (TICK_S, WINDOW_S) == (0.1, 10.0)


async def test_a_held_loop_shows_as_lag_and_a_collection_is_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="loom_gateway.loop_lag")
    windows: list[dict[str, Any]] = []
    seen = asyncio.Event()
    hold_s = 0.15

    def on_window(fields: dict[str, Any]) -> None:
        windows.append(fields)
        if fields.get("lag_max_ms", 0) >= hold_s * 1000 * 0.9 and sum(fields["gc_collections"]):
            seen.set()

    monitor = LoopLag(tick_s=0.01, window_s=0.3, on_window=on_window)
    monitor.start()
    try:
        await asyncio.sleep(0)  # the monitor's first tick is armed
        gc.collect()
        time.sleep(hold_s)  # noqa: ASYNC251  # holds the loop: the stimulus, not a wait
        await asyncio.wait_for(seen.wait(), WAIT_S)
    finally:
        await monitor.stop()
    assert monitor.gc not in gc.callbacks
    hit = next(w for w in windows if w.get("lag_max_ms", 0) >= hold_s * 900)
    assert hit["ticks"] >= 1 and hit["lag_p50_ms"] <= hit["lag_p95_ms"] <= hit["lag_max_ms"]
    assert hit["gc_collections"][2] >= 1 and hit["gc_max_ms"] >= 0.0
    lines = [
        json.loads(JsonFormatter().format(r))
        for r in caplog.records
        if r.name == "loom_gateway.loop_lag" and r.getMessage() == "event loop lag"
    ]  # the logger also writes `gc gen2` lines (test_gateway_m4_gc_gen2.py)
    assert lines, "no event loop lag line logged"
    doc = lines[0]
    for key in (
        "window_s",
        "ticks",
        "cpu_pct",
        "gc_collections",
        "gc_ms",
        "gc_max_ms",
        "gc_gen2_dropped",
    ):
        assert key in doc, key


async def test_the_gateway_owns_one_monitor_and_stop_ends_it() -> None:
    gw = Gateway(GatewaySettings(), load_registry(), GatewayMetrics())
    assert isinstance(gw.loop_lag, LoopLag)
    assert (gw.loop_lag.tick_s, gw.loop_lag.window_s) == (TICK_S, WINDOW_S)
    monitor = LoopLag(tick_s=0.01, window_s=60.0)
    monitor.start()
    assert monitor.gc in gc.callbacks
    await monitor.stop()
    await monitor.stop()  # twice is harmless (a gateway whose start failed half-way)
    assert monitor.gc not in gc.callbacks
