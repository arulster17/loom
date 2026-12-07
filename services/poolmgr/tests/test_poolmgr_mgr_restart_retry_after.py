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
- a model with no pod to adopt keeps `cold` with the cold-start estimate;
- every pod to adopt is marked before any other row is failed (each failure publishes its
  model), so an older failed row never publishes `cold` while a `ready` pod waits;
- one adoption has `ADOPTION_DEADLINE_S` in all: past it the pod is failed and the model
  says `cold` (so clients hear 15 s for a bounded time), and each adoption's time is logged
  and observed in `loom_poolmgr_adoption_seconds`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

import psycopg
import pytest
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    serving_config,
    tick,
    unique_model_id,
)
from poolmgr_faults import BootstrapSpy

import loom_poolmgr.manager as manager_mod
from loom_bench.providers.runpod_ssh import ExecResult
from loom_platform.db import libpq_url
from loom_platform.pool import REASON_ADOPTING, PoolState, wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import ADOPTING_RETRY_AFTER_S, ADOPTION_DEADLINE_S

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


def test_the_adoption_deadline_bounds_the_short_retry_after() -> None:
    """Clients hear 15 s for at most one adoption deadline: well under C19's 240 s, and no
    shorter than the hint itself or the probe's own timeout."""
    assert manager_mod.PROBE_TIMEOUT_S < ADOPTION_DEADLINE_S <= 120
    assert ADOPTING_RETRY_AFTER_S < ADOPTION_DEADLINE_S


def adoption_count(manager: manager_mod.PoolManager, model: str, result: str) -> float:
    value = manager.metrics.registry.get_sample_value(
        "loom_poolmgr_adoption_seconds_count", {"model": model, "result": result}
    )
    return 0.0 if value is None else value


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
    assert adoption_count(second, model, "ok") == 1
    assert adoption_count(second, model, "failed") == 0


async def test_adoption_time_is_logged(env: FakeServing, caplog: pytest.LogCaptureFixture) -> None:
    """`adopted pod <id> (<model>) in <s> s`: the time M4 C19 reads per restart step."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    caplog.set_level(logging.INFO, logger="loom_poolmgr.manager")
    second = env.manager(config)
    await second.start()
    pattern = re.compile(
        rf"adopted pod {re.escape(pod.pod_id)} \({re.escape(model)}\) in \d+\.\d s"
    )
    assert any(pattern.fullmatch(r.getMessage()) for r in caplog.records), [
        r.getMessage() for r in caplog.records if "adopted" in r.getMessage()
    ]


async def test_an_older_failed_row_never_publishes_cold_while_a_ready_pod_waits(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two rows of one 70B-sized model (`max_replicas: 2`): an older `bootstrapping` row
    (failed at the restart, which publishes its model) and a newer `ready` one to adopt.
    No pool-hash write of the model during `start()` says `cold` or carries the 450 s
    estimate: the ready pod is marked `adopting` before the older row is failed."""
    model = unique_model_id("llama-3.3-70b")
    config = serving_config(
        {model: {"min_replicas": 2, "max_replicas": 2, "cold_start_estimate_s": COLD_70B_S}}
    )
    first = env.manager(config)
    await first.start()
    for _ in range(10):
        await env.wake(model)
        await tick(first, env.clock, advance=1)
        pool = await env.pool(model)
        if pool.routable and len(pool.replicas) == 2:
            break
    else:
        raise AssertionError(f"{model} never got two ready replicas: {await env.pool(model)}")
    await first.stop()
    await env.redis.delete(wake_key(model))
    older, newer = await env.rows(model)
    assert older["state"] == newer["state"] == "ready"
    async with await psycopg.AsyncConnection.connect(
        libpq_url(env.database_url), autocommit=True
    ) as conn:
        await conn.execute(
            "UPDATE serving_pods SET state = 'bootstrapping' WHERE id = %s", (older["id"],)
        )

    writes: list[PoolState] = []
    set_pool = manager_mod.set_pool

    async def recording(redis: object, state: PoolState) -> None:
        if state.model_id == model:
            writes.append(state)
        await set_pool(redis, state)  # type: ignore[arg-type]

    monkeypatch.setattr(manager_mod, "set_pool", recording)
    second = env.manager(config)
    await second.start()
    ready_at = next((i for i, w in enumerate(writes) if w.state == "ready"), None)
    assert ready_at, f"no adopting write before the pod was ready: {writes}"
    for state in writes[:ready_at]:
        assert state.state != "cold" and state.retry_after_s != COLD_70B_S, writes
        assert is_adopting(state), f"mid-adoption the pool said {state}"
    for state in writes[ready_at:]:
        assert state.state == "ready" and [r.id for r in state.replicas] == [newer["pod_id"]]
    assert older["pod_id"] not in env.runpod.pods
    assert not await env.redis.exists(wake_key(model))


async def test_an_adoption_past_its_deadline_fails_the_pod(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-key that hangs: the short Retry-After lasts only until the adoption deadline
    (shortened here), then the pod is failed and the model says `cold` with its estimate."""
    model = unique_model_id()
    config = serving_config({model: {"cold_start_estimate_s": COLD_70B_S}})
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()

    async def hang(pod: FakePod, script: str, files: dict[str, bytes]) -> ExecResult:
        await asyncio.sleep(60)
        raise AssertionError("the adoption deadline did not end the re-key")

    env.pods._bootstrap = hang  # type: ignore[method-assign]
    monkeypatch.setattr(manager_mod, "ADOPTION_DEADLINE_S", 0.5)
    second = env.manager(config)
    t0 = time.monotonic()
    await second.start()
    assert time.monotonic() - t0 < 30
    assert pod.pod_id not in env.runpod.pods
    (row,) = await env.rows(model)
    assert row["state"] in ("failed", "terminated")
    assert "not done within" in row["failure"], row["failure"]
    pool = await env.pool(model)
    assert (pool.state, pool.retry_after_s, pool.reason) == ("cold", COLD_70B_S, None)
    assert adoption_count(second, model, "failed") == 1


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
