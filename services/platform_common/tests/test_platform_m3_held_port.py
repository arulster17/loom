"""`held_port` (platform_m3_review2_kit), the fix for issue #45.

The gateway in test_platform_m3_auth_misconfig.py was given ports from `free_port`, a
`bind(0)` whose socket is closed before the gateway binds the port. On a loaded CI runner
another socket held the metrics port when the gateway bound it, and the gateway died with
`OSError: [Errno 98] Address already in use` (run 46879629755, job `bench`). Two orderings
lead there: another socket takes our released port (another worker's `bind(0)`, an
outgoing connection), or our `bind(0)` returns a port another worker's `free_port` has just
released and whose service (listening with SO_REUSEADDR) then binds it first.

These tests check what `held_port` relies on to close both:
- its ports lie in this worker's block, below the kernel's ephemeral range, so no `bind(0)`
  (every `free_port` in the repo) and no outgoing connection can return one, and the
  workers' blocks are disjoint;
- a reservation never takes a port another socket holds: another reservation (two never
  share a port), or a listener, with SO_REUSEADDR or without;
- a socket without SO_REUSEADDR cannot bind a held port;
- the service's own listeners (the gateway's Prometheus server; a SO_REUSEADDR listener,
  as uvloop's `create_server` binds the gateway's API port) still bind and serve on it.
Not covered, by design: a socket elsewhere that names a held port explicitly with
SO_REUSEADDR could bind it; nothing on the runner names ports in that range.

Linux only: these are Linux's bind rules, and CI runs on Linux; Windows gives
SO_REUSEADDR another meaning."""

from __future__ import annotations

import contextlib
import errno
import socket
import sys
import urllib.request

import pytest
from platform_m3_review2_kit import (
    HELD_PORTS_FROM,
    ephemeral_port_range,
    free_port,
    held_port,
    held_port_block,
    reserve_port,
)
from prometheus_client import CollectorRegistry, Counter, start_http_server

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux's bind rules (CI)")


def _assert_cannot_take(port: int) -> None:
    with socket.socket() as other, pytest.raises(OSError) as taken:
        other.bind(("127.0.0.1", port))
    assert taken.value.errno == errno.EADDRINUSE, taken.value


def test_held_ports_are_distinct_in_this_workers_block_below_the_ephemeral_range():
    block = held_port_block()
    low, _ = ephemeral_port_range()
    assert block.start >= HELD_PORTS_FROM and block.stop <= low, (block, low)
    with contextlib.ExitStack() as stack:
        ports = [stack.enter_context(held_port()) for _ in range(40)]
        assert len(set(ports)) == len(ports), ports
        assert all(p in block for p in ports), (block, ports)
        # Every `free_port` (a `bind(0)`) and every outgoing connection's local port
        # comes from the ephemeral range, never from a held port's block.
        for _ in range(200):
            assert free_port() >= low
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen()
            with socket.create_connection(srv.getsockname(), timeout=10) as out:
                assert out.getsockname()[1] >= low


@pytest.mark.parametrize("workers", [1, 2, 4, 8, 16, 32, 64])
def test_workers_blocks_are_disjoint_and_below_the_ephemeral_range(workers):
    low, _ = ephemeral_port_range()
    taken: set[int] = set()
    for i in range(workers):
        b = held_port_block(f"gw{i}", workers)
        assert len(b) >= 64 and b.start >= HELD_PORTS_FROM and b.stop <= low, (b, low)
        assert taken.isdisjoint(b), (b, workers)
        taken.update(b)


def test_a_reservation_never_takes_a_port_another_reservation_holds():
    # `reserve_port([port])` is the call another process's `held_port` makes for it.
    with held_port() as port, pytest.raises(RuntimeError, match="in use"):
        reserve_port([port])


@pytest.mark.parametrize("reuseaddr", [True, False])
def test_a_reservation_never_takes_a_port_someone_listens_on(reuseaddr):
    with held_port() as port:
        pass  # a free port of this worker's block
    with socket.socket() as listener:
        if reuseaddr:  # the case that killed the gateway: a service's listener
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        with pytest.raises(RuntimeError, match="in use"):
            reserve_port([port])


def test_another_socket_cannot_take_a_held_port_and_the_metrics_server_still_serves_on_it():
    registry = CollectorRegistry()
    Counter("held_port_probe", "issue #45", registry=registry).inc()
    with held_port() as port:
        _assert_cannot_take(port)
        # The gateway's call (loom_gateway.__main__), on the held port.
        server, thread = start_http_server(port, addr="127.0.0.1", registry=registry)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10) as r:
                assert r.status == 200
                assert b"held_port_probe_total 1.0" in r.read()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)


def test_another_socket_cannot_take_a_held_port_and_a_reuseaddr_listener_still_serves_on_it():
    with held_port() as port:
        _assert_cannot_take(port)
        # As uvicorn binds the gateway's API port: `Server.startup` calls
        # `loop.create_server(host=..., port=...)`, and uvloop sets SO_REUSEADDR before
        # the bind (`reuse_address` defaults to on for POSIX).
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            with socket.create_connection(("127.0.0.1", port), timeout=10):
                conn, _ = listener.accept()
                conn.close()
            _assert_cannot_take(port)  # still reserved while the service listens
            with pytest.raises(RuntimeError, match="in use"):
                reserve_port([port])
