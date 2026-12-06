"""Quality inside an experiment on the mock provider: eval jobs per cell, the divergence
reference and its noise floor captured once on the baseline and reused, the gate, and the
report.

Every variant has the same per-request logit jitter (batch-variant numerics), which the
baseline's noise floor measures and the gate reports. "noisy-kernels" adds a little static
logit noise (another engine's kernels) and stays inside the hard divergence limits, so it
passes; "drifted" adds more and answers the same: its tasks pass, but its divergence is
past the hard limits, so it fails and is blocked ("Old limits, and REVIEW blocks", the
user, 2026-12-05; the 5dc44a8 rule made it a non-blocking REVIEW); "broken" fails.
"""

import asyncio
import csv
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from loom_bench.budget import load_budget
from loom_bench.cli import app
from loom_bench.jobs import EvalJob
from loom_bench.prices import load_prices
from loom_bench.providers.mock import MockProvider
from loom_bench.quality.divergence import ReferenceLogprobs
from loom_bench.registry import load_registry
from loom_bench.runner import RunnerContext, run_experiment
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchEvalRun, BenchGateDecision, BenchRun

from .conftest import mock_experiment, write_yaml

# The module-scoped experiment runs once: all its tests go to one xdist worker.
pytestmark = [pytest.mark.timeout(240), pytest.mark.xdist_group("quality-e2e")]

SUITE = {
    "suite": "quality-e2e",
    "model": "qwen3-8b",
    "seed": 1234,
    "gate": {"threshold": 0.06, "min_samples": 50, "n_boot": 1000},
    "tasks": [
        {"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 60, "seed": 7}},
        {"name": "json_schema", "kind": "json_schema"},
    ],
    # Hard limits at mock scale: the mock's flat next-token distributions flip their top-1
    # far more easily than a real model's. Measured (12 prompts x 16 tokens, jitter 0.25 a
    # side, deterministic per config): noisy-kernels KL 0.068 / top-1 87.5%, drifted KL
    # 0.110 / 78.6%; the jittery baseline's own floor reaches self-KL 0.043 / self top-1
    # 89.1%. Stricter on both axes than the 5dc44a8 rule's effective limits here (2 x that
    # floor: KL 0.086, top-1 78.1%, with a 60% ceiling).
    "divergence": {
        "prompts": 12,
        "top_k": 5,
        "max_new_tokens": 16,
        "max_kl": 0.08,
        "min_top1": 0.83,
    },
}
JITTER = {"logprob_jitter": 0.25}


class RecordingProvider(MockProvider):
    def __init__(self) -> None:
        super().__init__(hourly_micros=1_000_000)
        self.eval_jobs: list[EvalJob] = []
        self.load_run_ids: list[str] = []

    async def run_job(self, host, job):
        self.load_run_ids.append(job.run_id)
        return await super().run_job(host, job)

    async def run_eval(self, host, job):
        self.eval_jobs.append(EvalJob.model_validate_json(job.model_dump_json()))
        return await super().run_eval(host, job)


@pytest.fixture(scope="module")
def quality_run(tmp_path_factory):
    """One experiment for the whole module: every test only reads what it recorded."""
    tmp = tmp_path_factory.mktemp("quality-e2e")
    db = f"sqlite:///{tmp / 'loom.db'}"
    upgrade(db)
    ctx = RunnerContext(
        db_url=db,
        out_dir=tmp / "results",
        registry=load_registry(),
        prices=load_prices(),
        budget=load_budget(),
    )
    suite = write_yaml(tmp / "suite.yaml", SUITE)
    exp = mock_experiment(
        variants=[
            {"name": "base", "mock": JITTER},
            {"name": "broken", "mock": {**JITTER, "degrade": 0.3, "logprob_noise": 3.0}},
            {"name": "noisy-kernels", "mock": {**JITTER, "logprob_noise": 0.3}},
            {"name": "drifted", "mock": {**JITTER, "logprob_noise": 0.5}},
        ],
        quality={"suite": str(suite), "baseline_variant": "base"},
        # No latency target: whether a config has a cost at SLO must not depend on how
        # busy the machine is (a missed SLO would list it as "no cost at SLO" instead).
        slo={"max_error_rate": 0.01},
    )
    ctx.provider = RecordingProvider()
    return asyncio.run(run_experiment(exp, ctx)), ctx.provider, ctx


@pytest.fixture
def outcome(quality_run):
    result, provider, _ = quality_run
    return result, provider


@pytest.fixture
def ctx(quality_run) -> RunnerContext:
    return quality_run[2]


@pytest.fixture
def db(ctx) -> str:
    return ctx.db_url


def _decisions(db: str) -> dict[str, BenchGateDecision]:
    """The three candidates' gate decisions: "pass" (noisy-kernels), "broken" (a failing
    task) and "drifted" (a fail with every task passing)."""
    out: dict[str, BenchGateDecision] = {}
    with session_scope(db) as s:
        for row in s.scalars(select(BenchGateDecision)):
            if row.decision == "pass":
                key = "pass"
            elif any(t["verdict"] != "pass" for t in row.details["tasks"]):
                key = "broken"
            else:
                key = "drifted"
            assert key not in out, key
            s.expunge(row)
            out[key] = row
    return out


def test_gate_holds_divergence_to_the_hard_limits(outcome, db):
    result, _ = outcome
    assert result.status.value == "completed", result.reason
    gates = {g.cell: g for g in result.gates}
    assert gates["broken"].decision == "fail" and gates["broken"].blocked
    assert gates["noisy-kernels"].decision == "pass" and not gates["noisy-kernels"].blocked
    assert gates["drifted"].decision == "fail" and gates["drifted"].blocked
    assert {g.decision for g in result.gates} == {"pass", "fail"}
    rows = _decisions(db)
    with session_scope(db) as s:
        evals = list(s.scalars(select(BenchEvalRun)))
    assert set(rows) == {"pass", "broken", "drifted"}
    fail, drifted, ok = (rows[k].details for k in ("broken", "drifted", "pass"))
    assert fail["divergence"]["verdict"] == "fail"
    assert "nats exceeds 0.0800" in fail["divergence"]["reason"]
    for d in (fail, drifted, ok):
        limits = d["divergence"]["limits"]
        assert limits["rule"] == "absolute" and (limits["max_kl"], limits["min_top1"]) == (
            0.08,
            0.83,
        )
        assert limits["floor_measured"]
        assert d["divergence"]["self_divergence"]["kl"]["point"] > 0
    # noisy-kernels is inside the hard limits on its own merits.
    ok_kl = ok["divergence"]["result"]["kl"]["point"]
    ok_top1 = ok["divergence"]["result"]["top1"]["point"]
    assert 0.0 < ok_kl <= 0.08 and 0.83 <= ok_top1 < 1.0
    # drifted: every task passes and the divergence alone fails it.
    assert [t["verdict"] for t in drifted["tasks"]] == ["pass", "pass"]
    assert drifted["sanity"]["verdict"] == "pass"
    assert drifted["divergence"]["verdict"] == "fail"
    assert "exceeds 0.0800" in drifted["divergence"]["reason"]
    assert "is below 83.00%" in drifted["divergence"]["reason"]
    assert "noise floor (reported, not a limit)" in drifted["divergence"]["reason"]
    assert len(evals) == 8 and {e.task for e in evals} == {"arithmetic", "json_schema"}


def test_reference_captured_once_and_reused(outcome, ctx):
    result, provider = outcome
    modes = [j.divergence for j in provider.eval_jobs]
    assert modes == ["capture_and_floor", "score", "score", "score"]
    captured = [e for e in result.events if e["kind"] == "reference_captured"]
    assert len(captured) == 1
    stored = ReferenceLogprobs.model_validate_json(Path(captured[0]["path"]).read_text())
    assert stored.config_hash == captured[0]["config_hash"]
    assert stored.self_divergence is not None and stored.self_divergence.kl.point > 0
    assert captured[0]["self_divergence"] == stored.self_divergence.model_dump(mode="json")
    assert stored.provenance["config_hash"] == stored.config_hash
    assert len(stored.prompts) == 12
    assert all(j.reference == stored for j in provider.eval_jobs[1:])
    assert all(j.suite.suite == "quality-e2e" and j.seed == 1234 for j in provider.eval_jobs)


def test_run_rows_carry_the_load_job_ids(outcome, db):
    result, provider = outcome
    with session_scope(db) as s:
        rows = {str(r.id): r for r in s.scalars(select(BenchRun))}
    assert set(rows) == set(provider.load_run_ids) == {str(i) for i in result.run_ids}
    for rid, row in rows.items():
        assert row.requests_uri.endswith(f"runs/{rid}/requests.parquet")


def test_report_ranks_the_gate_failed_config_last(outcome, db, tmp_path):
    result, _ = outcome
    out = tmp_path / "report"
    rep = CliRunner().invoke(
        app, ["report", "-e", str(result.experiment_id), "--db", db, "--out", str(out)]
    )
    assert rep.exit_code == 0, rep.output
    with (out / "leaderboard.csv").open() as f:
        rows = list(csv.DictReader(f))
    decisions = _decisions(db)
    failed_hashes = {decisions[k].candidate_config_hash for k in ("broken", "drifted")}
    by_board: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        by_board.setdefault(row["workload"], []).append(row)
    assert by_board
    for board in by_board.values():
        failed = [i for i, r in enumerate(board) if r["config_hash"] in failed_hashes]
        assert len(failed) == 2
        for i in failed:
            assert board[i]["status"] == "quality gate failed" and not board[i]["rank"]
        assert all(not r["rank"] for r in board[min(failed) :])
        assert all(r["config_hash"] not in failed_hashes for r in board if r["rank"])


def _regate(db: str, row: BenchGateDecision, expect: str):
    """Re-decide `row`'s pair through the CLI and check it recorded exactly one new
    decision, `expect`, for that pair."""

    def pair_decisions() -> list[str]:
        with session_scope(db) as s:
            return list(
                s.scalars(
                    select(BenchGateDecision.decision).where(
                        BenchGateDecision.baseline_config_hash == row.baseline_config_hash,
                        BenchGateDecision.candidate_config_hash == row.candidate_config_hash,
                    )
                )
            )

    before = pair_decisions()
    result = CliRunner().invoke(
        app,
        [
            "quality",
            "gate",
            "--baseline",
            row.baseline_config_hash,
            "--candidate",
            row.candidate_config_hash,
            "--db",
            db,
        ],
    )
    after = pair_decisions()
    assert len(after) == len(before) + 1, (before, after, result.output)
    assert sorted(after) == sorted([*before, expect]), (before, after, result.output)
    return result


def test_quality_gate_cli_redecides_with_the_stored_floor(outcome, db, tmp_path):
    # Re-deciding records a new decision: work on a copy so the other tests see one each,
    # and read the three run decisions before any re-decision adds to them.
    copy = tmp_path / "regate.db"
    shutil.copy(db.removeprefix("sqlite:///"), copy)
    db = f"sqlite:///{copy}"
    rows = _decisions(db)
    ok = _regate(db, rows["pass"], "pass")
    assert ok.exit_code == 0, ok.output
    assert "gate PASS" in ok.output and "noise floor (reported, not a limit)" in ok.output
    # The 5dc44a8 rule exited 0 here ("gate REVIEW (needs review, not blocking)").
    drifted = _regate(db, rows["drifted"], "fail")
    assert drifted.exit_code == 7, drifted.output
    assert "gate FAIL (blocked)" in drifted.output and "exceeds 0.0800" in drifted.output
    fail = _regate(db, rows["broken"], "fail")
    assert fail.exit_code == 7, fail.output
    assert "nats exceeds 0.0800" in fail.output


def test_report_lists_the_drifted_config_as_failed_not_ranked(outcome, db, tmp_path):
    result, _ = outcome
    out = tmp_path / "report"
    rep = CliRunner().invoke(
        app, ["report", "-e", str(result.experiment_id), "--db", db, "--out", str(out)]
    )
    assert rep.exit_code == 0, rep.output
    drifted = _decisions(db)["drifted"].candidate_config_hash
    with (out / "leaderboard.csv").open() as f:
        rows = [r for r in csv.DictReader(f) if r["config_hash"] == drifted]
    assert rows
    for row in rows:
        assert row["quality_gate"] == "fail" and row["status"] == "quality gate failed"
        assert not row["rank"]
        assert "noise floor (reported, not a limit)" in row["quality_divergence"]
        assert "(limit 0.0800)" in row["quality_divergence"]
