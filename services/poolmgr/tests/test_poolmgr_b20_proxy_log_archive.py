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
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import ssl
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

from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.local import (
    ARCHIVE_SUFFIX,
    ARCHIVED_MARK,
    LocalServing,
    _LocalPod,
    prune_archive,
)
from loom_poolmgr.manager import PoolManager

REAL_TIMEOUT_S = 90.0
START_LINE = "listening on"
HANDSHAKE_LINE = "TLS handshake with"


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


def local_manager(env: FakeServing, model: str, local: LocalServing) -> PoolManager:
    config = serving_config([model], provider="local")
    manager = PoolManager(
        config,
        deployments={model: deployment(config, model)},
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
        await wait_for(lambda: HANDSHAKE_LINE in log.read_text(), "handshake line")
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
    shakes = [i for i, line in enumerate(lines) if HANDSHAKE_LINE in line]
    assert starts and shakes, lines
    assert starts[0] < shakes[-1] < len(lines) - 1, lines
    # The manager's mark is the copy's last line, written after the proxy exited.
    assert ARCHIVED_MARK in lines[-1] and pod.pod_id in lines[-1], lines[-1]
    assert sum(ARCHIVED_MARK in line for line in lines) == 1
