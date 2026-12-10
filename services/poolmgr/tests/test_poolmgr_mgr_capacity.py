"""No capacity, price refusal and ambiguous creates (docs/phase1-m2-spec.md §13 items 12
and 13; §5 "Create"; §7 rows `no_capacity`, `price_too_high` and `warming` in their
order; §11 `reset`).

Backoff in these tests: `capacity.backoff_s: [10, 20, 40]` (§11: the configured one); ticks
every fake second, so an attempt's time is exact to the second.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Awaitable, Callable

import httpx
import pytest
from poolmgr_fakes import (
    FakeServing,
    drive,
    env_fixture,  # noqa: F401
    serving_config,
    settle,
    step,
    tick,
    unique_model_id,
    wait_until,
)
from redis.asyncio import Redis

import loom_poolmgr.manager as manager_module
from loom_bench.providers.runpod_fake import GRAPHQL_PATH, rest_path
from loom_platform.pool import PoolState, wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import PoolManager

NO_CAPACITY = "There are no instances currently available"


def no_capacity(env: FakeServing, how: str) -> None:
    """RunPod answers no capacity: no US datacenter lists stock, or the create is refused
    with a v2 capacity 400 (`RunpodApiError.no_capacity`, docs/runpod-v2-migration-spec.md
    D2)."""
    if how == "stock":
        env.runpod.stock = [["EUR-IS-2"]]
    else:
        env.runpod.fail[("POST", rest_path("/pods"))] = [(400, NO_CAPACITY)] * 50


async def attempts(env: FakeServing, model: str) -> list[float]:
    """When each create attempt was made: one serving_pods row each (written before
    RunPod is called), at the fake clock."""
    return [r["created_at"].timestamp() for r in await env.rows(model)]


async def run_ticks(
    env: FakeServing, manager: PoolManager, model: str, seconds: int, *, wake: bool
) -> None:
    for _ in range(seconds):
        if wake:
            await env.wake(model)
        await tick(manager, env.clock, advance=1)


async def ready_within(env: FakeServing, manager: PoolManager, model: str, ticks: int) -> bool:
    for _ in range(ticks):
        await env.wake(model)
        await tick(manager, env.clock, advance=1)
        if (await env.pool(model)).routable:
            return True
    return False


@pytest.mark.parametrize("how", ["stock", "refused"])
async def test_no_capacity_backs_off_while_woken(env: FakeServing, how: str) -> None:
    """Item 12: `unavailable` / `no_capacity` with the next backoff step as Retry-After;
    retries on `backoff_s` only while the wake key lives; a later wake retries again; no
    other GPU type is ever requested."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    no_capacity(env, how)
    await env.wake(model)
    t0 = env.clock()
    await tick(manager, env.clock)

    rows = await env.rows(model)
    assert len(rows) == 1
    assert rows[0]["state"] == "terminated" and rows[0]["failure"] == "no_capacity"
    pool = await env.pool(model)
    assert (pool.state, pool.reason, pool.retry_after_s) == ("unavailable", "no_capacity", 10)

    retry_after: dict[int, int] = {}
    for _ in range(75):
        await env.wake(model)
        await tick(manager, env.clock, advance=1)
        n = len(await env.rows(model))
        retry_after.setdefault(n, (await env.pool(model)).retry_after_s)
    offsets = [round(t - t0) for t in await attempts(env, model)]
    assert offsets == [0, 10, 30, 70], offsets
    # After attempt n the pool says how long until attempt n + 1 (the last step repeats).
    assert retry_after == {1: 10, 2: 20, 3: 40, 4: 40}, retry_after
    for row in await env.rows(model):
        assert row["state"] == "terminated" and row["failure"] == "no_capacity"

    # The wake key expires: no more attempts, however long.
    await env.redis.delete(wake_key(model))
    await run_ticks(env, manager, model, 90, wake=False)
    assert len(await env.rows(model)) == 4
    pool = await env.pool(model)
    assert pool.state == "unavailable" and pool.reason == "no_capacity"

    # A later wake retries (within one backoff step).
    await run_ticks(env, manager, model, 41, wake=True)
    assert len(await env.rows(model)) >= 5

    # v2's create body names its one GPU type in `gpu.id` (v1's was the list `gpuTypeIds`).
    gpu_types = {body["gpu"]["id"] for body in env.runpod.creates()}
    assert gpu_types <= {"NVIDIA L40S"}
    if how == "stock":
        assert env.runpod.creates() == []
    assert env.runpod.snapshot() == []


# The pool hash after a settled attempt (the cause of the CI failure that got the test above
# deleted in 81d4e21: run 44883606259, `[stock]`, `{..., 4: 60}`). A tick computes the
# pool while its create is in flight (`warming`) and writes it; the create's task fails
# for capacity and writes `no_capacity`. Whatever the order of the two, the last write
# must be the state after both, or a stale `warming` stays until the next tick (15 s in
# production).

# Real seconds. The held write first waits for the failed create's publish to start (the
# create task calling `_publish`: the worker thread and the row's update are behind it, so
# this wait is long and its length is not what the test measures), then HOLD_S for that
# publish's write: on the old code that is one Redis write, well inside HOLD_S under any
# load, so the race shows however slow the create; with the fix it never comes while the
# hold lasts.
CREATE_PUBLISH_S = 60.0
HOLD_S = 3.0

SetPool = Callable[[Redis, PoolState], Awaitable[None]]


def gate_the_attempt(
    env: FakeServing, how: str, monkeypatch: pytest.MonkeyPatch
) -> threading.Event:
    """Hold the next capacity answer in RunPod's worker thread until the returned event is
    set: the GraphQL `dataCenters` stock query ("stock"), or the POST that is refused with
    the v2 capacity 400 ("refused"). Call before `env.manager()` (its provider binds
    `env.runpod.handle`)."""
    gate = threading.Event()
    if how == "refused":
        env.runpod.create_gate = gate
        return gate
    real = env.runpod.handle

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRAPHQL_PATH and b"dataCenters" in request.content:
            gate.wait(60)
        return real(request)

    monkeypatch.setattr(env.runpod, "handle", handle)
    return gate


@pytest.mark.parametrize("how", ["stock", "refused"])
async def test_pool_hash_is_current_after_a_settled_attempt(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The tick's `warming` (computed while the create is in flight) is held in `set_pool`
    until the failed create's task has called `_publish`, then until its `no_capacity` has
    been written, or `HOLD_S`. Before the fix the create's write went through and the held
    `warming` landed after it; now the create's publish waits for the tick's, so the hold
    times out, `warming` is written, and then `no_capacity`: the hash is the settled
    attempt's."""
    model = unique_model_id()
    gate = gate_the_attempt(env, how, monkeypatch)
    manager = env.manager(serving_config([model]))
    await manager.start()
    no_capacity(env, how)

    real_set_pool: SetPool = manager_module.set_pool
    real_publish = manager._publish
    writes: list[tuple[str, str | None, int]] = []
    held, create_publishing = asyncio.Event(), asyncio.Event()
    no_capacity_written = asyncio.Event()
    hold: list[str] = []
    tick_task: list[asyncio.Future[None]] = []

    async def publish(m: str, now: float | None = None) -> None:
        # The create task's publish (the tick's own run in `tick_task`): no create task
        # publishes before its create has answered (`_create_and_bootstrap_inner`).
        if m == model and held.is_set() and asyncio.current_task() not in tick_task:
            create_publishing.set()
        await real_publish(m, now)

    async def set_pool(redis: Redis, state: PoolState) -> None:
        if state.model_id == model and state.state == "warming" and not held.is_set():
            held.set()
            try:
                await asyncio.wait_for(create_publishing.wait(), CREATE_PUBLISH_S)
            except TimeoutError:
                hold.append("the create task never published")
            else:
                try:
                    await asyncio.wait_for(no_capacity_written.wait(), HOLD_S)
                    hold.append("released by the no_capacity write")
                except TimeoutError:
                    hold.append("timed out")
        await real_set_pool(redis, state)
        if state.model_id == model:
            writes.append((state.state, state.reason, state.retry_after_s))
            if state.reason == "no_capacity":
                no_capacity_written.set()

    monkeypatch.setattr(manager_module, "set_pool", set_pool)
    monkeypatch.setattr(manager, "_publish", publish)
    await env.wake(model)
    ticking = asyncio.ensure_future(manager.reconcile_once())
    tick_task.append(ticking)
    try:
        await wait_until(held.is_set)
        gate.set()  # the attempt fails for capacity while the tick's `warming` is held
        await ticking
        await settle(manager, env.clock)
    finally:
        gate.set()
        if not ticking.done():
            ticking.cancel()
    assert hold == ["timed out"], (hold, writes)
    assert [w[:2] for w in writes[-2:]] == [("warming", None), ("unavailable", "no_capacity")], (
        writes
    )
    pool = await env.pool(model)
    assert (pool.state, pool.reason, pool.retry_after_s) == writes[-1]
    assert (pool.state, pool.reason, pool.retry_after_s) == ("unavailable", "no_capacity", 10)


async def test_publish_computes_the_pool_once_it_holds_the_models_lock(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A publish that starts while another is writing computes the state only once the
    other has written: a change made in between is in its write. (Serializing only the
    writes, with the state computed before waiting, would write the older state.)"""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()

    real_set_pool: SetPool = manager_module.set_pool
    writing, release = asyncio.Event(), asyncio.Event()
    writes: list[tuple[str, str | None]] = []

    async def set_pool(redis: Redis, state: PoolState) -> None:
        if state.model_id == model and not writing.is_set():
            writing.set()
            await asyncio.wait_for(release.wait(), 10)
        await real_set_pool(redis, state)
        if state.model_id == model:
            writes.append((state.state, state.reason))

    monkeypatch.setattr(manager_module, "set_pool", set_pool)
    first = asyncio.ensure_future(manager._publish(model))
    second: asyncio.Future[None] | None = None
    try:
        await wait_until(writing.is_set)
        second = asyncio.ensure_future(manager._publish(model))
        await asyncio.sleep(0.05)  # it runs up to the lock (or, unlocked, to its write)
        manager._holds[model] = "price_too_high"  # the change made while `first` writes
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []))
    assert writes == [("cold", None), ("unavailable", "price_too_high")], writes
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "price_too_high")


# A pod that becomes ready while a tick's `warming` is being written (#76 inferred this case
# from the code; no run has shown it). The create task sets the row `ready` and the pod
# routable, then publishes. Its `ready` must be the last write: a stale `warming` written
# after it would turn requests away until the next tick rewrites the hash.

# Real seconds the held `warming` waits for the create task's `ready` write to start, once
# that task has called `_publish`. With the lock the write cannot start while the hold lasts
# (the hold owns the lock), so this wait always times out and its length only sets how long
# the test takes; without the lock the write has already started when the hold looks.
READY_WRITE_S = 1.0


async def test_pool_hash_is_ready_after_a_pod_becomes_ready_during_a_ticks_write(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick's `warming` (computed while the pod bootstraps) is held in `set_pool` until
    the create task, its pod now `ready` and routable, has called `_publish`; then until
    that publish's `ready` write starts, or `READY_WRITE_S`.

    With the lock, the create task's publish waits at the model's lock, which the tick's
    publish holds for the whole held write: the hold times out, `warming` is written, then
    the create task computes and writes `ready`, and the hash ends `ready` with the pod.

    Without it (state computed, then `set_pool` awaited, no lock), the order is fixed by
    the code, not by timing: on CPython 3.12 `asyncio.wait_for` awaits the `set_pool`
    coroutine in the calling task, so the create task, in the same step in which it sets
    `create_publishing`, computes `ready` and enters `set_pool`, which marks the write
    started before its first await. When the held tick next runs, that mark is already
    set: the hold records "released by the ready write", waits for the `ready` write to
    finish and then writes its stale `warming` over it. The hold, the order of the writes
    and the final hash each fail."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.pods.behaviour.engine = "hang"  # serve_engine waits until `release_engine`
    await env.wake(model)
    await manager.reconcile_once()
    await drive(env.clock, lambda: any(p.engine_scripts for p in env.pods.snapshot()))
    pod = env.pods.only()
    assert (await env.pool(model)).state == "warming"

    real_set_pool: SetPool = manager_module.set_pool
    real_publish = manager._publish
    writes: list[tuple[str, tuple[str, ...]]] = []
    held, create_publishing = asyncio.Event(), asyncio.Event()
    ready_write_started, ready_written = asyncio.Event(), asyncio.Event()
    hold: list[str] = []
    ready_at_publish: list[bool] = []

    async def publish(m: str, now: float | None = None) -> None:
        # A publish from the create task (a task the manager spawned), once the tick's
        # write is held: the bootstrap's publish after `ready`.
        if m == model and held.is_set() and asyncio.current_task() in manager._tasks:
            ready_at_publish.append(
                any(p.state == "ready" and p.routable for p in manager._model_pods(model))
            )
            create_publishing.set()
        await real_publish(m, now)

    async def set_pool(redis: Redis, state: PoolState) -> None:
        if state.model_id == model and state.state == "warming" and not held.is_set():
            held.set()
            try:
                await asyncio.wait_for(create_publishing.wait(), CREATE_PUBLISH_S)
            except TimeoutError:
                hold.append("the create task never published")
            else:
                try:
                    await asyncio.wait_for(ready_write_started.wait(), READY_WRITE_S)
                except TimeoutError:
                    hold.append("timed out")
                else:
                    hold.append("released by the ready write")
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(ready_written.wait(), CREATE_PUBLISH_S)
        elif state.model_id == model and state.state == "ready":
            ready_write_started.set()
        await real_set_pool(redis, state)
        if state.model_id == model:
            writes.append((state.state, tuple(r.id for r in state.replicas)))
            if state.state == "ready":
                ready_written.set()

    monkeypatch.setattr(manager_module, "set_pool", set_pool)
    monkeypatch.setattr(manager, "_publish", publish)
    # `_publish` bounds each `set_pool` by `PUBLISH_TIMEOUT_S` (10 s), and the hold runs
    # inside that bound: set it above the hold's own waits, so they are its only bounds.
    monkeypatch.setattr(
        manager_module, "PUBLISH_TIMEOUT_S", 2 * CREATE_PUBLISH_S + READY_WRITE_S + 10
    )
    await env.wake(model)
    ticking = asyncio.ensure_future(manager.reconcile_once())
    try:
        await wait_until(held.is_set)
        env.pods.release_engine(pod.pod_id)  # the bootstrap goes on to `ready`
        await drive(env.clock, create_publishing.is_set)
        await ticking
        await settle(manager, env.clock)
    finally:
        if not ticking.done():
            ticking.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ticking
    assert ready_at_publish == [True], ready_at_publish
    assert hold == ["timed out"], (hold, writes)
    assert writes[-2:] == [("warming", ()), ("ready", (pod.pod_id,))], writes
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),), pool


# The bound on one pool-hash write (`PUBLISH_TIMEOUT_S`). A write runs while its publish
# holds the model's lock, so a write that never returns would hold every later publish of
# the model behind it. Real seconds: the bound patched in for the hung write, and the
# test's own bound on each publish call. That one is above the production bound (10 s),
# under which the second publish's real write runs, so the manager's bound, not the
# test's, decides a slow write; a run without the bound still fails on it, before
# pytest's 120 s.
HUNG_WRITE_TIMEOUT_S = 0.2
PUBLISH_CALL_S = 30.0


async def published_within(manager: PoolManager, model: str) -> bool:
    """Run `manager._publish(model)` in its own task and wait up to `PUBLISH_CALL_S` for
    it; False (the call cancelled) if it has not returned by then. The wait never cancels
    the publish's task, so the manager's own bound is the only cancel it sees (a
    `wait_for` here would cancel the same task, and after a long enough loop stall both
    cancels could land at once and the bound's would not become its `TimeoutError`)."""
    call = asyncio.ensure_future(manager._publish(model))
    done, _ = await asyncio.wait({call}, timeout=PUBLISH_CALL_S)
    if call not in done:
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await call
        return False
    call.result()
    return True


async def test_publish_gives_up_a_hung_write_and_releases_the_models_lock(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A `set_pool` that never returns (it waits on a future nothing resolves) is given up
    after `PUBLISH_TIMEOUT_S` (patched to `HUNG_WRITE_TIMEOUT_S`; `_publish` reads the
    module constant at each call): `_publish` returns, the write is cancelled, the failure
    is logged, the model's lock is free, and the next publish (under the production bound
    again) writes the state as it is then. Without the bound the first publish never
    returns, and this test fails on its own `PUBLISH_CALL_S`, not on pytest's timeout."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    caplog.set_level(logging.ERROR, logger="loom_poolmgr.manager")
    real_timeout = manager_module.PUBLISH_TIMEOUT_S
    assert real_timeout < PUBLISH_CALL_S
    monkeypatch.setattr(manager_module, "PUBLISH_TIMEOUT_S", HUNG_WRITE_TIMEOUT_S)

    real_set_pool: SetPool = manager_module.set_pool
    hung: list[str] = []
    writes: list[tuple[str, str | None]] = []

    async def set_pool(redis: Redis, state: PoolState) -> None:
        if state.model_id == model and not hung:
            hung.append("started")
            try:
                await asyncio.get_running_loop().create_future()  # only a cancel ends it
            except asyncio.CancelledError:
                hung.append("cancelled")
                raise
        await real_set_pool(redis, state)
        if state.model_id == model:
            writes.append((state.state, state.reason))

    monkeypatch.setattr(manager_module, "set_pool", set_pool)
    if not await published_within(manager, model):
        pytest.fail(f"a publish with a hung write did not return within {PUBLISH_CALL_S} s")
    assert hung == ["started", "cancelled"], hung
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert f"writing the pool hash of {model} failed: TimeoutError" in errors, errors
    assert not manager._publish_locks[model].locked()

    # The real write gets the production bound: only the hung one is under test.
    monkeypatch.setattr(manager_module, "PUBLISH_TIMEOUT_S", real_timeout)
    manager._holds[model] = "price_too_high"  # the state changes after the hung write
    if not await published_within(manager, model):
        pytest.fail(f"the publish after the hung one did not return within {PUBLISH_CALL_S} s")
    assert writes == [("unavailable", "price_too_high")], writes
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "price_too_high")


async def test_min_replicas_is_demand_for_capacity_retries(env: FakeServing) -> None:
    """Item 12 / §5: retries continue on the backoff schedule with no wake key when
    `min_replicas >= 1` (always-on is demand)."""
    model = unique_model_id()
    manager = env.manager(serving_config({model: {"min_replicas": 1}}))
    await manager.start()
    no_capacity(env, "stock")
    t0 = env.clock()
    await tick(manager, env.clock)
    await run_ticks(env, manager, model, 75, wake=False)
    offsets = [round(t - t0) for t in await attempts(env, model)]
    assert offsets == [0, 10, 30, 70], offsets
    assert not await env.redis.exists(wake_key(model))


async def test_capacity_back_ends_the_hold(env: FakeServing) -> None:
    """After no capacity, the next attempt on the backoff schedule that finds a GPU makes a
    ready pod; the pool loses its reason."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    no_capacity(env, "stock")
    await env.wake(model)
    await tick(manager, env.clock)
    assert (await env.pool(model)).reason == "no_capacity"
    env.runpod.stock = [["US-TX-3"]]
    assert await ready_within(env, manager, model, 20)
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.reason is None
    (body,) = env.runpod.creates()
    assert body["dataCenterIds"] == ["US-TX-3"]


async def test_create_in_flight_after_no_capacity_is_warming(env: FakeServing) -> None:
    """§7 order: `no_capacity` holds only while nothing is in flight; once the next
    attempt's create is under way the pool is `warming`."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    no_capacity(env, "stock")
    await env.wake(model)
    await tick(manager, env.clock)
    assert (await env.pool(model)).reason == "no_capacity"
    env.runpod.stock = [["US-TX-3"]]
    gate = threading.Event()
    env.runpod.create_gate = gate  # the next POST /pods waits: a create in flight
    for _ in range(12):
        await env.wake(model)
        await step(manager, env.clock, advance=1)
        if len(await env.rows(model)) == 2:
            break
    await env.wake(model)
    await step(manager, env.clock, advance=1)
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("warming", None), pool
    gate.set()
    await drive(env.clock, lambda: len(env.runpod.creates()) == 1)
    await settle(manager, env.clock)
    assert await ready_within(env, manager, model, 5)


async def test_price_above_ratio_terminates_and_holds_until_reset(env: FakeServing) -> None:
    """Item 13: a pod priced above bench/prices.yaml x max_price_ratio is terminated, its
    row goes failed (`price_too_high`), and the pool `unavailable` (`price_too_high`):
    wakes do not create again until an admin `reset` (§11) clears the hold."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]), listed_usd_per_hr=1.0)  # ratio 1.25
    await manager.start()
    env.runpod.cost_per_hr = 2.0
    await env.wake(model)
    await tick(manager, env.clock)
    assert len(env.runpod.creates()) == 1
    (pod,) = env.pods.snapshot()
    assert not env.runpod.has(pod.pod_id)
    assert env.runpod.terminate_requests(pod.pod_id) >= 1
    (row,) = await env.rows(model)
    assert row["failure"] == "price_too_high"
    assert row["state"] in ("failed", "terminated")
    pool = await env.pool(model)
    assert (pool.state, pool.reason, pool.retry_after_s) == ("unavailable", "price_too_high", 300)
    env.runpod.cost_per_hr = 1.09  # back within the ratio: only the hold stops a create
    for _ in range(6):
        await env.wake(model)
        await tick(manager, env.clock, advance=10)
    assert len(env.runpod.creates()) == 1
    assert (await env.pool(model)).reason == "price_too_high"

    await env.admin({"op": "reset", "model": model})
    assert await ready_within(env, manager, model, 6)
    assert len(env.runpod.creates()) == 2
    assert (await env.pool(model)).reason is None


async def test_price_within_ratio_is_accepted(env: FakeServing) -> None:
    """Item 13, nothing else: 1.09 $/h against a listed 1.00 $/h (ratio 1.25) serves."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]), listed_usd_per_hr=1.0)
    await manager.start()
    assert await ready_within(env, manager, model, 6)
    assert len(env.runpod.creates()) == 1


@pytest.mark.parametrize("answer", [502, 503, "timeout"])
async def test_ambiguous_create_finds_pod_by_name_and_terminates_it(
    env: FakeServing, answer: int | str
) -> None:
    """Item 13: a create that times out or answers 5xx may still have made the pod: it is
    found by name and terminated, and no live row claims it."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.runpod.ambiguous = [answer]
    await env.wake(model)
    await tick(manager, env.clock)
    first = env.runpod.creates()[0]
    (made,) = [p for p in env.pods.snapshot() if p.name == first["name"]]
    assert not env.runpod.has(made.pod_id), "the pod an ambiguous create made was left"
    assert env.runpod.terminate_requests(made.pod_id) >= 1
    (row,) = [r for r in await env.rows(model) if r["pod_name"] == first["name"]]
    assert row["state"] == "terminated", row
    # The pod was billed for its short life: its id and a cost floor (listed + disk) are
    # on the row, so its spend counts toward the month. A transient answer is not counted
    # toward `crash_loop` (`create_failed`, backoff only).
    assert row["pod_id"] == made.pod_id, row
    assert row["cost_per_hr_micros"] is not None and row["cost_per_hr_micros"] >= 1_000_000, row
    assert row["failure"].startswith("create_failed"), row["failure"]


async def test_unusable_2xx_create_answer_is_counted_and_billed(env: FakeServing) -> None:
    """A 2xx create answer Loom cannot use (here a 200; also a 201 without an `id` or a
    202) repeats on every attempt: the pod it made is found by name and terminated, its
    id and a cost floor are recorded, and the failure counts toward `crash_loop`, so a
    persistent bad answer holds the model instead of creating and terminating a paid pod
    every backoff step outside the spend guard (docs/runpod-v2-migration-spec.md D10)."""
    model = unique_model_id()
    config = serving_config([model], lifecycle={"max_replacements_per_hour": 1})
    manager = env.manager(config)
    await manager.start()
    env.runpod.ambiguous = [200] * 10
    for _ in range(60):
        await env.wake(model)
        await tick(manager, env.clock, advance=5)
        if (await env.pool(model)).reason == "crash_loop":
            break
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "crash_loop")
    rows = await env.rows(model)
    assert len(rows) == 2, rows
    for row in rows:
        assert row["failure"].startswith("create_unusable"), row["failure"]
        assert row["state"] == "terminated", row
        assert row["pod_id"] and not env.runpod.has(row["pod_id"]), row
        assert row["cost_per_hr_micros"] >= 1_000_000, row
    await run_ticks(env, manager, model, 30, wake=True)
    assert len(env.runpod.creates()) == 2, "a create while held"


async def test_queued_create_answer_is_counted(env: FakeServing) -> None:
    """A 202 (queued; Loom never sends `queue`) is cancelled and nothing is found by name:
    the row waits for a listing to settle its name, and the failure counts toward
    `crash_loop` like any unusable 2xx answer."""
    model = unique_model_id()
    config = serving_config([model], lifecycle={"max_replacements_per_hour": 1})
    manager = env.manager(config)
    await manager.start()
    env.runpod.queue_creates = True
    for _ in range(60):
        await env.wake(model)
        await tick(manager, env.clock, advance=5)
        if (await env.pool(model)).reason == "crash_loop":
            break
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "crash_loop")
    rows = await env.rows(model)
    assert len(rows) == 2, rows
    for row in rows:
        assert row["failure"].startswith("create_unusable"), row["failure"]
        assert row["pod_id"] is None, row


async def test_capacity_400_at_create_is_no_capacity(env: FakeServing) -> None:
    """D2: a create refused with a v2 capacity 400 is `no_capacity` (the pool's reason,
    the row's failure), with no pod; the next attempt waits for the backoff."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    no_capacity(env, "create")
    t0 = env.clock()
    await env.wake(model)
    await tick(manager, env.clock)
    assert len(env.runpod.creates()) == 1
    (row,) = await env.rows(model)
    assert row["failure"] == "no_capacity" and row["pod_id"] is None, row
    assert (await env.pool(model)).reason == "no_capacity"
    await run_ticks(env, manager, model, 12, wake=True)
    offsets = [round(t - t0) for t in await attempts(env, model)]
    assert offsets == [0, 10], offsets


@pytest.mark.parametrize(
    "refusal",
    [(400, "request could not be processed"), (500, NO_CAPACITY), (422, NO_CAPACITY)],
)
async def test_create_refusal_without_capacity_text_at_400_is_create_failed(
    env: FakeServing, refusal: tuple[int, str]
) -> None:
    """D2: only a 400 with a capacity phrase is capacity. A rule violation (400), a 5xx
    (even naming capacity) or a 422 is `create_failed`."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.runpod.fail[("POST", rest_path("/pods"))] = [refusal]
    await env.wake(model)
    await tick(manager, env.clock)
    (row,) = await env.rows(model)
    assert row["failure"].startswith("create_failed"), row["failure"]
    assert (await env.pool(model)).reason != "no_capacity"
