"""A record, not a rule: what a restarted manager does today when its adoption of a
model's one ready pod fails, or runs past `ADOPTION_DEADLINE_S`, and the gateway then
sends a wake for that model.

M4 item C19 reads this. C19 (services/devstack/src/loom_devstack/m4_items_load.py)
restarts the manager three times with the session's ready pod while a request loop runs
through the gateway. If an adoption fails there, C19 already fails on that event (the
pod is not ready again in time, a request fails outside a measured restart window, new
`serving_pods` rows). This file pins what the manager does meanwhile, so that a change
to it shows up in CI, and so that what follows such a failure on a paid pod is known
before a 70B session. These tests do not say the behaviour is right, and they set no
limit: if the behaviour is changed on purpose, change the record with it.

What they pin today, with the 70B's settings from deploy/serving.m4-70b.yaml
(`cold_start_estimate_s` 450, `max_replacements_per_hour` 1, `min_replicas` 0,
`max_replicas` 1):

- the failed pod is failed and terminated, with `adoption: ...` as its failure; that
  failure counts toward `crash_loop`, but one failure is within the limit of 1, so no
  hold follows;
- the model then says `cold` with Retry-After 450 (no replica, no reason);
- with no wake, no create follows (no demand, `min_replicas` 0);
- a wake (the gateway calls `request_wake` for a `cold` pool,
  services/gateway/src/loom_gateway/routing.py) makes the very next tick create a new
  pod (a second paid cold start), with no backoff. No hold stops it; the spend guard
  (month to date plus the listed price for one lease, against the monthly cap) still
  applies;
- while that pod bootstraps the model says `warming` with Retry-After counting down from
  450 (`cold_start_estimate_s` less the time since its create, at least 15), and once it
  is ready the model is `ready` on the new pod.
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

import pytest
import yaml
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    drive,
    env_fixture,  # noqa: F401
    serving_config,
    settle,
    step,
    tick,
    unique_model_id,
    wait_until,
)

import loom_poolmgr.manager as manager_mod
from loom_bench.providers.runpod_ssh import ExecResult
from loom_platform.pool import PoolState, wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import WARMING_FLOOR_S, PoolManager

ROOT = Path(__file__).resolve().parents[3]
M4_70B = ROOT / "deploy" / "serving.m4-70b.yaml"
M4_70B_MODEL = "llama-3.3-70b-instruct-fp8"


def m4_70b_settings() -> tuple[dict[str, Any], dict[str, Any]]:
    """The 70B's model entry and `max_replacements_per_hour`, as M4 runs them."""
    data = yaml.safe_load(M4_70B.read_text(encoding="utf-8"))
    model = data["models"][M4_70B_MODEL]
    keep = ("min_replicas", "max_replicas", "cold_start_estimate_s")
    return (
        {k: model[k] for k in keep},
        {"max_replacements_per_hour": data["lifecycle"]["max_replacements_per_hour"]},
    )


def test_the_record_uses_the_70b_settings() -> None:
    """The numbers this record was written against (a changed file shows up here first)."""
    model, lifecycle = m4_70b_settings()
    assert model == {"min_replicas": 0, "max_replicas": 1, "cold_start_estimate_s": 450}
    assert lifecycle == {"max_replacements_per_hour": 1}


def metric(manager: PoolManager, name: str, labels: dict[str, str]) -> float:
    value = manager.metrics.registry.get_sample_value(name, labels)
    return 0.0 if value is None else value


def shape(pool: PoolState) -> tuple[str, int, str | None, tuple[str, ...]]:
    return (pool.state, pool.retry_after_s, pool.reason, tuple(r.id for r in pool.replicas))


async def restarted_with_a_failed_adoption(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch, how: str
) -> tuple[str, PoolManager, FakePod, int]:
    """A first manager brings the 70B-sized model's pod up and stops; a second one starts
    and its adoption of that pod fails (`how`: the re-key fails, or hangs past the
    adoption deadline, shortened here). Returns the model, the second manager, the old
    pod and the cold-start estimate."""
    model_settings, lifecycle = m4_70b_settings()
    model = unique_model_id("llama-3.3-70b")
    config = serving_config({model: model_settings}, lifecycle=lifecycle)
    first = env.manager(config)
    await first.start()
    old = await bring_up(env, first, model)
    await env.redis.delete(wake_key(model))
    await first.stop()

    original = env.pods._bootstrap
    if how == "fails":
        old.behaviour.fail_bootstrap = True
    else:

        async def hang(pod: FakePod, script: str, files: dict[str, bytes]) -> ExecResult:
            if pod.pod_id != old.pod_id:
                return await original(pod, script, files)
            await asyncio.sleep(60)  # real time: the adoption deadline cancels it
            raise AssertionError("the adoption deadline did not end the re-key")

        env.pods._bootstrap = hang  # type: ignore[method-assign]
        monkeypatch.setattr(manager_mod, "ADOPTION_DEADLINE_S", 0.5)
    second = env.manager(config)
    await second.start()
    env.pods._bootstrap = original  # type: ignore[method-assign]
    return model, second, old, int(model_settings["cold_start_estimate_s"])


@pytest.mark.parametrize("how", ["fails", "past_deadline"])
async def test_a_failed_adoption_then_a_wake_creates_a_new_pod(
    env: FakeServing, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Record (C19; see the module docstring): the old pod is failed and terminated, the
    model says `cold` / 450 with no hold, nothing is created until a wake, and the first
    tick after a wake creates a new pod, which says `warming` counting down from 450
    until it is ready."""
    model, manager, old, cold_s = await restarted_with_a_failed_adoption(env, monkeypatch, how)
    creates = len(env.runpod.creates())
    assert creates == 1, "only the first manager's create so far"

    # Right after start(): the old pod failed and terminated, its failure counted, no hold.
    assert not env.runpod.has(old.pod_id)
    (row,) = await env.rows(model)
    assert row["state"] == "terminated", row
    assert row["failure"].startswith("adoption: "), row["failure"]
    if how == "past_deadline":
        assert row["failure"] == "adoption: not done within 0.5 s", row["failure"]
    labels = {"model": model}
    assert metric(manager, "loom_poolmgr_adoption_seconds_count", labels | {"result": "failed"})
    assert metric(manager, "loom_poolmgr_replacements_total", labels | {"why": "adoption"}) == 1
    assert shape(await env.pool(model)) == ("cold", cold_s, None, ())

    # No wake: no demand, so no create, however many ticks.
    for _ in range(3):
        await tick(manager, env.clock, advance=15)  # the 70B's reconcile_every_s
    assert len(env.runpod.creates()) == creates, "a create without a wake"
    assert shape(await env.pool(model)) == ("cold", cold_s, None, ())

    # A wake, as the gateway's for a `cold` pool: the next tick creates a new pod. Its
    # engine start is held, so the bootstrap stays where the record reads it.
    env.pods.behaviour.engine = "hang"
    await env.wake(model)
    await step(manager, env.clock, advance=15)
    created = env.clock()  # the tick's clock: the new row's create time in the manager

    def new_pods() -> list[FakePod]:
        return [p for p in env.pods.live() if p.model == model]

    await wait_until(lambda: len(new_pods()) == 1)
    assert len(env.runpod.creates()) == creates + 1, "no create on the tick after the wake"
    (new,) = new_pods()
    rows = await env.rows(model)
    assert len(rows) == 2, rows
    assert rows[-1]["state"] in ("creating", "bootstrapping"), rows[-1]
    # The tick's own publish, with the new row in flight: the whole estimate.
    assert shape(await env.pool(model)) == ("warming", cold_s, None, ())

    # The bootstrap runs to its held engine start (the clock moves for its waits), then
    # a later tick publishes what is left of the estimate.
    await drive(
        env.clock,
        lambda: any(c.kind == "serve_engine" and c.pod_id == new.pod_id for c in env.pods.calls),
    )
    await step(manager, env.clock, advance=100)
    left = math.ceil(cold_s - (env.clock() - created))
    assert WARMING_FLOOR_S < left <= cold_s - 100
    assert shape(await env.pool(model)) == ("warming", left, None, ())

    env.pods.release_engine(new.pod_id, mode="ok")
    await settle(manager, env.clock)
    await tick(manager, env.clock)
    assert shape(await env.pool(model)) == ("ready", 0, None, (new.pod_id,))
    assert len(env.runpod.creates()) == creates + 1
