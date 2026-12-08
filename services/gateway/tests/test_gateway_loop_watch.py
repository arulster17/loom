"""The #74 diagnostics (`gateway_loop_watch.LoopWatch`) record a loop stall, name the
callback that caused it, count garbage collections, and leave asyncio and gc as they
found them. Lower bounds only: a stall lasts at least as long as it was made to."""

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
        await asyncio.sleep(0.05)  # the collection below in a tick of its own
        gc.collect()
        await asyncio.sleep(0.05)
    assert asyncio.events.Handle._run is run
    assert gc.callbacks == callbacks

    worst = stalled.lags[0]
    # The tick that spanned the stall woke at least STALL_S - TICK_S late. The thread
    # slept through it, so its CPU time over that tick is well below the lag.
    assert worst.lag_s >= STALL_S - 0.02, watch.report()
    assert worst.cpu_s < worst.lag_s / 2, watch.report()
    [slow, *_] = stalled.slow
    assert slow.took_s >= STALL_S and "_blocks_the_loop" in slow.what, watch.report()
    assert stalled.gc_count >= 1 and stalled.gc_pauses, watch.report()
    # The stall is counted in the window it happened in, not the one before.
    quiet = watch.windows[0]
    assert quiet.end_s is not None and all(s.took_s < STALL_S for s in quiet.slow)
    assert "stalled" in watch.report() and "_blocks_the_loop" in watch.report()
