"""Pods refused before their engine started (the owner's decision of 2026-12-11,
docs/phase1-m4-spec.md §9 answer 20): "record it with its cost and tell me before
creating another ... Yes, count refused pods' money in the bench's spend."

- Money: a `pod_refused` provider event goes into the bench's spend once, as one row
  (`BudgetGuard.add_refused`): its `accrued_micros` at create, 0 at start (the host's
  own rows count it). It can cross max_spend only the way any pod's accrual can.
- Record: a run whose pods were all refused before any engine started writes
  `refused-before-engine.json` (M4's driver reads it); any other run does not.
- "Tell me before creating another": the next RunPod plan is refused until each refused
  pod of the last RunPod run is named with `--after-refused-pod`."""

import asyncio
import dataclasses
import json
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from loom_bench.experiment import load_experiment
from loom_bench.providers.base import Host, HostRequest
from loom_bench.providers.mock import MockProvider
from loom_bench.refused_pods import (
    RECORD_FILE,
    RECORD_KIND,
    refused_before_engine,
    refused_pod_refusals,
)
from loom_bench.runner import plan_experiment, run_experiment
from loom_bench.store.db import session_scope
from loom_bench.store.models import BenchExperiment, BenchSpend

from .conftest import RUNPOD_SMOKE_FP8, mock_experiment
from .test_budget import Clock, _experiment, _guard, _host

RUNPOD = SimpleNamespace(provider=SimpleNamespace(kind="runpod"))
MOCK = SimpleNamespace(provider=SimpleNamespace(kind="mock"))


def refusal(pod: str = "p1", *, stage: str = "create", accrued: int | None = 5_000) -> dict:
    return {
        "pod": pod,
        "stage": stage,
        "reason": "persistent_volume",
        "error": f"pod {pod}'s create answer has a persistent volume ({{'size': 20}})",
        "terminated": True,
        "lived_s": 12.0,
        "hourly_micros": 1_500_000,
        "accrued_micros": accrued,
        "accrued_by": "refusal" if stage == "create" else "host",
        "volume": {"size": 20},
    }


def spend_rows(db: str, exp_id: Any) -> list[BenchSpend]:
    with session_scope(db) as s:
        rows = list(s.scalars(select(BenchSpend).where(BenchSpend.experiment_id == exp_id)))
        s.expunge_all()
        return rows


# --- the guard: one row per refusal, no double count, the cap as for any pod ------------


def test_a_refusal_at_create_is_one_spend_row(db) -> None:
    exp_id, clock = _experiment(db, kind="runpod"), Clock()
    guard = _guard(db, exp_id, clock)
    assert guard.add_refused(refusal(accrued=12_345)) == 12_345
    (row,) = spend_rows(db, exp_id)
    assert (row.resource_id, row.amount_micros) == ("p1", 12_345)
    assert row.basis["refused_before_engine"]["reason"] == "persistent_volume"
    assert row.basis["estimate"] is True and row.basis["accrued_with_host"] is False
    with session_scope(db) as s:
        assert s.get(BenchExperiment, exp_id).spent_micros == 12_345


def test_a_refusal_at_start_adds_nothing_to_the_hosts_own_accrual(db) -> None:
    exp_id, clock = _experiment(db, kind="runpod"), Clock()
    guard = _guard(db, exp_id, clock)
    host = _host(3_600_000)  # 1000 micros/s
    guard.add_host(host)
    clock.advance(10)
    guard.accrue()
    assert guard.add_refused(refusal(host.host_id, stage="start", accrued=None)) == 10_000
    clock.advance(5)
    guard.remove_host(host)
    assert guard.spent_micros == 15_000  # the host's 15 s, counted once
    rows = spend_rows(db, exp_id)
    (fact,) = [r for r in rows if "refused_before_engine" in r.basis]
    assert fact.amount_micros == 0 and fact.basis["accrued_with_host"] is True


def test_a_refusal_crosses_max_spend_only_as_a_pods_accrual_does(db) -> None:
    # The same money as a refusal and as a host's accrual: the same spend, the same trip.
    cap = 1_000_000
    refused_id, host_id = _experiment(db, kind="runpod"), _experiment(db, kind="runpod")
    clock = Clock()
    by_refusal = _guard(db, refused_id, clock, cap=cap)
    by_host = _guard(db, host_id, clock, cap=cap)
    by_refusal.add_refused(refusal(accrued=1_500_000))
    by_host.add_host(_host(3_600_000))
    clock.advance(1_500)
    by_host.accrue()
    assert by_refusal.spent_micros == by_host.spent_micros == 1_500_000
    assert by_refusal.tripped.is_set() and by_host.tripped.is_set()
    assert by_refusal.reason == by_host.reason


def test_a_refusal_under_the_cap_does_not_trip(db) -> None:
    exp_id = _experiment(db, kind="runpod")
    guard = _guard(db, exp_id, Clock(), cap=1_000_000)
    guard.add_refused(refusal(accrued=999_999))
    assert not guard.tripped.is_set()


# --- the runner: the refusal reaches the spend and the run's record ------------------------


class Refusing(MockProvider):
    """The mock, refusing its pod at create as the runpod provider records it."""

    def __init__(self, pod: str = "p1") -> None:
        super().__init__(hourly_micros=1_000_000)
        self.pod = pod
        self.pending: list[dict[str, Any]] = []

    def take_events(self) -> list[dict[str, Any]]:
        out, self.pending = self.pending, []
        return out

    async def provision(self, req: HostRequest) -> Host:
        pod = self.pod
        self.pending.append({"kind": "pod_create_answer", "pod": pod, "answer": {"id": pod}})
        self.pending.append({"kind": "pod_refused", **refusal(pod, accrued=5_000)})
        raise RuntimeError(f"pod {pod}'s create answer has a persistent volume; terminated")


def test_a_refused_pod_is_in_the_runs_spend_and_its_record(ctx) -> None:
    ctx.provider = Refusing()
    outcome = asyncio.run(run_experiment(mock_experiment(), ctx))
    assert outcome.status.value == "failed"
    assert outcome.spent_micros == 5_000
    (row,) = spend_rows(ctx.db_url, outcome.experiment_id)
    assert (row.resource_id, row.amount_micros) == ("p1", 5_000)
    run_dir = ctx.out_dir / str(outcome.experiment_id)
    events = [json.loads(x) for x in (run_dir / "events.jsonl").read_text().splitlines()]
    assert [e["kind"] for e in events].count("pod_refused") == 1
    doc = json.loads((run_dir / RECORD_FILE).read_text())
    assert doc["kind"] == RECORD_KIND and doc["engine_started"] is False
    assert (doc["experiment_id"], doc["spent_micros"], doc["spent_usd"]) == (
        str(outcome.experiment_id),
        5_000,
        "0.005",
    )
    (pod,) = doc["pods"]
    assert (pod["pod"], pod["reason"], pod["stage"], pod["accrued_micros"]) == (
        "p1",
        "persistent_volume",
        "create",
        5_000,
    )


def test_the_record_is_read_from_the_events_only() -> None:
    refused = {"kind": "pod_refused", "pod": "p1"}
    assert refused_before_engine([]) is None
    assert refused_before_engine([{"kind": "provisioned"}]) is None
    assert refused_before_engine([refused]) == [refused]
    # An engine that started on any pod: an ordinary run, counted (the stricter reading).
    assert refused_before_engine([{"kind": "engine_started"}, refused]) is None
    assert refused_before_engine([refused, {"kind": "engine_started"}]) is None


# --- "tell me before creating another" ---------------------------------------------------


def runpod_run(db: str, *refusals: dict, abort_reason: str | None = None) -> Any:
    exp_id = _experiment(db, kind="runpod")
    guard = _guard(db, exp_id, Clock())
    for r in refusals:
        guard.add_refused(r)
    if abort_reason is not None:
        with session_scope(db) as s:
            s.get(BenchExperiment, exp_id).abort_reason = abort_reason
    return exp_id


def refusals_for(db: str, exp: Any = RUNPOD, acked: tuple[str, ...] = ()) -> list[str]:
    with session_scope(db) as s:
        return refused_pod_refusals(s, exp, acked)


def test_the_next_runpod_run_waits_for_the_owner_to_be_told(db) -> None:
    exp_id = runpod_run(db, refusal("p1"))
    (why,) = refusals_for(db)
    assert "p1" in why and str(exp_id) in why and "persistent_volume" in why
    assert "--after-refused-pod p1" in why and "$0.0050" in why
    assert refusals_for(db, acked=("p1",)) == []


def test_every_refused_pod_must_be_named(db) -> None:
    runpod_run(db, refusal("p1"), refusal("p2", stage="start", accrued=None))
    assert len(refusals_for(db, acked=("p1",))) == 1
    assert refusals_for(db, acked=("p1", "p2")) == []


def test_a_name_that_is_not_a_refused_pod_is_refused(db) -> None:
    runpod_run(db, refusal("p1"))
    assert any("p9" in r for r in refusals_for(db, acked=("p1", "p9")))
    runpod_run(db)  # a later run with no refusal: an old name no longer opens the way
    (stale,) = refusals_for(db, acked=("p1",))
    assert "--after-refused-pod p1" in stale and "not a pod refused" in stale


def test_a_run_the_planner_refused_does_not_hide_a_refusal(db) -> None:
    runpod_run(db, refusal("p1"))
    runpod_run(db, abort_reason="refused by planner: the last RunPod run had pod p1 refused")
    assert len(refusals_for(db)) == 1


def test_a_later_run_without_a_refusal_clears_it(db) -> None:
    runpod_run(db, refusal("p1"))
    runpod_run(db)  # started after the owner was told
    assert refusals_for(db) == []


def test_other_providers_are_not_held(db) -> None:
    runpod_run(db, refusal("p1"))
    assert refusals_for(db, MOCK) == []
    assert refusals_for(db, MOCK, acked=("p1",)) != []  # the flag is for RunPod runs


def test_bench_plan_refuses_the_fp8_smoke_after_a_refusal(ctx) -> None:
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    _, before = plan_experiment(exp, ctx)
    assert before.ok, before.refusals
    runpod_run(ctx.db_url, refusal("p1"))
    _, blocked = plan_experiment(exp, ctx)
    assert not blocked.ok and any("--after-refused-pod p1" in r for r in blocked.refusals)
    told = dataclasses.replace(ctx, after_refused_pods=frozenset({"p1"}))
    _, after = plan_experiment(exp, told)
    assert after.ok, after.refusals


def test_the_ack_is_recorded_in_the_run(ctx) -> None:
    runpod_run(ctx.db_url, refusal("p1"))
    told = dataclasses.replace(ctx, after_refused_pods=frozenset({"p1"}), provider=Refusing("p2"))
    outcome = asyncio.run(run_experiment(load_experiment(RUNPOD_SMOKE_FP8), told))
    (ack,) = [e for e in outcome.events if e["kind"] == "after_refused_pods"]
    assert ack["pods"] == ["p1"]
    # Its own pod was refused again: the next run needs the owner told once more.
    _, plan = plan_experiment(load_experiment(RUNPOD_SMOKE_FP8), told)
    assert not plan.ok and any("--after-refused-pod p2" in r for r in plan.refusals)
