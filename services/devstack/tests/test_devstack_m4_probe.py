"""`loom-m4-acceptance probe` (m4_probe) on fakes: its money (the owner's $2.50 cap, never
above M4's open cap, M4's own rule unchanged), its refusals before any pod, the sampler
comparison's order and pairs, the report's shape (diagnostic only, numbers, no item
verdict field), the pod-log copy after (b), and the stop on every exit path with a fake
manager. The clock moves only when
slept on, so nothing here waits.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from devstack_m4_driver_kit import T0, Kit, answer_manual, make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_items_load as load
from loom_devstack import m4_probe as probe
from loom_devstack import m4_probe_read as reader
from loom_devstack.acceptance import AcceptanceError
from loom_devstack.m4_session import (
    MODEL_OF,
    SIGNAL_SETTLE_S,
    TIME_BOX_S,
    M4Start,
    SessionCtx,
    SessionStop,
    StopRequested,
    Tenant,
    usd_micros,
)
from loom_poolmgr import podlogs

M8 = MODEL_OF["8b"]
STARTED = T0 - dt.timedelta(days=5)


def probe_ctx(tmp_path: Path, **over: Any) -> tuple[SessionCtx, Kit]:
    start = M4Start(
        started_at=STARTED, balance_baseline_usd=Decimal("50"), balance_baseline_at=STARTED
    )
    ctx, k = make_ctx(tmp_path, phase=probe.PROBE_PHASE, start=start, **over)
    ctx.time_box_s = probe.PROBE_TIME_BOX_S
    return ctx, k


# -- the plan and its money


def test_the_parsers_defaults_are_the_probes_constants() -> None:
    p = m4.parser()
    args = p.parse_args(["probe"])
    assert args.cap_usd == probe.PROBE_CAP_USD == Decimal("2.50")
    assert args.time_box_min * 60 == probe.PROBE_TIME_BOX_S == 5400
    assert args.rep == probe.PROBE_REP == load.REHEARSAL_REP
    assert not (args.skip_gateway_rep or args.skip_sweep or args.skip_sampler_ab)
    assert not args.skip_pod_logs
    plan = probe.plan_of(args)
    assert [s.name for s in plan.steps()] == [
        "wake",
        "paths_preflight",
        "gateway_rep",
        "sweep",
        "pod_logs_after_b",
        "sampler_ab",
        "pod_logs",
    ]
    assert [s.name for s in plan.steps() if s.creates] == ["wake"]


@pytest.mark.parametrize("cap", ["2.51", "35", "0", "-1", "nan", "x"])
def test_a_cap_above_the_owners_or_not_positive_is_a_usage_error(cap: str) -> None:
    with pytest.raises(SystemExit) as e:
        m4.parser().parse_args(["probe", "--cap-usd", cap])
    assert e.value.code == 2


def test_each_step_can_be_skipped() -> None:
    p = m4.parser()
    args = p.parse_args(
        ["probe", "--skip-gateway-rep", "--skip-sweep", "--skip-sampler-ab", "--skip-pod-logs"]
    )
    assert [s.name for s in probe.plan_of(args).steps()] == ["wake"]
    args = p.parse_args(["probe", "--skip-gateway-rep", "--skip-sweep", "--skip-pod-logs"])
    assert [s.name for s in probe.plan_of(args).steps()] == [
        "wake",
        "paths_preflight",
        "sampler_ab",
    ]
    # The copy after (b) only when (c) and the copies both run: else the last copy follows.
    args = p.parse_args(["probe", "--skip-sampler-ab"])
    assert "pod_logs_after_b" not in [s.name for s in probe.plan_of(args).steps()]
    args = p.parse_args(["probe", "--skip-gateway-rep", "--skip-sweep"])
    assert [s.name for s in probe.plan_of(args).steps()][-3:] == [
        "pod_logs_after_b",
        "sampler_ab",
        "pod_logs",
    ]


def test_the_default_plan_fits_its_time_box_and_the_owners_cap() -> None:
    plan = probe.ProbePlan()
    assert plan.planned_s <= plan.time_box_s
    # The copy after (b) is counted like the last one: 420 + 120 + 345 + 720 + 300 + 3190
    # + 300 s, inside the 5400 s box (the box and the cap are unchanged).
    planned = {s.name: s.planned_s for s in plan.steps()}
    assert planned["pod_logs_after_b"] == planned["pod_logs"] == probe.POD_LOGS_PLANNED_S
    assert planned["sampler_ab"] == 8 * (315 + 30 + 20 + 30) + 30  # + the version read, resume
    assert plan.planned_s == 5395.0 and plan.time_box_s == 5400.0
    # $1.16/h x (5400 + 1200) s = $2.1267, inside the owner's $2.50.
    assert probe.probe_estimate_micros(plan.time_box_s, 1200) == 2_126_667
    assert probe.probe_estimate_micros(plan.time_box_s, 1200) <= usd_micros("2.50")
    # M4's own rule prices it at the reaper's tail (2.5 h): $2.90, as `plan` would.
    assert probe.m4_estimate_micros(plan.time_box_s, 1200) == 2_900_000


def _money(plan: probe.ProbePlan, rows: Any = (), start: M4Start | None = None) -> list[str]:
    start = start or M4Start(started_at=STARTED)
    _, problems = probe.money_check(plan, list(rows), start, T0, 1200)
    return problems


def test_the_default_money_fits() -> None:
    record, problems = probe.money_check(probe.ProbePlan(), [], M4Start(STARTED), T0, 1200)
    assert problems == []
    assert record["probe_cap_usd"] == "2.5000" and record["m4_cap_usd"] == "52.50"
    assert record["m4_open_cap_usd"] == "50.0000"  # $52.50 less two FP8 smoke caps held out


def test_no_m4_start_refuses() -> None:
    assert any("no M4 start" in p for p in _money(probe.ProbePlan(), start=M4Start()))


def test_a_cap_above_m4s_open_cap_refuses(tmp_path: Path) -> None:
    _, k = probe_ctx(tmp_path)
    # $49.00 spent since M4's start: the open cap is $52.50 - 49.00 - 2.50 held = $1.00.
    k.platform.add_row(
        "old",
        state="terminated",
        created_at=STARTED,
        terminated_at=STARTED + dt.timedelta(hours=1),
        price=49_000_000,
    )
    problems = _money(probe.ProbePlan(), k.platform.rows)
    assert any("> M4's open cap $1.0000" in p for p in problems)
    assert any("priced by M4's rule $2.9000" in p for p in problems)


def test_a_time_box_the_cap_cannot_hold_refuses() -> None:
    # 120 min: $1.16/h x (7200 + 1200) s = $2.7067 > $2.50.
    problems = _money(probe.ProbePlan(time_box_s=7200))
    assert any("$2.7067, > the probe's cap $2.5000" in p for p in problems)
    # A lower cap the same way.
    problems = _money(probe.ProbePlan(cap_micros=usd_micros("2.00")))
    assert any("> the probe's cap $2.0000" in p for p in problems)


def test_steps_longer_than_the_time_box_refuse() -> None:
    problems = _money(probe.ProbePlan(time_box_s=2400))
    assert any("planned" in p and "> the time box 2400 s" in p for p in problems)
    assert _money(probe.ProbePlan(time_box_s=2400, sampler_ab=False)) == []


def test_the_probe_budget_counts_its_spend_and_the_steps_need(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    plan = probe.ProbePlan(cap_micros=usd_micros("1.00"))
    log: list[Any] = []
    wake = probe.ProbeStep("wake", 420, creates=True)
    probe.require_probe_budget(ctx, plan, wake, T0, log)  # $1.16 x 1620 s = $0.522
    assert log[-1] == {
        "step": "wake",
        "ok": True,
        "spent_usd": "0.0000",
        "need_usd": "0.5220",
        "probe_cap_usd": "1.0000",
    }
    k.platform.add_row("pod1", ready=True)
    k.clock.sleep(1800)  # $0.58 accrued
    with pytest.raises(SessionStop) as e:
        probe.require_probe_budget(ctx, plan, probe.ProbeStep("sweep", 300), T0, log)
    assert e.value.reason == "budget" and "> the probe's cap $1.0000" in e.value.detail
    assert log[-1]["ok"] is False and log[-1]["spent_usd"] == "0.5800"


def test_a_probe_time_box_replaces_the_phases_and_none_keeps_it(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    ctx.time_box_s = 600
    ctx.first_create_at = T0
    k.clock.sleep(601)
    with pytest.raises(SessionStop) as e:
        ctx.checkpoint()
    assert e.value.reason == "time_box" and "> 600 s" in e.value.detail
    # A session's context (time_box_s None) keeps its phase's box.
    s, ks = make_ctx(tmp_path / "s", phase="8b")
    assert s.time_box_s is None
    s.first_create_at = T0
    ks.clock.sleep(TIME_BOX_S["8b"])
    s.checkpoint()  # not past it
    ks.clock.sleep(1)
    with pytest.raises(SessionStop):
        s.checkpoint()


# -- the confirmation and the preflight


GOOD = {"probe_cap_usd": 2.5, "auto_pay_off": True, "auto_reload_off": True, "no_top_up": True}


def test_the_confirmation_names_the_probe_and_its_cap(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    answer_manual(ctx, k.clock, "c0", GOOD, at=4)
    assert probe.probe_confirmation(ctx, probe.ProbePlan(), 2_900_000) == GOOD
    prompt = ctx.report.manual[0]["prompt"]
    assert "DIAGNOSTIC PROBE" in prompt and "$2.5000" in prompt and "answer 2.5000" in prompt
    assert ctx.manual_path("c0").name == "probe-c0.json"  # never 8b-c0.json


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"probe_cap_usd": 35}, "not this probe's cap"),
        ({"probe_cap_usd": "x"}, "must be a number"),
        ({"auto_pay_off": "true"}, "not confirmed"),
        ({"no_top_up": False}, "not confirmed"),
        ({"auto_reload_off": None}, "not confirmed"),
    ],
)
def test_a_wrong_confirmation_refuses(tmp_path: Path, change: dict[str, Any], why: str) -> None:
    ctx, k = probe_ctx(tmp_path)
    answer_manual(ctx, k.clock, "c0", {**GOOD, **change}, at=4)
    with pytest.raises(probe.ProbeRefused, match=why):
        probe.probe_confirmation(ctx, probe.ProbePlan(), 2_900_000)


def test_a_missing_key_or_no_answer_refuses(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    answer_manual(ctx, k.clock, "c0", {"probe_cap_usd": 2.5}, at=4)
    with pytest.raises(probe.ProbeRefused, match="lacks"):
        probe.probe_confirmation(ctx, probe.ProbePlan(), 2_900_000)
    ctx, k = probe_ctx(tmp_path / "late", manual_timeout_s=10.0)
    with pytest.raises(probe.ProbeRefused, match="no answer within 10 s"):
        probe.probe_confirmation(ctx, probe.ProbePlan(), 2_900_000)


def test_the_preflight_refuses_without_this_releases_rehearsal_before_any_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = probe_ctx(tmp_path)
    acc = ctx.acceptance_dir
    acc.mkdir(parents=True)
    release = {"release": "a" * 40, "serving": "m4-8b", "manifest": {"podproxy_bundle": "x"}}
    (acc / "release.json").write_text(json.dumps(release))
    k.runner.scripts["preflight"] = lambda a, s: json.dumps({"mock_backend": False})
    k.runner.scripts["lease-check"] = lambda a, s: json.dumps({"problems": []})
    k.runner.scripts["list-pods"] = lambda a, s: "[]"
    monkeypatch.setattr(m4, "fetch_text", lambda url: "\n".join(m4.GATEWAY_METRICS))
    report = probe.new_report(ctx, probe.ProbePlan())
    with pytest.raises(probe.ProbeRefused) as e:
        probe.probe_preflight(ctx, probe.ProbePlan(), report)
    assert "no rehearsal report (m4-rehearse.json)" in str(e.value)
    assert ctx.report.manual == []  # refused before the confirmation: no wake, no pod
    assert k.runner.cli == []
    assert report["money"]["problems"] == []


# -- the order and the pairs


def test_the_order_has_four_on_off_pairs_with_equal_mean_positions() -> None:
    order = probe.SAMPLER_ORDER
    assert order == ("on", "off", "off", "on", "off", "on", "on", "off")
    assert probe.pairs_of(order) == [(0, 1), (2, 3), (4, 5), (6, 7)]
    on = [i for i, a in enumerate(order) if a == "on"]
    off = [i for i, a in enumerate(order) if a == "off"]
    assert len(on) == len(off) == 4 and sum(on) == sum(off)  # a linear drift falls on both
    with pytest.raises(ValueError):
        probe.pairs_of(("on", "on", "off", "off"))


def _rep(i: int, ttft: float, *, counted: bool = True) -> dict[str, Any]:
    return {
        "index": i,
        "arm": probe.SAMPLER_ORDER[i],
        "counted": counted,
        "engine": {"ttft": {"mean_ms": ttft, "p95_ms": ttft + 100}, "tpot": {"mean_ms": 40.0}},
        "client": {"ttft_p95_ms": ttft + 200, "tpot_p95_ms": 42.0},
        "rtt": {"p95_ms": 30.0},
    }


def test_paired_differences_are_on_minus_off_with_their_standard_error() -> None:
    # on - off per pair: +10, +6, +8, +12 (mean 9, sd 2.582, se 1.291).
    ttft = [110.0, 100.0, 200.0, 206.0, 150.0, 158.0, 312.0, 300.0]
    reps = [_rep(i, t) for i, t in enumerate(ttft)]
    got = probe.paired_differences(reps)
    m = got["metrics"]["engine_ttft_mean_ms"]
    assert m["k"] == 4 and m["diffs_ms"] == [10.0, 6.0, 8.0, 12.0]
    assert m["mean_ms"] == 9.0 and m["se_ms"] == 1.291
    assert m["on_mean_ms"] == 196.5 and m["off_mean_ms"] == 187.5
    assert got["metrics"]["engine_tpot_mean_ms"]["mean_ms"] == 0.0
    assert [p["indices"] for p in got["pairs"]] == [[0, 1], [2, 3], [4, 5], [6, 7]]
    # A repetition that does not count drops its whole pair.
    reps[3] = _rep(3, 206.0, counted=False)
    got = probe.paired_differences(reps)
    assert got["metrics"]["engine_ttft_mean_ms"]["diffs_ms"] == [10.0, 8.0, 12.0]
    assert [p["counted"] for p in got["pairs"]] == [True, False, True, True]
    # One pair: no standard error; a stopped comparison: only its full pairs.
    got = probe.paired_differences(reps[:3])
    assert got["metrics"]["engine_ttft_mean_ms"] == {
        "k": 1,
        "diffs_ms": [10.0],
        "mean_ms": 10.0,
        "se_ms": None,
        "on_mean_ms": 110.0,
        "off_mean_ms": 100.0,
    }


def test_a_comparison_repetition_counts_only_when_measured_and_its_arm_confirmed() -> None:
    ok = {"confirmed": True}
    off_held = {"confirmed": True, "s_lines_in_window": 0, "window_s": 255.0}
    on_held = {"confirmed": True, "s_lines_in_window": 255, "window_s": 255.0}
    doc = {"rep": 2, "seed": 7, "path": "direct", "invalid": [], "invalid_new": []}
    raw = {"per_request": [20.0, 30.0], "per_connection": [20.0]}
    rec = probe.ab_rep_record(1, "off", ok, off_held, object(), doc, raw, None)
    assert rec["counted"] and rec["rtt"]["n"] == 2 and rec["sampler_lines_in_window"] == 0
    rec = probe.ab_rep_record(1, "off", {"confirmed": False}, off_held, object(), doc, raw, None)
    assert not rec["counted"] and rec["not_counted_because"] == [
        "the sampler was not confirmed off before it"
    ]
    rec = probe.ab_rep_record(
        1, "on", ok, on_held, None, {**doc, "invalid": ["send lag"]}, raw, None
    )
    assert rec["not_counted_because"] == [
        "the repetition has no summary",
        "measurement problems",
    ]


def test_the_samplers_own_lines_confirm_its_state_over_the_window() -> None:
    ok = {"confirmed": True}
    doc = {"rep": 2, "seed": 7, "path": "direct", "invalid": [], "invalid_new": []}
    raw = {"per_request": [20.0]}

    def rec(arm: str, lines: Any, window_s: Any = 255.0) -> dict[str, Any]:
        held = {"confirmed": True, "s_lines_in_window": lines, "window_s": window_s}
        return probe.ab_rep_record(0, arm, ok, held, object(), doc, raw, None)

    # "on": at least 0.9 a second (230 of 255 s) counts; 229 does not.
    assert rec("on", 230)["counted"]
    got = rec("on", 229)
    assert not got["counted"] and got["not_counted_because"] == [
        "sampler state not confirmed: 229 sample lines in the 255 s window (fewer than 0.9"
        " a second)"
    ]
    assert got["sampler_lines_in_window"] == 229
    # "off": no line in the window; one is enough to drop it.
    assert rec("off", 0)["counted"]
    assert rec("off", 1)["not_counted_because"] == [
        "sampler state not confirmed: 1 sample lines in the off window"
    ]
    # No count (no window, a failed read): never counted, whichever the arm.
    for arm in ("on", "off"):
        for lines, window_s in ((None, 255.0), (10, None), (True, 255.0), (0, 0)):
            assert rec(arm, lines, window_s)["not_counted_because"] == [
                "sampler state not confirmed: its lines in the window were not counted"
            ]


def test_c10s_product_reasons_are_not_measurement_problems() -> None:
    doc = {
        "rep": 2,
        "invalid": ["the test client fell behind"],
        "invalid_new": ["a missing stats sample"],
        "product": ["gateway CPU-bound"],
    }
    fig = probe.rep_figures(doc, None, probe.rtt_figures(None))
    assert fig["measurement_problems"] == [
        "the test client fell behind",
        "a missing stats sample",
    ]
    assert fig["c10_product_reasons"] == ["gateway CPU-bound"]
    fig = probe.rep_figures({"product": ["gateway CPU-bound"]}, None, probe.rtt_figures(None))
    assert fig["measurement_problems"] == [] and fig["c10_product_reasons"] == ["gateway CPU-bound"]
    # A direct repetition with a product reason still does not count in the pairs.
    ok = {"confirmed": True, "s_lines_in_window": 0, "window_s": 255.0}
    rec = probe.ab_rep_record(
        1, "off", ok, ok, object(), {"product": ["x"]}, {"per_request": []}, None
    )
    assert rec["not_counted_because"] == ["C10's product reasons"]


# -- the comparison step: the switch, the repetitions and the resume


def _ttft_page(n: int) -> str:
    return "\n".join(
        [
            f'vllm:time_to_first_token_seconds_bucket{{le="0.5"}} {n}',
            f'vllm:time_to_first_token_seconds_bucket{{le="+Inf"}} {n}',
            f"vllm:time_to_first_token_seconds_count {n}",
            f"vllm:time_to_first_token_seconds_sum {n * 0.1}",
        ]
    )


WINDOW = (T0.timestamp() + 100.0, T0.timestamp() + 355.0)  # a 255 s measured window


class AB:
    """`step_sampler_ab` on fakes: the version read, the switch and `run_direct` record
    their calls in one list; `direct_rep` is the real one (so `cache_salt` and the engine
    pages are its own), its result then replaced by a clean repetition with `WINDOW`. The
    check after a repetition counts a line a second in an "on" window and none in an
    "off" one. `bad_check` is the repetition whose check after it is not confirmed;
    `stop_at` the one whose run raises a stop; `version` the sampler's start line's."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        bad_check: int | None = None,
        stop_at: int | None = None,
        version: dict[str, Any] | None = None,
    ) -> None:
        self.ctx, self.k = probe_ctx(tmp_path)
        self.k.platform.add_row("pod1", ready=True)
        self.k.platform.pools[M8]["replicas"][0]["token"] = "tok"
        self.rp = load.RepPlan(2, 7, [0.5, 1.5], [], 255, 45, 60, 600, 4096, 2.2)
        self.ctx.shared["probe_rep_plan"] = self.rp
        self.ctx.shared[load.ENGINE_PAGES_KEY] = []
        self.calls: list[tuple[str, Any]] = []
        self.sent: list[tuple[Any, dict[str, Any]]] = []
        self.bad_check, self.stop_at = bad_check, stop_at
        self.version = version or {"confirmed": True, "version": 2, "pausable": True}
        self.windows: list[Any] = []
        real_direct = load.direct_rep

        def direct(ctx: SessionCtx, rp: Any, rep: Any, gpus: int) -> Any:
            real_direct(ctx, rp, rep, gpus)
            doc = {"rep": rp.rep, "seed": rp.seed, "path": "direct", "invalid": []}
            window = [dt.datetime.fromtimestamp(t, dt.UTC).isoformat() for t in WINDOW]
            return object(), {**doc, "invalid_new": [], "window": window}, {"per_request": [20.0]}

        def version_of(ctx: SessionCtx, row: Any) -> dict[str, Any]:
            self.calls.append(("version", None))
            return dict(self.version)

        monkeypatch.setattr(probe, "sampler_version", version_of)
        monkeypatch.setattr(probe, "sampler_switch", self.switch)
        monkeypatch.setattr(load, "run_direct", self.run_direct)
        monkeypatch.setattr(load, "direct_rep", direct)

    def reps_run(self) -> int:
        return sum(1 for c in self.calls if c[0] == "rep")

    def switch(
        self, ctx: SessionCtx, row: Any, want: str, mode: str, *, window: Any = None
    ) -> dict[str, Any]:
        self.calls.append((mode, want))
        ok = not (mode == "check" and self.reps_run() - 1 == self.bad_check)
        got: dict[str, Any] = {"confirmed": ok, "state": want, "want": want, "mode": mode}
        if mode == "check":
            self.windows.append(window)
            seconds = window[1] - window[0]
            got.update(s_lines_in_window=int(seconds) if want == "on" else 0, window_s=seconds)
        return got

    def run_direct(self, ctx: SessionCtx, rp: Any, rep: Any, data: Any, run_id: str) -> Any:
        i = self.reps_run()
        self.calls.append(("rep", i))
        if i == self.stop_at:
            raise SessionStop("time_box", "x")
        self.sent.append((rp, data))
        obs = load.Observation(start={"engine": _ttft_page(0)}, end={"engine": _ttft_page(i + 1)})
        return "error", "not run", obs


def test_the_comparison_switches_before_each_repetition_and_checks_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ab = AB(tmp_path, monkeypatch)
    out: dict[str, Any] = {}
    probe.step_sampler_ab(ab.ctx, probe.ProbePlan(), out, {})
    want: list[tuple[str, Any]] = [("version", None)]  # read before any signal
    for i, arm in enumerate(probe.SAMPLER_ORDER):
        want += [("set", arm), ("rep", i), ("check", arm)]
    assert ab.calls == [*want, ("set", "on")]  # resumed at the end
    # Each check counted the sampler's lines over its own repetition's measured window.
    assert ab.windows == [pytest.approx(WINDOW)] * len(probe.SAMPLER_ORDER)
    assert [r["sampler_lines_in_window"] for r in out["reps"]] == [
        255 if a == "on" else 0 for a in probe.SAMPLER_ORDER
    ]
    assert out["resumed"]["confirmed"] and out["resumed"]["state"] == "on"
    # The same repetition every time: one plan, the same requests, arrivals and seed.
    assert len(ab.sent) == len(probe.SAMPLER_ORDER)
    assert all(rp is ab.rp for rp, _ in ab.sent)
    assert len({json.dumps(d["arrivals"]) + json.dumps(d["requests"]) for _, d in ab.sent}) == 1
    # A fresh cache_salt each time.
    salts = [d["cache_salt"] for _, d in ab.sent]
    assert len(set(salts)) == len(salts) and all(salts)
    # Each record: its arm and its own repetition's engine page.
    reps = out["reps"]
    assert [r["arm"] for r in reps] == list(probe.SAMPLER_ORDER)
    assert [r["engine"]["ttft"]["n"] for r in reps] == list(range(1, 9))
    assert all(r["engine"]["ttft"]["mean_ms"] == 100.0 for r in reps)
    assert all(r["counted"] for r in reps) and all(r["seed"] == 7 for r in reps)
    assert [p["counted"] for p in out["paired"]["pairs"]] == [True] * 4


def test_an_unconfirmed_check_drops_its_repetition_and_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ab = AB(tmp_path, monkeypatch, bad_check=2)
    out: dict[str, Any] = {}
    probe.step_sampler_ab(ab.ctx, probe.ProbePlan(), out, {})
    reps = out["reps"]
    assert not reps[2]["counted"]
    assert reps[2]["not_counted_because"] == [
        f"the sampler was not confirmed {probe.SAMPLER_ORDER[2]} after it"
    ]
    assert [r["counted"] for r in reps] == [True, True, False, True, True, True, True, True]
    assert [p["counted"] for p in out["paired"]["pairs"]] == [True, False, True, True]
    assert out["paired"]["metrics"]["engine_ttft_mean_ms"]["k"] == 3
    assert ab.calls[-1] == ("set", "on")


def test_a_stop_in_the_comparison_leaves_the_sampler_and_keeps_the_pairs_so_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ab = AB(tmp_path, monkeypatch, stop_at=3)
    out: dict[str, Any] = {}
    with pytest.raises(SessionStop):
        probe.step_sampler_ab(ab.ctx, probe.ProbePlan(), out, {})
    assert ab.calls[-1] == ("rep", 3)  # no check after it and no resume
    assert ("set", "on") not in ab.calls[ab.calls.index(("rep", 3)) :]
    assert "resumed" not in out and len(out["reps"]) == 3
    assert [p["counted"] for p in out["paired"]["pairs"]] == [True]


@pytest.mark.parametrize(
    ("version", "why"),
    [
        ({"confirmed": True, "version": 1, "pausable": False, "why": "its version 1 is older"},
         "its version 1 is older"),
        ({"pausable": False, "why": "its start line could not be read"},
         "its start line could not be read"),
    ],
)  # fmt: skip
def test_a_sampler_not_known_to_pause_is_never_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: dict[str, Any], why: str
) -> None:
    ab = AB(tmp_path, monkeypatch, version=version)
    out: dict[str, Any] = {}
    probe.step_sampler_ab(ab.ctx, probe.ProbePlan(), out, {})
    assert ab.calls == [("version", None)]  # no pause, no resume, no repetition
    assert out["sampler_version"] == version
    assert out["skipped"].startswith("(c) not run: the pod sampler is not known to be pausable")
    assert why in out["skipped"] and "no signal was sent" in out["skipped"]
    assert "reps" not in out and "paired" not in out and "resumed" not in out


def _version_doc(ctx: SessionCtx, monkeypatch: pytest.MonkeyPatch, stdout: str) -> Any:
    sent: list[str] = []

    def pod_sh(ctx: SessionCtx, row: Any, script: str, *, timeout_s: float = 60) -> str:
        sent.append(script)
        return stdout

    monkeypatch.setattr(probe.pod, "pod_sh", pod_sh)
    got = probe.sampler_version(ctx, object())  # type: ignore[arg-type]
    assert len(sent) == 1 and '"$py" -I - on version 15 /var/log/loom - -' in sent[0]
    return got


def test_the_sampler_version_read_says_whether_it_can_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _ = probe_ctx(tmp_path)
    assert probe.SAMPLER_PAUSE_VERSION == 2
    line = 'loom-sampler {"confirmed":true,"pid":7,"version":%s}'
    assert _version_doc(ctx, monkeypatch, line % "2")["pausable"] is True
    assert _version_doc(ctx, monkeypatch, line % "3")["pausable"] is True
    got = _version_doc(ctx, monkeypatch, line % "1")
    assert got["pausable"] is False and "older than 2" in got["why"]
    for bad in ('"2"', "null", "true", "2.5"):
        assert _version_doc(ctx, monkeypatch, line % bad)["pausable"] is False
    got = _version_doc(ctx, monkeypatch, 'loom-sampler {"confirmed":false,"why":"no pid"}')
    assert got == {"confirmed": False, "why": "no pid", "pausable": False, "needs_version": 2}
    assert _version_doc(ctx, monkeypatch, "nothing")["pausable"] is False


def test_the_pause_version_is_the_pod_samplers() -> None:
    """The sampler on main has the pause handler from `SAMPLER_PAUSE_VERSION` on, and its
    start line carries `version`."""
    from loom_poolmgr.scripts import pod_sampler

    assert pod_sampler.VERSION >= probe.SAMPLER_PAUSE_VERSION
    src = Path(pod_sampler.__file__).read_text()
    assert "signal.signal(signal.SIGUSR1, on_pause)" in src
    assert '"version": VERSION' in src


# -- the figures


def test_engine_figures_are_the_window_deltas_with_exact_means() -> None:
    start = "\n".join(
        [
            'vllm:time_to_first_token_seconds_bucket{le="0.5"} 10',
            'vllm:time_to_first_token_seconds_bucket{le="+Inf"} 10',
            "vllm:time_to_first_token_seconds_count 10",
            "vllm:time_to_first_token_seconds_sum 1.0",
            "vllm:request_prefill_time_seconds_count 10",
            "vllm:request_prefill_time_seconds_sum 0.5",
        ]
    )
    end = "\n".join(
        [
            'vllm:time_to_first_token_seconds_bucket{le="0.5"} 14',
            'vllm:time_to_first_token_seconds_bucket{le="+Inf"} 14',
            "vllm:time_to_first_token_seconds_count 14",
            "vllm:time_to_first_token_seconds_sum 1.8",
            "vllm:request_prefill_time_seconds_count 14",
            "vllm:request_prefill_time_seconds_sum 0.9",
        ]
    )
    got = probe.engine_figures({"start": start, "end": end})
    assert got["ttft"]["n"] == 4 and got["ttft"]["mean_ms"] == 200.0
    assert got["prefill"]["mean_ms"] == 100.0
    assert got["queue"]["n"] == 0
    assert probe.engine_figures(None) == {"not_measured": "no engine page at a window edge"}


def test_stage_seconds_follow_the_offsets() -> None:
    got = probe.stage_seconds({"pod_running": 30.0, "first_token": 200.0, "compile_probe": 400.0})
    assert got == [
        {"stage": "pod_running", "at_s": 30.0, "since_previous_s": 30.0},
        {"stage": "first_token", "at_s": 200.0, "since_previous_s": 170.0},
        {"stage": "compile_probe", "at_s": 400.0, "since_previous_s": 200.0},
    ]


def test_the_engine_page_widens_only_for_the_probe(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    k.runner.scripts["engine-metrics"] = lambda a, s: "page"
    rep = {"url": "https://p:1", "server_name": "pod1", "token": "tok"}
    load.engine_metrics(ctx, rep)
    assert '\\"keep\\"' not in (k.runner.stdins[-1] or "")  # C10: as before
    ctx.shared[load.ENGINE_KEEP_KEY] = list(probe.ENGINE_METRICS.values())
    load.engine_metrics(ctx, rep)
    assert "vllm:request_queue_time_seconds" in (k.runner.stdins[-1] or "")
    # The page sink: absent for C10 (nothing kept), a list for the probe.
    obs = load.Observation(start={"engine": "a"}, end={"engine": "b"})
    rp = load.RepPlan(2, 7, [], [], 255, 45, 60, 600, 4096, 2.2)
    load.keep_engine_pages(ctx, "direct", rp, obs)
    assert load.ENGINE_PAGES_KEY not in ctx.shared
    ctx.shared[load.ENGINE_PAGES_KEY] = []
    load.keep_engine_pages(ctx, "direct", rp, obs)
    assert ctx.shared[load.ENGINE_PAGES_KEY] == [
        {"path": "direct", "rep": 2, "start": "a", "end": "b"}
    ]


def test_the_engine_metrics_script_keeps_what_it_is_given() -> None:
    lines = [
        "vllm:time_to_first_token_seconds_count 3",
        "vllm:request_queue_time_seconds_count 3",
        "vllm:num_requests_running 1",
    ]
    src = load.ENGINE_METRICS_SRC
    # The keep tuple as the script builds it, from the data or its own default.
    ns: dict[str, Any] = {"d": {}}
    exec(src.split("keep = ", 1)[1].split("\nprint(", 1)[0].join(["keep = ", ""]), ns)
    assert [x for x in lines if x.startswith(ns["keep"])] == lines[:1]
    ns = {"d": {"keep": ["vllm:request_queue_time_seconds"]}}
    exec(src.split("keep = ", 1)[1].split("\nprint(", 1)[0].join(["keep = ", ""]), ns)
    assert [x for x in lines if x.startswith(ns["keep"])] == lines[1:2]


# -- the sweep


def test_a_sweep_batch_is_a_greedy_row_and_the_customer_mix_in_turn() -> None:
    import asyncio

    seen: list[dict[str, Any]] = []
    n_kinds = len(probe.SWEEP_KINDS)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert request.headers["authorization"] == "Bearer key"
        if body.get("seed") == probe.SWEEP_SEED_BASE + 2:
            return httpx.Response(429, json={"error": {}})
        return httpx.Response(200, json={"usage": {"completion_tokens": 16}})

    b = n_kinds + 1  # a greedy row 0, then every kind of the mix once
    got = asyncio.run(
        probe.sweep_batch(
            "http://gateway:8080/v1", "key", M8, b, "c x", transport=httpx.MockTransport(handler)
        )
    )
    want = {k: 1 for k in probe.SWEEP_KINDS}
    want["greedy"] = 2
    assert got["b"] == b and got["start"] == 0 and got["kinds"] == want
    assert got["status"] == {"200": b - 1, "429": 1}
    assert got["status_by_kind"]["seeded"] == {"429": 1}
    assert got["completion_tokens"] == (b - 1) * 16 and got["latency_ms"]["n"] == b - 1
    assert got["logprob_classes"] == [probe.SWEEP_LOGPROB_CLASSES[0]]
    assert len(seen) == b
    # The next batch goes on from where this one stopped.
    assert probe.sweep_rows(3, b - 1) == [
        ("greedy", -1),
        (probe.SWEEP_KINDS[(b - 1) % n_kinds], b - 1),
        (probe.SWEEP_KINDS[b % n_kinds], b),
    ]
    assert probe.sweep_rows(1, 5) == [("greedy", -1)]


def test_the_sweep_bodies_carry_each_kinds_fields() -> None:
    n_kinds = len(probe.SWEEP_KINDS)
    for kind in probe.SWEEP_KINDS:
        body = probe.sweep_body(kind, 0, M8, "t")
        assert body["model"] == M8 and body["messages"] == [{"role": "user", "content": "t"}]
        for name, value in probe.SWEEP_FIELDS[kind].items():
            assert body[name] == value
        if kind in probe.SWEEP_GUIDED:  # the grammar must be able to end
            assert "ignore_eos" not in body and body["max_tokens"] == 128
        else:
            assert body["ignore_eos"] is True and body["max_tokens"] == 16
    assert probe.sweep_body("greedy", 0, M8, "t")["temperature"] == 0
    assert "temperature" not in probe.sweep_body("default", 1, M8, "t")
    assert probe.sweep_body("seeded", 2, M8, "t")["seed"] == probe.SWEEP_SEED_BASE + 2
    assert probe.sweep_body("p_only", 0, M8, "t") == {
        **probe.sweep_body("default", 0, M8, "t"),
        "top_k": -1,
        "top_p": 0.9,
    }
    assert probe.sweep_body("tools_required", 0, M8, "t")["tool_choice"] == "required"
    assert probe.sweep_body("n16", 0, M8, "t")["n"] == 16
    # The n-th logprobs row takes the n-th class, in turn.
    lp = [
        probe.sweep_body("logprobs", n * n_kinds + probe.SWEEP_KINDS.index("logprobs"), M8, "t")
        for n in range(len(probe.SWEEP_LOGPROB_CLASSES) + 1)
    ]
    assert all(x["logprobs"] is True for x in lp)
    assert [x["top_logprobs"] for x in lp] == [
        *probe.SWEEP_LOGPROB_CLASSES,
        probe.SWEEP_LOGPROB_CLASSES[0],
    ]
    with pytest.raises(ValueError):
        probe.sweep_body("beam", 0, M8, "t")
    # The plan's kinds are all there (PLAN.md §4, load (2)).
    for kind in (
        "greedy", "default", "seeded", "p_only", "k_only", "min_p", "frequency_penalty",
        "presence_penalty", "repetition_penalty", "logit_bias", "n4", "n16", "json_schema",
        "tools_required", "logprobs",
    ):  # fmt: skip
        assert kind in probe.SWEEP_KINDS
    assert probe.SWEEP_SIZES[0] == 1 and max(probe.SWEEP_SIZES) > 64


def test_the_sweeps_values_are_the_pod_warm_ups() -> None:
    pw = pytest.importorskip("loom_poolmgr.scripts.pod_warmup")
    assert probe.SWEEP_LOGPROB_CLASSES == pw.LOGPROB_CLASSES
    assert probe.SWEEP_GUIDED_MAX_TOKENS == pw.TOOLS_MAX_TOKENS
    items = {i.name: i.fields for i in (*pw.W1_ITEMS, *pw.W3_ITEMS)}
    pairs = {
        "default": "w1_default",
        "temp07": "w1_temp07",
        "p_only": "w1_p_only",
        "k_only": "w1_k_only",
        "greedy_presence": "w1_greedy_presence",
        "min_p": "w3_min_p",
        "frequency_penalty": "w3_frequency_penalty",
        "presence_penalty": "w3_presence_penalty",
        "repetition_penalty": "w3_repetition_penalty",
        "logit_bias": "w3_logit_bias",
        "n4": "w3_n4",
        "n16": "w3_n16",
        "json_schema": "w3_json_schema",
        "tools_required": "w3_tools_required",
    }
    for kind, item in pairs.items():
        assert probe.SWEEP_FIELDS[kind] == items[item], kind
    assert probe.SWEEP_FIELDS["greedy"] == pw.GREEDY


def test_the_sweep_step_sends_a_full_pass_then_goes_on_until_its_load_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = probe_ctx(tmp_path)
    ctx.tenant = Tenant("org-1", "key")
    sizes: list[int] = []
    starts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(load.GATEWAY_INTERNAL)
        return httpx.Response(200, json={"usage": {"completion_tokens": 16}})

    real = probe.sweep_batch

    async def batch(*a: Any, **kw: Any) -> dict[str, Any]:
        got = await real(*a, transport=httpx.MockTransport(handler), **kw)
        sizes.append(got["b"])
        starts.append(got["start"])
        k.clock.sleep(30)  # each batch takes 30 s of the fake clock
        return got

    monkeypatch.setattr(probe, "sweep_batch", batch)
    out: dict[str, Any] = {}
    probe.step_sweep(ctx, probe.ProbePlan(), out, {})
    # One full pass (17 batches, 510 s), then on in turn until 600 s: three more.
    n = len(probe.SWEEP_SIZES)
    assert sizes == [*probe.SWEEP_SIZES, *probe.SWEEP_SIZES[:3]]
    assert starts == [sum(b - 1 for b in sizes[:i]) for i in range(len(sizes))]
    assert out["load_s"] == 600.0 and out["full_passes"] == 1 and len(out["batches"]) == n + 3
    assert out["requests"] == sum(sizes) and out["status"] == {"200": sum(sizes)}
    assert out["kinds_not_sent"] == []
    assert out["logprob_classes"] == list(probe.SWEEP_LOGPROB_CLASSES)  # all, in one pass
    assert set(out["kinds"]) == set(probe.SWEEP_KINDS)
    assert out["kinds"]["greedy"] >= len(sizes)  # row 0 of every batch


def test_the_sweep_step_always_sends_a_full_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = probe_ctx(tmp_path)
    ctx.tenant = Tenant("org-1", "key")
    sizes: list[int] = []

    async def batch(url: str, key: str, model: str, b: int, text: str, **kw: Any) -> Any:
        sizes.append(b)
        k.clock.sleep(probe.SWEEP_LOAD_S)  # one slow batch takes the whole load time
        return {"b": b, "kinds": {}, "status": {}, "status_by_kind": {}, "logprob_classes": []}

    monkeypatch.setattr(probe, "sweep_batch", batch)
    out: dict[str, Any] = {}
    probe.step_sweep(ctx, probe.ProbePlan(), out, {})
    assert sizes == list(probe.SWEEP_SIZES) and out["full_passes"] == 1


# -- the sampler switch's parsing (its pod script: test_devstack_m4_probe_sampler.py)


def test_the_switch_reads_its_last_line_and_never_raises_on_none() -> None:
    out = 'x\nloom-sampler {"confirmed":true,"state":"off","pid":7,"after_s":1.2}\n'
    assert probe.parse_switch(out)["confirmed"] is True
    assert probe.parse_switch("nothing")["confirmed"] is False
    assert probe.parse_switch("loom-sampler {bad")["confirmed"] is False
    script = probe.sampler_script("off", "set")
    assert '"$py" -I - off set 15 /var/log/loom - -' in script
    script = probe.sampler_script("on", "check", window=(100.0, 355.5))
    assert '"$py" -I - on check 15 /var/log/loom 100.000 355.500' in script
    with pytest.raises(ValueError):
        probe.sampler_script("maybe", "set")
    with pytest.raises(ValueError):
        probe.sampler_script("on", "other")


def test_a_repetitions_window_as_epochs() -> None:
    a = dt.datetime(2026, 12, 11, 1, 0, 0, tzinfo=dt.UTC)
    b = a + dt.timedelta(seconds=255)
    got = probe.window_epochs({"window": [a.isoformat(), b.isoformat()]})
    assert got == (a.timestamp(), b.timestamp())
    for bad in (None, [], ["x", "y"], [b.isoformat(), a.isoformat()], "ab"):
        assert probe.window_epochs({"window": bad}) is None


# -- the report: diagnostic only, no item verdict


def item_verdicts(doc: Any) -> list[str]:
    """Every item verdict field in a written report: a value that is exactly an item
    status, a `verdict` key, an item record (`item` with `status`), an item status as a
    key. The guarantee itself, checked on the written file, independent of the code."""
    found: list[str] = []
    statuses = {"PASS", "FAIL", "NOT RUN", "N/A", "PENDING", "PASSED", "FAILED"}

    def walk(x: Any, path: str) -> None:
        if isinstance(x, dict):
            if "item" in x and "status" in x and x["status"] != probe.WITHHELD:
                found.append(f"{path} (an item record)")
            for k, v in x.items():
                if str(k).strip() in statuses:
                    found.append(f"{path}.{k} (key)")
                if str(k).lower() in ("verdict", "verdicts") and v != probe.WITHHELD:
                    found.append(f"{path}.{k}")
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]")
        elif isinstance(x, str) and x.strip() in statuses:
            found.append(path)

    walk(doc, "$")
    return found


def test_withhold_verdicts_takes_out_verdict_fields_and_keeps_every_other_text() -> None:
    doc = {
        "steps": {
            "c10_like": {"status": "PASS", "item": "c10", "numbers": {"n": 3}},
            "verdict": "FAIL",
            "outcome": "NOT RUN",
            "pod": {"state": "failed", "words": ["pass", "Fail"]},
            "NOT RUN": 2,
        },
        "notes": ["C10 failed", "it passed", "a verdict", "Failures: 2", "PASS"],
        "stop": {"reason": "bootstrap_failed", "detail": "pod failure: bootstrap_failed"},
        "failure": {"failed_by_status": {"502": 1}, "state": "failed"},
        "diagnostic_only": probe.DIAGNOSTIC_ONLY,
        "status": {"200": 5},
    }
    out, found = probe.withhold_verdicts(doc)
    assert item_verdicts(out) == []
    assert sorted(found) == sorted(
        [
            "$.steps.c10_like.status",
            "$.steps.verdict",
            "$.steps.outcome",
            "$.steps.NOT RUN",
            "$.notes[4]",
        ]
    )
    assert out["steps"]["c10_like"] == {
        "status": probe.WITHHELD,
        "item": "c10",
        "numbers": {"n": 3},
    }
    # Every other text exactly as the driver had it: words inside a longer text, the
    # driver's stop reasons and state names, keys, and the report's own sentence.
    assert out["notes"][:4] == ["C10 failed", "it passed", "a verdict", "Failures: 2"]
    assert out["stop"] == doc["stop"] and out["failure"] == doc["failure"]
    assert out["steps"]["pod"] == doc["steps"]["pod"]  # lower case: names, not statuses
    assert out["diagnostic_only"] == probe.DIAGNOSTIC_ONLY
    assert "never a verdict on any M4 item" in out["diagnostic_only"]
    assert out["status"] == {"200": 5}
    assert probe.withhold_verdicts(out)[1] == []  # nothing left to take out


# -- the run: the stop on every exit path


class Box:
    """A fake probe table: the wake makes a ready pod; every other step records its call
    (or does `act`)."""

    def __init__(self, ctx: SessionCtx, k: Kit) -> None:
        self.ctx, self.k = ctx, k
        self.calls: list[str] = []
        self.act: dict[str, Any] = {}
        self.finished = False

    def step(self, name: str) -> Any:
        def fn(ctx: SessionCtx, plan: Any, out: dict[str, Any], report: Any) -> None:
            self.calls.append(name)
            if name == "wake":
                self.k.platform.add_row("pod1", ready=True)
                ctx.note_first_create(ctx.rows())
                out["ready_after_s"] = 0.0
            if name in self.act:
                self.act[name](ctx, out)

        return fn

    def table(self, refuse: str | None = None) -> probe.ProbeTable:
        def preflight(ctx: SessionCtx, plan: Any, report: dict[str, Any]) -> None:
            self.calls.append("preflight")
            if refuse:
                raise probe.ProbeRefused(refuse)

        def finish(ctx: SessionCtx) -> None:
            self.finished = True

        return probe.ProbeTable(
            preflight=preflight,
            setup=lambda ctx: None,
            finish=finish,
            steps={name: self.step(name) for name in probe.STEPS},
        )


def run(tmp_path: Path, box: Box, plan: probe.ProbePlan | None = None, **kw: Any) -> dict[str, Any]:
    path = tmp_path / "acceptance" / "m4-probe-20261211T000000Z.json"
    report = probe.new_report(box.ctx, plan or probe.ProbePlan())
    reason = probe.run_probe(
        box.ctx,
        plan or probe.ProbePlan(),
        box.table(**kw),
        report,
        save=lambda: probe.write_report(report, path),
    )
    doc: dict[str, Any] = json.loads(path.read_text())
    assert doc["exit_reason"] == reason  # the driver's own stop reason, as it is
    assert item_verdicts(doc) == []
    return doc


def stopped(k: Kit) -> bool:
    return k.runner.cli_count("stop", M8) >= 1 and M8 in k.platform.wakes_deleted


def test_a_full_run_records_every_step_then_stops_the_pod(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    box.act["sweep"] = lambda c, o: k.clock.sleep(60)  # a minute of pod time
    doc = run(tmp_path, box)
    assert box.calls == ["preflight", *probe.STEPS]
    assert doc["exit_reason"] == "end" and doc["stop"] is None
    assert stopped(k) and doc["stopping"]["still_live"] == []
    assert box.finished
    assert [w["step"] for w in doc["windows"]] == list(probe.STEPS)
    assert len(doc["budget"]) == len(doc["probe_budget"]) == len(probe.STEPS)
    assert all(b["ok"] for b in doc["probe_budget"])
    assert doc["spend"]["probe_accrual_usd"] == "0.0193"  # $1.16/h x 60 s


def test_the_report_says_first_that_it_is_diagnostic_and_holds_no_verdict(
    tmp_path: Path,
) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)

    def bad(ctx: SessionCtx, out: dict[str, Any]) -> None:
        out["c10"] = {"item": "c10", "status": "FAIL", "verdict": "PASS"}  # never written
        raise AcceptanceError("C10 FAIL: the client failed, PASSED nothing (verdict)")

    box.act["sweep"] = bad
    doc = run(tmp_path, box)
    raw = (tmp_path / "acceptance" / "m4-probe-20261211T000000Z.json").read_text()
    assert next(iter(doc)) == "diagnostic_only"
    assert doc["diagnostic_only"] == probe.DIAGNOSTIC_ONLY
    assert doc["diagnostic_only"].startswith("Diagnostic only.")
    assert doc["driver"] == "loom-m4-acceptance probe" and doc["format"] == "loom-m4-probe/1"
    # No item verdict field anywhere; the error's own text is kept as the driver had it.
    assert item_verdicts(doc) == []
    assert doc["steps"]["sweep"]["c10"] == {
        "item": "c10",
        "status": probe.WITHHELD,
        "verdict": probe.WITHHELD,
    }
    assert sorted(doc["verdict_fields_withheld"]) == [
        "$.steps.sweep.c10.status",
        "$.steps.sweep.c10.verdict",
    ]
    assert doc["steps"]["sweep"]["error"] == (
        "AcceptanceError: C10 FAIL: the client failed, PASSED nothing (verdict)"
    )
    assert doc["exit_reason"] == "end"  # a step's error is recorded; the probe went on
    assert "pod_logs" in box.calls and stopped(k)
    for word in ("passed", "PASS", "FAIL", "PENDING", "NOT RUN"):
        assert f'"{word}"' not in raw
    # Never a session's report or M4's start: only the probe's own file was written.
    names = sorted(p.name for p in (tmp_path / "acceptance").iterdir())
    assert names == ["m4-probe-20261211T000000Z.json"]


def test_a_refused_preflight_wakes_nothing_and_stops_nothing(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    doc = run(tmp_path, box, refuse="probe refused: no rehearsal report")
    assert box.calls == ["preflight"]
    assert doc["exit_reason"] == "preflight"
    assert k.runner.cli == [] and k.platform.wakes_deleted == []
    assert "nothing of its own to stop" in doc["stopping"]["skipped"]


@pytest.mark.parametrize(
    ("where", "what", "reason"),
    [
        ("gateway_rep", "time_box", "time_box"),
        ("sweep", "SIGTERM", "signal"),
        ("sampler_ab", "bootstrap_failed", "bootstrap_failed"),  # the driver's own name
        ("pod_logs", "SIGHUP", "signal"),
    ],
)
def test_every_stop_after_the_wake_stops_the_pod(
    tmp_path: Path, where: str, what: str, reason: str
) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)

    def raise_it(ctx: SessionCtx, out: dict[str, Any]) -> None:
        if what.startswith("SIG"):
            raise StopRequested(what)
        raise SessionStop(what, "x")

    box.act[where] = raise_it
    doc = run(tmp_path, box)
    assert doc["exit_reason"] == reason and doc["stop"]["reason"] == reason
    assert box.calls[-1] == where  # nothing after the stop
    assert stopped(k) and doc["stopping"]["reason"] == reason and box.finished


def test_a_signal_stop_settles_shorter_and_the_time_box_fires(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    settles: list[float] = []
    real = ctx.stop_and_wait

    def spy(reason: str, *, settle_s: float = 0) -> dict[str, Any]:
        settles.append(settle_s)
        return real(reason, settle_s=settle_s)

    ctx.stop_and_wait = spy  # type: ignore[method-assign]

    def interrupt(ctx: SessionCtx, out: dict[str, Any]) -> None:
        raise StopRequested("SIGINT")

    box.act["sweep"] = interrupt
    run(tmp_path, box)
    assert settles == [SIGNAL_SETTLE_S]
    # The time box from the first create, the probe's own.
    ctx, k = probe_ctx(tmp_path / "tb")
    box = Box(ctx, k)
    box.act["gateway_rep"] = lambda c, o: k.clock.sleep(probe.PROBE_TIME_BOX_S + 1)
    doc = run(tmp_path / "tb", box)
    assert doc["exit_reason"] == "time_box" and box.calls[-1] == "gateway_rep"
    assert stopped(k)


def test_the_probes_cap_stops_it_before_a_step_it_cannot_afford(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    # $0.60: the wake ($0.52) and the paths' preflight ($0.43) fit; the comparison
    # ($1.16 x (3190 + 1200) s = $1.41) does not.
    plan = probe.ProbePlan(
        cap_micros=usd_micros("0.60"), gateway_rep=False, sweep=False, pod_logs=False
    )
    doc = run(tmp_path, box, plan)
    assert box.calls == ["preflight", "wake", "paths_preflight"]
    assert doc["exit_reason"] == "budget" and "the probe's cap $0.6000" in doc["stop"]["detail"]
    assert doc["probe_budget"][-1]["step"] == "sampler_ab" and not doc["probe_budget"][-1]["ok"]
    assert stopped(k)


def test_a_driver_error_still_stops_the_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    real = probe.require_probe_budget
    n = {"calls": 0}

    def flaky(*a: Any, **kw: Any) -> None:
        n["calls"] += 1
        if n["calls"] == 3:
            raise RuntimeError("the database went away")
        real(*a, **kw)

    monkeypatch.setattr(probe, "require_probe_budget", flaky)
    doc = run(tmp_path, box)
    assert doc["exit_reason"] == "error" and "RuntimeError" in doc["stop"]["detail"]
    assert box.calls == ["preflight", "wake", "paths_preflight"]
    assert stopped(k)


def test_a_wake_that_leaves_no_ready_pod_stops(tmp_path: Path) -> None:
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)

    def no_pod(ctx: SessionCtx, out: dict[str, Any]) -> None:
        k.platform.pools.clear()
        raise AcceptanceError("cold start numbers")

    box.act["wake"] = no_pod
    doc = run(tmp_path, box)
    assert doc["exit_reason"] == "error" and "is not ready" in doc["stop"]["detail"]
    assert stopped(k)


# -- the pod-log copies: one right after (b), the last one at the end


def data_of(stdin: str) -> Any:
    m = re.search(r"^M4_DATA = __import__\('json'\)\.loads\((.*)\)$", stdin, re.M)
    assert m, "no M4_DATA"
    return json.loads(json.loads(m.group(1)))


# Each copy's plugin `keys` (`Copies`): which copy a reported number came from.
COPY_KEYS = {probe.POD_LOGS_AFTER_B_LABEL: 120, probe.POD_LOGS_LABEL: 130}


class Copies:
    """The poolmgr container's side of the copies on a temporary archive: `pod-logs`
    writes a copy's four kinds (its engine log's plugin line says `keys` of the copy, so
    the report shows which copy a number came from), `read` is the real `m4_probe_read`
    over the real `loom_poolmgr.podlogs`. `fail` names the labels whose copy fails."""

    def __init__(self, tmp_path: Path, k: Kit, fail: tuple[str, ...] = ()) -> None:
        self.archive = tmp_path / "pod-logs"
        self.archive.mkdir()
        self.k, self.fail = k, fail
        self.labels: list[str] = []
        self.reads: list[Any] = []
        k.runner.scripts["pod-clock"] = lambda a, s: json.dumps({"measured": False})
        k.runner.scripts["pod-logs"] = self.pod_logs
        k.runner.scripts["read"] = self.read

    def pod_logs(self, args: list[str], stdin: str) -> str:
        data = data_of(stdin)
        label = str(data["label"])
        self.labels.append(label)
        if label in self.fail:
            return json.dumps({"rc": 255, "files": [], "stderr_tail": "no route to host"})
        stamp = f"20261211T0{len(self.labels)}0000Z"
        t = self.k.clock.now().timestamp()
        bodies = {
            "engine.log": f"(EngineCore pid=88) loom-sampler-warmup registered pid=88"
            f" kernels=4 keys={COPY_KEYS[label]} per_kernel=a:1 num_sm=142 max_num_seqs=256"
            " vllm=0.30.0 cuda_initialized=True\n",
            "podstats.jsonl": json.dumps({"kind": "start", "t": t - 900, "version": 2})
            + "\n"
            + json.dumps({"kind": "s", "t": t - 1})
            + "\n",
            "compile-guard.jsonl": json.dumps({"kind": "start", "t": t - 900}) + "\n",
            "warmup.jsonl": json.dumps({"kind": "result", "phase": "warm", "exit": 0}) + "\n",
        }
        files = []
        for kind, body in bodies.items():
            name = f"{stamp}-pod1-m4-{label}-{kind}"
            (self.archive / name).write_text(body)
            files.append({"name": name, "bytes": len(body)})
        return json.dumps({"rc": 0, "files": files, "problems": []})

    def read(self, args: list[str], stdin: str) -> str:
        data = data_of(stdin)
        self.reads.append(data)
        return json.dumps(reader.read(data, self.archive, podlogs))


def copies_box(tmp_path: Path, fail: tuple[str, ...] = ()) -> tuple[Box, Copies]:
    """A `Box` whose wake makes a ready pod with an SSH endpoint and whose two copy steps
    are the real ones (`step_pod_logs_after_b`, `step_pod_logs`) on `Copies`."""
    ctx, k = probe_ctx(tmp_path)
    box = Box(ctx, k)
    copies = Copies(tmp_path, k, fail)

    def wake(ctx: SessionCtx, plan: Any, out: dict[str, Any], report: Any) -> None:
        box.calls.append("wake")
        k.platform.add_row(
            "pod1", ready=True, public_ip="198.51.100.7", ssh_port=40022, ready_at=k.clock.now()
        )
        ctx.note_first_create(ctx.rows())

    def real(name: str, fn: Any) -> Any:
        def step(ctx: SessionCtx, plan: Any, out: dict[str, Any], report: Any) -> None:
            box.calls.append(name)
            fn(ctx, plan, out, report)

        return step

    table = box.table()
    table.steps.update(
        wake=wake,
        pod_logs_after_b=real("pod_logs_after_b", probe.step_pod_logs_after_b),
        pod_logs=real("pod_logs", probe.step_pod_logs),
    )
    box.table = lambda refuse=None: table  # type: ignore[method-assign]
    return box, copies


def test_the_copy_after_b_comes_before_c_and_the_last_copy_reads_both(tmp_path: Path) -> None:
    box, copies = copies_box(tmp_path)
    doc = run(tmp_path, box)
    assert box.calls == ["preflight", *probe.STEPS]
    assert box.calls.index("pod_logs_after_b") == box.calls.index("sweep") + 1
    assert box.calls.index("pod_logs_after_b") < box.calls.index("sampler_ab")
    assert copies.labels == [probe.POD_LOGS_AFTER_B_LABEL, probe.POD_LOGS_LABEL]
    # The first reading saw only its own copy; the last one both, the latest per kind.
    assert [[c["label"] for c in r["copies"]] for r in copies.reads] == [
        [probe.POD_LOGS_AFTER_B_LABEL],
        [probe.POD_LOGS_AFTER_B_LABEL, probe.POD_LOGS_LABEL],
    ]
    ev = doc["pod_evidence"]
    assert [(c["label"], c["fetched"]) for c in ev["copies"]] == [
        (probe.POD_LOGS_AFTER_B_LABEL, True),
        (probe.POD_LOGS_LABEL, True),
    ]
    assert ev["read_after_copy"] == probe.POD_LOGS_LABEL
    assert set(ev["read_from"].values()) == {probe.POD_LOGS_LABEL}
    assert doc["plugin"]["registered_keys"] == 130  # the last copy's
    assert doc["host"]["sampler_version"] == 2
    after_b = doc["steps"]["pod_logs_after_b"]
    assert after_b["read"]["sources"]["engine"] == probe.POD_LOGS_AFTER_B_LABEL
    assert doc["exit_reason"] == "end" and stopped(box.k)


def test_a_time_box_stop_in_c_leaves_the_evidence_of_a_and_b_labelled(tmp_path: Path) -> None:
    box, copies = copies_box(tmp_path)

    def past_the_box(ctx: SessionCtx, out: dict[str, Any]) -> None:
        box.k.clock.sleep(probe.PROBE_TIME_BOX_S + 1)
        ctx.checkpoint()

    box.act["sampler_ab"] = past_the_box
    doc = run(tmp_path, box)
    assert doc["exit_reason"] == "time_box" and doc["stop"]["reason"] == "time_box"
    assert box.calls[-1] == "sampler_ab" and "pod_logs" not in box.calls  # (d) never ran
    assert stopped(box.k) and box.finished  # the stop ran on this path
    assert copies.labels == [probe.POD_LOGS_AFTER_B_LABEL]
    ev = doc["pod_evidence"]
    assert [c["label"] for c in ev["copies"]] == [probe.POD_LOGS_AFTER_B_LABEL]
    assert ev["read_after_copy"] == probe.POD_LOGS_AFTER_B_LABEL
    assert ev["read_from"] == {
        "engine": probe.POD_LOGS_AFTER_B_LABEL,
        "podstats": probe.POD_LOGS_AFTER_B_LABEL,
        "compile_guard": probe.POD_LOGS_AFTER_B_LABEL,
        "warmup": probe.POD_LOGS_AFTER_B_LABEL,
    }
    assert doc["plugin"]["registered_keys"] == 120  # (a) and (b)'s evidence, read
    assert doc["cause_a"]["by_step"].keys() >= {"gateway_rep", "sweep"}
    # The copy's files are on the box, readable by the reader on their own.
    names = sorted(p.name for p in copies.archive.iterdir())
    assert len(names) == 4 and all(f"-m4-{probe.POD_LOGS_AFTER_B_LABEL}-" in n for n in names)
    again = reader.read(
        {"copies": [{"label": probe.POD_LOGS_AFTER_B_LABEL, "files": names}],
         "ready_at": 0, "windows": [], "until": None},
        copies.archive,
        podlogs,
    )  # fmt: skip
    assert again["plugin"]["registered_keys"] == 120 and again["problems"] == []


def test_a_failed_copy_after_b_is_recorded_and_the_probe_goes_on(tmp_path: Path) -> None:
    box, copies = copies_box(tmp_path, fail=(probe.POD_LOGS_AFTER_B_LABEL,))
    doc = run(tmp_path, box)
    assert box.calls == ["preflight", *probe.STEPS] and doc["exit_reason"] == "end"
    step = doc["steps"]["pod_logs_after_b"]
    assert step["not_copied"].startswith("the pod-log copy 'probe-after-b' was not made: ssh")
    assert "error" not in step
    ev = doc["pod_evidence"]
    assert [(c["label"], c["fetched"]) for c in ev["copies"]] == [
        (probe.POD_LOGS_AFTER_B_LABEL, False),
        (probe.POD_LOGS_LABEL, True),
    ]
    assert ev["read_after_copy"] == probe.POD_LOGS_LABEL
    assert doc["plugin"]["registered_keys"] == 130
    assert [[c["label"] for c in r["copies"]] for r in copies.reads] == [[probe.POD_LOGS_LABEL]]


def test_a_failed_last_copy_keeps_the_reading_after_b(tmp_path: Path) -> None:
    box, copies = copies_box(tmp_path, fail=(probe.POD_LOGS_LABEL,))
    doc = run(tmp_path, box)
    assert doc["exit_reason"] == "end" and len(copies.reads) == 1
    ev = doc["pod_evidence"]
    assert [(c["label"], c["fetched"]) for c in ev["copies"]] == [
        (probe.POD_LOGS_AFTER_B_LABEL, True),
        (probe.POD_LOGS_LABEL, False),
    ]
    assert ev["read_after_copy"] == probe.POD_LOGS_AFTER_B_LABEL
    assert set(ev["read_from"].values()) == {probe.POD_LOGS_AFTER_B_LABEL}
    assert doc["plugin"]["registered_keys"] == 120
    assert "not_copied" in doc["steps"]["pod_logs"]


def test_a_reading_that_raises_after_b_is_recorded_and_the_probe_goes_on(
    tmp_path: Path,
) -> None:
    box, _ = copies_box(tmp_path)
    box.k.runner.scripts["read"] = lambda a, s: ""  # no output
    doc = run(tmp_path, box)
    assert box.calls == ["preflight", *probe.STEPS] and doc["exit_reason"] == "end"
    step = doc["steps"]["pod_logs_after_b"]
    assert step["error"] == "AcceptanceError: m4_probe_read: no output"
    assert "did not complete" in step["not_read"]
    assert doc["pod_evidence"]["read_after_copy"] is None and stopped(box.k)


# -- the command line


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "probe",
        *extra,
        "--domain",
        "example.test",
        "--elastic-ip",
        "44.212.10.20",
        "--release",
        "a" * 40,
        "--acceptance-dir",
        str(tmp_path),
    ]


def test_main_runs_the_probe_with_its_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got: list[argparse.Namespace] = []

    def fake(args: argparse.Namespace) -> int:
        got.append(args)
        return 0

    monkeypatch.setattr(m4, "cmd_probe", fake)
    with pytest.raises(SystemExit) as e:
        m4.main(_args(tmp_path, "--cap-usd", "2.00", "--time-box-min", "60", "--skip-sweep"))
    assert e.value.code == 0
    plan = probe.plan_of(got[0])
    assert plan.cap_micros == usd_micros("2.00") and plan.time_box_s == 3600 and not plan.sweep


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        (["--only", "c10"], "takes no --only"),
        (["--json", "/x/m4-8b.json"], "writes only m4-probe-<UTC>.json"),
        (["--json", "/x/m4-start.json"], "writes only m4-probe-<UTC>.json"),
        (["--manual-timeout-s", "301"], "waits at most 300 s"),
        (["--gateway-url", "http://gateway:8080/v1"], "goes through the site"),
    ],
)
def test_main_refuses_what_a_probe_must_not_do(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    why: str,
) -> None:
    monkeypatch.setattr(m4, "cmd_probe", lambda a: pytest.fail("ran"))
    with pytest.raises(SystemExit) as e:
        m4.main(_args(tmp_path, *extra))
    assert e.value.code == 2 and why in capsys.readouterr().err


def test_the_probes_report_name_is_its_own(tmp_path: Path) -> None:
    ns = argparse.Namespace(json=None, acceptance_dir=str(tmp_path))
    path = probe.report_path(ns, T0)
    assert path.name == "m4-probe-20261207T120000Z.json"
    assert probe.REPORT_NAME.match(path.name)
    assert re.match(r"^m4-probe-", path.name) and not path.name.startswith("m4-8b")
