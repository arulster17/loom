"""The gateway freezes its start-up heap for the garbage collector
(`loom_gateway.__main__.freeze_startup_heap`, run by `GatewayServer.serve`).

- The freeze collects first: cyclic garbage that exists at the freeze is freed, never
  frozen (nothing frozen is garbage).
- Cyclic garbage made after the freeze is still collected.
- `serve` freezes before the app's lifespan startup: an object alive before `serve` is
  frozen by the time the app starts, and what the app's startup makes (pools, the
  upstream client) is not frozen and is collected when dropped.

`gc.get_objects()` never returns a frozen object, which is how a test tells whether one
object is frozen. The automatic collector is off in each test, so no collection the test
did not ask for runs in between: the tests wait for nothing. The tests never call
`gc.unfreeze()`: it would undo loom_platform.testing_gcfreeze's freeze of the test
process (a freeze here only adds to it).
"""

from __future__ import annotations

import asyncio
import gc
import socket
import weakref
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn

from loom_gateway import __main__ as gateway_main


class _Cycle:
    def __init__(self) -> None:
        self.me = self


def _unfrozen(obj: object) -> bool:
    return any(o is obj for o in gc.get_objects())


@pytest.fixture(autouse=True)
def _collector_off() -> Iterator[None]:
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def test_freeze_frees_existing_cyclic_garbage_first() -> None:
    node = _Cycle()
    ref = weakref.ref(node)
    del node
    assert ref() is not None  # a cycle: only the collector frees it (and it is off)
    frozen = gateway_main.freeze_startup_heap()
    assert ref() is None, "cyclic garbage alive at the freeze was frozen instead of freed"
    assert frozen == gc.get_freeze_count() > 0


def test_freeze_moves_live_objects_and_spares_later_ones() -> None:
    alive = _Cycle()
    assert _unfrozen(alive)
    gateway_main.freeze_startup_heap()
    assert not _unfrozen(alive), "an object alive at the freeze was not frozen"
    later = _Cycle()
    assert _unfrozen(later)
    ref = weakref.ref(later)
    del later
    gc.collect()
    assert ref() is None, "cyclic garbage made after the freeze was not collected"


class _Gateway:
    def __init__(self) -> None:
        self.drained = False

    async def drain(self, grace_s: float) -> None:
        self.drained = True


def test_server_freezes_before_the_app_starts() -> None:
    before = _Cycle()  # alive before serve: frozen by the time the app starts
    seen: dict[str, Any] = {}

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        assert scope["type"] == "lifespan"
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                seen["before_frozen_at_startup"] = not _unfrozen(before)
                made = _Cycle()  # made by the app's startup: must not be frozen
                seen["made_unfrozen"] = _unfrozen(made)
                seen["made"] = weakref.ref(made)
                del made
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    class OneLook(gateway_main.GatewayServer):
        async def main_loop(self) -> None:  # serving: look once, then stop
            gc.collect()
            seen["made_collected"] = seen["made"]() is None

    gateway = _Gateway()
    config = uvicorn.Config(app, lifespan="on", log_config=None)
    server = OneLook(config, gateway, 0)  # type: ignore[arg-type]
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        sock.close()
    assert seen["before_frozen_at_startup"], "the freeze did not come before the app's startup"
    assert seen["made_unfrozen"], "an object made by the app's startup was frozen"
    assert seen["made_collected"], "cyclic garbage made by the app's startup was not collected"
    assert gateway.drained  # the server ran its normal shutdown
