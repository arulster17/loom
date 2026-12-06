"""B20's proxy half: a local pod's `proxy.log` outlives the pod (docs/runbook-pod-ca.md,
"With the mock backend"; docs/phase1-m3-acceptance.md B20).

B20 read each mock pod's `proxy.log` only up to the gate that read it: terminating a pod
(on the manager's shutdown, every rollover step) deleted its directory with the log, so
the lines written after the last read were lost. Now `LocalServing.terminate` stops the
proxy, appends the manager's mark (`ARCHIVED_MARK`) and moves the log into the archive
before it deletes the directory.

- The positive control (real proxy, Linux, Postgres and Redis): a pod brought up by the
  manager, a client without a certificate refused by its proxy (`TLS handshake with ...
  failed`, B20's `PEER_DID_NOT_RETURN_A_CERTIFICATE`), then the manager's shutdown path
  (`aclose`): the archived copy holds the proxy's start line (`listening on`), that
  handshake line, and ends with the manager's mark, written after the proxy exited.
- Without processes: the archive's name and mode, a line the proxy did not finish, a
  pod that never ran a proxy, a log that cannot be archived (its directory is kept).
- Retention: the newest files within the count and byte bounds, the newest always.
- In time: `aclose` (the manager's shutdown) stops every pod at once, so two real pods
  with open idle mTLS connections are both archived well inside compose's
  `stop_grace_period` (60 s, less `manager.stop()`'s 10 s), and three pods whose
  processes ignore SIGTERM take one stop's 5 s, not three times two.
- Leftovers: pod directories a killed manager left are archived by the next one with
  `LEFTOVER_MARK`, never `ARCHIVED_MARK`; its own pods' directories are not touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from poolmgr_fakes import (
    FakeServing,
    deployment,
    env_fixture,  # noqa: F401
    serving_config,
    unique_model_id,
)

from loom_platform.pool import Replica
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.local import (
    ARCHIVE_SUFFIX,
    ARCHIVED_MARK,
    LEFTOVER_MARK,
    LocalServing,
    _LocalPod,
    prune_archive,
)
from loom_poolmgr.manager import PoolManager

REAL_TIMEOUT_S = 90.0
START_LINE = "listening on"
HANDSHAKE_LINE = "TLS handshake with"
NO_CERT_MARKER = "PEER_DID_NOT_RETURN_A_CERTIFICATE"
# deploy/compose.prod.yml's poolmgr `stop_grace_period`, less `manager.stop()`'s 10 s
# wait that runs before `aclose` (cli.py): the time `aclose` has before SIGKILL.
ACLOSE_BUDGET_S = 60.0 - 10.0


def fake_pod(local: LocalServing, log: bytes | None) -> _LocalPod:
    """A pod in `local`'s table with a directory (and `log` as its proxy.log), no
    processes."""
    pod_id = f"local{os.urandom(6).hex()}"
    pod = _LocalPod(
        pod_id=pod_id,
        name="loom-serve-test",
        env={},
        created_at=time.time(),
        ssh_port=1,
        proxy_port=2,
        engine_port=3,
        dir=local.root / pod_id,
    )
    pod.dir.mkdir(parents=True)
    (pod.dir / "engine.log").write_text("engine\n")
    if log is not None:
        (pod.dir / "proxy.log").write_bytes(log)
    local.pods[pod_id] = pod
    return pod


def archived(local: LocalServing) -> list[Path]:
    if not local.log_archive.exists():
        return []
    return sorted(local.log_archive.glob(f"*{ARCHIVE_SUFFIX}"))


# ------------------------------------------------------------------ without processes


async def test_terminate_archives_the_proxy_log_with_the_managers_mark(tmp_path: Path) -> None:
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    lines = b"t0 INFO loom_podproxy listening on 0.0.0.0:1 -> x\nt1 WARNING last line\n"
    pod = fake_pod(local, lines)
    await local.terminate(pod.pod_id)

    assert not pod.dir.exists(), "the pod's directory stays"
    [copy] = archived(local)
    assert copy.name.endswith(f"Z-{pod.pod_id}{ARCHIVE_SUFFIX}"), copy.name
    assert copy.name[:8].isdigit() and copy.name[8] == "T"
    text = copy.read_bytes()
    assert text.startswith(lines), "the proxy's lines were not kept whole"
    last = text[len(lines) :].decode()
    assert last.endswith("\n") and last.count("\n") == 1, last
    assert ARCHIVED_MARK in last and pod.pod_id in last, last
    if os.name == "posix":
        assert copy.stat().st_mode & 0o777 == 0o600
        assert local.log_archive.stat().st_mode & 0o777 == 0o700


async def test_a_line_the_proxy_did_not_finish_stays_its_own_line(tmp_path: Path) -> None:
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    pod = fake_pod(local, b"t0 INFO listening on\nt1 WARNING cut mid-li")
    await local.terminate(pod.pod_id)
    [copy] = archived(local)
    out = copy.read_text().splitlines()
    assert out[1] == "t1 WARNING cut mid-li" and ARCHIVED_MARK in out[2], out


async def test_a_pod_without_a_proxy_log_leaves_nothing(tmp_path: Path) -> None:
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    pod = fake_pod(local, None)
    await local.terminate(pod.pod_id)
    assert not pod.dir.exists() and archived(local) == []


async def test_a_log_that_cannot_be_archived_keeps_its_directory(tmp_path: Path) -> None:
    blocked = tmp_path / "logs"
    blocked.write_text("a file where the archive directory should be")
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=blocked)
    pod = fake_pod(local, b"t0 INFO listening on\n")
    await local.terminate(pod.pod_id)
    assert (pod.dir / "proxy.log").exists(), "the log was lost with its directory"
    assert pod.pod_id not in local.pods


async def test_the_default_archive_is_beside_the_pods(tmp_path: Path) -> None:
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods")
    assert local.log_archive == tmp_path / "pods-proxy-logs"


# ------------------------------------------------------------------ retention


def fill(archive: Path, sizes: list[int]) -> list[Path]:
    """Files oldest first, named by time as the archive names them."""
    archive.mkdir(exist_ok=True)
    out = []
    for i, size in enumerate(sizes):
        p = archive / f"20261206T0000{i:02d}Z-local{i:012x}{ARCHIVE_SUFFIX}"
        p.write_bytes(b"x" * size)
        out.append(p)
    return out


def test_retention_keeps_the_newest_files_within_the_count(tmp_path: Path) -> None:
    files = fill(tmp_path, [10] * 6)
    (tmp_path / "notes.txt").write_text("not an archived log")
    deleted = prune_archive(tmp_path, max_files=4, max_bytes=10**6)
    assert sorted(deleted) == files[:2]
    assert sorted(tmp_path.glob(f"*{ARCHIVE_SUFFIX}")) == files[2:]
    assert (tmp_path / "notes.txt").exists()


def test_retention_keeps_the_newest_files_within_the_bytes(tmp_path: Path) -> None:
    files = fill(tmp_path, [40, 40, 40, 40])
    prune_archive(tmp_path, max_files=100, max_bytes=100)
    assert sorted(tmp_path.glob(f"*{ARCHIVE_SUFFIX}")) == files[2:]


def test_retention_never_deletes_the_newest_or_the_kept_file(tmp_path: Path) -> None:
    files = fill(tmp_path, [500, 500])
    assert prune_archive(tmp_path, keep=files[0], max_files=1, max_bytes=10) == []
    fill(tmp_path / "one", [500])
    assert prune_archive(tmp_path / "one", max_files=1, max_bytes=10) == []


# ------------------------------------------------------------------ the real proxy


def no_cert_line(text: str) -> bool:
    """A proxy line refusing a client without a certificate, as the runbook's marker
    search reads it: `TLS handshake with ... failed` naming the marker."""
    return any(HANDSHAKE_LINE in line and NO_CERT_MARKER in line for line in text.splitlines())


def local_manager(env: FakeServing, model: str | list[str], local: LocalServing) -> PoolManager:
    models = [model] if isinstance(model, str) else model
    config = serving_config(models, provider="local")
    manager = PoolManager(
        config,
        deployments={m: deployment(config, m) for m in models},
        provider=local,
        pod_exec=local.exec,
        redis=env.redis,
        database_url=env.database_url,
        leases=env.leases,
        pki=env.pki,
        ssh=env.ssh,
        bundle=env.bundle,
        clock=time.time,
        sleep=asyncio.sleep,
        admin_queue=env.admin_queue,
    )
    env.managers.append(manager)
    return manager


async def ready_replica(env: FakeServing, manager: PoolManager, model: str) -> Replica:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REAL_TIMEOUT_S
    while not (pool := await env.pool(model)).routable:
        assert loop.time() < deadline, f"{model} never became ready: {pool}"
        await env.wake(model)
        await manager.reconcile_once()
        await asyncio.wait_for(manager.wait_idle(), REAL_TIMEOUT_S)
        await asyncio.sleep(0.5)
    [replica] = pool.replicas
    return replica


async def wait_for(cond: object, what: str, timeout_s: float = REAL_TIMEOUT_S) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not cond():  # type: ignore[operator]
        assert asyncio.get_running_loop().time() < deadline, f"no {what} in {timeout_s} s"
        await asyncio.sleep(0.2)


@pytest.mark.postgres
@pytest.mark.redis
async def test_the_archived_copy_holds_the_start_line_and_the_last_line(
    env: FakeServing, tmp_path: Path
) -> None:
    model = unique_model_id()
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    try:
        manager = local_manager(env, model, local)
        await manager.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REAL_TIMEOUT_S
        while not (pool := await env.pool(model)).routable:
            assert loop.time() < deadline, f"{model} never became ready: {pool}"
            await env.wake(model)
            await manager.reconcile_once()
            await asyncio.wait_for(manager.wait_idle(), REAL_TIMEOUT_S)
            await asyncio.sleep(0.5)
        [replica] = pool.replicas
        [pod] = local.pods.values()
        log = pod.dir / "proxy.log"
        await wait_for(lambda: START_LINE in log.read_text(), "start line")

        # The last line before the termination: a client with no certificate, refused by
        # the proxy (B20's PEER_DID_NOT_RETURN_A_CERTIFICATE).
        no_cert = ssl.create_default_context(cafile=str(env.pki.ca_cert_path))
        async with httpx.AsyncClient(verify=no_cert, timeout=10, trust_env=False) as anon:
            with contextlib.suppress(httpx.HTTPError):
                await anon.get(
                    replica.url + "/health",
                    headers={"X-Loom-Pod-Token": replica.token},
                    extensions={"sni_hostname": replica.server_name},
                )
        await wait_for(lambda: no_cert_line(log.read_text()), "no-certificate line")
        before = log.read_bytes()  # every line up to the termination
    finally:
        await local.aclose()  # the manager's shutdown path (cli.py): every pod terminated

    assert not pod.dir.exists(), "the pod's directory stays"
    [copy] = archived(local)
    assert pod.pod_id in copy.name
    text = copy.read_bytes()
    assert text.startswith(before), "lines the proxy wrote before the termination are missing"
    lines = text.decode().splitlines()
    starts = [i for i, line in enumerate(lines) if START_LINE in line]
    shakes = [i for i, line in enumerate(lines) if no_cert_line(line)]
    assert starts and shakes, lines
    assert starts[0] < shakes[-1] < len(lines) - 1, lines
    # The runbook's marker search finds the proxy's refusal in the archived copy.
    assert any(NO_CERT_MARKER in lines[i] for i in shakes), lines
    # The manager's mark is the copy's last line, written after the proxy exited.
    assert ARCHIVED_MARK in lines[-1] and pod.pod_id in lines[-1], lines[-1]
    assert sum(ARCHIVED_MARK in line for line in lines) == 1


@pytest.mark.postgres
@pytest.mark.redis
async def test_the_shutdown_archives_every_pod_with_open_connections_in_time(
    env: FakeServing, tmp_path: Path
) -> None:
    """Two pods (the 8B and the 70B on the box), each proxy holding an open idle mTLS
    connection (the gateway's keep-alive, 60 s since PR #72) that delays its exit: the
    shutdown path archives both, inside the budget compose's grace period leaves."""
    models = [unique_model_id(), unique_model_id()]
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    writers: list[asyncio.StreamWriter] = []
    try:
        manager = local_manager(env, models, local)
        await manager.start()
        replicas = [await ready_replica(env, manager, m) for m in models]
        pods = list(local.pods.values())
        assert len(pods) == 2, pods
        for pod in pods:
            log = pod.dir / "proxy.log"
            await wait_for(lambda log=log: START_LINE in log.read_text(), "start line")
        for replica in replicas:
            host, port = replica.url.removeprefix("https://").rsplit(":", 1)
            _, writer = await asyncio.open_connection(
                host,
                int(port),
                ssl=env.pki.client_ssl_context(),
                server_hostname=replica.server_name,
            )
            writers.append(writer)  # handshake done, no request: idle, as keep-alive is
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(local.aclose(), ACLOSE_BUDGET_S)
        took = loop.time() - started
    finally:
        await local.aclose()
        for writer in writers:
            writer.transport.abort()

    assert took < ACLOSE_BUDGET_S, took
    copies = archived(local)
    assert sorted(c.name.split("-")[1] for c in copies) == sorted(p.pod_id for p in pods)
    for copy in copies:
        lines = copy.read_text().splitlines()
        assert any(START_LINE in line for line in lines), lines
        assert ARCHIVED_MARK in lines[-1], lines[-1]
    assert not any(p.dir.exists() for p in pods)


def sigterm_ignoring_process() -> subprocess.Popen[bytes]:
    """A child that ignores SIGTERM (a proxy stuck in its close): only SIGKILL ends it."""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(120)\n",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline() == b"ready\n"  # the handler is in place
    proc.stdout.close()
    return proc


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM is TerminateProcess on Windows")
async def test_aclose_stops_every_pod_at_once(tmp_path: Path) -> None:
    """Three pods whose proxy and engine both ignore SIGTERM: one at a time that is six
    5 s waits (30 s, past the grace period's budget); at once it is one."""
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    pods = [fake_pod(local, b"t0 INFO listening on\n") for _ in range(3)]
    procs = []
    try:
        for pod in pods:
            pod.proxy, pod.engine = sigterm_ignoring_process(), sigterm_ignoring_process()
            procs += [pod.proxy, pod.engine]
        started = time.monotonic()
        await local.aclose()
        took = time.monotonic() - started
    finally:
        for proc in procs:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            proc.wait(5)

    assert 4.5 < took < 15, f"aclose took {took:.1f} s"  # one 5 s grace, then SIGKILL
    assert all(proc.returncode is not None for proc in procs)
    copies = archived(local)
    assert len(copies) == 3
    for copy in copies:
        last = copy.read_text().splitlines()[-1]
        assert ARCHIVED_MARK in last and "proxy exit code -9" in last, last


# ------------------------------------------------------------------ leftovers


def test_leftover_pod_directories_are_archived_as_not_stopped(tmp_path: Path) -> None:
    """A manager SIGKILLed before its shutdown archived its pods: the next one keeps their
    logs, marked so they are never read as complete."""
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")
    own = fake_pod(local, b"t0 INFO listening on\n")  # this manager's live pod
    left = tmp_path / "pods" / "local0123456789ab"
    left.mkdir()
    lines = b"t0 INFO listening on\nt1 WARNING TLS handshake with 1.2.3.4 failed\n"
    (left / "proxy.log").write_bytes(lines)
    no_log = tmp_path / "pods" / "localba9876543210"
    no_log.mkdir()

    assert local.archive_leftovers() == 1

    assert not left.exists()
    assert (own.dir / "proxy.log").exists(), "a live pod's log was moved"
    assert no_log.exists()
    [copy] = archived(local)
    assert copy.name.endswith(f"Z-{left.name}{ARCHIVE_SUFFIX}"), copy.name
    text = copy.read_bytes()
    assert text.startswith(lines)
    last = text[len(lines) :].decode()
    assert LEFTOVER_MARK in last and left.name in last, last
    assert ARCHIVED_MARK not in text.decode()


def test_leftovers_without_a_pods_directory(tmp_path: Path) -> None:
    local = LocalServing(cold_start_s=0, root=tmp_path / "none", log_archive=tmp_path / "logs")
    assert local.archive_leftovers() == 0 and archived(local) == []
