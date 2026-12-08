"""The #74 diagnostics (`gateway_loop_watch.LoopWatch`) record a loop stall, name the
callback that caused it, count garbage collections, and leave asyncio and gc as they
found them. Its bounds on time are lower bounds (a stall lasts at least as long as it
was made to), plus one ratio: the loop thread's CPU over the stalled tick is below half
its lag. No check assumes the stall is the largest lag or callback in its window."""

from __future__ import annotations

import asyncio
import gc
import time

from gateway_loop_watch import LoopWatch

STALL_S = 0.3


async def _blocks_the_loop() -> None:
    time.sleep(STALL_S)  # noqa: ASYNC251 - blocking on purpose: the loop runs nothing meanwhile


async def test_a_blocking_stall_is_recorded_and_named() -> None:
    run, callbacks = asyncio.events.Handle._run, list(gc.callbacks)
    async with LoopWatch() as watch:
        watch.window("quiet")
        await asyncio.sleep(0.05)
        stalled = watch.window("stalled")
        await asyncio.sleep(0.05)  # the monitor is waiting on a tick when the stall starts
        await asyncio.create_task(_blocks_the_loop())
        await asyncio.sleep(0.05)  # the tick that spanned the stall ends in this window
        # The collection in a window of its own: a full collection in a busy worker can
        # be long, and must not compete with the stall for the stall's checks.
        collected = watch.window("gc")
        gc.collect()
        await asyncio.sleep(0.05)
    assert asyncio.events.Handle._run is run
    assert gc.callbacks == callbacks

    # The tick that spanned the stall woke at least STALL_S - TICK_S late (a lower bound
    # by construction). The thread slept through it, so its CPU time over that tick is
    # below half the lag: the one check here that is not a lower bound, and it holds
    # unless the loop thread burns more than STALL_S / 2 of CPU in a 10 ms tick's
    # slack. Not assumed: that the stall is the window's largest lag or callback.
    assert any(x.lag_s >= STALL_S - 0.02 and x.cpu_s < x.lag_s / 2 for x in stalled.lags), (
        watch.report()
    )
    assert any(s.took_s >= STALL_S and "_blocks_the_loop" in s.what for s in stalled.slow), (
        watch.report()
    )
    assert collected.gc_count >= 1 and collected.gc_pauses, watch.report()
    # The stall is counted in the window it happened in, not the one before.
    quiet = watch.windows[0]
    assert quiet.end_s is not None and not any("_blocks_the_loop" in s.what for s in quiet.slow), (
        watch.report()
    )
    assert "stalled" in watch.report() and "_blocks_the_loop" in watch.report()
