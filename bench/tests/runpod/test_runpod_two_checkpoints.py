"""One pod serving two checkpoints, end to end on the runpod provider: the shipped specs
whose cells share a pod but not a checkpoint (runpod-smoke-h100, runpod-smoke-fp8 and the
70B H100 run, each FP8 cell naming its FP8 registry row by `Variant.model`), with their own
provider, variants and model, at test scale (one tiny workload, a small suite, one
repetition). The smokes serve qwen3-8b-fp8 exactly as the 70B run serves
llama-3.3-70b-instruct-fp8: own served id, suite lookup through also_models, gate against
the BF16 cell, own recorded model and own report/site row.

runpod-smoke-h100 (4e50b5a5, $1.18) failed at its second cell: warm restarts downloaded no
weights, so the FP8 cell's offline engine found RedHatAI/Qwen3-8B-FP8-dynamic "not cached".
The earlier e2e tests passed because neither the mock provider nor this file's pod
simulator had a weight cache; PodSim now holds every pod to start_engine.sh's offline rules,
and these runs would fail as the smoke did without the fix.

The quality-only rerun (llama-3.3-70b-h100-tp2-quality-runpod, `workloads: []`) runs the
same two cells with no load job in between: a cold start, an eval job, a warm restart onto
the FP8 checkpoint and its eval job. Real hardware ran quality-only pods (b1b904dc, one
checkpoint per pod) and two checkpoints with load (9f0853d7), never both together, so
`quality_run` below drives that combination through the pod simulator."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from moto import mock_aws
from sqlalchemy import select

from loom_bench.experiment import EXPERIMENTS_DIR, Experiment, expand
from loom_bench.jobs import EvalJob, LoadJob
from loom_bench.providers import runpod_api
from loom_bench.providers.runpod import RunpodProvider, RunpodSettings
from loom_bench.quality.suite import load_suite
from loom_bench.records import Market
from loom_bench.registry import load_registry
from loom_bench.runner import RunnerContext, run_experiment
from loom_bench.site.snapshot import export_snapshot, load_snapshot
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchColdStart, BenchEvalRun, BenchRun

from .fakes import FakeRunpod, script_pairs, script_var
from .test_runpod_e2e import BUCKET, PodSim, s3_key, write_yaml

pytestmark = [pytest.mark.timeout(240), pytest.mark.xdist_group("runpod-e2e")]

SPECS = [
    EXPERIMENTS_DIR / "runpod-smoke-h100.yaml",
    EXPERIMENTS_DIR / "llama-3.3-70b-h100-tp2-runpod.yaml",
    EXPERIMENTS_DIR / "runpod-smoke-fp8.yaml",
]
# Each spec's (BF16 registry row, FP8 registry row its FP8 cell names by Variant.model).
ROWS = {
    "runpod-smoke-h100": ("qwen3-8b", "qwen3-8b-fp8"),
    "llama-3.3-70b-h100-tp2-runpod": ("llama-3.3-70b-instruct", "llama-3.3-70b-instruct-fp8"),
    "runpod-smoke-fp8": ("qwen3-8b", "qwen3-8b-fp8"),
}


# Hard limits at mock scale (8 prompts x 8 tokens). Measured on these mocks (jitter 0.25
# a side, byte-level, deterministic per config): vLLM's own floor reaches self-KL 0.042 /
# self top-1 81.9%; SGLang vs vLLM KL 0.034 / top-1 92.7%; the FP8 row vs BF16 KL 0.037 /
# 90.2% (Qwen3), 0.038 / 91.1% (Llama, floor 0.039 / 91.9%). Stricter on both axes than
# the 5dc44a8 rule's effective limits here (2 x the floor, a 60% top-1 ceiling: KL 0.083
# / top-1 63.7% on Qwen3, KL 0.079 / 83.9% on Llama).
def suite_for(model: str, also: list[str]) -> dict[str, Any]:
    return {
        "suite": "two-checkpoints",
        "model": model,
        "also_models": also,
        "seed": 1234,
        "gate": {"threshold": 0.06, "min_samples": 50, "n_boot": 500},
        "tasks": [
            {"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 60, "seed": 7}},
            {"name": "json_schema", "kind": "json_schema"},
        ],
        "divergence": {
            "prompts": 8,
            "top_k": 5,
            "max_new_tokens": 8,
            "max_kl": 0.07,
            "min_top1": 0.85,
        },
    }


def at_test_scale(path: Path, tmp: Path, *, replicates: bool = False) -> Experiment:
    """The shipped spec's model, provider and variants; a tiny workload and suite (no
    workload when the spec is quality-only), and with `replicates` its replicated eval
    passes."""
    doc = yaml.safe_load(path.read_text())
    models = {v.get("model") for v in doc["variants"]} - {None, doc["model"]}
    suite = write_yaml(tmp / "suite.yaml", suite_for(doc["model"], sorted(models)))
    quality_only = doc["workloads"] == []
    doc.update(
        workloads=[]
        if quality_only
        else [
            {
                "profile": "fixed-128-128",
                "overrides": {"input_len": 32, "output_len": 8},
                "load": {
                    "mode": "closed_loop",
                    "values": [2],
                    "num_requests": 6,
                    "warmup_requests": 1,
                    "scrape_interval_s": 0.05,
                },
            }
        ],
        repetitions=1,
        allow_single_run=True,
        slo={"max_error_rate": 0.01},
        quality={
            "suite": str(suite),
            "baseline_variant": doc["quality"]["baseline_variant"],
            "replicates": doc["quality"].get("replicates", 1) if replicates else 1,
        },
        budget={"max_spend": "$45", "ttl_minutes": 240, "accrual_interval_s": 0.2},
    )
    doc.pop("smoke", None)
    return Experiment.model_validate(doc)


class RecordingPodSim(PodSim):
    """PodSim that keeps each job it ran, as staged."""

    def __init__(self, s3: Any, mock: dict[str, Any] | None = None) -> None:
        super().__init__(s3, mock)
        self.jobs: list[LoadJob | EvalJob] = []

    async def job(self, target: Any, script: str) -> Any:
        body = self.s3.get_object(Bucket=BUCKET, Key=s3_key(script_var(script, "JOB_URL")))
        raw = body["Body"].read()
        is_eval = "BENCH_CMD=(quality job)" in script
        self.jobs.append(
            EvalJob.model_validate_json(raw) if is_eval else LoadJob.model_validate_json(raw)
        )
        return await super().job(target, script)


def run_on_pod_sim(
    path: Path,
    tmp: Path,
    *,
    replicates: bool = False,
    scale: Callable[[Path, Path], Experiment] | None = None,
    pod_sim: Callable[[Any], "RecordingPodSim"] | None = None,
):
    """The spec at test scale on the runpod provider against FakeRunpod and PodSim.
    `scale` replaces `at_test_scale`, `pod_sim` (given the S3 client) the pod simulator."""
    mp = pytest.MonkeyPatch()
    for k, v in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        mp.setenv(k, v)
    mp.delenv(runpod_api.KEY_ENV, raising=False)
    with mock_aws():
        from loom_bench.budget import load_budget
        from loom_bench.prices import load_prices
        from loom_bench.registry import load_registry

        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        db = f"sqlite:///{tmp / 'loom.db'}"
        upgrade(db)
        ctx = RunnerContext(
            db_url=db,
            out_dir=tmp / "results",
            registry=load_registry(),
            prices=load_prices(),
            budget=load_budget(),
        )
        exp = scale(path, tmp) if scale else at_test_scale(path, tmp, replicates=replicates)
        cells = expand(exp, ctx.registry)
        wheel = tmp / "loom_bench-0.1.0-py3-none-any.whl"
        wheel.write_bytes(b"wheel")
        # The pod's API cost is the listed per-pod price: a 2x H100 pod answering a
        # per-GPU-looking cost is refused (D10).
        listed = ctx.prices.instance_price(
            "runpod",
            "secure",
            cells[0].hardware["instance_type"],
            Market.ON_DEMAND,
            allow_unverified=True,
        ).per_hour
        fake = FakeRunpod(gets_before_ssh=1, cost_per_hr=listed / 1e6)
        sim = pod_sim(s3) if pod_sim else RecordingPodSim(s3)
        ctx.provider = RunpodProvider(
            RunpodSettings(bucket=BUCKET, owner="arul", poll_interval_s=0.01),
            spec=exp.provider,  # type: ignore[arg-type]
            api=fake.api(),
            prices=ctx.prices,
            s3=s3,
            ssh=sim,
            requirements=lambda extra: f"pkg-{extra or 'base'}==1.0 --hash=sha256:{'0' * 64}\n",
            wheel_path=wheel,
            ssh_dir=tmp / "ssh",
        )
        try:
            outcome = asyncio.run(run_experiment(exp, ctx))
        finally:
            sim.close()
            mp.undo()
    return outcome, sim, ctx, cells, path


@pytest.fixture(scope="module", params=SPECS, ids=lambda p: p.stem)
def pod_run(request, tmp_path_factory):
    return run_on_pod_sim(request.param, tmp_path_factory.mktemp(request.param.stem))


QUALITY_ONLY = EXPERIMENTS_DIR / "llama-3.3-70b-h100-tp2-quality-runpod.yaml"


@pytest.fixture(scope="module")
def quality_run(tmp_path_factory):
    return run_on_pod_sim(QUALITY_ONLY, tmp_path_factory.mktemp(QUALITY_ONLY.stem))


def test_quality_only_two_checkpoints_run_on_one_pod_without_load(quality_run):
    outcome, sim, ctx, (base, cand), _ = quality_run
    assert outcome.status.value == "completed", outcome.reason
    assert base.host_key == cand.host_key and len(sim.downloads) == 1
    # Only eval jobs: the BF16 cell's, then the FP8 cell's after the warm restart.
    assert all(isinstance(j, EvalJob) for j in sim.jobs)
    assert [j.served_model for j in sim.jobs] == [base.spec.id, cand.spec.id]
    assert [j.divergence for j in sim.jobs] == ["capture_and_floor", "score"]
    assert sim.jobs[1].reference is not None
    assert sim.jobs[1].reference.config_hash == base.config_hash
    # The warm restart still fetches the FP8 checkpoint: no load job ran in between.
    (downloads,) = sim.downloads.values()
    bf16 = (base.spec.hf.repo, base.spec.hf.revision)
    fp8 = (cand.spec.hf.repo, cand.spec.hf.revision)
    assert downloads == [bf16, fp8]
    cold, warm = sim.scripts("start_engine")
    assert script_pairs(cold, "FETCH_WEIGHTS") == [bf16]
    assert script_var(warm, "WARM") == "1" and script_pairs(warm, "FETCH_WEIGHTS") == [fp8]
    assert script_var(warm, "SERVED_MODEL") == cand.spec.id
    assert sim.jobs[1].tokenizer is not None
    assert (sim.jobs[1].tokenizer.repo, sim.jobs[1].tokenizer.revision) == fp8
    (gate,) = outcome.gates
    assert (gate.cell, gate.baseline) == (cand.key, base.key)
    assert gate.decision == "pass" and not gate.blocked
    with session_scope(ctx.db_url) as s:
        kinds = sorted(c.kind for c in s.scalars(select(BenchColdStart)))
        runs = list(s.scalars(select(BenchRun)))
        evals = list(s.scalars(select(BenchEvalRun)))
    assert kinds == ["cold", "warm"] and runs == []
    assert {e.config_hash for e in evals} == {base.config_hash, cand.config_hash}


@pytest.mark.parametrize("path", SPECS, ids=lambda p: p.stem)
def test_the_fp8_cell_names_its_registry_row_and_patches_nothing_else(path):
    # The smokes select FP8 as the 70B run does: `model:` on the variant, no `hf:` override.
    doc = yaml.safe_load(path.read_text())
    bf16, fp8 = ROWS[path.stem]
    assert doc["model"] == bf16
    (cand,) = [v for v in doc["variants"] if v.get("model")]
    assert cand["model"] == fp8
    assert not any("hf" in v or "quantization" in v for v in doc["variants"])
    # The shipped suite covers the FP8 row through also_models, as expand checks.
    suite = load_suite(doc["quality"]["suite"])
    assert suite.model == bf16 and fp8 in suite.also_models
    registry = load_registry()
    assert registry.get(fp8).quantization == "fp8"
    assert registry.get(fp8).hf.quant_method == "compressed-tensors"
    base, cand_cell = expand(Experiment.model_validate(doc), registry)
    assert (base.spec.id, cand_cell.spec.id) == (bf16, fp8)


def test_both_cells_run_on_one_pod(pod_run):
    outcome, sim, ctx, cells, _ = pod_run
    assert outcome.status.value == "completed", outcome.reason
    assert len(cells) == 2 and cells[0].host_key == cells[1].host_key
    assert len(sim.downloads) == 1  # one pod
    with session_scope(ctx.db_url) as s:
        kinds = sorted(c.kind for c in s.scalars(select(BenchColdStart)))
        runs = list(s.scalars(select(BenchRun)))
    assert kinds == ["cold", "warm"]
    assert {r.status for r in runs} == {"completed"} and len(runs) == 2


def test_each_checkpoint_is_downloaded_once_at_its_pin(pod_run):
    _, sim, _, (base, cand), _ = pod_run
    (downloads,) = sim.downloads.values()
    bf16 = (base.spec.hf.repo, base.spec.hf.revision)
    fp8 = (cand.spec.hf.repo, cand.spec.hf.revision)
    assert bf16 != fp8
    assert downloads == [bf16, fp8]
    cold, warm = sim.scripts("start_engine")
    assert script_pairs(cold, "FETCH_WEIGHTS") == [bf16]
    assert script_var(warm, "WARM") == "1"
    assert script_pairs(warm, "FETCH_WEIGHTS") == [fp8]
    assert script_pairs(warm, "CACHED_WEIGHTS") == []


def test_the_fp8_cell_serves_and_is_measured_as_its_own_checkpoint(pod_run):
    _, sim, _, (base, cand), path = pod_run
    assert (base.spec.id, cand.spec.id) == ROWS[path.stem]
    cold, warm = sim.scripts("start_engine")
    assert script_var(cold, "SERVED_MODEL") == base.spec.id
    assert script_var(warm, "SERVED_MODEL") == cand.spec.id
    half = len(sim.jobs) // 2  # the BF16 cell's jobs, then the FP8 cell's
    assert {j.served_model for j in sim.jobs[:half]} == {base.spec.id}
    cand_jobs = [j for j in sim.jobs if j.served_model == cand.spec.id]
    assert cand_jobs and cand_jobs == sim.jobs[half:]
    for job in cand_jobs:  # the tokenizer is the FP8 checkpoint's, read from the pod
        assert job.tokenizer is not None
        assert (job.tokenizer.repo, job.tokenizer.revision) == (
            cand.spec.hf.repo,
            cand.spec.hf.revision,
        )


def test_the_fp8_cell_is_scored_on_the_bf16_reference_and_gated_against_it(pod_run):
    outcome, sim, _, (base, cand), _ = pod_run
    evals = [j for j in sim.jobs if isinstance(j, EvalJob)]
    assert [j.divergence for j in evals] == ["capture_and_floor", "score"]
    assert evals[1].reference is not None
    assert evals[1].reference.config_hash == base.config_hash
    # Each eval job runs the suite pinned for the BF16 row, which covers the FP8 row.
    assert [j.served_model for j in evals] == [base.spec.id, cand.spec.id]
    for job in evals:
        assert job.suite.model == base.spec.id and job.suite.covers(job.served_model)
    (gate,) = outcome.gates
    assert (gate.cell, gate.baseline) == (cand.key, base.key)
    assert gate.decision == "pass" and not gate.blocked


def test_runs_record_each_cells_checkpoint_and_precision(pod_run):
    _, _, ctx, (base, cand), _ = pod_run
    with session_scope(ctx.db_url) as s:
        runs = list(s.scalars(select(BenchRun)))
    by_hash = {r.config_hash: r.provenance["model"] for r in runs}
    assert by_hash[base.config_hash] == {
        "repo": base.spec.hf.repo,
        "revision": base.spec.hf.revision,
        "quantization": "none",
    }
    assert by_hash[cand.config_hash] == {
        "repo": cand.spec.hf.repo,
        "revision": cand.spec.hf.revision,
        "quantization": "fp8",
    }


def test_eval_runs_are_recorded_per_checkpoint(pod_run):
    _, _, ctx, (base, cand), _ = pod_run
    with session_scope(ctx.db_url) as s:
        evals = list(s.scalars(select(BenchEvalRun)))
    assert {e.config_hash for e in evals} == {base.config_hash, cand.config_hash}


def test_the_fp8_row_gets_its_own_report_and_site_row(pod_run, tmp_path):
    # Results group by the checkpoint each run recorded, so the FP8 config lands on the
    # FP8 registry row's page (its display name) and BF16 stays on its own.
    outcome, _, ctx, (base, cand), _ = pod_run
    with session_scope(ctx.db_url) as s:
        export_snapshot(s, tmp_path, [outcome.experiment_id])
    snap = load_snapshot(tmp_path)
    models = {m.model_id: m for m in snap.models}
    for cell in (base, cand):
        m = models[cell.spec.id]
        assert (m.display_name, m.repo) == (cell.spec.display_name, cell.spec.hf.repo)
        assert {r.config_hash for r in m.results} == {cell.config_hash}
    assert models[cand.spec.id].display_name.endswith(" FP8")
    entries = {e.id: e for e in snap.manifest.models}
    assert entries[base.spec.id].configs == entries[cand.spec.id].configs == 1
    assert snap.competitiveness is not None
    rows = {r.model_id: r for r in snap.competitiveness.rows}
    assert rows[cand.spec.id].display_name == cand.spec.display_name
