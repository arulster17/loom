"""A provider's own events about its hosts (`take_events`, optional: the runpod
provider's create and terminate answers and refused placements) reach the run's
`events.jsonl`, next to the runner's `provisioned` and `torn_down`, including when the
provision itself fails. A provider without `take_events` changes nothing."""

import asyncio
import json
from typing import Any

from loom_bench.providers.base import Host, HostRequest
from loom_bench.providers.mock import MockProvider
from loom_bench.runner import run_experiment

from .conftest import mock_experiment


class Eventful(MockProvider):
    """The mock, plus provider events at provision and teardown, as the runpod provider
    records them."""

    def __init__(self, *, fail_provision: bool = False) -> None:
        super().__init__(hourly_micros=1_000_000)
        self.fail_provision = fail_provision
        self.pending: list[dict[str, Any]] = []

    def take_events(self) -> list[dict[str, Any]]:
        out, self.pending = self.pending, []
        return out

    async def provision(self, req: HostRequest) -> Host:
        if self.fail_provision:
            self.pending.append({"kind": "pod_create_answer", "pod": "p1", "answer": {"id": "p1"}})
            self.pending.append(
                {"kind": "pod_misplaced", "pod": "p1", "data_center": "US-TX-3", "lived_s": 1.5}
            )
            raise RuntimeError("pod p1 was placed in US-TX-3; terminated")
        host = await super().provision(req)
        self.pending.append({"kind": "pod_create_answer", "pod": host.host_id, "answer": {}})
        return host

    async def teardown(self, host: Host) -> None:
        await super().teardown(host)
        self.pending.append({"kind": "pod_terminated", "pod": host.host_id, "delete_status": 204})


def events_file(ctx: Any, outcome: Any) -> list[dict[str, Any]]:
    path = ctx.out_dir / str(outcome.experiment_id) / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_provider_events_reach_the_runs_events(ctx) -> None:
    ctx.provider = Eventful()
    outcome = asyncio.run(run_experiment(mock_experiment(), ctx))
    assert outcome.status.value == "completed", outcome.reason
    events = events_file(ctx, outcome)
    order = [e["kind"] for e in events if e["kind"] != "engine_started"]
    i = order.index("provisioned")
    assert order[i - 1] == "pod_create_answer"
    assert order.index("pod_terminated") < order.index("torn_down")
    assert [e["kind"] for e in outcome.events] == [e["kind"] for e in events]


def test_provider_events_are_written_when_the_provision_fails(ctx) -> None:
    ctx.provider = Eventful(fail_provision=True)
    outcome = asyncio.run(run_experiment(mock_experiment(), ctx))
    assert outcome.status.value == "failed"
    events = events_file(ctx, outcome)
    kinds = [e["kind"] for e in events]
    assert kinds.count("pod_misplaced") == 1 and "provisioned" not in kinds
    misplaced = next(e for e in events if e["kind"] == "pod_misplaced")
    assert (misplaced["pod"], misplaced["data_center"], misplaced["lived_s"]) == (
        "p1",
        "US-TX-3",
        1.5,
    )


def test_a_provider_without_take_events_changes_nothing(ctx) -> None:
    ctx.provider = MockProvider(hourly_micros=1_000_000)
    outcome = asyncio.run(run_experiment(mock_experiment(), ctx))
    assert outcome.status.value == "completed", outcome.reason
    kinds = {e["kind"] for e in events_file(ctx, outcome)}
    assert not kinds & {"pod_create_answer", "pod_misplaced", "pod_terminated"}
