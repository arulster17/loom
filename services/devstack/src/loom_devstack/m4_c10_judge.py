"""C10's verdict (docs/phase1-m4-spec.md §4 C10, §5 "Load test", §9 Q3 and Q10): pure
functions of what an attempt measured, so the rules are tested without a run.

An attempt is 3 repetitions on each of two paths, on the same pod, interleaved in pairs
that send the same requests at the same times (`m4_items_load.C10_ORDER`):

- the gateway path: the Lab's requests through `http://gateway:8080/v1` (as before);
- the direct path: the same requests straight to the pod from the poolmgr container, with
  the manager's client certificate (`m4_c10_direct`).

Gates, with G and D the attempt's combined figures (bench `log_mean_ci`, geometric mean
over the 3 repetitions) on the gateway and direct paths:

- (c) the rule of §9 Q3, unchanged, on the gateway path: G TTFT p95 <= Lab high + R_hist
  + 10 ms (R_hist: the p95 of the gateway's RTT histogram over its windows, interpolated
  in its buckets, as before); G TPOT p95 <= Lab high; G tok/s >= Lab low; errors <= 1%.
- (a) the direct path against the Lab: D TTFT p95 <= Lab high + R_raw (R_raw: the exact
  p95 of the direct connections' kernel min RTT, the smaller of the per-request and the
  per-connection figure); D TPOT p95 <= Lab high; D tok/s >= Lab low; errors <= 1%.
- (b) the gateway's budget: G TTFT p95 <= D TTFT p95 + 10 ms.
- (r) connection reuse, per pair: the new gateway-to-pod connections in the gateway
  repetition's window exceed the direct repetition's by at most `reuse_slack` (both
  pools start cold: the direct generator is a new process, and a gateway repetition
  never follows another, so the gateway's 60 s idle pool has emptied but for the
  trickle's or the preflight's one connection; both see the same arrivals and keep idle
  connections 60 s).

A figure a like-for-like rule needs (a path's new connections, its loop lag or, on paid
runs, its cached prompt share) that is missing makes the attempt invalid (new-invalid),
never passes the rule.

Verdict, in this order (`verdict`): old-invalid -> "invalid"; (c) missed -> "miss";
new-invalid -> "invalid"; (r), (a) or (b) missed -> "miss"; else "pass". Old-invalid is
§5's rules on the gateway repetitions, unchanged. So a pass needs everything the old rule
needed on the same data, an attempt the old rule called invalid is invalid, and one it
called a miss is a miss: the reasons added for the direct path can never turn a miss
into a re-run. In the rehearsal (no Lab) only the error rates and (r) are gated; (b) is
recorded.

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

KNOWN_DIFFERENCES = (
    "known configuration differences, not measured causes:",
    "(a) adds mTLS, the pod proxy and the network round trip to the Lab's loopback;"
    " (b) adds the gateway",
    "the served engine adds --enable-prompt-tokens-details (plan §9)",
    "the gateway asks for usage on every chunk (continuous_usage_stats, plan §8); the direct"
    " path sends the same body",
)

RULES = {
    "c": "gateway TTFT p95 <= Lab high + RTT p95 (gateway histogram, interpolated) + 10 ms;"
    " gateway TPOT p95 <= Lab high; gateway tok/s >= Lab low; gateway errors <= 1%",
    "a": "direct TTFT p95 <= Lab high + RTT p95 (raw min_rtt, exact, the smaller of per"
    " request and per connection); direct TPOT p95 <= Lab high; direct tok/s >= Lab low;"
    " direct errors <= 1%",
    "b": f"gateway TTFT p95 <= direct TTFT p95 + {GATEWAY_BUDGET_MS:g} ms",
    "r": f"per pair: gateway new upstream connections in the window <= direct's +"
    f" max({REUSE_SLACK_MIN}, {REUSE_SLACK_FRACTION:g} x requests)",
    "order": "old-invalid > (c) miss > new-invalid > (r)/(a)/(b) miss > pass",
}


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
    lines: Iterable[str], *, model: str, stream: bool, window: tuple[dt.datetime, dt.datetime]
) -> dict[str, Any]:
    """Exact figures of the gateway's request lines for `model` whose request started
    (`ts` - `latency_ms`) inside `window`: per field n, p50, p95, p99, mean, or "not
    available". Counts and numbers only: never a line, an id or an org."""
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
        if doc.get("model") != model or bool(doc.get("stream")) != stream:
            continue
        end = _ts(doc.get("ts"))
        lat = doc.get("latency_ms")
        if end is None or not isinstance(lat, int | float):
            continue
        start = end - dt.timedelta(milliseconds=float(lat))
        if not window[0] <= start < window[1]:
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
