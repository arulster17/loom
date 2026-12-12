"""Summarise gateway-profile runs (`gwp_run.py run` output directories).

    python gwp_analyze.py OUT_DIR [OUT_DIR ...] [--json summary.json] [--md summary.md]

Per run: the gateway's own time per request from its log (unloaded baseline and the
measured window), the clients' TTFT and the time outside the pod round trip on both
paths, the gateway's event-loop lag and GC pauses, CPU from /proc, the py-spy profile's
top functions (self and total) and self time by package, and what happens at minute
boundaries and at metrics scrapes. Standard library only.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import datetime as dt
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

CLK_TCK = 100  # Linux USER_HZ


def pct(values: list[float], q: float) -> float | None:
    """Percentile with linear interpolation (numpy's default), q in 0-100."""
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q / 100
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def stats(values: list[float]) -> dict[str, Any]:
    vals = [x for x in values if x is not None]
    if not vals:
        return {"n": 0}
    r = lambda x: None if x is None else round(x, 3)  # noqa: E731
    return {
        "n": len(vals),
        "p50": r(pct(vals, 50)),
        "p95": r(pct(vals, 95)),
        "p99": r(pct(vals, 99)),
        "mean": r(statistics.fmean(vals)),
        "max": r(max(vals)),
    }


def load_json_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    return out


# ------------------------------------------------------------------------- gateway log


def gateway_requests(run: Path) -> list[dict[str, Any]]:
    out = []
    for m in load_json_lines(run / "gateway.log"):
        if m.get("msg") != "request" or not m.get("stream"):
            continue
        end = dt.datetime.fromisoformat(m["ts"]).timestamp()
        m["_start"] = end - m["latency_ms"] / 1000
        need = ("pre_dispatch_ms", "upstream_sent_ms", "upstream_wait_ms")
        need += ("upstream_first_token_ms", "first_token_sent_ms")
        if any(m.get(k) is None for k in need):
            m["_own"] = None
        else:
            m["_own"] = m["first_token_sent_ms"] - m["upstream_first_token_ms"]
            m["_relay"] = m["first_token_sent_ms"] - (
                m["upstream_sent_ms"] + m["upstream_wait_ms"] + m["upstream_first_token_ms"]
            )
        out.append(m)
    return out


def gateway_parts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if r["_own"] is not None]
    reused = [r for r in ok if not r.get("upstream_new_connection")]
    return {
        "requests": len(rows),
        "new_connections": sum(1 for r in rows if r.get("upstream_new_connection")),
        "own_ms (first_token_sent - upstream_first_token)": stats([r["_own"] for r in ok]),
        "own_ms reused connections": stats([r["_own"] for r in reused]),
        "pre_dispatch_ms": stats([r["pre_dispatch_ms"] for r in ok]),
        "upstream_wait_ms": stats([r["upstream_wait_ms"] for r in ok]),
        "relay_ms (first token read -> sent)": stats([r["_relay"] for r in ok]),
        "upstream_first_token_ms": stats([r["upstream_first_token_ms"] for r in ok]),
        "upstream_headers_ms": stats([r.get("upstream_headers_ms") for r in ok]),
        "upstream_min_rtt_ms": stats(
            [r["upstream_min_rtt_us"] / 1000 for r in ok if r.get("upstream_min_rtt_us")]
        ),
        "ttft_ms (gateway)": stats([r["first_token_sent_ms"] for r in ok]),
    }


# ------------------------------------------------------------------------- clients


def client_doc(run: Path, path: str) -> dict[str, Any] | None:
    p = run / f"client-{path}.json"
    return json.loads(p.read_text()) if p.exists() else None


def measured(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in doc["load"]["records"] if not r["warmup"]]


def join_gateway(
    records: list[dict[str, Any]], load_t0: float, gw: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Client record <-> gateway log line: same prompt and completion tokens (the stand-in
    engine reports the shape's), nearest start time (within 2 s)."""
    by_key: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for g in gw:
        by_key[(g["prompt_tokens"], g["completion_tokens"])].append(g)
    used: set[int] = set()
    pairs = []
    for r in records:
        cands = by_key.get((r.get("prompt_tokens"), r.get("completion_tokens")), [])
        start = load_t0 + r["sent_s"]
        best = min(
            (g for g in cands if id(g) not in used),
            key=lambda g: abs(g["_start"] - start),
            default=None,
        )
        if best is not None and abs(best["_start"] - start) < 2.0:
            used.add(id(best))
            pairs.append((r, best))
    return pairs


def client_summary(run: Path, gw: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path in ("gateway", "direct"):
        doc = client_doc(run, path)
        if doc is None:
            out[path] = None
            continue
        recs = measured(doc)
        ok = [r for r in recs if r["status"] == "ok" and r["ttft_ms"] is not None]
        s: dict[str, Any] = {
            "measured": len(recs),
            "ok": len(ok),
            "statuses": dict(Counter(r["status"] for r in recs)),
            "ttft_ms": stats([r["ttft_ms"] for r in ok]),
            "tpot_ms": stats([r["tpot_ms"] for r in ok if r["tpot_ms"] is not None]),
            "client_loop_lag_ms": doc["load"]["meta"].get("loop_lag_ms"),
            "client_saturated_count": doc["load"].get("client_saturated_count"),
            "connections": doc["load"]["meta"].get("connections"),
            "baseline_ttft_ms": stats(
                [r["ttft_ms"] for r in doc["baseline"] if r["ttft_ms"] is not None]
            ),
        }
        outside: list[float] = []
        pod: list[float] = []
        if path == "direct":
            samples = doc["load"].get("direct_samples") or {}
            for r in ok:
                smp = samples.get(str(r["i"]))
                if not smp or smp.get("first_byte_ms") is None:
                    continue
                start = smp["wire_ms"] if smp.get("wire_ms") is not None else smp["sent_ms"]
                rt = smp["first_byte_ms"] - start
                pod.append(rt)
                outside.append(r["ttft_ms"] - rt)
            s["join"] = f"{len(outside)} of {len(ok)} by shape index"
        else:
            pairs = join_gateway(ok, doc["load_t0_unix"], gw)
            parts = []
            for r, g in pairs:
                pod.append(g["upstream_first_token_ms"])
                outside.append(r["ttft_ms"] - g["upstream_first_token_ms"])
                if g["_own"] is not None:
                    parts.append(
                        {
                            "outside": outside[-1],
                            "pre_dispatch": g["pre_dispatch_ms"],
                            "sent_after_pre": g["upstream_sent_ms"] - g["pre_dispatch_ms"],
                            "wait": g["upstream_wait_ms"],
                            "relay": g["_relay"],
                            "client_and_gateway_edges": outside[-1] - g["_own"],
                            "new_connection": 1.0 if g.get("upstream_new_connection") else 0.0,
                        }
                    )
            s["join"] = f"{len(pairs)} of {len(ok)} by tokens and start time"
            cut = pct([p["outside"] for p in parts], 90)
            reused = [p for p in parts if not p["new_connection"]]
            cut_r = pct([p["outside"] for p in reused], 90)
            for name, rows in (
                ("all", parts),
                ("slowest 10% by outside_pod", [p for p in parts if cut and p["outside"] >= cut]),
                (
                    "slowest 10% of reused connections",
                    [p for p in reused if cut_r and p["outside"] >= cut_r],
                ),
            ):
                if rows:
                    s[f"outside_pod parts, mean ms, {name}"] = {
                        k: round(statistics.fmean(p[k] for p in rows), 3) for k in rows[0]
                    } | {"n": len(rows)}
        s["pod_round_trip_ms (wire -> first byte or token)"] = stats(pod)
        s["outside_pod_ms (client ttft - pod round trip)"] = stats(outside)
        out[path] = s
    g, d = out.get("gateway"), out.get("direct")
    if g and d and g["ttft_ms"].get("n") and d["ttft_ms"].get("n"):
        go = g["outside_pod_ms (client ttft - pod round trip)"]
        do = d["outside_pod_ms (client ttft - pod round trip)"]
        out["gateway_minus_direct"] = {
            "ttft_p95_ms (rule b form, one pair)": round(
                g["ttft_ms"]["p95"] - d["ttft_ms"]["p95"], 3
            ),
            "outside_pod_p95_ms (rule c2 form)": (
                round(go["p95"] - do["p95"], 3) if go.get("n") and do.get("n") else None
            ),
            "outside_pod_mean_ms": (
                round(go["mean"] - do["mean"], 3) if go.get("n") and do.get("n") else None
            ),
        }
    return out


# ------------------------------------------------------------------------- loop lag, GC


def lag_lines(run: Path) -> tuple[list[tuple[float, float, float]], list[tuple[float, int, float]]]:
    lags, gcs = [], []
    p = run / "gateway-lag.txt"
    if not p.exists():
        return lags, gcs
    for line in p.read_text().splitlines():
        f = line.split()
        if f[:1] == ["lag"] and len(f) == 4:
            lags.append((float(f[1]), float(f[2]), float(f[3])))
        elif f[:1] == ["gc"] and len(f) >= 4:
            gcs.append((float(f[1]), int(f[2]), float(f[3])))
    return lags, gcs


def lag_summary(
    lags: list[tuple[float, float, float]], gcs: list[tuple[float, int, float]], w: tuple
) -> dict[str, Any]:
    inside = [x for x in lags if w[0] <= x[0] < w[1]]
    vals = [x[1] for x in inside]
    busy = [x for x in inside if x[1] >= 5]
    g = [x for x in gcs if w[0] <= x[0] < w[1]]
    by_gen: dict[str, Any] = {}
    for gen in (0, 1, 2):
        pauses = [x[2] for x in g if x[1] == gen]
        if pauses:
            by_gen[str(gen)] = {
                "count": len(pauses),
                "total_ms": round(sum(pauses), 1),
                "max_ms": round(max(pauses), 3),
            }
    return {
        "lag_ms": stats(vals),
        "ticks_over_5ms": len(busy),
        "of_those_loop_thread_busy (cpu >= 0.8 x (100 ms + lag))": sum(
            1 for x in busy if x[2] >= 0.8 * (100 + x[1])
        ),
        "of_those_not_running (cpu < 0.5 x (100 ms + lag))": sum(
            1 for x in busy if x[2] < 0.5 * (100 + x[1])
        ),
        "loop_thread_cpu_pct": (
            round(sum(x[2] for x in inside) / (len(inside) * 100 + sum(vals)) * 100, 1)
            if inside
            else None
        ),
        "gc": by_gen,
    }


def minute_marks(
    lags: list[tuple[float, float, float]],
    gw: list[dict[str, Any]],
    scrapes: list[dict[str, Any]],
    w: tuple,
) -> dict[str, Any]:
    inside = [x for x in lags if w[0] <= x[0] < w[1]]
    rows = [r for r in gw if w[0] <= r["_start"] < w[1]]
    by5: dict[int, list[float]] = defaultdict(list)
    for x in inside:
        by5[int((x[0] % 60) // 5) * 5].append(x[1])
    slow_pre = [r for r in rows if (r.get("pre_dispatch_ms") or 0) > 25]
    slow_by5 = Counter(int((r["_start"] % 60) // 5) * 5 for r in slow_pre)
    all_by5 = Counter(int((r["_start"] % 60) // 5) * 5 for r in rows)
    times = [x[0] for x in inside]

    def lag_near(t0: float, t1: float) -> float | None:
        i = bisect.bisect_left(times, t0 - 0.1)
        vals = [inside[j][1] for j in range(i, len(inside)) if inside[j][0] <= t1]
        return max(vals) if vals else None

    sc: dict[str, list[float]] = defaultdict(list)
    sc_ms: dict[str, list[float]] = defaultdict(list)
    for s in scrapes:
        if not (w[0] <= s["start"] < w[1]):
            continue
        v = lag_near(s["start"], s["start"] + (s["ms"] or 0) / 1000 + 0.1)
        if v is not None:
            sc[s["which"]].append(v)
        sc_ms[s["which"]].append(s["ms"])
    # :00 of even minutes (a CloudWatch-like scrape) and of odd minutes (none).
    marks: dict[str, list[float]] = {"even (scraped)": [], "odd (not scraped)": []}
    for m in range(int(w[0] // 60) + 1, int(w[1] // 60) + 1):
        v = lag_near(m * 60, m * 60 + 1.0)
        if v is not None:
            marks["even (scraped)" if m % 2 == 0 else "odd (not scraped)"].append(v)
    scrape_bytes = [s["bytes"] for s in scrapes if s.get("bytes")]
    return {
        "lag_max_ms_by_5s_of_minute": {k: round(max(v), 3) for k, v in sorted(by5.items())},
        "lag_p99_ms_by_5s_of_minute": {
            k: round(pct(v, 99) or 0, 3) for k, v in sorted(by5.items())
        },
        "pre_dispatch_over_25ms": {
            "count": len(slow_pre),
            "of_requests": len(rows),
            "by_5s_of_minute": {k: [slow_by5.get(k, 0), all_by5[k]] for k in sorted(all_by5)},
        },
        "max_lag_ms_during_scrape": {k: stats(v) for k, v in sc.items()},
        "scrape_ms": {k: stats(v) for k, v in sc_ms.items()},
        "scrape_bytes": stats([float(b) for b in scrape_bytes]),
        "max_lag_ms_in_first_second_of_minute": {k: v for k, v in marks.items()},
        "lag_ms_all_ticks": stats([x[1] for x in inside]),
    }


# ------------------------------------------------------------------------- /proc


def proc_summary(run: Path, w: tuple, box: list[str]) -> dict[str, Any]:
    rows = [r for r in load_json_lines(run / "proc.jsonl") if w[0] <= r["t"] <= w[1]]
    if len(rows) < 2:
        return {}
    a, b = rows[0], rows[-1]
    secs = b["t"] - a["t"]
    out: dict[str, Any] = {"seconds": round(secs, 1)}
    if a.get("gw") and b.get("gw"):
        out["gateway_cpu_pct_of_one_cpu"] = round(
            (sum(b["gw"]) - sum(a["gw"])) / CLK_TCK / secs * 100, 1
        )
    threads: dict[str, float] = defaultdict(float)
    for tid, (comm, tb) in b["threads"].items():
        ta = a["threads"].get(tid)
        base = sum(ta[1]) if ta and ta[1] else 0
        if tb:
            threads[f"{comm} ({tid})"] += (sum(tb) - base) / CLK_TCK / secs * 100
    out["gateway_threads_cpu_pct"] = {
        k: round(v, 1) for k, v in sorted(threads.items(), key=lambda kv: -kv[1]) if v >= 0.5
    }
    cpus = {}
    for name, vb in b["cpus"].items():
        va = a["cpus"].get(name)
        if not va:
            continue
        d = [y - x for x, y in zip(va, vb, strict=False)]
        total = sum(d) or 1
        idle = d[3] + d[4]
        cpus[name] = {
            "busy_pct": round((total - idle) / total * 100, 1),
            "steal_pct": round(d[7] / total * 100, 2) if len(d) > 7 else None,
        }
    out["cpus"] = cpus
    if box:
        busy = [cpus[f"cpu{c}"]["busy_pct"] for c in box if f"cpu{c}" in cpus]
        out["box_cpus_busy_pct_sum_of_200"] = round(sum(busy), 1)
    return out


# ------------------------------------------------------------------------- py-spy


_LINE = re.compile(r":\d+\)$")


def frame_file(frame: str) -> str:
    """The file of a py-spy frame `func (file)` (line numbers already removed), `/` only."""
    m = re.search(r"\(([^()]*)\)$", frame)
    return (m.group(1) if m else "").replace("\\", "/")


def is_stdlib_ssl(path: str) -> bool:
    """py-spy writes the standard library's ssl module as `ssl.py`, with no directory, so
    a test for `/ssl.py` misses it (the path-match miss in the first `layers.py`)."""
    return path == "ssl.py" or path.endswith("/ssl.py")


def package(frame: str) -> str:
    m = re.search(r"\(([^()]*)\)$", frame)
    f = (m.group(1) if m else frame).replace("\\", "/")
    if is_stdlib_ssl(f):
        return "ssl"
    for key, name in (
        ("loom_gateway", "loom_gateway"),
        ("loom_platform", "loom_platform"),
        ("httpcore", "httpcore"),
        ("httpx", "httpx"),
        ("h11", "h11"),
        ("uvicorn", "uvicorn"),
        ("starlette", "starlette"),
        ("fastapi", "fastapi"),
        ("redis", "redis-py"),
        ("psycopg", "psycopg"),
        ("prometheus_client", "prometheus_client"),
        ("anyio", "anyio"),
        ("pydantic", "pydantic"),
        ("asyncio", "asyncio"),
        ("uvloop", "uvloop"),
        ("json", "json"),
        ("logging", "logging"),
        ("socketserver", "http.server"),
        ("http/server", "http.server"),
        ("threading", "threading"),
        ("gwp_", "profile harness"),
    ):
        if key in f:
            return name
    return f.rsplit("/", 1)[-1] or "other"


# Layers of the gateway's relay stack, tested innermost frame first: each sample goes to
# the layer of the innermost frame that names one (results.md section 6). Each test gets
# the frame's function and its file.
LAYERS: tuple[tuple[str, Any], ...] = (
    ("event loop C code (uvloop; attributed to Runner.run)",
     lambda fn, f: fn.startswith("Runner.run")),
    ("asyncio Python (tasks, Event, queues)", lambda fn, f: "asyncio/" in f),
    ("TLS in Python (ssl.SSLObject, anyio TLSStream)",
     lambda fn, f: is_stdlib_ssl(f) or "anyio/streams/tls.py" in f),
    ("anyio (sockets, cancel scopes, timeouts)", lambda fn, f: "anyio/" in f),
    ("upstream HTTP/1.1 (httpcore, h11, httpx)",
     lambda fn, f: any(k in f for k in ("httpcore/", "h11/", "httpx/"))),
    ("gateway SSE parse and rewrite (sse.py, json)",
     lambda fn, f: "loom_gateway/sse.py" in f or "json/" in f),
    ("gateway stream relay (proxy.py, routing.py, upstream_timing.py)",
     lambda fn, f: any(
         k in f for k in ("loom_gateway/proxy.py", "loom_gateway/routing.py",
                          "loom_gateway/upstream_timing.py")
     )),
    ("downstream send (uvicorn, starlette, fastapi)",
     lambda fn, f: any(k in f for k in ("uvicorn/", "starlette/", "fastapi/"))),
    ("metrics (prometheus_client)", lambda fn, f: "prometheus_client/" in f),
    ("redis-py, psycopg", lambda fn, f: "redis/" in f or "psycopg" in f),
    ("logging", lambda fn, f: "logging/" in f),
    ("other gateway code", lambda fn, f: "loom_" in f),
)  # fmt: skip


def layer_of(names: list[str]) -> str | None:
    for frame in reversed(names):
        fn, f = frame.split(" (", 1)[0], frame_file(frame)
        for name, test in LAYERS:
            if test(fn, f):
                return name
    return None


def spy_errors(run: Path) -> dict[str, Any]:
    """py-spy's own count of samples and failed reads (`--nonblocking`: a read fails when
    the stack changes under it). The failed share is missing from every profile share."""
    p = run / "py-spy.log"
    if not p.exists():
        return {}
    m = re.findall(r"Samples: (\d+) Errors: (\d+)", p.read_text(errors="replace"))
    if not m:
        return {}
    samples, errors = int(m[-1][0]), int(m[-1][1])
    total = samples + errors
    return {
        "samples": samples,
        "errors": errors,
        "error_pct_of_attempts": round(errors / total * 100, 1) if total else None,
    }


def spy_summary(run: Path, top: int = 25) -> dict[str, Any]:
    p = run / "gateway-spy.raw.txt"
    if not p.exists():
        return {}
    self_c: Counter[str] = Counter()
    total_c: Counter[str] = Counter()
    pkg_self: Counter[str] = Counter()
    thread_c: Counter[str] = Counter()
    loop_self: Counter[str] = Counter()
    layer_c: Counter[str] = Counter()
    other_c: Counter[str] = Counter()
    n = 0
    threads_total: dict[str, Counter[str]] = defaultdict(Counter)
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        stack, _, count_s = line.rpartition(" ")
        if not stack or not count_s.isdigit():
            continue
        count = int(count_s)
        frames = stack.split(";")
        thread = frames[0] if frames[0].startswith(("thread", "process")) else "?"
        frames = [f for f in frames if not f.startswith(("thread (", "process "))]
        if not frames:
            continue
        n += count
        thread_c[thread] += count
        names = [_LINE.sub(")", f) for f in frames]
        self_c[names[-1]] += count
        pkg_self[package(names[-1])] += count
        layer = layer_of(names)
        layer_c[layer or "other (no frame named a layer)"] += count
        if layer is None:
            other_c[names[-1]] += count
        for name in set(names):
            total_c[name] += count
            threads_total[thread][name] += count
        if any("uvicorn" in f or "loom_gateway" in f or "asyncio" in f for f in names):
            loop_self[package(names[-1])] += count

    def table(c: Counter[str]) -> list[list[Any]]:
        return [[k, v, round(v / n * 100, 1)] for k, v in c.most_common(top)]

    return {
        "samples": n,
        "threads": {k: [v, round(v / n * 100, 1)] for k, v in thread_c.most_common()},
        "top_self": table(self_c),
        "top_total": table(total_c),
        "self_by_package": table(pkg_self),
        "self_by_layer": table(layer_c),
        "other_layer_top_self": table(other_c)[:10],
        "py_spy_log": spy_errors(run),
    }


# ------------------------------------------------------------------------- one run


def analyze(run: Path) -> dict[str, Any]:
    meta = json.loads((run / "meta.json").read_text()) if (run / "meta.json").exists() else {}
    gw = gateway_requests(run)
    gdoc = client_doc(run, "gateway")
    lags, gcs = lag_lines(run)
    scrapes = load_json_lines(run / "scrapes.jsonl")
    out: dict[str, Any] = {"run": run.name, "meta": meta}
    if gdoc is None:
        out["error"] = "no gateway client output"
        return out
    shape = json.loads(Path(__file__).with_name("shape_c10_8b_rep2.json").read_text())
    t0 = gdoc["load_t0_unix"]
    window = (t0 + shape["warmup_s"], t0 + shape["duration_s"])
    base = (gdoc["baseline_t0_unix"], t0)
    base_rows = [r for r in gw if base[0] <= r["_start"] < base[1]]
    load_rows = [r for r in gw if window[0] <= r["_start"] < window[1]]
    box = (meta.get("box_cpus") or "").split(",") if meta.get("box_cpus") else []
    out["gateway_log"] = {
        "baseline (one stream at a time)": gateway_parts(base_rows),
        "load (measured window)": gateway_parts(load_rows),
    }
    out["clients"] = client_summary(run, gw)
    out["loop"] = {
        "baseline": lag_summary(lags, gcs, base),
        "load": lag_summary(lags, gcs, window),
    }
    out["minute_marks"] = minute_marks(lags, gw, scrapes, window)
    out["proc"] = {
        "load": proc_summary(run, window, box),
        "baseline": proc_summary(run, base, box),
    }
    out["spy"] = spy_summary(run)
    return out


def fmt(v: Any) -> str:
    if isinstance(v, dict) and "p50" in v:
        return f"n {v['n']}, p50 {v['p50']}, p95 {v['p95']}, p99 {v['p99']}, max {v['max']}"
    return json.dumps(v)


def markdown(results: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for r in results:
        m = r.get("meta", {})
        lines += [
            f"## {r['run']}",
            "",
            f"setting {m.get('setting')}, machine {m.get('machine')}, cpus {m.get('nproc')}, "
            f"model {m.get('cpu_model')}, netem {m.get('netem')}, py-spy {m.get('py_spy')}",
            "",
        ]
        if "error" in r:
            lines += [r["error"], ""]
            continue
        for phase, parts in r["gateway_log"].items():
            lines.append(f"### gateway log, {phase}")
            lines += [f"- {k}: {fmt(v)}" for k, v in parts.items()]
            lines.append("")
        lines.append("### clients")
        for k, v in r["clients"].items():
            lines.append(f"- {k}: {json.dumps(v)}")
        lines += ["", "### loop", f"- baseline: {json.dumps(r['loop']['baseline'])}"]
        lines += [f"- load: {json.dumps(r['loop']['load'])}", "", "### minute marks"]
        lines += [f"- {k}: {json.dumps(v)}" for k, v in r["minute_marks"].items()]
        lines += ["", "### /proc", f"- load: {json.dumps(r['proc']['load'])}", ""]
        spy = r.get("spy") or {}
        if spy:
            lines += [f"### py-spy ({spy['samples']} samples)", ""]
            lines.append(f"threads: {json.dumps(spy['threads'])}")
            lines.append(f"py-spy log: {json.dumps(spy.get('py_spy_log'))}")
            for key in (
                "self_by_layer",
                "other_layer_top_self",
                "self_by_package",
                "top_self",
                "top_total",
            ):
                lines += ["", f"{key}:", ""]
                lines += [f"- {pct_:5.1f}%  {name}" for name, _, pct_ in spy[key]]
            lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("runs", nargs="+", type=Path)
    p.add_argument("--json", type=Path)
    p.add_argument("--md", type=Path)
    args = p.parse_args()
    results = [analyze(r) for r in args.runs]
    if args.json:
        args.json.write_text(json.dumps(results, indent=1))
    text = markdown(results)
    if args.md:
        args.md.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
