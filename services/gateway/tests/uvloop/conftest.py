"""Tests in this directory run on uvloop, production's event loop (`loom_gateway.__main__`
runs uvicorn with `loop="uvloop"`). pytest-asyncio's loop-factory hook gives each async
test, and the function-scoped async fixtures it uses (the gateway's `make_stack` and
`stack`, the fake engines, the pod proxy), a uvloop loop. The hook applies only to the
tests under this directory; the rest of the gateway's tests stay on asyncio's loop.
`on_uvloop` in each module checks the loop it got."""

from __future__ import annotations

import uvloop


def pytest_asyncio_loop_factories(config: object, item: object) -> dict[str, object]:
    return {"uvloop": uvloop.new_event_loop}
