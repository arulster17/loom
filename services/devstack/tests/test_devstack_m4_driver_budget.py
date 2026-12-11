"""`loom-m4-acceptance`'s money rules (docs/phase1-m4-spec.md §3 "Stop rules", §6, as
PR #37 has them): M4's cap ($52.50, the user's answer of 2026-12-11; $35 before), the
serving guard ($29.50, the same day), M4-to-date since `m4-start.json` with every FP8 smoke
run, the open cap $52.50 − M4-to-date − $1.25 x r (r the
smoke runs still allowed: 2 before the first, the smoke and one retry), the
before-each-step rule (live pods x (planned length + lease_ttl_s)), and `plan`'s exit 3.
Offline, integer micro-dollars, a fake clock.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from decimal import Decimal
from pathlib import Path

import pytest
from devstack_m4_driver_kit import PRICE_8B, PRICE_70B, T0, make_ctx

from loom_bench.prices import load_prices
from loom_bench.registry import load_registry
from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_items_load as load
from loom_devstack.m4_session import (
    FP8_SMOKE_CAP_USD,
    M4_CAP_REASON,
    M4_CAP_USD,
    MAX_SMOKE_RUNS,
    PRICE_CEILING_USD_PER_H,
    REAPER_FAILED_RUNS_COVERED,
    REAPER_SCHEDULE_S,
    REAPER_TAIL_S,
    SERVING_BALANCE_MAX_USD,
    SERVING_GUARD_USD,
    TIME_BOX_S,
    M4Start,
    PodRow,
    SessionStop,
    SmokeRun,
    billed_micros,
    m4_to_date_micros,
    open_cap_micros,
    step_need_micros,
    usd_micros,
)
from loom_platform.serving import load_serving
from loom_poolmgr.manager import build_deployments

HOUR = dt.timedelta(hours=1)
REPO = Path(__file__).resolve().parents[3]


def row(pod: str, price: int, created: dt.datetime, ended: dt.datetime | None = None) -> PodRow:
    return PodRow(
        id=pod,
        model_id="qwen3-8b",
        state="terminated" if ended else "ready",
        created_at=created,
        pod_id=pod,
        cost_per_hr_micros=price,
        terminated_at=ended,
    )


def test_the_cap_is_52_50_with_the_users_reason() -> None:
    # The user's answer of 2026-12-11 (spec §9 Q23): "$52.50 (Recommended)".
    assert Decimal("52.50") == M4_CAP_USD
    assert Decimal("1.25") == FP8_SMOKE_CAP_USD
    assert MAX_SMOKE_RUNS == 2
    assert "CLAUDE.md" in M4_CAP_REASON and "2026-12-11" in M4_CAP_REASON
    assert "$52.50 (Recommended)" in M4_CAP_REASON


def test_the_guard_is_29_50_and_leaves_room_for_both_smoke_caps() -> None:
    # The user's answer of 2026-12-11 (spec §9 Q24): "$29.50, checked by C0 (Recommended)".
    assert Decimal("29.50") == SERVING_GUARD_USD
    # The serving sessions never need more of the cap than the cap less two smoke caps.
    assert SERVING_GUARD_USD <= M4_CAP_USD - MAX_SMOKE_RUNS * FP8_SMOKE_CAP_USD


def test_the_guard_lies_between_the_70bs_wake_and_the_lost_manager_bound(tmp_path: Path) -> None:
    """§6 "Lost manager", §9 Q24. Lower bound: after a passed 70B C0 (a balance of at least
    the 70B's plan) the serving spend is at most $50 - plan, and the wake needs one
    reservation (the listed price x `lease_ttl_s`, as `loom_poolmgr.spend.guard_allows`
    counts it) on top. Upper bound: a create the manager starts at a month-to-date of at
    most guard - reservation, then the reaper's tail at the price ceiling, billed by RunPod
    0.5% above the count (C18's limit), stays within the $50 balance."""
    path = tmp_path / "serving.yaml"
    text = (REPO / "deploy" / "serving.m4-70b.yaml").read_text(encoding="utf-8")
    path.write_text(text.replace("__LOOM_ELASTIC_IP__", "1.1.1.1"), encoding="utf-8")
    registry = load_registry()
    config = load_serving(path, registry=registry)
    dep = build_deployments(config, registry, load_prices())["llama-3.3-70b-instruct-fp8"]
    assert dep.listed_price_per_hr_micros == 8_780_000
    lease = config.lifecycle.lease_ttl_s
    reserve = Decimal(dep.listed_price_per_hr_micros) * lease / 3600  # $2.9267
    plan_70b = m4.plan_verdict(
        "70b", m4.run_order("70b"), [], M4Start(), T0, lease_ttl_s=lease
    ).estimate_micros
    assert plan_70b == usd_micros("23.87")
    balance = usd_micros(SERVING_BALANCE_MAX_USD)
    guard = usd_micros(SERVING_GUARD_USD)
    lower = balance - plan_70b + reserve  # 26.13 + 2.9267 = 29.0567
    assert lower <= guard
    tail = step_need_micros(
        [], 0, 0, create_per_hr_micros=usd_micros(PRICE_CEILING_USD_PER_H["70b"])
    )
    assert tail == usd_micros("23.10")
    worst = guard - reserve + tail  # 29.50 + 20.1733 = 49.6733
    assert worst * Decimal("1.005") <= balance
    assert usd_micros("49.67") < worst < usd_micros("49.68")


def test_the_cap_is_the_serving_balance_plus_the_bench_paid_smoke_caps() -> None:
    # The user's decision of 2026-12-04 (spec §9 Q8): the serving account holds up to $50.
    # The cap may be above it by the two FP8 smoke caps: the smoke runs count in
    # M4-to-date, but the bench account pays them, so they never lower the serving balance.
    # So the $50 balance plus $2.50 of smoke backs the $52.50 cap (§9 Q23's own source).
    # C0's balance check is unchanged: at most $50 and at least the session's plan.
    assert Decimal("50") == SERVING_BALANCE_MAX_USD
    assert M4_CAP_USD == SERVING_BALANCE_MAX_USD + MAX_SMOKE_RUNS * FP8_SMOKE_CAP_USD
    assert SERVING_GUARD_USD < SERVING_BALANCE_MAX_USD


def test_billed_micros_matches_the_managers_spend() -> None:
    r = row("p", PRICE_8B, T0, T0 + HOUR)
    assert billed_micros(r, since=T0, now=T0 + 2 * HOUR) == PRICE_8B
    # Only the part after `since` counts, and a running pod counts up to now.
    assert billed_micros(r, since=T0 + HOUR / 2, now=T0 + 2 * HOUR) == PRICE_8B // 2
    live = row("q", PRICE_70B, T0)
    assert billed_micros(live, since=T0, now=T0 + HOUR / 4) == PRICE_70B // 4
    assert billed_micros(row("x", None, T0), since=T0, now=T0 + HOUR) == 0  # type: ignore[arg-type]


def test_m4_to_date_counts_rows_since_m4_start_plus_the_smoke() -> None:
    before = row("old", PRICE_70B, T0 - 3 * HOUR, T0 - 2 * HOUR)  # M3-era or earlier: not M4
    m4_row = row("p", PRICE_8B, T0, T0 + HOUR)
    rows = [before, m4_row]
    now = T0 + 2 * HOUR
    assert m4_to_date_micros(rows, started_at=None, smoke_micros=None, now=now) == 0
    assert m4_to_date_micros(rows, started_at=T0, smoke_micros=None, now=now) == PRICE_8B
    assert m4_to_date_micros(rows, started_at=T0, smoke_micros=930_000, now=now) == (
        PRICE_8B + 930_000
    )


def test_open_cap_holds_out_a_smoke_cap_per_run_still_allowed() -> None:
    assert open_cap_micros(0, smoke_runs_left=2) == 50_000_000  # before the first run
    assert open_cap_micros(0, smoke_runs_left=1) == 51_250_000  # after a failed first run
    assert open_cap_micros(0, smoke_runs_left=0) == 52_500_000
    # §3's example: the 8B spent s8, the smoke passed at $0.93.
    s8 = 1_800_000
    assert open_cap_micros(s8 + 930_000, smoke_runs_left=0) == 52_500_000 - s8 - 930_000
    # A retry: runs of $1.19 (failed) and $0.93. The 8B session ran under an open cap of
    # $50.00, so both runs still fit in the $52.50 cap and the 70B keeps at least
    # $50.00 − s8; with a single held-out cap the 8B could have spent up to $51.25 and the
    # two runs would have crossed $52.50.
    to_date = s8 + 1_190_000 + 930_000
    assert open_cap_micros(to_date, smoke_runs_left=0) >= 50_000_000 - s8
    two_runs = MAX_SMOKE_RUNS * usd_micros(FP8_SMOKE_CAP_USD)
    cap = usd_micros(M4_CAP_USD)
    assert open_cap_micros(0, smoke_runs_left=2) + two_runs == cap
    assert open_cap_micros(0, smoke_runs_left=1) + two_runs > cap


@pytest.mark.parametrize(
    ("runs", "passed", "left"),
    [
        ([], False, 2),
        ([SmokeRun("r1", Decimal("1.19"))], False, 1),
        # A pass no longer sets r to 0: one more counted run may start for a new 70B
        # release (§9 answer 21), so its $1.25 is still held out.
        ([SmokeRun("r1", Decimal("0.93"))], True, 1),
        ([SmokeRun("r1", Decimal("1.19")), SmokeRun("r2", Decimal("0.93"))], False, 0),
    ],
)
def test_smoke_runs_left(runs: list[SmokeRun], passed: bool, left: int) -> None:
    start = M4Start(started_at=T0, fp8_smoke_runs=runs, fp8_smoke_passed=passed)
    assert start.smoke_runs_left == left
    assert start.smoke_micros == sum(usd_micros(r.usd) for r in runs)


def test_step_need_is_live_pods_for_the_step_plus_a_lease() -> None:
    live = [row("p", PRICE_70B, T0)]
    # 600 s + 1200 s at $9.24/h = $4.62.
    assert step_need_micros(live, 600, 1200) == 4_620_000
    # A step that creates a pod adds it at the price ceiling, for at least the reaper's
    # tail (§6 "Lost manager": 2 h + two 15-minute runs, one of them failed): $1.16/h x
    # 2.5 h = $2.90.
    assert step_need_micros([], 420, 1200, create_per_hr_micros=PRICE_8B) == 2_900_000
    # A create longer than the tail counts its own length: 9000 + 1200 s at $1.16/h.
    assert step_need_micros([], 9000, 1200, create_per_hr_micros=PRICE_8B) == 3_286_667
    assert step_need_micros([], 420, 1200) == 0


def test_the_reaper_tail_matches_the_serving_reaper() -> None:
    """§6 "Lost manager": the reaper takes a pod with no lease once it is SERVING_MIN_AGE
    old, on a 15-minute schedule (reaper_serving.tf), and never retries a failed run (the
    next run is the retry). So the first run past 2 h, up to 2.25 h, and one failed run
    more: 2.5 h. At the 70B's ceiling ($9.24/h) that is $23.10, which crosses the $52.50
    cap after more than $29.40 of earlier spend (before 2026-12-11, at $8.42/h and the $35
    cap: $21.05 and $13.95)."""
    tf = (REPO / "infra" / "aws" / "platform" / "reaper_serving.tf").read_text()
    assert 'schedule_expression = "rate(15 minutes)"' in tf
    assert "maximum_retry_attempts = 0" in tf
    assert REAPER_SCHEDULE_S == 900
    assert REAPER_FAILED_RUNS_COVERED == 1
    assert REAPER_TAIL_S == 2.5 * 3600
    assert step_need_micros([], 0, 0, create_per_hr_micros=PRICE_70B) == 23_100_000
    assert usd_micros(M4_CAP_USD) - 23_100_000 == usd_micros("29.40")


def test_require_budget_refuses_and_records(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0 - 10 * HOUR))
    k.platform.rows.append(row("old", 37_500_000, T0 - 10 * HOUR, T0 - 9 * HOUR))
    k.platform.add_row("pod70", model="llama-3.3-70b-instruct-fp8", price=PRICE_70B, ready=True)
    # Open cap 52.50 - 37.50 - 2 x 1.25 = $12.50; C10 (900 s) + 1200 s at $9.24/h = $5.39:
    # fits.
    ctx.require_budget("c10", 900)
    assert ctx.report.budget[-1]["ok"] is True
    assert ctx.report.budget[-1]["need_usd"] == "5.3900"
    # 5400 s + 1200 s = $16.94 > $12.50: refused before the step.
    with pytest.raises(SessionStop) as e:
        ctx.require_budget("long", 5400)
    assert e.value.reason == "budget"
    assert ctx.report.budget[-1]["ok"] is False
    assert ctx.report.budget[-1]["fp8_smoke_held_out"] is True
    assert ctx.report.budget[-1]["fp8_smoke_runs_left"] == 2


def test_the_ratio_price_70b_stops_near_the_spec_point(tmp_path: Path) -> None:
    """§3: with the 70B up at $9.24/h the rule stops the run at cap − 1200 s x $9.24/h
    less the step: at $52.50, the smoke recorded and one counted run still held out ($1.25,
    §9 answer 21), $52.50 - $1.25 - $3.08 = $48.17 M4-to-date for a 0 s step."""
    start = M4Start(
        started_at=T0 - 10 * HOUR,
        fp8_smoke_runs=[SmokeRun("r1", Decimal("0.93"))],
        fp8_smoke_passed=True,
    )
    ctx, k = make_ctx(tmp_path, phase="70b", start=start)
    k.platform.add_row("pod70", model="llama-3.3-70b-instruct-fp8", price=PRICE_70B, ready=True)
    ok_spend = 52_500_000 - 930_000 - 1_250_000 - 3_080_000  # exactly fits
    k.platform.rows.append(row("old", ok_spend, T0 - 10 * HOUR, T0 - 9 * HOUR))
    ctx.require_budget("edge", 0)
    k.platform.rows[-1] = row("old", ok_spend + 1, T0 - 10 * HOUR, T0 - 9 * HOUR)
    with pytest.raises(SessionStop):
        ctx.require_budget("edge", 0)


def test_plan_fits_both_sessions_from_a_clean_start() -> None:
    v8 = m4.plan_verdict("8b", m4.run_order("8b"), [], M4Start(), T0, lease_ttl_s=1200)
    assert v8.ok
    # 8B: its steps and two C10 re-runs exceed the 157 min box, so the box bounds it.
    assert v8.session_s == 9420
    # Its box and a lease (10620 s) are longer than the reaper's tail (9000 s): $3.422.
    assert v8.estimate_micros == usd_micros("3.422")
    assert v8.open_cap_micros == 50_000_000 and v8.smoke_runs_left == 2
    v70 = m4.plan_verdict(
        "70b",
        m4.run_order("70b"),
        [],
        M4Start(),
        T0,
        lease_ttl_s=1200,
        smoke_runs=[SmokeRun("r1", Decimal("0.93"))],
    )
    assert v70.ok and v70.session_s == 8100
    # The 70B's box and a lease (9300 s) are above the reaper's tail (9000 s): 9300 s at
    # $9.24/h, $23.87.
    assert v70.estimate_micros == usd_micros("23.87")
    # One counted run is still allowed (for a new 70B release, §9 answer 21): its $1.25
    # stays held out, so the open cap is $52.50 - $0.93 - $1.25 = $50.32.
    assert v70.to_date_micros == 930_000 and v70.smoke_runs_left == 1
    assert v70.open_cap_micros == 50_320_000
    # A retried smoke: both runs count in M4-to-date.
    retried = m4.plan_verdict(
        "70b",
        m4.run_order("70b"),
        [],
        M4Start(),
        T0,
        lease_ttl_s=1200,
        smoke_runs=[SmokeRun("r1", Decimal("1.19")), SmokeRun("r2", Decimal("0.93"))],
    )
    assert retried.to_date_micros == 2_120_000 and retried.open_cap_micros == 50_380_000


def test_plan_refuses_with_exit_3_when_m4_to_date_is_high() -> None:
    start = M4Start(
        started_at=T0 - 5 * HOUR,
        fp8_smoke_runs=[SmokeRun("r1", Decimal("1.19"))],
        fp8_smoke_passed=True,
    )
    spent = [row("p", 30_000_000, T0 - 5 * HOUR, T0 - 4 * HOUR)]
    v = m4.plan_verdict("70b", m4.run_order("70b"), spent, start, T0, lease_ttl_s=1200)
    assert not v.ok  # 30 + 1.19 + 1.25 (one counted run still held out) + 23.87 > 52.50
    doc = v.to_json()
    assert doc["ok"] is False and doc["cap_usd"] == "52.50"
    # On the 70B the reaper's tail sets the floor: fewer steps still wake a pod, which a
    # lost manager could take past the cap (§6 "Lost manager"), so they are refused too
    # (30 + 1.19 + 1.25 + 23.10 > 52.50).
    short = m4.select_items("70b", "c13,c14")
    assert not m4.plan_verdict("70b", short, spent, start, T0, lease_ttl_s=1200).ok


@pytest.mark.parametrize(
    ("phase", "full", "short", "edge_full", "edge_short"),
    [
        ("8b", "3.422", "2.90", "46.578", "47.10"),
        ("70b", "23.87", "23.10", "26.45", "27.22"),
    ],
)
def test_the_plan_is_the_box_or_the_reaper_tail(
    phase: str, full: str, short: str, edge_full: str, edge_short: str
) -> None:
    # §6 "Bounds": every session wakes a pod and counts at least the reaper's tail. Both
    # boxes and a lease (8B 10620 s, 70B 9300 s; §9 Q10's longer C10) are above the tail
    # (9000 s), so a full session costs more than a short one, which counts the tail. The
    # open cap at the edge: the 8B's $50.00 less the estimate; before the 70B the smoke
    # passed at $0.93 and one counted run is still allowed for a new release (§9 answer
    # 21), so r is 1 and the pods' edge is $52.50 - $0.93 - $1.25 - the estimate ($26.45
    # for the full session, $27.22 for a short one).
    smoke = [SmokeRun("r1", Decimal("0.93"))] if phase == "70b" else []
    start = M4Start(started_at=T0 - 5 * HOUR)
    for items, tail, edge in (
        (m4.run_order(phase), full, Decimal(edge_full)),
        (m4.select_items(phase, "c13,c14"), short, Decimal(edge_short)),
    ):
        for spent_usd, ok in ((edge, True), (edge + Decimal("0.000001"), False)):
            spent = [row("p", usd_micros(spent_usd), T0 - 5 * HOUR, T0 - 4 * HOUR)]
            v = m4.plan_verdict(phase, items, spent, start, T0, lease_ttl_s=1200, smoke_runs=smoke)
            assert v.estimate_micros == usd_micros(tail)
            assert v.ok is ok


@pytest.mark.parametrize(("phase", "slack"), [("8b", 120), ("70b", 450)])
def test_each_time_box_holds_the_steps_and_one_c10_rerun(phase: str, slack: int) -> None:
    """§3, §6: the box holds the session's steps and one C10 re-run with the slack each
    box had before §9 Q10 (8B 7200 = 6000 + 1080 + 120 s, 70B 6000 = 4650 + 900 + 450 s),
    not a second re-run (a miss then an invalid attempt is cut by the box, as before)."""
    steps = m4.session_steps(phase, m4.run_order(phase))
    total = sum(s.planned_s for s in steps)
    c10 = next(s.planned_s for s in steps if s.key == "c10")
    assert TIME_BOX_S[phase] == total + c10 + slack
    assert TIME_BOX_S[phase] < total + 2 * c10
    assert TIME_BOX_S[phase] + 1200 > REAPER_TAIL_S


@pytest.mark.parametrize(("phase", "planned"), [("8b", 2160), ("70b", 1890)])
def test_c10s_step_is_both_paths_at_the_labs_window(phase: str, planned: float) -> None:
    """C10's planned length: `attempt_planned_s` of 3 repetitions at §5's window, plus
    its preflights (30 s)."""
    duration, warmup, drain = load.LAB_WINDOW[phase]
    plans = [
        load.RepPlan(i, i, [], [], duration, warmup, drain, 600.0, 4096, 2.0) for i in range(3)
    ]
    assert load.attempt_planned_s(plans) + 30 == planned
    step = next(s for s in m4.STEPS[phase] if s.key == "c10")
    assert step.planned_s == planned


def test_the_rehearsals_c10_step_is_one_pair_at_the_8bs_window_and_fits_its_box() -> None:
    """§3 step 1, §5 "The rehearsal's C10": one pair (gateway, direct) of the 8B set's rep 2
    at the 8B's window, plus its preflights (30 s); the rehearsal's box holds its steps and
    the plan's two C10 re-runs."""
    duration, warmup, drain = load.LAB_WINDOW["8b"]
    plan = [load.RepPlan(load.REHEARSAL_REP, 0, [], [], duration, warmup, drain, 600.0, 4096, 2.2)]
    step = next(s for s in m4.STEPS["rehearse"] if s.key == "c10")
    assert load.attempt_planned_s(plan) + 30 == step.planned_s == 740
    steps = m4.session_steps("rehearse", m4.run_order("rehearse"))
    total = sum(s.planned_s for s in steps)
    assert total == 1760
    assert total + m4.C10_PLAN_RERUNS * step.planned_s <= TIME_BOX_S["rehearse"]


def test_start_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "m4-start.json"
    assert M4Start.load(path) == M4Start()
    runs = [SmokeRun("run-1", Decimal("1.19")), SmokeRun("run-2", Decimal("0.93"))]
    M4Start(started_at=T0, fp8_smoke_runs=runs, fp8_smoke_passed=True).save(path)
    got = M4Start.load(path)
    assert got.started_at == T0 and got.fp8_smoke_runs == runs and got.fp8_smoke_passed
    assert got.smoke_micros == 2_120_000
    doc = json.loads(path.read_text())
    assert doc["fp8_smoke"] == [
        {"run_id": "run-1", "usd": "1.19", "commit": None, "passed": None},
        {"run_id": "run-2", "usd": "0.93", "commit": None, "passed": None},
    ]
    # A recorded run keeps its commit, its pass and the checks it failed.
    recorded = [
        SmokeRun("run-3", Decimal("1.1"), commit="b" * 40, passed=False, failed_checks=("x",)),
        SmokeRun("run-4", Decimal("0.9"), commit="c" * 40, passed=True),
    ]
    M4Start(started_at=T0, fp8_smoke_runs=recorded).save(path)
    assert M4Start.load(path).fp8_smoke_runs == recorded
    # The first layout (one run, an object, no commit or pass) still loads.
    first = {"run_id": "run-2", "usd": "0.93"}
    path.write_text(json.dumps({"started_at": T0.isoformat(), "fp8_smoke": first}))
    assert M4Start.load(path).fp8_smoke_runs == runs[1:]


def test_with_runs_replaces_a_run_given_again() -> None:
    start = M4Start(started_at=T0, fp8_smoke_runs=[SmokeRun("r1", Decimal("1.19"))])
    again = start.with_runs([SmokeRun("r1", Decimal("1.19")), SmokeRun("r2", Decimal("0.9"))])
    assert [r.run_id for r in again.fp8_smoke_runs] == ["r1", "r2"] and again.smoke_runs_left == 0
    assert start.fp8_smoke_runs == [SmokeRun("r1", Decimal("1.19"))]  # a copy


@pytest.mark.parametrize(
    ("phase", "model"), [("8b", "qwen3-8b"), ("70b", "llama-3.3-70b-instruct-fp8")]
)
def test_the_price_ceiling_is_the_listed_price_x_the_ratio_plus_disk(
    phase: str, model: str, tmp_path: Path
) -> None:
    """§6: each ceiling is what the manager admits for that model's pod, rounded up to the
    cent: bench/prices.yaml's listed price x the serving file's max_price_ratio, plus the
    container disk's hourly price, both as the manager computes them (`build_deployments`).
    A price row that moves alone fails here, so the driver never prices a pod below what
    the guard lets through."""
    path = tmp_path / "serving.yaml"
    text = (REPO / "deploy" / f"serving.m4-{phase}.yaml").read_text(encoding="utf-8")
    path.write_text(text.replace("__LOOM_ELASTIC_IP__", "1.1.1.1"), encoding="utf-8")
    registry = load_registry()
    config = load_serving(path, registry=registry)
    dep = build_deployments(config, registry, load_prices())[model]
    assert dep.listed_price_per_hr_micros is not None
    ratio = Decimal(str(config.spend.max_price_ratio))
    exact = Decimal(dep.listed_price_per_hr_micros) * ratio + dep.disk_per_hr_micros
    rounded_up = math.ceil(exact / 10_000) * 10_000  # up to the cent
    assert usd_micros(PRICE_CEILING_USD_PER_H[phase]) == rounded_up
    # The probe is one pod of the 8B's serving file: the 8B's ceiling.
    assert PRICE_CEILING_USD_PER_H["probe"] == PRICE_CEILING_USD_PER_H["8b"]
