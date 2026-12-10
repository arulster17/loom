"""`m4_mock_engine`, the free rehearsal's mock engine at C10's 8B shape
(docs/phase1-m4-spec.md §5 "The rehearsal's C10"): finding a pod's engine in a `/proc`
tree (a fake one: no real processes, no symlinks), and reading and changing a real mock
engine's timing over loopback (`loom_bench.mock`, on a socket bound to port 0)."""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import uvicorn

from loom_bench.mock.config import TIMING_FIELDS, MockConfig
from loom_bench.mock.server import create_app
from loom_devstack import m4_items_load as load
from loom_devstack import m4_mock_engine as me

POD = "local0a1b2c3d4e5f"
ENGINE = ["/usr/local/bin/python", "-m", "loom_bench.mock", "--host", "127.0.0.1", "--port"]


class FakeProc:
    """A `/proc` tree: each pid's `cmdline`, and its `fd/1` target in `links`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.links: dict[str, str] = {}
        root.mkdir()

    def add(self, pid: int, argv: list[str], stdout: str | None) -> None:
        d = self.root / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        if stdout is not None:
            self.links[os.path.join(str(self.root), str(pid), "fd", "1")] = stdout

    def readlink(self, path: str) -> str:
        if path not in self.links:
            raise OSError(path)
        return self.links[path]


def test_find_engines_matches_the_pods_engine_log_and_reads_its_port(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path / "proc")
    pods = "/var/lib/loom-poolmgr/pods"
    proc.add(101, [*ENGINE, "41001", "--log-level", "warning", "--model", "qwen3-8b"],
             f"{pods}/{POD}/engine.log")  # fmt: skip
    proc.add(102, [*ENGINE, "41003", "--model", "qwen3-8b"], f"{pods}/local9999/engine.log")
    proc.add(103, ["python", "-m", "loom_podproxy.proxy", "--port", "41002"],
             f"{pods}/{POD}/proxy.log")  # fmt: skip
    proc.add(104, [*ENGINE, "41004"], "/dev/null")  # this pod's? its output says not
    proc.add(105, [*ENGINE, "41005"], None)  # fd 1 unreadable
    proc.add(106, [*ENGINE[:-1]], f"{pods}/{POD}/engine.log")  # no --port
    (tmp_path / "proc" / "self").mkdir()
    (tmp_path / "proc" / "107").mkdir()  # gone: no cmdline
    root = str(tmp_path / "proc")
    assert me.find_engines(POD, root, proc.readlink) == [(101, 41001)]
    assert me.find_engines("localffff", root, proc.readlink) == []
    assert me.find_engines(POD, str(tmp_path / "nowhere"), proc.readlink) == []
    # Two engines for one pod (an old one not yet gone): `run` changes neither.
    proc.add(108, [*ENGINE, "41008"], f"{pods}/{POD}/engine.log")
    assert me.run(POD, {"set": None}, root, proc.readlink) == {"engines": 2}


def test_run_and_main_refuse_bad_input(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        me.run(POD, {"change": {}}, str(tmp_path))
    with pytest.raises(ValueError):
        me.run(POD, {"set": [1]}, str(tmp_path))
    assert me.main(["mock-timing"], None) == 2
    assert me.main(["other", POD], None) == 2
    assert me.main(["mock-timing", "../x"], None) == 2
    assert me.main(["mock-timing", POD], {"set": [1]}) == 1


@pytest.fixture
def engine_port() -> Iterator[int]:
    """A real mock engine (fast), on a socket this test bound to port 0."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    server = uvicorn.Server(
        uvicorn.Config(create_app(MockConfig(time_scale=0.001)), log_level="critical")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "mock engine did not start"
        time.sleep(0.005)
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def test_timing_sets_reads_and_restores_a_running_mock_engine(
    engine_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = {f: getattr(MockConfig(), f) for f in TIMING_FIELDS}
    out = me.timing(engine_port, dict(load.C10_MOCK_SHAPE))
    assert out["previous"] == default and out["timing"] == load.C10_MOCK_SHAPE
    assert out["clock"]["steps"] == 0
    read = me.timing(engine_port, None)
    assert read["previous"] is None and read["timing"] == load.C10_MOCK_SHAPE
    back = me.timing(engine_port, out["previous"])
    assert back["timing"] == default and back["previous"] == load.C10_MOCK_SHAPE
    # `main` prints what `run` found, as JSON on one line.
    monkeypatch.setattr(me, "find_engines", lambda pod, proc, readlink: [(1, engine_port)])
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert me.main(["mock-timing", POD], {"set": None}) == 0
    assert json.loads(buf.getvalue()) == {
        "engines": 1, "previous": None, "timing": default, "clock": back["clock"],
    }  # fmt: skip


def test_the_rehearsals_shape_is_the_mocks_timing_from_the_8bs_session() -> None:
    """`C10_MOCK_SHAPE` sets every timing field the mock changes at run time, to values it
    accepts: the 8B's median TPOT as one step for all streams, and the first-token delay
    from the session's fit (116.47 ms + 0.0760 ms per prompt token) less the 1.5 steps the
    mock adds on average."""
    assert set(load.C10_MOCK_SHAPE) == set(TIMING_FIELDS)
    cfg = MockConfig(**load.C10_MOCK_SHAPE)
    assert cfg.step_clock and cfg.step_base_ms == 37.75
    assert cfg.decode_ms_per_seq == cfg.prefill_ms_per_token == 0.0
    assert cfg.first_token_delay_ms == pytest.approx(116.47 - 1.5 * 37.75, abs=0.01)
    assert cfg.first_token_delay_ms_per_token == 0.076
