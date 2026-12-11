"""Draws 2, 3 and 4 of the Lab-terms check of the 8B row: qwen3-8b-lab-terms-runpod-d2/-d3/
-d4.yaml must be qwen3-8b-lab-terms-runpod.yaml (draw 1) on the same terms, differing only
in name, description, datacenter, max_spend and TTL. Together with draw 1 and its smoke
they hold the owner's 6.00 USD (message of about 2026-12-11 00:01 UTC: "up to 4 pods in
total, at least two datacenters, same terms, same total cap of $6 from the bench budget")."""

import csv

import pytest

from loom_bench.budget import caps_for, load_budget
from loom_bench.experiment import EXPERIMENTS_DIR, Experiment, expand, load_experiment
from loom_bench.money import cost_for_seconds, parse_usd
from loom_bench.plan import build_plan
from loom_bench.prices import load_prices
from loom_bench.registry import REPO_ROOT, load_registry

REGISTRY = load_registry()
PRICES = load_prices()
BUDGET = load_budget()
MAIN_PATH = EXPERIMENTS_DIR / "qwen3-8b-lab-terms-runpod.yaml"
MAIN = load_experiment(MAIN_PATH)
SMOKE = load_experiment(EXPERIMENTS_DIR / "runpod-smoke-lab-terms.yaml")
# Each draw and its planned datacenter: draw 2 where draw 1 runs (the 2026-12-10
# session's), draws 3 and 4 in US-NC-1, moved from US-TX-3 (the 2026-12-09 session's),
# which listed no L40S on 2026-12-11 (the owner's answer "A", read at about 2026-12-11
# 04:07:55Z; the d3 and d4 headers quote the question and the answer).
PLANNED = {
    "qwen3-8b-lab-terms-runpod-d2": "US-TX-4",
    "qwen3-8b-lab-terms-runpod-d3": "US-NC-1",
    "qwen3-8b-lab-terms-runpod-d4": "US-NC-1",
}
DRAW_PATHS = {name: EXPERIMENTS_DIR / f"{name}.yaml" for name in PLANNED}
DRAWS = {name: load_experiment(path) for name, path in DRAW_PATHS.items()}
LEADERBOARD = REPO_ROOT / "reports" / "8b-config-sweep-v1" / "leaderboard.csv"
# The owner's cap for draw 1, its smoke and the three draws (2026-12-11, about 00:01 UTC),
# and its split (the operator's plan): 2.00 + 1.00 + 3 x 1.00.
OWNER_CAP = parse_usd("$6.00")
DRAW_CAP = parse_usd("$1.00")
# The YAML lines a draw may set differently from draw 1, by key and indent; every other
# line is the same.
DIFFERING_KEYS = (
    "name",
    "description",
    "  data_center_ids",
    "  max_spend",
    "  ttl_minutes",
)


def _spec_lines(path) -> list[str]:
    """The spec without its comment header, each differing key's value blanked."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#") or not line.strip():
            continue
        key = line.split(":", 1)[0]
        out.append(f"{key}: <differs>" if key in DIFFERING_KEYS else line)
    return out


def _plan(exp: Experiment):
    return build_plan(
        exp, expand(exp, REGISTRY), prices=PRICES, caps=caps_for(exp.budget.max_spend, BUDGET, 0)
    )


def test_the_draws_are_all_the_lab_terms_specs_there_are():
    # A fourth draw, or a renamed one, must come through this test and its cap sum.
    found = {p.stem for p in EXPERIMENTS_DIR.glob("qwen3-8b-lab-terms-runpod*.yaml")}
    assert found == {MAIN_PATH.stem, *PLANNED}
    assert {d.name for d in DRAWS.values()} == set(PLANNED)


@pytest.mark.parametrize("name", sorted(PLANNED))
def test_a_draw_is_draw_one_but_for_name_datacenter_and_budget(name):
    draw = DRAWS[name]
    as_main = draw.model_copy(
        update={
            "name": MAIN.name,
            "description": MAIN.description,
            "provider": draw.provider.model_copy(
                update={"data_center_ids": MAIN.provider.data_center_ids}
            ),
            "budget": draw.budget.model_copy(
                update={"max_spend": MAIN.budget.max_spend, "ttl_minutes": MAIN.budget.ttl_minutes}
            ),
        }
    )
    assert as_main == MAIN
    # And as text: the same lines in the same order, but the keys allowed to differ.
    assert _spec_lines(DRAW_PATHS[name]) == _spec_lines(MAIN_PATH)
    assert draw.description.startswith(f"Draw {name[-1]} of 4 of the Lab-terms check. ")


@pytest.mark.parametrize("name", sorted(PLANNED))
def test_a_draw_has_draw_ones_config_hash_and_the_lab_rows(name):
    with LEADERBOARD.open(newline="", encoding="utf-8") as f:
        rows = [
            r
            for r in csv.DictReader(f)
            if r["workload"] == "chat-sharegpt" and r["config"] == "bf16"
        ]
    assert len(rows) == 1
    (main_cell,) = expand(MAIN, REGISTRY)
    (cell,) = expand(DRAWS[name], REGISTRY)
    assert cell.config_hash == main_cell.config_hash == rows[0]["config_hash"]
    assert cell.launch == main_cell.launch  # image by digest, argv, environment
    assert cell.host_key == main_cell.host_key  # same pod shape: GPU, disk, image


@pytest.mark.parametrize("name", sorted(PLANNED))
def test_a_draw_runs_in_its_planned_datacenter(name):
    assert DRAWS[name].provider.data_center_ids == [PLANNED[name]]


def test_the_draws_and_draw_one_cover_two_datacenters():
    centers = {dc for exp in (MAIN, *DRAWS.values()) for dc in exp.provider.data_center_ids or []}
    assert MAIN.provider.data_center_ids == ["US-TX-4"]
    assert centers == {"US-NC-1", "US-TX-4"}


def test_the_five_caps_sum_to_the_owners_six_dollars():
    caps = [MAIN.budget.max_spend, SMOKE.budget.max_spend]
    caps += [d.budget.max_spend for d in DRAWS.values()]
    assert len(caps) == 5
    assert sum(caps) == OWNER_CAP
    # Draw 1 and its smoke keep their own 3.00 USD of 2026-12-10.
    assert MAIN.budget.max_spend + SMOKE.budget.max_spend == parse_usd("$3.00")


@pytest.mark.parametrize("name", sorted(PLANNED))
def test_a_draw_fits_its_cap_even_at_its_ttl_and_its_ttl_is_the_longest_that_does(name):
    draw = DRAWS[name]
    assert draw.budget.max_spend == DRAW_CAP
    plan = _plan(draw)
    assert plan.ok, plan.refusals
    assert plan.caps.effective == DRAW_CAP
    (host,) = plan.hosts
    assert host.steps[0].kind == "cold_start"
    assert plan.ttl_worst_micros <= DRAW_CAP
    # One more minute would put the worst case over the cap: no room is left unused.
    assert cost_for_seconds(host.hourly_micros, host.ttl_s + 60) > DRAW_CAP
    # The planned pod time fits inside the TTL (the planner refuses it otherwise).
    assert host.seconds < host.ttl_s
    # The same plan as draw 1's, step for step: only the TTL and the cap differ.
    (main_host,) = _plan(MAIN).hosts
    assert [(s.kind, s.seconds) for s in host.steps] == [
        (s.kind, s.seconds) for s in main_host.steps
    ]
    assert host.hourly_micros == main_host.hourly_micros
