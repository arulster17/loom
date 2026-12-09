"""The local backend's engine log outlives the pod, as its proxy log does (M4 decision D2,
2026-12-09: a pod's engine log is archived the same way, the same place, the same naming
and retention; `loom_poolmgr.local`, `loom_poolmgr.podlogs`).

- `terminate` moves `engine.log` beside `proxy.log`, as `<UTC>Z-<pod id>-engine.log`,
  ended by `ENGINE_ARCHIVED_MARK` with the engine's exit code; the proxy log is
  unchanged (`test_poolmgr_b20_proxy_log_archive.py`).
- A pod directory a killed manager left: both logs archived, the engine's ended by
  `ENGINE_LEFTOVER_MARK`, never `ENGINE_ARCHIVED_MARK`.
- An engine log that cannot be archived keeps the pod's directory; the next manager
  finishes a directory left half archived (its engine.log alone).
- Retention per kind: engine logs never push out proxy logs.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from loom_poolmgr.local import (
    ARCHIVE_SUFFIX,
    ARCHIVED_MARK,
    ENGINE_ARCHIVED_MARK,
    ENGINE_LEFTOVER_MARK,
    ENGINE_SUFFIX,
    LocalServing,
    _LocalPod,
)


def fake_pod(local: LocalServing, *, proxy: bytes | None, engine: bytes | None) -> _LocalPod:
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
    if proxy is not None:
        (pod.dir / "proxy.log").write_bytes(proxy)
    if engine is not None:
        (pod.dir / "engine.log").write_bytes(engine)
    local.pods[pod_id] = pod
    return pod


def local_serving(tmp_path: Path) -> LocalServing:
    return LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=tmp_path / "logs")


async def test_terminate_archives_the_engine_log_beside_the_proxy_log(tmp_path: Path) -> None:
    local = local_serving(tmp_path)
    engine = b"INFO: Uvicorn running on http://127.0.0.1:1\nINFO: GET /metrics 200\n"
    pod = fake_pod(local, proxy=b"t0 INFO listening on\n", engine=engine)
    await local.terminate(pod.pod_id)

    assert not pod.dir.exists()
    [copy] = sorted(local.log_archive.glob(f"*{ENGINE_SUFFIX}"))
    assert copy.name.endswith(f"Z-{pod.pod_id}{ENGINE_SUFFIX}") and copy.name[8] == "T"
    text = copy.read_bytes()
    assert text.startswith(engine)
    last = text[len(engine) :].decode()
    assert last.count("\n") == 1 and ENGINE_ARCHIVED_MARK in last
    assert "engine exit code None" in last and pod.pod_id in last
    [proxy] = sorted(local.log_archive.glob(f"*{ARCHIVE_SUFFIX}"))
    assert ARCHIVED_MARK in proxy.read_text().splitlines()[-1]
    if os.name == "posix":
        assert copy.stat().st_mode & 0o777 == 0o600


async def test_an_engine_log_without_a_proxy_log_is_archived_alone(tmp_path: Path) -> None:
    local = local_serving(tmp_path)
    pod = fake_pod(local, proxy=None, engine=b"engine\n")
    await local.terminate(pod.pod_id)
    assert not pod.dir.exists()
    assert len(list(local.log_archive.glob(f"*{ENGINE_SUFFIX}"))) == 1
    assert list(local.log_archive.glob(f"*{ARCHIVE_SUFFIX}")) == []


async def test_an_engine_log_that_cannot_be_archived_keeps_the_directory(
    tmp_path: Path,
) -> None:
    blocked = tmp_path / "logs"
    blocked.write_text("a file where the archive directory should be")
    local = LocalServing(cold_start_s=0, root=tmp_path / "pods", log_archive=blocked)
    pod = fake_pod(local, proxy=None, engine=b"engine\n")
    await local.terminate(pod.pod_id)
    assert (pod.dir / "engine.log").exists(), "the engine log was lost with its directory"


def test_leftover_engine_logs_are_archived_as_not_stopped(tmp_path: Path) -> None:
    local = local_serving(tmp_path)
    left = tmp_path / "pods" / "local0123456789ab"
    left.mkdir(parents=True)
    (left / "proxy.log").write_bytes(b"t0 INFO listening on\n")
    (left / "engine.log").write_bytes(b"INFO: started\n")
    assert local.archive_leftovers() == 1
    assert not left.exists()
    [copy] = sorted(local.log_archive.glob(f"*{ENGINE_SUFFIX}"))
    text = copy.read_text()
    assert text.startswith("INFO: started\n")
    assert ENGINE_LEFTOVER_MARK in text.splitlines()[-1] and ENGINE_ARCHIVED_MARK not in text


def test_a_half_archived_leftover_directory_is_finished(tmp_path: Path) -> None:
    """A directory whose proxy.log an earlier pass archived but whose engine.log it could
    not: the next manager archives the engine log and removes the directory."""
    local = local_serving(tmp_path)
    left = tmp_path / "pods" / "local0123456789ac"
    left.mkdir(parents=True)
    (left / "engine.log").write_bytes(b"INFO: started\n")
    assert local.archive_leftovers() == 1
    assert not left.exists()
    [copy] = sorted(local.log_archive.glob(f"*{ENGINE_SUFFIX}"))
    assert ENGINE_LEFTOVER_MARK in copy.read_text().splitlines()[-1]
    assert list(local.log_archive.glob(f"*{ARCHIVE_SUFFIX}")) == []


def test_a_leftover_directory_without_either_log_is_left_alone(tmp_path: Path) -> None:
    local = local_serving(tmp_path)
    left = tmp_path / "pods" / "local0123456789ad"
    left.mkdir(parents=True)
    assert local.archive_leftovers() == 0
    assert left.exists()


async def test_engine_logs_never_push_out_proxy_logs(tmp_path: Path) -> None:
    """Retention counts each kind on its own: 3 pods' logs, 2 files a kind allowed by
    count, leave 2 of each."""
    local = local_serving(tmp_path)
    local.log_archive.mkdir(mode=0o700)
    for i in range(3):
        for suffix in (ARCHIVE_SUFFIX, ENGINE_SUFFIX):
            (local.log_archive / f"2026120{i}T000000Z-local{i:012x}{suffix}").write_bytes(b"x")
    from loom_poolmgr import podlogs

    podlogs.prune_archive(local.log_archive, max_files=2, suffix=ENGINE_SUFFIX)
    podlogs.prune_archive(local.log_archive, max_files=2, suffix=ARCHIVE_SUFFIX)
    assert len(list(local.log_archive.glob(f"*{ENGINE_SUFFIX}"))) == 2
    assert len(list(local.log_archive.glob(f"*{ARCHIVE_SUFFIX}"))) == 2
