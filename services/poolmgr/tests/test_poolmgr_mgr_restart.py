"""Single writer, restart and adoption (docs/phase1-m2-spec.md §13 item 15; §3 "Single
writer"; §5 "Restart and adoption", each row of its table).

A "restart" is `stop()` on one manager (pods keep running) and `start()` on a new one over
the same fakes, database and Redis. `start()` returns once adoption has finished.
"""

from __future__ import annotations

import logging

import pytest
from poolmgr_fakes import (
    FakeServing,
    bring_up,
    clear_row_address,
    env_fixture,  # noqa: F401
    metric_value,
    proxy_get,
    serving_config,
    set_row_address,
    tick,
    unique_model_id,
)

from loom_bench.providers.runpod_fake import rest_path
from loom_platform.pool import PoolState, Replica, set_pool
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import ManagerLocked
from loom_poolmgr.provider import ProviderError, pod_name


def pod_gets(env: FakeServing, pod_id: str) -> int:
    """GETs by id of `pod_id` (the only read that carries its ports in RunPod v2)."""
    return len(env.runpod.bodies("GET", rest_path(f"/pods/{pod_id}")))


def add_listed_pods(env: FakeServing, model: str) -> dict[str, str]:
    """Pods in the listing that the manager did not make: an orphan serving pod, and three
    it must never touch."""
    t = int(env.clock())
    return {
        "orphan": env.runpod.add_pod(
            name=pod_name(model, t),
            status="RUNNING",
            env={"LOOM_MANAGED": "true", "LOOM_ROLE": "serving", "LOOM_MODEL": model},
        )["id"],
        "bench": env.runpod.add_pod(
            name=f"loom-bench-exp-{t + 3600}-abcdef",
            status="RUNNING",
            env={"LOOM_MANAGED": "true", "LOOM_EXPERIMENT": "exp"},
        )["id"],
        "unmanaged": env.runpod.add_pod(
            name=pod_name(model, t),  # an exact serving name, but no LOOM_MANAGED=true
            status="RUNNING",
            env={"LOOM_MODEL": model},
        )["id"],
        "other": env.runpod.add_pod(name="jupyter-notebook", status="RUNNING", env={})["id"],
    }


async def test_second_manager_cannot_start_while_first_holds_lock(env: FakeServing) -> None:
    """§3: `pg_try_advisory_lock(hashtext('loom-poolmgr'))`; a second manager fails to
    start (and does nothing) while the first holds it; it starts once the first stops."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pods = add_listed_pods(env, model)
    second = env.manager(config)
    with pytest.raises(ManagerLocked):
        await second.start()
    assert pods["orphan"] in env.runpod.pods, "a manager that lost the lock acted"
    assert env.runpod.terminate_requests(pods["orphan"]) == 0
    await first.stop()
    third = env.manager(config)
    await third.start()
    await third.stop()


async def test_ready_pod_is_adopted_and_rekeyed(env: FakeServing) -> None:
    """Item 15 / adoption row 1: after a restart a ready pod is re-keyed over SSH (new token
    and certificate, proxy reloaded, lease renewed), health-checked and probed, and put
    back in routing without a new create. The old token is refused, the new one works;
    the pool hash is rewritten from scratch."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    old = pod.replica()
    old_cert = pod.payloads[-1]["server.crt"]
    leases_before = len(pod.leases)
    client = env.client()
    probes_before = metric_value(
        (await proxy_get(client, old, "/metrics")).text, "vllm:request_success_total"
    )
    await first.stop()
    assert pod.pod_id in env.runpod.pods, "stop() must leave pods running"

    # A stale hash: adoption must not keep anything from it.
    stale = Replica(id="stale", url="https://127.0.0.1:1", server_name="stale", token="stale")
    await set_pool(env.redis, PoolState(model, "ready", 0, (stale, old)))

    second = env.manager(config)
    await second.start()
    assert pod.bootstraps[-1] == "reloaded"
    assert pod.token != old.token
    assert pod.payloads[-1]["server.crt"] != old_cert
    assert len(pod.leases) > leases_before
    pool = await env.pool(model)
    assert pool.state == "ready"
    assert pool.replicas == (pod.replica(),)
    assert (await proxy_get(client, old, "/health")).status_code == 403
    new = pool.replicas[0]
    assert (await proxy_get(client, new, "/health")).status_code == 200
    probes_after = metric_value(
        (await proxy_get(client, new, "/metrics")).text, "vllm:request_success_total"
    )
    assert probes_after > probes_before, "adoption did not probe the pod"
    assert len(env.runpod.creates()) == 1
    (row,) = await env.rows(model)
    assert row["state"] == "ready" and row["pod_id"] == pod.pod_id


async def test_adoption_reads_each_ready_pod_by_id(env: FakeServing) -> None:
    """docs/runpod-v2-migration-spec.md D4: RunPod v2 lists pods without ports
    (`runtime: null`), so adoption reads each ready pod by id before re-keying it. On the
    listing record alone the pod would now be adopted on its row's stored address (the
    runtime-gap fallback), so a moved address would be missed
    (`test_a_moved_address_at_adoption_is_used_and_logged`); the GET count below is what
    guards the read."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    listing = env.runpod.api().list_pods()
    (listed,) = [p for p in listing if p["id"] == pod.pod_id]
    assert listed["runtime"] is None, "the fake's listing carries ports: this test is moot"
    gets = pod_gets(env, pod.pod_id)

    second = env.manager(config)
    await second.start()
    assert pod_gets(env, pod.pod_id) > gets, "adoption did not read the pod by id"
    assert pod.bootstraps[-1] == "reloaded"
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),)
    assert env.runpod.terminate_requests(pod.pod_id) == 0
    (row,) = await env.rows(model)
    assert row["state"] == "ready" and row["failure"] is None


@pytest.mark.parametrize("keep", [(), (22,)], ids=["runtime-null", "only-22"])
async def test_a_runtime_gap_at_adoption_uses_the_stored_address(
    env: FakeServing, caplog: pytest.LogCaptureFixture, keep: tuple[int, ...]
) -> None:
    """docs/runpod-v2-migration-spec.md D4, "Runtime gaps": live (smoke 57733138), a pod
    that had served had no usable 22/tcp for about 30 s (modelled here as a RUNNING pod
    whose runtime is null or lists only 22). When adoption's one GET lands in such a gap,
    the pod is adopted on the address its row was bootstrapped with (proved by the
    re-key, the strict lease, health and the probe), not failed and terminated as "has
    no endpoints"."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    (before,) = await env.rows(model)
    env.runpod.runtime_gap(pod.pod_id, 1, keep=keep)

    caplog.set_level(logging.WARNING, logger="loom_poolmgr.manager")
    second = env.manager(config)
    await second.start()
    assert pod.bootstraps[-1] == "reloaded"
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),)
    assert env.runpod.terminate_requests(pod.pod_id) == 0
    assert len(env.runpod.creates()) == 1
    (row,) = await env.rows(model)
    assert row["state"] == "ready" and row["failure"] is None, row
    assert (row["public_ip"], row["proxy_port"], row["ssh_port"]) == (
        before["public_ip"],
        before["proxy_port"],
        before["ssh_port"],
    )
    (warning,) = [r for r in caplog.records if "stored address" in r.getMessage()]
    assert warning.levelno == logging.WARNING and pod.pod_id in warning.getMessage()


async def test_a_null_datacenter_at_adoption_uses_the_stored_address(
    env: FakeServing, caplog: pytest.LogCaptureFixture
) -> None:
    """D9: `endpoints()` is None for a RUNNING pod with a null `dataCenterId` ("not yet").
    At adoption such a pod is adopted on its row's address like a runtime gap (placement
    was checked at bootstrap), and the warning names the cause."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    env.runpod.pods[pod.pod_id]["dataCenterId"] = None

    caplog.set_level(logging.WARNING, logger="loom_poolmgr.manager")
    second = env.manager(config)
    await second.start()
    assert pod.bootstraps[-1] == "reloaded"
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),)
    assert env.runpod.terminate_requests(pod.pod_id) == 0
    (warning,) = [r for r in caplog.records if "stored address" in r.getMessage()]
    assert "no datacenter yet" in warning.getMessage()


async def test_a_runtime_gap_at_adoption_without_a_stored_address_still_fails(
    env: FakeServing,
) -> None:
    """No stored address to fall back on: the pod fails adoption as before."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    await clear_row_address(env.database_url, pod.pod_id)
    env.runpod.runtime_gap(pod.pod_id, 1)

    second = env.manager(config)
    await second.start()
    (row,) = [r for r in await env.rows(model) if r["pod_id"] == pod.pod_id]
    assert row["state"] in ("failed", "terminated"), row
    assert "has no endpoints" in (row["failure"] or ""), row


@pytest.mark.parametrize("status", ["STARTING", "PROVISIONING"])
async def test_a_pod_that_is_not_running_at_adoption_still_fails(
    env: FakeServing, caplog: pytest.LogCaptureFixture, status: str
) -> None:
    """The stored address is used for a RUNNING pod only (D4, "Runtime gaps"): a ready
    row whose pod is STARTING or PROVISIONING at a restart (e.g. RunPod restarting its
    container; not a gone status, and `runtime` is null) fails adoption as before, with
    "has no endpoints", even though its row holds an address."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    (before,) = await env.rows(model)
    assert before["public_ip"] is not None and before["ssh_port"] is not None, before
    env.runpod.set_status(pod.pod_id, status)

    caplog.set_level(logging.WARNING, logger="loom_poolmgr.manager")
    second = env.manager(config)
    await second.start()
    (row,) = [r for r in await env.rows(model) if r["pod_id"] == pod.pod_id]
    assert row["state"] in ("failed", "terminated"), row
    assert "has no endpoints" in (row["failure"] or ""), row
    assert not [r for r in caplog.records if "stored address" in r.getMessage()]


async def test_a_runtime_gap_with_a_dead_stored_address_still_fails(env: FakeServing) -> None:
    """The stored address is proved, not trusted: when nothing answers on it (here the
    row's SSH port is wrong; live, a pod whose sshd is gone), the re-key fails and the
    pod fails adoption as before. No time-based grace period is involved."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    await set_row_address(env.database_url, pod.pod_id, ssh_port=1)
    env.runpod.runtime_gap(pod.pod_id, 1)

    second = env.manager(config)
    await second.start()
    (row,) = [r for r in await env.rows(model) if r["pod_id"] == pod.pod_id]
    assert row["state"] in ("failed", "terminated"), row
    assert (row["failure"] or "").startswith("adoption:"), row
    assert "has no endpoints" not in row["failure"], row


async def test_a_moved_address_at_adoption_is_used_and_logged(
    env: FakeServing, caplog: pytest.LogCaptureFixture
) -> None:
    """Fresh endpoints win over the row's (and are written back): a row whose stored
    address differs from RunPod's is adopted on RunPod's, with a warning."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    (before,) = await env.rows(model)
    await set_row_address(env.database_url, pod.pod_id, ssh_port=1)

    caplog.set_level(logging.WARNING, logger="loom_poolmgr.manager")
    second = env.manager(config)
    await second.start()
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),)
    (row,) = await env.rows(model)
    assert row["state"] == "ready" and row["ssh_port"] == before["ssh_port"]
    assert any("differs from its row" in r.getMessage() for r in caplog.records)


async def test_failed_get_at_adoption_fails_start_and_touches_no_pod(env: FakeServing) -> None:
    """D4, §10 item 11: the GET runs before any action, outside `_adopt`'s failure path:
    when it fails, `start()` fails like a failed listing, no pod is failed or terminated,
    and the next manager adopts the pod."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    # Every attempt of one GET (the client tries 3 times).
    env.runpod.fail[("GET", rest_path(f"/pods/{pod.pod_id}"))] = [(503, "unavailable")] * 3

    second = env.manager(config)
    with pytest.raises(ProviderError):
        await second.start()
    assert env.runpod.has(pod.pod_id)
    assert env.runpod.terminate_requests(pod.pod_id) == 0
    (row,) = await env.rows(model)
    assert row["state"] == "ready" and row["failure"] is None, row

    third = env.manager(config)
    await third.start()
    pool = await env.pool(model)
    assert pool.state == "ready" and pool.replicas == (pod.replica(),)
    assert env.runpod.terminate_requests(pod.pod_id) == 0


async def test_orphan_terminated_and_other_pods_untouched(
    env: FakeServing, caplog: pytest.LogCaptureFixture
) -> None:
    """Item 15 / adoption row 2: a `loom-serve-*` pod with LOOM_MANAGED=true and no row is
    terminated (logged at error). A bench pod, a serving name without LOOM_MANAGED, and
    any other pod are never touched, at start or on later ticks."""
    caplog.set_level(logging.INFO)
    model = unique_model_id()
    pods = add_listed_pods(env, model)
    manager = env.manager(serving_config([model]))
    await manager.start()
    assert pods["orphan"] not in env.runpod.pods
    assert env.runpod.terminate_requests(pods["orphan"]) >= 1
    assert any(
        r.levelno >= logging.ERROR and pods["orphan"] in r.getMessage() for r in caplog.records
    ), "the orphan was not logged at error"
    for _ in range(4):
        await tick(manager, env.clock, advance=10)
    for kind in ("bench", "unmanaged", "other"):
        assert pods[kind] in env.runpod.pods, kind
        assert env.runpod.terminate_requests(pods[kind]) == 0, kind
    assert env.runpod.creates() == []


async def test_row_whose_pod_is_gone_is_marked_terminated_by_runpod(env: FakeServing) -> None:
    """Adoption row 3: a live row whose pod RunPod no longer lists becomes `terminated`,
    `terminated_by = runpod`; nothing routes to it."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    env.runpod.remove_pod(pod.pod_id)
    second = env.manager(config)
    await second.start()
    (row,) = await env.rows(model)
    assert row["state"] == "terminated" and row["terminated_by"] == "runpod"
    pool = await env.pool(model)
    assert pool.replicas == () and pool.state != "ready"


async def test_adoption_failure_fails_and_terminates(env: FakeServing) -> None:
    """Adoption row 1, "If any step fails: failed, terminate": a re-key that fails leaves
    no pod running and nothing routed."""
    model = unique_model_id()
    config = serving_config([model])
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    await first.stop()
    pod.behaviour.fail_bootstrap = True
    second = env.manager(config)
    await second.start()
    assert pod.pod_id not in env.runpod.pods
    (row,) = await env.rows(model)
    assert row["state"] in ("failed", "terminated") and row["failure"]
    pool = await env.pool(model)
    assert pool.replicas == ()
