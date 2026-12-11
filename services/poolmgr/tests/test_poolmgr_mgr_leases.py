"""Lease renewal, the manager's half (docs/phase1-m2-spec.md §13 item 17; §5 "Leases and
the watchdog"): every lease_renew_every_s the manager runs serve_lease over SSH (LEASE_FILE,
LEASE_EPOCH = now + lease_ttl_s), then writes the S3 record
`s3://<bucket>/serving/leases/<pod id>` (moto). A failed SSH renewal is retried each tick,
the pod stays in routing, and it is marked failed only when lease_until is within 2 renewal
periods. (serve_lease itself, run under bash, is test_poolmgr_scripts_lease.py.)

Timings: lease_ttl_s 600, lease_renew_every_s 60 (due at `>=`, §11), so "near lease end"
is the last 120 s. The wake key is gone after bring-up, so no replacement is made.

A bootstrap renews the lease twice: at ssh_online (strict: a refusal fails the bootstrap),
and again right before the pod goes ready. Without the second one, a pod whose engine start
took longer than lease_ttl_s - 2 x lease_renew_every_s after ssh_online went ready with less
than 2 renewal periods left, so one failed renewal at its first tick failed a healthy pod.
With M4's 70B settings (deploy/serving.m4-70b.yaml: lease_ttl_s 1200, lease_renew_every_s
300) that is any pod ready more than 600 s after ssh_online. A refusal of the one at ready
follows the ticks' rule: it fails the bootstrap only when the lease from ssh_online ends
within 2 renewal periods (a long start: the same outcome as the old first tick after
ready); after a short start the pod goes ready and the next tick renews it.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    drive,
    env_fixture,  # noqa: F401
    serving_config,
    settle,
    tick,
    unique_model_id,
    wait_until,
)

from loom_platform.pool import wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.bootstrap import LEASE_FILE
from loom_poolmgr.leases import S3LeaseRecords
from loom_poolmgr.manager import PoolManager

BUCKET = "loom-serving-leases-test"
LIFECYCLE = {"lease_ttl_s": 600, "lease_renew_every_s": 60}
# How long after ssh_online the engine start below ends: past lease_ttl_s - 2 x
# lease_renew_every_s (480 s), and inside bootstrap_timeout_s (600 s, from the create).
LONG_START_S = 500.0
# What a refused serve_lease (the fake's ssh 255) leaves as the row's failure, wherever in
# the bootstrap it happens.
LEASE_REFUSED = (
    "bootstrap: RemoteCommandError: serve_lease exited 255: ssh: connect to host: "
    "Connection timed out"
)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def record(s3: Any, pod_id: str) -> dict[str, Any]:
    body = s3.get_object(Bucket=BUCKET, Key=f"serving/leases/{pod_id}")["Body"].read()
    data: dict[str, Any] = json.loads(body)
    return data


def utc(text: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(text)
    assert value.utcoffset() == dt.timedelta(0), text
    return value


async def row_of(env: FakeServing, pod: FakePod) -> dict[str, Any]:
    (row,) = [r for r in await env.rows(pod.model) if r["pod_name"] == pod.name]
    return row


async def test_renewal_over_ssh_and_s3_every_period(env: FakeServing, s3: Any) -> None:
    model = unique_model_id()
    config = serving_config([model], lifecycle={"lease_ttl_s": 600, "lease_renew_every_s": 60})
    manager = env.manager(config, leases=S3LeaseRecords(BUCKET, client=s3))
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.redis.delete(wake_key(model))

    # The renewal made during bootstrap.
    assert pod.leases, "no lease renewal over SSH"
    at, epoch = pod.leases[-1]
    assert abs(epoch - (at + 600)) <= 1
    for script in env.pods.scripts("serve_lease", pod.pod_id):
        assert f"LEASE_FILE={LEASE_FILE}" in script
    rec = record(s3, pod.pod_id)
    assert set(rec) == {"pod_id", "pod_name", "model", "lease_until", "written_at"}
    assert (rec["pod_id"], rec["pod_name"], rec["model"]) == (pod.pod_id, pod.name, model)
    assert rec["lease_until"].endswith("+00:00") and rec["written_at"].endswith("+00:00")
    assert abs(utc(rec["lease_until"]).timestamp() - epoch) <= 1
    assert abs(utc(rec["written_at"]).timestamp() - at) <= 1

    # Nothing before the period is up; one renewal (SSH, then S3) once it is.
    for _ in range(2):
        n = len(pod.leases)
        last_at = pod.leases[-1][0]
        if env.clock() < last_at + 50:
            env.clock.set(last_at + 50)
            await tick(manager, env.clock)
            assert len(pod.leases) == n, "renewed before lease_renew_every_s"
        env.clock.set(max(env.clock(), last_at + 60))
        await tick(manager, env.clock)
        assert len(pod.leases) == n + 1, "not renewed after lease_renew_every_s"
        at, epoch = pod.leases[-1]
        assert abs(at - env.clock()) <= 1 and abs(epoch - (env.clock() + 600)) <= 1
        rec = record(s3, pod.pod_id)
        assert abs(utc(rec["lease_until"]).timestamp() - epoch) <= 1
        assert abs(utc(rec["written_at"]).timestamp() - at) <= 1
        row = await row_of(env, pod)
        assert abs(row["lease_until"].timestamp() - epoch) <= 1
        assert row["state"] == "ready"


async def test_failing_renewal_fails_pod_only_near_lease_end(env: FakeServing) -> None:
    model = unique_model_id()
    config = serving_config([model], lifecycle={"lease_ttl_s": 600, "lease_renew_every_s": 60})
    manager = env.manager(config)
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.redis.delete(wake_key(model))
    last_ok, lease_until = pod.leases[-1]
    accepted = json.loads(env.leases.records[pod.pod_id])  # the record last written
    pod.behaviour.fail_lease = True

    # Retried every tick once due; the pod stays in routing while > 2 periods remain.
    for offset in range(60, 451, 30):
        attempts = len(pod.lease_attempts)
        env.clock.set(max(env.clock(), last_ok + offset))
        await tick(manager, env.clock)
        assert len(pod.lease_attempts) > attempts, f"no retry at +{offset}"
        pool = await env.pool(model)
        assert [r.id for r in pool.replicas] == [pod.pod_id], f"out of routing at +{offset}"
        row = await row_of(env, pod)
        assert row["state"] == "ready", f"{row['state']} at +{offset} ({600 - offset} s left)"
    assert env.runpod.has(pod.pod_id)
    # The record never claims a lease the pod did not accept.
    current = json.loads(env.leases.records[pod.pod_id])
    assert current["lease_until"] == accepted["lease_until"]

    # 60 s left, less than 2 renewal periods: failed (and terminated).
    env.clock.set(lease_until - 60)
    await tick(manager, env.clock)
    row = await row_of(env, pod)
    assert row["state"] in ("failed", "terminated"), row["state"]
    assert pod.pod_id not in [r.id for r in (await env.pool(model)).replicas]


def replacements(manager: PoolManager, model: str, why: str) -> float:
    value = manager.metrics.registry.get_sample_value(
        "loom_poolmgr_replacements_total", {"model": model, "why": why}
    )
    return 0.0 if value is None else value


async def held_at_engine_start(env: FakeServing, manager: PoolManager, model: str) -> FakePod:
    """Wake `model` and run its bootstrap up to serve_engine, which the fake holds; return
    once the bootstrap sleeps between two serve_engine polls (the clock is not moved)."""
    env.pods.behaviour.engine = "hang"
    await env.wake(model)
    await manager.reconcile_once()

    def launched() -> list[float]:
        return [c.at for c in env.pods.calls if c.kind == "serve_engine"]

    await drive(env.clock, lambda: bool(launched()))
    (launched_at,) = launched()

    def between_polls() -> bool:
        nxt = env.clock.next_deadline()
        return nxt is not None and nxt > launched_at

    await wait_until(between_polls)
    return env.pods.only()


async def test_a_long_bootstrap_renews_the_lease_right_before_ready(env: FakeServing) -> None:
    """The engine start ends LONG_START_S after ssh_online, when the lease renewed at
    ssh_online has less than 2 renewal periods left: the lease is renewed again (pod file,
    row and record) before the row goes ready, so a failed renewal at the first tick after
    ready only warns, and the pod stays ready and routed."""
    model = unique_model_id()
    manager = env.manager(serving_config([model], lifecycle=LIFECYCLE))
    await manager.start()
    pod = await held_at_engine_start(env, manager, model)
    assert len(pod.leases) == 1, pod.leases  # the renewal at ssh_online
    ssh_online_at, first_epoch = pod.leases[0]
    assert abs(first_epoch - (ssh_online_at + 600)) <= 1

    env.pods.release_engine(pod.pod_id, mode="ok")
    env.clock.set(ssh_online_at + LONG_START_S)
    await settle(manager, env.clock)
    row = await row_of(env, pod)
    assert row["state"] == "ready", row
    ready_at = row["ready_at"].timestamp()
    # Without the renewal at ready, the lease would end this soon after ready: inside the
    # 2 renewal periods in which one failed renewal fails the pod.
    assert first_epoch - ready_at <= 2 * 60

    assert len(pod.leases) == 2, pod.leases
    at, epoch = pod.leases[-1]
    assert ssh_online_at + LONG_START_S <= at <= ready_at + 0.001, (at, ready_at)
    assert abs(epoch - (at + 600)) <= 1
    assert abs(row["lease_until"].timestamp() - epoch) <= 1
    accepted = json.loads(env.leases.records[pod.pod_id])
    assert abs(utc(accepted["lease_until"]).timestamp() - epoch) <= 1

    # The first renewal after ready (one period on) fails: a warning, nothing more.
    await env.redis.delete(wake_key(model))
    pod.behaviour.fail_lease = True
    attempts = len(pod.lease_attempts)
    env.clock.set(max(env.clock(), at + 60))
    await tick(manager, env.clock)
    assert len(pod.lease_attempts) == attempts + 1, "no renewal one period after ready"
    row = await row_of(env, pod)
    assert row["state"] == "ready", row
    assert [r.id for r in (await env.pool(model)).replicas] == [pod.pod_id]
    assert env.runpod.has(pod.pod_id)


@pytest.mark.parametrize("where", ["ssh_online", "ready_after_a_long_start"])
async def test_a_refused_renewal_in_the_bootstrap_fails_it(env: FakeServing, where: str) -> None:
    """The pod refuses serve_lease at ssh_online, or at the renewal right before ready
    after a long start (LONG_START_S: the lease from ssh_online ends within 2 renewal
    periods, where the old first tick after ready also failed the pod on one refusal): the
    same outcome either way. The bootstrap fails with the same failure, the pod is
    terminated and never routed, and the failure counts toward `crash_loop`."""
    model = unique_model_id()
    manager = env.manager(serving_config([model], lifecycle=LIFECYCLE))
    await manager.start()
    if where == "ssh_online":
        env.pods.behaviour.fail_lease = True
        await env.wake(model)
        await tick(manager, env.clock, advance=1)
        pod = env.pods.only()
        accepted = 0
    else:
        pod = await held_at_engine_start(env, manager, model)
        ssh_online_at, _ = pod.leases[0]
        pod.behaviour.fail_lease = True
        env.pods.release_engine(pod.pod_id, mode="ok")
        env.clock.set(ssh_online_at + LONG_START_S)
        await settle(manager, env.clock)
        accepted = 1  # the renewal at ssh_online
    assert len(pod.leases) == accepted, pod.leases
    assert len(pod.lease_attempts) == accepted + 1, pod.lease_attempts
    row = await row_of(env, pod)
    assert row["state"] == "terminated", row
    assert row["failure"] == LEASE_REFUSED, row["failure"]
    assert row["ready_at"] is None, row
    assert not env.runpod.has(pod.pod_id)
    assert (await env.pool(model)).replicas == ()
    assert replacements(manager, model, "bootstrap") == 1


async def test_a_refused_renewal_at_ready_after_a_short_start_goes_ready(
    env: FakeServing,
) -> None:
    """The engine start ends at once after ssh_online, so the lease renewed there still has
    more than 2 renewal periods left, and the pod refuses the renewal right before ready:
    the pod still goes ready and routed (a refusal fails it only by the ticks' rule), and
    the next tick, one period after the ssh_online renewal, renews it."""
    model = unique_model_id()
    manager = env.manager(serving_config([model], lifecycle=LIFECYCLE))
    await manager.start()
    pod = await held_at_engine_start(env, manager, model)
    assert len(pod.leases) == 1, pod.leases  # the renewal at ssh_online
    ssh_online_at, first_epoch = pod.leases[0]
    pod.behaviour.fail_lease = True
    env.pods.release_engine(pod.pod_id, mode="ok")
    await settle(manager, env.clock)
    row = await row_of(env, pod)
    assert row["state"] == "ready", row
    assert row["failure"] is None, row
    assert first_epoch - row["ready_at"].timestamp() > 2 * 60  # a short start
    assert len(pod.lease_attempts) == 2, pod.lease_attempts  # ssh_online, then ready
    assert len(pod.leases) == 1, pod.leases
    assert [r.id for r in (await env.pool(model)).replicas] == [pod.pod_id]
    assert replacements(manager, model, "bootstrap") == 0

    await env.redis.delete(wake_key(model))
    pod.behaviour.fail_lease = False
    env.clock.set(max(env.clock(), ssh_online_at + 60))
    await tick(manager, env.clock)
    assert len(pod.lease_attempts) == 3, pod.lease_attempts
    assert len(pod.leases) == 2, pod.leases
    at, epoch = pod.leases[-1]
    assert abs(epoch - (at + 600)) <= 1
    row = await row_of(env, pod)
    assert row["state"] == "ready", row
    assert abs(row["lease_until"].timestamp() - epoch) <= 1
    assert [r.id for r in (await env.pool(model)).replicas] == [pod.pod_id]
    assert env.runpod.has(pod.pod_id)
