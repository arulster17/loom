"""Pods RunPod made that the provider refuses, and the row's rate
(docs/runpod-v2-migration-spec.md D5, D9, D10, §7.1 step 7; §10 items 7 and 12).

A refused pod (`PodInfo.refusal`) is recorded first (its id and a cost on the row, so its
spend counts), then: no price holds the model `price_too_high`; a GPU or datacenter
mismatch is a counted failure (`crash_loop` after `max_replacements_per_hour`). Never a
create failure with only a backoff, which would create and terminate pods outside the
spend guard. The row's rate is `max(RunPod's cost, the listed price) + disk`, and a 2-GPU
pod priced like one GPU is refused.

Fakes as in test_poolmgr_mgr_create.py (FakeRunpod behind `RunpodServing`); real Postgres
and Redis.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from poolmgr_fakes import (
    FakeServing,
    bring_up,
    deployment,
    env_fixture,  # noqa: F401
    serving_config,
    tick,
    unique_model_id,
)

from loom_bench.providers.runpod_fake import rest_path
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import PoolManager

LISTED_USD = 1.0


def pod_gets(env: FakeServing, pod_id: str) -> int:
    return len(env.runpod.bodies("GET", rest_path(f"/pods/{pod_id}")))


async def wake_ticks(env: FakeServing, manager: PoolManager, model: str, n: int) -> None:
    for _ in range(n):
        await env.wake(model)
        await tick(manager, env.clock, advance=10)


async def test_unknown_price_records_the_pod_then_holds(env: FakeServing) -> None:
    """`cost: 0` in the create answer and in the one GET after it: one pod, failed with
    its id and a cost on the row (it bills), terminated; the model held `price_too_high`
    with no further POST until `reset`."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]), listed_usd_per_hr=LISTED_USD)
    await manager.start()
    env.runpod.cost_per_hr = 0

    def slow_create(answer: dict[str, Any]) -> None:
        env.clock.now += 30  # the create takes 30 s, so the row bills something

    env.runpod.edit_create_answer = slow_create
    await env.wake(model)
    await tick(manager, env.clock)

    assert len(env.runpod.creates()) == 1
    (pod,) = env.pods.snapshot()
    assert pod_gets(env, pod.pod_id) >= 1, "the missing cost was not read again"
    (row,) = await env.rows(model)
    assert row["pod_id"] == pod.pod_id
    assert row["failure"] == "price_too_high"
    assert row["state"] == "terminated", row
    assert row["cost_per_hr_micros"] == 1_000_000  # the listed price, no disk
    assert row["terminated_at"] > row["created_at"]
    assert not env.runpod.has(pod.pod_id)
    assert env.runpod.terminate_requests(pod.pod_id) >= 1
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "price_too_high")

    env.runpod.cost_per_hr = 1.09
    env.runpod.edit_create_answer = None
    await wake_ticks(env, manager, model, 6)
    assert len(env.runpod.creates()) == 1, "a create while held"
    await env.admin({"op": "reset", "model": model})
    await wake_ticks(env, manager, model, 3)
    assert len(env.runpod.creates()) == 2, "reset did not clear the hold"


async def test_pod_placed_outside_the_prefixes_fails_and_counts(env: FakeServing) -> None:
    """D9: a create answer in EUR-IS-2 fails the pod through `_fail` (counted): with
    `max_replacements_per_hour: 1` the second such pod holds the model `crash_loop`."""
    model = unique_model_id()
    config = serving_config([model], lifecycle={"max_replacements_per_hour": 1})
    manager = env.manager(config)
    await manager.start()
    env.runpod.edit_create_answer = lambda answer: {**answer, "dataCenterId": "EUR-IS-2"}
    for _ in range(30):
        await env.wake(model)
        await tick(manager, env.clock, advance=5)
        if (await env.pool(model)).reason == "crash_loop":
            break
    rows = await env.rows(model)
    assert [r["failure"] for r in rows] == ["placement: EUR-IS-2"] * 2, rows
    for row in rows:
        assert row["pod_id"] and row["cost_per_hr_micros"] > 0, row
        assert row["state"] == "terminated", row
        assert not env.runpod.has(row["pod_id"])
        assert env.runpod.terminate_requests(row["pod_id"]) >= 1
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "crash_loop")
    await wake_ticks(env, manager, model, 4)
    assert len(env.runpod.creates()) == 2


async def test_gpu_count_mismatch_fails_the_pod(env: FakeServing) -> None:
    """D5: the answer's `gpu.count` differs from the request: the pod is recorded, then
    failed and terminated."""
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.runpod.edit_create_answer = lambda answer: {
        **answer,
        "gpu": {**answer["gpu"], "count": 2},
    }
    await env.wake(model)
    await tick(manager, env.clock)
    (body,) = env.runpod.creates()
    assert body["gpu"]["count"] == 1
    (row,) = await env.rows(model)
    assert row["failure"].startswith("mismatch: gpu.count"), row["failure"]
    assert row["pod_id"] and row["cost_per_hr_micros"] > 0
    assert row["state"] == "terminated"
    assert not env.runpod.has(row["pod_id"])
    assert (await env.pool(model)).reason is None  # one failure: no hold


@pytest.mark.parametrize(
    ("api_usd", "listed_usd", "rate"),
    [(1.09, 1.0, 1_090_000), (1.09, 2.0, 2_000_000)],
)
async def test_row_rate_is_the_larger_price_plus_disk(
    env: FakeServing, api_usd: float, listed_usd: float, rate: int
) -> None:
    """D10: the row's rate is `max(RunPod's cost, the listed price) + disk`."""
    model = unique_model_id()
    config = serving_config([model])
    dep = dataclasses.replace(
        deployment(config, model, listed_usd_per_hr=listed_usd), disk_per_hr_micros=11_000
    )
    manager = env.manager(config, deployments={model: dep})
    await manager.start()
    env.runpod.cost_per_hr = api_usd
    await bring_up(env, manager, model)
    (row,) = await env.rows(model)
    assert row["cost_per_hr_micros"] == rate + 11_000


async def test_two_gpu_pod_priced_per_gpu_is_refused(env: FakeServing) -> None:
    """D10: 2 GPUs whose `cost` x 2 is under 1.5 x the listed per-pod price: RunPod's cost
    reads per GPU, so the pod is refused `price_too_high` and the model held."""
    model = unique_model_id()
    config = serving_config([model])
    dep = dataclasses.replace(deployment(config, model, listed_usd_per_hr=2.0), gpu_count=2)
    manager = env.manager(config, deployments={model: dep})
    await manager.start()
    env.runpod.cost_per_hr = 1.0  # per GPU: 1.0 x 2 < 1.5 x 2.0
    await env.wake(model)
    await tick(manager, env.clock)
    (body,) = env.runpod.creates()
    assert body["gpu"]["count"] == 2
    (row,) = await env.rows(model)
    assert row["failure"] == "price_too_high"
    assert row["cost_per_hr_micros"] == 2_000_000  # max(1.0, listed 2.0)
    assert row["state"] == "terminated"
    assert not env.runpod.has(row["pod_id"])
    assert (await env.pool(model)).reason == "price_too_high"


async def test_two_gpu_pod_priced_per_pod_is_accepted(env: FakeServing) -> None:
    """The control: the same pod at a per-pod price (2.0 x 2 >= 1.5 x 2.0, and within the
    ratio) serves."""
    model = unique_model_id()
    config = serving_config([model])
    dep = dataclasses.replace(deployment(config, model, listed_usd_per_hr=2.0), gpu_count=2)
    manager = env.manager(config, deployments={model: dep})
    await manager.start()
    env.runpod.cost_per_hr = 2.0
    await bring_up(env, manager, model)
    (row,) = await env.rows(model)
    assert row["failure"] is None and row["state"] == "ready"
    assert row["cost_per_hr_micros"] == 2_000_000
