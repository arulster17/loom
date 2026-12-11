"""C10's gates and verdict (`m4_c10_judge`, docs/phase1-m4-spec.md §4 C10, §9 Q10), as pure
functions of what an attempt measured: (a) the direct path against the Lab with its raw
RTT, (b) the gateway path within 10 ms of the direct path, (c) the old rule kept, (r)
connection reuse per pair; the like-for-like invalid rules; the verdict order and the
strictness it guarantees (a pass needs the old rule's pass; an old miss is never
re-labelled invalid); observations without inferred causes; the gateway log's split.
"""

from __future__ import annotations

import datetime as dt
import functools
import itertools
import json
from typing import Any

import devstack_m4_c10_old_rule as old_rule
import numpy as np
import pytest
from devstack_m4_c10_kit import PROFILE, REPO, records, run_c10, setup

from loom_bench.metrics.summary import RunSummary, summarize_run
from loom_devstack import m4_c10_direct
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
    invalid_new: list[str] | None = None, product: list[str] | None = None,
    oop: float | None = None, oop_missing: int = 0,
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
        "product": product or [],
        "engine": {"ttft": {"p95_ms": 500.0, "mean_ms": 180.0}},
        "out_of_pod": oop_record(path, oop, oop_missing),
    }


# Rule c2's per-repetition record by default: the gateway path's time outside the pod
# round trip 5 ms at p95, the direct path's 3 ms (c2 passes: 5 <= 3 + 10).
OOP = {"gateway": 5.0, "direct": 3.0}


def oop_record(path: str, p95: float | None = None, missing: int = 0) -> dict[str, Any]:
    v = OOP[path] if p95 is None else p95
    rec: dict[str, Any] = {
        "path": path, "population": 36, "joined": 36 - missing, "missing": missing,
        "ms": {"n": 36 - missing, "p50": v / 2, "p95": v, "p99": v, "mean": v / 2},
    }  # fmt: skip
    if missing:
        rec["not_measured"] = f"{missing} of 36 measured requests have no value"
    return rec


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


# Raw facts of an attempt, mapped onto the frozen old rule's inputs and the current
# rule's (see `devstack_m4_c10_old_rule`'s docstring for the old classification).
FACTS = (
    "client_saturated",  # the gateway path's client fell behind: old invalid, new invalid
    "gateway_cpu",  # the gateway at its CPU limit: old invalid, new product (a miss)
    "acceptance_cpu",  # the acceptance container at its CPU limit: invalid in both
    "stats_missing",  # a docker-stats sample missing: old a note, new invalid
    "tls_reload",  # the gateway reloaded its client certificate: old new-invalid, new product
    "pod_changed",  # the ready pod changed: old attempt-invalid, new product
    "direct_lag",  # the direct generator's loop lagged: like-for-like, both read it raw
    "direct_failed",  # the direct path failed: invalid in both
)
# The gateway path's TTFT p95 and the direct path's: a pass; a gateway inside the old
# interpolated RTT term only (old pass, current (c) miss); a miss.
TTFT_G = (300.0, 385.0, 500.0)
TTFT_D = {300.0: 295.0, 385.0: 380.0, 500.0: 295.0}
R_NEW = (2, 40)  # the gateway's new upstream connections: (r) pass, (r) miss


def facts_attempt(
    facts: dict[str, bool], g_ttft: float, r_new: int, *, current: bool
) -> dict[str, Any]:
    """One attempt with `facts`, judged by the current rule (`current`) or the frozen old
    one, on the same summaries and connection counts."""
    reps = []
    for n in range(3):
        g_invalid: list[str] = []
        g_product: list[str] = []
        g_new_inv: list[str] = []
        if facts["client_saturated"]:
            g_invalid.append("client_saturated_count 1 > 0")
        if facts["gateway_cpu"]:
            (g_product if current else g_invalid).append("gateway CPU-bound")
        if facts["acceptance_cpu"]:
            g_invalid.append("the acceptance container sat at its CPU limit")
        if facts["stats_missing"] and current:
            g_invalid.append("missing stats sample")
        if facts["tls_reload"]:
            (g_product if current else g_new_inv).append("client certificate changed")
        d_new_inv = ["the direct path failed"] if facts["direct_failed"] else []
        reps.append(rep("gateway", n, new=r_new, invalid=g_invalid, invalid_new=g_new_inv,
                        product=g_product))  # fmt: skip
        reps.append(rep("direct", n, lag=9.0 if facts["direct_lag"] else 2.0,
                        invalid_new=d_new_inv))  # fmt: skip
    a: dict[str, Any] = {"reps": reps}
    if facts["pod_changed"]:
        a["product_events" if current else "invalid_attempt"] = ["the ready pod changed"]
    # (c)'s RTT term: the old rule's interpolated 23.5 ms; the current one's at most it
    # (here the bucket's lower edge, 10 ms).
    g_sum = [SUMMARY_CACHE[g_ttft]] * 3
    d_sum = [] if facts["direct_failed"] else [SUMMARY_CACHE[TTFT_D[g_ttft]]] * 3
    raw = judge.rtt_raw([21.0] * 5, [])
    if current:
        judge.judge_attempt(a, g_sum, d_sum, rtt_hist_p95_ms=10.0, raw_rtt=raw, lab=LAB,
                            rehearsal=False)  # fmt: skip
    else:
        old_rule.judge_attempt(a, g_sum, d_sum, rtt_hist_p95_ms=23.5, raw_rtt=raw, lab=LAB,
                               rehearsal=False)  # fmt: skip
    return a


SUMMARY_CACHE: dict[float, RunSummary] = {}


def all_cases() -> list[tuple[dict[str, bool], float, int]]:
    for t in (*TTFT_G, *TTFT_D.values()):
        SUMMARY_CACHE.setdefault(t, summary(t / 1000))
    return [
        (dict(zip(FACTS, flags, strict=True)), g, r)
        for flags in itertools.product([False, True], repeat=len(FACTS))
        for g in TTFT_G
        for r in R_NEW
    ]


@functools.cache
def case_verdicts() -> tuple[tuple[dict[str, bool], float, int, str, str], ...]:
    """Every case with its (old, current) verdicts, judged once per session."""
    return tuple(
        (
            facts,
            g,
            r,
            facts_attempt(facts, g, r, current=False)["verdict"],
            facts_attempt(facts, g, r, current=True)["verdict"],
        )
        for facts, g, r in all_cases()
    )


def test_the_new_verdict_is_never_looser_than_the_old_rule() -> None:
    """Every combination of raw facts (2^8 x 3 TTFTs x 2 reuse counts), judged by the
    frozen old rule and the current one on the same data: a current pass is an old pass;
    an old invalid is never a current pass; an old miss is a current miss unless an input
    the user listed as invalid (the test client fell behind, `acceptance` at its CPU
    limit, a missing stats sample) or the direct path's failure makes it unknown (the old
    rule re-ran a miss too, so no re-run is gained: the loop test below)."""
    pairs = set()
    for facts, g, r, old, new in case_verdicts():
        pairs.add((old, new))
        if new == "pass":
            assert old == "pass", (facts, g, r)
        if old == "invalid":
            assert new != "pass", (facts, g, r)
        if old == "miss" and new != "miss":
            assert new == "invalid", (facts, g, r)
            listed = ("client_saturated", "acceptance_cpu", "stats_missing", "direct_failed")
            assert any(facts[x] for x in listed), (facts, g, r)
    # Every kind of disagreement the change makes is one the old rule was looser on.
    assert ("pass", "miss") in pairs and ("invalid", "miss") in pairs
    assert ("pass", "invalid") in pairs  # a missing stats sample, no longer a pass


@pytest.mark.parametrize("length", [1, 2, 3])
def test_c10_s_loop_is_never_looser_than_the_old_loop(length: int) -> None:
    """Over every sequence of attempts whose (old, current) verdicts occur above, the
    current loop (one re-run, only after an invalid attempt; a miss is a fail) passes only
    where the old loop (one invalid and one miss re-run, the last valid attempt decides)
    passed on the same attempts."""
    outcomes = sorted({(old, new) for *_, old, new in case_verdicts()})
    for seq in itertools.product(outcomes, repeat=length):
        old_out, _ = old_rule.old_c10_loop([o for o, _ in seq])
        new_out, used = new_c10_loop([n for _, n in seq])
        if new_out == "pass":
            assert old_out == "pass", seq
        assert used <= 1 + load.INVALID_RERUNS


def new_c10_loop(verdicts: list[str]) -> tuple[str, int]:
    """`m4_items_load.c10`'s loop over a sequence of attempt verdicts: the product's own
    re-run rule (`c10_outcome`), asked after each attempt as `c10` asks it."""
    used: list[str] = []
    for v in verdicts:
        used.append(v)
        outcome = load.c10_outcome(used)
        if outcome is not None:
            return outcome, len(used)
    return "another attempt", len(used)  # the sequence ended where c10 would run one more


def test_old_and_current_differ_where_the_user_asked() -> None:
    """The four 2026-12-05 decisions, each on the same data."""
    base = dict.fromkeys(FACTS, False)
    all_cases()
    # A CPU-bound gateway: old invalid (re-run), now a miss.
    cpu = {**base, "gateway_cpu": True}
    assert facts_attempt(cpu, 300.0, 2, current=False)["verdict"] == "invalid"
    assert facts_attempt(cpu, 300.0, 2, current=True)["verdict"] == "miss"
    # A missing stats sample: old pass, now invalid.
    miss_stats = {**base, "stats_missing": True}
    assert facts_attempt(miss_stats, 300.0, 2, current=False)["verdict"] == "pass"
    assert facts_attempt(miss_stats, 300.0, 2, current=True)["verdict"] == "invalid"
    # A miss is never re-run: miss then pass was an old PASS, is a FAIL now.
    assert old_rule.old_c10_loop(["miss", "pass"]) == ("pass", 2)
    assert new_c10_loop(["miss", "pass"]) == ("miss", 1)


def test_an_r_miss_stands_with_a_missing_stats_sample() -> None:
    """Per rule (§9 Q11): a missing docker-stats sample is not an input of (r), so an (r)
    miss stays a miss instead of buying a re-run."""
    reps = [rep(p, n, new=40 if p == "gateway" else 2,
                invalid=["missing stats sample: 1 of 2 planned samples"] if p == "gateway"
                else None) for n in range(3) for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 295.0, reps=reps)
    assert a["verdict"] == "miss" and a["rules"]["r"] == "miss"


def test_a_b_miss_stands_when_the_gateway_had_more_cache_hits() -> None:
    """More cache hits on the gateway path only make (b) easier: a (b) miss then stands."""
    reps = [rep(p, n, cached=0.03 if p == "gateway" else 0.0) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(320.0, 295.0, reps=reps)
    assert a["verdict"] == "miss" and a["rules"]["b"] == "miss"
    # A pass with the same cache gap is not like-for-like: invalid.
    assert attempt(300.0, 295.0, reps=reps)["verdict"] == "invalid"


def test_the_gateway_s_5xx_are_a_miss_whatever_the_client() -> None:
    reps = [rep(p, n, invalid=["client_saturated_count 3 > 0"] if p == "gateway" else None)
            for n in range(3) for p in ("direct", "gateway")]  # fmt: skip
    for r in reps:
        if r["path"] == "gateway":
            r["counts"] = {"ok": 90, "error": 10, "timeout": 0}
            r["failed_by_status"] = {"error 502": 10}
    a = attempt(300.0, 295.0, reps=reps)
    assert a["verdict"] == "miss" and any("gateway 5xx rate" in p for p in a["product"])


def test_c_rtt_term_is_never_inside_a_bucket() -> None:
    """(c)'s RTT term (audit 2.7): the histogram interpolates 39.1 ms inside its (30, 40]
    ms bucket; the gateway log's raw p95 is 31 ms; the term is 31 ms. Without a complete
    log, the bucket's lower edge, 30 ms. Never above the interpolated value."""
    h = load.Hist({0.01: 0.0, 0.03: 5.0, 0.04: 100.0, float("inf"): 100.0}, 100.0, 3.5)
    assert h.quantile(0.95) == pytest.approx(0.03947, abs=1e-4)
    assert h.lower_edge(0.95) == pytest.approx(0.03)
    raw = [[29.0] * 50 + [31.0] * 50]
    term, rec = load.c_rtt_term(h, raw)
    assert term == pytest.approx(31.0) and rec["c_term_source"] == "gateway log raw p95"
    term, rec = load.c_rtt_term(h, [None])
    assert term == pytest.approx(30.0) and rec["c_term_source"] == "histogram bucket lower edge"
    term, rec = load.c_rtt_term(h, [[45.0] * 10])  # raw above: the interpolated stays
    assert term == pytest.approx(39.474, abs=1e-3)
    assert load.c_rtt_term(load.Hist(), [])[0] == 0.0
    # A gateway TTFT between the two bounds: the old rule passed it, (c) misses now.
    a = attempt(405.0, 400.0, r_hist=39.474)
    b = attempt(405.0, 400.0, r_hist=31.0)
    assert a["rules"]["c"] == "pass" and b["rules"]["c"] == "miss"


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
    pc = judge.pair_checks(
        rep("gateway", 0, new=g_new, requests=requests),
        rep("direct", 0, new=d_new, requests=requests),
        rehearsal=False,
    )
    return pc["r_miss"], pc["r_invalid"] + pc["r_easier"]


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
    re-run is not spent on it. The lag only makes (b) easier, so (b)'s miss stands too."""
    reps = [rep(p, n, lag=9.0 if p == "direct" else 2.0) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(500.0, 295.0, reps=reps)
    # c2 shares (b)'s inputs: it passed, on an input that only makes it easier: invalid.
    assert a["verdict"] == "miss" and a["rules"] == {"c": "miss", "r": "pass", "a": "pass",
                                                     "b": "miss", "c2": "invalid"}  # fmt: skip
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
    # A gateway repetition that did not run is the gateway's (a miss); a direct one that
    # did not run is the test instrument's (invalid).
    only_direct = attempt(300.0, 100.0, reps=reps[:1], rehearsal=True, lab=None)
    assert only_direct["verdict"] == "miss" and only_direct["product"]
    only_gateway = attempt(300.0, 100.0, reps=reps[1:], rehearsal=True, lab=None)
    assert only_gateway["verdict"] == "invalid"


def test_the_rehearsal_records_what_the_paid_b_guards_would_say_and_never_applies_them() -> None:
    """(b)'s like-for-like guards (loop-lag asymmetry, prefix-cache shares): in the
    rehearsal they are evaluated for the record only (the pair's `b_guards`), with the
    same reasons the paid C10 would give, and never enter the verdict; the paid C10's
    lists and pair records are as before (no `b_guards`)."""
    g = rep("gateway", 0, lag=1.0, cached=0.5)
    d = rep("direct", 0, lag=30.0, cached=None)
    paid = judge.pair_checks(g, d, rehearsal=False)
    reh = judge.pair_checks(g, d, rehearsal=True)
    assert "b_guards" not in paid["record"]
    guards = reh["record"]["b_guards"]
    assert guards == {
        "applied": False,
        "b_easier": paid["b_easier"],
        "b_invalid": paid["b_invalid"],
    }
    assert any("loop lag p99 30.0 ms" in x for x in guards["b_easier"])
    assert any("gateway prefix-cache hits 0.5000" in x for x in guards["b_easier"])
    assert any("no cached prompt share on the direct path" in x for x in guards["b_invalid"])
    assert reh["b_easier"] == reh["b_invalid"] == []
    # The same inputs: the paid attempt is invalid on them, the rehearsal's passes.
    reps = [g, d]
    assert attempt(300.0, 295.0, reps=reps)["verdict"] == "invalid"
    a = attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None)
    assert a["verdict"] == "pass" and a["pairs"][0]["b_guards"]["b_easier"]
    # Clean inputs: empty lists in the rehearsal's record.
    clean = judge.pair_checks(rep("gateway", 0), rep("direct", 0), rehearsal=True)
    assert clean["record"]["b_guards"] == {"applied": False, "b_easier": [], "b_invalid": []}


def test_rehearsal_labels_never_say_pass_for_a_check_not_made() -> None:
    """The rehearsal has no Lab: (a) and (c) check only their error rates, and (b) is
    recorded, not gated. Their labels never say "pass"; (r), which the rehearsal gates,
    keeps "pass"; the verdict and every other field are as before (the user, 2026-12-08,
    "C10 rehearsal labels")."""
    reps = [rep(p, n) for n in range(1) for p in ("direct", "gateway")]
    a = attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None)  # (b) far over its bound
    assert a["verdict"] == "pass" and a["misses"] == [] and a["invalid_reasons"] == []
    assert a["rules"] == {
        "c": judge.LAB_NOT_COMPARED,
        "r": "pass",
        "a": judge.LAB_NOT_COMPARED,
        "b": judge.NOT_GATED,
        "c2": judge.NOT_GATED,
    }
    for key in ("a", "b", "c", "c2"):
        assert "pass" not in a["rules"][key]
    assert a["gates"]["b"] == {"value": 300.0, "bound": 110.0, "pass": False, "gated": False}
    assert "a" not in a["gates"] and "c" not in a["gates"]


def test_rehearsal_labels_keep_a_gated_miss_and_an_invalid() -> None:
    """A rehearsal miss on a check it does gate still misses, under its own label."""
    reps = [rep(p, n, new=30 if p == "gateway" else 2) for n in range(1)
            for p in ("direct", "gateway")]  # fmt: skip
    a = attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None)
    assert a["verdict"] == "miss" and a["rules"]["r"] == "miss"
    errors = attempt(300.0, 100.0, reps=[rep(p, 0) for p in ("direct", "gateway")],
                     rehearsal=True, lab=None, g_fail=10)  # fmt: skip
    assert errors["verdict"] == "miss" and errors["rules"]["c"] == "miss"
    assert any("error rate" in m for m in errors["misses"])
    # A direct path that did not run: (a) and (b) invalid, labelled so, the attempt invalid.
    only_gateway = attempt(300.0, 100.0, reps=[rep("gateway", 0)], rehearsal=True, lab=None)
    assert only_gateway["verdict"] == "invalid"
    assert only_gateway["rules"]["a"] == only_gateway["rules"]["b"] == "invalid"


def test_rehearsal_b_label_says_not_recorded_when_a_path_has_no_ttft() -> None:
    """Every gateway request failed: no gateway TTFT, so nothing is recorded for (b) and
    its label says so (never "pass", never "recorded"); (c) still misses on errors."""
    reps = [rep(p, 0) for p in ("direct", "gateway")]
    a = attempt(300.0, 100.0, reps=reps, rehearsal=True, lab=None, g_fail=40)
    assert "b" not in a["gates"]
    assert a["rules"]["b"] == judge.B_NOT_RECORDED
    assert a["rules"]["c"] == "miss" and a["verdict"] == "miss"
    assert a["rules"]["a"] == judge.LAB_NOT_COMPARED and a["rules"]["r"] == "pass"


@pytest.mark.parametrize(
    ("g_ttft", "d_ttft", "expected"),
    [
        (300.0, 295.0, {"c": "pass", "r": "pass", "a": "pass", "b": "pass", "c2": "pass"}),
        (320.0, 295.0, {"c": "pass", "r": "pass", "a": "pass", "b": "miss", "c2": "pass"}),
        (500.0, 295.0, {"c": "miss", "r": "pass", "a": "pass", "b": "miss", "c2": "pass"}),
        (500.0, 495.0, {"c": "miss", "r": "pass", "a": "miss", "b": "pass", "c2": "pass"}),
    ],
)
def test_paid_session_labels_are_unchanged(
    g_ttft: float, d_ttft: float, expected: dict[str, str]
) -> None:
    """A paid session (the Lab set, not a rehearsal) keeps the plain labels."""
    a = attempt(g_ttft, d_ttft)
    assert a["rules"] == expected
    assert a["verdict"] == ("pass" if set(expected.values()) == {"pass"} else "miss")
    assert a["gates"]["b"]["gated"] is True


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


@pytest.mark.parametrize(
    ("verdicts", "outcome"),
    [
        ([], None),
        (["pass"], "pass"),
        (["miss"], "miss"),  # never re-run
        (["invalid"], None),  # the one re-run
        (["invalid", "pass"], "pass"),
        (["invalid", "miss"], "miss"),
        (["invalid", "invalid"], "not measured"),
    ],
)
def test_c10_outcome_re_runs_only_an_invalid_attempt_once(
    verdicts: list[str], outcome: str | None
) -> None:
    """§9 Q11, "A miss is a fail": the rule `c10` runs, never best of two."""
    assert load.c10_outcome(verdicts) == outcome


def _b_miss_with_direct(invalid_new: list[str]) -> dict[str, Any]:
    """A (b) miss (the gateway 320 ms, the direct path 295 ms, (c) and (a) pass) with
    `invalid_new` on every direct repetition."""
    reps = [rep(p, n, invalid_new=invalid_new if p == "direct" else None) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    return attempt(320.0, 295.0, reps=reps)


def test_a_b_miss_stands_when_the_direct_generator_sat_at_its_cpu_limit() -> None:
    """A generator at its CPU limit stamps late first bytes: D slower, (b) easier."""
    a = _b_miss_with_direct([judge.GEN_CPU_LIMIT_REASON])
    assert a["rules"]["b"] == "miss" and a["verdict"] == "miss"


@pytest.mark.parametrize(
    "why",
    [
        "client_saturated_count 4 > 0",
        "send lag p99 80.0 ms > 50 ms",
        "the direct script printed no send_lag_p99_ms: not measured",
        "the direct path failed: Timeout",
    ],
)
def test_a_b_miss_on_a_direct_client_problem_is_invalid(why: str) -> None:
    """The direct client fell behind, or D came from fewer or unmeasured requests: D can
    move either way, so (b)'s verdict is unknown (§9 Q11: the test client, a re-run)."""
    a = _b_miss_with_direct([why])
    assert a["rules"]["b"] == "invalid" and a["verdict"] == "invalid"
    # Not a pass either: the same with (b) inside its 10 ms is still invalid.
    reps = [rep(p, n, invalid_new=[why] if p == "direct" else None) for n in range(3)
            for p in ("direct", "gateway")]  # fmt: skip
    assert attempt(300.0, 295.0, reps=reps)["verdict"] == "invalid"


# ---------------------------------------------------------------------------- rule c2


def _c2_reps(g: list[float], d: list[float], **kw: Any) -> list[dict[str, Any]]:
    return [
        rep(p, n, oop=(g if p == "gateway" else d)[n], **kw)
        for n in range(len(g))
        for p in ("direct", "gateway")
    ]


def test_c2_misses_when_the_gateway_adds_over_ten_ms_outside_the_pod() -> None:
    """The user's decision D3 (2026-12-09), c2: next to (b), the gateway path's time
    outside the pod round trip at p95 within 10 ms of the direct path's. (b) passes here
    (300 against 295 ms), c2 misses (14 against 3 + 10 ms): C10 misses."""
    a = attempt(300.0, 295.0, reps=_c2_reps([14.0] * 3, [3.0] * 3))
    assert a["rules"]["b"] == "pass" and a["rules"]["c2"] == "miss"
    assert a["verdict"] == "miss"
    assert any(m.startswith("c2 gateway out-of-pod p95 14.0 > 13.000") for m in a["misses"])
    assert a["gates"]["c2"] == {
        "value": 14.0, "bound": 13.0, "pass": False, "direct": 3.0, "gated": True,
    }  # fmt: skip
    assert any("(c2): the gateway path's time outside the pod" in o for o in a["observations"])
    # On its bound it passes; (b) and every other rule unchanged.
    ok = attempt(300.0, 295.0, reps=_c2_reps([13.0] * 3, [3.0] * 3))
    assert ok["verdict"] == "pass" and ok["rules"]["c2"] == "pass"


def test_c2_combines_the_repetitions_as_b_does() -> None:
    """Each repetition's exact p95, combined over the 3 repetitions by the bench's
    geometric mean (`log_mean_ci`), as (b) combines TTFT p95s: one bad repetition
    (25 ms) with two good ones (8 ms) is 11.70 ms, under 3 + 10."""
    a = attempt(300.0, 295.0, reps=_c2_reps([25.0, 8.0, 8.0], [3.0] * 3))
    assert a["gates"]["c2"]["value"] == pytest.approx((25 * 8 * 8) ** (1 / 3), abs=1e-3)
    assert a["rules"]["c2"] == "pass"
    b = attempt(300.0, 295.0, reps=_c2_reps([40.0, 8.0, 8.0], [3.0] * 3))
    assert b["rules"]["c2"] == "miss" and b["verdict"] == "miss"


@pytest.mark.parametrize("path", ["gateway", "direct"])
def test_c2_without_its_per_request_data_is_not_run_never_a_pass(path: str) -> None:
    """One measured request without its value on either path (not in the gateway's log,
    no first byte): c2 not run, the attempt not run (never a pass, never re-run), C10 NOT
    RUN; the label never says pass."""
    reps = [
        rep(p, n, oop_missing=1 if (p == path and n == 1) else 0)
        for n in range(3)
        for p in ("direct", "gateway")
    ]
    a = attempt(300.0, 295.0, reps=reps)
    assert a["verdict"] == judge.NOT_RUN and a["rules"]["c2"] == judge.C2_NOT_RUN
    assert "pass" not in a["rules"]["c2"].split(":")[0]
    assert a["gates"]["c2"]["value"] is None and a["gates"]["c2"]["pass"] is False
    assert any(f"rep 1 ({path})" in w for w in a["gates"]["c2"]["not_run"])
    assert load.c10_outcome([a["verdict"]]) == judge.NOT_RUN  # no re-run
    # A miss elsewhere still fails C10; an invalid input still re-runs it, as before.
    missed = attempt(320.0, 295.0, reps=reps)
    assert missed["verdict"] == "miss" and missed["rules"]["b"] == "miss"
    lagging = [dict(r, invalid=["client_saturated_count 1 > 0"]) if r["path"] == "gateway"
               else r for r in reps]  # fmt: skip
    assert attempt(300.0, 295.0, reps=lagging)["verdict"] == "invalid"
    # No record at all (a release whose client prints no rows): not run too.
    bare = [{k: v for k, v in r.items() if k != "out_of_pod"} for r in _c2_reps([5.0], [3.0])]
    assert attempt(300.0, 295.0, reps=bare)["verdict"] == judge.NOT_RUN


def test_c2_in_the_rehearsal_is_recorded_not_gated_but_its_data_must_be_complete() -> None:
    reps = _c2_reps([50.0], [3.0])
    a = attempt(300.0, 295.0, reps=reps, rehearsal=True, lab=None)
    assert a["verdict"] == "pass" and a["rules"]["c2"] == judge.NOT_GATED
    assert a["gates"]["c2"]["gated"] is False and a["gates"]["c2"]["pass"] is False
    gone = [rep(p, 0, oop_missing=2 if p == "gateway" else 0) for p in ("direct", "gateway")]
    b = attempt(300.0, 295.0, reps=gone, rehearsal=True, lab=None)
    assert b["verdict"] == judge.NOT_RUN and b["rules"]["c2"] == judge.C2_NOT_RUN


def test_c2_only_adds_a_miss_or_a_not_run_never_an_invalid() -> None:
    """Over every combination of raw facts (as the old-rule test above): with c2 passing
    the verdict is the one without c2; with c2 missing it is never a pass and is invalid
    only where it already was; without c2's data a pass becomes not run and nothing else
    changes. So D3 adds no invalid trigger and loosens nothing."""
    for facts, g, r, _, with_pass in case_verdicts():
        missed = c2_facts_attempt(facts, g, r, oop_g=50.0)["verdict"]
        assert missed != "pass", (facts, g, r)
        if missed == "invalid":
            assert with_pass == "invalid", (facts, g, r)
        else:
            assert missed == "miss", (facts, g, r)
        unmeasured = c2_facts_attempt(facts, g, r, oop_missing=1)["verdict"]
        assert unmeasured == (judge.NOT_RUN if with_pass == "pass" else with_pass), (facts, g, r)


def c2_facts_attempt(
    facts: dict[str, bool], g: float, r: int, *, oop_g: float | None = None, oop_missing: int = 0
) -> dict[str, Any]:
    a = facts_attempt(facts, g, r, current=True)
    reps = []
    for x in a["reps"]:
        y = {k: v for k, v in x.items() if k in REP_INPUTS}
        if x["path"] == "gateway":
            y["out_of_pod"] = oop_record("gateway", oop_g, oop_missing)
        reps.append(y)
    b: dict[str, Any] = {"reps": reps}
    if "product_events" in a:
        b["product_events"] = a["product_events"]
    g_sum = [SUMMARY_CACHE[g]] * 3
    d_sum = [] if facts["direct_failed"] else [SUMMARY_CACHE[TTFT_D[g]]] * 3
    raw = judge.rtt_raw([21.0] * 5, [])
    judge.judge_attempt(b, g_sum, d_sum, rtt_hist_p95_ms=10.0, raw_rtt=raw, lab=LAB,
                        rehearsal=False)  # fmt: skip
    return b


REP_INPUTS = frozenset(rep("gateway", 0)) | frozenset(rep("direct", 0))


# -- its per-request values


def _table(rows: list[dict[str, Any]]) -> dict[str, Any]:
    base = dict.fromkeys(m4_c10_direct.REQUEST_FIELDS)
    base.update(status="ok", http_status=200, warmup=False)
    full = [{**base, **r} for r in rows]
    fields = list(m4_c10_direct.REQUEST_FIELDS)
    return {"fields": fields, "rows": [[r[f] for f in fields] for r in full]}


def test_out_of_pod_is_the_client_ttft_less_the_pods_first_byte() -> None:
    """Per measured request: client TTFT (first token - send) minus the pod round trip's
    first byte from the wire; warm-up, failed and token-less requests are not in it."""
    rows = [
        {"sent_ms": 100.0, "wire_ms": 101.0, "first_byte_ms": 401.0, "first_token_ms": 406.0,
         "x_request_id": "a"},  # 306 - 300 = 6
        {"sent_ms": 200.0, "wire_ms": 200.5, "first_byte_ms": 300.5, "first_token_ms": 302.0,
         "x_request_id": "b"},  # 102 - 100 = 2
        {"sent_ms": 0.0, "warmup": True, "first_token_ms": 9.0, "x_request_id": "w"},
        {"sent_ms": 0.0, "status": "error", "x_request_id": "e"},
        {"sent_ms": 0.0, "x_request_id": "n"},  # ok without a first token
    ]  # fmt: skip
    values, rec = judge.out_of_pod(_table(rows), None, path="direct")
    assert values == pytest.approx([6.0, 2.0])
    assert rec["population"] == 2 and rec["missing"] == 0 and "not_measured" not in rec
    assert rec["ms"]["n"] == 2
    # The gateway path: the gateway log's first byte by the request id the gateway sent.
    values, rec = judge.out_of_pod(_table(rows), {"a": 296.0, "b": 99.0}, path="gateway")
    assert values == pytest.approx([10.0, 3.0]) and "not_measured" not in rec
    values, rec = judge.out_of_pod(_table(rows), {"a": 296.0}, path="gateway")
    assert rec["missing_by_reason"] == {"not in the gateway's log": 1}
    assert rec["not_measured"] == (
        "1 of 2 measured requests have no value (not in the gateway's log: 1)"
    )


def test_out_of_pod_counts_what_it_cannot_judge_as_missing() -> None:
    no_wire = [{"sent_ms": 1.0, "first_byte_ms": 5.0, "first_token_ms": 9.0}]
    assert judge.out_of_pod(_table(no_wire), None, path="direct")[1]["missing_by_reason"] == {
        "no wire or first-byte time": 1
    }
    no_id = [{"sent_ms": 1.0, "first_token_ms": 9.0}]
    rec = judge.out_of_pod(_table(no_id), {"x": 1.0}, path="gateway")[1]
    assert rec["missing_by_reason"] == {"no request id": 1}
    flagless = [{"sent_ms": 1.0, "first_token_ms": 9.0, "warmup": None, "x_request_id": "x"}]
    rec = judge.out_of_pod(_table(flagless), {"x": 1.0}, path="gateway")[1]
    assert rec["missing_by_reason"] == {"no warm-up flag": 1} and rec["not_measured"]
    for table in (None, {"fields": ["status"], "rows": []}, {"rows": []}):
        assert judge.out_of_pod(table, {}, path="gateway")[1]["not_measured"]
    nothing = judge.out_of_pod(_table([]), {}, path="gateway")[1]
    assert nothing["not_measured"] == "no measured request with a first token"


def test_the_log_gives_c2_each_streamed_requests_first_byte_by_id() -> None:
    """Every streamed request line of the model, settled whenever (a request sent in the
    window may settle in the drain), feeds the join; the split keeps its own lines."""
    t0 = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.UTC)
    window = (t0, t0 + dt.timedelta(seconds=10))

    def line(at_s: float, rid: str, **over: Any) -> str:
        doc = {
            "ts": (t0 + dt.timedelta(seconds=at_s)).isoformat(timespec="milliseconds"),
            "msg": "request", "model": "qwen3-8b", "stream": True, "latency_ms": 1000.0,
            "request_id": rid, "upstream_first_byte_ms": 40.0 + at_s,
        }  # fmt: skip
        doc.update(over)
        return json.dumps(doc)

    lines = [
        line(5.0, "req-in-1"),
        line(70.0, "drained"),  # settled 60 s after the window's end + its 30 s slack
        line(5.0, "other-model", model="other"),
        line(5.0, "unstreamed", stream=False),
        line(5.0, "no-first-byte", upstream_first_byte_ms=None),
    ]
    sink: dict[str, float] = {}
    out = judge.gateway_log_split(
        lines, model="qwen3-8b", stream=True, window=window, first_byte_sink=sink,
        settled_by=window[1] + dt.timedelta(seconds=30),
    )  # fmt: skip
    assert sink == {"req-in-1": 45.0, "drained": 110.0}
    # The split as before: the lines settled by the window's end + 30 s ("req-in-1" and the one
    # without a first byte), never the drained one.
    assert out["requests"] == 2 and out["upstream_first_byte_ms"]["n"] == 1
    assert "req-in-1" not in json.dumps(out) and "drained" not in json.dumps(out)


def test_the_gateways_loop_lag_lines_change_neither_the_split_nor_c2s_join() -> None:
    """Since PR #111 (`loom_gateway.loop_lag`, M4 D2) the gateway's log holds an `event
    loop lag` line every 10 s, inside every window C10 reads. It carries a `ts` and no
    request fields: the split, (c)'s RTT samples and c2's join read the request lines
    only, so with those lines mixed in they come out exactly as without them."""
    t0 = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.UTC)
    window = (t0, t0 + dt.timedelta(seconds=30))

    def at(s: float) -> str:
        return (t0 + dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")

    def request(at_s: float, rid: str) -> str:
        return json.dumps({
            "ts": at(at_s), "msg": "request", "model": "qwen3-8b", "stream": True,
            "latency_ms": 1000.0, "request_id": rid, "upstream_first_byte_ms": 40.0 + at_s,
            "upstream_min_rtt_us": 21000 + int(at_s), "upstream_new_connection": False,
            "upstream_headers_ms": 30.0,
        })  # fmt: skip

    def loop_lag(at_s: float) -> str:
        # The gateway's line as `loop_lag.LoopLag` logs it (fields at the top level).
        return json.dumps({
            "ts": at(at_s), "level": "INFO", "logger": "loom_gateway.loop_lag",
            "msg": "event loop lag", "window_s": 10.0, "ticks": 99, "lag_p50_ms": 0.4,
            "lag_p95_ms": 2.1, "lag_max_ms": 9.8, "lag_max_at": at(at_s - 3), "cpu_pct": 41.5,
            "gc_collections": [12, 1, 0], "gc_ms": 3.2, "gc_max_ms": 1.1,
        })  # fmt: skip

    requests = [request(s, f"r{s:g}") for s in (4.0, 12.0, 23.0)]
    mixed = [loop_lag(1.0), requests[0], loop_lag(11.0), requests[1], requests[2]]
    mixed += [loop_lag(21.0), loop_lag(31.0)]

    def read(lines: list[str]) -> tuple[dict[str, Any], dict[str, float], list[float]]:
        sink: dict[str, float] = {}
        rtt: list[float] = []
        out = judge.gateway_log_split(
            lines, model="qwen3-8b", stream=True, window=window, rtt_sink=rtt,
            first_byte_sink=sink, settled_by=window[1] + dt.timedelta(seconds=30),
        )  # fmt: skip
        return out, sink, rtt

    assert read(mixed) == read(requests)
    out, sink, rtt = read(mixed)
    assert out["requests"] == 3 and len(rtt) == 3
    assert sink == {"r4": 44.0, "r12": 52.0, "r23": 63.0}


# -- the per-request min_rtt in the records: information only (2026-12-11)


def test_the_rows_min_rtt_never_changes_c2s_values() -> None:
    """The rows' `min_rtt_ms` (the connection's min_rtt at the headers) is never a rule
    input: rule c2's per-request values and record are the same with the field (at any
    value) as without it (a client from before the field)."""
    rows = [
        {"sent_ms": 100.0, "wire_ms": 101.0, "first_byte_ms": 401.0, "first_token_ms": 406.0,
         "x_request_id": "a"},
        {"sent_ms": 200.0, "wire_ms": 200.5, "first_byte_ms": 300.5, "first_token_ms": 302.0,
         "x_request_id": "b"},
        {"sent_ms": 0.0, "warmup": True, "first_token_ms": 9.0, "x_request_id": "w"},
    ]  # fmt: skip

    def without(table: dict[str, Any]) -> dict[str, Any]:
        at = table["fields"].index("min_rtt_ms")
        return {
            "fields": table["fields"][:at] + table["fields"][at + 1 :],
            "rows": [r[:at] + r[at + 1 :] for r in table["rows"]],
        }

    for path, first_bytes in (("direct", None), ("gateway", {"a": 296.0, "b": 99.0})):
        old = judge.out_of_pod(without(_table(rows)), first_bytes, path=path)
        for rtt in (None, 0.0, 30.487, 48.221, 1e6):
            with_rtt = _table([{**r, "min_rtt_ms": rtt} for r in rows])
            assert judge.out_of_pod(with_rtt, first_bytes, path=path) == old, (path, rtt)


def _c10_verdict(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, gw: dict[str, Any], dr: dict[str, Any]
) -> tuple[dict[str, Any], list[list[str]]]:
    """C10 on the kit's fakes: the verdict, each rule's result, the gates and bounds,
    the RTT terms and each repetition's c2 record; and the stored tables' fields."""
    ctx, _, _, box = setup(tmp_path, monkeypatch, gw)
    box.direct_profiles = [dr]
    res = run_c10(ctx)
    n = res.numbers
    attempts = [
        {
            **{k: a.get(k) for k in ("verdict", "rules", "gates", "bounds", "misses", "rtt")},
            "invalid_reasons": a.get("invalid_reasons"),
            "out_of_pod": [r.get("out_of_pod") for r in a.get("reps") or []],
        }
        for a in n.get("attempts") or []
    ]
    view = {"status": res.status, "verdict": n.get("verdict"), "rules": n.get("rules"),
            "attempts": attempts}  # fmt: skip
    stored = [list(r["table"]["fields"]) for r in ctx.shared.get("c10_requests") or []]
    return json.loads(json.dumps(view, sort_keys=True, default=str)), stored


@pytest.mark.parametrize(
    ("gw", "dr", "missed"),
    [
        ({}, {}, []),
        # (a) alone misses: 390 > 360.854 + 21 (the kit's RTT p95); (b) and (c) hold.
        ({"ttft": 0.375}, {"ttft": 0.390}, ["a"]),
        # c2 alone misses: 20 ms outside the pod on the gateway path against 3.5 + 10.
        ({"oop_ms": 20.0}, {}, ["c2"]),
    ],
)
def test_c10s_verdict_is_the_same_with_or_without_the_rows_min_rtt(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, gw: dict[str, Any], dr: dict[str, Any],
    missed: list[str],
) -> None:  # fmt: skip
    """The whole item, judged on the same inputs: every rule's result, bound and the
    verdict are the same whatever the rows' min_rtt holds (any value, None, or no such
    field, as a client from before it). So the field never enters a rule; (a)'s RTT term
    still comes from the client's own RTT lists."""
    base, stored = _c10_verdict(tmp_path / "base", monkeypatch, gw, dr)
    assert base["status"] == ("FAIL" if missed else "PASS")
    (attempt,) = base["attempts"]
    assert sorted(k for k, v in attempt["rules"].items() if v != "pass") == missed
    assert attempt["gates"]["a"]["ttft_p95_ms"]["bound"] == pytest.approx(360.854 + 21.0)
    assert stored and all(f[-1] == "min_rtt_ms" for f in stored)  # in the records file
    for i, rows in enumerate(
        ({"row_min_rtt_ms": 1e6}, {"row_min_rtt_ms": 0.0}, {"row_min_rtt_ms": None},
         {"row_without_min_rtt": True})
    ):  # fmt: skip
        got, fields = _c10_verdict(tmp_path / f"v{i}", monkeypatch, {**gw, **rows}, {**dr, **rows})
        assert got == base, rows
        assert all(("min_rtt_ms" in f) != bool(rows.get("row_without_min_rtt")) for f in fields)
