import math
from fractions import Fraction

import pytest
from typer.testing import CliRunner

from loom_bench.budget import BudgetConfig, caps_for, load_budget
from loom_bench.cli import app
from loom_bench.engines import draft_weights
from loom_bench.experiment import (
    EXPERIMENTS_DIR,
    ExpansionError,
    Experiment,
    expand,
    load_experiment,
)
from loom_bench.money import parse_usd
from loom_bench.plan import (
    AWS_TIMING,
    EVAL_CONCURRENCY,
    EVAL_DIVERGENCE_PROMPT_S,
    EVAL_FLOOR_PROMPT_S,
    EVAL_HARNESS_TASK_S,
    EVAL_ITEM_S,
    EVAL_ITEM_S_PER_STEP_MS,
    MOCK_EVAL_JOB_S,
    RUNPOD_TIMING,
    Estimator,
    PlanError,
    build_plan,
    decode_step_ms,
    runpod_accrual_terms,
)
from loom_bench.prices import HOURS_PER_MONTH, load_prices
from loom_bench.provenance import GitInfo
from loom_bench.quality.divergence import load_prompts
from loom_bench.quality.tasks import TASKS
from loom_bench.quality.tasks.json_schema import load_items
from loom_bench.registry import load_registry, read_yaml
from loom_bench.runner import EXIT_REFUSED, RunnerContext, plan_experiment
from loom_bench.store import repo
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchExperiment

from .conftest import (
    LLAMA,
    LLAMA_H100_FP8_CAPACITY_RUNPOD,
    LLAMA_H100_RUNPOD,
    LLAMA_RUNPOD,
    QWEN,
    QWEN_QUALITY_RUNPOD,
    QWEN_RUNPOD,
    QWEN_SWEEP_RUNPOD,
    RUNPOD_SMOKE,
    RUNPOD_SMOKE_8B_SWEEP,
    RUNPOD_SMOKE_FP8,
    RUNPOD_SMOKE_H100,
    SMOKE,
    mock_doc,
    mock_experiment,
    write_yaml,
)

REGISTRY = load_registry()
PRICES = load_prices()
BUDGET = load_budget()
CAP_50 = parse_usd("$50")


def _plan(exp, overall_spent=0):
    return build_plan(
        exp,
        expand(exp, REGISTRY),
        prices=PRICES,
        caps=caps_for(exp.budget.max_spend, BUDGET, overall_spent),
    )


def test_budget_yaml_caps():
    # overall_cap is the user's: $399.75 since 2026-12-05 ("count it but we can increase
    # the budget by 150 to 400 to compensate and not lose bench quality"), with the lost
    # Phase 0 DB's $142.40 carried over, and the out-of-use PC DB's $3.904562 (the
    # 2026-12-04 v2 smoke), so $253.445438 is left on a fresh DB. Pinned exactly: a cap
    # moves only on the user's word, and spend off the DB is carried, never dropped.
    assert isinstance(BUDGET, BudgetConfig)
    assert BUDGET.per_experiment_cap == CAP_50
    assert BUDGET.overall_cap == parse_usd("$399.75")
    assert [(c.amount, c.date.isoformat()) for c in BUDGET.carried_over] == [
        (parse_usd("$142.40"), "2026-12-04"),
        (parse_usd("$3.904562"), "2026-12-04"),
    ]
    assert BUDGET.overall_cap - BUDGET.carried_over_micros == parse_usd("$253.445438")


def test_budget_config_carried_over_entries_are_dated_and_positive():
    entry = {"amount": "$1", "date": "2026-12-04", "what": "a lost DB"}
    doc = {"overall_cap": "$100", "per_experiment_cap": "$50"}
    assert BudgetConfig.model_validate(doc).carried_over_micros == 0
    assert BudgetConfig.model_validate({**doc, "carried_over": [entry]}).carried_over_micros == (
        parse_usd("$1")
    )
    for bad in ({"amount": "$0"}, {"what": " "}, {"date": None}, {"extra": 1}):
        with pytest.raises(ValueError):
            BudgetConfig.model_validate({**doc, "carried_over": [{**entry, **bad}]})


def test_plan_counts_carried_over_spend(tmp_path):
    # $100 overall with $70 carried over: $30 left, so a $40 experiment is held to $30
    # and its plan (TTL worst case above $30) is refused; without the carry it fits.
    doc = {"overall_cap": "$100", "per_experiment_cap": "$50"}
    carried = BudgetConfig.model_validate(
        {**doc, "carried_over": [{"amount": "$70", "date": "2026-12-04", "what": "lost DB"}]}
    )
    plain = BudgetConfig.model_validate(doc)
    exp = mock_experiment(
        provider={"kind": "mock", "hourly_price": "$3600", "time_scale": 0.01},
        budget={"max_spend": "$40", "ttl_minutes": 0.6},
    )
    for budget, ok in ((plain, True), (carried, False)):
        db = f"sqlite:///{tmp_path / f'{ok}.db'}"
        upgrade(db)
        ctx = RunnerContext(
            db_url=db, out_dir=tmp_path / "out", registry=REGISTRY, prices=PRICES, budget=budget
        )
        _, plan = plan_experiment(exp, ctx)
        assert plan.ok is ok, plan.refusals
        assert plan.caps.carried_over == budget.carried_over_micros
        assert plan.caps.effective == (parse_usd("$40") if ok else parse_usd("$30"))


BILLABLE_WITH_QUALITY = sorted(
    p
    for p in EXPERIMENTS_DIR.glob("*.yaml")
    if (doc := read_yaml(p)).get("quality") and doc["provider"]["kind"] != "mock"
)


def test_some_billable_experiments_gate_quality():
    assert len(BILLABLE_WITH_QUALITY) >= 10


@pytest.mark.parametrize("path", BILLABLE_WITH_QUALITY, ids=lambda p: p.stem)
def test_every_billable_experiment_gates_under_the_hard_limits(path):
    # "Old limits, and REVIEW blocks" (the user, 2026-12-05): a paid run's gate measures
    # divergence and holds it to KL 0.05 nats / top-1 95% or stricter. A spec naming an
    # ad-hoc suite with looser limits, or none, would rank a config under them.
    exp = load_experiment(path)
    assert exp.quality is not None
    policy = exp.quality.load().policy()
    assert policy.max_kl is not None and policy.max_kl <= 0.05, policy.max_kl
    assert policy.min_top1 is not None and policy.min_top1 >= 0.95, policy.min_top1


@pytest.mark.parametrize("path", [QWEN, LLAMA], ids=lambda p: p.stem)
def test_real_experiments_fit_their_caps_with_margin(path):
    plan = _plan(load_experiment(path))
    assert plan.ok, plan.refusals
    assert plan.total_micros < CAP_50 * 0.6
    assert plan.ttl_worst_micros <= plan.caps.effective
    assert len(plan.hosts) == 1  # one host per experiment; warm restarts between configs
    assert plan.hosts[0].steps[0].kind == "cold_start"
    evals = [s for s in plan.hosts[0].steps if s.kind == "eval"]
    assert len(evals) == plan.n_cells and all(s.label.endswith("[phase0]") for s in evals)
    assert plan.hosts[0].seconds < 0.95 * plan.hosts[0].ttl_s


@pytest.mark.parametrize(("path", "pods"), [(QWEN_RUNPOD, 2), (LLAMA_RUNPOD, 1)], ids=str)
def test_runpod_experiments_fit_their_caps_with_ttl_margin(path, pods):
    exp = load_experiment(path)
    assert exp.provider.kind == "runpod"
    plan = _plan(exp)
    assert plan.ok, plan.refusals
    assert plan.ttl_worst_micros <= plan.caps.effective
    assert plan.total_micros < plan.caps.effective * 0.6
    assert len(plan.hosts) == pods  # one pod per engine image
    for host in plan.hosts:
        assert host.provider == "runpod" and host.market == "on_demand"
        assert host.steps[0].kind == "cold_start"
        assert host.seconds < 0.8 * host.ttl_s  # each pod finishes well inside its TTL


def test_the_quality_only_follow_up_fits_its_cap_and_runs_no_load():
    plan = _plan(load_experiment(QWEN_QUALITY_RUNPOD))
    assert plan.ok, plan.refusals
    assert plan.ttl_worst_micros <= plan.caps.effective
    # Three eval passes per pod: the (conservative) estimate is most of the TTL-bound cap.
    assert plan.total_micros < plan.caps.effective * 0.8
    assert plan.n_runs_max == 0 and len(plan.hosts) == 2  # one pod per engine image
    for host in plan.hosts:
        kinds = [s.kind for s in host.steps]
        assert kinds[0] == "cold_start" and kinds.count("eval") == 1
        assert "workload" not in kinds
        assert host.seconds < 0.8 * host.ttl_s


def test_the_quality_only_follow_up_evaluates_the_real_sweeps_configs():
    # It finishes 565b8d3f's gate: same engines, images, model, provider and quality
    # section, so its evals and gate land on that sweep's config hashes.
    follow, real = load_experiment(QWEN_QUALITY_RUNPOD), load_experiment(QWEN_RUNPOD)
    assert not follow.workloads and not follow.smoke
    assert follow.model == real.model and follow.provider == real.provider
    assert follow.variants == real.variants
    # The same quality section, except that the follow-up replicates its passes to
    # settle the gate (replicates change the estimator, not the config hashes).
    assert follow.quality is not None and real.quality is not None
    assert follow.quality.replicates > real.quality.replicates == 1
    assert follow.quality.model_copy(update={"replicates": 1}) == real.quality
    assert [c.config_hash for c in expand(follow, REGISTRY)] == [
        c.config_hash for c in expand(real, REGISTRY)
    ]


def test_runpod_smoke_stays_under_two_twenty_five_even_to_ttl():
    plan = _plan(load_experiment(RUNPOD_SMOKE))
    assert plan.ok, plan.refusals
    assert plan.caps.effective == parse_usd("$2.25")
    assert plan.ttl_worst_micros <= plan.caps.effective  # both pods to their TTL
    assert plan.n_cells == 2 and len(plan.hosts) == 2  # one pod per engine image
    for host in plan.hosts:
        assert host.steps[0].kind == "cold_start"
        assert host.seconds < 0.8 * host.ttl_s


def _eval_paths(exp: Experiment) -> set[tuple[str, str]]:
    """(kind, harness task) of every eval task the experiment runs: what decides which
    code and which dependencies the pod's eval job needs."""
    assert exp.quality is not None
    suite = exp.quality.load()
    tasks = suite.select(exp.quality.subset)
    out = set()
    for t in tasks:
        harness = t.params.get("tasks") if t.kind == "lm_eval" else None
        for name in harness or [t.name]:
            out.add((t.kind, name))
    return out


def _load_shape(exp: Experiment) -> dict[str, tuple[str, str | None, bool]]:
    """Profile -> (load mode, search scale, whether the search can descend below lo)."""
    return {
        w.profile: (
            w.load.mode.value,
            w.load.search.scale if w.load.search else None,
            bool(w.load.search and w.load.search.descend),
        )
        for w in exp.workloads
    }


def test_runpod_smoke_covers_every_code_path_of_the_real_qwen_sweep():
    # The first 8B sweep (058128e9) died on an eval extra the old vLLM-only, eval-less
    # smoke never touched. The smoke must run what the sweep runs, at smoke scale.
    smoke, real = load_experiment(RUNPOD_SMOKE), load_experiment(QWEN_RUNPOD)
    assert smoke.smoke and not real.smoke
    assert smoke.model == real.model and smoke.provider == real.provider
    assert smoke.variants == real.variants  # both engines, same images by digest
    assert _load_shape(smoke) == _load_shape(real)  # profiles, load modes, search scale
    # Same repetitions: the pass verdict's CI uses t with reps-1 degrees of freedom, and
    # at 2 reps (t ~ 12.7) every point failed, so smoke 51ad57b0 never ran the climb.
    assert smoke.repetitions == real.repetitions
    assert smoke.slo == real.slo
    assert smoke.quality is not None and real.quality is not None
    assert (smoke.quality.suite, smoke.quality.subset, smoke.quality.baseline_variant) == (
        real.quality.suite,
        real.quality.subset,
        real.quality.baseline_variant,
    )
    assert smoke.quality.allow_code_exec == real.quality.allow_code_exec
    assert _eval_paths(smoke) == _eval_paths(real)
    assert smoke.quality.limit is not None and real.quality.limit is None
    smoke_div, real_div = smoke.quality.load().divergence, real.quality.load().divergence
    assert smoke_div is not None and real_div is not None  # capture, floor and scoring run
    # Divergence on characters split across byte-level tokens: the smoke's 4 ASCII prompts
    # never met them and SGLang's eval in sweep 565b8d3f died on prompts 20 and 40. The
    # smoke's prompts come from the real set and hold at least one of its hard prompts
    # (bench/tests/quality/test_divergence_byte_split.py proves they split characters).
    pinned = len(load_prompts())
    smoke_ids, real_ids = smoke_div.selected_ids(pinned), real_div.selected_ids(pinned)
    assert set(smoke_ids) <= set(real_ids)
    assert real_div.hard_prompts and set(real_div.hard_prompts) & set(smoke_ids)


def test_the_llama_sweep_runs_no_eval_path_or_load_shape_the_qwen_smoke_misses():
    # No separate Llama smoke: a 4x L40S pod is ~$4.40/h and its 141 GB download alone
    # takes most of an hour. Its eval tasks, load modes and engine image are the Qwen
    # smoke's; what only the real Llama run exercises is TP=4, the 250 GB disk and the
    # gated-model token (docs/runbook-runpod.md).
    smoke, llama = load_experiment(RUNPOD_SMOKE), load_experiment(LLAMA_RUNPOD)
    assert _eval_paths(llama) <= _eval_paths(smoke)
    assert set(_load_shape(llama).items()) <= set(_load_shape(smoke).items())
    smoke_images = {c.launch.image for c in expand(smoke, REGISTRY)}
    llama_cells = expand(llama, REGISTRY)
    assert {c.launch.image for c in llama_cells} <= smoke_images
    # The one engine path the Qwen smoke does not run: EAGLE3 speculative decoding with
    # its pinned draft. The 2026-10-08 70B tuning pod ran exactly this image, draft and
    # revision (docs/benchmark-lab.md "70B tuning"); anything else added here must be
    # covered by the smoke first.
    (cell,) = llama_cells
    eagle3 = "RedHatAI/Llama-3.3-70B-Instruct-speculator.eagle3"
    eagle3_rev = "42864f78d503693ae5fd317419f099ab3b7c13e4"
    assert draft_weights(cell.launch.engine, cell.launch.args) == [(eagle3, eagle3_rev)]
    # (A null arg removes the registry's: gpu_memory_utilization: null restores vLLM's
    # default on 4x L40S under today's H100 row.)
    extra = {
        v.name: {k for k, a in ((v.engine.args or {}) if v.engine else {}).items() if a is not None}
        for v in llama.variants
    }
    assert extra == {"vllm-tp4-eagle3": {"speculative_config"}}
    assert "--gpu-memory-utilization" not in cell.launch.args


def test_runpod_specs_match_their_aws_counterparts_apart_from_the_provider():
    for aws, runpod in ((QWEN, QWEN_RUNPOD), (LLAMA, LLAMA_RUNPOD)):
        a, r = load_experiment(aws), load_experiment(runpod)
        for field in ("model", "variants", "workloads", "repetitions", "slo", "quality"):
            assert getattr(a, field) == getattr(r, field), (runpod.stem, field)


@pytest.mark.parametrize(
    "path",
    [
        QWEN,
        LLAMA,
        SMOKE,
        QWEN_RUNPOD,
        LLAMA_RUNPOD,
        RUNPOD_SMOKE,
        RUNPOD_SMOKE_FP8,
        LLAMA_H100_RUNPOD,
        RUNPOD_SMOKE_H100,
        QWEN_SWEEP_RUNPOD,
        RUNPOD_SMOKE_8B_SWEEP,
    ],
    ids=lambda p: p.stem,
)
def test_bench_plan_cli_accepts_shipped_experiments(path, db):
    result = CliRunner().invoke(app, ["plan", str(path), "--db", db])
    assert result.exit_code == 0, result.output
    assert "estimated spend" in result.output


def test_bench_plan_cli_refuses_the_fp8_capacity_search_at_the_2026_12_11_price(db):
    # An approved spec that `bench plan` refuses, on purpose: at the listed $8.78/h of
    # 2026-12-11 its worst case to TTL is $16.16, over its unchanged $14.70 cap. The
    # user's answer of 2026-12-11 ("Shorter time limits (Recommended)") keeps its TTL and
    # cap; it must be re-planned, with the owner's yes, before any run. When it is
    # re-planned, move it to the list of accepted specs above.
    result = CliRunner().invoke(app, ["plan", str(LLAMA_H100_FP8_CAPACITY_RUNPOD), "--db", db])
    assert result.exit_code == EXIT_REFUSED, result.output
    assert "$16.16" in result.output and "$14.70" in result.output


def test_qwen_plan_warm_starts_sglang_without_redownloading():
    plan = _plan(load_experiment(QWEN))
    steps = {s.kind: s for s in plan.hosts[0].steps}
    assert steps["warm_start"].seconds < steps["cold_start"].seconds
    # Different image (pull) but the same checkpoint: no second download.
    size = REGISTRY.get("qwen3-8b").hf.size_bytes
    expected = (
        AWS_TIMING.image_pull_s + size / AWS_TIMING.load_bytes_per_s + AWS_TIMING.engine_init_s
    )
    assert steps["warm_start"].seconds == pytest.approx(expected)


def test_open_loop_runs_are_priced_with_their_drain_timeout():
    exp = load_experiment(QWEN)
    cell = expand(exp, REGISTRY)[0]
    entry = exp.workloads[0]
    run_s = Estimator(exp).run_s(cell, entry.load, entry.resolve(), 1.0)
    assert run_s == entry.load.duration_s + entry.load.drain_timeout_s + AWS_TIMING.run_overhead_s


def test_planner_refuses_over_budget():
    exp = mock_experiment(provider={"kind": "mock", "hourly_price": "$100000", "time_scale": 0.01})
    plan = _plan(exp)
    assert not plan.ok
    assert any("exceeds the effective cap" in r for r in plan.refusals)


def test_max_spend_above_per_experiment_cap_is_refused():
    plan = _plan(mock_experiment(budget={"max_spend": "$60", "ttl_minutes": 1}))
    assert any("per-experiment cap" in r for r in plan.refusals)


def test_ttl_worst_case_and_ttl_too_short_are_refused():
    pricey = mock_experiment(
        provider={"kind": "mock", "hourly_price": "$100", "time_scale": 0.01},
        budget={"max_spend": "$1", "ttl_minutes": 60},
    )
    assert any("lives to its TTL" in r for r in _plan(pricey).refusals)
    short = mock_experiment(budget={"max_spend": "$1", "ttl_minutes": 0.001})
    assert any("exceeds the host TTL" in r for r in _plan(short).refusals)


def test_aws_ttl_above_the_provider_limit_is_refused():
    exp = load_experiment(QWEN)
    exp = exp.model_copy(update={"budget": exp.budget.model_copy(update={"ttl_minutes": 600})})
    assert any("AWS host limit" in r for r in _plan(exp).refusals)


@pytest.mark.parametrize("loadgen", ["vllm_bench", "sglang_bench"])
def test_external_load_generators_are_refused_on_aws(loadgen, tmp_path, db):
    exp = load_experiment(QWEN).model_copy(update={"loadgen": loadgen})
    (refusal,) = [r for r in _plan(exp).refusals if "loadgen" in r]
    assert f"loadgen {loadgen} runs `" in refusal and "use loadgen native" in refusal
    # the same wrapper is fine where the tool can be installed: mock and local runs
    assert _plan(mock_experiment(loadgen=loadgen)).ok
    path = write_yaml(tmp_path / "exp.yaml", exp.model_dump(mode="json"))
    for command in ("plan", "run"):
        result = CliRunner().invoke(app, [command, str(path), "--db", db])
        assert result.exit_code == EXIT_REFUSED, result.output
        assert "REFUSED" in result.output


def _prior(db, kind, spent):
    with session_scope(db) as s:
        e = repo.create_experiment(
            s,
            name=f"prior-{kind}",
            spec={"provider": {"kind": kind}},
            git=GitInfo(),
            budget_micros=CAP_50,
            status="completed",
        )
        s.get(BenchExperiment, e.id).spent_micros = spent


def test_overall_cap_counts_prior_billable_spend(ctx, db):
    exp = mock_experiment(
        provider={"kind": "mock", "hourly_price": "$3600", "time_scale": 0.01},
        budget={"max_spend": "$40", "ttl_minutes": 0.1},
    )
    _, plan = plan_experiment(exp, ctx)
    assert plan.ok, plan.refusals

    _prior(db, "mock", parse_usd("$149"))  # simulated: never counts
    _, plan = plan_experiment(exp, ctx)
    assert plan.ok and plan.caps.overall_spent == 0

    # Leaves less than the $40 plan needs once the carried-over spend counts too; the
    # refusal depends on the DB's prior spend, not on the carry alone.
    carried = BUDGET.carried_over_micros
    assert carried > 0 and BUDGET.overall_cap - carried > parse_usd("$40")
    prior = BUDGET.overall_cap - carried - parse_usd("$3.75")
    _prior(db, "aws_ec2", prior)
    _, plan = plan_experiment(exp, ctx)
    assert plan.caps.overall_spent == prior and plan.caps.carried_over == carried
    assert plan.caps.effective == BUDGET.overall_cap - carried - prior == parse_usd("$3.75")
    assert not plan.ok


def test_run_refuses_before_creating_anything(db, tmp_path):
    doc = mock_doc(provider={"kind": "mock", "hourly_price": "$100000", "time_scale": 0.01})
    path = write_yaml(tmp_path / "pricey.yaml", doc)
    result = CliRunner().invoke(app, ["run", str(path), "--db", db, "--out", str(tmp_path)])
    assert result.exit_code == EXIT_REFUSED
    assert "REFUSED" in result.output
    with session_scope(db) as s:
        assert s.query(BenchExperiment).count() == 0


def test_dry_run_prints_the_plan_and_stops(db, tmp_path):
    result = CliRunner().invoke(
        app, ["run", str(SMOKE), "--dry-run", "--db", db, "--out", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert "Plan: mock-smoke" in result.output
    with session_scope(db) as s:
        assert s.query(BenchExperiment).count() == 0


def _quality_suite(tmp_path, tasks, **over):
    doc = {"suite": "plan-test", "model": "qwen3-8b", "tasks": tasks, **over}
    return str(write_yaml(tmp_path / "suite.yaml", doc))


JSON_TASK = {"name": "json_schema", "kind": "json_schema"}
JSON_ITEMS = len(load_items()[0])  # the pinned json_schema set (300 at data version 2)
GSM8K = {
    "name": "gsm8k",
    "kind": "lm_eval",
    "params": {"tasks": ["gsm8k"], "metric": "exact_match", "num_concurrent": 32},
}


def _with_quality(exp, suite_path, **quality):
    q = {"suite": suite_path, "baseline_variant": exp.variants[0].name, **quality}
    return Experiment.model_validate({**exp.model_dump(mode="json"), "quality": q})


def test_aws_eval_time_comes_from_the_suite(tmp_path):
    path = _quality_suite(
        tmp_path, [JSON_TASK, {**GSM8K, "items": 100}], divergence={"prompts": 10}
    )
    exp = _with_quality(load_experiment(QWEN), path)
    plan = _plan(exp)
    assert plan.ok, plan.refusals
    steps = plan.hosts[0].steps
    evals = [s for s in steps if s.kind == "eval"]
    # json_schema was timed on GPUs, so it scales with the cell's decode step; this
    # fixture's harness task ("gsm8k", not the suites' gsm8k_cot_llama) never was.
    (cell, _) = expand(exp, REGISTRY)
    json_item_s = EVAL_ITEM_S_PER_STEP_MS["json_schema"] * decode_step_ms(cell.spec)
    expected = (
        JSON_ITEMS * json_item_s / EVAL_CONCURRENCY
        + 100 * EVAL_ITEM_S["lm_eval"] / 32
        + 10 * EVAL_DIVERGENCE_PROMPT_S / EVAL_CONCURRENCY
        + EVAL_HARNESS_TASK_S
        + AWS_TIMING.eval_job_s
    )
    floor = 10 * EVAL_FLOOR_PROMPT_S / 1  # the baseline's noise-floor pass, floor_concurrency 1
    assert [s.seconds for s in evals] == [pytest.approx(expected + floor), pytest.approx(expected)]
    assert exp.quality.baseline_variant in evals[0].label
    assert [s.kind for s in steps].count("eval_setup") == 1
    assert steps[1].kind == "eval_setup" and steps[1].seconds == AWS_TIMING.eval_setup_s
    without = _plan(load_experiment(QWEN).model_copy(update={"quality": None}))
    assert plan.total_seconds - without.total_seconds == pytest.approx(
        2 * expected + floor + AWS_TIMING.eval_setup_s
    )
    assert plan.total_micros > without.total_micros


def test_eval_subset_and_mock_time_scale(tmp_path):
    path = _quality_suite(
        tmp_path, [JSON_TASK, {**GSM8K, "items": 100}], subsets={"q": ["json_schema"]}
    )
    exp = mock_experiment(quality={"suite": path, "baseline_variant": "a", "subset": "q"})
    (step,) = [s for s in _plan(exp).hosts[0].steps if s.kind == "eval"]
    scale = exp.provider.time_scale
    assert step.label.endswith("[q]")
    assert step.seconds == pytest.approx(
        JSON_ITEMS * EVAL_ITEM_S["json_schema"] / EVAL_CONCURRENCY * scale + MOCK_EVAL_JOB_S
    )


def test_every_task_kind_has_an_eval_time_constant():
    assert set(EVAL_ITEM_S) == set(TASKS)


def test_uncounted_lm_eval_task_is_refused(tmp_path):
    exp = _with_quality(load_experiment(QWEN), _quality_suite(tmp_path, [GSM8K]))
    assert any("no item count" in r for r in _plan(exp).refusals)


def test_code_exec_tasks_need_the_opt_in(tmp_path):
    code = {"name": "code", "kind": "code_exec", "params": {"datasets": ["mbpp"]}}
    path = _quality_suite(tmp_path, [JSON_TASK, code], subsets={"safe": ["json_schema"]})
    with pytest.raises(ExpansionError, match="allow_code_exec"):
        expand(_with_quality(load_experiment(QWEN), path), REGISTRY)
    assert expand(_with_quality(load_experiment(QWEN), path, subset="safe"), REGISTRY)
    assert expand(_with_quality(load_experiment(QWEN), path, allow_code_exec=True), REGISTRY)
    with pytest.raises(ExpansionError, match="no subset"):
        expand(_with_quality(load_experiment(QWEN), path, subset="nope"), REGISTRY)


def _runpod(path=QWEN, budget=None, **provider):
    doc = read_yaml(path)
    doc["provider"] = {"kind": "runpod", **provider}
    if budget:
        doc["budget"] = {**doc["budget"], **budget}
    return Experiment.model_validate(doc)


def test_runpod_gives_each_engine_image_its_own_pod():
    plan = _plan(_runpod())
    assert plan.ok, plan.refusals
    assert len(plan.hosts) == 2  # vLLM and SGLang images: one pod each
    for host in plan.hosts:
        kinds = [s.kind for s in host.steps]
        assert kinds[0] == "cold_start" and "warm_start" not in kinds
        assert host.provider == "runpod" and host.market == "on_demand"
        assert host.instance_type == "l40s-x1"
        assert host.steps[-1].kind == "teardown"
        assert host.steps[-1].seconds == RUNPOD_TIMING.teardown_s
    size = REGISTRY.get("qwen3-8b").hf.size_bytes
    t = RUNPOD_TIMING
    cold = t.boot_s + t.image_pull_s + size / t.download_bytes_per_s
    cold += size / t.load_bytes_per_s + t.engine_init_s
    assert plan.hosts[0].steps[0].seconds == pytest.approx(cold)


def test_runpod_hourly_price_is_the_price_book_plus_container_disk():
    host, _ = _plan(_runpod(container_disk_gb=100)).hosts
    it = PRICES.instance("runpod", "secure", "l40s-x1")
    storage = PRICES.region("runpod", "secure").storage
    disk = math.ceil(Fraction(storage.per_gb_month * 100, HOURS_PER_MONTH))
    assert host.hourly_micros == it.on_demand_per_hour + disk
    assert any("API cost," in n for n in host.price_notes)


def test_runpod_llama_needs_a_container_disk_that_fits_the_weights():
    p2p_off = {"NCCL_P2P_DISABLE": "1"}  # a multi-GPU pod must decide NCCL P2P
    refusals = _plan(_runpod(LLAMA, engine_env=p2p_off)).refusals
    (refusal,) = [r for r in refusals if "container_disk_gb" in r]
    assert "container_disk_gb 80 is below the 177 GB" in refusal
    plan = _plan(_runpod(LLAMA, container_disk_gb=250, engine_env=p2p_off))
    assert not [r for r in plan.refusals if "container_disk_gb" in r]
    assert plan.hosts[0].instance_type == "l40s-x4"


def test_runpod_gpu_count_must_match_the_priced_instance():
    refusals = _plan(_runpod(instance_type="l40s-x4")).refusals
    assert any("priced for 4 GPUs, the replica uses 1" in r for r in refusals)


def test_runpod_unpriced_instance_is_a_plan_error():
    with pytest.raises(PlanError, match="no price for runpod/secure"):
        _plan(_runpod(instance_type="l40s-x2"))


def test_runpod_ttl_above_the_pod_limit_is_refused():
    limit_min = runpod_accrual_terms().max_ttl_s / 60
    refusals = _plan(_runpod(budget={"ttl_minutes": limit_min + 1})).refusals
    assert any("RunPod pod limit" in r for r in refusals)


@pytest.mark.parametrize("loadgen", ["vllm_bench", "sglang_bench"])
def test_external_load_generators_are_refused_on_runpod(loadgen):
    exp = _runpod().model_copy(update={"loadgen": loadgen})
    (refusal,) = [r for r in _plan(exp).refusals if "loadgen" in r]
    assert "runpod job environment" in refusal and "use loadgen native on runpod" in refusal
