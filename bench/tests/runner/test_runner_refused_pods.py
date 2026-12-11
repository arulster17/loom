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
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from loom_bench.experiment import load_experiment
from loom_bench.providers.base import Host, HostRequest
from loom_bench.providers.mock import MockProvider
from loom_bench.providers.runpod import unknown_create_facts
from loom_bench.providers.runpod_api import RunpodApiError
from loom_bench.refused_pods import (
    RECORD_FILE,
    RECORD_KIND,
    excluded_note,
    refused_before_engine,
    refused_pod_refusals,
    write_record,
)
from loom_bench.run_record import RUN_RECORD_FILE, RUN_RECORD_KIND, run_facts
from loom_bench.runner import PlanRefused, plan_experiment, run_experiment
from loom_bench.store.db import session_scope
from loom_bench.store.models import BenchExperiment, BenchSpend

from .conftest import RUNPOD_SMOKE_FP8, mock_experiment
from .test_budget import Clock, _experiment, _guard, _host

T_START = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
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


class FailedCreateMadeAPod(Refusing):
    """The mock, as the runpod provider records a create that answered 503 although
    RunPod made the pod: found by name, terminated, refused (`create_failed`)."""

    async def provision(self, req: HostRequest) -> Host:
        pod = self.pod
        self.pending.append(
            {"kind": "pod_terminated", "pod": pod, "reason": "create failed; found by name"}
        )
        failed = {
            **refusal(pod, accrued=3_300),
            "reason": "create_failed",
            "error": f"pod {pod} was made by a create that failed (503); terminated",
            "create_status": 503,
        }
        del failed["volume"]
        self.pending.append({"kind": "pod_refused", **failed})
        raise RuntimeError("POST /pods: 503 Service Unavailable")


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


def test_a_pod_a_failed_create_made_is_in_the_spend_and_holds_the_next_run(ctx) -> None:
    # A create that answered 503 though RunPod made the pod: the pod was billed, so it
    # is one spend row like any refused pod, and the next RunPod run waits for the owner.
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    ctx.provider = FailedCreateMadeAPod("p3")
    outcome = asyncio.run(run_experiment(exp, ctx))
    assert outcome.status.value == "failed" and outcome.spent_micros == 3_300
    (row,) = spend_rows(ctx.db_url, outcome.experiment_id)
    assert (row.resource_id, row.amount_micros) == ("p3", 3_300)
    assert row.basis["refused_before_engine"]["reason"] == "create_failed"
    assert row.basis["excludes"] is None
    run_dir = ctx.out_dir / str(outcome.experiment_id)
    assert json.loads((run_dir / RECORD_FILE).read_text())["pods"][0]["pod"] == "p3"
    ctx.provider = None
    _, plan = plan_experiment(exp, ctx)
    assert not plan.ok and any("--after-refused-pod p3" in r for r in plan.refusals)
    told = dataclasses.replace(ctx, after_refused_pods=frozenset({"p3"}))
    _, after = plan_experiment(exp, told)
    assert after.ok, after.refusals


# --- a persistent volume: the estimate leaves its charge out, and says so ------------------


def volume_refusal(pod: str = "p1") -> dict:
    return {**refusal(pod), "excludes": "persistent volume charge"}


def test_a_volume_refusals_spend_row_says_what_it_leaves_out(db) -> None:
    exp_id = _experiment(db, kind="runpod")
    _guard(db, exp_id, Clock()).add_refused(volume_refusal())
    (row,) = spend_rows(db, exp_id)
    assert row.basis["excludes"] == "persistent volume charge"
    assert row.amount_micros == 5_000  # the pod's estimate only


def test_the_plans_refusal_says_the_volume_must_be_checked(db) -> None:
    runpod_run(db, volume_refusal("p1"))
    (why,) = refusals_for(db)
    assert "leaves out the persistent volume charge" in why
    assert "volume is deleted" in why and "RunPod's billing" in why
    runpod_run(db, refusal("p2") | {"reason": "misplaced"})
    (plain,) = refusals_for(db)
    assert "leaves out" not in plain


def test_excluded_note_is_empty_without_excludes() -> None:
    assert excluded_note(refusal()) == ""
    note = excluded_note(volume_refusal())
    assert "persistent volume charge" in note and "volume is deleted" in note


def test_the_record_lists_what_its_spend_leaves_out(tmp_path: Path) -> None:
    def record(*refused: dict) -> dict:
        path = write_record(
            tmp_path,
            experiment_id=uuid.uuid4(),
            experiment="runpod-smoke-fp8",
            git_sha=None,
            status="failed",
            reason=None,
            spent_micros=5_000,
            refused=refused,
            started_at=T_START,
            ended_at=T_START,
        )
        return json.loads(path.read_text())

    assert record(refusal("p1") | {"reason": "misplaced"})["spent_excludes"] == []
    doc = record(volume_refusal("p1"), refusal("p2") | {"reason": "misplaced"})
    assert doc["spent_excludes"] == ["persistent volume charge"]


# --- a failed create whose pod is not known (pod_create_unknown) ----------------------------


class UnknownCreate(Refusing):
    """The mock, as the runpod provider records a create that answered 503 when the search
    by name then failed or found no pod: whether RunPod made a pod is not known. The
    event's facts come from the provider's own `unknown_create_facts`."""

    def __init__(self, name: str = "loom-bench-abcd1234-1700000000-a1b2c3", **kw: Any) -> None:
        super().__init__(name)
        self.search_error = kw.get("search_error")

    async def provision(self, req: HostRequest) -> Host:
        error = RunpodApiError("POST", "/pods", 503, "service unavailable")
        facts = unknown_create_facts(self.pod, error, lived_s=2.0, search_error=self.search_error)
        self.pending.append({"kind": "pod_create_unknown", **facts})
        raise error


def test_an_unknown_create_is_held_and_recorded_until_it_is_named(ctx) -> None:
    # The create got a 503 and the search found no pod: $0 in the spend with the note,
    # both records list it, and the next RunPod plan is refused until it is named.
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    ctx.provider = UnknownCreate()
    name = ctx.provider.pod
    outcome = asyncio.run(run_experiment(exp, ctx))
    assert outcome.status.value == "failed" and outcome.spent_micros == 0
    (row,) = spend_rows(ctx.db_url, outcome.experiment_id)
    assert (row.resource_id, row.amount_micros) == (name, 0)
    assert row.basis["note"] == "unknown pod: RunPod's billing is the record"
    assert row.basis["accrued_with_host"] is False
    assert row.basis["refused_before_engine"]["reason"] == "create_unknown"
    run_dir = ctx.out_dir / str(outcome.experiment_id)
    refused = json.loads((run_dir / RECORD_FILE).read_text())
    assert refused["unknown_creates"] == [name]
    (pod,) = refused["pods"]
    assert (pod["pod"], pod["reason"], pod["terminated"]) == (name, "create_unknown", None)
    record = json.loads((run_dir / RUN_RECORD_FILE).read_text())
    assert record["kind"] == RUN_RECORD_KIND and record["unknown_creates"] == [name]
    ctx.provider = None
    _, plan = plan_experiment(exp, ctx)
    assert not plan.ok  # `bench plan` exits 3
    (why,) = [r for r in plan.refusals if name in r]
    assert "not known" in why and f"--after-refused-pod {name}" in why
    assert "pod list" in why and "RunPod's billing" in why
    told = dataclasses.replace(ctx, after_refused_pods=frozenset({name}))
    _, after = plan_experiment(exp, told)
    assert after.ok, after.refusals


def test_an_unknown_create_whose_search_failed_is_held_the_same_way(ctx) -> None:
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    ctx.provider = UnknownCreate(search_error="RunpodApiError: GET /pods: 403 forbidden")
    name = ctx.provider.pod
    outcome = asyncio.run(run_experiment(exp, ctx))
    (row,) = spend_rows(ctx.db_url, outcome.experiment_id)
    assert row.amount_micros == 0
    assert "403" in row.basis["refused_before_engine"]["search_error"]
    ctx.provider = None
    _, plan = plan_experiment(exp, ctx)
    assert not plan.ok and any(f"--after-refused-pod {name}" in r for r in plan.refusals)


# --- every run's own record (run-record.json) ----------------------------------------------


def test_every_run_writes_its_record_with_its_commit(ctx) -> None:
    outcome = asyncio.run(run_experiment(mock_experiment(), ctx))
    doc = json.loads((ctx.out_dir / str(outcome.experiment_id) / RUN_RECORD_FILE).read_text())
    assert doc["kind"] == RUN_RECORD_KIND
    assert doc["experiment_id"] == str(outcome.experiment_id)
    assert doc["status"] == outcome.status.value
    assert doc["spent_micros"] == outcome.spent_micros and doc["spent_is_estimate"] is True
    with session_scope(ctx.db_url) as s:
        row = s.get(BenchExperiment, outcome.experiment_id)
        assert doc["git_sha"] == row.git_sha
    assert "git_dirty" in doc and doc["unknown_creates"] == []
    assert doc["engine_started_cells"]  # the mock's engines started
    # When the run began and ended (M4's driver orders the smoke runs by them), and the
    # pods its events name (the mock's hosts).
    started, ended = (datetime.fromisoformat(doc[k]) for k in ("started_at", "ended_at"))
    assert started <= ended
    assert doc["pods_seen"]


def test_run_facts_name_every_pod_the_events_name() -> None:
    events = [
        {"kind": "pod_create_answer", "pod": "p1", "answer": {}},
        {"kind": "provisioned", "host": "p1"},
        {"kind": "pod_refused", "pod": "p2"},
        {"kind": "pod_misplaced", "pod": "p3"},
        {"kind": "pod_create_unknown", "pod": "loom-bench-x"},
        {"kind": "engine_started", "cell": "vllm"},
    ]
    assert run_facts(events)["pods_seen"] == ["p1", "p2", "p3", "loom-bench-x"]
    assert run_facts([{"kind": "after_refused_pods", "pods": ["p9"]}])["pods_seen"] == []


def test_an_unknown_creates_records_carry_the_runs_times_and_its_name(ctx) -> None:
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    ctx.provider = UnknownCreate()
    name = ctx.provider.pod
    outcome = asyncio.run(run_experiment(exp, ctx))
    run_dir = ctx.out_dir / str(outcome.experiment_id)
    record = json.loads((run_dir / RUN_RECORD_FILE).read_text())
    refused = json.loads((run_dir / RECORD_FILE).read_text())
    assert record["pods_seen"] == [name]
    assert (refused["started_at"], refused["ended_at"]) == (
        record["started_at"],
        record["ended_at"],
    )


def test_a_run_the_planner_refused_writes_its_record_with_no_pod(ctx) -> None:
    # The run the driver's check allowed may still be refused by the bench's own plan (here
    # the hold on an unknown create): it made no pod and spent nothing, and its record says
    # so, so the driver can match the start it allowed to it.
    exp = load_experiment(RUNPOD_SMOKE_FP8)
    ctx.provider = UnknownCreate()
    asyncio.run(run_experiment(exp, ctx))
    ctx.provider = None
    try:
        asyncio.run(run_experiment(exp, ctx))
    except PlanRefused as e:
        refused_id = e.experiment_id
    else:
        raise AssertionError("the plan was not refused")
    doc = json.loads((ctx.out_dir / str(refused_id) / RUN_RECORD_FILE).read_text())
    assert doc["status"] == "aborted" and doc["reason"].startswith("refused by planner")
    assert doc["pods_seen"] == [] and doc["spent_micros"] == 0
    assert doc["started_at"] <= doc["ended_at"]
    assert not (ctx.out_dir / str(refused_id) / RECORD_FILE).exists()
