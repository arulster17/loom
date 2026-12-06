"""C10's gates and verdict (`m4_c10_judge`, docs/phase1-m4-spec.md §4 C10, §9 Q10), as pure
functions of what an attempt measured: (a) the direct path against the Lab with its raw
RTT, (b) the gateway path within 10 ms of the direct path, (c) the old rule kept, (r)
connection reuse per pair; the like-for-like invalid rules; the verdict order and the
strictness it guarantees (a pass needs the old rule's pass; an old miss is never
re-labelled invalid); observations without inferred causes; the gateway log's split.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
from typing import Any

import numpy as np
import pytest
from devstack_m4_c10_kit import PROFILE, REPO, records

from loom_bench.metrics.summary import RunSummary, summarize_run
from loom_devstack import m4_c10_judge as judge
from loom_devstack import m4_items_load as load

LAB = load.lab_figures("8b", [REPO])  # TTFT p95 high 360.854, TPOT high 42.681, tok/s lo 627.6


def summary(
    ttft_s: float, *, tpot_s: float = 0.030, fail: int = 0, tokens: int = 400
) -> RunSummary:
    reqs = [{"request_id": f"r{i}"} for i in range(40)]
    arrivals = [0.25 * i for i in range(40)]
    p = {**PROFILE, "ttft": ttft_s, "tpot": tpot_s, "fail": fail, "tokens": tokens}
    return summarize_run(records(reqs, arrivals, 1.0, p), window_s=9.0, gpus=1)


def rep(
    path: str, n: int, *, new: int | None = 2, requests: int = 36, lag: float | None = 2.0,
    cached: float | None = 0.0, ttft: float | None = None, invalid: list[str] | None = None,
    invalid_new: list[str] | None = None,
) -> dict[str, Any]:  # fmt: skip
    conns: dict[str, Any] = {"requests_in_window": requests}
    if path == "gateway":
        conns.update(upstream_new_in_window=new, client={"new_in_window": 2})
    else:
        conns["new_in_window"] = new
    return {
        "rep": n,
        "path": path,
        "connections": conns,
        "loop_lag_ms": {"p99": lag},
        "cached_prompt_fraction": cached,
        "ttft_p95_ms": ttft,
        "invalid": invalid or [],
        "invalid_new": invalid_new or [],
        "engine": {"ttft": {"p95_ms": 500.0, "mean_ms": 180.0}},
    }


def attempt(
    g_ttft: float, d_ttft: float, *, r_hist: float = 23.5, r_raw: float | None = 21.0,
    reps: list[dict[str, Any]] | None = None, rehearsal: bool = False, lab: Any = LAB,
    g_fail: int = 0, d_tpot: float = 0.030, d_tokens: int = 400,
) -> dict[str, Any]:  # fmt: skip
    a: dict[str, Any] = {
        "reps": reps
        if reps is not None
        else [rep(p, n) for n in range(3) for p in ("direct", "gateway")]
    }
    raw = judge.rtt_raw([] if r_raw is None else [r_raw] * 5, [])
    judge.judge_attempt(
        a,
        [summary(g_ttft / 1000, fail=g_fail)] * 3,
        [summary(d_ttft / 1000, tpot_s=d_tpot, tokens=d_tokens)] * 3,
        rtt_hist_p95_ms=r_hist,
        raw_rtt=raw,
        lab=lab,
        rehearsal=rehearsal,
    )
    return a


# ---------------------------------------------------------------------------- the verdict


def old_verdict(old_invalid: bool, c_miss: bool) -> str:
    return "invalid" if old_invalid else ("miss" if c_miss else "pass")


@pytest.mark.parametrize(
    ("old_invalid", "c_miss", "new_invalid", "later_miss"),
    list(itertools.product([False, True], repeat=4)),
)
def test_the_new_verdict_is_never_looser_than_the_old_rule(
    old_invalid: bool, c_miss: bool, new_invalid: bool, later_miss: bool
) -> None:
    """For every combination: a new pass is an old pass; an old invalid is a new
    invalid; an old miss is a new miss (never a new invalid, which would buy a re-run the
    old rule did not give)."""
    new = judge.verdict(
        old_invalid=old_invalid,
        c_misses=["c"] if c_miss else [],
        new_invalid=["n"] if new_invalid else [],
        later_misses=["l"] if later_miss else [],
    )
    old = old_verdict(old_invalid, c_miss)
    if new == "pass":
        assert old == "pass"
    if old == "invalid":
        assert new == "invalid"
    if old == "miss":
        assert new == "miss"


def test_a_pass_on_both_paths() -> None:
    a = attempt(300.0, 295.0)
    assert a["verdict"] == "pass", a["misses"]
    assert a["misses"] == [] and a["observations"] == []
    assert a["gates"]["b"] == {"value": 300.0, "bound": 305.0, "pass": True, "gated": True}


def test_a_misses_while_b_and_c_pass() -> None:
    """The direct path, without the gateway, 390 ms against the Lab's high + its raw RTT
    (381.854): (a) misses although the gateway path is within (b) and (c)."""
    a = attempt(395.0, 390.0, r_hist=40.0)
    assert a["verdict"] == "miss"
    assert a["gates"]["c"]["ttft_p95_ms"]["pass"] and a["gates"]["b"]["pass"]
    assert a["misses"] == ["(a) direct TTFT p95 390.0 > 381.854"]
    assert any("(a): the direct path, without the gateway, is 8.1 ms" in o
               for o in a["observations"])  # fmt: skip


@pytest.mark.parametrize(("over", "verdict"), [(10.5, "miss"), (9.5, "pass"), (10.0, "pass")])
def test_b_is_the_gateways_ten_ms(over: float, verdict: str) -> None:
    a = attempt(300.0 + over, 300.0)
    assert a["verdict"] == verdict, a["misses"]
    if verdict == "miss":
        assert a["misses"] == [f"(b) gateway TTFT p95 {300.0 + over} > 310.000"]


def test_a_gates_the_direct_paths_tpot_and_tok_s_against_the_lab() -> None:
    """(a) is not TTFT alone: a direct path slower per token than the Lab's high, or with
    less output than the Lab's low, misses although the gateway path passes (c) and (b)."""
    a = attempt(300.0, 295.0, d_tpot=0.050)
    assert a["verdict"] == "miss" and a["gates"]["c"]["tpot_p95_ms"]["pass"]
    assert a["misses"] == ["(a) direct TPOT p95 50.0 > 42.681"]
    # 36 measured requests x 100 tokens in 9 s: 400 tok/s, below the Lab's low (627.6).
    a = attempt(300.0, 295.0, d_tokens=100)
    assert a["verdict"] == "miss" and a["gates"]["c"]["output_tok_s"]["pass"]
    assert a["misses"] == ["(a) direct output tok/s 400.0 < 627.574"]
    assert a["gates"]["a"]["output_tok_s"]["pass"] is False


def test_c_is_kept_when_the_raw_rtt_is_above_the_histograms() -> None:
    """(a) and (b) alone allow G <= Lab high + R_raw + 10 ms, looser than the old rule when
    R_raw > R_hist; keeping (c) makes the new rule never looser than the old one."""
    a = attempt(389.0, 380.0, r_hist=0.0, r_raw=40.0)
    assert a["gates"]["a"]["ttft_p95_ms"]["pass"] and a["gates"]["b"]["pass"]
    assert a["verdict"] == "miss"
    assert a["misses"] == ["TTFT p95 389.0 > 370.854"]


def test_the_raw_rtt_term_is_exact_and_the_smaller_of_its_two_figures() -> None:
    per_req = [20.0 + i * 0.1 for i in range(100)]
    per_conn = [19.0, 20.0, 35.0]
    raw = judge.rtt_raw(per_req, per_conn)
    assert raw["per_request"]["p95"] == pytest.approx(float(np.percentile(per_req, 95)), abs=1e-3)
    assert raw["per_connection"]["p95"] == pytest.approx(33.5)
    assert raw["p95_ms"] == raw["per_request"]["p95"]  # 29.405 < 33.5: the stricter one
    assert judge.rtt_raw([], [])["p95_ms"] is None


def test_no_raw_rtt_adds_nothing_to_a_and_says_so() -> None:
    a = attempt(300.0, 365.0, r_raw=None)
    assert a["gates"]["a"]["ttft_p95_ms"]["bound"] == pytest.approx(360.854)
    assert a["verdict"] == "miss"
    assert "no raw RTT sample" in a["notes"][0]


# ---------------------------------------------------------------------------- (r)


def pair(g_new: int, d_new: int, requests: int = 465) -> tuple[list[str], list[str]]:
    misses, invalid, _ = judge.pair_checks(
        rep("gateway", 0, new=g_new, requests=requests),
        rep("direct", 0, new=d_new, requests=requests),
        rehearsal=False,
    )
    return misses, invalid


def test_reuse_slack_is_five_or_two_percent() -> None:
    assert judge.reuse_slack(36) == 5 and judge.reuse_slack(465) == 10
    assert judge.reuse_slack(300) == 6


def test_a_gateway_that_opens_a_connection_per_request_misses_r() -> None:
    """M4's 8B session: 3,433 connects for 3,438 streams, about 1:1."""
    misses, invalid = pair(460, 12)
    assert misses and misses[0].startswith("connection reuse (rep 0)") and not invalid


@pytest.mark.parametrize(("g_new", "missed"), [(22, False), (23, True)])
def test_r_allows_the_slack_and_not_one_more(g_new: int, missed: bool) -> None:
    misses, _ = pair(g_new, 12)  # slack 10 at 465 requests
    assert bool(misses) is missed


def test_a_direct_path_that_reopens_more_than_the_gateway_is_not_like_for_like() -> None:
    misses, invalid = pair(2, 13)
    assert not misses and any("not like-for-like" in i for i in invalid)
    _, invalid = pair(300, 300, requests=465)  # both 0.65 per request: the direct path too
    assert any("> 0.25 per request" in i for i in invalid)


def test_r_misses_make_the_attempt_miss_and_are_reported() -> None:
    reps = [rep(p, n, new=40 if p == "gateway" else 2) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 295.0, reps=reps)
    assert a["verdict"] == "miss" and a["gates"]["r"]["pass"] is False
    assert sum(m.startswith("connection reuse") for m in a["misses"]) == 3


# ---------------------------------------------------------------------------- invalid rules


def test_an_old_rule_miss_stays_a_miss_when_the_direct_path_is_also_invalid() -> None:
    """(c) misses and the direct generator lagged: the attempt is a miss, so the invalid
    re-run is not spent on it."""
    reps = [rep(p, n, lag=9.0 if p == "direct" else 2.0) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(500.0, 295.0, reps=reps)
    assert a["verdict"] == "miss" and a["invalid_reasons"]
    assert a["misses"][0].startswith("TTFT p95 500.0")


def test_old_invalid_wins_over_a_miss() -> None:
    reps = [rep(p, n, invalid=["client_saturated_count 1 > 0"] if p == "gateway" else None)
            for n in range(3) for p in ("direct", "gateway")]  # fmt: skip
    assert attempt(500.0, 295.0, reps=reps)["verdict"] == "invalid"


@pytest.mark.parametrize(
    ("g_cached", "d_cached", "invalid"),
    [(0.0, 0.03, True), (0.015, 0.0, True), (0.005, 0.0, False), (0.012, 0.008, False)],
)
def test_prefix_cache_hits_must_be_small_and_alike(
    g_cached: float, d_cached: float, invalid: bool
) -> None:
    reps = [rep(p, n, cached=g_cached if p == "gateway" else d_cached) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 295.0, reps=reps)
    assert (a["verdict"] == "invalid") is invalid, a["invalid_reasons"]


@pytest.mark.parametrize(("d_lag", "invalid"), [(3.5, True), (3.0, False), (0.5, False)])
def test_the_direct_generators_loop_may_not_lag_more_than_the_gateway_clients(
    d_lag: float, invalid: bool
) -> None:
    reps = [rep(p, n, lag=d_lag if p == "direct" else 2.0) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    assert (attempt(300.0, 295.0, reps=reps)["verdict"] == "invalid") is invalid


@pytest.mark.parametrize(
    ("path", "field", "reason"),
    [
        ("direct", "new", "no count of the direct path's new connections"),
        ("gateway", "new", "no count of the gateway's upstream new connections"),
        ("direct", "lag", "no loop-lag figure for the direct generator"),
        ("gateway", "lag", "no loop-lag figure for the gateway path's client"),
        ("direct", "cached", "no cached prompt share on the direct path"),
        ("gateway", "cached", "no cached prompt share on the gateway path"),
    ],
)
def test_a_missing_like_for_like_figure_is_invalid_never_a_pass(
    path: str, field: str, reason: str
) -> None:
    """A guard that cannot be checked does not pass: the attempt is new-invalid (after
    (c), so an old-rule miss stays a miss)."""
    reps = [rep(p, n, **({field: None} if p == path else {})) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 295.0, reps=reps)
    assert a["verdict"] == "invalid"
    assert any(reason in r for r in a["invalid_reasons"]), a["invalid_reasons"]
    if field == "new":
        assert a["gates"]["r"]["pass"] is False and not a["misses"]
    assert attempt(500.0, 295.0, reps=reps)["verdict"] == "miss"


def test_the_rehearsal_gates_errors_and_reuse_and_records_b() -> None:
    reps = [rep(p, n, lag=30.0 if p == "direct" else 1.0, cached=0.5) for n in range(1)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None)
    assert a["verdict"] == "pass", a
    assert a["gates"]["b"]["gated"] is False and a["gates"]["b"]["pass"] is False
    reps[1]["connections"]["upstream_new_in_window"] = 30
    assert attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None)["verdict"] == "miss"
    assert attempt(300.0, 100.0, reps=reps[:1], rehearsal=True, lab=None)["verdict"] == "invalid"


def test_the_generator_cpu_rule_needs_three_slices_in_a_row() -> None:
    assert judge.gen_cpu_at_limit([96, 97, 99]) and not judge.gen_cpu_at_limit([96, 50, 97, 99])


# ---------------------------------------------------------------------------- observations


def test_observations_infer_no_cause_from_interpolated_buckets() -> None:
    """The engine's p95 (interpolated in vLLM's 250-500 ms bucket) is above the Lab's high
    in these repetitions: the old driver said "the engine, not the network"; now only
    measured differences are stated."""
    a = attempt(500.0, 480.0)
    text = " ".join(a["observations"])
    assert "the engine, not the network" not in text and "network or the gateway" not in text
    assert "known configuration differences, not measured causes:" in a["observations"]


def test_the_mean_split_is_labelled_as_a_mean() -> None:
    a = attempt(500.0, 480.0)
    a["means"] = {"client": 300.0, "engine": 180.0, "rtt": 30.0, "rest": 90.0}
    obs = judge.observations(a, LAB)
    assert any(o.startswith("means (exact, not a cause)") and "90.0 ms" in o for o in obs)


# ---------------------------------------------------------------------------- the gateway's log


def test_the_log_split_keeps_requests_that_started_in_the_window() -> None:
    t0 = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.UTC)
    window = (t0, t0 + dt.timedelta(seconds=10))

    def line(at_s: float, latency: float, **over: Any) -> str:
        doc = {
            "ts": (t0 + dt.timedelta(seconds=at_s)).isoformat(timespec="milliseconds"),
            "msg": "request", "model": "qwen3-8b", "stream": True, "latency_ms": latency,
            "ttft_ms": 100.0, "upstream_headers_ms": 30.0, "org_id": "org-x",
        }  # fmt: skip
        doc.update(over)
        return json.dumps(doc)

    lines = [
        line(5.0, 1000.0),  # started at 4 s: in
        line(10.5, 1000.0),  # started at 9.5 s: in
        line(10.5, 100.0),  # started at 10.4 s: out
        line(0.5, 1000.0),  # started before the window: out
        line(5.0, 1000.0, model="other"),
        line(5.0, 1000.0, stream=False),
        line(5.0, 1000.0, msg="upstream attempt failed"),
        "not json",
    ]
    out = judge.gateway_log_split(lines, model="qwen3-8b", stream=True, window=window)
    assert out["requests"] == 2
    assert out["ttft_ms"]["n"] == 2 and out["upstream_headers_ms"]["p95"] == 30.0
    assert out["upstream_first_byte_ms"] == "not available"
    assert out["upstream_new_connection"] == 0
    assert "org-x" not in json.dumps(out)
