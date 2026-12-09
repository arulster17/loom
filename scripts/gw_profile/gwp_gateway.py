"""The gateway exactly as `python -m loom_gateway` runs it (uvloop, httptools, the same
server class and settings from LOOM_*), plus two recorders inside its process for the
profile (measurement only, never shipped):

- event-loop lag: a task on the gateway's own loop sleeps 100 ms and records how late it
  woke, with the loop thread's CPU time over the same interval (CPU close to the lag:
  the loop was busy running code; CPU far below it: the thread was not running, or
  waited for the GIL);
- garbage collections (`gc.callbacks`): when, which generation, how long.

Lines go to `$GWP_LAG_LOG`: `lag <unix s> <lag ms> <thread cpu ms>` and
`gc <unix s> <generation> <pause ms> <collected>`.
"""

from __future__ import annotations

import asyncio
import gc
import os
import socket
import time
from typing import Any

from loom_gateway import __main__ as gateway_main

TICK_S = 0.1
FLUSH_EVERY = 50  # lines


class Recorder:
    def __init__(self, path: str) -> None:
        self.f = open(path, "a", encoding="utf-8")  # noqa: SIM115 (lives with the process)
        self.lines: list[str] = []
        self._gc_start: float | None = None
        gc.callbacks.append(self._gc)

    def _gc(self, phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            self._gc_start = time.perf_counter()
            return
        if self._gc_start is None:
            return
        took = (time.perf_counter() - self._gc_start) * 1000
        self._gc_start = None
        self.lines.append(
            f"gc {time.time():.4f} {info.get('generation')} {took:.3f} {info.get('collected')}\n"
        )

    def flush(self) -> None:
        if self.lines:
            self.f.write("".join(self.lines))
            self.f.flush()
            self.lines.clear()

    async def lag(self) -> None:
        try:
            while True:
                wall = time.time()
                c0, t0 = time.thread_time(), time.perf_counter()
                await asyncio.sleep(TICK_S)
                t1, c1 = time.perf_counter(), time.thread_time()
                self.lines.append(
                    f"lag {wall:.4f} {(t1 - t0 - TICK_S) * 1000:.3f} {(c1 - c0) * 1000:.3f}\n"
                )
                if len(self.lines) >= FLUSH_EVERY:
                    self.flush()
        finally:
            self.flush()


def main() -> None:
    recorder = Recorder(os.environ["GWP_LAG_LOG"])
    # A gateway that forks workers (candidate (ii) of PR "candidate (measurement): loop"):
    # nothing buffered is copied into a child and written twice.
    os.register_at_fork(before=recorder.flush)
    original = gateway_main.GatewayServer.startup

    async def startup(
        self: gateway_main.GatewayServer, sockets: list[socket.socket] | None = None
    ) -> None:
        task = asyncio.get_running_loop().create_task(recorder.lag())
        self._gwp_lag_task = task  # type: ignore[attr-defined]
        await original(self, sockets)

    gateway_main.GatewayServer.startup = startup  # type: ignore[method-assign]
    try:
        gateway_main.main()
    finally:
        recorder.flush()


if __name__ == "__main__":
    main()
