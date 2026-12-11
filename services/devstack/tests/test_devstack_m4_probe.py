"""`loom-m4-acceptance probe` (m4_probe) on fakes: its money (the owner's $2.50 cap, never
above M4's open cap, M4's own rule unchanged), its refusals before any pod, the sampler
comparison's order and pairs, the report's shape (diagnostic only, numbers, no verdict
word), and the stop on every exit path with a fake manager. The clock moves only when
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


def test_the_default_plan_fits_its_time_box_and_the_owners_cap() -> None:
    plan = probe.ProbePlan()
    assert plan.planned_s <= plan.time_box_s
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
    assert record["probe_cap_usd"] == "2.5000" and record["m4_cap_usd"] == "35"
    assert record["m4_open_cap_usd"] == "32.5000"  # $35 less two FP8 smoke caps held out


def test_no_m4_start_refuses() -> None:
    assert any("no M4 start" in p for p in _money(probe.ProbePlan(), start=M4Start()))


def test_a_cap_above_m4s_open_cap_refuses(tmp_path: Path) -> None:
    _, k = probe_ctx(tmp_path)
    # $31.50 spent since M4's start: the open cap is $35 - 31.50 - 2.50 held = $1.00.
    k.platform.add_row(
        "old",
        state="terminated",
        created_at=STARTED,
        terminated_at=STARTED + dt.timedelta(hours=1),
        price=31_500_000,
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
    doc = {"rep": 2, "seed": 7, "path": "direct", "invalid": [], "invalid_new": []}
    raw = {"per_request": [20.0, 30.0], "per_connection": [20.0]}
    rec = probe.ab_rep_record(1, "off", ok, ok, object(), doc, raw, None)
    assert rec["counted"] and rec["rtt"]["n"] == 2
    rec = probe.ab_rep_record(1, "off", {"confirmed": False}, ok, object(), doc, raw, None)
    assert not rec["counted"] and rec["not_counted_because"] == [
        "the sampler was not confirmed off before it"
    ]
    rec = probe.ab_rep_record(1, "on", ok, ok, None, {**doc, "invalid": ["send lag"]}, raw, None)
    assert rec["not_counted_because"] == [
        "the repetition has no summary",
        "measurement problems",
    ]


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


class AB:
    """`step_sampler_ab` on fakes: the switch and `run_direct` record their calls in one
    list; `direct_rep` is the real one (so `cache_salt` and the engine pages are its own),
    its result then replaced by a clean repetition. `bad_check` is the repetition whose
    check after it is not confirmed; `stop_at` the one whose run raises a stop."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        bad_check: int | None = None,
        stop_at: int | None = None,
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
        real_direct = load.direct_rep

        def direct(ctx: SessionCtx, rp: Any, rep: Any, gpus: int) -> Any:
            real_direct(ctx, rp, rep, gpus)
            doc = {"rep": rp.rep, "seed": rp.seed, "path": "direct", "invalid": []}
            return object(), {**doc, "invalid_new": []}, {"per_request": [20.0]}

        monkeypatch.setattr(probe, "sampler_switch", self.switch)
        monkeypatch.setattr(load, "run_direct", self.run_direct)
        monkeypatch.setattr(load, "direct_rep", direct)

    def reps_run(self) -> int:
        return sum(1 for c in self.calls if c[0] == "rep")

    def switch(self, ctx: SessionCtx, row: Any, want: str, mode: str) -> dict[str, Any]:
        self.calls.append((mode, want))
        ok = not (mode == "check" and self.reps_run() - 1 == self.bad_check)
        return {"confirmed": ok, "state": want, "want": want, "mode": mode}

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
    want: list[tuple[str, Any]] = []
    for i, arm in enumerate(probe.SAMPLER_ORDER):
        want += [("set", arm), ("rep", i), ("check", arm)]
    assert ab.calls == [*want, ("set", "on")]  # resumed at the end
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
    assert '"$py" -I - off set 15 /var/log/loom' in script
    with pytest.raises(ValueError):
        probe.sampler_script("maybe", "set")


# -- the report: diagnostic only, no verdict word


def test_neutral_rewrites_every_verdict_word_in_keys_and_values() -> None:
    doc = {
        "FAIL": "PASS",
        "notes": ["C10 failed", "it passed", "a verdict", "bootstrap_failed", "Failures: 2"],
        "kept": ["bypass", "password", "compass", "failover?"],
    }
    out, n = probe.neutral(doc)
    text = json.dumps(out)
    assert not probe.VERDICT_WORDS.search(text)
    assert out["notes"] == ["C10 error", "it ok", "a outcome", "bootstrap_error", "error: 2"]
    assert out["kept"][:3] == ["bypass", "password", "compass"]
    assert n == 7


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
    assert doc["exit_reason"] == probe.neutral(reason)[0]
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
        raise AcceptanceError("C10 FAIL: the client failed, PASSED nothing (verdict)")

    box.act["sweep"] = bad
    doc = run(tmp_path, box)
    raw = (tmp_path / "acceptance" / "m4-probe-20261211T000000Z.json").read_text()
    assert next(iter(doc)) == "diagnostic_only"
    assert doc["diagnostic_only"].startswith("Diagnostic only.")
    assert doc["driver"] == "loom-m4-acceptance probe" and doc["format"] == "loom-m4-probe/1"
    assert not probe.VERDICT_WORDS.search(raw)
    assert "error" in doc["steps"]["sweep"] and doc["words_rewritten"] >= 4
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
        ("sampler_ab", "bootstrap_failed", "bootstrap_error"),  # as `neutral` writes it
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
    # ($1.16 x (3160 + 1200) s = $1.40) does not.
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
