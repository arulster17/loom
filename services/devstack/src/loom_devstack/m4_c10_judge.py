"""C10's verdict (docs/phase1-m4-spec.md §4 C10, §5 "Load test", §9 Q3, Q10 and Q11): pure
functions of what an attempt measured, so the rules are tested without a run.

An attempt is 3 repetitions on each of two paths, on the same pod, interleaved in pairs
that send the same requests at the same times (`m4_items_load.C10_ORDER`):

- the gateway path: the Lab's requests through `http://gateway:8080/v1` (as before);
- the direct path: the same requests straight to the pod from the poolmgr container, with
  the manager's client certificate (`m4_c10_direct`).

Gates, with G and D the attempt's combined figures (bench `log_mean_ci`, geometric mean
over the 3 repetitions) on the gateway and direct paths:

- (c) the rule of §9 Q3 on the gateway path: G TTFT p95 <= Lab high + R_c + 10 ms; G TPOT
  p95 <= Lab high; G tok/s >= Lab low; errors <= 1%. R_c, the RTT term, is never a value
  placed inside a histogram bucket above the samples (§9 Q11, audit 2.7): the smaller of
  the histogram's interpolated p95 and either the exact p95 of the gateway log's raw
  `upstream_min_rtt_us` (when the log holds every sample the histogram counted) or the
  lower edge of the bucket that holds the p95 (`m4_items_load.run_attempt`).
- (a) the direct path against the Lab: D TTFT p95 <= Lab high + R_raw (R_raw: the exact
  p95 of the direct connections' kernel min RTT, the smaller of the per-request and the
  per-connection figure); D TPOT p95 <= Lab high; D tok/s >= Lab low; errors <= 1%.
- (b) the gateway's budget: G TTFT p95 <= D TTFT p95 + 10 ms.
- (c2) next to (b), never instead of it (the user's decision D3, 2026-12-09): per request,
  the time outside the pod round trip (client TTFT minus the pod round trip's first byte:
  on the gateway path the gateway log's `upstream_first_byte_ms` joined by the request
  id, on the direct path the direct client's own first byte), its exact p95 per
  repetition, combined as (b) combines TTFT p95s: G2 <= D2 + 10 ms (`out_of_pod`,
  `c2_figures`). Its inputs' validity is (b)'s. A measured request without its value
  (not joined, a field missing) makes c2 "not run": never a pass, never re-run.
- (r) connection reuse, per pair: the new gateway-to-pod connections in the gateway
  repetition's window exceed the direct repetition's by at most `reuse_slack`.

Verdict (`verdict`, §9 Q11: "A miss is a fail", the user, 2026-12-05). Each rule is
judged on its own inputs:

1. Product events are misses whatever else was measured (`product`): the gateway at its
   CPU limit ("gateway CPU-bound"), the gateway restarted or reloaded its client
   certificate in a window, the gateway did not answer its metrics page, the ready pod
   changed or was missing, gateway 5xx answers over 1%.
2. A rule whose inputs are valid and that missed is a miss, whatever is invalid elsewhere.
3. Otherwise, any invalid input of any rule makes the attempt invalid (the only kind that
   is re-run, once): the test client fell behind (client_saturated_count, send lag), the
   `acceptance` container at its CPU limit, a missing measurement (a docker-stats sample,
   send-lag samples, the generator's CPU slices, a figure the direct script must print);
   and the like-for-like rules of the direct path (its generator, loop lag, cache share,
   connections), which only judge (a), (b), (c2) and (r).
4. Else, c2 without its per-request data makes the attempt "not run" (C10 NOT RUN).
5. Else pass.

A (b) or (r) miss stands when its only invalid inputs make it easier to pass (a slow
direct generator, a gateway with more cache hits, a direct path with more new
connections): the miss is then more certain, not less. So a pass needs every rule passed
on valid inputs and no product event: everything the old rule needed on the same data.

Nothing here infers a cause. `observations` states measured differences only.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections import Counter
from collections.abc import Iterable, Sequence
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
# the gateway's above the direct path's by more than 1 point, makes (b) not like-for-like.
# M4's 8B session measured 0-0.5%.
CACHE_FRACTION_MAX = 0.02
CACHE_FRACTION_GAP = 0.01
# The direct generator's event-loop lag (p99) above the gateway path's client's by more
# than this: a late loop stamps the first token late, which would make D slower and (b)
# easier.
LOOP_LAG_ASYM_MS = 1.0
# The direct generator's own CPU (one process): 3 slices of 5 s in a row at >= 95% of a
# core, as §5's container rule.
GEN_CPU_AT_LIMIT_PCT = 95.0
GEN_CPU_RUN = 3

KNOWN_DIFFERENCES = (
    "known configuration differences, not measured causes:",
    "(a) adds mTLS, the pod proxy and the network round trip to the Lab's loopback;"
    " (b) adds the gateway",
    "the served engine adds --enable-prompt-tokens-details (plan §9)",
    "the gateway asks for usage on every chunk (continuous_usage_stats, plan §8); the direct"
    " path sends the same body",
)

RULES = {
    "c": "gateway TTFT p95 <= Lab high + RTT p95 (the smaller of the gateway histogram's"
    " interpolated p95 and the log's raw p95 or the bucket's lower edge) + 10 ms; gateway"
    " TPOT p95 <= Lab high; gateway tok/s >= Lab low; gateway errors <= 1%",
    "a": "direct TTFT p95 <= Lab high + RTT p95 (raw min_rtt, exact, the smaller of per"
    " request and per connection); direct TPOT p95 <= Lab high; direct tok/s >= Lab low;"
    " direct errors <= 1%",
    "b": f"gateway TTFT p95 <= direct TTFT p95 + {GATEWAY_BUDGET_MS:g} ms",
    "r": f"per pair: gateway new upstream connections in the window <= direct's +"
    f" max({REUSE_SLACK_MIN}, {REUSE_SLACK_FRACTION:g} x requests)",
    "c2": "next to (b), never instead of it (the user's decision D3, 2026-12-09): per"
    " request, out of pod = client TTFT - the pod round trip's first byte (gateway path:"
    " the gateway log's upstream_first_byte_ms joined by its request id; direct path: the"
    " direct client's own first byte from the wire); each repetition's exact p95, combined"
    " over the repetitions as (b) (geometric mean); gateway p95 <= direct p95 +"
    f" {GATEWAY_BUDGET_MS:g} ms. A measured request (not warm-up, ok, with a first token)"
    " without its value on either path: c2 not run, never a pass",
    "order": "product event (gateway CPU-bound, gateway restart or TLS reload, gateway"
    " metrics page unanswered, pod changed or missing, gateway 5xx > 1%) = miss; a rule"
    " missed on valid inputs = miss; any invalid input (test client: fell behind, send lag,"
    " acceptance at its CPU limit; missing measurement: stats sample, send lag, generator"
    " CPU slices, direct figures; direct-path like-for-like) = invalid, re-run once;"
    " c2 not run (its per-request data missing) = not run, never re-run, C10 NOT RUN;"
    " else pass. A miss is a fail (§9 Q11)",
}


NOT_RUN = "not run"  # a rule's state and an attempt's verdict: c2 without its data
C2_NOT_RUN = "not run: per-request data missing or not joined (never a pass)"


def _num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def out_of_pod(
    table: Any, first_byte_by_id: dict[str, float] | None, *, path: str
) -> tuple[list[float], dict[str, Any]]:
    """Rule c2's per-request values (ms) from a repetition's client rows
    (`m4_c10_direct.REQUEST_FIELDS`): for each measured request (not warm-up, ok, with a
    first token: the requests behind the client's TTFT p95) its client TTFT (first token
    - send) minus the pod round trip's first byte, from the wire: on the gateway path the
    gateway log's `upstream_first_byte_ms` for the row's request id (`first_byte_by_id`),
    on the direct path the row's own first byte - wire. Returns the values and a record:
    the population, the joined count, the missing ones by reason, the exact figures, and
    `not_measured` (why c2 cannot use this repetition) when any measured request has no
    value, or there is none."""
    rec: dict[str, Any] = {"path": path}
    fields = table.get("fields") if isinstance(table, dict) else None
    rows = table.get("rows") if isinstance(table, dict) else None
    need = ("status", "warmup", "sent_ms", "first_token_ms", "wire_ms", "first_byte_ms",
            "x_request_id")  # fmt: skip
    if not isinstance(fields, list) or not isinstance(rows, list):
        rec["not_measured"] = "no per-request rows"
        return [], rec
    if any(f not in fields for f in need):
        rec["not_measured"] = "the per-request rows lack a field c2 needs"
        return [], rec
    at = {f: fields.index(f) for f in need}
    values: list[float] = []
    population = 0
    missing: Counter[str] = Counter()
    for row in rows:
        if not isinstance(row, list) or len(row) < len(fields):
            missing["a short row"] += 1
            continue

        def get(f: str, row: list[Any] = row) -> Any:
            return row[at[f]]

        warmup = get("warmup")
        if not isinstance(warmup, bool):  # not known to be outside the window: counted
            population += 1
            missing["no warm-up flag"] += 1
            continue
        if warmup or get("status") != "ok" or get("first_token_ms") is None:
            continue
        population += 1
        sent, first_token = get("sent_ms"), get("first_token_ms")
        if not (_num(sent) and _num(first_token)):
            missing["no send or first-token time"] += 1
            continue
        if path == "gateway":
            rid = get("x_request_id")
            fb = (first_byte_by_id or {}).get(rid) if isinstance(rid, str) and rid else None
            if not isinstance(rid, str) or not rid:
                missing["no request id"] += 1
                continue
            if fb is None:
                missing["not in the gateway's log"] += 1
                continue
        else:
            wire, first = get("wire_ms"), get("first_byte_ms")
            if not (_num(wire) and _num(first)):
                missing["no wire or first-byte time"] += 1
                continue
            fb = float(first) - float(wire)
        values.append(float(first_token) - float(sent) - float(fb))
    rec.update(
        population=population,
        joined=len(values),
        missing=sum(missing.values()),
        missing_by_reason=dict(sorted(missing.items())),
        ms=exact(values),
    )
    if missing:
        why = ", ".join(f"{k}: {v}" for k, v in sorted(missing.items()))
        rec["not_measured"] = (
            f"{sum(missing.values())} of {population} measured requests have no value ({why})"
        )
    elif not values:
        rec["not_measured"] = "no measured request with a first token"
    return values, rec


def c2_figures(
    gws: dict[int, dict[str, Any]], directs: dict[int, dict[str, Any]]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """Each path's combined c2 figure (bench `log_mean_ci` of the repetitions' exact p95s,
    as (b) combines TTFT p95s), and the reasons c2 is not run (missing data)."""
    why: list[str] = []
    out: list[dict[str, Any] | None] = []
    for name, reps in (("gateway", gws), ("direct", directs)):
        p95s: list[float | None] = []
        for rep_no in sorted(reps):
            o = reps[rep_no].get("out_of_pod")
            if not isinstance(o, dict):
                why.append(f"rep {rep_no} ({name}): no out-of-pod record")
                p95s.append(None)
                continue
            if o.get("not_measured"):
                why.append(f"rep {rep_no} ({name}): {o['not_measured']}")
            p95s.append((o.get("ms") or {}).get("p95"))
        if not reps:
            why.append(f"no {name} repetition")
        e = estimate(p95s) if p95s else None
        if e is None and p95s and not why:
            why.append(f"{name}: a repetition's p95 is not positive")
        out.append(e)
    return out[0], out[1], why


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


GEN_CPU_LIMIT_REASON = "the direct generator sat at its CPU limit"


def gen_cpu_at_limit(cpu_pct: Sequence[float]) -> bool:
    run = 0
    for v in cpu_pct:
        run = run + 1 if v >= GEN_CPU_AT_LIMIT_PCT else 0
        if run >= GEN_CPU_RUN:
            return True
    return False


def gateway_5xx_rate(reps: Iterable[dict[str, Any]]) -> float:
    """The share of the gateway repetitions' measured requests answered 5xx (from each
    repetition's `failed_by_status`, "<status> <http status>"): the gateway's own errors,
    counted whatever the test client's state."""
    total = 0
    bad = 0
    for r in reps:
        counts = r.get("counts") or {}
        total += sum(int(counts.get(k) or 0) for k in ("ok", "error", "timeout"))
        for key, n in (r.get("failed_by_status") or {}).items():
            code = str(key).split()[-1]
            if code.isdigit() and int(code) >= 500:
                bad += int(n)
    return bad / total if total else 0.0


def pair_checks(gw: dict[str, Any], direct: dict[str, Any], *, rehearsal: bool) -> dict[str, Any]:
    """(r) and the like-for-like rules of one pair (a gateway and a direct repetition of
    the same plan). Returns {"r_miss", "r_invalid", "r_easier", "b_invalid", "b_easier",
    "record"}: `*_invalid` inputs that make the rule's verdict unknown, `*_easier` inputs
    that only make the rule easier to pass (a miss with only these still stands). In the
    rehearsal, (b)'s loop-lag and prefix-cache guards (`b_guards`) are evaluated for the
    record only (`record["b_guards"]`, "applied" False): they never enter the lists."""
    out: dict[str, Any] = {
        "r_miss": [],
        "r_invalid": [],
        "r_easier": [],
        "b_invalid": [],
        "b_easier": [],
    }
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
    out["record"] = record
    for name, v in (("the gateway's upstream", g_new), ("the direct path's", d_new)):
        if not isinstance(v, int | float):
            out["r_invalid"].append(f"rep {rep}: no count of {name} new connections")
    if isinstance(g_new, int | float) and isinstance(d_new, int | float):
        if g_new - d_new > slack:
            out["r_miss"].append(
                f"connection reuse (rep {rep}): the gateway opened {g_new:g} new upstream"
                f" connections, the direct path {d_new:g} (slack {slack})"
            )
        if d_new - g_new > slack:
            why = (
                f"rep {rep}: the direct path opened {d_new:g} new connections, the gateway"
                f" {g_new:g} (slack {slack}): not like-for-like"
            )
            out["r_easier"].append(why)
            out["b_easier"].append(why)  # handshakes slow the direct path
    if isinstance(d_new, int | float) and d_req and d_new / d_req > DIRECT_NEW_CONN_MAX:
        why = (
            f"rep {rep}: the direct path opened {d_new:g} new connections for {d_req}"
            f" requests (> {DIRECT_NEW_CONN_MAX:g} per request)"
        )
        out["r_easier"].append(why)
        out["b_easier"].append(why)
    ttft_g, ttft_d = gw.get("ttft_p95_ms"), direct.get("ttft_p95_ms")
    if ttft_g is not None and ttft_d is not None:
        record["ttft_p95_diff_ms"] = round(float(ttft_g) - float(ttft_d), 3)
    lag_g = (gw.get("loop_lag_ms") or {}).get("p99")
    lag_d = (direct.get("loop_lag_ms") or {}).get("p99")
    record["loop_lag_p99_ms"] = {"gateway_client": lag_g, "direct": lag_d}
    cg, cd = gw.get("cached_prompt_fraction"), direct.get("cached_prompt_fraction")
    record["cached_prompt_fraction"] = {"gateway": cg, "direct": cd}
    guards = b_guards(rep, lag_g, lag_d, cg, cd)
    if rehearsal:
        # These guard (b), which the rehearsal records only: what they would have said is
        # recorded beside the pair, and never changes the rehearsal's verdict.
        record["b_guards"] = {"applied": False, **guards}
        return out
    out["b_easier"] += guards["b_easier"]
    out["b_invalid"] += guards["b_invalid"]
    return out


def b_guards(rep: Any, lag_g: Any, lag_d: Any, cg: Any, cd: Any) -> dict[str, list[str]]:
    """(b)'s like-for-like guards on one pair: the loop-lag asymmetry and the prefix-cache
    shares. Returns {"b_easier", "b_invalid"} (`pair_checks`)."""
    out: dict[str, list[str]] = {"b_easier": [], "b_invalid": []}
    if lag_d is not None and lag_g is not None and lag_d > lag_g + LOOP_LAG_ASYM_MS:
        out["b_easier"].append(
            f"rep {rep}: the direct generator's loop lag p99 {lag_d} ms > the gateway"
            f" client's {lag_g} ms + {LOOP_LAG_ASYM_MS:g} ms"
        )
    for name, lag in (("the direct generator", lag_d), ("the gateway path's client", lag_g)):
        if lag is None:
            out["b_invalid"].append(f"rep {rep}: no loop-lag figure for {name}")
    for name, v in (("gateway", cg), ("direct", cd)):
        if v is None:
            out["b_invalid"].append(
                f"rep {rep}: no cached prompt share on the {name} path: the prefix-cache rule"
                " not checked"
            )
        elif v > CACHE_FRACTION_MAX:
            why = (
                f"rep {rep}: {name} prefix-cache hits {v:.4f} of prompt tokens"
                f" > {CACHE_FRACTION_MAX:g}"
            )
            # Gateway hits make the gateway path faster ((b) easier); direct hits make
            # the direct path faster ((b) harder: its miss is not like-for-like).
            out["b_easier" if name == "gateway" else "b_invalid"].append(why)
    if cg is not None and cd is not None and cg - cd > CACHE_FRACTION_GAP:
        out["b_easier"].append(
            f"rep {rep}: the gateway's prefix-cache hits ({cg:.4f}) exceed the direct"
            f" path's ({cd:.4f}) by more than {CACHE_FRACTION_GAP:g}"
        )
    return out


def judged(missed: Sequence[str], invalid: Sequence[str], easier: Sequence[str] = ()) -> str:
    """One rule: "miss" (missed on valid inputs, or with only inputs that make it easier),
    "invalid" (missed on invalid inputs, or passed with any invalid or easier input),
    "pass"."""
    if missed:
        return "invalid" if invalid else "miss"
    return "invalid" if (invalid or easier) else "pass"


# The report's labels for rules whose check was not made (the user, 2026-12-08, "C10
# rehearsal labels"): with no Lab (the rehearsal), (a) and (c) check only their error
# rates; in the rehearsal (b) is recorded, not gated, or not recorded when a path has no
# TTFT. Labels only: the verdict is judged on `judged`'s states before they are
# relabelled.
LAB_NOT_COMPARED = "not measured: no Lab comparison (errors within 1%)"
NOT_GATED = "recorded, not gated"
B_NOT_RECORDED = "not recorded: no TTFT on a path (not gated)"


def rule_labels(
    rules: dict[str, str], *, lab_compared: bool, b_gated: bool, b_recorded: bool
) -> dict[str, str]:
    """The labels the report shows: `rules` with "pass" replaced where the check was not
    made or not gated. "miss" and "invalid" stay as they are."""
    out = dict(rules)
    if not lab_compared:
        for key in ("a", "c"):
            if out.get(key) == "pass":
                out[key] = LAB_NOT_COMPARED
    if not b_gated and out.get("b") == "pass":
        out["b"] = NOT_GATED if b_recorded else B_NOT_RECORDED
    # c2 as (b): recorded, not gated, in the rehearsal; and never "pass" when not run.
    if not b_gated and out.get("c2") == "pass":
        out["c2"] = NOT_GATED
    if out.get("c2") == NOT_RUN:
        out["c2"] = C2_NOT_RUN
    return out


def verdict(*, product: Sequence[str], rules: dict[str, str]) -> str:
    """§9 Q11: a product event is a miss; a rule missed on valid inputs is a miss; else
    any invalid input makes the attempt invalid; else a rule not run (c2 without its
    per-request data) makes it not run (never a pass, never re-run); else pass."""
    if product:
        return "miss"
    states = set(rules.values())
    if "miss" in states:
        return "miss"
    if "invalid" in states:
        return "invalid"
    if NOT_RUN in states:
        return NOT_RUN
    return "pass"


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
    """Fill the attempt's `estimates`, `gates`, `misses`, `invalid_reasons`, `product`,
    `rules` (labels, `rule_labels`), `pairs`, `verdict` and `observations`.
    `attempt["reps"]` holds the repetitions' records, each with `path`, `rep`, `product`
    (product events), `invalid` (the gateway path's test client and missing measurements)
    and `invalid_new` (the direct path's, and a (r) count not read);
    `attempt["product_events"]` the attempt's own (the pod changed). `rtt_hist_p95_ms`
    is (c)'s RTT term, R_c."""
    reps = attempt["reps"]
    gws = {r["rep"]: r for r in reps if r["path"] == "gateway"}
    directs = {r["rep"]: r for r in reps if r["path"] == "direct"}
    g = path_figures(gw_summaries)
    d = path_figures(direct_summaries) if direct_summaries else None
    gates: dict[str, Any] = {}
    product = [i for r in reps for i in r.get("product") or []]
    product += list(attempt.get("product_events") or [])
    rate_5xx = gateway_5xx_rate(gws.values())
    gates["gateway_5xx_rate"] = round(rate_5xx, 6)
    if rate_5xx > MAX_ERROR_RATE:
        product.append(f"gateway 5xx rate {rate_5xx:.4f} > {MAX_ERROR_RATE}")
    # Inputs of each rule that are invalid (unknown verdict) or only make it easier.
    c_invalid = [i for r in gws.values() for i in r.get("invalid") or []]
    d_invalid: list[str] = []
    for r in directs.values():
        d_invalid += r.get("invalid_new") or []
        d_invalid += r.get("invalid") or []
    r_invalid = [i for r in gws.values() for i in r.get("invalid_new") or []]
    r_easier: list[str] = []
    b_invalid: list[str] = []
    b_easier: list[str] = []
    c_misses: list[str] = []
    a_misses: list[str] = []
    b_misses: list[str] = []
    r_misses: list[str] = []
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
    pairs = []
    for rep_no in sorted(set(gws) | set(directs)):
        if rep_no not in gws:
            product.append(f"rep {rep_no}: the gateway repetition did not run")
            continue
        if rep_no not in directs:
            d_invalid.append(f"rep {rep_no}: the direct repetition did not run")
            r_invalid.append(f"rep {rep_no}: no direct repetition to pair")
            continue
        pc = pair_checks(gws[rep_no], directs[rep_no], rehearsal=rehearsal)
        r_misses += pc["r_miss"]
        r_invalid += pc["r_invalid"]
        r_easier += pc["r_easier"]
        b_invalid += pc["b_invalid"]
        b_easier += pc["b_easier"]
        pairs.append(pc["record"])
    if not pairs:
        r_invalid.append("no pair of repetitions: (r) not checked")
    gates["r"] = {
        "pass": bool(pairs) and all(p["counted"] for p in pairs) and not r_misses,
    }
    if d is None:
        d_invalid.append("the direct path measured nothing")
    else:
        if d["error_rate"] > MAX_ERROR_RATE:
            a_misses.append(f"direct error rate {d['error_rate']:.4f} > {MAX_ERROR_RATE}")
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
                    a_misses.append(miss)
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
                b_misses.append(miss_b)
        elif not rehearsal:
            b_invalid.append("(b): no TTFT on a path")
    # (b) compares the two paths: the gateway path's invalid client makes G unknown. Of
    # the direct path's invalid inputs only its generator at its CPU limit is known to
    # make D slower (a late read stamps a late first byte), so (b) easier and a miss with
    # it stands; any other (a saturated or late sender sends less at once, a failed or
    # missing repetition leaves D from fewer requests, missing figures) can move D either
    # way, so (b)'s verdict is unknown: invalid, re-run once (§9 Q11, the test client).
    d_easier_b = [x for x in d_invalid if x.endswith(GEN_CPU_LIMIT_REASON)]
    d_unknown_b = [x for x in d_invalid if not x.endswith(GEN_CPU_LIMIT_REASON)]
    # c2 (the user's decision D3, 2026-12-09), next to (b): the time outside the pod round
    # trip, per request, at p95, gateway within 10 ms of direct. Its inputs' validity is
    # (b)'s (the same clients on the same pairs), so it adds a miss or nothing: a c2 on
    # an invalid input is invalid only where (b)'s inputs already make the attempt so.
    # Missing per-request data: c2 not run (never a pass, never re-run).
    c2_misses: list[str] = []
    g2, d2, c2_missing = c2_figures(gws, directs)
    if not c2_missing and g2 is not None and d2 is not None:
        bound_c2 = float(d2["mean"]) + GATEWAY_BUDGET_MS
        gate_c2, miss_c2 = _check("c2 gateway out-of-pod p95", g2, bound_c2, "<=")
        gates["c2"] = {**gate_c2, "direct": d2["mean"], "gated": not rehearsal}
        if miss_c2 and not rehearsal:
            c2_misses.append(miss_c2)
    else:
        gates["c2"] = {"value": None, "pass": False, "gated": not rehearsal,
                       "not_run": c2_missing or ["no figure"]}  # fmt: skip
    c2_measured = "value" in gates["c2"] and gates["c2"]["value"] is not None
    rules = {
        "c": judged(c_misses, c_invalid),
        "r": judged(r_misses, r_invalid, r_easier),
        "a": judged(a_misses, d_invalid),
        "b": judged(b_misses, b_invalid + c_invalid + d_unknown_b, b_easier + d_easier_b),
        "c2": (
            judged(c2_misses, b_invalid + c_invalid + d_unknown_b, b_easier + d_easier_b)
            if c2_measured
            else NOT_RUN
        ),
    }
    misses = list(product)
    for key, found in (
        ("c", c_misses), ("r", r_misses), ("a", a_misses), ("b", b_misses), ("c2", c2_misses),
    ):  # fmt: skip
        if rules[key] == "miss":
            misses += found
    invalid = c_invalid + d_invalid + r_invalid + b_invalid
    invalid += [x for key, xs in (("r", r_easier), ("b", b_easier)) if rules[key] != "miss"
                for x in xs]  # fmt: skip
    invalid += list(attempt.get("invalid_attempt") or [])
    attempt.update(
        estimates={"gateway": g, "direct": d},
        gates=gates,
        pairs=pairs,
        product=product,
        rules=rule_labels(
            rules, lab_compared=lab is not None, b_gated=not rehearsal, b_recorded="b" in gates
        ),
        invalid_reasons=sorted(set(invalid)),
        misses=misses,
    )
    attempt["verdict"] = verdict(product=product, rules=rules)
    if attempt["verdict"] in ("pass", NOT_RUN) and invalid:
        attempt["verdict"] = "invalid"  # an attempt-level reason (never a pass on it)
    attempt["observations"] = observations(attempt, lab)


def observations(attempt: dict[str, Any], lab: Any) -> list[str]:
    """Measured statements about a missed or invalid attempt; no inferred cause."""
    if attempt.get("verdict") == "pass":
        return []
    out: list[str] = list(attempt.get("misses") or [])
    gates = attempt.get("gates") or {}
    a = (gates.get("a") or {}).get("ttft_p95_ms")
    if a and not a["pass"] and a["value"] is not None:
        out.append(
            f"(a): the direct path, without the gateway, is {a['value'] - a['bound']:.1f} ms"
            " over its Lab bound"
        )
    b = gates.get("b")
    if b and not b["pass"] and b["value"] is not None:
        over = b["value"] - b["bound"] + GATEWAY_BUDGET_MS
        out.append(f"(b): the gateway path's TTFT p95 is {over:.1f} ms over the direct path's")
    c2 = gates.get("c2")
    if c2 and c2.get("value") is not None and not c2["pass"]:
        out.append(
            "(c2): the gateway path's time outside the pod round trip (p95) is"
            f" {c2['value'] - c2['direct']:.1f} ms over the direct path's"
        )
    elif c2 and c2.get("not_run"):
        out.append(f"(c2) not run: {'; '.join(c2['not_run'][:5])}")
    for p in attempt.get("pairs") or []:
        out.append(
            f"rep {p['rep']}: new connections in the window: gateway upstream"
            f" {p['gateway_upstream_new']}, gateway client {p['gateway_client_new']}, direct"
            f" {p['direct_new']} (requests {p['requests']})"
        )
    statuses: Counter[str] = Counter()
    for r in attempt.get("reps") or []:
        statuses.update(r.get("failed_by_status") or {})
    if statuses:
        out.append(f"failed requests by status: {dict(sorted(statuses.items()))}")
    for r in attempt.get("reps") or []:
        log = (r.get("upstream_timing") or {}).get("log")
        ttft = log.get("ttft_ms") if isinstance(log, dict) else None
        gw_ttft = ttft.get("p95") if isinstance(ttft, dict) else None
        client = r.get("ttft_p95_ms")
        if client is not None and isinstance(gw_ttft, int | float):
            out.append(
                f"rep {r['rep']} (gateway): client TTFT p95 {client} ms, the gateway's own"
                f" {gw_ttft} ms (its log, exact): {float(client) - gw_ttft:.1f} ms between"
            )
    mean = attempt.get("means")
    if mean:
        out.append(
            "means (exact, not a cause): direct client TTFT {client} ms, the engine's TTFT"
            " {engine} ms, the direct min RTT {rtt} ms; client - engine - RTT = {rest} ms".format(
                **mean
            )
        )
    if attempt.get("misses"):
        out.extend(KNOWN_DIFFERENCES)
    return out


# ---------------------------------------------------------------------------- the gateway's log

# The gateway's per-request log line (`msg` "request"): `ts` at the settle, `latency_ms`
# and `ttft_ms` from M3 on; the upstream split from the connection-reuse release on
# (loom_gateway.proxy `_upstream_fields`). Read by name: a release without a field gives
# "not available" for it, never a failure.
LOG_FIELDS = (
    "ttft_ms",
    "latency_ms",
    "pre_dispatch_ms",
    "upstream_wait_ms",
    "upstream_headers_ms",
    "upstream_first_byte_ms",
    "upstream_first_token_ms",
    "first_token_sent_ms",
    "upstream_connect_ms",
    "upstream_min_rtt_us",
)
NOT_AVAILABLE = "not available"


def _ts(value: Any) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def gateway_log_split(
    lines: Iterable[str],
    *,
    model: str,
    stream: bool,
    window: tuple[dt.datetime, dt.datetime],
    rtt_sink: list[float] | None = None,
    first_byte_sink: dict[str, float] | None = None,
    settled_by: dt.datetime | None = None,
) -> dict[str, Any]:
    """Exact figures of the gateway's request lines for `model` whose request started
    (`ts` - `latency_ms`) inside `window` (and, with `settled_by`, settled by then): per
    field n, p50, p95, p99, mean, or "not available". Counts and numbers only: never a
    line, an id or an org. `rtt_sink`, when given, receives every such line's
    `upstream_min_rtt_us` in ms, streamed or not (the raw samples behind (c)'s RTT term;
    kept in memory, never in the report). `first_byte_sink`, when given, receives the
    `upstream_first_byte_ms` of every request line of `model` with this `stream`, by its
    `request_id`, whatever its times (rule c2 joins the client's rows to it; in memory,
    never in the report)."""
    values: dict[str, list[float]] = {f: [] for f in LOG_FIELDS}
    n = 0
    new_conn = 0
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if not isinstance(doc, dict) or doc.get("msg") != "request":
            continue
        if doc.get("model") != model:
            continue
        if first_byte_sink is not None and bool(doc.get("stream")) == stream:
            rid, fb = doc.get("request_id"), doc.get("upstream_first_byte_ms")
            if isinstance(rid, str) and isinstance(fb, int | float) and not isinstance(fb, bool):
                first_byte_sink[rid] = float(fb)
        end = _ts(doc.get("ts"))
        lat = doc.get("latency_ms")
        if end is None or not isinstance(lat, int | float):
            continue
        if settled_by is not None and end > settled_by:
            continue
        start = end - dt.timedelta(milliseconds=float(lat))
        if not window[0] <= start < window[1]:
            continue
        rtt = doc.get("upstream_min_rtt_us")
        if rtt_sink is not None and isinstance(rtt, int | float) and not isinstance(rtt, bool):
            rtt_sink.append(float(rtt) / 1000.0)
        if bool(doc.get("stream")) != stream:
            continue
        n += 1
        if doc.get("upstream_new_connection") is True:
            new_conn += 1
        for f in LOG_FIELDS:
            v = doc.get(f)
            if isinstance(v, int | float) and not isinstance(v, bool):
                values[f].append(float(v))
    out: dict[str, Any] = {"requests": n}
    for f, vals in values.items():
        out[f] = exact(vals) if vals else NOT_AVAILABLE
    out["upstream_new_connection"] = new_conn if values["upstream_headers_ms"] else NOT_AVAILABLE
    return out
