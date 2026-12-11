"""The Lab-terms check of the 8B row: qwen3-8b-lab-terms-runpod.yaml must be the Lab row
M4's C10 compares against (7a8237d0's bf16 cell, chat-sharegpt at its goodput load), sent
the Lab's way, and its smoke runpod-smoke-lab-terms.yaml must run the same paths at smoke
scale. The two caps are the owner's 3.00 USD for both (2026-12-10, "Both runs")."""

import csv

from loom_bench.budget import caps_for, load_budget
from loom_bench.experiment import EXPERIMENTS_DIR, Experiment, derive_seed, expand, load_experiment
from loom_bench.money import parse_usd
from loom_bench.plan import build_plan
from loom_bench.prices import load_prices
from loom_bench.provenance import config_hash
from loom_bench.registry import REPO_ROOT, load_registry

REGISTRY = load_registry()
PRICES = load_prices()
BUDGET = load_budget()
LAB = load_experiment(EXPERIMENTS_DIR / "qwen3-8b-config-sweep-runpod.yaml")
REAL = load_experiment(EXPERIMENTS_DIR / "qwen3-8b-lab-terms-runpod.yaml")
SMOKE = load_experiment(EXPERIMENTS_DIR / "runpod-smoke-lab-terms.yaml")
LEADERBOARD = REPO_ROOT / "reports" / "8b-config-sweep-v1" / "leaderboard.csv"
WORKLOAD = "chat-sharegpt"
# The workload's profile hash as the Lab's stored runs recorded it (8a4bdb15); the same
# value loom_devstack.m4_requests pins for C10's request sets.
LAB_PROFILE_HASH = "334a484887e52c9dfe1c416f715a192d7b186c8eec10550b867f82fe4fb457b4"
# The seeds of C10's three request sets on 2026-12-10 (c10-8b.json.gz), which are the
# Lab's: derive_seed(0, "chat-sharegpt", 2.213363839400643, rep).
LAB_SEEDS = [748125553, 1179876541, 71609780]
# The owner's cap for the smoke and the run together, 2026-12-10 ("Both runs"), and its
# split between them (the task that built these specs).
OWNER_CAP = parse_usd("$3.00")
REAL_CAP = parse_usd("$2.00")
SMOKE_CAP = parse_usd("$1.00")


def _lab_row() -> dict[str, str]:
    with LEADERBOARD.open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["workload"] == WORKLOAD and r["config"] == "bf16"]
    assert len(rows) == 1
    return rows[0]


def _lab_cell():
    # Without its quality section: no cell's config hash depends on it.
    cells = expand(LAB.model_copy(update={"quality": None}), REGISTRY)
    found = [c for c in cells if c.variant == "bf16"]
    assert len(found) == 1
    return found[0]


def _lab_entry():
    found = [w for w in LAB.workloads if w.name == WORKLOAD]
    assert len(found) == 1
    return found[0]


def _plan(exp: Experiment):
    return build_plan(
        exp, expand(exp, REGISTRY), prices=PRICES, caps=caps_for(exp.budget.max_spend, BUDGET, 0)
    )


def test_each_spec_expands_to_the_lab_rows_cell_and_nothing_else():
    row, lab = _lab_row(), _lab_cell()
    assert row["config_hash"] == lab.config_hash
    for exp in (REAL, SMOKE):
        cells = expand(exp, REGISTRY)
        assert [c.variant for c in cells] == ["bf16"]
        cell = cells[0]
        assert cell.config_hash == row["config_hash"]
        assert cell.launch == lab.launch  # image by digest, argv, environment
        assert cell.spec.hf.revision == row["model_revision"]
        assert cell.launch.image.endswith("@" + row["image_digest"])


def test_the_run_sends_the_lab_rows_load_on_the_lab_rows_terms():
    row, lab = _lab_row(), _lab_entry()
    assert [w.name for w in REAL.workloads] == [WORKLOAD]
    entry = REAL.workloads[0]
    assert (entry.profile, entry.label, entry.overrides) == (lab.profile, lab.label, {})
    assert config_hash(entry.resolve()) == config_hash(lab.resolve()) == LAB_PROFILE_HASH
    value = float(row["goodput_load"])
    assert entry.load.values == [value]
    # Every load field but the search the Lab used to find the value.
    assert entry.load.model_copy(update={"values": None, "search": lab.load.search}) == lab.load
    assert (REAL.repetitions, REAL.seed, REAL.loadgen) == (LAB.repetitions, LAB.seed, LAB.loadgen)
    assert (REAL.slo, REAL.cost_allocation) == (LAB.slo, LAB.cost_allocation)
    seeds = [derive_seed(REAL.seed, entry.name, value, rep) for rep in range(REAL.repetitions)]
    assert seeds == LAB_SEEDS


def test_the_run_has_no_profiler_no_evals_and_is_not_a_smoke():
    assert REAL.quality is None and REAL.profile is None and not REAL.sweep
    assert not REAL.smoke and SMOKE.smoke


def test_the_provider_is_the_labs_pinned_to_us_tx_4():
    # The datacenter is the one difference: it is not in the config hash.
    assert REAL.provider.kind == "runpod"
    assert REAL.provider.data_center_ids == ["US-TX-4"]
    assert REAL.provider.weights_min_bytes_per_s is None
    assert REAL.provider.model_copy(update={"data_center_ids": None}) == LAB.provider


def test_the_smoke_mirrors_the_run_at_smoke_scale():
    assert (SMOKE.model, SMOKE.provider, SMOKE.variants) == (
        REAL.model,
        REAL.provider,
        REAL.variants,
    )
    assert (SMOKE.seed, SMOKE.slo, SMOKE.loadgen) == (REAL.seed, REAL.slo, REAL.loadgen)
    assert SMOKE.quality is None and SMOKE.profile is None and not SMOKE.sweep
    assert [w.name for w in SMOKE.workloads] == [WORKLOAD]
    smoke, real = SMOKE.workloads[0], REAL.workloads[0]
    assert (smoke.profile, smoke.overrides) == (real.profile, real.overrides)
    assert config_hash(smoke.resolve()) == config_hash(real.resolve())
    assert (smoke.load.mode, smoke.load.values) == (real.load.mode, real.load.values)
    assert smoke.load.drain_timeout_s == real.load.drain_timeout_s
    assert smoke.load.duration_s is not None and real.load.duration_s is not None
    assert smoke.load.duration_s < real.load.duration_s
    assert 2 <= SMOKE.repetitions <= REAL.repetitions


def test_the_two_caps_are_the_owners_three_dollars_and_each_plan_fits_its_cap():
    assert (REAL.budget.max_spend, SMOKE.budget.max_spend) == (REAL_CAP, SMOKE_CAP)
    assert REAL.budget.max_spend + SMOKE.budget.max_spend == OWNER_CAP
    for exp in (REAL, SMOKE):
        plan = _plan(exp)
        assert plan.ok, plan.refusals
        assert plan.caps.effective == exp.budget.max_spend
        assert len(plan.hosts) == 1
        host = plan.hosts[0]
        assert host.steps[0].kind == "cold_start"
        # Even a pod that lives to its TTL stays under the cap, and the planned pod time
        # leaves more than half the TTL for a slow host.
        assert plan.ttl_worst_micros <= plan.caps.effective
        assert host.seconds < 0.5 * host.ttl_s
