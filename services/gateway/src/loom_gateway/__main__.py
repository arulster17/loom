"""python -m loom_gateway: the public API on LOOM_GATEWAY_PORT (8080), Prometheus metrics on
LOOM_GATEWAY_METRICS_PORT (9100), uvloop + httptools."""

from __future__ import annotations

import contextlib
import ctypes
import gc
import logging
import os
import signal
import socket
from types import FrameType

import uvicorn
from prometheus_client import start_http_server

from loom_gateway.app import Gateway, create_app
from loom_gateway.logs import configure_logging
from loom_gateway.settings import GatewaySettings
from loom_platform.db import role_gate
from loom_platform.settings import enforce_environment, redis_policy_problems

# After the drain, how long the server still waits for connections to close before it
# cancels what is left (cut streams writing their last chunk; non-streaming requests,
# which then settle `error` and release their reservations).
FINAL_CLOSE_S = 2

log = logging.getLogger("loom_gateway")

# MEASUREMENT ONLY (draft PR "candidate (measurement): loop"; never to be merged): with
# GWP_GATEWAY_WORKERS=N > 1 (set only by scripts/gw_profile), N gateway processes share
# the API port. Unsafe to ship as is: the docstring of `_fork_workers` lists why.
WORKERS_ENV = "GWP_GATEWAY_WORKERS"
_PR_SET_PDEATHSIG = 1
_children: list[int] = []


def _listen(settings: GatewaySettings) -> socket.socket:
    """This worker's own listening socket on the shared port (`SO_REUSEPORT`: the kernel
    spreads new connections over the workers' sockets by a hash of the 4-tuple)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind((settings.gateway_host, settings.gateway_port))
    sock.listen(2048)
    return sock


def _fork_workers(settings: GatewaySettings) -> tuple[int, list[socket.socket] | None]:
    """Fork N-1 children before the app exists (no thread, loop or connection yet); each
    process then binds its own `SO_REUSEPORT` socket on the API port. (The first
    measurement shared one listening socket between the processes; one process then took
    about three quarters of the connections, so this one lets the kernel spread them.)
    Returns (worker number, sockets for uvicorn). Each child gets SIGTERM when the parent
    dies (`PR_SET_PDEATHSIG`) and the parent forwards its own SIGTERM at once
    (`GatewayServer.handle_exit`), so they drain together.

    What would have to change for this to be correct (each is wrong here):
    - metrics: only worker 0 serves /metrics, so every counter and gauge covers worker 0
      alone (prometheus_client's multiprocess mode or one port per worker);
    - the settle spool is one file per process (an exclusive flock): each worker uses
      `<path>.w<n>`, which a restart with another worker count would not replay;
    - the trust probe: one worker takes the request file, so the rollover's positive
      control covers one worker's TLS context only;
    - replica choice by in-flight count is per process (`Router.pick`), and so are the
      replica penalty, the pool cache and the auth cache;
    - the pod connection pools are per process (twice the pod connections and handshakes),
      and so are the Redis and Postgres pools (twice `pg_pool_max`, two auth listeners);
    - loop-lag lines carry no worker id; shutdown drains each process on its own."""
    n = int(os.environ.get(WORKERS_ENV, "1"))
    if n <= 1:
        return 0, None
    parent = os.getpid()
    for worker in range(1, n):
        pid = os.fork()
        if pid == 0:
            _children.clear()
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
            if os.getppid() != parent:  # the parent died before the prctl
                os._exit(1)
            return worker, [_listen(settings)]
        _children.append(pid)
    return 0, [_listen(settings)]


def freeze_startup_heap() -> int:
    """Collect once, then move every object the collector tracks into the permanent
    generation (`gc.freeze`); returns how many were frozen.

    Why: the gateway's heap after its imports and `create_app` (modules, FastAPI, pydantic
    and the registry) lives for the whole process, yet every generation-2 collection
    walked all of it. In the CI profile of C10's load (scripts/gw_profile, Neoverse N2)
    those collections held the event loop for 46-83 ms each, every stream waiting. Frozen,
    a full collection walks only what was made after the freeze.

    Nothing frozen is garbage: the collection first frees every unreachable cycle. What
    the freeze holds is the heap alive at that moment (the process's imports, settings,
    app and metrics, which live as long as the process), so an object that is alive here,
    sits in a reference cycle and is dropped later is never freed (one that is freed by
    its reference count still is). Everything made after the freeze (connections, pools,
    TLS contexts, requests) is collected as before. The thresholds stay Python's (700,
    10, 10): a higher first threshold makes each young collection walk more objects, a
    longer pause per collection."""
    gc.collect()
    gc.freeze()
    return gc.get_freeze_count()


class _GateFailedBeforeBind(Exception):
    """Raised from the end of the app's startup to skip uvicorn's bind (`GatewayServer`)."""


class GatewayServer(uvicorn.Server):
    """uvicorn with the gateway's drain between closing the listener and closing the
    connections (contracts §6 "Shutdown"). Plain uvicorn waits for every open stream to
    end (up to LOOM_REQUEST_TIMEOUT_S, 600 s), so the orchestrator's SIGKILL would lose
    their settles: tokens unbilled, reservations and in-flight counts held until the
    reservation TTL (429s for the key meanwhile).

    A failed deferred role check (`loom_platform.db.role_gate`: Postgres was unreachable
    at start) stops the server the same way, and `main` then exits 2. If it has failed
    by the end of the app's startup (the auth listener's wait), the server never binds
    its port: it goes straight to that shutdown (nothing to drain), so a port taken
    meanwhile cannot turn the exit into uvicorn's startup failure (3)."""

    def __init__(self, config: uvicorn.Config, gateway: Gateway, grace_s: float) -> None:
        super().__init__(config)
        self.gateway = gateway
        self.grace_s = grace_s

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        # Before the app's startup: what the startup makes (Redis and Postgres pools, the
        # upstream client and its TLS context, which a reload replaces) stays collectable.
        # Never undone: `gc.unfreeze()` would also unfreeze what others froze in the same
        # process (CPython's own frozen objects; in tests, loom_platform.testing_gcfreeze).
        frozen = freeze_startup_heap()
        log.info(
            "froze the start-up heap for the garbage collector",
            extra={"fields": {"frozen_objects": frozen}},
        )
        await super().serve(sockets)

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        # uvicorn's startup runs the app's lifespan startup, then binds (exit 3 when the
        # bind fails). Check the gate between the two.
        lifespan = self.lifespan
        app_startup = lifespan.startup

        async def app_startup_then_gate() -> None:
            await app_startup()
            if role_gate.failed and not lifespan.should_exit:
                raise _GateFailedBeforeBind

        lifespan.startup = app_startup_then_gate
        try:
            await super().startup(sockets)
        except _GateFailedBeforeBind:
            self.should_exit = True  # `_serve` skips the main loop and its own shutdown
            self.servers = []
            await self.shutdown(sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        for pid in _children:  # measurement only: the other workers drain at the same time
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)
        super().handle_exit(sig, frame)

    async def on_tick(self, counter: int) -> bool:
        if role_gate.failed:
            return True  # as at SIGTERM: drain, settle, close
        return await super().on_tick(counter)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        for server in self.servers:
            server.close()  # no new connections while draining
        await self.gateway.drain(self.grace_s)
        await super().shutdown(sockets)


def main() -> None:
    settings = GatewaySettings()
    problems = settings.production_problems()
    if settings.env != "dev":
        problems += redis_policy_problems(settings.redis_url)
    enforce_environment(settings, "loom-gateway", problems)
    configure_logging(settings.log_level)
    worker, sockets = _fork_workers(settings)
    if worker and settings.settle_spool_path:
        settings = settings.model_copy(
            update={"settle_spool_path": f"{settings.settle_spool_path}.w{worker}"}
        )
    app = create_app(settings)
    if worker == 0:
        start_http_server(
            settings.gateway_metrics_port,
            addr=settings.gateway_host,
            registry=app.state.gateway.metrics.registry,
        )
    config = uvicorn.Config(
        app,
        host=settings.gateway_host,
        port=settings.gateway_port,
        loop="uvloop",
        http="httptools",
        log_config=None,
        access_log=False,
        timeout_keep_alive=75,
        timeout_graceful_shutdown=FINAL_CLOSE_S,
    )
    try:
        GatewayServer(config, app.state.gateway, settings.shutdown_grace_s).run(sockets=sockets)
    except BaseException as e:
        # A failed role check decides the exit code, whatever else ended the server
        # (uvicorn's `sys.exit(3)` for a failed bind or app startup, an exception).
        if not role_gate.failed:
            raise
        if isinstance(e, SystemExit):
            log.error("server exited (%s) after the failed database role check", e.code)
        else:
            log.error("server failed after the failed database role check", exc_info=e)
        raise SystemExit(2) from None
    if role_gate.failed:  # the problem is printed; the open streams are settled
        raise SystemExit(2)


if __name__ == "__main__":
    main()
