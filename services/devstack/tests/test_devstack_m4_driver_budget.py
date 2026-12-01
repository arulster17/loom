"""`loom-m4-acceptance`'s money rules (docs/phase1-m4-spec.md §3 "Stop rules", §6): M4's
cap ($35, CLAUDE.md 2026-12-01), M4-to-date since `m4-start.json` with the FP8 smoke, the
open cap holding the smoke's $1.25 out until it has run, the before-each-step rule (live
pods x (planned length + lease_ttl_s)), and `plan`'s exit 3. Offline, integer
micro-dollars, a fake clock.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from devstack_m4_driver_kit import PRICE_8B, PRICE_70B, T0, make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack.m4_session import (
    FP8_SMOKE_CAP_USD,
    M4_CAP_REASON,
    M4_CAP_USD,
    M4Start,
    PodRow,
    SessionStop,
    billed_micros,
    m4_to_date_micros,
    open_cap_micros,
    step_need_micros,
    usd_micros,
)

HOUR = dt.timedelta(hours=1)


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


def test_the_cap_is_35_with_the_users_reason() -> None:
    assert Decimal("35") == M4_CAP_USD
    assert Decimal("1.25") == FP8_SMOKE_CAP_USD
    assert "CLAUDE.md" in M4_CAP_REASON and "2026-12-01" in M4_CAP_REASON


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


def test_open_cap_holds_the_smoke_out_until_it_ran() -> None:
    assert open_cap_micros(0, smoke_ran=False) == 33_750_000
    assert open_cap_micros(0, smoke_ran=True) == 35_000_000
    # §3's example, at $35: the 8B spent s8, the smoke $0.93 (in to-date once recorded).
    s8 = 1_800_000
    assert open_cap_micros(s8 + 930_000, smoke_ran=True) == 35_000_000 - s8 - 930_000


def test_step_need_is_live_pods_for_the_step_plus_a_lease() -> None:
    live = [row("p", PRICE_70B, T0)]
    # 600 s + 1200 s at $8.42/h = $4.21.
    assert step_need_micros(live, 600, 1200) == 4_210_000
    # A step that creates a pod adds it at the price ceiling.
    assert step_need_micros([], 420, 1200, create_per_hr_micros=PRICE_8B) == 522_000
    assert step_need_micros([], 420, 1200) == 0


def test_require_budget_refuses_and_records(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0 - 10 * HOUR))
    k.platform.rows.append(row("old", 20_000_000, T0 - 10 * HOUR, T0 - 9 * HOUR))
    k.platform.add_row("pod70", model="llama-3.3-70b-instruct-fp8", price=PRICE_70B, ready=True)
    # Open cap 35 - 20 - 1.25 = $13.75; C10 (900 s) + 1200 s at $8.42/h = $4.91: fits.
    ctx.require_budget("c10", 900)
    assert ctx.report.budget[-1]["ok"] is True
    assert ctx.report.budget[-1]["need_usd"] == "4.9117"
    # 5400 s + 1200 s = $15.44 > $13.75: refused before the step.
    with pytest.raises(SessionStop) as e:
        ctx.require_budget("long", 5400)
    assert e.value.reason == "budget"
    assert ctx.report.budget[-1]["ok"] is False
    assert ctx.report.budget[-1]["fp8_smoke_held_out"] is True


def test_the_ratio_price_70b_stops_near_the_spec_point(tmp_path: Path) -> None:
    """§3: with the 70B up at $8.42/h the rule stops the run at cap − 1200 s x $8.42/h
    less the step: at $35 and the smoke recorded, about $32.19 M4-to-date for a 0 s step."""
    start = M4Start(started_at=T0 - 10 * HOUR, fp8_smoke_usd=Decimal("0.93"))
    ctx, k = make_ctx(tmp_path, phase="70b", start=start)
    k.platform.add_row("pod70", model="llama-3.3-70b-instruct-fp8", price=PRICE_70B, ready=True)
    ok_spend = 35_000_000 - 930_000 - 2_806_667  # exactly fits
    k.platform.rows.append(row("old", ok_spend, T0 - 10 * HOUR, T0 - 9 * HOUR))
    ctx.require_budget("edge", 0)
    k.platform.rows[-1] = row("old", ok_spend + 1, T0 - 10 * HOUR, T0 - 9 * HOUR)
    with pytest.raises(SessionStop):
        ctx.require_budget("edge", 0)


def test_plan_fits_both_sessions_from_a_clean_start() -> None:
    v8 = m4.plan_verdict("8b", m4.run_order("8b"), [], M4Start(), T0, lease_ttl_s=1200)
    assert v8.ok
    # 8B: its steps and two C10 re-runs exceed the 120 min box, so the box bounds it.
    assert v8.session_s == 7200
    assert v8.estimate_micros == usd_micros("2.706667")
    assert v8.open_cap_micros == 33_750_000
    v70 = m4.plan_verdict(
        "70b", m4.run_order("70b"), [], M4Start(), T0, lease_ttl_s=1200, smoke_usd=Decimal("0.93")
    )
    assert v70.ok and v70.session_s == 6000
    assert v70.estimate_micros == usd_micros("16.84")
    assert v70.to_date_micros == 930_000 and v70.smoke_ran


def test_plan_refuses_with_exit_3_when_m4_to_date_is_high() -> None:
    start = M4Start(started_at=T0 - 5 * HOUR, fp8_smoke_usd=Decimal("1.19"))
    spent = [row("p", 20_000_000, T0 - 5 * HOUR, T0 - 4 * HOUR)]
    v = m4.plan_verdict("70b", m4.run_order("70b"), spent, start, T0, lease_ttl_s=1200)
    assert not v.ok  # 20 + 1.19 + 16.84 > 35
    doc = v.to_json()
    assert doc["ok"] is False and doc["cap_usd"] == "35"
    # Fewer steps fit (§6: the fix is shorter steps, never a higher cap).
    short = m4.select_items("70b", "c13,c14")
    assert m4.plan_verdict("70b", short, spent, start, T0, lease_ttl_s=1200).ok


def test_start_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "m4-start.json"
    assert M4Start.load(path) == M4Start()
    M4Start(started_at=T0, fp8_smoke_run_id="run-1", fp8_smoke_usd=Decimal("0.93")).save(path)
    got = M4Start.load(path)
    assert got.started_at == T0 and got.fp8_smoke_run_id == "run-1"
    assert got.smoke_micros == 930_000
    assert json.loads(path.read_text())["fp8_smoke"] == {"run_id": "run-1", "usd": "0.93"}
