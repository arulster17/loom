"""What a restarted manager tells clients while it adopts running pods (PR #82's review,
2026-12-06; docs/phase1-contracts.md §10; docs/m4-1-ca-rollover-spec.md "Non-goals").

A recreated manager takes every replica out of the pool hash before it re-keys the pods.
Until then a model said `cold` with its `cold_start_estimate_s` (450 s for the 70B), so
the gateway's 503s told clients to wait 7.5 minutes for a pod back in seconds. Now:

- from the first publish until a model's pod is adopted, the model says `warming` with
  reason `adopting` and `ADOPTING_RETRY_AFTER_S` (15 s), through the re-key, the lease,
  the health check and the probe, and before any hold;
- each model is published as soon as its own pod is adopted (not after every pod of
  every model);
- a pod whose adoption fails is failed, and its model says `cold` with the cold-start
  estimate (true then: a new pod is a real cold start);
- a model with no pod to adopt keeps `cold` with the cold-start estimate.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    serving_config,
    unique_model_id,
)
from poolmgr_faults import BootstrapSpy

from loom_bench.providers.runpod_ssh import ExecResult
from loom_platform.pool import REASON_ADOPTING, PoolState, wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import ADOPTING_RETRY_AFTER_S

COLD_70B_S = 450  # the 70B's cold_start_estimate_s in config/serving.yaml
DOC = Path(__file__).resolve().parents[3] / "docs" / "phase1-contracts.md"


def is_adopting(pool: PoolState) -> bool:
    return (
        pool.state == "warming"
        and pool.reason == REASON_ADOPTING
        and pool.retry_after_s == ADOPTING_RETRY_AFTER_S
        and pool.replicas == ()
    )


def test_the_adopting_retry_after_is_short() -> None:
    """Under M4 C19's 240 s limit with room, and not 0 (a client must wait a moment)."""
    assert 1 <= ADOPTING_RETRY_AFTER_S <= 30


async def test_restart_says_adopting_with_a_short_retry_after_through_adoption(
    env: FakeServing,
) -> None:
    """From the new manager's first publish to the pod's adoption the 70B-sized model says
    `warming` / `adopting` / 15 s, before the re-key and after the proxy reloads (the
    lease, health check and probe still to come), never `cold` / 450 s."""
    model = unique_model_id("llama-3.3-70b")
    config = serving_config({model: {"cold_start_estimate_s": COLD_70B_S}})
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await env.redis.delete(wake_key(model))
    await first.stop()
    # While no manager runs, the hash keeps the last state: the pod stays routed.
    assert [r.id for r in (await env.pool(model)).replicas] == [pod.pod_id]

    spy = BootstrapSpy(env, model)
    second = env.manager(config)
    await second.start()
    assert spy.before and spy.after, "adoption did not re-key the pod"
    for _, pool in spy.before + spy.after:
        assert is_adopting(pool), f"mid-adoption the pool said {pool}"
    pool = await env.pool(model)
    assert pool.state == "ready" and [r.id for r in pool.replicas] == [pod.pod_id]
    assert pool.reason is None, "the adopting reason outlived the adoption"
    # A 503 during adoption must not start a second pod: `warming` asks for no wake.
    assert not await env.redis.exists(wake_key(model))
    assert len(env.runpod.creates()) == 1


async def test_a_hold_does_not_hide_adoption(env: FakeServing) -> None:
    """A hold recomputed at the restart (here `crash_loop`) does not turn the adoption
    window into `unavailable` / 300 s: the pod will be routed whatever the hold says."""
    model = unique_model_id()
    config = serving_config({model: {"cold_start_estimate_s": COLD_70B_S}})
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()

    spy = BootstrapSpy(env, model)
    second = env.manager(config)
    load_holds = second._load_holds

    async def with_a_hold(now: float) -> None:
        await load_holds(now)
        second._holds[model] = "crash_loop"

    second._load_holds = with_a_hold  # type: ignore[method-assign]
    await second.start()
    assert spy.before
    for _, pool in spy.before + spy.after:
        assert is_adopting(pool), f"mid-adoption the pool said {pool}"
    pool = await env.pool(model)
    assert pool.state == "ready" and [r.id for r in pool.replicas] == [pod.pod_id]


async def test_failed_adoption_falls_back_to_the_cold_start_estimate(env: FakeServing) -> None:
    """The re-key fails: `adopting` until then, and once the pod is failed the model says
    `cold` with its cold-start estimate (a new pod is a real cold start)."""
    model = unique_model_id()
    config = serving_config({model: {"cold_start_estimate_s": COLD_70B_S}})
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    pod.behaviour.fail_bootstrap = True

    spy = BootstrapSpy(env, model)
    second = env.manager(config)
    await second.start()
    assert spy.before and all(is_adopting(pool) for _, pool in spy.before)
    assert pod.pod_id not in env.runpod.pods
    pool = await env.pool(model)
    assert (pool.state, pool.retry_after_s, pool.reason, pool.replicas) == (
        "cold",
        COLD_70B_S,
        None,
        (),
    )


async def test_a_restart_with_no_pod_keeps_the_cold_start_estimate(env: FakeServing) -> None:
    """A true cold pool: nothing to adopt, so `cold` with the cold-start estimate."""
    model = unique_model_id()
    config = serving_config({model: {"cold_start_estimate_s": COLD_70B_S}})
    first = env.manager(config)
    await first.start()
    await first.stop()
    second = env.manager(config)
    await second.start()
    pool = await env.pool(model)
    assert (pool.state, pool.retry_after_s, pool.reason) == ("cold", COLD_70B_S, None)


async def test_each_model_is_published_once_its_own_pod_is_adopted(env: FakeServing) -> None:
    """Model `slow`'s re-key waits until model `fast` is routable again: `fast` is
    published as its own adoption ends, not after every pod of every model, while `slow`
    still says `adopting`."""
    fast, slow = unique_model_id(), unique_model_id("llama-3.3-70b")
    config = serving_config(
        {fast: {"cold_start_estimate_s": 240}, slow: {"cold_start_estimate_s": COLD_70B_S}}
    )
    first = env.manager(config)
    await first.start()
    await bring_up(env, first, fast)
    slow_pod = await bring_up(env, first, slow)
    await first.stop()

    seen: dict[str, PoolState] = {}
    orig = env.pods._bootstrap

    async def bootstrap(pod: FakePod, script: str, files: dict[str, bytes]) -> ExecResult:
        if pod.pod_id == slow_pod.pod_id:
            # Real time (the fake clock does not move here); generous for a loaded runner.
            deadline = time.monotonic() + 30
            for _ in range(100_000):
                if (await env.pool(fast)).routable or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.01)
            seen["fast"] = await env.pool(fast)
            seen["slow"] = await env.pool(slow)
        return await orig(pod, script, files)

    env.pods._bootstrap = bootstrap  # type: ignore[method-assign]
    second = env.manager(config)
    await second.start()
    assert seen["fast"].routable, f"{fast} waited for {slow}'s adoption: {seen['fast']}"
    assert is_adopting(seen["slow"]), seen["slow"]
    assert (await env.pool(slow)).routable


def test_contracts_doc_names_the_adopting_state() -> None:
    """docs/phase1-contracts.md §10's writer table has the row this file tests."""
    text = DOC.read_text(encoding="utf-8")
    m = re.search(r"^## 10\. .*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert m
    rows = [
        line
        for line in m.group(0).splitlines()
        if line.startswith("|") and f"`{REASON_ADOPTING}`" in line and "`warming`" in line
    ]
    assert rows, "no §10 row for warming / adopting"
    assert any(f"{ADOPTING_RETRY_AFTER_S}" in line for line in rows)
