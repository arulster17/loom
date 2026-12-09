"""M4 acceptance items on the pod itself: C7, C9 (a companion of C10), C12, C13, C14 and
its renewal half (a companion of C10), C16, C18 (docs/phase1-m4-spec.md §4, §5).

Everything that needs the manager's SSH key, a pod token, its client certificate, the
RunPod key or the lease writer's credentials runs in the poolmgr container through
`m4_pod_checks` (piped on stdin, `PoolmgrExec.module`); RunPod's pod list and the
`m4_pod_ops preflight` flags come from `m4_pod_ops`. The pod scripts below print only
what the report records: counts, sizes, versions, modes, epochs, metric names. Never log
text, an environment value other than `PATH`, a key or a token. C12's patterns reach the
pod in a heredoc inside the script on ssh's stdin (grep reads them from its stdin), never
in an argv, and never include a value the driver holds as secret (`poolmgr.forbidden`).

The pod's logs (M4 decision D2, 2026-12-09: the next 8B session records on the pod why the
engine paused): at the end of C9 (C10's windows are over) and of C12 (the last item on the
8B's first pod before C6 terminates it from outside the manager, which then cannot fetch
them), `snapshot_pod_logs` copies the pod's engine log, proxy log and 1 s sampler files
into the box's pod-log archive (`m4_pod_checks pod-logs`). Information only: a failed
copy is a note, never an item's failure; the item records the files' names, sizes and
sha256.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import re
import secrets
import shlex
from collections.abc import Iterable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from loom_devstack.acceptance import AcceptanceError, ItemResult, check
from loom_devstack.m4_session import (
    Lead,
    PodRow,
    SessionCtx,
    SessionStop,
    billed_micros,
    companion_join_s,
    usd,
    usd_micros,
)

PROBE = "m4_pod_checks"  # the piped script (loom_devstack/m4_pod_checks.py)
POD_OPS = "m4_pod_ops"

# The pod's layout (loom_poolmgr.bootstrap, loom_bench.providers.runpod_layout).
LEASE_FILE = "/run/loom/lease"
ENGINE_LOG = "/var/log/loom/engine.log"
PROXY_UID = 10002  # loomproxy (bootstrap.PROXY_UID)
ENGINE_UID = 10003  # loomengine (bootstrap.ENGINE_UID)
ENGINE_PORT = 8000
PROXY_FILES = ("server.crt", "server.key", "ca.crt", "token", "allow")
PYTHON = ("CPython", "3.12")  # the proxy bundle is cp312 (bundle.py:63-72)

# §5 "Cold start (C7)": the stages, in order, and plan §5's ranges (seconds).
STAGES = (
    "pod_created",
    "pod_running",
    "ssh_online",
    "sshd_ready",
    "weights_ready",
    "engine_started",
    "engine_healthy",
    "first_token",
)
PLAN_COLD_START_S: dict[str, dict[str, tuple[float, float]]] = {
    "8b": {"image cached": (162, 221), "image not cached": (245, 421)},
    "70b": {"estimate": (5.1 * 60, 7.5 * 60), "up to": (0, 13.5 * 60)},
}

# C9 (§4, §5): nvidia-smi every 5 s, RunPod's runtime every 15 s.
SMI_EVERY_S = 5.0
# The pod-log copy (`snapshot_pod_logs`): its SSH call at most this long; the container
# call around it at most `POD_LOGS_EXEC_EXTRA_S` longer. C9's copy runs after C10 has
# ended, inside the driver's wait for C9 (`companion_join_s`): it is cut to what is left
# of that wait less `POD_LOGS_MARGIN_S`, and not made when under `POD_LOGS_MIN_S` of SSH
# time would be left, so a slow copy can never make C9 "did not return".
POD_LOGS_TIMEOUT_S = 180.0
POD_LOGS_EXEC_EXTRA_S = 60.0
POD_LOGS_MARGIN_S = 30.0
POD_LOGS_MIN_S = 20.0
API_EVERY_S = 15.0
API_FAILURES_TO_GIVE_UP = 3
# C14: the renewal half polls the lease file this often.
LEASE_POLL_S = 20.0
# C16 (§4): the vLLM metric names the health and drain rules and the load test read.
REQUIRED_VLLM = (
    "vllm:num_requests_running",
    "vllm:generation_tokens_total",
    "vllm:prompt_tokens_total",
    "vllm:num_requests_waiting",
    "vllm:time_to_first_token_seconds",
    "vllm:e2e_request_latency_seconds",
)
# C18: how long RunPod's list and the lease prefix may take to empty after the stop.
SETTLE_S = 120.0
SETTLE_POLL_S = 10.0
C18_MANUAL_PROMPT = (
    "C18's MANUAL half, with your credentials and the RunPod console: network volumes in "
    'the serving account; invoke the serving reaper with {"dry_run": true}; check the P1a '
    "and P1b alarms; the RunPod serving balance now and the billing line items. Answer "
    '{"volumes": <n>, "reaper_error": <bool>, "reaper_targets": <n>, "p1a_ok": <bool>, '
    '"p1b_ok": <bool>, "balance_usd": "<the balance now>", "data_transfer_line": <bool>, '
    '"line_items": [{"kind": "earlier_session_lag", "report": "m4-8b.json", "usd": '
    '"<usd>"}, ...]} (line_items only for charges of an earlier session\'s pods that '
    "posted in this window; never in the teardown)."
)
# §4 C18 (§9 Q11): the balance drop must match the spend within this, after the allowed
# line items; else C18 fails and the accrual is what gets fixed.
C18_TOLERANCE_USD = Decimal("0.05")
C18_TOLERANCE_SHARE = 0.02
# The one kind of line item C18 accepts: charges for an earlier session's pods posted
# late (RunPod's billing lags), at most the shortfall that session's own C18 recorded.
LINE_ITEM_KIND = "earlier_session_lag"
SESSION_REPORTS = ("m4-8b.json", "m4-70b.json")


# ---------------------------------------------------------------------------- the poolmgr side


def probe(ctx: SessionCtx, cmd: str, data: Any = None, *, timeout: float = 120) -> Any:
    """One `m4_pod_checks` command in the poolmgr container; its JSON line."""
    out = ctx.poolmgr.module(PROBE, cmd, data=data, timeout=timeout)
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    if not lines:
        raise AcceptanceError(f"{PROBE} {cmd}: no output")
    return json.loads(lines[-1])


def pod_ops(ctx: SessionCtx, *args: str) -> Any:
    out = ctx.poolmgr.module(POD_OPS, *args, timeout=120)
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    if not lines:
        raise AcceptanceError(f"{POD_OPS} {' '.join(args)}: no output")
    return json.loads(lines[-1])


def target(row: PodRow) -> dict[str, Any]:
    """Where the poolmgr container reaches the pod's sshd (the row's public endpoints)."""
    if not row.pod_id or not row.public_ip or not row.ssh_port:
        raise AcceptanceError(
            f"pod {row.pod_id or row.pod_name}: no public SSH endpoint in serving_pods"
        )
    return {"pod_id": row.pod_id, "host": row.public_ip, "port": row.ssh_port}


def pod_sh(ctx: SessionCtx, row: PodRow, script: str, *, timeout_s: float = 60) -> str:
    """`script` on the pod as root over SSH (the manager's key, the pinned host key);
    its stdout. A non-zero exit raises (255: no connection)."""
    data = {**target(row), "script": script, "timeout_s": timeout_s}
    r = probe(ctx, "pod-ssh", data, timeout=timeout_s + 60)
    if r.get("rc") != 0:
        raise AcceptanceError(
            f"ssh to pod {row.pod_id}: exit {r.get('rc')}: {str(r.get('stderr_tail'))[-200:]}"
        )
    return str(r.get("stdout") or "")


def fields(stdout: str) -> dict[str, list[str]]:
    """`<head> <rest>` lines grouped by head, in order."""
    out: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        head, _, rest = line.strip().partition(" ")
        if head:
            out.setdefault(head, []).append(rest.strip())
    return out


def first(f: dict[str, list[str]], head: str, default: str = "none") -> str:
    values = f.get(head) or []
    return values[0] if values else default


def poolmgr_samples(
    ctx: SessionCtx, names: Sequence[str]
) -> list[tuple[str, dict[str, str], float]]:
    """The manager's own Prometheus samples of `names` (`http://poolmgr:9102/metrics`)."""
    doc = probe(ctx, "poolmgr-metrics", list(names), timeout=60)
    return [(str(n), dict(lb), float(v)) for n, lb, v in doc.get("samples") or []]


def metric_sum(
    samples: Iterable[tuple[str, dict[str, str], float]], name: str, **labels: str
) -> float | None:
    """The sum over the samples of `name` whose labels include `labels`; None if none."""
    hits = [
        v for n, lb, v in samples if n == name and all(lb.get(k) == w for k, w in labels.items())
    ]
    return math.fsum(hits) if hits else None


def row_of(ctx: SessionCtx, pod_id: str) -> PodRow:
    for r in ctx.rows():
        if r.pod_id == pod_id:
            return r
    raise AcceptanceError(f"no serving_pods row for pod {pod_id}")


def secs(a: dt.datetime | None, b: dt.datetime | None) -> float | None:
    return None if a is None or b is None else round((b - a).total_seconds(), 1)


def pod_logs_timeout(budget_s: float | None) -> float | None:
    """The copy's SSH timeout within `budget_s` (the time it may take in all; None: no
    limit but its own), so the copy's container call (`POD_LOGS_EXEC_EXTRA_S` over the
    SSH call) ends `POD_LOGS_MARGIN_S` before the budget does. None when less than
    `POD_LOGS_MIN_S` would be left: the copy is then not made."""
    if budget_s is None:
        return POD_LOGS_TIMEOUT_S
    left = budget_s - POD_LOGS_MARGIN_S - POD_LOGS_EXEC_EXTRA_S
    if left < POD_LOGS_MIN_S:
        return None
    return min(POD_LOGS_TIMEOUT_S, left)


def snapshot_pod_logs(
    ctx: SessionCtx, row: PodRow, label: str, *, budget_s: float | None = None
) -> dict[str, Any]:
    """The pod's engine log, proxy log and sampler files copied into the box's pod-log
    archive (module docstring; `m4_pod_checks pod-logs`) as `<UTC>Z-<pod id>-m4-<label>-*`,
    all within `budget_s` when given (`pod_logs_timeout`). Never raises but for a stop
    (`SessionStop`): what to record (`fetched`, the files, the problems)."""
    at = ctx.clock.now()
    timeout_s = pod_logs_timeout(budget_s)
    if timeout_s is None:
        return {
            "at": at.isoformat(),
            "fetched": False,
            "error": f"not made: {budget_s:.0f} s left, under the copy's least "
            f"{POD_LOGS_MIN_S + POD_LOGS_EXEC_EXTRA_S + POD_LOGS_MARGIN_S:.0f} s",
        }
    try:
        data = {**target(row), "label": label, "timeout_s": timeout_s}
        r = probe(ctx, "pod-logs", data, timeout=timeout_s + POD_LOGS_EXEC_EXTRA_S)
    except SessionStop:
        raise
    except Exception as e:
        return {"at": at.isoformat(), "fetched": False, "error": f"{type(e).__name__}: {e}"[:300]}
    out: dict[str, Any] = {
        "at": at.isoformat(),
        "timeout_s": timeout_s,
        "took_s": round((ctx.clock.now() - at).total_seconds(), 1),
        "fetched": r.get("rc") == 0 and bool(r.get("files")),
        "files": list(r.get("files") or []),
        "problems": list(r.get("problems") or []),
    }
    if r.get("rc") != 0:
        out["error"] = f"ssh exit {r.get('rc')}: {str(r.get('stderr_tail'))[-200:]}"
    return out


def note_pod_logs(res: ItemResult, snap: dict[str, Any]) -> None:
    """`snapshot_pod_logs`'s result in `res` (numbers `pod_logs`, a note when it failed)."""
    res.numbers["pod_logs"] = snap
    if not snap.get("fetched"):
        why = snap.get("error") or "no file came back"
        res.notes.append(f"the pod's logs were not copied (information only): {why}"[:300])
    elif snap.get("problems"):
        res.notes.append(f"the pod's log copy had problems: {snap['problems']}"[:300])


# ---------------------------------------------------------------------------- C7


def cold_start_numbers(row: PodRow) -> dict[str, Any]:
    """§5: create to first token (`stages['first_token']`, comparable with the Lab and
    plan §5), create to routable (`ready_at - created_at`), every stage offset."""
    stages = {k: round(v, 1) for k, v in sorted(row.stages.items(), key=lambda kv: kv[1])}
    return {
        "pod_id": row.pod_id,
        "data_center": row.data_center,
        "gpu_type_id": row.gpu_type_id,
        "gpu_count": row.gpu_count,
        "cost_per_hr_usd": None if row.cost_per_hr_micros is None else usd(row.cost_per_hr_micros),
        "created_at": row.created_at.isoformat(),
        "ready_at": None if row.ready_at is None else row.ready_at.isoformat(),
        "create_to_first_token_s": stages.get("first_token"),
        "create_to_routable_s": secs(row.created_at, row.ready_at),
        "stages_s": stages,
        "stages_missing": [s for s in STAGES if s not in stages],
    }


def plan_comparison(phase: str, first_token_s: float | None) -> str | None:
    """Where the cold start falls in plan §5's ranges (§5 "Compared with plan §5")."""
    ranges = PLAN_COLD_START_S.get(phase)
    if ranges is None or first_token_s is None:
        return None
    inside = [
        f"{k} {lo:.0f}-{hi:.0f} s" for k, (lo, hi) in ranges.items() if lo <= first_token_s <= hi
    ]
    if inside:
        return f"create to first token {first_token_s:.0f} s: within plan §5's " + ", ".join(inside)
    top = max(hi for _, hi in ranges.values())
    side = "above" if first_token_s > top else "below"
    return f"create to first token {first_token_s:.0f} s: {side} plan §5's ranges {ranges}"


def cold_start_histogram(ctx: SessionCtx) -> dict[str, Any]:
    """`loom_poolmgr_cold_start_seconds{model, stage}`: count and sum per stage."""
    names = ("loom_poolmgr_cold_start_seconds_count", "loom_poolmgr_cold_start_seconds_sum")
    got = poolmgr_samples(ctx, names)
    out: dict[str, Any] = {}
    for n, lb, v in got:
        if lb.get("model") != ctx.model:
            continue
        stage = lb.get("stage", "?")
        key = "count" if n.endswith("_count") else "sum_s"
        out.setdefault(stage, {})[key] = round(v, 1)
    return out


def c7(ctx: SessionCtx, res: ItemResult) -> None:
    """C7: cold start recorded. The driver has sent the wake and waited (`ctx.wait_ready`,
    with §3's stop rules) before this runs: record the row's stages, `ready_at`, the
    manager's histogram, the wake's `Retry-After` (`ctx.shared["wake"]`). Also used for
    C6's replacement on the 8B (a second sample)."""
    row = ctx.ready_pod()
    n = cold_start_numbers(row)
    res.numbers.update(n)
    wake = ctx.shared.get("wake")
    res.numbers["wake"] = wake
    retry_after: float | None = None
    if wake is None:
        res.notes.append("no wake request recorded (the driver sent none)")
    else:
        with contextlib.suppress(TypeError, ValueError):
            retry_after = float(wake.get("retry_after_s"))
        if wake.get("status") != 503 or wake.get("code") != "model_unavailable":
            res.notes.append(
                f"the wake got {wake.get('status')} {wake.get('code')}, not 503 "
                "model_unavailable (the model was not cold?)"
            )
    estimate = None
    with contextlib.suppress(AttributeError, KeyError, TypeError):
        estimate = int(ctx.serving.models[ctx.model].cold_start_estimate_s)
    res.numbers["cold_start_estimate_s"] = estimate
    res.numbers["retry_after_s"] = retry_after
    try:
        res.numbers["manager_histogram"] = cold_start_histogram(ctx)
    except Exception as e:  # recorded, not gated (§4 C7)
        res.notes.append(f"the manager's cold start histogram: {type(e).__name__}: {e}"[:300])
    if "pod_running" in n["stages_s"]:
        res.notes.append(
            f"pod_running at {n['stages_s']['pod_running']} s after the create: the image "
            "pull is in it (an uncached image makes it minutes); RunPod does not say which"
        )
    cmp = plan_comparison(ctx.phase, n["create_to_first_token_s"])
    if cmp:
        res.notes.append(cmp)
    routable = n["create_to_routable_s"]
    if estimate is not None and routable is not None:
        off = routable - estimate
        res.numbers["routable_minus_estimate_s"] = round(off, 1)
        if abs(off) > 0.5 * estimate:
            res.notes.append(
                f"cold_start_estimate_s {estimate} (the gateway's Retry-After) is off by "
                f"{off:+.0f} s from this cold start: consider changing it"
            )
    check(row.ready_at is not None, f"pod {row.pod_id}: ready but no ready_at")
    check(
        routable is not None and routable <= ctx.timing.bootstrap_timeout_s,
        f"create to routable {routable} s > bootstrap_timeout_s {ctx.timing.bootstrap_timeout_s}",
    )


# ---------------------------------------------------------------------------- C9


def smi_script() -> str:
    """C9's pod script: the bench's nvidia-smi query between two stamps of the pod's own
    clock (M4 D2), `loom-t0 <epoch>` and `loom-t1 <epoch>`, which `split_stamps` takes off
    before the query's lines are parsed. The script exits with nvidia-smi's own status,
    so a failed nvidia-smi is a failed call (`pod_sh` raises: an error, no sample), as it
    was before the stamps."""
    from loom_bench.metrics.gpu import NVIDIA_SMI_ARGS

    return (
        'echo "loom-t0 $(date +%s.%N)"\n'
        + shlex.join(NVIDIA_SMI_ARGS)
        + '\nrc=$?\necho "loom-t1 $(date +%s.%N)"\nexit "$rc"\n'
    )


def split_stamps(stdout: str) -> tuple[str, float | None, float | None]:
    """`smi_script`'s output without its stamp lines, and the pod's two stamps (None when
    one is missing or not a time)."""
    stamps: dict[str, float | None] = {"loom-t0": None, "loom-t1": None}
    rest = []
    for line in stdout.splitlines():
        head, _, value = line.strip().partition(" ")
        if head in stamps:
            with contextlib.suppress(ValueError):
                stamps[head] = round(float(value), 6)
            continue
        rest.append(line)
    return "\n".join(rest) + "\n", stamps["loom-t0"], stamps["loom-t1"]


def pod_clock_offset(
    calls: Sequence[tuple[dt.datetime, dt.datetime, int | None, float | None, float | None]],
) -> dict[str, Any] | None:
    """The pod's clock against the driver's from C9's calls: the pod printed `loom-t0`
    while the call ran, so pod minus driver lies in [t0 - returned, t0 - started]; the
    call with the narrowest window bounds it best. None without a stamped call."""
    best: tuple[float, float] | None = None
    for a, b, _, t0, _ in calls:
        if t0 is None:
            continue
        lo, hi = t0 - b.timestamp(), t0 - a.timestamp()
        if best is None or hi - lo < best[1] - best[0]:
            best = (lo, hi)
    if best is None:
        return None
    return {"lo_s": round(best[0], 3), "hi_s": round(best[1], 3)}


TOPO_SCRIPT = "nvidia-smi topo -m 2>&1 | head -n 40 | tr -cd '\\11\\12\\40-\\176'\n"


def in_windows(at: dt.datetime, windows: Sequence[Sequence[dt.datetime]]) -> bool:
    return any(w[0] <= at <= w[1] for w in windows)


def _mean(values: Iterable[float | None]) -> float | None:
    v = [x for x in values if x is not None]
    return round(math.fsum(v) / len(v), 2) if v else None


def c9(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C9, during C10: nvidia-smi over SSH every 5 s and the RunPod GraphQL runtime every
    15 s, until `lead.done` is set."""
    from loom_bench.metrics.gpu import GpuSample, parse_nvidia_smi

    row = ctx.ready_pod()
    script = smi_script()
    start = ctx.clock.now()
    t0 = ctx.clock.monotonic()
    smi: list[tuple[dt.datetime, GpuSample, dt.datetime]] = []
    # Every nvidia-smi SSH call: started, returned, samples parsed (None: it failed), and
    # the pod's clock just before and after nvidia-smi ran (None: not printed).
    calls: list[tuple[dt.datetime, dt.datetime, int | None, float | None, float | None]] = []
    api: list[tuple[dt.datetime, list[dict[str, Any]]]] = []
    errors: list[str] = []
    api_state: dict[str, Any] = {"available": None, "error": None, "failures": 0}
    if (row.gpu_count or 0) > 1:
        try:
            res.numbers["topology"] = pod_sh(ctx, row, TOPO_SCRIPT).splitlines()
        except Exception as e:
            res.notes.append(f"nvidia-smi topo -m: {type(e).__name__}: {e}"[:300])
    next_smi = next_api = t0
    not_done_at = t0
    while True:
        now = ctx.clock.monotonic()
        if now >= next_smi:
            at = ctx.clock.now()
            got: list[GpuSample] = []
            failed = False
            pod_t0 = pod_t1 = None
            try:
                text, pod_t0, pod_t1 = split_stamps(pod_sh(ctx, row, script))
                got = parse_nvidia_smi(text)
            except Exception as e:  # counted; C9 fails only with no sample at all
                errors.append(f"{type(e).__name__}: {e}"[:200])
                failed = True
            # Stamped before and after the SSH call (M4 D2): a slow call shows as a gap.
            done = ctx.clock.now()
            calls.append((at, done, None if failed else len(got), pod_t0, pod_t1))
            for s in got:
                smi.append((at, s, done))
            next_smi = max(next_smi + SMI_EVERY_S, ctx.clock.monotonic())
        if api_state["available"] is not False and now >= next_api:
            at = ctx.clock.now()
            try:
                doc = probe(ctx, "gpu-runtime", {"pod_id": row.pod_id}, timeout=60)
            except Exception as e:
                doc = {"available": False, "error": f"{type(e).__name__}: {e}"}
            if doc.get("available"):
                api_state.update(available=True, failures=0)
                api.append((at, list(doc.get("gpus") or [])))
            else:
                api_state["failures"] += 1
                api_state["error"] = str(doc.get("error"))[:300]
                if api_state["failures"] >= API_FAILURES_TO_GIVE_UP and not api:
                    api_state["available"] = False
            next_api = max(next_api + API_EVERY_S, ctx.clock.monotonic())
        checked = ctx.clock.monotonic()
        if lead.done.is_set() or (lead.standalone and len({a for a, _, _ in smi}) >= 3):
            break
        not_done_at = checked  # C10 had not ended by then
        wake_at = next_smi if api_state["available"] is False else min(next_smi, next_api)
        ctx.sleep(max(0.0, min(wake_at - ctx.clock.monotonic(), SMI_EVERY_S)))
    windows = list(ctx.shared.get("c10_windows") or [])
    stamped = [(a, s) for a, s, _ in smi]
    loaded = [(a, s) for a, s in stamped if in_windows(a, windows)] if windows else stamped
    if not windows:
        res.notes.append("C10 recorded no measured windows: every sample counts as under load")
    api_loaded = [(a, g) for a, g in api if in_windows(a, windows)] if windows else list(api)

    def offset(at: dt.datetime) -> float:
        return round((at - start).total_seconds(), 1)

    res.numbers["samples"] = [
        [
            offset(a),
            s.index,
            s.utilization_pct,
            s.memory_used_mib,
            s.memory_total_mib,
            s.power_w,
            offset(done),
        ]
        for a, s, done in smi
    ]
    res.numbers["sample_fields"] = [
        "t_s",
        "gpu",
        "util_pct",
        "mem_used_mib",
        "mem_total_mib",
        "power_w",
        "t_end_s",  # when the sample's SSH call returned (t_s: when it started)
    ]
    # Every SSH call, failed ones too: started and returned (from C9's start), samples (None:
    # failed), and the pod's clock around nvidia-smi (its own epoch seconds: the clock of the
    # pod sampler's lines). `pod_clock_offset` lines that clock up with the driver's.
    res.numbers["smi_calls"] = [[offset(a), offset(b), n, p0, p1] for a, b, n, p0, p1 in calls]
    res.numbers["smi_call_fields"] = ["t_s", "t_end_s", "samples", "pod_t0", "pod_t1"]
    res.numbers["pod_clock_offset"] = pod_clock_offset(calls)
    took = [(b - a).total_seconds() for a, b, *_ in calls]
    res.numbers["smi_call_max_s"] = round(max(took), 3) if took else None
    res.numbers["errors"] = len(errors)
    if errors:
        res.notes.append(f"{len(errors)} nvidia-smi samples failed; the first: {errors[0]}")
    indices = sorted({s.index for _, s, _ in smi})
    expected = list(range(row.gpu_count)) if row.gpu_count else indices
    per_gpu: dict[str, Any] = {}
    for i in sorted(set(indices) | set(expected)):
        mine = [s for _, s in loaded if s.index == i]
        utils = [s.utilization_pct for s in mine if s.utilization_pct is not None]
        mem = [s.memory_used_mib for s in mine if s.memory_used_mib is not None]
        total = [s.memory_total_mib for s in mine if s.memory_total_mib is not None]
        per_gpu[str(i)] = {
            "samples_under_load": len(mine),
            "util_mean_pct": _mean(utils),
            "util_max_pct": max(utils) if utils else None,
            "mem_used_peak_mib": max(mem) if mem else None,
            "mem_total_mib": max(total) if total else None,
            "mem_used_fraction": round(max(mem) / max(total), 3) if mem and total else None,
            "power_mean_w": _mean(s.power_w for s in mine),
        }
    res.numbers["per_gpu"] = per_gpu
    res.numbers["api"] = {
        "available": bool(api),
        "error": None if api else api_state["error"],
        "samples": [
            [
                offset(a),
                [g.get("gpu_util_percent") for g in gs],
                [g.get("memory_util_percent") for g in gs],
            ]
            for a, gs in api
        ],
    }
    if api:
        diffs: dict[str, Any] = {}
        for pos, i in enumerate(expected or indices):
            api_mean = _mean(
                gs[pos].get("gpu_util_percent") if pos < len(gs) else None for _, gs in api_loaded
            )
            smi_mean = per_gpu.get(str(i), {}).get("util_mean_pct")
            diffs[str(i)] = {
                "api_util_mean_pct": api_mean,
                "smi_util_mean_pct": smi_mean,
                "api_minus_smi_pct": None
                if api_mean is None or smi_mean is None
                else round(api_mean - smi_mean, 2),
            }
        res.numbers["api_vs_smi"] = diffs
    else:
        res.notes.append(
            "RunPod's runtime.gpus is not available (recorded, not gated): "
            f"{api_state['error'] or 'no answer'}"
        )
    # C10's windows are over: the pod's logs while they ran (information only). C10 ended
    # after `not_done_at`, so the driver waits for C9 at least until then plus
    # `companion_join_s`: the copy fits in what is left of that (`pod_logs_timeout`).
    budget = None
    if not lead.standalone:
        budget = not_done_at + companion_join_s(ctx.manual_timeout_s) - ctx.clock.monotonic()
    snap = snapshot_pod_logs(ctx, row, "c9", budget_s=budget)
    snap["budget_s"] = None if budget is None else round(budget, 1)
    note_pod_logs(res, snap)
    check(smi, "no nvidia-smi sample parsed")
    if row.gpu_count:
        check(
            set(indices) == set(expected),
            f"nvidia-smi saw GPUs {indices}, the pod has {row.gpu_count}",
        )
    idle = [i for i in expected if not (per_gpu[str(i)]["util_max_pct"] or 0) > 0]
    check(not idle, f"GPU utilisation never above 0 under load on GPUs {idle}")


# ---------------------------------------------------------------------------- C12


def pod_patterns(ctx: SessionCtx, patterns: Iterable[str]) -> tuple[list[str], int]:
    """The patterns that may go to the pod: no secret the driver holds, one line each.
    Returns them and how many were dropped."""
    secret = {s for s in ctx.poolmgr.forbidden if s}
    if ctx.tenant is not None:
        secret.add(ctx.tenant.key)
    keep: list[str] = []
    dropped = 0
    for p in patterns:
        if not p or "\n" in p or "\r" in p or any(s in p or p in s for s in secret):
            dropped += 1
            continue
        keep.append(p)
    return sorted(set(keep)), dropped


# C12's pod side: file sizes, then `grep -r -c -F -f -` over the logs with the patterns
# in a heredoc (grep's stdin, never an argv). Prints `size <bytes> <path>`,
# `count <path>:<n>` and `grep_rc <rc>`.
GREP_SCRIPT = r"""set -u
files=()
for f in /var/log/loom/*.log /opt/loom/proxy-venv.log /var/lib/loom/*.log; do
  if [ -f "$f" ]; then files+=("$f"); fi
done
if [ -d /var/lib/loom/ctl ]; then files+=(/var/lib/loom/ctl); fi
if [ "${#files[@]}" -eq 0 ]; then echo "grep_rc nofiles"; exit 0; fi
find "${files[@]}" -type f -printf 'size %s %p\n' 2>/dev/null
grep -r -a -c -H -F -f - -- "${files[@]}" 2>/dev/null <<'@END@' | sed 's/^/count /'
@PATTERNS@
@END@
echo "grep_rc ${PIPESTATUS[0]}"
"""


def grep_script(patterns: Sequence[str]) -> str:
    """`GREP_SCRIPT` with `patterns` (one per line, no newline in any) and a heredoc
    terminator none of them contains."""
    end = f"M4PATTERNS_{secrets.token_hex(8)}"
    while any(end in p for p in patterns):
        end = f"M4PATTERNS_{secrets.token_hex(8)}"
    # The terminator first: a pattern may hold "@END@" itself.
    return GREP_SCRIPT.replace("@END@", end).replace("@PATTERNS@", "\n".join(patterns))


def parse_grep(stdout: str) -> dict[str, Any]:
    """`grep_script`'s output: per file its size and matches, the total, grep's rc."""
    files: dict[str, dict[str, int | None]] = {}
    rc: str | None = None
    for line in stdout.splitlines():
        head, _, rest = line.partition(" ")
        if head == "size":
            size, _, path = rest.partition(" ")
            files.setdefault(path, {"bytes": None, "matches": 0})["bytes"] = int(size)
        elif head == "count":
            path, _, n = rest.rpartition(":")
            files.setdefault(path, {"bytes": None, "matches": 0})["matches"] = int(n)
        elif head == "grep_rc":
            rc = rest.strip()
    total = sum(int(f["matches"] or 0) for f in files.values())
    return {"files": files, "total_matches": total, "grep_rc": rc}


def docker(ctx: SessionCtx, *args: str, timeout: float = 300) -> str:
    """A docker command from the `acceptance` container (it has the socket), through the
    same runner as the poolmgr exec; nothing secret goes in its argv."""
    code, out, err = ctx.poolmgr.runner(["docker", *args], None, timeout)
    if code != 0:
        raise AcceptanceError(f"docker {' '.join(args[:2])}: exit {code}: {err[-300:]}")
    return out


def container_scan(ctx: SessionCtx, patterns: Sequence[str]) -> dict[str, Any]:
    """M3's m3-i (M1's item i) with C12's patterns: every container of the project, its
    whole log, searched here. Counts per container only."""
    ids = docker(
        ctx, "ps", "-aq", "--filter", f"label=com.docker.compose.project={ctx.poolmgr.project}"
    ).split()
    hits: dict[str, int] = {}
    lines = 0
    for cid in ids:
        code, out, err = ctx.poolmgr.runner(["docker", "logs", cid], None, 300)
        if code != 0:
            raise AcceptanceError(f"docker logs {cid}: exit {code}")
        text = out + err
        lines += text.count("\n")
        name = docker(ctx, "inspect", "-f", "{{.Name}}", cid).strip().lstrip("/") or cid
        n = sum(1 for p in patterns if p and p in text)
        if n:
            hits[name] = n
    return {"containers": len(ids), "log_lines": lines, "hits": hits}


def snapshot(values: Iterable[str]) -> list[str]:
    """A copy of a set other threads may add to (the trickle registers canaries)."""
    for _ in range(10):
        with contextlib.suppress(RuntimeError):
            return list(values)
    return list(values)


def refused_request(ctx: SessionCtx) -> dict[str, Any]:
    """§4 C12: one canaried request the engine refuses with a 4xx (`min_tokens` above
    `max_tokens`, which the gateway passes through and vLLM rejects)."""
    prompt = f"{ctx.canary()} Reply with ok."
    r = ctx.http.post(
        "/chat/completions",
        json={
            "model": ctx.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 2,
            "min_tokens": 8,
        },
    )
    return {"status": r.status_code}


def c12(ctx: SessionCtx, res: ItemResult) -> None:
    """C12: no prompt text in any log: the canaries (`ctx.report.canaries`) and C10's
    substrings (`ctx.shared["c10_substrings"]`) on stdin to a grep over SSH; counts only.
    Both of §4's conditions are checks (§9 Q11): the refused request gets a 4xx, and
    engine.log grew from C13's size on this pod (no size: not measured, a failure)."""
    check(ctx.http is not None, "no public client: the refused request cannot be sent")
    refused = refused_request(ctx)
    res.numbers["refused_request"] = refused
    check(
        400 <= refused["status"] < 500,
        f"the request meant to be refused got {refused['status']}, not a 4xx",
    )
    canaries = snapshot(ctx.report.canaries)
    substrings = [str(s) for s in ctx.shared.get("c10_substrings") or []]
    patterns, dropped = pod_patterns(ctx, [*canaries, *substrings])
    res.numbers.update(
        canaries=len(canaries), c10_substrings=len(substrings), pod_patterns=len(patterns)
    )
    if dropped:
        res.notes.append(f"{dropped} patterns not sent to the pod (secret or multi-line)")
    check(patterns, "nothing to look for: no canary and no C10 substring")
    row = ctx.ready_pod()
    pod = parse_grep(pod_sh(ctx, row, grep_script(patterns), timeout_s=300))
    res.numbers["pod"] = pod
    engine = pod["files"].get(ENGINE_LOG, {}).get("bytes")
    earlier = ctx.shared.get("pod_engine_log_bytes") or {}
    before = earlier.get("bytes") if earlier.get("pod_id") == row.pod_id else None
    res.numbers["engine_log_bytes"] = engine
    res.numbers["engine_log_bytes_at_c13"] = before
    box = container_scan(ctx, snapshot(ctx.report.canaries) + substrings)
    res.numbers["containers"] = box
    # The last item on the 8B's first pod before C6 terminates it from outside the
    # manager: its logs now (information only).
    note_pod_logs(res, snapshot_pod_logs(ctx, row, "c12"))
    hit_files = {p: f["matches"] for p, f in pod["files"].items() if f["matches"]}
    check(pod["grep_rc"] in ("0", "1"), f"grep on the pod: rc {pod['grep_rc']}")
    check(not hit_files, f"prompt text in pod logs (matching lines per file): {hit_files}")
    check(engine is not None and engine > 0, f"{ENGINE_LOG} is missing or empty ({engine})")
    check(
        before is not None,
        f"{ENGINE_LOG}'s size before the run is unknown (C13 recorded none on this pod):"
        " its growth is not measured",
    )
    check(engine > before, f"{ENGINE_LOG} did not grow during the run ({before} -> {engine})")
    check(not box["hits"], f"prompt text in container logs (patterns per container): {box['hits']}")


# ---------------------------------------------------------------------------- C13

# Listening TCP sockets from /proc/net/tcp{,6}: `listen <addr:port> <pid> <user>`. The
# user is the socket's own uid column. `ss -p` (and this pid lookup) needs to read other
# users' /proc/<pid>/fd, which root in a container without CAP_SYS_PTRACE cannot: the pid
# is best effort, the user is not.
LISTEN_PY = r"""
import os, pwd, socket
def addr(h, v6):
    ip, port = h.split(":")
    raw = bytes.fromhex(ip)
    if v6:
        raw = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
        return "[%s]:%d" % (socket.inet_ntop(socket.AF_INET6, raw), int(port, 16))
    return "%s:%d" % (socket.inet_ntop(socket.AF_INET, raw[::-1]), int(port, 16))
owner = {}
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        fds = os.listdir("/proc/%s/fd" % pid)
    except OSError:
        continue
    for fd in fds:
        try:
            t = os.readlink("/proc/%s/fd/%s" % (pid, fd))
        except OSError:
            continue
        if t.startswith("socket:["):
            owner.setdefault(t[8:-1], pid)
for name, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
    try:
        rows = open(name).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        f = row.split()
        if len(f) > 9 and f[3] == "0A":
            try:
                user = pwd.getpwuid(int(f[7])).pw_name
            except (KeyError, ValueError):
                user = f[7]
            print("listen", addr(f[1], v6), owner.get(f[9], "none"), user)
"""
# C13's pod side (README 1-3). Environment reads are filtered on the pod: PID 1's holds
# the pod-scoped RunPod key, so only its `PATH=` line is read; the engine's is only
# counted for `HF_HUB_OFFLINE=1`. Nothing here reads the script's own stdin.
SETUP_SCRIPT = r"""set -u
py_ver='import platform, sys
print(platform.python_implementation(), "%d.%d.%d" % sys.version_info[:3])'
pyv() { "$1" -c "$py_ver" </dev/null 2>/dev/null || echo none; }
p="$(command -v python3 2>/dev/null || true)"
echo "sshd_path $PATH"
echo "sshd_python ${p:-none}"
if [ -n "$p" ]; then echo "sshd_python_version $(pyv "$p")"; fi
p1="$(tr '\0' '\n' </proc/1/environ 2>/dev/null | grep '^PATH=' | head -n 1 || true)"
p1="${p1#PATH=}"
echo "pid1_path ${p1:-none}"
q="$(PATH="$p1" && command -v python3 2>/dev/null || true)"
echo "pid1_python ${q:-none}"
if [ -n "$q" ]; then echo "pid1_python_version $(pyv "$q")"; fi
v=/opt/loom/proxy-venv
echo "venv_python_version $(pyv "$v/bin/python")"
# As the proxy uid, as serve_bootstrap starts it (root would pass a directory it cannot).
(cd / && setpriv --reuid=@PROXY_UID@ --regid=@PROXY_UID@ --clear-groups --no-new-privs \
  env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME=/nonexistent "$v/bin/loom-podproxy" --help \
  </dev/null >/dev/null 2>&1)
echo "podproxy_help_rc $?"
for u in loomproxy loomengine; do
  echo "uid $u $(id -u "$u" 2>/dev/null || echo none) $(id -g "$u" 2>/dev/null || echo none)"
done
for f in /etc/loom/proxy/*; do
  if [ -e "$f" ]; then stat -c 'file %n %a %U' "$f"; fi
done
for d in /opt/loom /etc/loom /etc/loom/proxy; do
  if [ -e "$d" ]; then stat -c 'dir %n %a %U' "$d"; fi
done
echo "listen_tool proc"
"${p:-python3}" - <<'M4LISTENPY'
@LISTEN_PY@
M4LISTENPY
ep="$(cat /var/lib/loom/engine.pid 2>/dev/null || true)"
if [[ "$ep" =~ ^[0-9]+$ ]] && [ -d "/proc/$ep" ]; then
  echo "engine_user $(stat -c %U "/proc/$ep" 2>/dev/null || echo none)"
  # Read as the engine's own uid: another uid's environ needs CAP_SYS_PTRACE.
  eu="$(stat -c %u "/proc/$ep")"
  eg="$(stat -c %g "/proc/$ep")"
  n="$(setpriv --reuid="$eu" --regid="$eg" --clear-groups \
    grep -cxz 'HF_HUB_OFFLINE=1' "/proc/$ep/environ" 2>/dev/null || true)"
  echo "engine_hf_offline ${n:-none}"
else
  echo "engine_user none"
  echo "engine_hf_offline none"
fi
pp="$(cat /opt/loom/proxy-venv.pid 2>/dev/null || true)"
if [[ "$pp" =~ ^[0-9]+$ ]] && [ -d "/proc/$pp" ]; then
  echo "proxy_user $(stat -c %U "/proc/$pp" 2>/dev/null || echo none)"
  n="$(tr '\0' '\n' <"/proc/$pp/cmdline" | grep -c '^/opt/loom/proxy-venv/' || true)"
  echo "proxy_from_venv $n"
else
  echo "proxy_user none"
  echo "proxy_from_venv 0"
fi
if [ -f /etc/loom/proxy/allow ]; then
  while IFS= read -r l || [ -n "$l" ]; do echo "allow $l"; done </etc/loom/proxy/allow
else
  echo "allow_missing 1"
fi
echo "engine_log_bytes $(stat -c %s /var/log/loom/engine.log 2>/dev/null || echo none)"
"""


def setup_script() -> str:
    return SETUP_SCRIPT.replace("@LISTEN_PY@", LISTEN_PY.strip()).replace(
        "@PROXY_UID@", str(PROXY_UID)
    )


def dir_problems(dirs: dict[str, dict[str, str]]) -> list[str]:
    """The proxy's and the engine's directories (serve_bootstrap): /opt/loom and /etc/loom
    root's, passable by every uid (o+x) and writable by root only; /etc/loom/proxy 700
    loomproxy."""
    out = []
    for path in ("/opt/loom", "/etc/loom"):
        d = dirs.get(path)
        if d is None:
            out.append(f"no {path}")
            continue
        try:
            mode = int(d["mode"], 8)
        except ValueError:
            mode = 0o7777
        if d["owner"] != "root" or not mode & 0o001 or mode & 0o022:
            out.append(f"{path} is {d['mode']} {d['owner']}, not root's with o+x and no g/o write")
    d = dirs.get("/etc/loom/proxy")
    if d != {"mode": "700", "owner": "loomproxy"}:
        out.append(f"/etc/loom/proxy is {d}, not 700 loomproxy")
    return out


def python_of(text: str) -> tuple[str, str] | None:
    """('CPython', '3.12') from `CPython 3.12.3`."""
    parts = text.split()
    if len(parts) != 2:
        return None
    return parts[0], ".".join(parts[1].split(".")[:2])


def listeners(lines: Sequence[str]) -> list[dict[str, Any]]:
    """`<addr:port> <pid> <user>` lines (ss's or /proc's) as dicts."""
    out: list[dict[str, Any]] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 3:
            continue
        addr, _, port = parts[0].rpartition(":")
        if not port.isdigit():
            continue
        addr = addr.strip("[]").split("%")[0]
        out.append({"addr": addr, "port": int(port), "pid": parts[1], "user": parts[2]})
    return out


ANY_ADDR = ("0.0.0.0", "*", "::")


def c13(ctx: SessionCtx, res: ItemResult) -> None:
    """C13: pod setup (README 1-3) over SSH."""
    row = ctx.ready_pod()
    f = fields(pod_sh(ctx, row, setup_script(), timeout_s=120))
    proxy_port = 8443
    with contextlib.suppress(AttributeError, TypeError, ValueError):
        proxy_port = int(ctx.serving.network.proxy_port)
    sshd_py, pid1_py = first(f, "sshd_python_version"), first(f, "pid1_python_version")
    uids = {}
    for v in f.get("uid", []):
        name, *ids = v.split()
        uids[name] = ids
    files = {}
    for v in f.get("file", []):
        path, mode, owner = [*v.rsplit(" ", 2), "", ""][:3]
        files[path] = {"mode": mode, "owner": owner}
    dirs = {}
    for v in f.get("dir", []):
        path, mode, owner = [*v.rsplit(" ", 2), "", ""][:3]
        dirs[path] = {"mode": mode, "owner": owner}
    socks = listeners(f.get("listen", []))
    engine_socks = [s for s in socks if s["port"] == ENGINE_PORT]
    proxy_socks = [s for s in socks if s["port"] == proxy_port]
    allow = f.get("allow", [])
    hf = first(f, "engine_hf_offline")
    log_bytes = first(f, "engine_log_bytes")
    if log_bytes.isdigit():
        ctx.shared["pod_engine_log_bytes"] = {"pod_id": row.pod_id, "bytes": int(log_bytes)}
    res.numbers.update(
        pod_id=row.pod_id,
        sshd_path=first(f, "sshd_path"),
        sshd_python=first(f, "sshd_python"),
        sshd_python_version=sshd_py,
        pid1_path=first(f, "pid1_path"),
        pid1_python=first(f, "pid1_python"),
        pid1_python_version=pid1_py,
        venv_python_version=first(f, "venv_python_version"),
        podproxy_help_rc=first(f, "podproxy_help_rc"),
        uids=uids,
        proxy_files=files,
        proxy_dirs=dirs,
        listen_tool=first(f, "listen_tool"),
        listeners=socks,
        engine_user=first(f, "engine_user"),
        engine_hf_hub_offline=hf,
        proxy_user=first(f, "proxy_user"),
        proxy_from_venv=first(f, "proxy_from_venv", "0") not in ("0", "none"),
        allow=allow,
        engine_log_bytes=int(log_bytes) if log_bytes.isdigit() else None,
        # Implied by readiness (§4 C13): the bootstrap fails without `engine_isolation
        # ok` (`start_engine` in bootstrap.py), and the proxy runs from the venv.
        engine_isolation_ok=row.ready_at is not None,
    )
    problems: list[str] = []
    if python_of(sshd_py) != PYTHON:
        problems.append(
            f"sshd's python3 is {sshd_py}, not {' '.join(PYTHON)} (the bundle is cp312)"
        )
    if python_of(pid1_py) != PYTHON:
        if python_of(sshd_py) == PYTHON and res.numbers["proxy_from_venv"]:
            res.notes.append(
                f"PID 1's python3 is {pid1_py}, sshd's {sshd_py}: harmless, the proxy venv is "
                "made with sshd's (it runs from /opt/loom/proxy-venv) and the engine and the "
                "weights download use PID 1's, which installs no bundle wheel"
            )
        else:
            problems.append(f"PID 1's python3 is {pid1_py}")
    if res.numbers["podproxy_help_rc"] != "0":
        problems.append(f"loom-podproxy --help from the venv: rc {res.numbers['podproxy_help_rc']}")
    for name, uid in (("loomproxy", PROXY_UID), ("loomengine", ENGINE_UID)):
        if uids.get(name, ["none"])[0] != str(uid):
            problems.append(f"{name} uid {uids.get(name)}, not {uid}")
    problems += dir_problems(dirs)
    missing = [n for n in PROXY_FILES if f"/etc/loom/proxy/{n}" not in files]
    if missing:
        problems.append(f"/etc/loom/proxy lacks {missing}")
    loose = {p: v for p, v in files.items() if v["mode"] != "600" or v["owner"] != "loomproxy"}
    if loose:
        problems.append(f"/etc/loom/proxy files not 600 loomproxy: {loose}")
    if not engine_socks:
        problems.append(f"nothing listens on port {ENGINE_PORT}")
    elif {s["addr"] for s in engine_socks} != {"127.0.0.1"}:
        problems.append(f"the engine listens on {sorted({s['addr'] for s in engine_socks})}")
    if any(s["user"] != "loomengine" for s in engine_socks):
        problems.append(f"port {ENGINE_PORT} is not held by loomengine: {engine_socks}")
    if not any(s["addr"] in ANY_ADDR for s in proxy_socks):
        problems.append(f"the proxy does not listen on 0.0.0.0:{proxy_port}: {proxy_socks}")
    if any(s["user"] != "loomproxy" for s in proxy_socks):
        problems.append(f"port {proxy_port} is not held by loomproxy: {proxy_socks}")
    if res.numbers["engine_user"] != "loomengine":
        problems.append(f"the engine runs as {res.numbers['engine_user']}")
    if not hf.isdigit() or int(hf) < 1:
        problems.append(f"HF_HUB_OFFLINE=1 not in the engine's environment ({hf})")
    eip = getattr(ctx.args, "elastic_ip", None)
    if allow != [f"{eip}/32"]:
        problems.append(f"the allow file holds {allow}, not exactly ['{eip}/32']")
    if not res.numbers["proxy_from_venv"]:
        problems.append("the proxy does not run from /opt/loom/proxy-venv")
    if not log_bytes.isdigit():
        problems.append(f"engine.log's size not read ({log_bytes!r}): C12 needs it")
    check(not problems, "; ".join(problems))


# ---------------------------------------------------------------------------- C14


def parse_time(value: Any) -> dt.datetime | None:
    if not value:
        return None
    t = dt.datetime.fromisoformat(str(value))
    return t if t.tzinfo is not None else t.replace(tzinfo=dt.UTC)


def lease_epoch(ctx: SessionCtx, row: PodRow) -> int:
    text = pod_sh(ctx, row, f"cat {LEASE_FILE}\n").strip()
    if not text.isdigit():
        raise AcceptanceError(f"{LEASE_FILE} does not hold an epoch")
    return int(text)


def epoch_of(t: dt.datetime | None) -> int | None:
    return None if t is None else int(t.timestamp())


def lease_snapshot(ctx: SessionCtx, row: PodRow) -> dict[str, Any]:
    """The lease three ways: the pod's file, the row's `lease_until`, the S3 record."""
    epoch = lease_epoch(ctx, row)
    current = row_of(ctx, str(row.pod_id))
    rec = probe(ctx, "lease-record", {"pod_id": row.pod_id}, timeout=60)
    now = ctx.clock.now()
    written = parse_time(rec.get("written_at"))
    return {
        "pod_epoch": epoch,
        "row_lease_until": epoch_of(current.lease_until),
        "record_available": bool(rec.get("available")),
        "record_exists": rec.get("exists"),
        "record_error": rec.get("error"),  # a failed S3 call's code (m4_pod_checks)
        "record_lease_until": epoch_of(parse_time(rec.get("lease_until"))),
        "record_age_s": None if written is None else round((now - written).total_seconds(), 1),
        "record_last_modified": rec.get("last_modified"),
    }


def c14(ctx: SessionCtx, res: ItemResult) -> None:
    """C14: sshd and lease (README 4a-b), the part before C10."""
    row = ctx.ready_pod()
    s = probe(ctx, "pod-sshd", target(row), timeout=180)
    res.numbers.update(
        pod_id=row.pod_id,
        authorized_keys=s.get("authorized_keys"),
        manager_key=s.get("manager_key"),
        other_keys=s.get("other_keys"),
        sshd_config=s.get("config"),
        sshd_processes_with_config=s.get("sshd_procs"),
        throwaway_login_rc=s.get("throwaway_rc"),
    )
    try:
        res.numbers["lease"] = lease_snapshot(ctx, row)
    except Exception as e:  # recorded here; C14's renewal half gates the lease
        res.notes.append(f"lease snapshot: {type(e).__name__}: {e}"[:300])
    check(s.get("rc") == 0, f"ssh to pod {row.pod_id}: exit {s.get('rc')}: {s.get('stderr_tail')}")
    cfg = s.get("config") or {}
    problems: list[str] = []
    if s.get("authorized_keys") != 1 or not s.get("manager_key") or s.get("other_keys"):
        problems.append(
            f"authorized_keys: {s.get('authorized_keys')} keys, the manager's "
            f"{'among them' if s.get('manager_key') else 'missing'}, {s.get('other_keys')} other"
        )
    if cfg.get("PasswordAuthentication", "").lower() != "no":
        problems.append(f"PasswordAuthentication {cfg.get('PasswordAuthentication')!r}")
    if cfg.get("AllowUsers") != "root":
        problems.append(f"AllowUsers {cfg.get('AllowUsers')!r}")
    if s.get("throwaway_rc") != 255:
        problems.append(f"a throwaway key's login exited {s.get('throwaway_rc')}, not 255")
    check(not problems, "; ".join(problems))


def renewals(ctx: SessionCtx) -> dict[str, float]:
    got = poolmgr_samples(ctx, ["loom_poolmgr_lease_renewals_total"])
    return {
        r: metric_sum(got, "loom_poolmgr_lease_renewals_total", result=r) or 0.0
        for r in ("ok", "error")
    }


def c14_renewal(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C14's renewal half, a companion of C10 (report item `c14-renewal`): read
    `/run/loom/lease` across one renewal, the renewal counter, the S3 record. Standalone
    (`lead.standalone`, C10 not selected) it waits for one renewal itself."""
    row = ctx.ready_pod()
    t = ctx.timing
    bound = t.lease_renew_every_s + t.reconcile_every_s + 30  # §4 C14: 345 s
    before = renewals(ctx)
    e0 = lease_epoch(ctx, row)
    t0 = ctx.clock.monotonic()
    res.numbers.update(pod_id=row.pod_id, epoch_before=e0, renewals_before=before)
    e1 = e0
    while e1 == e0:
        if ctx.clock.monotonic() - t0 > bound:
            raise AcceptanceError(f"{LEASE_FILE} did not move within {bound:.0f} s ({e0})")
        ctx.sleep(LEASE_POLL_S)
        e1 = lease_epoch(ctx, row)
    moved_after = round(ctx.clock.monotonic() - t0, 1)
    # The manager writes the row and the record right after the pod's file.
    snap: dict[str, Any] = {}
    for _ in range(4):
        snap = lease_snapshot(ctx, row)
        if snap["pod_epoch"] == snap["row_lease_until"] == snap["record_lease_until"]:
            break
        ctx.sleep(5)
    after = renewals(ctx)
    res.numbers.update(
        epoch_after=e1,
        moved_by_s=e1 - e0,
        moved_after_s=moved_after,
        renewals_after=after,
        lease=snap,
    )
    problems: list[str] = []
    if snap["pod_epoch"] != snap["row_lease_until"]:
        problems.append(
            f"the pod's epoch {snap['pod_epoch']} != serving_pods.lease_until "
            f"{snap['row_lease_until']}"
        )
    if not snap["record_available"]:
        problems.append("the lease record cannot be read from the poolmgr container")
    elif snap["record_error"]:
        problems.append(f"reading serving/leases/{row.pod_id} failed: {snap['record_error']}")
    elif not snap["record_exists"]:
        problems.append(f"no record serving/leases/{row.pod_id}")
    else:
        if snap["record_lease_until"] != snap["row_lease_until"]:
            problems.append(
                f"the record's lease_until {snap['record_lease_until']} != serving_pods' "
                f"{snap['row_lease_until']}"
            )
        if snap["record_age_s"] is None or snap["record_age_s"] > bound:
            problems.append(f"the record is {snap['record_age_s']} s old (> {bound:.0f} s)")
    if before["error"] or after["error"]:
        problems.append(f"lease renewal errors: {before['error']:.0f} then {after['error']:.0f}")
    if after["ok"] <= before["ok"]:
        problems.append(f"renewals ok did not move ({before['ok']:.0f} -> {after['ok']:.0f})")
    check(not problems, "; ".join(problems))


# ---------------------------------------------------------------------------- C16

GPU_SCRIPT = (
    "nvidia-smi --query-gpu=index,name,driver_version --format=csv,noheader 2>/dev/null"
    " | sed 's/^/gpu /'\n"
    "echo \"cuda $(nvidia-smi 2>/dev/null | sed -n 's/.*CUDA Version: *\\([0-9.]*\\).*/\\1/p'"
    ' | head -n 1)"\n'
)


def has_metric(names: Iterable[str], want: str) -> bool:
    """Whether Prometheus text with these sample and family names exposes `want` (a
    counter's family drops `_total`, a histogram's samples add `_bucket`/`_count`)."""
    got = set(names)
    candidates = {want, f"{want}_bucket", f"{want}_count", f"{want}_sum"}
    if want.endswith("_total"):
        candidates.add(want.removesuffix("_total"))
    return bool(got & candidates)


def gpu_name_matches(smi_name: str, gpu_type_id: str | None) -> bool:
    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", s.lower().replace("nvidia", "")).strip()

    if not gpu_type_id:
        return False
    a, b = norm(smi_name), norm(gpu_type_id)
    return a == b or a in b or b in a


def c16(ctx: SessionCtx, res: ItemResult) -> None:
    """C16: metric names and GPU fields (README 5)."""
    row = ctx.ready_pod()
    m = probe(ctx, "proxy-metrics", {"model": ctx.model, "pod_id": row.pod_id}, timeout=60)
    names = list(m.get("names") or [])
    present = {n: has_metric(names, n) for n in REQUIRED_VLLM}
    cache = sorted({n for n in names if "cache" in n})
    f = fields(pod_sh(ctx, row, GPU_SCRIPT))
    gpus: list[dict[str, Any]] = []
    for line in f.get("gpu", []):
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3 and parts[0].isdigit():
            gpus.append({"index": int(parts[0]), "name": parts[1], "driver": parts[2]})
    cuda = first(f, "cuda", "")
    res.numbers.update(
        pod_id=row.pod_id,
        metrics_status=m.get("status"),
        required_metrics=present,
        cache_metrics=cache,
        vllm_metric_names=len([n for n in names if n.startswith("vllm:")]),
        gpus=gpus,
        driver_version=gpus[0]["driver"] if gpus else None,
        cuda_version=cuda or None,
        gpu_type_id=row.gpu_type_id,
        gpu_count=row.gpu_count,
    )
    if not cache:
        res.notes.append("no KV-cache or prefix-cache metric names (M5 reads them)")
    problems: list[str] = []
    if not m.get("ok"):
        problems.append(f"/metrics through the proxy: {m.get('status')} {m.get('error')}")
    missing = [n for n, ok in present.items() if not ok]
    if m.get("ok") and missing:
        problems.append(f"vLLM metrics missing: {missing}")
    if not gpus:
        problems.append("nvidia-smi's GPU name and driver did not parse")
    if not re.fullmatch(r"\d+\.\d+", cuda):
        problems.append(f"the CUDA version did not parse ({cuda!r})")
    if row.gpu_count is not None and len(gpus) != row.gpu_count:
        problems.append(f"nvidia-smi lists {len(gpus)} GPUs, the pod has {row.gpu_count}")
    wrong = [g["name"] for g in gpus if not gpu_name_matches(g["name"], row.gpu_type_id)]
    if wrong:
        problems.append(f"GPU names {wrong} do not match gpu_type_id {row.gpu_type_id!r}")
    if len({g["driver"] for g in gpus}) > 1:
        problems.append(f"different drivers per GPU: {gpus}")
    check(not problems, "; ".join(problems))


# ---------------------------------------------------------------------------- C18


def session_since(ctx: SessionCtx) -> dt.datetime | None:
    """Where this session's spend starts: its C0 (rows of earlier sessions are
    terminated by then), else the first create; for the teardown command, M4's start."""
    if ctx.phase == "teardown":
        # From the balance recorded at M4's first paid C0 (the window C18 reconciles).
        return ctx.start.balance_baseline_at or ctx.start.started_at
    if "c0" in ctx.windows:
        return ctx.windows["c0"][0]
    return ctx.first_create_at


def spend_micros(rows: Sequence[PodRow], since: dt.datetime | None, now: dt.datetime) -> int:
    if since is None:
        return 0
    return sum(billed_micros(r, since=since, now=now) for r in rows)


def settle(ctx: SessionCtx, read: Any, empty: Any) -> tuple[Any, float]:
    """`read()` until `empty(value)` or `SETTLE_S`; returns the last value and the wait."""
    t0 = ctx.clock.monotonic()
    value = read()
    while not empty(value) and ctx.clock.monotonic() - t0 < SETTLE_S:
        ctx.sleep(SETTLE_POLL_S)
        value = read()
    return value, round(ctx.clock.monotonic() - t0, 1)


def earlier_evidence(ctx: SessionCtx, after: dt.datetime | None) -> dict[str, Any] | None:
    """In mode m3 the poolmgr container holds neither the RunPod key nor the lease
    writer's credentials (deploy.py, `m4_secrets`): the newest earlier C18 (the teardown
    run before the switch, else a session's) that saw RunPod's pods and the lease prefix
    empty, checked after the last row ended."""
    best: dict[str, Any] | None = None
    for name in ("m4-teardown.json", "m4-70b.json", "m4-8b.json"):
        path = ctx.acceptance_dir / name
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for item in doc.get("items") or []:
            if item.get("item") != "c18":
                continue
            n = item.get("numbers") or {}
            checked = parse_time(n.get("checked_at"))
            if checked is None or n.get("runpod_pods") != [] or n.get("lease_keys") != []:
                continue
            if after is not None and checked < after:
                continue
            if best is None or checked > best["checked"]:
                best = {"file": name, "checked": checked}
    if best is None:
        return None
    return {"file": best["file"], "checked_at": best["checked"].isoformat()}


def c18_report(ctx: SessionCtx, name: str) -> dict[str, Any] | None:
    try:
        doc = json.loads((ctx.acceptance_dir / name).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def c18_numbers(doc: dict[str, Any] | None) -> tuple[str | None, dict[str, Any]]:
    """A report's C18 (status, numbers)."""
    for item in (doc or {}).get("items") or []:
        if item.get("item") == "c18":
            return item.get("status"), item.get("numbers") or {}
    return None, {}


def claiming_reports(ctx: SessionCtx, report: str, own: str) -> list[str]:
    """Every other session report on the box that may already have claimed `report`'s
    late charges: the other phase's, the moved-aside ones (`<name>.<mtime>.json`, an
    earlier run of a re-run session) and `--only` runs. Each claim counts, whatever its
    report's verdict: a late charge posts once, so it is claimed once."""
    names: set[str] = set()
    for name in SESSION_REPORTS:
        stem = name.removesuffix(".json")
        names.update(p.name for p in ctx.acceptance_dir.glob(f"{stem}*.json"))
    return sorted(names - {report, own})


def line_items_micros(ctx: SessionCtx, items: Any, problems: list[str]) -> int:
    """The operator's line items (§4 C18, §9 Q11): typed, priced, and each at most what
    the named earlier session's own C18 recorded as its shortfall (spend - drop) less what
    other reports already claimed from it. Anything else is a problem; returns their sum."""
    if items in (None, []):
        return 0
    if not isinstance(items, list):
        problems.append(f"line_items is not a list: {items!r}")
        return 0
    if ctx.phase == "teardown":
        problems.append(
            "line items in the teardown: M4's whole spend is in its window, the gap must"
            " close by itself"
        )
        return 0
    own = f"m4-{ctx.phase}.json"
    claims: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("kind") != LINE_ITEM_KIND:
            problems.append(f"line item of an unknown kind: {item!r} (only {LINE_ITEM_KIND})")
            continue
        report = item.get("report")
        if report not in SESSION_REPORTS or report == own:
            problems.append(f"line item for {report!r}: not an earlier session's report")
            continue
        try:
            amount = usd_micros(Decimal(str(item.get("usd"))))
        except (InvalidOperation, ValueError):
            problems.append(f"line item amount {item.get('usd')!r} is not a number")
            continue
        if amount <= 0:
            problems.append(f"line item amount {item.get('usd')!r} is not positive")
            continue
        claims[report] = claims.get(report, 0) + amount
    for report, claimed in sorted(claims.items()):
        status, numbers = c18_numbers(c18_report(ctx, report))
        shortfall = numbers.get("shortfall_usd")
        if status != "PASS" or shortfall is None:
            problems.append(f"{report} has no passed C18 with a recorded shortfall")
            continue
        earlier = 0
        for other in claiming_reports(ctx, report, own):
            _, n = c18_numbers(c18_report(ctx, other))
            for it in (n.get("manual") or {}).get("line_items") or []:
                if isinstance(it, dict) and it.get("report") == report:
                    with contextlib.suppress(InvalidOperation, ValueError):
                        earlier += usd_micros(Decimal(str(it.get("usd"))))
        room = usd_micros(Decimal(str(shortfall))) - earlier
        if claimed > room:
            problems.append(
                f"line items claim ${usd(claimed)} of {report}'s late charges, more than its"
                f" recorded shortfall left (${usd(max(room, 0))})"
            )
    return sum(claims.values())


def balance_drop(ctx: SessionCtx, res: ItemResult, balance: int) -> tuple[int | None, str]:
    """The balance's drop over C18's window: since this session's C0 (its recorded
    balance), or for the teardown since the first paid C0's (m4-start.json). Returns (the
    drop or None, where the window starts)."""
    if ctx.phase == "teardown":
        base = ctx.start.balance_baseline_usd
        if base is None or ctx.start.balance_baseline_at is None:
            return None, "no balance recorded at M4's first paid C0 (m4-start.json)"
        res.numbers["balance_baseline_usd"] = str(base)
        return usd_micros(base) - balance, ctx.start.balance_baseline_at.isoformat()
    c0 = ctx.results.get("c0")
    raw = None if c0 is None else c0.numbers.get("balance_usd")
    try:
        at_c0 = usd_micros(Decimal(str(raw)))
    except (InvalidOperation, ValueError):
        return None, f"no balance recorded at this session's C0 ({raw!r})"
    res.numbers["balance_at_c0_usd"] = usd(at_c0)
    return at_c0 - balance, "this session's C0"


def manual_half(ctx: SessionCtx, res: ItemResult, spend: int) -> None:
    since = (
        " since M4's first paid C0 (m4-start.json)"
        if ctx.phase == "teardown"
        else " over this session"
    )
    prompt = C18_MANUAL_PROMPT
    prompt += f" Serving spend from serving_pods{since}: ${usd(spend)}."
    a = ctx.manual("c18", prompt)
    res.numbers["manual"] = a
    problems: list[str] = []
    if a.get("volumes") != 0:
        problems.append(f"network volumes: {a.get('volumes')}")
    if a.get("reaper_error") is not False or a.get("reaper_targets") != 0:
        problems.append(
            f"the reaper's dry run: error {a.get('reaper_error')}, "
            f"targets {a.get('reaper_targets')}"
        )
    if a.get("p1a_ok") is not True or a.get("p1b_ok") is not True:
        problems.append(f"P1a {a.get('p1a_ok')}, P1b {a.get('p1b_ok')}")
    if a.get("data_transfer_line") is not False:
        problems.append(f"a data-transfer line: {a.get('data_transfer_line')}")
    items = line_items_micros(ctx, a.get("line_items"), problems)
    try:
        balance = usd_micros(Decimal(str(a.get("balance_usd"))))
    except (InvalidOperation, ValueError):
        problems.append(f"balance_usd {a.get('balance_usd')!r} is not a number")
    else:
        drop, window = balance_drop(ctx, res, balance)
        if drop is None:
            problems.append(window)
        else:
            gap = drop - spend - items
            tolerance = max(usd_micros(C18_TOLERANCE_USD), math.ceil(spend * C18_TOLERANCE_SHARE))
            res.numbers.update(
                balance_usd=usd(balance),
                balance_window_from=window,
                balance_drop_usd=usd(drop),
                balance_minus_spend_usd=usd(drop - spend),
                shortfall_usd=usd(max(spend - drop, 0)),
                line_items_usd=usd(items),
                gap_usd=usd(gap),
                tolerance_usd=usd(tolerance),
            )
            if abs(gap) > tolerance:
                problems.append(
                    f"the accrual does not match RunPod's charge: |balance drop ${usd(drop)} -"
                    f" spend ${usd(spend)} - line items ${usd(items)}| > ${usd(tolerance)}:"
                    " fix the accrual"
                )
    check(not problems, "C18 MANUAL: " + "; ".join(problems))


def c18(ctx: SessionCtx, res: ItemResult) -> None:
    """C18: teardown verified. The driver has already run `ctx.stop_and_wait` (its result
    is `ctx.report.stopping`); `ctx.stopping` is True, so `checkpoint` never raises.
    Also the body of `loom-m4-acceptance teardown` (`ctx.phase == "teardown"`)."""
    now = ctx.clock.now()
    stopping = ctx.report.stopping or {}
    rows = ctx.rows()
    live = [r for r in rows if r.live]
    unmarked = [r for r in rows if not r.live and (r.terminated_at is None or not r.terminated_by)]
    spend = spend_micros(rows, session_since(ctx), now)
    flags = pod_ops(ctx, "preflight")
    mock = bool(flags.get("mock_backend"))
    paid = ctx.phase in ("8b", "70b")
    res.numbers.update(
        checked_at=now.isoformat(),
        stopped_after_s=stopping.get("stopped_after_s"),
        fallback_terminated=stopping.get("fallback_terminated"),
        still_live_after_stop=stopping.get("still_live"),
        rows=len(rows),
        live_rows=[r.pod_id or r.pod_name for r in live],
        rows_without_termination=[r.pod_id or r.pod_name for r in unmarked],
        session_spend_usd=usd(spend),
        # the dev stack's local provider (`rehearse --local`) is mock pods too
        serving_mode="m3" if mock else ("dev" if flags.get("dev_env") else "m4"),
        serving_yaml=flags.get("serving_yaml"),
    )
    problems: list[str] = []
    if live:
        problems.append(f"serving_pods rows still live: {res.numbers['live_rows']}")
    if unmarked:
        problems.append(
            f"terminated rows without terminated_by/at: {res.numbers['rows_without_termination']}"
        )
    if ctx.rehearsal:
        res.notes.append("rehearsal (mock backend): no RunPod list, lease prefix or MANUAL half")
    elif flags.get("p6_runpod_key"):
        pods, waited = settle(ctx, lambda: pod_ops(ctx, "list-pods"), lambda v: v == [])
        res.numbers.update(runpod_pods=pods, runpod_settled_after_s=waited)
        if pods:
            problems.append(f"RunPod still lists pods: {pods}")
    else:
        res.numbers["runpod_pods"] = None
        if paid:
            problems.append("no RunPod key in the poolmgr container: RunPod's pods not listed")
    if not ctx.rehearsal:
        if flags.get("p10_lease_bucket"):
            rec, waited = settle(
                ctx,
                lambda: probe(ctx, "lease-prefix", timeout=60),
                lambda v: not v.get("available") or v.get("keys") == [],
            )
            res.numbers["lease_keys"] = rec.get("keys") if rec.get("available") else None
            res.numbers["lease_settled_after_s"] = waited
            if not rec.get("available"):
                problems.append("the lease prefix cannot be listed from the poolmgr container")
            elif rec.get("error") or not isinstance(rec.get("keys"), list):
                res.numbers["lease_keys"] = None
                problems.append(f"listing the lease prefix failed: {rec.get('error')}")
            elif rec.get("keys"):
                problems.append(f"lease records left: {rec['keys']}")
        else:
            res.numbers["lease_keys"] = None
            if paid:
                problems.append("no lease bucket in the poolmgr container: prefix not listed")
    if ctx.phase == "teardown":
        if not mock:
            problems.append(
                "the box is not in mode m3 yet: run `loom-deploy apply --serving m3`, then "
                "`loom-m4-acceptance teardown` again (this run checked RunPod and the lease "
                "prefix; that one checks the mode)"
            )
        if res.numbers.get("runpod_pods") is None or res.numbers.get("lease_keys") is None:
            ended = max((r.terminated_at for r in rows if r.terminated_at), default=None)
            ev = earlier_evidence(ctx, ended)
            res.numbers["earlier_c18"] = ev
            if ev is None:
                problems.append(
                    "mode m3 cannot list RunPod's pods or the lease prefix, and no earlier C18 "
                    "(m4-teardown.json, m4-70b.json, m4-8b.json) saw both empty after the last "
                    "pod ended"
                )
            else:
                res.notes.append(
                    "RunPod's pods and the lease prefix: empty in "
                    f"{ev['file']} at {ev['checked_at']}"
                )
    check(not problems, "; ".join(problems))
    if not ctx.rehearsal:
        manual_half(ctx, res, spend)
