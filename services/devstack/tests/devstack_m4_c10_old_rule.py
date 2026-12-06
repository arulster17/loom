"""A frozen copy of C10's verdict as PR #73 first built it (commit f83f48b,
`m4_c10_judge`: `verdict`, `pair_checks`, `judge_attempt` and their helpers), kept here
so `test_devstack_m4_load_c10_gates` can prove the current rule never looser than it on
the same raw inputs (§9 Q11). Never import it from the product code; never edit it to
follow a change of the rule: it is the old rule.

Its classification of inputs, which the test maps raw facts onto: a gateway repetition's
`invalid` holds the old invalid reasons (the client fell behind, send lag, the gateway or
`acceptance` container at its CPU limit; a missing docker-stats sample was only a note);
`invalid_new` the new-invalid ones (the gateway's metrics page not read, a gateway restart
or TLS reload, the direct path's failures); `invalid_attempt` the pod change. (c)'s RTT
term is the histogram's interpolated p95. Re-runs: one invalid and one miss, the last
valid attempt decides (`old_c10_loop`).
"""

# ruff: noqa
# fmt: off
from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from loom_bench.metrics.summary import RunSummary
from loom_bench.stats import log_mean_ci, percentile

GATEWAY_BUDGET_MS = 10.0  # §9 Q3's "+10 ms": the gateway's overhead budget, (b) and (c)
MAX_ERROR_RATE = 0.01
# (r): a gateway window may open this many more new upstream connections than the paired
# direct window: max(5, 2% of the requests). A pool that reuses its connections opens new
# ones only when concurrency rises above its size or an idle one expires, the same on
# both paths; one new connection per request (M4's 8B session: 3,433 for 3,438 streams)
# is 50x over it.
REUSE_SLACK_MIN = 5
REUSE_SLACK_FRACTION = 0.02
# The direct path's own sanity: at most this share of its requests on a new connection
# (the defect's signature is 1.0; a correct pool at the 70B's peaks is about 0.1).
DIRECT_NEW_CONN_MAX = 0.25
# Prefix-cache hits (share of prompt tokens served from cache): either path above 2%, or
# the gateway's above the direct path's by more than 1 point, makes the attempt invalid:
# a cache that helped one path is not like-for-like. M4's 8B session measured 0-0.5%.
CACHE_FRACTION_MAX = 0.02
CACHE_FRACTION_GAP = 0.01
# The direct generator's event-loop lag (p99) above the gateway path's client's by more
# than this makes the attempt invalid: a late loop stamps the first token late, which
# would make D slower and (b) easier.
LOOP_LAG_ASYM_MS = 1.0
# The direct generator's own CPU (one process): 3 slices of 5 s in a row at >= 95% of a
# core, as §5's container rule.
GEN_CPU_AT_LIMIT_PCT = 95.0
GEN_CPU_RUN = 3

def reuse_slack(requests: int) -> int:
    return max(REUSE_SLACK_MIN, math.ceil(REUSE_SLACK_FRACTION * requests))


def _rounded(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


def exact(values: Sequence[float]) -> dict[str, Any]:
    """n, p50, p95, p99, mean, min, max of raw samples (bench `percentile`: numpy's linear
    interpolation between samples, not a histogram's buckets)."""
    vals = [float(v) for v in values]
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals),
        "p50": round(percentile(vals, 50), 3),
        "p95": round(percentile(vals, 95), 3),
        "p99": round(percentile(vals, 99), 3),
        "mean": round(sum(vals) / len(vals), 3),
        "min": round(min(vals), 3),
        "max": round(max(vals), 3),
    }


def estimate(values: Sequence[float | None]) -> dict[str, Any] | None:
    vals = [v for v in values if v is not None]
    if not vals or len(vals) != len(values) or any(v <= 0 for v in vals):
        return None
    e = log_mean_ci(vals)
    return {"mean": round(e.mean, 3), "lo": _rounded(e.lo), "hi": _rounded(e.hi), "n": e.n}


def path_figures(summaries: Sequence[RunSummary]) -> dict[str, Any]:
    """A path's combined figures over its repetitions and its error rate."""
    attempted = sum(s.counts["ok"] + s.counts["error"] + s.counts["timeout"] for s in summaries)
    failed = sum(s.counts["error"] + s.counts["timeout"] for s in summaries)
    return {
        "ttft_p95_ms": estimate([s.ttft_ms.p95 for s in summaries]),
        "tpot_p95_ms": estimate([s.tpot_ms.p95 for s in summaries]),
        "output_tok_s": estimate([s.throughput.output_tok_s for s in summaries]),
        "error_rate": round(failed / attempted, 6) if attempted else 1.0,
    }


def _check(
    label: str, e: dict[str, Any] | None, bound: float, op: str
) -> tuple[dict[str, Any], str | None]:
    if e is None:
        return {"value": None, "bound": round(bound, 3), "pass": False}, f"{label}: no value"
    v = float(e["mean"])
    ok = v <= bound if op == "<=" else v >= bound
    gate = {"value": v, "bound": round(bound, 3), "pass": ok}
    return gate, None if ok else f"{label} {v} {'>' if op == '<=' else '<'} {bound:.3f}"


def rtt_raw(per_request: Sequence[float], per_connection: Sequence[float]) -> dict[str, Any]:
    """(a)'s RTT term: the exact p95 of the direct path's min_rtt samples, per request and
    per connection; the smaller one (the stricter bound) is used."""
    req = exact(per_request)
    conn = exact(per_connection)
    candidates = [x["p95"] for x in (req, conn) if x["n"]]
    return {
        "per_request": req,
        "per_connection": conn,
        "p95_ms": min(candidates) if candidates else None,
    }


def gen_cpu_at_limit(cpu_pct: Sequence[float]) -> bool:
    run = 0
    for v in cpu_pct:
        run = run + 1 if v >= GEN_CPU_AT_LIMIT_PCT else 0
        if run >= GEN_CPU_RUN:
            return True
    return False


def pair_checks(
    gw: dict[str, Any], direct: dict[str, Any], *, rehearsal: bool
) -> tuple[list[str], list[str], dict[str, Any]]:
    """(r) and the like-for-like rules of one pair (a gateway and a direct repetition of
    the same plan): (reuse misses, new-invalid reasons, the pair's record)."""
    misses: list[str] = []
    invalid: list[str] = []
    rep = gw.get("rep")
    gc = gw.get("connections") or {}
    dc = direct.get("connections") or {}
    g_new, d_new = gc.get("upstream_new_in_window"), dc.get("new_in_window")
    g_req, d_req = int(gc.get("requests_in_window") or 0), int(dc.get("requests_in_window") or 0)
    slack = reuse_slack(max(g_req, d_req))
    record: dict[str, Any] = {
        "rep": rep,
        "gateway_upstream_new": g_new,
        "gateway_client_new": (gc.get("client") or {}).get("new_in_window"),
        "direct_new": d_new,
        "requests": {"gateway": g_req, "direct": d_req},
        "slack": slack,
        "counted": isinstance(g_new, int | float) and isinstance(d_new, int | float),
    }
    for name, v in (("the gateway's upstream", g_new), ("the direct path's", d_new)):
        if not isinstance(v, int | float):
            invalid.append(f"rep {rep}: no count of {name} new connections: (r) not checked")
    if isinstance(g_new, int | float) and isinstance(d_new, int | float):
        if g_new - d_new > slack:
            misses.append(
                f"connection reuse (rep {rep}): the gateway opened {g_new:g} new upstream"
                f" connections, the direct path {d_new:g} (slack {slack})"
            )
        if d_new - g_new > slack:
            invalid.append(
                f"rep {rep}: the direct path opened {d_new:g} new connections, the gateway"
                f" {g_new:g} (slack {slack}): not like-for-like"
            )
    if isinstance(d_new, int | float) and d_req and d_new / d_req > DIRECT_NEW_CONN_MAX:
        invalid.append(
            f"rep {rep}: the direct path opened {d_new:g} new connections for {d_req}"
            f" requests (> {DIRECT_NEW_CONN_MAX:g} per request)"
        )
    ttft_g, ttft_d = gw.get("ttft_p95_ms"), direct.get("ttft_p95_ms")
    if ttft_g is not None and ttft_d is not None:
        record["ttft_p95_diff_ms"] = round(float(ttft_g) - float(ttft_d), 3)
    lag_g = (gw.get("loop_lag_ms") or {}).get("p99")
    lag_d = (direct.get("loop_lag_ms") or {}).get("p99")
    record["loop_lag_p99_ms"] = {"gateway_client": lag_g, "direct": lag_d}
    cg, cd = gw.get("cached_prompt_fraction"), direct.get("cached_prompt_fraction")
    record["cached_prompt_fraction"] = {"gateway": cg, "direct": cd}
    if rehearsal:  # these guard (b), which the rehearsal records only
        return misses, invalid, record
    if lag_d is not None and lag_g is not None and lag_d > lag_g + LOOP_LAG_ASYM_MS:
        invalid.append(
            f"rep {rep}: the direct generator's loop lag p99 {lag_d} ms > the gateway"
            f" client's {lag_g} ms + {LOOP_LAG_ASYM_MS:g} ms"
        )
    for name, lag in (("the direct generator", lag_d), ("the gateway path's client", lag_g)):
        if lag is None:
            invalid.append(f"rep {rep}: no loop-lag figure for {name}")
    for name, v in (("gateway", cg), ("direct", cd)):
        if v is None:
            invalid.append(
                f"rep {rep}: no cached prompt share on the {name} path: the prefix-cache rule"
                " not checked"
            )
        elif v > CACHE_FRACTION_MAX:
            invalid.append(
                f"rep {rep}: {name} prefix-cache hits {v:.4f} of prompt tokens"
                f" > {CACHE_FRACTION_MAX:g}"
            )
    if cg is not None and cd is not None and cg - cd > CACHE_FRACTION_GAP:
        invalid.append(
            f"rep {rep}: the gateway's prefix-cache hits ({cg:.4f}) exceed the direct"
            f" path's ({cd:.4f}) by more than {CACHE_FRACTION_GAP:g}"
        )
    return misses, invalid, record


def verdict(
    *,
    old_invalid: bool,
    c_misses: Sequence[str],
    new_invalid: Sequence[str],
    later_misses: Sequence[str],
) -> str:
    if old_invalid:
        return "invalid"
    if c_misses:
        return "miss"
    if new_invalid:
        return "invalid"
    return "miss" if later_misses else "pass"


def judge_attempt(
    attempt: dict[str, Any],
    gw_summaries: Sequence[RunSummary],
    direct_summaries: Sequence[RunSummary],
    *,
    rtt_hist_p95_ms: float,
    raw_rtt: dict[str, Any],
    lab: Any,
    rehearsal: bool,
) -> None:
    """Fill the attempt's `estimates`, `gates`, `misses`, `invalid_reasons`, `pairs`,
    `verdict` and `observations`. `attempt["reps"]` holds the repetitions' records, each
    with `path`, `rep`, `invalid` (old rules, gateway only) and `invalid_new`."""
    reps = attempt["reps"]
    gws = {r["rep"]: r for r in reps if r["path"] == "gateway"}
    directs = {r["rep"]: r for r in reps if r["path"] == "direct"}
    g = path_figures(gw_summaries)
    d = path_figures(direct_summaries) if direct_summaries else None
    gates: dict[str, Any] = {}
    c_misses: list[str] = []
    if g["error_rate"] > MAX_ERROR_RATE:
        c_misses.append(f"error rate {g['error_rate']:.4f} > {MAX_ERROR_RATE}")
    gates["errors"] = {
        "gateway": g["error_rate"],
        "direct": None if d is None else d["error_rate"],
        "bound": MAX_ERROR_RATE,
    }
    if lab is not None:
        bound = lab.ttft_p95_ms.hi + rtt_hist_p95_ms + GATEWAY_BUDGET_MS
        gates["c"] = {}
        for key, label, e, b, op in (
            ("ttft_p95_ms", "TTFT p95", g["ttft_p95_ms"], bound, "<="),
            ("tpot_p95_ms", "TPOT p95", g["tpot_p95_ms"], lab.tpot_p95_ms.hi, "<="),
            ("output_tok_s", "output tok/s", g["output_tok_s"], lab.output_tok_s.lo, ">="),
        ):
            gates["c"][key], miss = _check(label, e, b, op)
            if miss:
                c_misses.append(miss)
        attempt["bounds"] = {
            "ttft_p95_ms_max": round(bound, 3),
            "tpot_p95_ms_max": lab.tpot_p95_ms.hi,
            "output_tok_s_min": lab.output_tok_s.lo,
            "error_rate_max": MAX_ERROR_RATE,
        }
    new_invalid = [i for r in reps for i in r.get("invalid_new") or []]
    new_invalid += list(attempt.get("invalid_attempt") or [])
    later: list[str] = []
    pairs = []
    for rep_no in sorted(set(gws) | set(directs)):
        if rep_no not in gws or rep_no not in directs:
            new_invalid.append(f"rep {rep_no}: a path did not run")
            continue
        r_miss, r_inv, record = pair_checks(gws[rep_no], directs[rep_no], rehearsal=rehearsal)
        later += r_miss
        new_invalid += r_inv
        pairs.append(record)
    gates["r"] = {
        "pass": bool(pairs)
        and all(p["counted"] for p in pairs)
        and not any(m.startswith("connection reuse") for m in later)
    }
    if d is None:
        new_invalid.append("the direct path measured nothing")
    else:
        if d["error_rate"] > MAX_ERROR_RATE:
            later.append(f"direct error rate {d['error_rate']:.4f} > {MAX_ERROR_RATE}")
        if lab is not None:
            r_term = raw_rtt.get("p95_ms")
            bound_a = lab.ttft_p95_ms.hi + (r_term or 0.0)
            gates["a"] = {}
            for key, label, e, b, op in (
                ("ttft_p95_ms", "(a) direct TTFT p95", d["ttft_p95_ms"], bound_a, "<="),
                ("tpot_p95_ms", "(a) direct TPOT p95", d["tpot_p95_ms"], lab.tpot_p95_ms.hi, "<="),
                (
                    "output_tok_s",
                    "(a) direct output tok/s",
                    d["output_tok_s"],
                    lab.output_tok_s.lo,
                    ">=",
                ),
            ):
                gates["a"][key], miss = _check(label, e, b, op)
                if miss:
                    later.append(miss)
            if r_term is None:
                attempt.setdefault("notes", []).append(
                    "no raw RTT sample on the direct path: (a) adds 0 ms of RTT"
                )
        gt, dtt = g["ttft_p95_ms"], d["ttft_p95_ms"]
        if gt is not None and dtt is not None:
            bound_b = float(dtt["mean"]) + GATEWAY_BUDGET_MS
            gate_b, miss_b = _check("(b) gateway TTFT p95", gt, bound_b, "<=")
            gates["b"] = {**gate_b, "gated": not rehearsal}
            if miss_b and not rehearsal:
                later.append(miss_b)
        elif not rehearsal:
            later.append("(b): no TTFT on a path")
    old_invalid = any(r.get("invalid") for r in gws.values())
    attempt.update(
        estimates={"gateway": g, "direct": d},
        gates=gates,
        pairs=pairs,
        invalid_reasons=sorted(set(new_invalid)),
        misses=c_misses + later,
    )
    attempt["verdict"] = verdict(
        old_invalid=old_invalid, c_misses=c_misses, new_invalid=new_invalid, later_misses=later
    )


def old_c10_loop(verdicts: Sequence[str]) -> tuple[str, int]:
    """PR #73's first loop (INVALID_RERUNS = 1, MISS_RERUNS = 1, final = the last valid
    attempt) over a sequence of attempt verdicts: (C10's outcome, attempts used)."""
    invalid_left, miss_left = 1, 1
    used: list[str] = []
    for v in verdicts:
        used.append(v)
        if v == "invalid" and invalid_left:
            invalid_left -= 1
            continue
        if v == "miss" and miss_left:
            miss_left -= 1
            continue
        break
    valid = [v for v in used if v != "invalid"]
    if not valid:
        return "not measured", len(used)
    return valid[-1], len(used)
