"""A candidate gated against a baseline evaluated in an earlier experiment
(`quality.baseline`), as the 70B FP8 run is gated against BF16 run cf4d1614: the stored
samples, divergence reference and noise floor stand in for a baseline cell, checked at
plan time, and tasks only one side ran are reported, not gated."""

import asyncio
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from loom_bench.budget import load_budget
from loom_bench.jobs import EvalJob
from loom_bench.prices import load_prices
from loom_bench.providers.mock import MockProvider
from loom_bench.quality.gate import GateDecision
from loom_bench.quality.runner import gate_against_baseline
from loom_bench.quality.suite import load_suite
from loom_bench.registry import load_registry
from loom_bench.runner import (
    RunnerContext,
    gate_stored,
    load_stored_baseline,
    plan_experiment,
    read_samples,
    run_experiment,
)
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchEvalRun, BenchGateDecision

from .conftest import mock_experiment, write_yaml

pytestmark = [pytest.mark.timeout(240), pytest.mark.xdist_group("stored-baseline")]

SUITE = {
    "suite": "stored-baseline",
    "model": "qwen3-8b",
    "seed": 1234,
    "gate": {"threshold": 0.06, "min_samples": 50, "n_boot": 1000},
    "tasks": [
        {"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 60, "seed": 7}},
        {"name": "json_schema", "kind": "json_schema"},
        # Added after the baseline ran (as tool_calling_strict is for the 70B FP8 run).
        {"name": "arithmetic_new", "kind": "toy_arithmetic", "params": {"n": 60, "seed": 8}},
    ],
    # Hard limits at mock scale. The mock's divergence, measured (12 prompts x 16 tokens,
    # jitter 0.25 a side; deterministic per config): noise 0.3 gives KL 0.068 / top-1
    # 87.5%, noise 0.5 KL 0.110 / 78.6%; the jittery baseline's own floor reaches self-KL
    # 0.043 / self top-1 89.1%. Stricter on both axes than the 5dc44a8 rule's effective
    # limits here (2 x that floor: KL 0.086, top-1 78.1%, with a 60% ceiling).
    "divergence": {
        "prompts": 12,
        "top_k": 5,
        "max_new_tokens": 16,
        "max_kl": 0.08,
        "min_top1": 0.83,
    },
    "subsets": {
        "then": ["arithmetic", "json_schema"],
        "now": ["arithmetic", "json_schema", "arithmetic_new"],
        "new_only": ["arithmetic_new"],
    },
}
JITTER = {"logprob_jitter": 0.25}


class RecordingProvider(MockProvider):
    def __init__(self) -> None:
        super().__init__(hourly_micros=1_000_000)
        self.eval_jobs: list[EvalJob] = []

    async def run_eval(self, host, job):
        self.eval_jobs.append(EvalJob.model_validate_json(job.model_dump_json()))
        return await super().run_eval(host, job)


def _ctx(tmp: Path) -> RunnerContext:
    db = f"sqlite:///{tmp / 'loom.db'}"
    upgrade(db)
    return RunnerContext(
        db_url=db,
        out_dir=tmp / "results",
        registry=load_registry(),
        prices=load_prices(),
        budget=load_budget(),
    )


def _baseline_ref(ctx: RunnerContext, experiment_id) -> dict[str, str]:
    with session_scope(ctx.db_url) as s:
        (config,) = set(
            s.scalars(
                select(BenchEvalRun.config_hash).where(BenchEvalRun.experiment_id == experiment_id)
            )
        )
    return {"experiment": str(experiment_id), "config_hash": config}


# Logits drifted past the hard limits, answers unchanged: its tasks pass, and the
# divergence alone must block it (the 5dc44a8 rule made this a non-blocking REVIEW).
DRIFTED = {"name": "drifted", "mock": {**JITTER, "logprob_noise": 0.5}}


def _candidate(suite: Path, baseline: dict[str, str], subset: str = "now", extra=(), **over):
    doc = {
        "name": "fp8-like",
        "variants": [
            # Another engine's kernels: realistic noise, inside the limits.
            {"name": "noisy-kernels", "mock": {**JITTER, "logprob_noise": 0.3}},
            {"name": "broken", "mock": {**JITTER, "degrade": 0.3, "logprob_noise": 3.0}},
            *extra,
        ],
        "workloads": [],
        "quality": {"suite": str(suite), "subset": subset, "baseline": baseline},
        **over,
    }
    return mock_experiment(**doc)


@pytest.fixture(scope="module")
def stored(tmp_path_factory):
    """A BF16-like baseline experiment, run once: quality only, the older task list."""
    tmp = tmp_path_factory.mktemp("stored-baseline")
    ctx = _ctx(tmp)
    suite = write_yaml(tmp / "suite.yaml", SUITE)
    base = mock_experiment(
        name="bf16-like",
        variants=[{"name": "base", "mock": JITTER}],
        workloads=[],
        quality={"suite": str(suite), "subset": "then", "baseline_variant": "base"},
    )
    ctx.provider = MockProvider(hourly_micros=1_000_000)
    outcome = asyncio.run(run_experiment(base, ctx))
    assert outcome.status.value == "completed", outcome.reason
    return ctx, suite, _baseline_ref(ctx, outcome.experiment_id)


@pytest.fixture(scope="module")
def gated(stored):
    """The candidate experiment, gated against the stored baseline."""
    ctx, suite, ref = stored
    ctx.provider = RecordingProvider()
    outcome = asyncio.run(run_experiment(_candidate(suite, ref, extra=[DRIFTED]), ctx))
    return outcome, ctx.provider, ref


def test_quality_takes_exactly_one_baseline():
    ref = {"experiment": "cf4d1614-2453-4ad4-b345-afd6b769a52d", "config_hash": "a" * 64}
    with pytest.raises(ValidationError, match="exactly one of baseline_variant or baseline"):
        mock_experiment(quality={"suite": "x", "baseline_variant": "a", "baseline": ref})
    with pytest.raises(ValidationError, match="exactly one of baseline_variant or baseline"):
        mock_experiment(quality={"suite": "x"})
    with pytest.raises(ValidationError, match="config_hash"):
        mock_experiment(quality={"suite": "x", "baseline": {**ref, "config_hash": "eff0371d"}})
    exp = mock_experiment(quality={"suite": "x", "baseline": ref})
    assert exp.quality is not None and exp.quality.baseline_variant is None
    # A smoke may name a stored baseline; the plan checks that its items pair.
    smoke = mock_experiment(smoke=True, quality={"suite": "x", "baseline": ref, "limit": 2})
    assert smoke.quality is not None and smoke.quality.baseline is not None


SMOKE_LIMIT = 6


@pytest.fixture(scope="module")
def stored_both(tmp_path_factory):
    """The same baseline config stored twice in a DB of its own (so these runs never meet
    the other tests' by config hash): full size, and at a smoke's `quality.limit`, as
    95cde129 and aws-smoke-g6e 80ff5648 stored the vLLM BF16 evaluation the SGLang run and
    its smoke are gated against."""
    tmp = tmp_path_factory.mktemp("stored-smoke")
    ctx = _ctx(tmp)
    suite = write_yaml(tmp / "suite.yaml", SUITE)
    refs = []
    for over in ({}, {"smoke": True}):
        quality = {"suite": str(suite), "subset": "then", "baseline_variant": "base"}
        if over:
            quality["limit"] = SMOKE_LIMIT
        base = mock_experiment(
            name="bf16-like",
            variants=[{"name": "base", "mock": JITTER}],
            workloads=[],
            quality=quality,
            **over,
        )
        ctx.provider = MockProvider(hourly_micros=1_000_000)
        outcome = asyncio.run(run_experiment(base, ctx))
        assert outcome.status.value == "completed", outcome.reason
        refs.append(_baseline_ref(ctx, outcome.experiment_id))
    full, smoke = refs
    assert full["config_hash"] == smoke["config_hash"]
    return ctx, suite, full, smoke


def _smoke_candidate(suite: Path, baseline: dict[str, str], limit: int = SMOKE_LIMIT):
    exp = _candidate(suite, baseline, subset="then", smoke=True)
    doc = exp.model_dump(mode="json")
    doc["quality"]["limit"] = limit
    return type(exp).model_validate(doc)


def test_a_smoke_pairs_with_a_baseline_stored_at_its_own_limit(stored_both):
    ctx, suite, _, stored_smoke = stored_both
    smoke = _smoke_candidate(suite, stored_smoke)
    _, plan = plan_experiment(smoke, ctx)
    assert plan.ok, plan.refusals
    provider = RecordingProvider()
    ctx.provider = provider
    outcome = asyncio.run(run_experiment(smoke, ctx))
    assert outcome.status.value == "completed", outcome.reason
    assert [j.divergence for j in provider.eval_jobs] == ["score", "score"]
    for job in provider.eval_jobs:
        assert job.reference is not None
        assert job.reference.config_hash == stored_smoke["config_hash"]
        assert len(job.reference.prompts) == SMOKE_LIMIT
    label = f"{stored_smoke['experiment'][:8]}/{stored_smoke['config_hash'][:12]}"
    assert {g.baseline for g in outcome.gates} == {label}


def test_capped_and_full_size_sides_never_pair(stored_both):
    ctx, suite, full, stored_smoke = stored_both
    # A smoke against a full-size baseline, and a full run against a smoke's.
    assert "would not pair" in _refusal(ctx, _smoke_candidate(suite, full))
    assert "would not pair" in _refusal(ctx, _candidate(suite, stored_smoke, subset="then"))
    # Another limit does not pair either.
    other = _smoke_candidate(suite, stored_smoke, limit=SMOKE_LIMIT - 2)
    assert "would not pair" in _refusal(ctx, other)


def test_every_cell_is_scored_on_the_stored_reference(gated):
    outcome, provider, ref = gated
    assert outcome.status.value == "completed", outcome.reason
    assert [j.divergence for j in provider.eval_jobs] == ["score", "score", "score"]
    for job in provider.eval_jobs:
        assert job.reference is not None
        assert job.reference.config_hash == ref["config_hash"]
        assert job.reference.self_divergence is not None  # the baseline's noise floor
        assert job.tasks == ["arithmetic", "json_schema", "arithmetic_new"]
    (event,) = [e for e in outcome.events if e["kind"] == "stored_baseline"]
    assert event["config_hash"] == ref["config_hash"] and event["reference"]
    assert event["tasks"] == ["arithmetic", "json_schema"]


def test_the_gate_pairs_the_shared_tasks_and_lists_the_new_one(gated, stored):
    outcome, _, ref = gated
    label = f"{ref['experiment'][:8]}/{ref['config_hash'][:12]}"
    gates = {g.cell: g for g in outcome.gates}
    assert {g.baseline for g in gates.values()} == {label}
    assert gates["noisy-kernels"].decision == "pass" and not gates["noisy-kernels"].blocked
    assert gates["broken"].decision == "fail" and gates["broken"].blocked
    assert gates["drifted"].decision == "fail" and gates["drifted"].blocked
    with session_scope(stored[0].db_url) as s:
        rows = list(
            s.scalars(
                select(BenchGateDecision).where(
                    BenchGateDecision.experiment_id == outcome.experiment_id
                )
            )
        )
    assert len(rows) == 3
    for row in rows:
        assert row.baseline_config_hash == ref["config_hash"]
        details = row.details
        assert [t["task"] for t in details["tasks"]] == ["arithmetic", "json_schema"]
        assert details["ungated"] == {"arithmetic_new": "the baseline did not run it"}
        # Divergence measured against the stored reference; its noise floor reported.
        assert details["divergence"]["result"] is not None
        limits = details["divergence"]["limits"]
        assert limits["rule"] == "absolute" and (limits["max_kl"], limits["min_top1"]) == (
            0.08,
            0.83,
        )
        assert limits["floor_measured"] and limits["self_kl"] is not None
    decisions = {r.candidate_config_hash: GateDecision.model_validate(r.details) for r in rows}
    ok = next(d for d in decisions.values() if d.decision.value == "pass")
    assert "arithmetic_new: not gated: the baseline did not run it" in ok.reasons
    # The noisy candidate is inside the hard limits on its own merits.
    assert ok.divergence.result is not None
    assert ok.divergence.result["kl"]["point"] <= 0.08
    assert ok.divergence.result["top1"]["point"] >= 0.83
    # Drifted: every task passes, and the divergence alone fails it.
    drifted = next(
        d for d in decisions.values() if d.decision.value == "fail" and d.tasks[0].verdict == "pass"
    )
    assert [t.verdict.value for t in drifted.tasks] == ["pass", "pass"]
    assert drifted.sanity.verdict.value == "pass"
    assert drifted.divergence.verdict.value == "fail"
    reason = drifted.divergence.reason
    assert "exceeds 0.0800" in reason and "is below 83.00%" in reason, reason


@pytest.fixture
def private_db(gated, stored, tmp_path) -> str:
    """A copy of the shared DB, taken after the candidate ran, for a test that writes to
    it: `gate_stored` records one more gate decision on the candidate's experiment, which
    the other tests (counting that experiment's decisions) must never see."""
    src = stored[0].db_url.removeprefix("sqlite:///")
    dst = tmp_path / "loom.db"
    with closing(sqlite3.connect(src)) as a, closing(sqlite3.connect(dst)) as b:
        a.backup(b)
    return f"sqlite:///{dst}"


def test_bench_quality_gate_re_decides_across_experiments(gated, private_db):
    outcome, _, ref = gated
    db_url = private_db
    with session_scope(db_url) as s:
        cand = s.scalars(
            select(BenchGateDecision.candidate_config_hash).where(
                BenchGateDecision.experiment_id == outcome.experiment_id,
                BenchGateDecision.decision == "pass",
            )
        ).one()
    decision, base_hash, cand_hash = gate_stored(db_url, ref["config_hash"], cand)
    assert (base_hash, cand_hash) == (ref["config_hash"], cand)
    assert decision.decision.value == "pass"
    assert decision.ungated == {"arithmetic_new": "the baseline did not run it"}
    assert decision.divergence.result is not None  # scored on that baseline's reference


def test_bench_quality_gate_never_re_decides_under_looser_limits(gated, private_db, tmp_path):
    outcome, _, ref = gated
    with session_scope(private_db) as s:
        drifted = [
            r.candidate_config_hash
            for r in s.scalars(
                select(BenchGateDecision).where(
                    BenchGateDecision.experiment_id == outcome.experiment_id,
                    BenchGateDecision.decision == "fail",
                )
            )
            if r.details["tasks"][0]["verdict"] == "pass"
        ]
    (cand,) = drifted
    looser = {**SUITE, "divergence": {**SUITE["divergence"], "max_kl": 0.5, "min_top1": 0.5}}
    no_div = {k: v for k, v in SUITE.items() if k != "divergence"}
    # The same limits under another bootstrap seed or draw count: a re-roll of the same
    # samples, which retried until one passes is a best of N.
    reseeded = {**SUITE, "seed": SUITE["seed"] + 1}
    fewer_draws = {**SUITE, "gate": {**SUITE["gate"], "n_boot": 100}}
    for doc in (looser, no_div, reseeded, fewer_draws):
        path = write_yaml(tmp_path / "looser.yaml", doc)
        with pytest.raises(ValueError, match="looser than the recorded suite"):
            gate_stored(private_db, ref["config_hash"], cand, suite=str(path))
    with session_scope(private_db) as s:  # nothing recorded
        n = s.query(BenchGateDecision).filter_by(candidate_config_hash=cand).count()
    assert n == 1
    # A stricter one is allowed, and still fails it.
    stricter = {**SUITE, "divergence": {**SUITE["divergence"], "max_kl": 0.05, "min_top1": 0.95}}
    path = write_yaml(tmp_path / "stricter.yaml", stricter)
    decision, _, _ = gate_stored(private_db, ref["config_hash"], cand, suite=str(path))
    assert decision.decision.value == "fail" and decision.blocked


def _cand_hash(private_db, outcome, decision: str) -> str:
    with session_scope(private_db) as s:
        return s.scalars(
            select(BenchGateDecision.candidate_config_hash).where(
                BenchGateDecision.experiment_id == outcome.experiment_id,
                BenchGateDecision.decision == decision,
            )
        ).first()


def test_bench_quality_gate_holds_a_re_decision_to_the_policy_it_recorded(
    gated, stored, private_db
):
    # The suite file a decision names is loosened in place after the decision: a plain
    # re-decision (no --suite) reads the file as it is now, so it is held to the policy
    # stored with the latest decision on that pair, and refused.
    outcome, _, ref = gated
    cand = _cand_hash(private_db, outcome, "pass")
    suite = stored[1]
    original = suite.read_text(encoding="utf-8")
    try:
        loosened = {
            **SUITE,
            "gate": {**SUITE["gate"], "threshold": 0.5},
            "divergence": {**SUITE["divergence"], "max_kl": 0.5},
        }
        write_yaml(suite, loosened)
        with pytest.raises(ValueError, match="as it reads now is looser than the policy") as e:
            gate_stored(private_db, ref["config_hash"], cand)
        assert "threshold 0.5 > 0.06" in str(e.value) and "max_kl 0.5 vs 0.08" in str(e.value)
    finally:
        suite.write_text(original, encoding="utf-8")
    with session_scope(private_db) as s:  # nothing recorded
        n = s.query(BenchGateDecision).filter_by(candidate_config_hash=cand).count()
    assert n == 1
    # The file as recorded re-decides the same way.
    decision, _, _ = gate_stored(private_db, ref["config_hash"], cand)
    assert decision.decision.value == "pass"


def test_a_divergence_scored_against_another_reference_is_inconclusive(gated, private_db):
    # Gated against another config of the same experiment: the candidate's divergence
    # was scored against the stored baseline's reference, so it does not apply here.
    outcome, _, ref = gated
    cand = _cand_hash(private_db, outcome, "pass")
    other = _cand_hash(private_db, outcome, "fail")
    decision, base_hash, _ = gate_stored(private_db, other, cand)
    assert decision.divergence.verdict.value == "inconclusive"
    assert decision.divergence.reason == (
        f"not measured: the candidate's divergence was scored against "
        f"{ref['config_hash'][:12]}, not this baseline {base_hash[:12]}"
    )
    assert decision.blocked


def test_the_plan_names_the_stored_baseline_and_the_ungated_tasks(stored):
    ctx, suite, ref = stored
    _, plan = plan_experiment(_candidate(suite, ref), ctx)
    assert plan.ok, plan.refusals
    (note,) = [n for n in plan.notes if "stored baseline" in n]
    assert "on arithmetic, json_schema" in note and "not gated" in note
    assert "arithmetic_new" in note
    # No baseline cell: no noise-floor pass is planned on the candidates.
    assert plan.n_cells == 2


def _refusal(ctx, exp) -> str:
    _, plan = plan_experiment(exp, ctx)
    assert not plan.ok
    (refusal,) = [r for r in plan.refusals if r.startswith("quality.baseline:")]
    return refusal


def test_a_missing_baseline_is_refused_at_plan_time(stored):
    ctx, suite, ref = stored
    missing = {**ref, "experiment": "00000000-0000-0000-0000-000000000000"}
    assert "has no eval runs" in _refusal(ctx, _candidate(suite, missing))
    other = {**ref, "config_hash": "0" * 64}
    assert "has no eval runs" in _refusal(ctx, _candidate(suite, other))


def test_a_baseline_sharing_no_task_is_refused(stored):
    ctx, suite, ref = stored
    assert "none of the tasks" in _refusal(ctx, _candidate(suite, ref, subset="new_only"))


def test_a_baseline_of_another_suite_is_refused(stored, tmp_path):
    ctx, _, ref = stored
    other = write_yaml(tmp_path / "other.yaml", {**SUITE, "suite": "another-suite"})
    assert "ran suite stored-baseline" in _refusal(ctx, _candidate(other, ref))


@pytest.fixture
def stored_files(stored, tmp_path):
    """The stored baseline's samples directory, restored after the test edits it."""
    ctx, _, ref = stored
    with session_scope(ctx.db_url) as s:
        uri = s.scalars(
            select(BenchEvalRun.samples_uri).where(BenchEvalRun.config_hash == ref["config_hash"])
        ).first()
    folder = Path(uri).parent
    backup = tmp_path / "backup"
    shutil.copytree(folder, backup)
    yield folder
    shutil.rmtree(folder)
    shutil.copytree(backup, folder)


def test_a_baseline_without_its_reference_is_refused(stored, stored_files):
    ctx, suite, ref = stored
    (stored_files / "reference.json").unlink()
    assert "no divergence reference" in _refusal(ctx, _candidate(suite, ref))


def test_a_reference_of_another_config_is_refused(stored, stored_files):
    ctx, suite, ref = stored
    path = stored_files / "reference.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({**doc, "config_hash": "f" * 64}))
    assert "was captured on config" in _refusal(ctx, _candidate(suite, ref))


def test_a_changed_task_version_or_item_count_is_refused(stored, stored_files):
    ctx, suite, ref = stored
    path = stored_files / "samples.json"
    doc = json.loads(path.read_text())
    doc["tasks"]["json_schema"]["version"] = "0+data.2"
    path.write_text(json.dumps(doc))
    assert "rerun the baseline" in _refusal(ctx, _candidate(suite, ref))
    doc["tasks"]["json_schema"]["version"] = "1+data.2"
    doc["tasks"]["arithmetic"]["items"] = doc["tasks"]["arithmetic"]["items"][:-1]
    path.write_text(json.dumps(doc))
    assert "would not pair" in _refusal(ctx, _candidate(suite, ref))


def test_a_failed_baseline_capture_is_refused(stored, stored_files):
    ctx, suite, ref = stored
    path = stored_files / "samples.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({**doc, "divergence_error": "RuntimeError: boom"}))
    assert "divergence capture failed" in _refusal(ctx, _candidate(suite, ref))


def test_load_stored_baseline_returns_the_stored_side(stored):
    ctx, suite, ref = stored
    exp = _candidate(suite, ref)
    assert exp.quality is not None and exp.quality.baseline is not None
    base = load_stored_baseline(ctx.db_url, exp.quality.baseline, exp.quality.load(), "now")
    assert base.stored and base.config_hash == ref["config_hash"]
    assert set(base.result.tasks) == {"arithmetic", "json_schema"}
    assert base.reference is not None and base.reference.self_divergence is not None


def test_only_shared_tasks_is_opt_in(stored):
    ctx, _, ref = stored
    with session_scope(ctx.db_url) as s:
        uri = s.scalars(
            select(BenchEvalRun.samples_uri).where(BenchEvalRun.config_hash == ref["config_hash"])
        ).first()
    _, base = read_samples(uri)
    policy = load_suite(stored[1])
    fewer = type(base)(**{**_fields(base), "tasks": {"arithmetic": base.tasks["arithmetic"]}})
    with pytest.raises(ValueError, match="task sets differ"):
        gate_against_baseline(base, fewer, policy)
    decision = gate_against_baseline(base, fewer, policy, only_shared_tasks=True)
    assert [t.task for t in decision.tasks] == ["arithmetic"]
    assert decision.ungated == {"json_schema": "the candidate did not run it"}
    nothing = type(base)(**{**_fields(base), "tasks": {}})
    with pytest.raises(ValueError, match="no task in common"):
        gate_against_baseline(base, nothing, policy, only_shared_tasks=True)


def _fields(result) -> dict:
    return {name: getattr(result, name) for name in result.__slots__}
