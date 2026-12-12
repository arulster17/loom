"""A/B of two gateways in one job on one runner (measurement only; nothing here is a test
or a gate). See README.md in this directory.

    python gwp_ab.py run --setting pinned-burn-2x --dir D --out-root OUT \\
        --pg-server postgresql://loom:loom@127.0.0.1:5432 \\
        --base-python base/.venv/bin/python --candidate-python cand/.venv/bin/python \\
        [--pin] [--spy PATH] [--burn 0.25] [--scale 2] [--netem-ms 17]
    python gwp_ab.py summary --info ab-info.json --out-root OUT --json ab.json --md ab.md

`run` runs `gwp_run.py run` once per entry of ORDER (base, candidate, candidate, base), so
a drift that is linear in time cancels in each side's mean. Only the gateway's interpreter
differs between the runs; this harness, the pod, the clients, Redis and Postgres are the
same. Each run writes `OUT/<setting>/<n>-<side>/`. A failed run does not stop the others;
`run` exits 1 at the end if any failed.

`summary` analyses every run (`gwp_analyze.analyze`), checks that each is valid, and
prints per setting: each run's numbers, each side's mean, candidate minus base, and the
A/A noise (the second base run minus the first; the second candidate run minus the
first). The target of results.md section 9 is judged only at pinned-burn-2x on a Neoverse
N2 runner: "met" only when every run is valid and every candidate run's c2-form gap is at
most 5.0 ms. Exit 1 when any run is invalid or missing. The runner type never fails it.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

import gwp_analyze as an

HERE = Path(__file__).resolve().parent
ORDER = ("base", "candidate", "candidate", "base")
TARGET_SETTING = "pinned-burn-2x"
TARGET_C2_MS = 5.0
TARGET_CPU_PART = "0xd49"  # Neoverse N2
CPU_PARTS = {
    "0xd0c": "Neoverse N1",
    "0xd40": "Neoverse V1",
    "0xd49": "Neoverse N2",
    "0xd4f": "Neoverse V2",
    "0xd84": "Neoverse V3",
    "0xd8e": "Neoverse N3",
}

# (key, label). Every value is from the measured window of the gateway path unless its
# label says otherwise.
METRICS: tuple[tuple[str, str], ...] = (
    ("gateway_cpu_pct", "gateway CPU, % of one core"),
    ("box_cpus_busy_pct", "CPUs 0-1 busy, % of 200 (pinned settings)"),
    ("own_reused_p50", "own time p50, reused connections (ms)"),
    ("own_reused_p95", "own time p95, reused connections (ms)"),
    ("relay_p50", "relay p50, first token read to sent (ms)"),
    ("outside_gateway_p95", "outside the pod p95, gateway path (ms)"),
    ("outside_direct_p95", "outside the pod p95, direct path (ms)"),
    ("c2_gap", "c2 form: outside-pod p95, gateway minus direct (ms)"),
    ("b_gap", "(b) form: TTFT p95, gateway minus direct, one pair (ms)"),
    ("lag_p50", "loop lag p50 (ms)"),
    ("lag_p95", "loop lag p95 (ms)"),
    ("lag_max", "loop lag max (ms)"),
    ("gc2_count_window", "gen-2 GCs in the window"),
    ("gc2_max_window", "longest gen-2 GC in the window (ms)"),
    ("gc2_count_life", "gen-2 GCs, whole gateway process"),
    ("gc2_max_life", "longest gen-2 GC, whole gateway process (ms)"),
    ("spy_error_pct", "py-spy failed reads, % of attempts"),
    ("client_lag_p99_gateway", "client loop lag p99, gateway path (ms)"),
    ("client_lag_max_gateway", "client loop lag max, gateway path (ms)"),
    ("client_lag_p99_direct", "client loop lag p99, direct path (ms)"),
    ("requests_measured", "requests in the window, gateway path"),
    ("calib_kops", "speed probe, CPUs 0-1, before and after the run (k ops/s, higher = faster)"),
)
CALIB_CPUS = ("0", "1")


# ------------------------------------------------------------------------------ run


def db_name(setting: str, n: int) -> str:
    return f"loom_gwp_{setting.replace('-', '_')}_{n}"


def run(args: argparse.Namespace) -> int:
    root: Path = args.out_root / args.setting
    root.mkdir(parents=True, exist_ok=True)
    pythons = {"base": args.base_python, "candidate": args.candidate_python}
    shas = {"base": args.base_sha, "candidate": args.candidate_sha}
    failed = []
    for n, side in enumerate(ORDER, 1):
        out = root / f"{n}-{side}"
        argv = [
            sys.executable, str(HERE / "gwp_run.py"), "run", "--dir", str(args.dir),
            "--out", str(out), "--setting", args.setting,
            "--pg-url", f"{args.pg_server.rstrip('/')}/{db_name(args.setting, n)}",
            "--redis-port", str(args.redis_port), "--burn", str(args.burn),
            "--netem-ms", str(args.netem_ms), "--scale", str(args.scale),
            "--gateway-python", pythons[side], "--side", side, "--order", str(n),
        ]  # fmt: skip
        if shas[side]:
            argv += ["--code-sha", shas[side]]
        if args.pin:
            argv.append("--pin")
        if args.spy:
            argv += ["--spy", args.spy]
        print(f"== {args.setting}: run {n} of {len(ORDER)}, {side}", flush=True)
        out.mkdir(parents=True, exist_ok=True)
        calib: dict[str, Any] = {"before": calibrate()}
        code = subprocess.run(argv).returncode
        calib["after"] = calibrate()
        (out / "calib.json").write_text(json.dumps(calib, indent=1))
        if code != 0:
            print(f"run {n} ({side}) exited {code}", flush=True)
            failed.append(n)
    return 1 if failed else 0


def calibrate() -> dict[str, Any]:
    """gwp_calib.py on each of the gateway's CPUs, with this interpreter (the same for
    every run of the job). A failed probe is recorded as its error, never as a number."""
    res: dict[str, Any] = {}
    for cpu in CALIB_CPUS:
        argv = ["taskset", "-c", cpu, sys.executable, str(HERE / "gwp_calib.py")]
        p = subprocess.run(argv, capture_output=True, text=True)
        try:
            res[cpu] = json.loads(p.stdout) if p.returncode == 0 else {"error": p.stderr[-500:]}
        except ValueError:
            res[cpu] = {"error": f"not JSON: {p.stdout[-200:]!r}"}
    return res


def calib_kops(run_dir: Path) -> float | None:
    """Mean of the probe's medians, CPUs 0 and 1, before and after; n/a if any failed."""
    try:
        c = json.loads((run_dir / "calib.json").read_text())
        vals = [
            c[when][cpu]["median_kops_per_s"] for when in ("before", "after") for cpu in CALIB_CPUS
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return round(statistics.fmean(vals), 2)


# ------------------------------------------------------------------------------ summary


def _get(d: Any, *keys: str) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def metrics(run_dir: Path, r: dict[str, Any]) -> dict[str, float | None]:
    load = _get(r, "gateway_log", "load (measured window)") or {}
    gw = _get(r, "clients", "gateway") or {}
    di = _get(r, "clients", "direct") or {}
    diff = _get(r, "clients", "gateway_minus_direct") or {}
    loop = _get(r, "loop", "load") or {}
    proc = _get(r, "proc", "load") or {}
    gc2 = _get(loop, "gc", "2") or {}
    _, gcs = an.lag_lines(run_dir)
    life = [g[2] for g in gcs if g[1] == 2]
    outside = "outside_pod_ms (client ttft - pod round trip)"
    return {
        "gateway_cpu_pct": proc.get("gateway_cpu_pct_of_one_cpu"),
        "box_cpus_busy_pct": proc.get("box_cpus_busy_pct_sum_of_200"),
        "own_reused_p50": _get(load, "own_ms reused connections", "p50"),
        "own_reused_p95": _get(load, "own_ms reused connections", "p95"),
        "relay_p50": _get(load, "relay_ms (first token read -> sent)", "p50"),
        "outside_gateway_p95": _get(gw, outside, "p95"),
        "outside_direct_p95": _get(di, outside, "p95"),
        "c2_gap": diff.get("outside_pod_p95_ms (rule c2 form)"),
        "b_gap": diff.get("ttft_p95_ms (rule b form, one pair)"),
        "lag_p50": _get(loop, "lag_ms", "p50"),
        "lag_p95": _get(loop, "lag_ms", "p95"),
        "lag_max": _get(loop, "lag_ms", "max"),
        "gc2_count_window": float(gc2.get("count", 0)) if loop else None,
        "gc2_max_window": gc2.get("max_ms", 0.0) if loop else None,
        "gc2_count_life": float(len(life)) if gcs else None,
        "gc2_max_life": round(max(life), 3) if life else (0.0 if gcs else None),
        "spy_error_pct": _get(r, "spy", "py_spy_log", "error_pct_of_attempts"),
        "client_lag_p99_gateway": _get(gw, "client_loop_lag_ms", "p99"),
        "client_lag_max_gateway": _get(gw, "client_loop_lag_ms", "max"),
        "client_lag_p99_direct": _get(di, "client_loop_lag_ms", "p99"),
        "requests_measured": float(gw["measured"]) if gw.get("measured") is not None else None,
        "calib_kops": calib_kops(run_dir),
    }


def layers(r: dict[str, Any]) -> dict[str, float]:
    return {name: share for name, _, share in (_get(r, "spy", "self_by_layer") or [])}


def problems(r: dict[str, Any], tree: str | None) -> list[str]:
    """Why a run is not a valid measurement (empty: valid)."""
    out: list[str] = []
    if "error" in r:
        return [r["error"]]
    meta = r.get("meta") or {}
    if not meta:
        return ["no meta.json"]
    if not str(meta.get("netem", "")).startswith("applied"):
        out.append(f"netem not applied: {meta.get('netem')}")
    for path in ("gateway", "direct"):
        ph = _get(meta, "phases", path) or {}
        if ph.get("client_exit") != 0:
            out.append(f"{path} client exit {ph.get('client_exit')}")
        if ph.get("killed"):
            out.append(f"{path} client killed at its time limit")
        c = _get(r, "clients", path)
        if not c:
            out.append(f"no {path} client output")
            continue
        if not c.get("measured") or c.get("ok") != c.get("measured"):
            out.append(f"{path}: {c.get('ok')} ok of {c.get('measured')} ({c.get('statuses')})")
        join = str(c.get("join", ""))
        parts = join.split(" ", 3)
        if len(parts) < 3 or parts[0] != parts[2]:
            out.append(f"{path} join incomplete: {join}")
    if meta.get("spy") and _get(meta, "phases", "gateway", "spy_exit") != 0:
        out.append(f"py-spy exit {_get(meta, 'phases', 'gateway', 'spy_exit')}")
    gw_file = str(_get(meta, "gateway_identity", "loom_gateway") or "")
    if tree and not gw_file.startswith(tree.rstrip("/") + "/"):
        out.append(f"gateway imported from {gw_file or '?'}, not from {tree}")
    if _get(r, "proc", "load", "gateway_cpu_pct_of_one_cpu") is None:
        out.append("no /proc samples in the window")
    return out


def cpu_of(metas: list[dict[str, Any]]) -> dict[str, Any]:
    parts = sorted({p for m in metas for p in (m.get("cpu_model") or []) if p.startswith("0xd")})
    names = [CPU_PARTS.get(p, f"unknown part {p}") for p in parts]
    return {
        "cpu_parts": parts,
        "cpu_names": names,
        "comparable_to_target": parts == [TARGET_CPU_PART],
    }


def _mean(vals: list[float | None]) -> float | None:
    v = [x for x in vals if x is not None]
    return round(statistics.fmean(v), 3) if len(v) == len(vals) and v else None


def _sub(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else round(a - b, 3)


def setting_summary(root: Path, info: dict[str, Any]) -> dict[str, Any]:
    trees = {"base": info.get("base_dir"), "candidate": info.get("candidate_dir")}
    runs: list[dict[str, Any]] = []
    for n, side in enumerate(ORDER, 1):
        d = root / f"{n}-{side}"
        if not (d / "meta.json").exists():
            missing = ["missing (no meta.json)"]
            runs.append(
                {"order": n, "side": side, "valid": False, "problems": missing, "metrics": {}}
                | {"layers": {}}
            )
            continue
        r = an.analyze(d)
        bad = problems(r, trees[side])
        runs.append({
            "order": n, "side": side, "valid": not bad, "problems": bad,
            "metrics": metrics(d, r), "layers": layers(r),
            "gateway_identity": _get(r, "meta", "gateway_identity"),
            "code_sha": _get(r, "meta", "code_sha"), "meta": r.get("meta"),
        })  # fmt: skip
    by_side: dict[str, list[dict[str, Any]]] = {"base": [], "candidate": []}
    for x in runs:
        by_side[x["side"]].append(x)
    means: dict[str, dict[str, float | None]] = {}
    layer_means: dict[str, dict[str, float | None]] = {}
    for side, xs in by_side.items():
        means[side] = {k: _mean([x["metrics"].get(k) for x in xs]) for k, _ in METRICS}
        names = sorted({name for x in xs for name in x["layers"]})
        layer_means[side] = {  # a run without a profile makes its side's mean n/a
            n: _mean([x["layers"].get(n, 0.0) if x["layers"] else None for x in xs]) for n in names
        }
    b, c = by_side["base"], by_side["candidate"]
    out: dict[str, Any] = {
        "runs": [{k: v for k, v in x.items() if k != "meta"} for x in runs],
        "all_valid": all(x["valid"] for x in runs),
        "base_mean": means["base"],
        "candidate_mean": means["candidate"],
        "candidate_minus_base": {
            k: _sub(means["candidate"][k], means["base"][k]) for k, _ in METRICS
        },
        "aa_base_run2_minus_run1": (
            {k: _sub(b[1]["metrics"].get(k), b[0]["metrics"].get(k)) for k, _ in METRICS}
            if len(b) == 2 and b[0]["metrics"] and b[1]["metrics"]
            else None
        ),
        "candidate_run2_minus_run1": (
            {k: _sub(c[1]["metrics"].get(k), c[0]["metrics"].get(k)) for k, _ in METRICS}
            if len(c) == 2 and c[0]["metrics"] and c[1]["metrics"]
            else None
        ),
        "layers_base_mean": layer_means["base"],
        "layers_candidate_mean": layer_means["candidate"],
        "cpu": cpu_of([x["meta"] for x in runs if x.get("meta")]),
    }
    out["target"] = target(root.name, out)
    return out


def target(setting: str, s: dict[str, Any]) -> dict[str, Any]:
    rule = (
        f"c2-form gap at most {TARGET_C2_MS} ms in every candidate run, at {TARGET_SETTING} "
        "on a Neoverse N2 runner, every run of the job valid (results.md section 9)"
    )
    if setting != TARGET_SETTING:
        return {"rule": rule, "verdict": "not judged at this setting (reported only)"}
    gaps = [x["metrics"].get("c2_gap") for x in s["runs"] if x["side"] == "candidate"]
    if not s["all_valid"] or any(g is None for g in gaps):
        verdict = "INVALID: a run is invalid or missing, so no verdict"
    elif not s["cpu"]["comparable_to_target"]:
        verdict = "not comparable to the target: the runner is not Neoverse N2"
    elif all(g is not None and g <= TARGET_C2_MS for g in gaps):
        verdict = "met"
    else:
        verdict = "NOT met"
    return {"rule": rule, "candidate_c2_gaps": gaps, "verdict": verdict}


def _f(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def markdown(doc: dict[str, Any]) -> str:
    info = doc["info"]
    lines = ["# Gateway A/B (gw-profile)", ""]
    lines += [
        f"- Kind: **{info['kind']}**",
        f"- Candidate: {info.get('candidate_sha')} ({info.get('candidate_desc')})",
        f"- Base: {info.get('base_sha')} (ref `{info.get('base_ref')}`: "
        f"{info.get('base_how') or '?'})",
        f"- Harness (scripts/gw_profile) from: {info.get('candidate_sha')}",
        f"- Event: {info.get('event')}; run {info.get('run_url')}",
        f"- Runner CPU (lscpu, /proc/cpuinfo): {info.get('runner_cpu_model_name') or '?'} "
        f"(part {info.get('runner_cpu_part') or '?'})",
        f"- Order in this job: {', '.join(ORDER)}",
    ]
    gw_files = info.get("gateway_files_differ") or []
    other = [f for f in info.get("installed_files_differ") or [] if f not in gw_files]
    if gw_files:
        lines.append(f"- Gateway files that differ ({len(gw_files)}): " + ", ".join(gw_files))
    if other:
        shown = ", ".join(other[:20]) + (f", and {len(other) - 20} more" if len(other) > 20 else "")
        lines.append(f"- Other installed files that differ ({len(other)}): {shown}")
    lines.append("")
    for setting, s in doc["settings"].items():
        cpu = s["cpu"]
        lines += [f"## {setting}", ""]
        lines.append(
            f"- Runner CPU: {', '.join(cpu['cpu_names']) or 'unknown'} "
            f"(parts {', '.join(cpu['cpu_parts']) or '?'})"
            + ("" if cpu["comparable_to_target"] else ": **not comparable to the target**")
        )
        lines.append(f"- Target: {s['target']['rule']}. Verdict: **{s['target']['verdict']}**")
        for x in s["runs"]:
            state = "valid" if x["valid"] else "INVALID: " + "; ".join(x["problems"])
            lines.append(f"- Run {x['order']} ({x['side']}, {x.get('code_sha') or '?'}): {state}")
        lines.append("")
        head = [f"#{x['order']} {x['side'][:4]}" for x in s["runs"]]
        lines.append(
            "| Metric | " + " | ".join(head) + " | base mean | cand mean | cand - base "
            "| A/A: base #4 - #1 | cand #3 - #2 |"
        )
        lines.append("|---" * (len(head) + 6) + "|")
        aa = s.get("aa_base_run2_minus_run1") or {}
        cc = s.get("candidate_run2_minus_run1") or {}
        for k, label in METRICS:
            row = [label] + [_f(x["metrics"].get(k)) for x in s["runs"]]
            row += [_f(s["base_mean"][k]), _f(s["candidate_mean"][k])]
            row += [_f(s["candidate_minus_base"][k]), _f(aa.get(k)), _f(cc.get(k))]
            lines.append("| " + " | ".join(row) + " |")
        lines += ["", "py-spy self time by layer, % of read samples (side means):", ""]
        lines += ["| Layer | base | cand | cand - base |", "|---|---|---|---|"]
        lb, lc = s["layers_base_mean"], s["layers_candidate_mean"]
        for name in sorted(set(lb) | set(lc), key=lambda n: -(lb.get(n) or 0)):
            row = [name, _f(lb.get(name)), _f(lc.get(name)), _f(_sub(lc.get(name), lb.get(name)))]
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
    lines += [
        "Means are over each side's two runs; a mean is n/a when a run lacks the value. "
        "The A/A columns are the same code measured twice in this job: differences of that "
        "size between base and candidate are noise. Numbers from this runner do not "
        "transfer to the box in absolute terms.",
        "",
    ]
    return "\n".join(lines)


def summary(args: argparse.Namespace) -> int:
    info = json.loads(args.info.read_text())
    settings = sorted(p for p in args.out_root.iterdir() if p.is_dir())
    doc = {"info": info, "settings": {p.name: setting_summary(p, info) for p in settings}}
    args.json.write_text(json.dumps(doc, indent=1))
    text = markdown(doc)
    args.md.write_text(text)
    print(text)
    ok = bool(doc["settings"]) and all(s["all_valid"] for s in doc["settings"].values())
    return 0 if ok else 1


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--setting", required=True)
    r.add_argument("--dir", type=Path, required=True)
    r.add_argument("--out-root", type=Path, required=True)
    r.add_argument("--pg-server", required=True, help="postgresql://user:pw@host:port")
    r.add_argument("--redis-port", type=int, default=6379)
    r.add_argument("--base-python", required=True)
    r.add_argument("--candidate-python", required=True)
    r.add_argument("--base-sha")
    r.add_argument("--candidate-sha")
    r.add_argument("--pin", action="store_true")
    r.add_argument("--spy")
    r.add_argument("--burn", type=float, default=0.0)
    r.add_argument("--scale", type=int, default=1)
    r.add_argument("--netem-ms", type=float, default=17.0)
    s = sub.add_parser("summary")
    s.add_argument("--info", type=Path, required=True)
    s.add_argument("--out-root", type=Path, required=True)
    s.add_argument("--json", type=Path, required=True)
    s.add_argument("--md", type=Path, required=True)
    args = p.parse_args()
    sys.exit(run(args) if args.cmd == "run" else summary(args))


if __name__ == "__main__":
    main()
