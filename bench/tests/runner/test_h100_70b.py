"""The 2x H100 SXM run for Llama 3.3 70B (approved 2026-10-08): BF16 reference and
FP8 row on one pod at TP=2, the FP8 cell gated against the BF16 cell in-run; its smoke;
variants that serve another registry entry (`Variant.model`); and the phase0-strict
subset the FP8 runs use."""

import asyncio
import math

import pytest

from loom_bench.budget import caps_for, load_budget
from loom_bench.engines import render_launch
from loom_bench.experiment import (
    EXPERIMENTS_DIR,
    ExpansionError,
    Experiment,
    apply_variant,
    expand,
    load_experiment,
)
from loom_bench.money import parse_usd
from loom_bench.plan import build_plan
from loom_bench.prices import load_prices
from loom_bench.providers.mock import MockProvider
from loom_bench.quality.suite import load_suite
from loom_bench.registry import load_registry
from loom_bench.runner import run_experiment

from .conftest import (
    LLAMA_FP8_RUNPOD,
    LLAMA_H100_FP8_CAPACITY_RUNPOD,
    LLAMA_H100_QUALITY_RUNPOD,
    LLAMA_H100_RUNPOD,
    RUNPOD_SMOKE_FP8,
    RUNPOD_SMOKE_H100,
    mock_doc,
    write_yaml,
)
from .test_plan import _eval_paths, _load_shape

REGISTRY = load_registry()
PRICES = load_prices()
BUDGET = load_budget()
BF16 = REGISTRY.get("llama-3.3-70b-instruct")
FP8 = REGISTRY.get("llama-3.3-70b-instruct-fp8")
BF16_L40S_HASH = "eff0371d25425c61e0881abfee51e36348b9d4066895604cda30481e84c22d36"
SXM = "NVIDIA H100 80GB HBM3"


def _plan(exp):
    return build_plan(
        exp, expand(exp, REGISTRY), prices=PRICES, caps=caps_for(exp.budget.max_spend, BUDGET, 0)
    )


def _swap(args: list[str]) -> list[str]:
    """BF16 argv with the checkpoint, its revision and the served name swapped to FP8's."""
    swap = {BF16.hf.repo: FP8.hf.repo, BF16.hf.revision: FP8.hf.revision, BF16.id: FP8.id}
    return [swap.get(a, a) for a in args]


@pytest.mark.parametrize("path", [LLAMA_H100_RUNPOD, RUNPOD_SMOKE_H100], ids=lambda p: p.stem)
def test_the_h100_specs_carry_the_approval_note(path):
    text = path.read_text()
    assert text.startswith("# APPROVED 2026-10-08")
    header = text.split("\nname:")[0]
    # The caps and the order: the $9 smoke runs first, then the $45 run.
    assert "$45 cap" in header and "$9 cap" in header and "first" in header
    assert "DRAFT" not in text and "not approved" not in text.lower()
    assert "DRAFT" not in load_experiment(path).description


def test_the_l40s_fp8_spec_is_on_hold():
    assert LLAMA_FP8_RUNPOD.read_text().startswith("# ON HOLD (2026-10-08): superseded by")


def test_the_h100_price_is_recorded_with_its_source_and_date():
    it = PRICES.instance("runpod", "secure", "h100-sxm-x2")
    assert (it.gpu, it.gpu_count, it.gpu_memory_gb) == ("H100", 2, 80)
    # The API read of 2026-12-11 (it was $7.98, read 2026-10-08).
    assert it.on_demand_per_hour == parse_usd("$8.78")
    assert it.sources and str(it.last_checked) == "2026-12-11"


def test_the_h100_run_serves_bf16_and_its_fp8_row_on_one_pod():
    exp = load_experiment(LLAMA_H100_RUNPOD)
    base, cand = expand(exp, REGISTRY)
    assert (base.variant, cand.variant) == ("vllm-tp2", "vllm-tp2-fp8")
    # Each cell is its own registry row: results land on "Llama 3.3 70B FP8" by repo.
    assert (base.spec.id, cand.spec.id) == (BF16.id, FP8.id)
    assert cand.spec.display_name == "Llama 3.3 70B FP8"
    assert (cand.spec.hf.quant_method, cand.spec.quantization) == ("compressed-tensors", "fp8")
    assert base.host_key == cand.host_key  # one pod: a warm restart onto FP8
    for c in (base, cand):
        assert c.hardware["gpu_type_id"] == SXM and c.hardware["instance_type"] == "h100-sxm-x2"
        assert (c.hardware["gpu"], c.hardware["gpus"], c.launch.gpus) == ("H100", 2, 2)
        assert c.launch.env == {"NCCL_P2P_LEVEL": "NVL"}  # P2P over NVLink only
        args = c.launch.args
        assert args[args.index("--tensor-parallel-size") + 1] == "2"
        assert args[args.index("--gpu-memory-utilization") + 1] == "0.95"
        assert "--quantization" not in args
    # The gate measures precision alone: the argv differs only in the checkpoint.
    assert cand.launch.args == _swap(base.launch.args)
    assert cand.launch.image == base.launch.image
    hashes = {base.config_hash, cand.config_hash, BF16_L40S_HASH}
    (l40s_fp8,) = expand(load_experiment(LLAMA_FP8_RUNPOD), REGISTRY)
    assert len(hashes | {l40s_fp8.config_hash}) == 4


def test_the_h100_run_gates_fp8_against_its_own_bf16_cell():
    exp, l40s = load_experiment(LLAMA_H100_RUNPOD), load_experiment(LLAMA_FP8_RUNPOD)
    q = exp.quality
    assert q is not None and q.baseline is None and q.baseline_variant == "vllm-tp2"
    assert (q.suite, q.subset) == (l40s.quality.suite, "phase0-strict")
    assert "tool_calling_strict" in {t.name for t in q.load().select(q.subset)}
    # Same profiles, durations, repetitions and SLO as the approved L40S FP8 run.
    assert exp.slo == l40s.slo and exp.repetitions == l40s.repetitions
    assert _load_shape(exp) == _load_shape(l40s)
    for a, b in zip(exp.workloads, l40s.workloads, strict=True):
        assert a.profile == b.profile and a.overrides == b.overrides
        assert (a.load.duration_s, a.load.warmup_s) == (b.load.duration_s, b.load.warmup_s)


def test_the_h100_quote_fits_its_cap_to_ttl():
    exp = load_experiment(LLAMA_H100_RUNPOD)
    plan = _plan(exp)
    assert plan.ok, plan.refusals
    assert plan.caps.effective == parse_usd("$45")
    assert plan.total_micros < plan.ttl_worst_micros <= plan.caps.effective
    (host,) = plan.hosts
    kinds = [s.kind for s in host.steps]
    assert kinds.count("cold_start") == 1 and kinds.count("warm_start") == 1
    assert kinds.count("eval") == 2
    # TTL 306 min since 2026-12-11 (the user's "Shorter time limits"): the planned pod
    # time (268.3 min, 0.877 of it) still ends inside 0.9 of the TTL.
    assert exp.budget.ttl_minutes == 306
    assert host.seconds < 0.9 * host.ttl_s
    # The disk holds both checkpoints.
    assert exp.provider.container_disk_gb * 1e9 > BF16.hf.size_bytes + FP8.hf.size_bytes


# --- the quality-only rerun (tool-calling data version 2) ---------------------------


def test_the_quality_rerun_carries_its_approval_note():
    text = LLAMA_H100_QUALITY_RUNPOD.read_text()
    assert text.startswith("# APPROVED 2026-10-09 at a $22 cap")
    assert "DRAFT" not in text and "not approved" not in text.lower()


def test_the_quality_rerun_evaluates_the_h100_runs_configs():
    # Same model, provider, variants and quality section as 9f0853d7's spec, no load:
    # its evals and gate land on that run's BF16 and FP8 config hashes, on one pod.
    rerun, real = load_experiment(LLAMA_H100_QUALITY_RUNPOD), load_experiment(LLAMA_H100_RUNPOD)
    assert rerun.workloads == [] and real.workloads and not rerun.smoke
    assert rerun.model == real.model and rerun.provider == real.provider
    assert rerun.variants == real.variants and rerun.quality == real.quality
    rerun_cells, real_cells = expand(rerun, REGISTRY), expand(real, REGISTRY)
    assert [c.config_hash for c in rerun_cells] == [c.config_hash for c in real_cells]
    assert [c.config_hash[:16] for c in rerun_cells] == ["2f7fb3f9372ba095", "0381825d763025fd"]
    assert len({c.host_key for c in rerun_cells}) == 1
    # The in-run baseline re-measures every task: nothing pairs with 9f0853d7's data v1.
    q = rerun.quality
    assert q is not None and q.baseline is None and q.baseline_variant == "vllm-tp2"


def test_the_quality_rerun_fits_its_cap_to_ttl_and_runs_no_load():
    plan = _plan(load_experiment(LLAMA_H100_QUALITY_RUNPOD))
    assert plan.ok, plan.refusals
    assert plan.caps.effective == parse_usd("$22")
    assert plan.total_micros < plan.ttl_worst_micros <= plan.caps.effective
    assert plan.n_runs_max == 0
    (host,) = plan.hosts
    kinds = [s.kind for s in host.steps]
    assert kinds.count("cold_start") == 1 and kinds.count("warm_start") == 1
    assert kinds.count("eval") == 2 and "workload" not in kinds
    assert host.seconds < 0.8 * host.ttl_s
    # TTL 149 min since 2026-12-11 (the user's "Shorter time limits").
    assert host.ttl_s == 149 * 60


# --- the FP8 capacity search (approved 2026-10-31: fixed-1k-1k only, $14.70 cap) -----


def test_the_capacity_search_is_marked_approved_at_its_cap():
    text = LLAMA_H100_FP8_CAPACITY_RUNPOD.read_text()
    assert text.startswith("# APPROVED 2026-10-31 (user): fixed-1k-1k only, no smoke, $14.70 cap\n")
    assert "NOT APPROVED" not in text


def test_the_capacity_search_is_9f0853d7s_fp8_cell_load_only():
    # The FP8 cell alone, verbatim: the same config hash, launch and pod, so 9e5f7866's
    # evals and gate (by config hash) apply to it in a report that selects both.
    cap, real = load_experiment(LLAMA_H100_FP8_CAPACITY_RUNPOD), load_experiment(LLAMA_H100_RUNPOD)
    assert cap.model == real.model and cap.provider == real.provider and not cap.smoke
    assert cap.variants == [v for v in real.variants if v.name == "vllm-tp2-fp8"]
    (cell,) = expand(cap, REGISTRY)
    ran = expand(real, REGISTRY)[1]
    assert cell.config_hash == ran.config_hash
    assert cell.config_hash.startswith("0381825d763025fd")
    assert (cell.launch, cell.host_key, cell.hardware) == (ran.launch, ran.host_key, ran.hardware)
    # Load only: no eval job, no gate (the FP8 gate passed in 9e5f7866).
    assert cap.quality is None
    # fixed-1k-1k only (shared-prefix dropped at approval), with 9f0853d7's profile,
    # duration, warmup, drain, repetitions and SLO.
    assert [w.profile for w in cap.workloads] == ["fixed-1k-1k"]
    assert cap.slo == real.slo and cap.repetitions == real.repetitions
    assert set(_load_shape(cap).items()) <= set(_load_shape(real).items())
    same = [w for w in real.workloads if w.profile == "fixed-1k-1k"]
    for a, b in zip(cap.workloads, same, strict=True):
        assert a.profile == b.profile and a.overrides == b.overrides
        assert (a.load.duration_s, a.load.warmup_s, a.load.drain_timeout_s) == (
            b.load.duration_s,
            b.load.warmup_s,
            b.load.drain_timeout_s,
        )


# 9f0853d7's FP8 brackets: the highest passing and the first failing load per workload.
BRACKETS_9F0853D7 = {"fixed-1k-1k": (2.0, 4.0), "shared-prefix": (4.0, 8.0)}


def _search(search, threshold: float) -> list[tuple[float, bool]]:
    """The runner's search (`runner._next_search_load`) against a server that meets the
    SLO up to `threshold`."""
    from loom_bench.slo import bisect_next_load

    history: list[tuple[float, bool]] = []
    while len(history) < search.max_points:
        nxt = bisect_next_load(
            history,
            search.lo,
            search.hi,
            search.rel_tol,
            scale=search.scale,
            step=search.step,
            descend=search.descend,
        )
        if nxt is None:
            break
        history.append((nxt, nxt <= threshold))
    return history


def test_the_capacity_search_resolves_goodput_within_10_percent_inside_the_old_bracket():
    exp = load_experiment(LLAMA_H100_FP8_CAPACITY_RUNPOD)
    for w in exp.workloads:
        s = w.load.search
        assert s is not None and s.scale == "geometric" and s.rel_tol <= 0.10
        passed, failed = BRACKETS_9F0853D7[w.profile]
        # Starts just above the old pass, never above the old failure, and a failing
        # first point descends to the old pass.
        assert passed < s.lo < failed == s.hi
        assert s.lo / s.step == pytest.approx(passed) and s.descend >= 1
        floor = s.lo / s.step**s.descend
        # Any true limit from the descent floor to the old failure: the search stops on
        # rel_tol, not on max_points, with the bracket within 10% of the passing load.
        n = 400
        for i in range(n):
            t = floor + (failed - floor) * i / n
            hist = _search(s, t)
            assert all(floor * (1 - 1e-9) <= load <= s.hi for load, _ in hist)
            fails = [load for load, ok in hist if not ok]
            passes = [load for load, ok in hist if ok and load < min(fails, default=1e9)]
            assert fails and passes, (w.profile, t, hist)
            lo, hi = max(passes), min(fails)
            assert lo <= t < hi and hi - lo <= s.rel_tol * lo, (w.profile, t, hist)
            assert len(hist) <= s.max_points
            # max_points is never what ends it (the search would have stopped anyway).
            assert _search(s.model_copy(update={"max_points": 99}), t) == hist
        # The climb's first overloaded point is at most one step past the limit: the
        # 9f0853d7 load that queued ~62 s TTFT (4 req/s on fixed-1k-1k) is only retested
        # when the limit is above lo * step**3.
        assert max(load for load, _ in _search(s, passed * 1.3)) < failed


def test_the_capacity_search_is_refused_until_it_is_re_planned():
    # Approved 2026-10-31 at $14.70, where the worst case to TTL was the cap at the
    # then listed $7.98/h. At the listed $8.78/h of 2026-12-11 the planner refuses it:
    # the worst case to its 110 min TTL is $16.16. The user's answer of 2026-12-11
    # ("Shorter time limits (Recommended)") changes neither its TTL nor its cap: no TTL
    # fits both the cap and the 0.9 rule below. It must be re-planned, with the owner's
    # yes, before any run; this test then changes with it.
    exp = load_experiment(LLAMA_H100_FP8_CAPACITY_RUNPOD)
    plan = _plan(exp)
    assert not plan.ok
    (refusal,) = plan.refusals
    assert "lives to its TTL) is $16.16, above the effective cap $14.70" in refusal
    assert exp.budget.max_spend == plan.caps.effective == parse_usd("$14.70")
    assert exp.budget.ttl_minutes == 110
    assert plan.total_micros < plan.caps.effective < plan.ttl_worst_micros
    # A shorter TTL that fits the cap breaks the 0.9 rule: at 100 min the worst case is
    # under the cap, but the planned pod time is over 0.9 of the TTL.
    short = exp.model_copy(update={"budget": exp.budget.model_copy(update={"ttl_minutes": 100})})
    short_plan = _plan(short)
    assert short_plan.ttl_worst_micros <= short_plan.caps.effective
    assert short_plan.hosts[0].seconds > 0.9 * short_plan.hosts[0].ttl_s
    # And the TTL at which the 0.9 rule holds is over the cap.
    assert all(
        not _plan(
            exp.model_copy(update={"budget": exp.budget.model_copy(update={"ttl_minutes": m})})
        ).ok
        for m in range(math.ceil(plan.hosts[0].seconds / 0.9 / 60), 111)
    )
    assert plan.n_runs_max == 1 * 5 * 3
    (host,) = plan.hosts
    kinds = [s.kind for s in host.steps]
    assert kinds.count("cold_start") == 1 and "warm_start" not in kinds and "eval" not in kinds
    assert host.seconds < 0.9 * host.ttl_s


def test_the_h100_smoke_runs_the_h100_paths():
    smoke, real = load_experiment(RUNPOD_SMOKE_H100), load_experiment(LLAMA_H100_RUNPOD)
    assert smoke.smoke and not real.smoke
    for field in ("instance_type", "gpu_type_id", "engine_env", "allowed_cuda_versions"):
        assert getattr(smoke.provider, field) == getattr(real.provider, field), field
    assert _load_shape(smoke) == _load_shape(real)
    assert smoke.repetitions == real.repetitions and smoke.slo == real.slo
    assert smoke.quality.subset == real.quality.subset
    assert _eval_paths(real) <= _eval_paths(smoke)
    assert smoke.quality.baseline_variant is not None and smoke.quality.baseline is None
    cells = expand(smoke, REGISTRY)
    real_cells = expand(real, REGISTRY)
    assert len({c.host_key for c in cells}) == 1
    assert {c.launch.image for c in cells} == {c.launch.image for c in real_cells}
    for c in cells:
        assert (c.hardware["gpu"], c.launch.gpus, c.launch.env) == (
            "H100",
            2,
            real_cells[0].launch.env,
        )
        assert c.launch.args[c.launch.args.index("--gpu-memory-utilization") + 1] == "0.95"
    fp8 = cells[1]
    assert (fp8.spec.hf.quant_method, fp8.spec.quantization) == ("compressed-tensors", "fp8")
    # The FP8 cell is selected as the run's is: `model:` names the FP8 registry row
    # (Variant.model), so it is served, gated, recorded and reported under that row's id.
    assert [v.model for v in smoke.variants] == [None, "qwen3-8b-fp8"]
    assert [v.model for v in real.variants] == [None, FP8.id]
    assert all(v.hf is None for v in (*smoke.variants, *real.variants))
    assert (cells[0].spec.id, fp8.spec.id) == ("qwen3-8b", "qwen3-8b-fp8")
    assert fp8.launch.served_model == "qwen3-8b-fp8"
    assert smoke.quality.load().covers(fp8.spec.id)
    # The same FP8 smoke row as the L40S smoke.
    l40s_fp8 = expand(load_experiment(RUNPOD_SMOKE_FP8), REGISTRY)[1]
    assert fp8.spec.id == l40s_fp8.spec.id and fp8.spec.hf == l40s_fp8.spec.hf
    plan = _plan(smoke)
    assert plan.ok, plan.refusals
    assert plan.ttl_worst_micros <= plan.caps.effective == parse_usd("$9")
    # TTL 61 min since 2026-12-11 (the user's "Shorter time limits"): the planned pod
    # time (50.6 min, 0.830 of it) still ends inside 0.9 of the TTL.
    assert smoke.budget.ttl_minutes == 61
    (host,) = plan.hosts
    assert host.seconds < 0.9 * host.ttl_s


def test_the_fp8_smoke_and_runs_include_strict_tool_calling():
    for path in (
        RUNPOD_SMOKE_FP8,
        LLAMA_FP8_RUNPOD,
        EXPERIMENTS_DIR / "llama-3.3-70b-fp8-tp4.yaml",
    ):
        q = load_experiment(path).quality
        assert q is not None and q.subset == "phase0-strict", path.stem


@pytest.mark.parametrize("suite", ["qwen3-8b", "llama-3.3-70b-instruct"])
def test_phase0_strict_is_phase0_plus_the_strict_task(suite):
    s = load_suite(suite)
    phase0 = [t.name for t in s.select("phase0")]
    strict = [t.name for t in s.select("phase0-strict")]
    assert set(strict) == {*phase0, "tool_calling_strict"} and len(strict) == len(phase0) + 1


# --- Variant.model -----------------------------------------------------------------


def test_a_variant_patches_the_registry_entry_it_names():
    exp = Experiment.model_validate(
        mock_doc(
            model="llama-3.3-70b-instruct",
            variants=[{"name": "bf16"}, {"name": "fp8", "model": "llama-3.3-70b-instruct-fp8"}],
        )
    )
    base, cand = expand(exp, REGISTRY)
    assert (base.spec.id, cand.spec.id) == (BF16.id, FP8.id)
    assert cand.spec.model_dump() == FP8.model_dump()
    # `model` picks the entry; it is not a field patched into it.
    assert apply_variant(FP8, exp.variants[1]) == FP8.model_dump(mode="json")
    assert render_launch(cand.spec).served_model == FP8.id


def test_an_unknown_variant_model_is_refused():
    exp = Experiment.model_validate(
        mock_doc(variants=[{"name": "a"}, {"name": "b", "model": "no-such-model"}])
    )
    with pytest.raises(ExpansionError, match="no-such-model"):
        expand(exp, REGISTRY)


def test_the_suite_must_cover_every_variants_model():
    doc = mock_doc(
        model="llama-3.3-70b-instruct",
        variants=[{"name": "a"}, {"name": "b", "model": "qwen3-8b"}],
        quality={"suite": "llama-3.3-70b-instruct", "baseline_variant": "a"},
    )
    with pytest.raises(ExpansionError, match=r"is pinned for .* not qwen3-8b"):
        expand(Experiment.model_validate(doc), REGISTRY)


SUITE = {
    "suite": "mixed-rows",
    "model": "llama-3.3-70b-instruct",
    "also_models": ["llama-3.3-70b-instruct-fp8"],
    "seed": 1234,
    "gate": {"threshold": 0.06, "min_samples": 50, "n_boot": 1000},
    "tasks": [
        {"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 60, "seed": 7}},
        {"name": "json_schema", "kind": "json_schema"},
    ],
    # Hard limits at mock scale. Measured on this Llama path (12 prompts x 16 tokens,
    # jitter 0.25 a side, deterministic per config): the BF16 floor reaches self-KL 0.039 /
    # self top-1 92.7%; the FP8 row KL 0.051 / top-1 91.2%. Stricter on both axes than the
    # 5dc44a8 rule's effective limits here (2 x the floor: KL 0.078, top-1 85.4%).
    "divergence": {
        "prompts": 12,
        "top_k": 5,
        "max_new_tokens": 16,
        "max_kl": 0.07,
        "min_top1": 0.87,
    },
}


@pytest.mark.timeout(240)
def test_an_in_run_bf16_baseline_gates_the_fp8_row(ctx, tmp_path):
    # The H100 draft's gate wiring on the mock: the BF16 cell captures the reference and
    # the FP8 row's cell (another registry entry) is scored on it and gated against it.
    # The FP8 noise is low enough to pass with a clear margin (KL 0.051 vs 0.07, top-1
    # 91.2% vs 87%): this test is about the wiring, not where the gate's line sits.
    suite = write_yaml(tmp_path / "suite.yaml", SUITE)
    jitter = {"logprob_jitter": 0.25}
    exp = Experiment.model_validate(
        mock_doc(
            name="mixed-rows",
            model="llama-3.3-70b-instruct",
            variants=[
                {"name": "bf16", "mock": jitter},
                {
                    "name": "fp8",
                    "model": "llama-3.3-70b-instruct-fp8",
                    "mock": {**jitter, "logprob_noise": 0.2},
                },
            ],
            workloads=[],
            quality={"suite": str(suite), "baseline_variant": "bf16"},
        )
    )
    ctx.provider = MockProvider(hourly_micros=1_000_000)
    outcome = asyncio.run(run_experiment(exp, ctx))
    assert outcome.status.value == "completed", outcome.reason
    (gate,) = outcome.gates
    assert (gate.cell, gate.baseline) == ("fp8", "bf16")
    assert gate.decision == "pass" and not gate.blocked
    kinds = [e["kind"] for e in outcome.events]
    assert "reference_captured" in kinds and "gate" in kinds


# --- two checkpoints on one pod: downloads and disk ----------------------------------


def test_the_fp8_warm_start_is_planned_with_its_download():
    # Each pod downloads a checkpoint on the first start that serves it (the engine runs
    # offline): the FP8 cell's warm restart downloads ~73 GB, and the plan prices it.
    from loom_bench.plan import RUNPOD_TIMING as t

    exp = load_experiment(LLAMA_H100_RUNPOD)
    (host,) = _plan(exp).hosts
    (warm,) = [s for s in host.steps if s.kind == "warm_start"]
    assert warm.label == "vllm-tp2-fp8"
    size = FP8.hf.size_bytes
    assert warm.seconds == pytest.approx(
        size / t.download_bytes_per_s + size / t.load_bytes_per_s + t.engine_init_s
    )


@pytest.mark.parametrize("path", [LLAMA_H100_RUNPOD, RUNPOD_SMOKE_H100, RUNPOD_SMOKE_FP8])
def test_a_pod_disk_must_hold_every_checkpoint_its_cells_serve(path):
    import yaml

    from loom_bench.plan import RUNPOD_DISK_HEADROOM_GB

    exp = load_experiment(path)
    cells = expand(exp, REGISTRY)
    need_gb = sum(dict((c.spec.hf.repo, c.spec.hf.size_bytes) for c in cells).values()) / 1e9
    need_gb += RUNPOD_DISK_HEADROOM_GB
    assert len({c.spec.hf.repo for c in cells}) == 2
    assert exp.provider.container_disk_gb >= need_gb
    assert not [r for r in _plan(exp).refusals if "container_disk_gb" in r]
    # One checkpoint's worth of disk is not enough: both stay on the pod.
    largest = max(c.spec.hf.size_bytes for c in cells) / 1e9 + RUNPOD_DISK_HEADROOM_GB
    doc = yaml.safe_load(path.read_text())
    doc["provider"]["container_disk_gb"] = int(largest) + 1
    small = Experiment.model_validate(doc)
    (refusal,) = [r for r in _plan(small).refusals if "container_disk_gb" in r]
    assert "2 checkpoints" in refusal


def test_a_checkpoint_already_on_the_pod_is_not_planned_again():
    from loom_bench.plan import RUNPOD_TIMING as t
    from loom_bench.plan import Estimator

    exp = load_experiment(RUNPOD_SMOKE_H100)
    base, cand = expand(exp, REGISTRY)
    est = Estimator(exp)
    load_only = base.spec.hf.size_bytes / t.load_bytes_per_s + t.engine_init_s
    # Back onto BF16 after FP8: both are on the pod, nothing is downloaded.
    assert est.warm_start_s([base, cand], base) == pytest.approx(load_only)
    assert est.warm_start_s([base], cand) > est.warm_start_s([base, cand], cand)


# --- the registry rows moved to 2x H100 (2026-10-11); old specs keep their configs -------

# Every 70B spec's cells, by spec and variant: the config hashes recorded (cf4d1614,
# 55102ddb, 9f0853d7, 9e5f7866) or planned when the registry rows still described 4x L40S.
# Each spec restates the hardware it ran on, so moving (or pricing) the rows moves none.
RECORDED_HASHES = {
    ("llama-3.3-70b-tp4-runpod", "vllm-tp4-eagle3"): "dcbdb1ea2a897898",
    ("llama-3.3-70b-tp4", "vllm-tp4-eagle3"): "bff7feb158afcfbc",
    ("llama-3.3-70b-fp8-tp4-runpod", "vllm-tp4-fp8"): "3fd835003bd3cddb",
    ("llama-3.3-70b-fp8-tp4", "vllm-tp4-fp8"): "9e05f94f851dc3a8",
    ("llama-3.3-70b-h100-tp2-runpod", "vllm-tp2"): "2f7fb3f9372ba095",
    ("llama-3.3-70b-h100-tp2-runpod", "vllm-tp2-fp8"): "0381825d763025fd",
    ("llama-3.3-70b-h100-tp2-quality-runpod", "vllm-tp2"): "2f7fb3f9372ba095",
    ("llama-3.3-70b-h100-tp2-quality-runpod", "vllm-tp2-fp8"): "0381825d763025fd",
    ("llama-3.3-70b-h100-tp2-fp8-capacity-runpod", "vllm-tp2-fp8"): "0381825d763025fd",
    # Proposed 2026-10-31, not approved: new configs (H200, TP=1), gated on their own.
    ("llama-3.3-70b-h200-fp8-runpod", "vllm-h200-fp8"): "28182a0916a33499",
    ("llama-3.3-70b-h200-fp8-runpod", "vllm-h200-fp8-eagle3"): "6a006d627f1f8686",
}


def test_every_70b_spec_still_expands_to_its_recorded_config_hashes():
    got = {}
    for path in sorted(EXPERIMENTS_DIR.glob("llama-3.3-70b-*.yaml")):
        for c in expand(load_experiment(path), REGISTRY):
            got[(path.stem, c.variant)] = c.config_hash[:16]
    assert got == RECORDED_HASHES


def test_the_l40s_specs_restate_the_hardware_they_ran_on():
    for path in sorted(EXPERIMENTS_DIR.glob("llama-3.3-70b-*tp4*.yaml")):
        (cell,) = expand(load_experiment(path), REGISTRY)
        spec = cell.spec
        assert (spec.hardware.gpu, spec.hardware.gpus_per_replica, spec.parallelism.tp) == (
            "L40S",
            4,
            4,
        )
        assert spec.clouds == ["aws", "runpod"]
        assert "--gpu-memory-utilization" not in cell.launch.args  # vLLM's default
        assert cell.hardware["instance_type"] in ("g6e.12xlarge", "l40s-x4")


def test_the_registry_row_at_defaults_is_the_h100_cell_on_its_own_pod():
    # A RunPod spec of the 70B rows with no hardware patches: the SXM GPU type id comes
    # from RUNPOD_GPU_TYPE_IDS["H100"] and the pod from the row's instance type, so the
    # launch is 9f0853d7's (argv, image, env); only the model snapshot differs (instance
    # types and clouds), so the config hash is the row's own.
    real = load_experiment(LLAMA_H100_RUNPOD)
    doc = real.model_dump(mode="json")
    doc["provider"]["gpu_type_id"] = None
    doc["variants"] = [{"name": "vllm-tp2"}, {"name": "vllm-tp2-fp8", "model": FP8.id}]
    plain = Experiment.model_validate(doc)
    for row, ran in zip(expand(plain, REGISTRY), expand(real, REGISTRY), strict=True):
        assert row.hardware == ran.hardware
        assert row.hardware["gpu_type_id"] == SXM
        assert row.launch == ran.launch
        assert row.config_hash != ran.config_hash
        assert row.spec.clouds == ["runpod"]
    assert _plan(plain).ok


def test_a_variant_can_restate_the_clouds_and_they_are_validated():
    doc = mock_doc(model="llama-3.3-70b-instruct")
    # The row is RunPod-only; restating AWS needs an AWS instance type too.
    bad = {"name": "a", "clouds": ["aws", "runpod"]}
    with pytest.raises(ExpansionError, match=r"instance_types missing for clouds \['aws'\]"):
        expand(Experiment.model_validate({**doc, "variants": [bad]}), REGISTRY)
    with pytest.raises(ExpansionError, match="clouds"):
        expand(
            Experiment.model_validate({**doc, "variants": [{"name": "a", "clouds": ["azure"]}]}),
            REGISTRY,
        )
    ok = {
        "name": "a",
        "clouds": ["aws", "runpod"],
        "hardware": {"instance_types": {"aws": "p5.48xlarge"}},
    }
    (cell,) = expand(Experiment.model_validate({**doc, "variants": [ok]}), REGISTRY)
    assert cell.spec.clouds == ["aws", "runpod"]
    assert cell.spec.hardware.instance_types.aws == "p5.48xlarge"


def test_a_price_never_moves_a_cell_config_hash():
    # Cells record the model with pricing null (experiment.serving_model_doc): every hash
    # stored before prices existed has it so, and a price is not serving config.
    from loom_bench.registry import Registry

    exp = Experiment.model_validate(mock_doc(model=FP8.id))
    priced = expand(exp, REGISTRY)[0]
    assert priced.spec.pricing is not None and priced.config["model"]["pricing"] is None
    doc = REGISTRY.model_dump(mode="json")
    for m in doc["models"]:
        m["pricing"] = None
    unpriced = expand(exp, Registry.model_validate(doc))[0]
    assert unpriced.config_hash == priced.config_hash
