"""Real-time asyncio driver for the simulator."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from loom_bench.mock.config import MockConfig
from loom_bench.mock.sim import Clock, SimRequest, SimSequence, Simulator
from loom_bench.profile.mock_trace import StepRecorder


def next_step_end(
    due: float | None, now: float, duration_s: float, step_clock: bool
) -> tuple[float, bool]:
    """When a step that begins at `now` ends, and whether the step clock slipped.

    Without the step clock (or with no previous step) it ends `duration_s` after `now`. On
    the step clock (`MockConfig.step_clock`) it ends `duration_s` after the previous step's
    end (`due`) when it begins less than a step late, so the lateness (the event loop busy
    with the last step's chunks) does not shift the steps after it; a later begin restarts
    the clock at `now`: a slip."""
    if not step_clock or due is None:
        return now + duration_s, False
    if now - due < duration_s:
        return due + duration_s, False
    return now + duration_s, True


@dataclass
class ClockStats:
    """The step clock as it ran (`MockConfig.step_clock`), since the last reset: steps
    (empty ones among them), slips, and how late each step began after the previous one's
    end (s)."""

    steps: int = 0
    empty_steps: int = 0
    slips: int = 0
    late_max_s: float = 0.0
    late_sum_s: float = 0.0
    late_n: int = 0

    def observe(self, *, empty: bool, late_s: float | None, slipped: bool) -> None:
        self.steps += 1
        self.empty_steps += int(empty)
        self.slips += int(slipped)
        if late_s is not None:
            late = max(0.0, late_s)
            self.late_max_s = max(self.late_max_s, late)
            self.late_sum_s += late
            self.late_n += 1

    def to_json(self) -> dict[str, Any]:
        return {
            "steps": self.steps,
            "empty_steps": self.empty_steps,
            "slips": self.slips,
            "late_max_ms": round(self.late_max_s * 1000, 3),
            "late_mean_ms": round(self.late_sum_s / self.late_n * 1000, 3) if self.late_n else None,
        }


class AsyncEngine:
    def __init__(self, config: MockConfig, clock: Clock = time.monotonic) -> None:
        self.sim = Simulator(config, clock)
        self._wake = asyncio.Event()
        self._queues: dict[int, asyncio.Queue[int]] = {}
        self._task: asyncio.Task[None] | None = None
        # Set while a /start_profile session is on (loom_bench.profile.mock_trace).
        self.recorder: StepRecorder | None = None
        self.clock_stats = ClockStats()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def set_config(self, config: MockConfig) -> None:
        """Run the following steps with `config` (`POST /mock/timing`: its timing fields
        only), and start the step clock's statistics again."""
        self.sim.config = config
        self.clock_stats = ClockStats()
        self._wake.set()

    def add(self, request: SimRequest) -> SimSequence:
        seq = self.sim.add(request)
        self._queues[seq.seq_id] = asyncio.Queue()
        self._wake.set()
        return seq

    async def tokens(self, seq: SimSequence) -> AsyncIterator[int]:
        """Yields the output token count each time `seq` samples a token."""
        queue = self._queues[seq.seq_id]
        while True:
            n = await queue.get()
            yield n
            if n == seq.request.output_tokens:
                self._queues.pop(seq.seq_id, None)
                return

    def abort(self, seq: SimSequence) -> None:
        """Release a request the caller stopped consuming; no-op once finished."""
        self._queues.pop(seq.seq_id, None)
        self.sim.abort(seq)

    async def _idle(self, timeout_s: float | None) -> None:
        """Wait for a new request (`add`), at most `timeout_s`."""
        self._wake.clear()
        if timeout_s is None:
            await self._wake.wait()
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), max(0.0, timeout_s))

    async def _run(self) -> None:
        clock = self.sim.clock
        due: float | None = None  # the step clock: when the last step ended
        while True:
            cfg = self.sim.config
            plan = self.sim.schedule()
            if plan is None:
                ready = self.sim.next_ready_s()
                tick = cfg.step_base_ms / 1000 * cfg.time_scale
                if ready is None or not cfg.step_clock or tick <= 0:
                    # Nothing to run: wait for a request, or until a waiting one's
                    # first-token delay is over.
                    due = None
                    # (At least 1 ms: never a busy loop on a sequence that is ready but
                    # cannot be admitted, a state the KV cache's size rule excludes.)
                    await self._idle(None if ready is None else max(ready - clock(), 0.001))
                    continue
                duration = tick  # an empty step: the clock keeps its cadence
            else:
                duration = plan.duration_s
            started = time.monotonic()
            now = clock()
            end, slipped = next_step_end(due, now, duration, cfg.step_clock)
            if cfg.step_clock:
                late = None if due is None else now - due
                self.clock_stats.observe(empty=plan is None, late_s=late, slipped=slipped)
                due = end
            await asyncio.sleep(max(0.0, end - clock()))
            if plan is None:
                continue
            if self.recorder is not None:
                # The step as it ran (a sleep can end a little early or late), so
                # recorded steps never overlap.
                self.recorder.step(
                    started,
                    time.monotonic() - started,
                    plan.num_decode_seqs,
                    plan.num_prefill_tokens,
                )
            for seq in self.sim.finish_step(plan):
                queue = self._queues.get(seq.seq_id)
                if queue is not None:
                    queue.put_nowait(seq.num_output)
