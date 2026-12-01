"""Which lease-record calls the manager makes, for the lease writer's IAM grant
(infra/aws/platform/iam.tf, `aws_iam_user_policy.poolmgr_lease_writer`; README.md "M4").

The live check in that README gates on put, get-of-an-existing-record and delete
(a delete of a missing key needs no s3:ListBucket). It does not gate on a get of a missing
record, whose answer (404 or 403) depends on the prefix-conditioned s3:ListBucket, because
the manager never reads a record. This test pins that: through bring-up, renewal, a
restart (adoption) and a termination, the manager calls `put` and `delete` only. If a
caller of `LeaseRecords.get` is added, it fails here, and the README's live check and the
grant must be revisited before M4.
"""

from __future__ import annotations

from collections import Counter

from poolmgr_fakes import (
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    serving_config,
    tick,
    unique_model_id,
)

from loom_platform.pool import wake_key
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.leases import LeaseRecord, MemoryLeaseRecords


class CountingLeaseRecords(MemoryLeaseRecords):
    """`MemoryLeaseRecords` that counts each call by name."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: Counter[str] = Counter()

    async def put(self, record: LeaseRecord) -> None:
        self.calls["put"] += 1
        await super().put(record)

    async def get(self, pod_id: str) -> LeaseRecord | None:
        self.calls["get"] += 1
        return await super().get(pod_id)

    async def delete(self, pod_id: str) -> None:
        self.calls["delete"] += 1
        await super().delete(pod_id)


async def test_manager_puts_and_deletes_lease_records_and_never_gets(env: FakeServing) -> None:
    model = unique_model_id()
    config = serving_config([model], lifecycle={"lease_ttl_s": 600, "lease_renew_every_s": 60})
    leases = CountingLeaseRecords()
    manager = env.manager(config, leases=leases)
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.redis.delete(wake_key(model))
    assert pod.pod_id in leases.records, "no record written at bring-up"

    # A renewal writes the record again.
    puts = leases.calls["put"]
    env.clock.set(max(env.clock(), pod.leases[-1][0] + 60))
    await tick(manager, env.clock)
    assert leases.calls["put"] > puts, "renewal wrote no record"

    # A restarted manager adopts the pod without reading its record.
    await manager.stop()
    manager = env.manager(config, leases=leases)
    await manager.start()
    await tick(manager, env.clock)
    assert env.runpod.has(pod.pod_id), "the restart lost the pod"

    # Renewals fail until the lease is near its end: the pod is failed and terminated, and
    # its record deleted.
    _, lease_until = pod.leases[-1]
    pod.behaviour.fail_lease = True
    env.clock.set(lease_until - 60)
    for _ in range(5):
        await tick(manager, env.clock)
        if not env.runpod.has(pod.pod_id):
            break
    assert not env.runpod.has(pod.pod_id), "never terminated"
    assert pod.pod_id not in leases.records, "record not deleted after termination"
    assert leases.calls["delete"] >= 1

    assert leases.calls["get"] == 0, (
        "the manager now reads lease records: recheck the lease writer's s3:ListBucket grant "
        "and the live check in infra/aws/platform/README.md before M4"
    )
    assert set(leases.calls) == {"put", "delete"}, leases.calls
    await manager.stop()
