"""The manager fetches a reachable pod's logs before it terminates it (M4 decision D2,
2026-12-09; `PoolManager(pod_log_archive=...)`, `loom_poolmgr.podlogs`).

- A drain: one fetch, before the termination; the archive holds the pod's engine log and
  sampler lines, each ended by the manager's mark; then the pod is terminated as before.
- The fetch is a task the tick never waits for: while it is held the tick returns, the pod
  stays out of routing and is not terminated; released, the next tick terminates it.
- A fetch that fails (ssh 255) is logged and the pod is terminated anyway, once.
- A pod RunPod lost is never fetched (it cannot be reached): terminated as before.
- Without an archive (the default, and the local backend) nothing is fetched.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    serving_config,
    step,
    tick,
    unique_model_id,
    wait_until,
)

from loom_platform.pool import wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr import podlogs
from loom_poolmgr.manager import PoolManager

WAIT_S = 30.0  # a bound for a broken fetch; each wait ends on what it waits for


async def row_of(env: FakeServing, pod: FakePod) -> dict[str, Any]:
    (row,) = [r for r in await env.rows(pod.model) if r["pod_name"] == pod.name]
    return row


def fetches(env: FakeServing, pod: FakePod) -> int:
    return len(env.pods.scripts("pod_logs", pod.pod_id))


async def ready(
    env: FakeServing, archive: Path | None, **behaviour: Any
) -> tuple[PoolManager, FakePod]:
    model = unique_model_id()
    for k, v in behaviour.items():
        setattr(env.pods.behaviour, k, v)
    config = serving_config([model], health={"progress_stall_s": 600})
    manager = env.manager(config, pod_log_archive=archive)
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.redis.delete(wake_key(model))
    return manager, pod


def logs_task(manager: PoolManager, pod: FakePod) -> asyncio.Task[None] | None:
    """The manager's fetch of `pod`'s logs, once started (None: not started, or the row
    is gone)."""
    for p in manager._pods.values():
        if p.pod_id == pod.pod_id:
            return p.logs_task
    return None


async def fetch_ended(manager: PoolManager, pod: FakePod) -> None:
    """Wait for the fetch task itself (no real time is assumed): its SSH answer, the
    archive written in a thread."""
    task = logs_task(manager, pod)
    if task is not None and not task.done():
        await asyncio.wait({task}, timeout=WAIT_S)
        assert task.done(), f"the log fetch of {pod.pod_id} did not end in {WAIT_S} s"


async def drain_until_gone(env: FakeServing, manager: PoolManager, pod: FakePod) -> None:
    await env.admin({"op": "drain", "pod_id": pod.pod_id})
    for _ in range(30):
        await step(manager, env.clock, advance=1)
        await fetch_ended(manager, pod)  # started by this tick: the next one terminates
        if not env.runpod.has(pod.pod_id):
            return
    raise AssertionError(f"pod {pod.pod_id} was never terminated")


async def test_a_drained_pod_s_logs_are_archived_before_its_termination(
    env: FakeServing, tmp_path: Path
) -> None:
    archive = tmp_path / "pod-logs"
    manager, pod = await ready(env, archive)
    await drain_until_gone(env, manager, pod)
    assert fetches(env, pod) == 1
    # The fetch came before the termination: a terminated fake pod answers ssh 255, and
    # nothing would have been archived.
    assert env.runpod.terminate_requests(pod.pod_id) >= 1
    engine = sorted(archive.glob(f"*Z-{pod.pod_id}{podlogs.ENGINE_SUFFIX}"))
    stats = sorted(archive.glob(f"*Z-{pod.pod_id}{podlogs.PODSTATS_SUFFIX}"))
    assert len(engine) == 1 and len(stats) == 1, sorted(p.name for p in archive.iterdir())
    lines = engine[0].read_text().splitlines()
    assert lines[0] == "INFO engine up"
    assert "fetched over SSH (before its termination by admin" in lines[-1]
    assert "not known to be complete" in lines[-1]
    assert stats[0].read_text().splitlines()[0] == '{"kind":"s"}'
    row = await row_of(env, pod)
    assert row["state"] == "terminated" and row["terminated_by"] == "admin"


async def test_a_held_fetch_never_holds_the_tick_and_delays_only_that_termination(
    env: FakeServing, tmp_path: Path
) -> None:
    manager, pod = await ready(env, tmp_path / "pod-logs", logs="hold")
    await env.admin({"op": "drain", "pod_id": pod.pod_id})
    for _ in range(10):
        await step(manager, env.clock, advance=1)  # each tick returns: nothing waits
        if logs_task(manager, pod) is not None:
            break
    task = logs_task(manager, pod)
    assert task is not None
    # The fetch reaches the pod and is held there (the fake waits for `release_logs`).
    await wait_until(lambda: fetches(env, pod) == 1, timeout_s=WAIT_S)
    for _ in range(3):
        await step(manager, env.clock, advance=1)
    assert not task.done()
    assert env.runpod.has(pod.pod_id) and env.runpod.terminate_requests(pod.pod_id) == 0
    assert not any(r.id == pod.pod_id for r in (await env.pool(pod.model)).replicas)
    assert (await row_of(env, pod))["state"] == "draining"
    env.pods.release_logs(pod.pod_id)
    await fetch_ended(manager, pod)
    for _ in range(10):
        await step(manager, env.clock, advance=1)
        if not env.runpod.has(pod.pod_id):
            break
    assert not env.runpod.has(pod.pod_id)
    assert fetches(env, pod) == 1  # once, never again on the later ticks


async def test_a_failed_fetch_is_logged_and_the_pod_terminated_anyway(
    env: FakeServing, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="loom_poolmgr.manager")
    archive = tmp_path / "pod-logs"
    manager, pod = await ready(env, archive, logs="fail")
    await drain_until_gone(env, manager, pod)
    assert fetches(env, pod) == 1
    assert not archive.exists() or not list(archive.iterdir())
    assert any(
        r.getMessage().startswith(f"pod {pod.pod_id}: logs not fetched (ssh exit 255)")
        for r in caplog.records
    )
    assert (await row_of(env, pod))["state"] == "terminated"


async def test_a_pod_runpod_lost_is_never_fetched(env: FakeServing, tmp_path: Path) -> None:
    manager, pod = await ready(env, tmp_path / "pod-logs")
    env.runpod.remove_pod(pod.pod_id)  # gone from RunPod's side
    for _ in range(10):
        await tick(manager, env.clock, advance=5)
        if (await row_of(env, pod))["state"] == "terminated":
            break
    row = await row_of(env, pod)
    assert row["state"] == "terminated" and row["terminated_by"] == "runpod"
    assert fetches(env, pod) == 0


async def test_without_an_archive_nothing_is_fetched(env: FakeServing) -> None:
    manager, pod = await ready(env, None)
    await drain_until_gone(env, manager, pod)
    assert fetches(env, pod) == 0
    assert (await row_of(env, pod))["state"] == "terminated"
