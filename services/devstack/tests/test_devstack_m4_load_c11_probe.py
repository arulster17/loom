"""The overhead probe (`overhead_probe.py`: M1 item d, M3's m3-d, M4's C11) on fakes: the
pair loop as before without `--rotate-every` (M1 and M3 unchanged), the epochs with new
connections on both paths with it (docs/phase1-m4-spec.md §4 C11, §9 Q10), the gateway's
rotation verified on its connection counter, and the report's p99s and direct RTTs.
"""

from __future__ import annotations

import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from loom_devstack import overhead_probe as probe


class FakePaths:
    """Records the calls; the direct path takes 10 ms, the gateway 13 ms."""

    def __init__(self, rotate_ok: bool = True) -> None:
        self.calls: list[str] = []
        self.rotate_ok = rotate_ok
        self.direct_connects = 0

    def via_pod(self) -> float:
        self.calls.append("d")
        return 0.010

    def via_gateway(self) -> float:
        self.calls.append("g")
        return 0.013

    def fresh_direct(self) -> None:
        self.calls.append("fresh")
        self.direct_connects += 1

    def rotate_gateway(self) -> bool:
        self.calls.append("rotate")
        return self.rotate_ok

    def direct_min_rtt_ms(self) -> float | None:
        return 31.5


def test_without_rotation_the_pairs_run_as_before() -> None:
    """M1 item d and m3-d: the warmup pairs, then alternating pairs, nothing else."""
    paths = FakePaths()
    d, g, epochs = probe.run_pairs(paths, 4, warmup=2)
    assert paths.calls == ["d", "g", "d", "g", "g", "d", "d", "g", "g", "d", "d", "g"]
    assert len(d) == len(g) == 4 and epochs == []
    out = probe.report(d, g, epochs, paths)
    assert out["overhead_p50_ms"] == pytest.approx(3.0)
    assert out["direct_p99_ms"] == pytest.approx(10.0) and "overhead_p99_ms" in out
    assert out["paired_diff_p99_ms"] == pytest.approx(3.0)
    assert "epochs" not in out and out["direct_min_rtt_ms"] == 31.5


def test_with_rotation_each_epoch_starts_on_new_connections() -> None:
    paths = FakePaths()
    d, g, epochs = probe.run_pairs(paths, 45, warmup=20, rotate_every=20)
    assert [e["pairs"] for e in epochs] == [20, 20, 5]
    assert len(d) == len(g) == 45  # warm pairs are not measured
    # Each epoch: new direct client, gateway rotation, 2 warm pairs, then its pairs.
    first = paths.calls[: 2 + 4 + 2]
    assert first == ["fresh", "rotate", "d", "g", "d", "g", "g", "d"]
    assert paths.calls.count("fresh") == paths.calls.count("rotate") == 3
    assert paths.calls.count("d") == 45 + 3 * probe.WARM_PER_EPOCH
    # The order alternates by the pair's global index across epochs: pair 20 is even.
    second = paths.calls.index("rotate", 1)
    assert paths.calls[second + 1 + 4 : second + 1 + 6] == ["g", "d"]
    out = probe.report(d, g, epochs, paths)
    assert out["epochs"] == 3 and out["gateway_rotations_verified"] == 3
    assert out["direct_min_rtt_ms"]["per_epoch"] == [31.5] * 3
    assert out["epoch_overhead_p50_ms"] == [3.0, 3.0, 3.0]
    assert out["direct_new_connections"] == 3
    assert probe.report(d, g, epochs, FakePaths(rotate_ok=False))["gateway_metrics_read"]


def test_the_probe_stops_after_the_first_unverified_rotation() -> None:
    """That result cannot pass C11; going on could spend `ROTATE_WINDOW_S` of pod time on
    hang-ups in each of the remaining epochs."""
    paths = FakePaths(rotate_ok=False)
    d, g, epochs = probe.run_pairs(paths, 400, warmup=0, rotate_every=20)
    assert len(d) == len(g) == 20 and paths.calls.count("rotate") == 1
    out = probe.report(d, g, epochs, paths)
    assert out["epochs"] == 1 and out["gateway_rotations_verified"] == 0
    assert out["stopped_early"] is True and out["pairs"] == 20
    assert probe.report(*probe.run_pairs(FakePaths(), 40, warmup=0, rotate_every=20),
                        FakePaths())["stopped_early"] is False  # fmt: skip


def page(connects: float, model: str = "qwen3-8b") -> str:
    m = "loom_gateway_upstream_connect_seconds"
    return (
        f'{m}_count{{model="{model}",replica="p1",phase="tcp"}} {connects}\n'
        f'{m}_count{{model="{model}",replica="p2",phase="tcp"}} 1\n'
        f'{m}_count{{model="{model}",replica="p1",phase="tls"}} 99\n'
        f'{m}_count{{model="other",replica="p1",phase="tcp"}} 50\n'
    )


def test_upstream_connects_sums_the_models_tcp_connects() -> None:
    assert probe.upstream_connects(page(4), "qwen3-8b") == 5
    assert probe.upstream_connects("", "qwen3-8b") == 0


def http_paths(pages: list[str], monkeypatch: pytest.MonkeyPatch) -> probe.HttpPaths:
    it = iter(pages)
    paths = probe.HttpPaths(
        tls=__import__("ssl").create_default_context(),
        direct_url="https://pod/v1/chat/completions",
        server_name="pod1",
        token="t",
        gw_url="http://gateway:8080/v1/chat/completions",
        api_key="k",
        body={},
        model="qwen3-8b",
        metrics_url="http://gateway:9100/metrics",
        get=lambda url: next(it),
    )
    hangups: list[int] = []
    monkeypatch.setattr(paths, "_hang_up", lambda: hangups.append(1))
    monkeypatch.setattr(paths, "via_gateway", lambda: 0.01)
    monkeypatch.setattr(probe, "HANGUP_SETTLE_S", 0.0)
    paths.hangups = hangups  # type: ignore[attr-defined]
    return paths


def test_rotation_hangs_up_until_exactly_one_new_connection_is_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two idle pooled connections served the first two tries (no new connection); the
    third opened exactly one."""
    paths = http_paths([page(4), page(4), page(4), page(4), page(4), page(5)], monkeypatch)
    assert paths.rotate_gateway() is True
    assert paths.hangups == [1, 1, 1] and paths.rotation_tries == 3  # type: ignore[attr-defined]


def test_rotation_gives_up_after_its_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "ROTATE_WINDOW_S", 0.0)
    paths = http_paths([], monkeypatch)
    assert paths.rotate_gateway() is False


def test_rotation_with_two_new_connections_is_not_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 0.0, 100.0])
    paths = http_paths([page(4), page(6)], monkeypatch)
    paths.clock = lambda: next(clock)
    assert paths.rotate_gateway() is False


def test_rotation_without_metrics_is_not_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str) -> str:
        raise OSError("down")

    paths = http_paths([], monkeypatch)
    paths.get = boom
    assert paths.rotate_gateway() is False and paths.metrics_failed


class _Ok(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: Any) -> None:
        pass


@pytest.mark.skipif(sys.platform != "linux", reason="TCP_INFO is read on Linux only")
def test_min_rtt_is_read_from_a_loopback_connection() -> None:
    assert hasattr(socket, "TCP_INFO")
    srv = HTTPServer(("127.0.0.1", 0), _Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with httpx.Client(trust_env=False) as c:
            r = c.get(f"http://127.0.0.1:{srv.server_port}/")
            rtt = probe.min_rtt_ms(r)
    finally:
        srv.shutdown()
    assert rtt is not None and 0 < rtt < 50


class _Chat(BaseHTTPRequestHandler):
    """Answers every POST with a small JSON body, keep-alive; counts connections."""

    protocol_version = "HTTP/1.1"
    accepted = 0

    def setup(self) -> None:
        type(self).accepted += 1
        super().setup()

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length") or 0))
        body = b'{"choices": []}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


def test_the_direct_path_counts_its_real_connections_and_renews_them() -> None:
    """C11 gates `direct_new_connections == epochs`: the count comes from httpcore's
    trace on real sockets, and `fresh_direct` really opens a new connection."""
    _Chat.accepted = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Chat)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    paths = probe.HttpPaths(
        tls=ssl.create_default_context(),
        direct_url=f"http://127.0.0.1:{srv.server_port}/v1/chat/completions",
        server_name="pod1",
        token="t",
        gw_url="http://127.0.0.1:9/v1/chat/completions",
        api_key="k",
        body={"messages": []},
        model="qwen3-8b",
        metrics_url=None,
    )
    try:
        for _ in range(3):
            paths.via_pod()
        assert paths.direct_connects == 1
        paths.fresh_direct()
        paths.via_pod()
        paths.via_pod()
    finally:
        paths.close()
        srv.shutdown()
        srv.server_close()
    assert paths.direct_connects == 2 and _Chat.accepted == 2
