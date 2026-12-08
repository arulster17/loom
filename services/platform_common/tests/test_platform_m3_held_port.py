"""`held_port` (platform_m3_review2_kit), the fix for issue #45.

The gateway in test_platform_m3_auth_misconfig.py was given ports from `free_port`, which
closes its socket before the gateway binds the port. On a loaded CI runner another socket
took the metrics port in that window, and the gateway died with `OSError: [Errno 98]
Address already in use` (run 46879629755, job `bench`). Here the window is opened on
purpose: a socket that is not the service's (no SO_REUSEADDR, like an outgoing
connection's local port or another test's plain bind) tries to take the port before the
service binds it. With `held_port` it cannot, and the service's own listeners (the
gateway's Prometheus server; uvicorn's socket, which sets SO_REUSEADDR) still bind and
serve on it. With `free_port` the same steps fail at the first check.

Linux only: these are Linux's bind rules, and CI runs on Linux; Windows gives
SO_REUSEADDR another meaning."""

from __future__ import annotations

import errno
import socket
import sys
import urllib.request

import pytest
from platform_m3_review2_kit import held_port
from prometheus_client import CollectorRegistry, Counter, start_http_server

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux's bind rules (CI)")


def _assert_cannot_take(port: int) -> None:
    with socket.socket() as other, pytest.raises(OSError) as taken:
        other.bind(("127.0.0.1", port))
    assert taken.value.errno == errno.EADDRINUSE, taken.value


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
        # As uvicorn binds the gateway's API port (`Config.bind_socket`).
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            with socket.create_connection(("127.0.0.1", port), timeout=10):
                conn, _ = listener.accept()
                conn.close()
            _assert_cannot_take(port)  # still reserved while the service listens
