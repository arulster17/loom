"""The local backend's port reservations (`loom_poolmgr.local._reserve`).

A local pod's proxy and engine ports used to come from `bind(0)` with the socket closed
at once: until the proxy or the engine bound the number, seconds later, the port was free
in the kernel's ephemeral range, where any `bind(0)` or outgoing connection on the
machine could take it (issue #45's shape), and the pod's two picks could even return the
same port. Now the backend keeps each socket bound (SO_REUSEADDR, never listening) from
`create` until the pod is dropped, and the processes bind beside it.

- One pod's two ports differ (and differ from every other live pod's); each is held by
  its reservation: an open socket bound to it, so a plain bind of the number (without
  SO_REUSEADDR) fails with EADDRINUSE; `endpoints` advertises the proxy's.
- `terminate` closes both reservations; a create that fails after reserving (at the
  engine's reservation, or at the pod's directory) closes what it reserved and keeps no
  pod.
- An engine stopped by the control script's `kill -KILL` leaves its port held, and the
  engine launched after it binds and serves beside the hold on the same port (a real
  `python -m loom_bench.mock` subprocess, driven through `LocalPodExec` with the scripts
  `run_detached` sends).

The whole pod, proxy included, serving over mTLS beside its holds through the manager is
test_poolmgr_local_backend.py's first test (Postgres and Redis). The bind-beside rule is
Linux's (services/platform_common/tests/test_platform_m3_held_port.py), so the relaunch
test runs on Linux only (CI); the others run everywhere.
"""

from __future__ import annotations

import asyncio
import errno
import socket
import sys
from pathlib import Path

import httpx
import pytest
from poolmgr_fakes import deployment, serving_config, unique_model_id

from loom_bench.providers.runpod_ssh import (
    SshTarget,
    _kill_script,
    _launch_script,
    _poll_script,
)
from loom_poolmgr import local as local_module
from loom_poolmgr.local import LocalServing, _LocalPod
from loom_poolmgr.provider import PodInfo, pod_name

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux's bind rules (CI)")

# A plain bind of a held port: EADDRINUSE (Windows: WSAEADDRINUSE).
_IN_USE = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)}
ENGINE_START_S = 45.0  # each of two launches, inside pytest's 120 s


def assert_held(port: int, host: str = "127.0.0.1") -> None:
    """A socket without SO_REUSEADDR cannot bind `port`: some socket holds it."""
    with socket.socket() as other, pytest.raises(OSError) as taken:
        other.bind((host, port))
    assert taken.value.errno in _IN_USE, taken.value


def refused(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    except ConnectionRefusedError:
        return True
    return False


async def create(local: LocalServing, model: str | None = None) -> PodInfo:
    model = model or unique_model_id()
    config = serving_config([model], provider="local")
    env = {"LOOM_MODEL": model, "LOOM_MANAGED": "true", "LOOM_ROLE": "serving"}
    return await local.create(deployment(config, model), pod_name(model, 0), env)


def held_sockets(pod: _LocalPod) -> tuple[socket.socket, socket.socket]:
    assert pod.proxy_hold is not None and pod.engine_hold is not None
    return pod.proxy_hold, pod.engine_hold


# ------------------------------------------------------------------ create / terminate


@pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0"])
async def test_a_pods_two_ports_differ_and_stay_held_until_terminate(
    tmp_path: Path, bind: str
) -> None:
    """`bind` is where the proxy listens: loopback by default, 0.0.0.0 in compose."""
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", bind=bind)
    try:
        infos = [await create(local) for _ in range(3)]
        pods = [local.pods[info.pod_id] for info in infos]
        ports: list[int] = []
        for info, pod in zip(infos, pods, strict=True):
            proxy_hold, engine_hold = held_sockets(pod)
            assert pod.proxy_port != pod.engine_port, pod
            assert proxy_hold.getsockname() == (bind, pod.proxy_port)
            assert engine_hold.getsockname() == ("127.0.0.1", pod.engine_port)
            endpoints = local.endpoints(info)
            assert endpoints is not None and endpoints.proxy_port == pod.proxy_port
            # Nothing listens yet (no bootstrap, no engine): the reservations hold them.
            assert_held(pod.proxy_port, bind)
            assert_held(pod.engine_port)
            ports += [pod.proxy_port, pod.engine_port]
        assert len(set(ports)) == len(ports), ports  # all held at once: all distinct

        for info, pod in zip(infos, pods, strict=True):
            await local.terminate(info.pod_id)
            proxy_hold, engine_hold = held_sockets(pod)
            assert proxy_hold.fileno() == -1 and engine_hold.fileno() == -1, pod
        assert local.pods == {}
    finally:
        await local.aclose()


@pytest.mark.parametrize("fails_at", ["engine_reservation", "pod_directory"])
async def test_a_create_that_fails_after_reserving_closes_what_it_reserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails_at: str
) -> None:
    made: list[socket.socket] = []
    real_reserve = local_module._reserve

    def reserve(bind: str) -> socket.socket:
        if fails_at == "engine_reservation" and made:
            raise OSError(errno.EADDRNOTAVAIL, "test: the engine's reservation fails")
        sock = real_reserve(bind)
        made.append(sock)
        return sock

    monkeypatch.setattr(local_module, "_reserve", reserve)
    root = tmp_path / "pods"
    if fails_at == "pod_directory":
        root.write_text("a file: no pod directory can be made under it\n")
    local = LocalServing(cold_start_s=0, root=root, log_archive=tmp_path / "archive")
    with pytest.raises(OSError):
        await create(local)
    assert len(made) == (1 if fails_at == "engine_reservation" else 2), made
    assert all(sock.fileno() == -1 for sock in made), made
    assert local.pods == {} and await local.list() == []


# ------------------------------------------------------------------ kill -KILL, relaunch


async def launch_engine(local: LocalServing, target: SshTarget, model: str, ctl: str) -> None:
    """serve_engine's launch and polls as `run_detached` sends them, until the engine
    answers /health (`loom-rc 0`); fails on `loom-rc 1` (the engine exited: a failed
    bind among other causes) with the engine's log."""
    pod = local.exec._pod(target)
    assert pod is not None
    body = f"SERVED_MODEL={model}"
    launched = await local.exec.run(target, _launch_script(body, ctl), timeout_s=30)
    assert launched.stdout == "loom-launched\n", launched
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ENGINE_START_S
    while True:
        polled = await local.exec.run(target, _poll_script(ctl), timeout_s=30)
        if polled.stdout != "loom-running\n":
            break
        assert loop.time() < deadline, f"the engine did not answer within {ENGINE_START_S} s"
        await asyncio.sleep(0.2)
    log = (pod.dir / "engine.log").read_text(errors="replace")
    assert polled.stdout == "loom-rc 0\n", (polled, log[-4000:])


async def health(port: int) -> int:
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        return (await client.get(f"http://127.0.0.1:{port}/health")).status_code


@linux_only
async def test_an_engine_launched_after_kill_binds_beside_the_held_port(tmp_path: Path) -> None:
    """The control path `kill -KILL` stops the engine and keeps `pod.engine_port`; a later
    launch starts a new engine on the same number. The port stays held in between (no
    gap in which another socket could take it), and the new engine binds and serves
    beside the hold."""
    model = unique_model_id()
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods")
    try:
        info = await create(local, model)
        pod = local.pods[info.pod_id]
        _, engine_hold = held_sockets(pod)
        port = pod.engine_port
        target = SshTarget(
            host="127.0.0.1",
            port=pod.ssh_port,
            key_path=tmp_path / "unused-key",
            known_hosts=tmp_path / "unused-known-hosts",
        )
        assert refused(port)  # held, not listening
        assert_held(port)

        await launch_engine(local, target, model, "/tmp/loom-ctl/first")
        first = pod.engine
        assert first is not None and first.poll() is None
        assert str(port) in [str(a) for a in first.args]
        assert await health(port) == 200  # serving beside the hold
        assert engine_hold.fileno() != -1 and engine_hold.getsockname()[1] == port

        killed = await local.exec.run(target, _kill_script("/tmp/loom-ctl/first"), timeout_s=30)
        assert killed.returncode == 0, killed
        assert first.poll() is not None  # the engine is gone ...
        assert refused(port)
        assert_held(port)  # ... and its port is still held: nothing else can take it

        await launch_engine(local, target, model, "/tmp/loom-ctl/second")
        second = pod.engine
        assert second is not None and second is not first and second.poll() is None
        assert pod.engine_port == port and str(port) in [str(a) for a in second.args]
        assert await health(port) == 200  # the new engine serves beside the same hold
        assert engine_hold.fileno() != -1 and engine_hold.getsockname()[1] == port

        await local.terminate(info.pod_id)
        assert second.poll() is not None
        assert engine_hold.fileno() == -1
    finally:
        await local.aclose()
