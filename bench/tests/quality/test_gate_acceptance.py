"""Acceptance: the gate blocks a deliberately broken config end to end.

The mock backend stands in for the engine. "Over-aggressive quantization" is
the mock with `degrade=0.3` (30% of prompts get wrong arithmetic or truncated
JSON) and heavy logit noise; the baseline is the clean mock. Every request goes
over HTTP through the real client, tasks, divergence measurement and gate.

Healthy engines are not bit-identical: `logprob_jitter` gives the mock
per-request logit noise (batch-variant kernels), which the baseline's noise
floor measures, and a little `logprob_noise` on top stands in for another
engine's kernels. The divergence limits are hard (KL 0.05 nats, top-1 95%; "Old
limits, and REVIEW blocks", the user, 2026-12-05): a candidate past them FAILs
however noisy the baseline's own floor, and the floor is only reported.
"""

import asyncio
from collections.abc import Iterator

import pytest

pytest.importorskip("loom_bench.mock")
uvicorn = pytest.importorskip("uvicorn")

from loom_bench.jobs import EvalJob  # noqa: E402
from loom_bench.provenance import build_provenance  # noqa: E402
from loom_bench.quality.gate import Verdict  # noqa: E402
from loom_bench.quality.runner import (  # noqa: E402
    execute_eval_job,
    gate_against_baseline,
    record_gate,
    record_suite_result,
    run_divergence,
    run_suite,
    suite_result_of,
)
from loom_bench.quality.suite import Suite  # noqa: E402
from loom_bench.store.db import session_scope, upgrade  # noqa: E402
from loom_bench.store.models import BenchEvalRun, BenchGateDecision  # noqa: E402
from loom_bench.store.repo import create_experiment  # noqa: E402

from .mock_serve import MODEL, serve  # noqa: E402

CLEAN = {"time_scale": 0.001}
BROKEN = {"time_scale": 0.001, "degrade": 0.3, "logprob_noise": 3.0}
# Same weights with batch-variant numerics; the candidate's other kernels add a little more.
JITTERY = {"time_scale": 0.001, "logprob_jitter": 0.25}
OTHER_KERNELS = {**JITTERY, "logprob_noise": 0.3}
# Logits drifted, answers unchanged.
DRIFTED = {"time_scale": 0.001, "logprob_noise": 0.4}


def suite(n: int, *, min_samples: int = 300) -> Suite:
    return Suite.model_validate(
        {
            "suite": "mock-acceptance",
            "model": MODEL,
            "seed": 1234,
            "gate": {"threshold": 0.01, "min_samples": min_samples, "n_boot": 2000},
            "tasks": [
                {"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": n, "seed": 7}},
                {
                    "name": "json_schema",
                    "kind": "json_schema",
                    "threshold": 0.06,
                    "min_samples": 50,
                },
            ],
            "divergence": {"max_new_tokens": 32, "top_k": 5, "max_kl": 0.05, "min_top1": 0.95},
        }
    )


@pytest.fixture(scope="module")
def baseline_url() -> Iterator[str]:
    with serve(**CLEAN) as url:
        yield url


@pytest.fixture(scope="module")
def same_url() -> Iterator[str]:
    """A second server with the baseline's exact config (a no-op config change)."""
    with serve(**CLEAN) as url:
        yield url


@pytest.fixture(scope="module")
def broken_url() -> Iterator[str]:
    with serve(**BROKEN) as url:
        yield url


async def _gate(suite_: Suite, baseline_url: str, candidate_url: str, tmp_path):
    base = await run_suite(suite_, baseline_url, MODEL, workdir=tmp_path / "base")
    cand = await run_suite(suite_, candidate_url, MODEL, workdir=tmp_path / "cand")
    div = await run_divergence(suite_, baseline_url, candidate_url, MODEL)
    return base, cand, div, gate_against_baseline(base, cand, suite_, div)


async def _job_gate(suite_: Suite, baseline_url: str, candidate_url: str):
    """The experiment path: the baseline's eval job captures the reference and its noise
    floor, the candidate's is scored against that reference."""

    def job(url, **kw):
        return EvalJob(
            run_id="acceptance", suite=suite_, base_url=url, served_model=MODEL, seed=1234, **kw
        )

    base = await execute_eval_job(job(baseline_url, divergence="capture_and_floor"))
    assert base.reference is not None
    cand = await execute_eval_job(job(candidate_url, divergence="score", reference=base.reference))
    return (
        suite_result_of(base),
        suite_result_of(cand),
        base.reference.self_divergence,
        cand.divergence,
    )


# The tests reading `broken_gate` share one xdist worker, so the gate runs once.
shares_broken_gate = pytest.mark.xdist_group("broken-gate")


@pytest.fixture(scope="module")
def broken_gate(baseline_url, broken_url, tmp_path_factory):
    """The broken candidate gated against the baseline once, for every test that reads it."""
    workdir = tmp_path_factory.mktemp("broken-gate")
    return asyncio.run(_gate(suite(400), baseline_url, broken_url, workdir))


@shares_broken_gate
def test_gate_blocks_over_aggressive_quantization(broken_gate):
    base, cand, div, decision = broken_gate

    assert base.tasks["arithmetic"].estimate.mean == 1.0
    assert cand.tasks["arithmetic"].estimate.mean == pytest.approx(0.7, abs=0.08)
    by_task = {t.task: t for t in decision.tasks}
    assert by_task["arithmetic"].verdict is Verdict.FAIL
    assert by_task["arithmetic"].ci_high < -0.01
    assert by_task["json_schema"].verdict is Verdict.FAIL
    assert by_task["json_schema"].regressed > 0 and by_task["json_schema"].improved == 0
    assert div.kl.point > 0.05 and div.top1.point < 0.95
    assert decision.divergence.verdict is Verdict.FAIL
    assert "nats exceeds 0.0500" in decision.divergence.reason
    assert decision.decision is Verdict.FAIL
    assert decision.blocked


async def test_identical_config_passes(baseline_url, same_url, tmp_path):
    s = suite(400)
    _, _, div, decision = await _gate(s, baseline_url, same_url, tmp_path)

    assert [t.verdict for t in decision.tasks] == [Verdict.PASS, Verdict.PASS]
    assert all(t.delta == 0.0 for t in decision.tasks)
    assert div.kl.point == pytest.approx(0.0, abs=1e-9) and div.top1.point == 1.0
    assert decision.sanity.verdict is Verdict.PASS
    assert decision.decision is Verdict.PASS
    assert not decision.blocked


async def test_engine_noise_over_the_hard_limits_fails_and_names_the_floor():
    s = suite(400)
    with serve(**JITTERY) as base_url, serve(**OTHER_KERNELS) as cand_url:
        base, cand, floor, div = await _job_gate(s, base_url, cand_url)
    decision = gate_against_baseline(base, cand, s, div, self_divergence=floor)

    assert floor is not None and floor.kl.point > 0.01 and floor.top1.point < 1.0
    # Past the hard limits (0.05 nats, 95% top-1) while every task passes: the 5dc44a8
    # rule passed this against 5x the floor, and REVIEWed it without one.
    assert div is not None and div.kl.point > 0.05 and div.top1.point < 0.95
    assert [t.verdict for t in decision.tasks] == [Verdict.PASS, Verdict.PASS]
    limits = decision.divergence.limits
    assert limits is not None and limits.floor_measured
    assert (limits.max_kl, limits.min_top1) == (0.05, 0.95)
    assert decision.divergence.verdict is Verdict.FAIL
    assert decision.decision is Verdict.FAIL and decision.blocked
    assert "noise floor (reported, not a limit)" in decision.divergence.reason

    # Without the floor the verdict is the same: the floor never moves a limit.
    no_floor = gate_against_baseline(base, cand, s, div)
    assert no_floor.decision is Verdict.FAIL and no_floor.blocked
    assert "noise floor not measured" in no_floor.divergence.reason


async def test_drift_against_a_bit_exact_floor_fails():
    s = suite(400)
    with serve(**CLEAN) as base_url, serve(**DRIFTED) as cand_url:
        base, cand, floor, div = await _job_gate(s, base_url, cand_url)
    decision = gate_against_baseline(base, cand, s, div, self_divergence=floor)

    assert floor is not None and floor.kl.point == pytest.approx(0.0, abs=1e-9)
    assert div is not None and 0.80 < div.top1.point < 0.95
    assert [t.verdict for t in decision.tasks] == [Verdict.PASS, Verdict.PASS]
    assert decision.divergence.verdict is Verdict.FAIL
    assert decision.decision is Verdict.FAIL and decision.blocked
    assert "is below 95.00%" in decision.divergence.reason
    assert "self top-1 >= 100.00%" in decision.divergence.reason


async def test_small_sample_is_inconclusive(baseline_url, same_url, tmp_path):
    # 100 items clear a min_samples of 50, but cannot resolve a 1-point margin:
    # the CI is at least ±3/100.
    s = suite(100, min_samples=50)
    base = await run_suite(s, baseline_url, MODEL, workdir=tmp_path / "b", only=["arithmetic"])
    cand = await run_suite(s, same_url, MODEL, workdir=tmp_path / "c", only=["arithmetic"])
    decision = gate_against_baseline(base, cand, s)

    (arith,) = decision.tasks
    assert arith.delta == 0.0
    assert arith.verdict is Verdict.INCONCLUSIVE
    assert "more samples" in arith.reason
    assert decision.decision is Verdict.INCONCLUSIVE
    assert decision.blocked

    # Below min_samples the gate does not even look at the deltas.
    tiny = await run_suite(
        suite(20), baseline_url, MODEL, workdir=tmp_path / "t", only=["arithmetic"]
    )
    tiny_decision = gate_against_baseline(tiny, tiny, suite(20))
    assert tiny_decision.tasks[0].verdict is Verdict.INCONCLUSIVE
    assert "min_samples" in tiny_decision.tasks[0].reason


@shares_broken_gate
def test_results_and_decision_persist(broken_gate, tmp_path):
    s = suite(400)
    base, cand, _, decision = broken_gate
    url = f"sqlite:///{tmp_path / 'loom.db'}"
    upgrade(url)
    base_prov = build_provenance({"engine": "mock", "degrade": 0.0})
    cand_prov = build_provenance({"engine": "mock", "degrade": 0.3})
    with session_scope(url) as session:
        exp = create_experiment(
            session, name="gate", spec={"suite": s.suite}, git=base_prov.git, budget_micros=None
        )
        record_suite_result(
            session,
            experiment_id=exp.id,
            config_hash=base_prov.config_hash,
            result=base,
            provenance=base_prov,
        )
        rows = record_suite_result(
            session,
            experiment_id=exp.id,
            config_hash=cand_prov.config_hash,
            result=cand,
            provenance=cand_prov,
        )
        row = record_gate(
            session,
            experiment_id=exp.id,
            baseline_config_hash=base_prov.config_hash,
            candidate_config_hash=cand_prov.config_hash,
            decision=decision,
        )
    with session_scope(url) as session:
        assert session.query(BenchEvalRun).count() == 4
        stored = session.get(BenchGateDecision, row.id)
        assert stored.decision == "fail"
        assert stored.details["blocked"] is True
        assert stored.details["divergence"]["verdict"] == "fail"
        arith = next(r for r in rows if r.task == "arithmetic")
        assert arith.n == 400 and arith.ci_low < arith.score < arith.ci_high
        assert arith.provenance["eval"]["suite"] == "mock-acceptance"
