"""M4 acceptance items on load and the CA rollover: C8 (a companion of C10), C10, C11,
C19 (docs/phase1-m4-spec.md §4, §5, §9 Q10).

- C10 (§5 "Load test"): the Lab's own requests at the Lab's own times (the prepared sets,
  P13), open loop, 3 repetitions on each of two paths, interleaved on the same pod
  (`C10_ORDER`): through `http://gateway:8080/v1` from the `acceptance` container (the
  gateway path), and straight to the pod from the poolmgr container with the manager's
  client certificate (the direct path). Both paths' client is the same program,
  `m4_c10_direct`, a process of its own per repetition (§9 Q14, c3): the driver's child
  on the gateway path, piped into the poolmgr container on the direct path. Both keep
  their connections alive. Combined as the Lab combines them (bench's `log_mean_ci`) and
  judged by `m4_c10_judge`: the old rule of §9 Q3 on the gateway path (c), the direct
  path against the Lab with its raw RTT (a), the gateway path against the direct path +
  10 ms (b), each request's time outside the pod round trip, gateway within 10 ms of
  direct at p95 (c2, §9 Q14), connection reuse per pair (r). §9 Q11 ("A miss is a
  fail"): a product event (the gateway CPU-bound, restarted, reloading its certificate or
  not answering its metrics, the pod changed, gateway 5xx) or a rule missed on valid
  inputs is a miss and fails C10; an attempt whose test client fell behind, whose
  `acceptance` container sat at its CPU limit or that misses a measurement is invalid,
  and only that is re-run, once; c2 without its per-request data is not run (C10 NOT
  RUN). Both paths' preflights run first, each once. C10 writes a records file beside the
  report (`write_records`): every request's client times and a docker-stats timeline.
- C8 (§5 "RTT"): `loom_gateway_upstream_rtt_seconds` per replica over C10's gateway
  windows (C10 snapshots the histogram at each window's start and end and hands the deltas
  over in `ctx.shared["c10_rtt"]`), the direct path's raw min_rtt samples
  (`ctx.shared["c10_direct_rtt"]`), plus 20 TCP connects from the poolmgr container.
- C11: M1 item d's `overhead_probe.py` piped into the poolmgr container against the real
  pod, 400 pairs in epochs on new connections on both paths; the tenant key and the pod
  token travel on stdin (`M4_DATA`), never in argv (§7 "Secrets"; item d passes
  `--api-key` in argv, which M4 refuses).
- C19: runbook-pod-ca.md steps 1-3 as MANUAL steps while a light canaried request loop
  runs (§9 Q11): 30 s of it before step 1 and after the last adoption must all succeed; a
  failed request passes only as a 503 `model_unavailable` inside its step's measured
  restart window (the recreated manager's StartedAt to the last pool read before the pod
  showed up re-keyed, plus the gateway's 1 s pool cache) whose `Retry-After` is an integer
  of seconds from 1 to 240 (user, 2026-12-06). Also the manager's adoption after
  each restart, the pod's certificate issuer before and after the switch, the trust-failure
  lines (B20's list) in every manager's log (read before the next apply) and the
  gateway's, its `upstream attempt failed` lines outside a window, and the pod proxy's
  `TLS handshake with <EIP>` and `reload failed` lines: counted, never printed.

The prepared request sets (P13) are read with `loom_devstack.m4_requests.load_set`, the
reader of the layout `loom-m4-requests build` writes: it verifies `manifest.json` (a flat
`{<file name>: <sha256>}`), `sets.json` (`loom-m4-requests/1`) and the phase's
`<workload>-<phase>.jsonl` before it reads the repetitions. The Lab CSVs are found under
`--lab-root` (`ctx.args.lab_root`, default `/app`, where the image puts them), else under
`LOOM_M4_LAB_DIR`.

Every number goes to `res.numbers`; nothing here prints or records a key, a token, the
pool hash or log text. Scripts piped into the poolmgr container print counts, times,
serials and CA names only.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import dataclasses
import datetime as dt
import gzip
import hashlib
import itertools
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from loom_bench.client.openai_stream import PreparedRequest
from loom_bench.loadgen import native
from loom_bench.metrics.summary import RunSummary
from loom_bench.stats import percentile
from loom_devstack import m4_c10_judge as judge
from loom_devstack import m4_items_tls, m4_lab
from loom_devstack.acceptance import AcceptanceError, ItemResult, check, say
from loom_devstack.m4_requests import RequestSet, RequestSetError, load_set
from loom_devstack.m4_session import (
    SERVING_MODE,
    Lead,
    NotRun,
    PodRow,
    SessionCtx,
    SessionStop,
    redact,
    run_process,
    with_data,
)

# ---------------------------------------------------------------------------- constants

# §5: the generator runs in the compose network, past Caddy (m3-d measures that hop).
GATEWAY_INTERNAL = "http://gateway:8080/v1"
LAB_DIR_ENV = m4_lab.LAB_DIR_ENV


@dataclass(frozen=True)
class LabTarget:
    """The Lab row C10 is judged against (§5's table)."""

    leaderboard: str  # repository-relative CSV
    workload: str
    config: str
    gpus: int
    sweep: str | None = None  # the load-sweep CSV (70B), recorded as a cross-check


LAB: dict[str, LabTarget] = {
    "8b": LabTarget(m4_lab.LEADERBOARD_8B, "chat-sharegpt", "bf16", 1),
    "70b": LabTarget(
        m4_lab.LEADERBOARD_70B, "fixed-1k-1k", "vllm-tp2-fp8", 2, sweep=m4_lab.LOAD_SWEEP_70B
    ),
}
# §3 step 1, §5 "The rehearsal's C10": one pair (gateway, direct) of the 8B set's rep 2 at
# the set's own rate and window (the 8B's C10: 2.21 req/s, 255 s with 45 s of warm-up, 60
# s of drain), through the same client program, records, (b) and c2 as the paid C10, on
# the mock backend set to the 8B's C10 shape (`C10_MOCK_SHAPE`) for C10 only; no Lab
# comparison (the mock is not vLLM). Rep 2 is the 8B session's pause-free repetition,
# the one the shape below was taken from.
REHEARSAL_SET = "8b"
REHEARSAL_REP = 2
# The 8B's C10 shape (its session on release 24324b4, 2026-12-09: C10 gateway rep 2, the
# gateway's request log, 611 requests), for the mock engine (`loom_bench.mock`, set by
# `m4_mock_engine` through its `/mock/timing`):
# - one decode step for every running stream, 37.75 ms (the median TPOT; p5 30.8, p95
#   42.1 ms), never lengthened by a prefill (`step_clock`, the per-sequence and prefill
#   costs 0);
# - the first token on the first step after a delay: the pod's first-token time
#   (`upstream_first_token_ms` minus the connection's min RTT) fits 116.47 ms + 0.0760 ms
#   per prompt token (least squares); the mock's first token comes 1.5 steps after its
#   delay on average (half a step to the next step's start, then that step), so the delay
#   is 116.47 - 1.5 x 37.75 = 59.85 ms + 0.076 ms per uncached prompt token, counted by the
#   mock's tokenizer (about one per word, digit or symbol), not Qwen3's;
# - token counts and arrivals: the requests themselves (rep 2: each request's max_tokens
#   with ignore_eos, at its arrival time).
# Not in it: vLLM's queueing tail (the fit's residual p95 is +115 ms), steps that a prefill
# lengthens, and the engine pause of rep 0 and rep 1.
C10_MOCK_SHAPE: dict[str, Any] = {
    "step_clock": True,
    "step_base_ms": 37.75,
    "decode_ms_per_seq": 0.0,
    "prefill_ms_per_token": 0.0,
    "first_token_delay_ms": 59.85,
    "first_token_delay_ms_per_token": 0.076,
}
MOCK_MODULE = "m4_mock_engine"
# §5's table: the Lab's window (duration, warmup, drain; the profiles cited there) and its
# 3 repetitions. C0 checks the prepared set against them before any paid pod exists.
LAB_WINDOW: dict[str, tuple[float, float, float]] = {
    "8b": (255.0, 45.0, 60.0),
    "70b": (180.0, 30.0, 90.0),
}
LAB_REPETITIONS = 3

# §9 Q3 and Q10, the pass rules (m4_c10_judge); §5, the invalid-run rules.
RTT_MARGIN_MS = judge.GATEWAY_BUDGET_MS  # TTFT p95 <= Lab high + RTT p95 + 10 ms (c), (b)
MAX_ERROR_RATE = judge.MAX_ERROR_RATE
SEND_LAG_P99_MS = 50.0
# §9 Q10: each plan runs on both paths, on the same pod. The order G D | D G | D G puts
# each path at the same mean position (G 1, 4, 6; D 2, 3, 5: as D G | G D | D G does), so
# the engine's linear drift falls on both, and never runs two gateway repetitions in a
# row: the gateway keeps idle pod connections 60 s, so a gateway repetition right after
# another would start with the first one's peak pool while the direct generator (a new
# process each time) starts cold. Before each gateway repetition comes a direct one
# (longer than 60 s) or, for the first, only the 3 preflight streams (one connection, as
# the trickle's). The rehearsal's one plan: (gateway, direct).
C10_ORDER: tuple[tuple[str, str], ...] = (
    ("gateway", "direct"),
    ("direct", "gateway"),
    ("direct", "gateway"),
)
# C10's load client, both paths (the user's decision D3, c3, 2026-12-09): the same
# program, a process of its own for every repetition; the direct path's in the poolmgr
# container, the gateway path's in the driver's own container (`Deps.local_module`).
DIRECT_MODULE = "m4_c10_direct"
CLIENT_MODULE = DIRECT_MODULE
DIRECT_CPU_SLICE_S = 5.0  # m4_c10_direct.CPU_SLICE_S (piped, not imported here)
# The direct repetition starts this long after the driver starts the exec, so the program
# text (the repetition's requests, up to a few MB) is read and compiled before its t0.
DIRECT_START_LEAD_S = 20.0
# The gateway repetition's, a local process (no `docker exec`, no pipe into another
# container): its imports and its program text before its t0. Counted in its repetition's
# `C10_REP_OVERHEAD_S` (the in-process generator before 2026-12-09 had none), so C10's
# planned length is unchanged (§6).
GATEWAY_START_LEAD_S = 10.0
# The gateway client's t0 may be this much after its planned start at most. The window's
# observer (its docker stats, the gateway's metrics snapshots behind (r), (c)'s RTT term,
# the CPU and restart checks) is anchored to the planned start; the in-process generator
# before 2026-12-09 shared its t0, so they could not drift apart. A later start leaves
# the end of the load unobserved: C10 fails (a client failure, never an invalid attempt).
GATEWAY_START_LATE_MAX_S = 0.5
DIRECT_EXEC_SLACK_S = 90.0  # the exec's timeout past start lead + duration + drain
STOP_JOIN_S = 15.0  # after stopping a repetition's generator, wait this long for its exec
C10_REP_OVERHEAD_S = 30.0  # per repetition, snapshots and setup (§6)
# Both paths' clients keep idle connections 60 s: below the gateway's and the pod
# proxy's 75 s, equal to the gateway's own upstream pool's (loom_gateway.routing).
CLIENT_KEEPALIVE_S = 60.0
PREFLIGHT_STREAMS = 3
PREFLIGHT_MAX_TOKENS = 8
PREFLIGHT_TIMEOUT_S = 60.0
# 3 streams one after the other through a gateway that reuses its pod connections open at
# most one (none if an idle one is pooled); one per stream opens at least 2.
GATEWAY_PREFLIGHT_MAX_NEW = 1
LOG_SLACK_S = 30.0  # `docker logs --until`: a request line is written at its settle
# Rule c2's join: a request id not in the gateway log's first read is looked for once more,
# in the same range, this long after (the log copier's delay; the same evidence).
LOG_REREAD_WAIT_S = 5.0
# Neither the gateway nor `acceptance` has a CPU limit (`deploy/compose.prod.yml`); each is
# one Python process, so one core (100% in `docker stats`) is where it stalls. A window is
# invalid when either sits at >= 95% of that for 3 samples in a row (15 s at 5 s apart).
CPU_LIMIT_PCT = 100.0
CPU_AT_LIMIT = 0.95
CPU_AT_LIMIT_RUN = 3
STATS_EVERY_S = 5.0
# §9 Q11 (the user, 2026-12-05: "A miss is a fail"): only an invalid attempt is re-run,
# once; a miss is never re-run (it was re-run once under §9 Q3's first answer).
INVALID_RERUNS = 1
MISS_RERUNS = 0
SUBSTRINGS = 20  # C12: 20 distinctive 40-character substrings of C10's prompts
SUBSTRING_LEN = 40

RTT_METRIC = "loom_gateway_upstream_rtt_seconds"
OVERHEAD_METRIC = "loom_gateway_overhead_seconds"
UPSTREAM_CONNECT_METRIC = "loom_gateway_upstream_connect_seconds"
CERT_EXPIRY_METRIC = "loom_gateway_client_cert_expiry_seconds"
# The gateway's per-request upstream phases (wait, headers, first_byte, first_token), from
# the connection-reuse release on; read by name, "not available" before it.
GW_PHASE_METRIC = "loom_gateway_upstream_phase_seconds"
# The gateway's metrics inside the compose network, as the poolmgr container reaches them.
GATEWAY_METRICS_INTERNAL = "http://gateway:9100/metrics"
ENGINE_TTFT = "vllm:time_to_first_token_seconds"
ENGINE_E2E = "vllm:e2e_request_latency_seconds"

TCP_CONNECTS = 20
C11_PAIRS = 400
C11_P50_MS = 10.0
C11_ROTATE_EVERY = 20  # §9 Q10: new connections on both paths every 20 pairs (20 epochs)

C19_LOOP_EVERY_S = 2.0  # the light request loop: one short canaried request every 2 s
ADOPT_WAIT_S = 180.0  # after each step: the recreated manager re-keys and publishes the pod
# §9 Q11: C19's measured restart windows. The pool is read every 0.25 s all through C19,
# so a window's end (the last read before the pod showed up re-keyed, plus the gateway's
# pool cache) is known to a quarter second.
C19_ADOPT_POLL_S = 0.25
POOL_CACHE_TTL_S = 1.0  # the gateway's pool cache (loom_poolmgr.manager.POOL_CACHE_TTL_S)
C19_STEADY_S = 30.0  # before step 1 and after the last adoption: every request succeeds
C19_MAX_IDLE_S = 30.0  # the loop never stalls longer (it would miss a restart window)
C19_LOG_READS = 5  # a just-recreated container's log, read again (the same evidence)
C19_LOG_EVERY_S = 2.0
# User, 2026-12-06: each 503 `model_unavailable` inside a measured restart window carries
# `Retry-After: <integer seconds>` with 1 <= value <= 240; missing, not an integer, 0 or
# larger fails C19.
C19_RETRY_AFTER_MIN_S = 1
C19_RETRY_AFTER_MAX_S = 240
# B20's trust-failure markers (phase1-m3-spec.md, B20): in the gateway's `upstream attempt
# failed` lines and the manager's TLS lines. Counted in the logs, never printed.
TRUST_MARKERS = (
    "CERTIFICATE_VERIFY_FAILED",
    "TLSV1_ALERT_UNKNOWN_CA",
    "PEER_DID_NOT_RETURN_A_CERTIFICATE",
    "certificate required",
)
C19_STEPS = (
    (1, "add", "put pod-ca-next = the new CA's certificate (never its key)"),
    (2, "switch", "put pod-ca-next = the old CA's certificate, pod-ca = the new CA, "
     "poolmgr-client = new-ca's client certificate, delete the local directory"),
    (3, "drop", "put pod-ca-next = {}"),
)  # fmt: skip

# §5: the differences between the Lab's runs and M4's, listed (not as causes) with a miss.
CONFIG_DIFFERENCES = judge.KNOWN_DIFFERENCES


# ---------------------------------------------------------------------------- injectable I/O


class Deps:
    """The I/O the items do outside `ctx`, replaced in tests: the open- and closed-loop
    generators, their async sleep, the gateway's metrics page and log, `docker` commands
    from the `acceptance` container (stats, logs, ps), the box's memory, C10's gateway-path
    client (a local process, `local_module`, and its stop) and the period of C10's
    whole-item `docker stats` timeline (None: off)."""

    def __init__(self) -> None:
        self.run_open_loop: Callable[..., Any] = native.run_open_loop
        self.run_closed_loop: Callable[..., Any] = native.run_closed_loop
        self.sleep: Callable[[float], Any] = asyncio.sleep
        self.timeline_period_s: float | None = STATS_EVERY_S

    def local_module(self, name: str, *args: str, data: Any = None, timeout: float = 600) -> str:
        """`python - <args>` in the driver's own container (or, under `rehearse --local`,
        on the host), with `loom_devstack/<name>.py` and `M4_DATA` on stdin, as
        `PoolmgrExec.module` runs it in the poolmgr container: the data (the tenant's key
        included) never in argv. Its stdout; a failure raises with the stderr tail."""
        source = (Path(__file__).parent / f"{name}.py").read_text()
        code, out, err = run_process([sys.executable, "-", *args], with_data(source, data), timeout)
        if code != 0:
            raise AcceptanceError(
                f"python - {' '.join(args[:1])}: exit {code}: {redact(err)[-500:]}"
            )
        return out

    def local_stop(self, run_id: str) -> None:
        """Stop a local C10 repetition (`m4_c10_direct.stop`: the stop marker, then SIGTERM
        to the process whose command line holds the run id)."""
        from loom_devstack import m4_c10_direct

        m4_c10_direct.stop(run_id)

    def metrics(self, url: str) -> str:
        return httpx.get(url, timeout=10, trust_env=False).text

    def docker(self, ctx: SessionCtx, *argv: str, timeout: float = 60) -> tuple[str, str]:
        code, out, err = ctx.poolmgr.runner(["docker", *argv], None, timeout)
        if code != 0:
            raise AcceptanceError(f"docker {' '.join(argv[:2])}: exit {code}: {err[-300:]}")
        return out, err

    def gateway_logs(
        self, ctx: SessionCtx, since: dt.datetime, until: dt.datetime
    ) -> list[str] | None:
        """The gateway container's log lines between two times, or None (no container,
        no `docker logs`: on the box the log driver is awslogs, and `docker logs` reads
        Docker's local cache of it)."""
        try:
            out, _ = self.docker(
                ctx,
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={ctx.poolmgr.project}",
                "--filter",
                "label=com.docker.compose.service=gateway",
            )
            ids = out.split()
            if len(ids) != 1:
                return None
            out, err = self.docker(
                ctx,
                "logs",
                "--since",
                since.isoformat(),
                "--until",
                until.isoformat(),
                ids[0],
                timeout=120,
            )
        except Exception:
            return None
        return (out + "\n" + err).splitlines()

    def meminfo(self) -> dict[str, int] | None:
        """/proc/meminfo in kB (the host's, read from the container), or None."""
        path = Path("/proc/meminfo")
        if not path.is_file():
            return None
        out = {}
        for line in path.read_text().splitlines():
            m = re.match(r"(\w+):\s+(\d+)", line)
            if m:
                out[m.group(1)] = int(m.group(2))
        return out


DEPS = Deps()


# ---------------------------------------------------------------------------- the Lab (P12)


@dataclass(frozen=True)
class Figure:
    """A Lab figure: the point and its 95% interval (the leaderboard's `_lo`/`_hi`)."""

    mean: float
    lo: float
    hi: float

    def to_json(self) -> dict[str, float]:
        return {"mean": self.mean, "lo": self.lo, "hi": self.hi}


@dataclass(frozen=True)
class LabFigures:
    source: str
    workload: str
    config: str
    rate_req_s: float
    ttft_p95_ms: Figure
    tpot_p95_ms: Figure
    output_tok_s: Figure
    sweep: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "workload": self.workload,
            "config": self.config,
            "rate_req_s": self.rate_req_s,
            "ttft_p95_ms": self.ttft_p95_ms.to_json(),
            "tpot_p95_ms": self.tpot_p95_ms.to_json(),
            "output_tok_s": self.output_tok_s.to_json(),
            "sweep": self.sweep,
        }


def lab_roots(args: Any) -> list[Path]:
    roots = []
    if getattr(args, "lab_root", None):
        roots.append(Path(args.lab_root))
    if os.environ.get(LAB_DIR_ENV):
        roots.append(Path(os.environ[LAB_DIR_ENV]))
    return roots


def find_lab_file(rel: str, roots: Sequence[Path]) -> Path:
    for root in roots:
        if (root / rel).is_file():
            return root / rel
    where = ", ".join(str(r) for r in roots) or "nowhere"
    raise AcceptanceError(f"the Lab file {rel} is not under {where} (P12)")


def _csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _figure(row: dict[str, str], key: str, source: str) -> Figure:
    try:
        return Figure(float(row[key]), float(row[f"{key}_lo"]), float(row[f"{key}_hi"]))
    except (KeyError, ValueError):
        raise AcceptanceError(f"{source}: the Lab row has no {key} with its interval") from None


def lab_figures(phase: str, roots: Sequence[Path]) -> LabFigures:
    """The phase's Lab row (§5's table) from the leaderboard CSV: the open-loop row of the
    config on the workload; its goodput load is C10's rate."""
    t = LAB[phase]
    path = find_lab_file(t.leaderboard, roots)
    rows = [
        r
        for r in _csv(path)
        if r.get("workload") == t.workload
        and r.get("config") == t.config
        and r.get("load_mode") == "open_loop"
    ]
    if len(rows) != 1:
        raise AcceptanceError(f"{t.leaderboard}: {len(rows)} rows for {t.config} on {t.workload}")
    row = rows[0]
    sweep = None
    if t.sweep is not None:
        rate = float(row["goodput_load"])
        hits = [
            r
            for r in _csv(find_lab_file(t.sweep, roots))
            if r.get("config") == t.config
            and r.get("workload") == t.workload
            and math.isclose(float(r.get("load_req_s") or "nan"), rate)
        ]
        sweep = {"file": t.sweep, "row": hits[0] if len(hits) == 1 else None}
    return LabFigures(
        source=t.leaderboard,
        workload=t.workload,
        config=t.config,
        rate_req_s=float(row["goodput_load"]),
        ttft_p95_ms=_figure(row, "ttft_p95_ms", t.leaderboard),
        tpot_p95_ms=_figure(row, "tpot_p95_ms", t.leaderboard),
        output_tok_s=_figure(row, "goodput_output_tok_s", t.leaderboard),
        sweep=sweep,
    )


# ---------------------------------------------------------------------------- request sets (P13)


@dataclass(frozen=True)
class RepPlan:
    """One repetition as C10 sends it."""

    rep: int
    seed: int
    arrivals: list[float]
    requests: list[PreparedRequest]
    duration_s: float
    warmup_s: float
    drain_timeout_s: float
    request_timeout_s: float
    max_inflight: int
    rate_req_s: float

    @property
    def planned_s(self) -> float:
        return self.duration_s + self.drain_timeout_s


def check_load_inputs(requests_dir: Path, phase: str, roots: Sequence[Path]) -> list[str]:
    """C0's free checks of what C10 reads (§4 C0, §5), so a set or Lab row C10 would
    refuse fails before the first create instead of after ~30 min of pod time: the
    phase's set loads (`sets.json`, the set, its sha256, size and rep counts), its
    workload is the Lab row's, it has the Lab's 3 repetitions and §5's window, the Lab
    CSV row parses, and the set's rate is the row's goodput load."""
    out: list[str] = []
    try:
        rset = load_set(requests_dir, phase)
    except (RequestSetError, OSError, ValueError, KeyError, TypeError) as e:
        out.append(f"request set {phase}: {e}"[:300])
        rset = None
    try:
        lab = lab_figures(phase, roots)
    except (AcceptanceError, OSError, ValueError, KeyError) as e:
        out.append(f"Lab row {phase}: {e}"[:300])
        lab = None
    if rset is None:
        return out
    target = LAB[phase]
    if rset.info.get("workload") != target.workload:
        out.append(
            f"request set {phase}: workload {rset.info.get('workload')!r}, not {target.workload}"
        )
    if not rset.reps:
        out.append(f"request set {phase}: no repetitions")
        return out
    if len(rset.reps) != LAB_REPETITIONS:
        out.append(
            f"request set {phase}: {len(rset.reps)} repetitions, not the Lab's {LAB_REPETITIONS}"
        )
    try:
        plans = plan_reps(rset, rehearsal=False)
    except (KeyError, ValueError, TypeError) as e:
        out.append(f"request set {phase}: no window or rate: {e}"[:300])
        return out
    want = LAB_WINDOW[phase]
    got = (plans[0].duration_s, plans[0].warmup_s, plans[0].drain_timeout_s)
    if got != want:
        out.append(
            f"request set {phase}: window {got} (duration, warmup, drain s), not §5's {want}"
        )
    if lab is not None and not math.isclose(lab.rate_req_s, plans[0].rate_req_s, rel_tol=1e-9):
        out.append(
            f"request set {phase}: rate {plans[0].rate_req_s}, not the Lab row's {lab.rate_req_s}"
        )
    unbounded = sum(1 for p in plans for q in p.requests if not has_max_tokens(q))
    if unbounded:
        out.append(
            f"request set {phase}: {unbounded} requests without max_tokens (C10's direct path"
            " sends the gateway's body, which needs one, §5)"
        )
    return out


def has_max_tokens(req: PreparedRequest) -> bool:
    """An explicit max_tokens (chat: or max_completion_tokens), so the gateway's body and
    the direct path's are the same (`m4_c10_direct.upstream_payload`)."""
    keys = ("max_tokens", "max_completion_tokens") if req.endpoint == "chat" else ("max_tokens",)
    return any(
        isinstance(req.payload.get(k), int) and not isinstance(req.payload.get(k), bool)
        for k in keys
    )


def plan_reps(rset: RequestSet, *, rehearsal: bool) -> list[RepPlan]:
    """The repetitions C10 sends: every repetition of the set at its own rate and window;
    in the rehearsal only `REHEARSAL_REP`, the same way (one pair)."""
    info = rset.info
    timeout = float(info.get("request_timeout_s") or 600.0)
    inflight = int(info.get("max_inflight") or 4096)
    reps = rset.reps
    if rehearsal:
        reps = [r for r in rset.reps if r.rep == REHEARSAL_REP]
        if not reps:
            raise ValueError(f"the request set has no repetition {REHEARSAL_REP} to rehearse")
    return [
        RepPlan(
            rep=r.rep,
            seed=r.seed,
            arrivals=r.arrivals,
            requests=r.requests,
            duration_s=float(info["duration_s"]),
            warmup_s=float(info.get("warmup_s") or 0.0),
            drain_timeout_s=float(info.get("drain_timeout_s") or 60.0),
            request_timeout_s=timeout,
            max_inflight=inflight,
            rate_req_s=float(info["rate_req_s"]),
        )
        for r in reps
    ]


def prompt_text(req: PreparedRequest) -> str:
    """The text the request puts in front of the engine (chat messages or a prompt)."""
    body = req.payload
    if isinstance(body.get("prompt"), str):
        return str(body["prompt"])
    parts = []
    for m in body.get("messages") or []:
        content = m.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return "\n".join(parts)


def sample_substrings(
    requests: Sequence[PreparedRequest], n: int = SUBSTRINGS, length: int = SUBSTRING_LEN
) -> list[str]:
    """C12: `n` distinctive substrings of `length` characters from the prompts: one per
    prompt, from prompts spread evenly over `requests`, at the middle of the prompt's
    longest line (grep -F -f - reads one pattern per line); with fewer prompts than `n`, a
    second pass takes them at a quarter and three quarters, and so on. Each has at least 12
    different characters and is not all digits. Deterministic."""
    out: list[str] = []
    seen: set[str] = set()
    lines = []
    for req in requests:
        longest = max((ln.strip() for ln in prompt_text(req).splitlines()), key=len, default="")
        if len(longest) >= length:
            lines.append(longest)
    if not lines:
        return out
    step = max(1, len(lines) // n)
    order = list(range(0, len(lines), step)) + [i for i in range(len(lines)) if i % step]
    for frac in (0.5, 0.25, 0.75, 0.125, 0.875, 0.375, 0.625):
        for i in order:
            if len(out) >= n:
                return out
            line = lines[i]
            at = int((len(line) - length) * frac)
            cand = line[at : at + length]
            if len(set(cand)) >= 12 and not cand.replace(" ", "").isdigit() and cand not in seen:
                out.append(cand)
                seen.add(cand)
    return out


# ---------------------------------------------------------------------------- Prometheus histograms


@dataclass
class Hist:
    """One histogram series: cumulative bucket counts by upper bound, count, sum."""

    buckets: dict[float, float] = field(default_factory=dict)
    count: float = 0.0
    sum: float = 0.0

    def minus(self, before: Hist | None) -> Hist:
        if before is None:
            return Hist(dict(self.buckets), self.count, self.sum)
        return Hist(
            {le: v - before.buckets.get(le, 0.0) for le, v in self.buckets.items()},
            self.count - before.count,
            self.sum - before.sum,
        )

    def plus(self, other: Hist) -> Hist:
        les = set(self.buckets) | set(other.buckets)
        return Hist(
            {le: self.buckets.get(le, 0.0) + other.buckets.get(le, 0.0) for le in les},
            self.count + other.count,
            self.sum + other.sum,
        )

    def quantile(self, q: float) -> float | None:
        """Prometheus' `histogram_quantile`: linear inside the bucket that holds rank
        q x count; the highest finite bound when it falls in +Inf. None when empty."""
        if self.count <= 0 or not self.buckets:
            return None
        rank = q * self.count
        prev_le, prev_n = 0.0, 0.0
        for le in sorted(self.buckets):
            n = self.buckets[le]
            if n >= rank:
                if math.isinf(le):
                    return prev_le
                if n == prev_n:
                    return le
                return prev_le + (le - prev_le) * (rank - prev_n) / (n - prev_n)
            prev_le, prev_n = le, n
        return prev_le

    def lower_edge(self, q: float) -> float | None:
        """The lower bound of the bucket that holds rank q x count (0 for the first
        bucket; the highest finite bound when it falls in +Inf): no value inside a bucket
        is ever above it. None when empty."""
        if self.count <= 0 or not self.buckets:
            return None
        rank = q * self.count
        prev_le = 0.0
        for le in sorted(self.buckets):
            if self.buckets[le] >= rank:
                return prev_le
            prev_le = le
        return prev_le

    def summary_ms(self) -> dict[str, Any]:
        def ms(v: float | None) -> float | None:
            return None if v is None else round(v * 1000, 3)

        return {
            "n": int(self.count),
            "mean_ms": ms(self.sum / self.count) if self.count > 0 else None,
            "p50_ms": ms(self.quantile(0.50)),
            "p95_ms": ms(self.quantile(0.95)),
            "p99_ms": ms(self.quantile(0.99)),
        }


_SAMPLE = re.compile(r"^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+(\S+)")


def parse_histograms(
    text: str, name: str, *, match: dict[str, str] | None = None, by: str | None = None
) -> dict[str, Hist]:
    """`name`'s series in a Prometheus text page whose labels include `match`, summed per
    value of the label `by` (one key, "", when `by` is None)."""
    want = match or {}
    out: dict[str, Hist] = {}
    for line in text.splitlines():
        m = _SAMPLE.match(line)
        if not m or not m.group(1).startswith(name):
            continue
        suffix = m.group(1)[len(name) :]
        if suffix not in ("_bucket", "_count", "_sum"):
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2) or ""))
        if any(labels.get(k) != v for k, v in want.items()):
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        h = out.setdefault(labels.get(by, "") if by else "", Hist())
        if suffix == "_count":
            h.count += value
        elif suffix == "_sum":
            h.sum += value
        else:
            le = float(labels.get("le", "+Inf").replace("+Inf", "inf"))
            h.buckets[le] = h.buckets.get(le, 0.0) + value
    return out


def hist_deltas(after: dict[str, Hist], before: dict[str, Hist]) -> dict[str, Hist]:
    return {k: h.minus(before.get(k)) for k, h in after.items()}


def merged(hists: Sequence[Hist]) -> Hist:
    total = Hist()
    for h in hists:
        total = total.plus(h)
    return total


# ---------------------------------------------------------------------------- poolmgr scripts

# Each is piped as `python - <name>` (the pod_tool pattern); data arrives as `M4_DATA` in
# the program text on stdin. They print counts, times, serials and CA names only.

TCP_CONNECT_SRC = """\
from __future__ import annotations

import json
import socket
import time

d = M4_DATA  # noqa: F821
ms, errors = [], 0
for i in range(int(d["n"])):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((d["host"], int(d["port"])), timeout=5):
            ms.append((time.perf_counter() - t0) * 1000)
    except OSError:
        errors += 1
    time.sleep(0.1)
print(json.dumps({"ms": ms, "errors": errors}))
"""

# The pod's /metrics through its proxy (§4 C4's path) with the manager's client
# certificate; only the engine's TTFT and end-to-end histograms are printed (C10), or the
# histograms the data's `keep` names (`loom-m4-acceptance probe` only: `ENGINE_KEEP_KEY`).
ENGINE_METRICS_SRC = """\
from __future__ import annotations

import os
import ssl

import httpx

d = M4_DATA  # noqa: F821
bundle = os.environ.get("LOOM_POOLMGR_CA_BUNDLE") or ""
ca = bundle if bundle and os.path.isfile(bundle) else os.environ["LOOM_POOLMGR_CA_CERT"]
ctx = ssl.create_default_context(cafile=ca)
ctx.load_cert_chain(os.environ["LOOM_POOLMGR_CLIENT_CERT"], os.environ["LOOM_POOLMGR_CLIENT_KEY"])
with httpx.Client(verify=ctx, timeout=20, trust_env=False) as http:
    r = http.get(
        d["url"].rstrip("/") + "/metrics",
        headers={"X-Loom-Pod-Token": d["token"]},
        extensions={"sni_hostname": d["server_name"]},
    )
if r.status_code != 200:
    raise SystemExit(f"metrics: HTTP {r.status_code}")
keep = tuple(
    d.get("keep") or ("vllm:time_to_first_token_seconds", "vllm:e2e_request_latency_seconds")
)
print("\\n".join(line for line in r.text.splitlines() if line.startswith(keep)))
"""
# `loom-m4-acceptance probe` (m4_probe) only, never C10: `ctx.shared[ENGINE_KEEP_KEY]` (a
# list of metric names) widens the engine page each window reads, and
# `ctx.shared[ENGINE_PAGES_KEY]` (a list) receives each repetition's two pages. C10 sets
# neither, so its pages, records and rules are as before.
ENGINE_KEEP_KEY = "probe_engine_keep"
ENGINE_PAGES_KEY = "probe_engine_pages"

# C19: the pod's server certificate (issuer, serial, notBefore) next to the CA the manager
# signs with and the CAs it trusts, over mTLS with the manager's client certificate.
POD_CERT_SRC = """\
from __future__ import annotations

import json
import os
import socket
import ssl

from cryptography import x509

d = M4_DATA  # noqa: F821
bundle = os.environ.get("LOOM_POOLMGR_CA_BUNDLE") or ""
ca_cert = os.environ["LOOM_POOLMGR_CA_CERT"]
trust = bundle if bundle and os.path.isfile(bundle) else ca_cert
ctx = ssl.create_default_context(cafile=trust)
ctx.minimum_version = ssl.TLSVersion.TLSv1_3
ctx.load_cert_chain(os.environ["LOOM_POOLMGR_CLIENT_CERT"], os.environ["LOOM_POOLMGR_CLIENT_KEY"])
with socket.create_connection((d["host"], int(d["port"])), timeout=10) as raw:
    with ctx.wrap_socket(raw, server_hostname=d["server_name"]) as tls:
        der = tls.getpeercert(binary_form=True)
cert = x509.load_der_x509_certificate(der)
signer = x509.load_pem_x509_certificate(open(ca_cert, "rb").read())
trusted = x509.load_pem_x509_certificates(open(trust, "rb").read())
print(json.dumps({
    "issuer": cert.issuer.rfc4514_string(),
    "serial": format(cert.serial_number, "x"),
    "not_before": cert.not_valid_before_utc.isoformat(),
    "signer": signer.subject.rfc4514_string(),
    "trusted": sorted(c.subject.rfc4514_string() for c in trusted),
}))
"""


def overhead_program() -> str:
    """M1 item d's probe (`overhead_probe.py`) with its `__main__` call replaced: `main`
    is called in-process with the key, the pod URL and a 0600 temp file holding the token,
    all from `M4_DATA` (stdin), so nothing secret is in the exec's argv."""
    source = (Path(__file__).parent / "overhead_probe.py").read_text(encoding="utf-8")
    tail = 'if __name__ == "__main__":\n    main()\n'
    if not source.endswith(tail):
        raise AcceptanceError("overhead_probe.py no longer ends with its __main__ call")
    trailer = """
import os as _os
import tempfile as _tempfile

_fd, _token_file = _tempfile.mkstemp(prefix="loom-m4-c11-")
try:
    _os.write(_fd, M4_DATA["token"].encode())  # noqa: F821
    _os.close(_fd)
    main(
        [
            "--api-key", M4_DATA["key"],  # noqa: F821
            "--pairs", str(M4_DATA["pairs"]),  # noqa: F821
            "--pod-url", M4_DATA["url"],  # noqa: F821
            "--server-name", M4_DATA["server_name"],  # noqa: F821
            "--model", M4_DATA["model"],  # noqa: F821
            "--token-file", _token_file,
            *M4_DATA.get("extra", []),  # noqa: F821
        ]
    )
finally:
    _os.unlink(_token_file)
"""
    return source[: -len(tail)] + trailer


def _last_json(out: str) -> dict[str, Any]:
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    if not lines:
        raise AcceptanceError("the script printed nothing")
    doc = json.loads(lines[-1])
    if not isinstance(doc, dict):
        raise AcceptanceError("the script printed no JSON object")
    return doc


def engine_metrics(ctx: SessionCtx, rep: dict[str, Any]) -> str:
    data = {"url": rep["url"], "server_name": rep["server_name"], "token": rep["token"]}
    keep = ctx.shared.get(ENGINE_KEEP_KEY)
    if keep:  # the probe only (C10 never sets it)
        data["keep"] = list(keep)
    return ctx.poolmgr.script(ENGINE_METRICS_SRC, "engine-metrics", data=data, timeout=60)


def keep_engine_pages(ctx: SessionCtx, path: str, rp: RepPlan, obs: Observation) -> None:
    """The probe only: a repetition's engine pages at its window's start and end, into
    `ctx.shared[ENGINE_PAGES_KEY]` when the probe set it to a list (C10 never does)."""
    sink = ctx.shared.get(ENGINE_PAGES_KEY)
    if isinstance(sink, list):
        sink.append(
            {
                "path": path,
                "rep": rp.rep,
                "start": obs.start.get("engine"),
                "end": obs.end.get("engine"),
            }
        )


def pod_cert(ctx: SessionCtx, pod: PodRow) -> dict[str, Any]:
    check(pod.public_ip and pod.proxy_port, f"pod {pod.pod_id} has no public address")
    out = ctx.poolmgr.script(
        POD_CERT_SRC,
        "pod-cert",
        data={"host": pod.public_ip, "port": pod.proxy_port, "server_name": pod.pod_id},
        timeout=60,
    )
    return _last_json(out)


def tcp_connects(ctx: SessionCtx, host: str, port: int, n: int = TCP_CONNECTS) -> dict[str, Any]:
    out = ctx.poolmgr.script(
        TCP_CONNECT_SRC, "tcp-connect", data={"host": host, "port": port, "n": n}, timeout=120
    )
    return _last_json(out)


# ---------------------------------------------------------------------------- docker stats


def _mem_bytes(text: str) -> int | None:
    m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", text)
    if not m:
        return None
    mult = {"B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12, "KIB": 2**10,
            "MIB": 2**20, "GIB": 2**30, "TIB": 2**40}  # fmt: skip
    return int(float(m.group(1)) * mult.get(m.group(2).upper(), 1))


def role_of(name: str) -> str | None:
    """The compose service a container name belongs to, for §5's watches (the poolmgr
    container's is recorded only: it also runs the manager and, in mode m3, the mock pods;
    the direct generator's own CPU is its rule). The driver's container on the box is
    `<project>-m4-acceptance` (`loom-deploy acceptance --driver m4`, `deploy.m4_container`);
    a `compose run` without `--name` is `<project>-acceptance-run-<id>`."""
    if "-gateway-" in name:
        return "gateway"
    if "-acceptance-" in name or name.endswith("-m4-acceptance"):
        return "acceptance"
    if "-poolmgr-" in name:
        return "poolmgr"
    return None


def docker_stats_all(ctx: SessionCtx) -> dict[str, dict[str, Any]]:
    """One `docker stats --no-stream` sample of every running container on the host: CPU
    % (of one core) and memory in bytes, by container name."""
    out, _ = DEPS.docker(ctx, "stats", "--no-stream", "--format", "{{json .}}", timeout=60)
    sample: dict[str, dict[str, Any]] = {}
    for line in out.splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            d = json.loads(line)
            name = str(d.get("Name") or "")
            if not name:
                continue
            cpu = float(str(d.get("CPUPerc") or "0").rstrip("%") or 0)
            mem = _mem_bytes(str(d.get("MemUsage") or "").split("/")[0])
            sample[name] = {"cpu_pct": cpu, "mem_bytes": mem}
    return sample


def project_only(ctx: SessionCtx, sample: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    prefix = f"{ctx.poolmgr.project}-"
    return {k: v for k, v in sample.items() if k.startswith(prefix)}


def docker_stats(ctx: SessionCtx) -> dict[str, dict[str, Any]]:
    """`docker_stats_all` of the project's containers only."""
    return project_only(ctx, docker_stats_all(ctx))


class StatsTimeline:
    """Time-stamped `docker stats` samples of every container over the whole of C10 (the
    task of 2026-12-09: before, only each window's per-container means were kept). The
    window observers' samples (`window`), and between repetitions (preflights, log
    reads) a sampler thread's every `Deps.timeline_period_s` (`gap`). A repetition holds
    the sampler (`busy`) from before its client starts until it exits: no gap sample
    runs in a repetition's start lead, warm-up, window or drain, so C10 adds no
    `docker stats` to the box under test beyond the window observer's one every 5 s
    (as before 2026-12-09). Those spans are listed in `held` (not sampled, by design).
    Record only: no rule reads it."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.held: list[list[str]] = []
        self.observing = 0
        self.lock = threading.Lock()
        # Held by a gap sample for the whole of its `docker stats` call: `busy(+1)` waits
        # for one in flight, so a gap sample never overlaps a repetition.
        self.call_lock = threading.Lock()

    def add(self, at: dt.datetime, sample: dict[str, dict[str, Any]], source: str) -> None:
        row = {
            "t": at.isoformat(timespec="milliseconds"),
            "source": source,
            "containers": {
                name: [v.get("cpu_pct"), v.get("mem_bytes")] for name, v in sorted(sample.items())
            },
        }
        with self.lock:
            self.rows.append(row)

    def error(self, text: str) -> None:
        with self.lock:
            self.errors.append(text[:200])

    def busy(self, delta: int) -> None:
        """+1: a repetition starts; returns only once no gap sample is in flight (the
        call that started before it has ended), and none starts until -1."""
        with self.lock:
            self.observing += delta
        if delta > 0:
            with self.call_lock:
                pass

    def hold_span(self, start: dt.datetime, end: dt.datetime) -> None:
        with self.lock:
            self.held.append(
                [start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds")]
            )

    def tick(self, ctx: SessionCtx) -> None:
        """One gap sample, unless a repetition holds the sampler. The check and the
        `docker stats` call are under `call_lock`, so `busy(+1)` never returns while one
        runs."""
        with self.call_lock:
            with self.lock:
                if self.observing > 0:
                    return
            try:
                sample = docker_stats_all(ctx)
            except Exception as e:
                self.error(f"docker stats: {type(e).__name__}")
                return
            self.add(ctx.clock.now(), sample, "gap")

    def run(self, ctx: SessionCtx, stop: threading.Event, period: float) -> None:
        while not stop.wait(period):
            self.tick(ctx)

    def to_json(self) -> dict[str, Any]:
        with self.lock:
            return {
                "fields": ["cpu_pct", "mem_bytes"],
                "rows": list(self.rows),
                "errors": list(self.errors),
                "held": [list(s) for s in self.held],
            }

    def summary(self) -> dict[str, Any]:
        with self.lock:
            rows = list(self.rows)
            errors = len(self.errors)
            held = len(self.held)
        return {
            "samples": len(rows),
            "window_samples": sum(1 for r in rows if r["source"] == "window"),
            "gap_samples": sum(1 for r in rows if r["source"] == "gap"),
            "first": rows[0]["t"] if rows else None,
            "last": rows[-1]["t"] if rows else None,
            "errors": errors,
            "held_spans": held,
        }


def timeline_of(ctx: SessionCtx) -> StatsTimeline | None:
    tl = ctx.shared.get("c10_timeline")
    return tl if isinstance(tl, StatsTimeline) else None


def at_cpu_limit(cpu: Sequence[float]) -> bool:
    run = 0
    for v in cpu:
        run = run + 1 if v >= CPU_AT_LIMIT * CPU_LIMIT_PCT else 0
        if run >= CPU_AT_LIMIT_RUN:
            return True
    return False


# ---------------------------------------------------------------------------- C10


@dataclass
class Observation:
    """What C10 watches during one repetition's measured window."""

    start: dict[str, Any] = field(default_factory=dict)  # snapshot at the window's start
    end: dict[str, Any] = field(default_factory=dict)
    samples: list[dict[str, dict[str, Any]]] = field(default_factory=list)
    sample_at: list[float] = field(default_factory=list)  # monotonic s of each sample
    stats_errors: list[str] = field(default_factory=list)
    planned_samples: int = 0
    mem_available_kb: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # The gateway did not answer its metrics page (a refused or timed-out connection, a
    # broken answer): product behaviour, a miss; any other read error is the client's.
    unanswered: list[str] = field(default_factory=list)
    # `rehearse --local`: the driver runs on the host, not in an `acceptance` container, so
    # its own process's CPU (wall s, process CPU s at the last slice) stands in for it.
    driver_cpu_mark: tuple[float, float] | None = None


# What the gateway not answering its metrics page looks like from the client (httpx).
UNANSWERED = (
    httpx.ConnectError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
    httpx.ReadError,
)


def planned_samples(warmup_s: float, duration_s: float) -> int:
    """The docker-stats samples `_observe` takes in a measured window: one at the window's
    start and every `STATS_EVERY_S` after, before its end."""
    n, offset = 0, warmup_s
    while offset < duration_s:
        n += 1
        offset = min(offset + STATS_EVERY_S, duration_s)
    return n


def _snapshot(ctx: SessionCtx, rep: dict[str, Any] | None, obs: Observation) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    try:
        snap["gateway"] = DEPS.metrics(ctx.args.gateway_metrics)
    except UNANSWERED as e:
        obs.unanswered.append(f"gateway metrics: {type(e).__name__}"[:200])
        obs.errors.append(f"gateway metrics: {type(e).__name__}"[:200])
    except Exception as e:
        obs.errors.append(f"gateway metrics: {type(e).__name__}"[:200])
    if rep is not None:
        try:
            snap["engine"] = engine_metrics(ctx, rep)
        except Exception as e:
            obs.errors.append(f"engine metrics: {type(e).__name__}"[:200])
    return snap


def local_driver_name(ctx: SessionCtx) -> str:
    """The name `rehearse --local` records the driver's own process under in each stats
    sample: `role_of` reads it as `acceptance`, so §5's 95% x 3 rule and §9 Q11's
    completeness rule hold for it as for the box's container."""
    return f"{ctx.poolmgr.project}-acceptance-local-driver"


def is_local(ctx: SessionCtx) -> bool:
    return bool(getattr(ctx.args, "local", False))


def _process_clock() -> tuple[float, float]:
    """(wall s, this process's CPU s): the driver's own CPU under `rehearse --local`."""
    return time.perf_counter(), time.process_time()


def _driver_cpu(obs: Observation) -> float | None:
    """The driver process's CPU % of one core since the last mark (all its threads, as
    `docker stats` counts a container), and a new mark."""
    wall, cpu = _process_clock()
    mark, obs.driver_cpu_mark = obs.driver_cpu_mark, (wall, cpu)
    if mark is None or wall <= mark[0]:
        return None
    return 100.0 * (cpu - mark[1]) / (wall - mark[0])


def _sample(ctx: SessionCtx, obs: Observation) -> None:
    try:
        everything = docker_stats_all(ctx)
        tl = timeline_of(ctx)
        if tl is not None:
            tl.add(ctx.clock.now(), everything, "window")
        sample = project_only(ctx, everything)
        if is_local(ctx):
            pct = _driver_cpu(obs)
            if pct is not None:  # no slice: the sample has no acceptance entry (missing)
                sample[local_driver_name(ctx)] = {"cpu_pct": round(pct, 1), "mem_bytes": None}
        obs.samples.append(sample)
        obs.sample_at.append(time.monotonic())
    except Exception as e:
        obs.stats_errors.append(f"docker stats: {type(e).__name__}"[:200])
        obs.errors.append(f"docker stats: {type(e).__name__}"[:200])
    mem = DEPS.meminfo()
    if mem and "MemAvailable" in mem:
        obs.mem_available_kb.append(mem["MemAvailable"])


async def _observe(
    ctx: SessionCtx, rp: RepPlan, rep: dict[str, Any] | None, obs: Observation, t0: float
) -> None:
    """Snapshot the metrics at the measured window's start and end, `docker stats` every
    5 s in between. The number of samples follows the plan, not the wall clock."""
    loop = asyncio.get_running_loop()

    async def until(offset: float) -> None:
        await DEPS.sleep(max(0.0, t0 + offset - loop.time()))

    obs.planned_samples = planned_samples(rp.warmup_s, rp.duration_s)
    if is_local(ctx):  # the first slice covers the warm-up: never a slice of a few ms
        _driver_cpu(obs)
    await until(rp.warmup_s)
    obs.start = await asyncio.to_thread(_snapshot, ctx, rep, obs)
    offset = rp.warmup_s
    # The window's samples are the timeline's; `run_generator` holds the gap sampler for
    # the whole repetition (no second docker stats).
    while offset < rp.duration_s:
        await asyncio.to_thread(_sample, ctx, obs)
        offset = min(offset + STATS_EVERY_S, rp.duration_s)
        await until(offset)
    obs.end = await asyncio.to_thread(_snapshot, ctx, rep, obs)


def load_url(ctx: SessionCtx) -> str:
    """Where the generator sends: past Caddy in the compose network on the box (§5); on the
    dev stack (`rehearse --local`, run from the host) the gateway's published port."""
    if getattr(ctx.args, "local", False) and ctx.stack is not None:
        return ctx.stack.gateway
    return GATEWAY_INTERNAL


def _rounded(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


def stats_missing(obs: Observation) -> list[str]:
    """§9 Q11: a gateway repetition's docker-stats record is complete only when every
    planned sample was taken (none errored), each holds both the `gateway` and the
    `acceptance` container, and no two samples are more than 2 x `STATS_EVERY_S` apart.
    Anything else is a missing measurement (the attempt is invalid, never a pass)."""
    out = []
    if obs.stats_errors:
        out.append(f"missing stats sample: {len(obs.stats_errors)} docker stats call(s) failed")
    if len(obs.samples) < obs.planned_samples:
        out.append(
            f"missing stats sample: {len(obs.samples)} of {obs.planned_samples} planned samples"
        )
    for i, sample in enumerate(obs.samples):
        roles = {role_of(name) for name in sample}
        lacking = sorted({"gateway", "acceptance"} - roles)
        if lacking:
            out.append(f"missing stats sample: sample {i} has no {', '.join(lacking)} container")
            break
    gaps = [b - a for a, b in itertools.pairwise(obs.sample_at)]
    if gaps and max(gaps) > 2 * STATS_EVERY_S:
        out.append(f"missing stats sample: {max(gaps):.1f} s between two samples")
    return out


def judge_outcome(
    ctx: SessionCtx,
    rp: RepPlan,
    *,
    summary: RunSummary,
    lag_p99: float | None,
    saturated: int,
    unsent: Any,
    failed: dict[str, int],
    obs: Observation,
    roles: Sequence[str],
    gateway: bool,
) -> tuple[dict[str, Any], list[str], list[str], dict[str, Hist]]:
    """A repetition's record, its invalid reasons (the test client fell behind, the
    `acceptance` container at its CPU limit, a missing measurement) and its product
    events (the `gateway` container at its CPU limit: "gateway CPU-bound", a miss, §9
    Q11), on either path. `roles` are the containers watched; `gateway`: the repetition
    went through the gateway, so its RTT and overhead histograms are its own and its
    docker-stats record must be complete."""
    invalid: list[str] = []
    product: list[str] = []
    if saturated > 0:
        invalid.append(f"client_saturated_count {saturated} > 0")
    if lag_p99 is None:
        invalid.append("no send-lag samples: whether the client fell behind is not measured")
    elif lag_p99 > SEND_LAG_P99_MS:
        invalid.append(f"send lag p99 {lag_p99:.1f} ms > {SEND_LAG_P99_MS:.0f} ms")
    cpu: dict[str, dict[str, Any]] = {}
    by_name: dict[str, list[float]] = {}
    mem: dict[str, int] = {}
    for sample in obs.samples:
        for name, v in sample.items():
            by_name.setdefault(name, []).append(float(v["cpu_pct"]))
            if v.get("mem_bytes") is not None:
                mem[name] = max(mem.get(name, 0), int(v["mem_bytes"]))
    for name, values in sorted(by_name.items()):
        at_limit = at_cpu_limit(values)
        cpu[name] = {
            "mean_pct": round(sum(values) / len(values), 1),
            "max_pct": round(max(values), 1),
            "samples": len(values),
            "at_limit": at_limit,
            "peak_mem_bytes": mem.get(name),
        }
        role = role_of(name)
        if role in roles and at_limit:
            if role == "gateway":
                product.append(f"gateway CPU-bound: it sat at its CPU limit ({name})")
            else:
                invalid.append(f"the {role} container sat at its CPU limit ({name})")
    notes = list(obs.errors)
    if gateway:
        invalid += stats_missing(obs)

    def page(which: str, snap: dict[str, Any]) -> str:
        return str(snap.get(which) or "")

    model = {"model": ctx.model}
    rtt: dict[str, Hist] = {}
    overhead: dict[str, Hist] = {}
    if gateway:
        rtt = hist_deltas(
            parse_histograms(page("gateway", obs.end), RTT_METRIC, match=model, by="replica"),
            parse_histograms(page("gateway", obs.start), RTT_METRIC, match=model, by="replica"),
        )
        overhead = hist_deltas(
            parse_histograms(page("gateway", obs.end), OVERHEAD_METRIC, by="phase"),
            parse_histograms(page("gateway", obs.start), OVERHEAD_METRIC, by="phase"),
        )
    engine = {
        label: merged(list(hist_deltas(
            parse_histograms(page("engine", obs.end), metric),
            parse_histograms(page("engine", obs.start), metric),
        ).values())).summary_ms()
        for label, metric in (("ttft", ENGINE_TTFT), ("e2e", ENGINE_E2E))
    }  # fmt: skip
    doc: dict[str, Any] = {
        "rep": rp.rep,
        "seed": rp.seed,
        "counts": summary.counts,
        "error_rate": summary.error_rate,
        "failed_by_status": dict(sorted(failed.items())),
        "ttft_p95_ms": _rounded(summary.ttft_ms.p95),
        "ttft_mean_ms": _rounded(summary.ttft_ms.mean),
        "tpot_p95_ms": _rounded(summary.tpot_ms.p95),
        "output_tok_s": _rounded(summary.throughput.output_tok_s),
        "client_saturated_count": saturated,
        "unsent": unsent,
        "send_lag_p99_ms": None if lag_p99 is None else round(lag_p99, 3),
        "cpu": cpu,
        "engine": engine,
        "cached_prompt_fraction": summary.cached_prompt_fraction,
        "notes": notes,
    }
    if gateway:
        doc["rtt"] = {k: h.summary_ms() for k, h in sorted(rtt.items())}
        doc["gateway_overhead"] = {k: h.summary_ms() for k, h in sorted(overhead.items())}
    if obs.mem_available_kb:
        doc["box_mem_available_min_kb"] = min(obs.mem_available_kb)
    return doc, invalid, product, rtt


def _gauge(text: str, name: str) -> float | None:
    for line in text.splitlines():
        m = _SAMPLE.match(line)
        if m and m.group(1) == name:
            with contextlib.suppress(ValueError):
                return float(m.group(3))
    return None


def gateway_window(
    ctx: SessionCtx, obs: Observation
) -> tuple[dict[str, Any], list[str], list[str]]:
    """The new gateway-to-pod TCP connections in a gateway repetition's window (the
    `tcp` count of `loom_gateway_upstream_connect_seconds`, every release since M4's
    first), the invalid reasons for the count (its page not read for a client-side
    reason) and the product events (§9 Q11, misses): the gateway did not answer its
    metrics page, it restarted (the counter went back), it reloaded its client
    certificate (the gateway opens a new pool)."""
    start, end = obs.start.get("gateway"), obs.end.get("gateway")
    if start is None or end is None:
        if obs.unanswered:
            return (
                {"upstream_new_in_window": None},
                [],
                [f"the gateway did not answer its metrics page ({obs.unanswered[0]})"],
            )
        return (
            {"upstream_new_in_window": None},
            ["the gateway's metrics page was not read at a window edge: (r) cannot be counted"],
            [],
        )
    match = {"model": ctx.model, "phase": "tcp"}

    def count(text: str) -> float:
        hists = parse_histograms(text, UPSTREAM_CONNECT_METRIC, match=match, by="replica")
        return merged(list(hists.values())).count

    new = count(end) - count(start)
    product = []
    if new < 0:
        product.append("the gateway restarted in the window (its connection counter went back)")
    exp0, exp1 = _gauge(start, CERT_EXPIRY_METRIC), _gauge(end, CERT_EXPIRY_METRIC)
    if exp0 is not None and exp1 is not None and exp1 > exp0:
        product.append(
            "the gateway's client certificate changed in the window (a TLS reload opens a new"
            " connection pool)"
        )
    return {"upstream_new_in_window": int(new) if new >= 0 else None}, [], product


def upstream_timing(
    ctx: SessionCtx,
    obs: Observation | None,
    window: tuple[dt.datetime, dt.datetime],
    *,
    stream: bool,
    rtt_sink: list[float] | None = None,
    first_byte_sink: dict[str, float] | None = None,
    drain_s: float = 0.0,
) -> dict[str, Any]:
    """The gateway's per-request split over a window (record only): exact figures from
    its request log (`m4_c10_judge.gateway_log_split`) and the exact means of its
    upstream phase histogram. Either is "not available" on a release without it.
    `rtt_sink` receives the log's raw `upstream_min_rtt_us` samples in ms (for (c)'s RTT
    term). `first_byte_sink` receives each streamed request line's
    `upstream_first_byte_ms` by its request id (C10's rule c2), read up to the window's
    end + `drain_s` + `LOG_SLACK_S`, so that a request sent in the window and settled in
    the drain is there; the split and `rtt_sink` keep the lines settled by the window's
    end + `LOG_SLACK_S`, as before. The log is read again once when the first read fails
    (the same evidence)."""
    out: dict[str, Any] = {}
    settled_by = window[1] + dt.timedelta(seconds=LOG_SLACK_S)
    until = settled_by + dt.timedelta(seconds=drain_s)
    lines = DEPS.gateway_logs(ctx, window[0], until)
    if lines is None:
        lines = DEPS.gateway_logs(ctx, window[0], until)
    out["log"] = (
        judge.NOT_AVAILABLE
        if lines is None
        else judge.gateway_log_split(
            lines,
            model=ctx.model,
            stream=stream,
            window=window,
            rtt_sink=rtt_sink,
            first_byte_sink=first_byte_sink,
            settled_by=settled_by,
        )
    )
    means: dict[str, Any] = judge.NOT_AVAILABLE  # type: ignore[assignment]
    if obs is not None and obs.start.get("gateway") and obs.end.get("gateway"):
        match = {"model": ctx.model, "stream": "true" if stream else "false"}
        d = hist_deltas(
            parse_histograms(obs.end["gateway"], GW_PHASE_METRIC, match=match, by="phase"),
            parse_histograms(obs.start["gateway"], GW_PHASE_METRIC, match=match, by="phase"),
        )
        if d:
            means = {
                k: {"n": int(h.count), "mean_ms": round(h.sum / h.count * 1000, 3)}
                for k, h in sorted(d.items())
                if h.count > 0
            }
    out["phase_means_ms"] = means
    return out


def first_bytes_of(
    ctx: SessionCtx, since: dt.datetime, until: dt.datetime
) -> dict[str, float] | None:
    """The gateway log's `upstream_first_byte_ms` by request id, for this model's streamed
    requests logged between two times (rule c2's join); None when the log cannot be read."""
    lines = DEPS.gateway_logs(ctx, since, until)
    if lines is None:
        return None
    sink: dict[str, float] = {}
    judge.gateway_log_split(
        lines, model=ctx.model, stream=True, window=(since, until), first_byte_sink=sink
    )
    return sink


def reread_first_bytes(
    ctx: SessionCtx, have: dict[str, float], since: dt.datetime, until: dt.datetime
) -> None:
    """Rule c2's join when a request id is not in the log's first read: the same log range
    is read once more after `LOG_REREAD_WAIT_S` (Docker's log copier may not have written
    the last lines yet), into `have`. The same evidence read again, never a new
    measurement and never a new verdict state: an id in neither read stays missing."""
    ctx.sleep(LOG_REREAD_WAIT_S)
    have.update(first_bytes_of(ctx, since, until) or {})


# -- both paths' generator: one program (`m4_c10_direct`), a process per repetition


def new_run_id() -> str:
    return f"c10-{secrets.token_hex(8)}"


def stop_direct(ctx: SessionCtx, run_id: str) -> None:
    with contextlib.suppress(Exception):
        ctx.poolmgr.module(DIRECT_MODULE, "c10-direct-stop", run_id, timeout=60)


def stop_gateway(ctx: SessionCtx, run_id: str) -> None:
    with contextlib.suppress(Exception):
        DEPS.local_stop(run_id)


def run_generator(
    ctx: SessionCtx,
    rp: RepPlan,
    rep: dict[str, Any] | None,
    data: dict[str, Any],
    run_id: str,
    path: str,
) -> tuple[str, str, Observation]:
    """A repetition of either path: the client program (`m4_c10_direct`, mode
    `c10-<path>`) in a thread (a cancelled run never blocks the loop's shutdown), in the
    poolmgr container for the direct path and as the driver's own child process for the
    gateway path; the observer from the planned start, `ctx.checkpoint()` every second.
    On any exit but its end (a signal, the time box, a failed exec) the generator is
    stopped (killing `docker exec` alone would leave it running in the container) before
    the exception goes on or the error is returned. Returns ("ok", stdout) or ("error",
    reason)."""
    obs = Observation()
    lead = GATEWAY_START_LEAD_S if path == "gateway" else DIRECT_START_LEAD_S
    timeout = lead + rp.planned_s + DIRECT_EXEC_SLACK_S
    mode = f"c10-{path}"

    def execute() -> str:
        if path == "gateway":
            return DEPS.local_module(CLIENT_MODULE, mode, run_id, data=data, timeout=timeout)
        return ctx.poolmgr.module(DIRECT_MODULE, mode, run_id, data=data, timeout=timeout)

    def halt() -> None:
        (stop_gateway if path == "gateway" else stop_direct)(ctx, run_id)

    async def main() -> tuple[str, str]:
        loop = asyncio.get_running_loop()
        done: asyncio.Future[tuple[str, str]] = loop.create_future()

        def settle(value: tuple[str, str]) -> None:
            if not done.done():
                done.set_result(value)

        def work() -> None:
            try:
                value = ("ok", execute())
            except Exception as e:
                value = ("error", f"{type(e).__name__}: {e}"[:300])
            with contextlib.suppress(RuntimeError):  # the loop is gone: nobody waits
                loop.call_soon_threadsafe(settle, value)

        threading.Thread(target=work, name=f"c10-{path}", daemon=True).start()
        # The observer's t0 is the client's planned start (`start_at_unix`, the same
        # clock), not the moment this task starts.
        left = (
            dt.datetime.fromtimestamp(float(data["start_at_unix"]), dt.UTC) - ctx.clock.now()
        ).total_seconds()
        watch = asyncio.create_task(_observe(ctx, rp, rep, obs, loop.time() + max(0.0, left)))
        try:
            while not done.done():
                await asyncio.wait({done}, timeout=1.0)
                ctx.checkpoint()
            if done.result()[0] != "ok":
                # The exec failed (its timeout, the docker CLI): the generator may still
                # run, into the next repetition's warm-up. Stop it, and do not wait out
                # the observer's window for a repetition already lost.
                await asyncio.to_thread(halt)
                return done.result()
            while not watch.done():  # the observer's window, still at 1 s checkpoints
                await asyncio.wait({watch}, timeout=1.0)
                ctx.checkpoint()
            await watch
            return done.result()
        except BaseException:
            await asyncio.to_thread(halt)
            await asyncio.wait({done}, timeout=STOP_JOIN_S)
            raise
        finally:
            if not watch.done():
                watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    # The whole repetition (start lead, warm-up, window, drain) holds the timeline's gap
    # sampler: the only docker stats in it are the window observer's (a gap sample in
    # flight ends first, here, before the client starts).
    tl = timeline_of(ctx)
    held_from = ctx.clock.now()
    if tl is not None:
        tl.busy(1)
    try:
        status, payload = asyncio.run(main())
    finally:
        if tl is not None:
            tl.busy(-1)
            tl.hold_span(held_from, ctx.clock.now())
    return status, payload, obs


def run_direct(
    ctx: SessionCtx, rp: RepPlan, rep: dict[str, Any], data: dict[str, Any], run_id: str
) -> tuple[str, str, Observation]:
    """The direct repetition (`run_generator` on the direct path)."""
    return run_generator(ctx, rp, rep, data, run_id, "direct")


def plan_data(ctx: SessionCtx, rp: RepPlan, gpus: int, start_at: dt.datetime) -> dict[str, Any]:
    """What both paths' generators get for a repetition: the same requests at the same
    times, the same window and limits."""
    return {
        "model": ctx.model,
        "requests": [dataclasses.asdict(r) for r in rp.requests[: len(rp.arrivals)]],
        "arrivals": list(rp.arrivals),
        "duration_s": rp.duration_s,
        "warmup_s": rp.warmup_s,
        "drain_timeout_s": rp.drain_timeout_s,
        "request_timeout_s": rp.request_timeout_s,
        "max_inflight": rp.max_inflight,
        "rate_req_s": rp.rate_req_s,
        "gpus": gpus,
        "start_at_unix": start_at.timestamp(),
    }


# The script's figures a repetition needs (§9 Q11: a missing one makes the attempt
# invalid on the direct path, never a default value that passes), with their types.
DIRECT_REQUIRED: dict[str, Any] = {
    "client_saturated_count": int,
    "send_lag_p99_ms": int | float,
    "t0_unix": int | float,
    "cpu_pct": list,
    "cpu_t": list,
    "requests_in_window": int,
    "connections": dict,
    "loop_lag_ms": dict,
}
# The gateway path's: the figures the in-process generator always had before 2026-12-09.
# A gateway-path client that prints none of them failed: C10 fails (never an invalid
# attempt: D3 adds no invalid trigger). Its send lag and loop lag keep their own rules
# (missing: invalid, as before), and its CPU slices are recorded only (its container's
# CPU rule stands for it, as before).
GATEWAY_REQUIRED: dict[str, Any] = {
    "client_saturated_count": int,
    "t0_unix": int | float,
    "start_late_s": int | float,  # its start against the observer's (GATEWAY_START_LATE_MAX_S)
    "requests_in_window": int,
    "connections": dict,
    "requests": dict,
}


def gen_cpu_missing(cpu: Sequence[float], cpu_t: Sequence[float], rp: RepPlan) -> list[str]:
    """The direct generator's CPU slices cover the measured window: one per slice time,
    the first within 2 slices of its start, the last within 2 slices of its end, none more
    than 2 slices apart. Else its CPU rule was not applied: missing measurement."""
    slice_s = DIRECT_CPU_SLICE_S
    if not cpu or len(cpu) != len(cpu_t):
        return [f"missing generator CPU slices ({len(cpu)} values, {len(cpu_t)} times)"]
    gaps = [b - a for a, b in itertools.pairwise(cpu_t)]
    if (
        cpu_t[0] > rp.warmup_s + 2 * slice_s
        or cpu_t[-1] < rp.duration_s - 2 * slice_s
        or (gaps and max(gaps) > 2 * slice_s)
    ):
        return [
            f"missing generator CPU slices: {cpu_t[0]:.1f}..{cpu_t[-1]:.1f} s do not cover"
            f" the window {rp.warmup_s:g}..{rp.duration_s:g} s every {slice_s:g} s"
        ]
    return []


def merge_generator_cpu(
    obs: Observation, rp: RepPlan, name: str, cpu: Sequence[float], cpu_t: Sequence[float]
) -> None:
    """`rehearse --local`: the gateway path's generator is a child of the driver's
    process, whose own CPU (`_driver_cpu`) no longer holds it. Each window sample's
    driver entry gets the generator's CPU slice that covers the sample's planned offset
    (the slice ending at or after it, at most one slice later), so the acceptance rule
    reads driver + generator, as it read the driver with the generator inside it before
    2026-12-09. A sample no slice covers loses its driver entry: missing (invalid)."""
    offsets: list[float] = []
    offset = rp.warmup_s
    while offset < rp.duration_s:
        offsets.append(offset)
        offset = min(offset + STATS_EVERY_S, rp.duration_s)
    slices = sorted(zip(cpu_t, cpu, strict=False))
    for i, sample in enumerate(obs.samples):
        entry = sample.get(name)
        if entry is None:
            continue
        at = offsets[i] if i < len(offsets) else None
        got = next(
            (
                pct
                for t, pct in slices
                if at is not None and at <= t <= at + DIRECT_CPU_SLICE_S + 1e-6
            ),
            None,
        )
        if got is None:
            del sample[name]
        else:
            entry["cpu_pct"] = round(float(entry["cpu_pct"]) + float(got), 1)


def _parsed(status: str, payload: str) -> tuple[dict[str, Any] | None, str]:
    if status != "ok":
        return None, payload
    try:
        return _last_json(payload), payload
    except (AcceptanceError, ValueError):
        return None, "the script printed no JSON object"


def _client_record(parsed: dict[str, Any], cpu: Sequence[float]) -> dict[str, Any]:
    """What both paths record of their generator: its loop lag, CPU and start."""
    return {
        "loop_lag_ms": parsed.get("loop_lag_ms"),
        "generator_cpu_pct": {"max": max(cpu) if cpu else None, "slices": len(cpu)},
        "start_late_s": parsed.get("start_late_s"),
        "errors": list(parsed.get("errors") or [])[:5],
    }


def _keep_requests(
    ctx: SessionCtx, path: str, rp: RepPlan, run_id: str, parsed: dict[str, Any]
) -> None:
    """The repetition's per-request rows, for C10's records file (`write_records`)."""
    ctx.shared.setdefault("c10_requests", []).append(
        {
            "attempt": ctx.shared.get("c10_attempt_no", 0),
            "path": path,
            "rep": rp.rep,
            "run_id": run_id,
            "t0_unix": parsed.get("t0_unix"),
            "table": parsed.get("requests"),
        }
    )


def gateway_rep(
    ctx: SessionCtx, rp: RepPlan, key: str, rep: dict[str, Any] | None, gpus: int
) -> tuple[RunSummary, dict[str, Any], dict[str, Hist]]:
    """One gateway repetition: the client program as the driver's child process
    (`run_generator`, path "gateway"), the Lab's requests through the gateway with the
    tenant's key (on its stdin), judged by the same rules as before it ran in the driver's
    process: the test client (saturation, send lag), the `gateway` and `acceptance`
    containers' CPU, the stats record's completeness; plus each request's time outside
    the pod round trip (rule c2: its client TTFT minus the gateway log's
    `upstream_first_byte_ms` for its request id). A client that failed or printed no
    figure the old generator always had fails C10 (`GATEWAY_REQUIRED`)."""
    wall0 = ctx.clock.now()
    start_at = wall0 + dt.timedelta(seconds=GATEWAY_START_LEAD_S)
    run_id = new_run_id()
    data = {"base_url": load_url(ctx), "api_key": key, **plan_data(ctx, rp, gpus, start_at)}
    status, payload, obs = run_generator(ctx, rp, rep, data, run_id, "gateway")
    keep_engine_pages(ctx, "gateway", rp, obs)
    parsed, why = _parsed(status, payload)
    if parsed is None or parsed.get("stopped") or "summary" not in parsed:
        why = why if parsed is None else "the repetition was stopped or incomplete"
        raise AcceptanceError(f"C10's gateway-path client failed: {redact(why)[:300]}")
    missing = [k for k in GATEWAY_REQUIRED if not isinstance(parsed.get(k), GATEWAY_REQUIRED[k])]
    if missing:
        raise AcceptanceError(f"C10's gateway-path client printed no {', '.join(missing)}")
    late = float(parsed["start_late_s"])
    if not 0.0 <= late <= GATEWAY_START_LATE_MAX_S:
        raise AcceptanceError(
            f"C10's gateway-path client started {late:.3f} s after its planned start (at most"
            f" {GATEWAY_START_LATE_MAX_S:g} s): the window's observer, anchored to the planned"
            " start, did not cover the end of its load"
        )
    summary = RunSummary.model_validate(parsed["summary"])
    cpu = [float(v) for v in parsed.get("cpu_pct") or []]
    cpu_t = [float(v) for v in parsed.get("cpu_t") or []]
    if is_local(ctx):
        merge_generator_cpu(obs, rp, local_driver_name(ctx), cpu, cpu_t)
    lag = parsed.get("send_lag_p99_ms")
    doc, invalid, product, rtt = judge_outcome(
        ctx,
        rp,
        summary=summary,
        lag_p99=float(lag) if isinstance(lag, int | float) else None,
        saturated=int(parsed["client_saturated_count"]),
        unsent=parsed.get("unsent"),
        failed=dict(parsed.get("failed_by_status") or {}),
        obs=obs,
        roles=("gateway", "acceptance"),
        gateway=True,
    )
    t0 = dt.datetime.fromtimestamp(float(parsed["t0_unix"]), dt.UTC)
    start = t0 + dt.timedelta(seconds=rp.warmup_s)
    end = t0 + dt.timedelta(seconds=rp.duration_s)
    conn, invalid_new, product_w = gateway_window(ctx, obs)
    conn.update(
        client=parsed.get("connections"),
        requests_in_window=parsed.get("requests_in_window"),
        peak_inflight_window=parsed.get("peak_inflight_window"),
    )
    raw_rtt: list[float] = []
    first_bytes: dict[str, float] = {}
    timing = upstream_timing(
        ctx,
        obs,
        (start, end),
        stream=True,
        rtt_sink=raw_rtt,
        first_byte_sink=first_bytes,
        drain_s=rp.drain_timeout_s,
    )
    oop_values, oop = judge.out_of_pod(parsed["requests"], first_bytes, path="gateway")
    if (oop.get("missing_by_reason") or {}).get("not in the gateway's log"):
        until = end + dt.timedelta(seconds=LOG_SLACK_S + rp.drain_timeout_s)
        reread_first_bytes(ctx, first_bytes, start, until)
        oop_values, oop = judge.out_of_pod(parsed["requests"], first_bytes, path="gateway")
        oop["log_read_again"] = True
    doc.update(
        path="gateway",
        window=[start.isoformat(), end.isoformat()],
        connections=conn,
        invalid=invalid,
        invalid_new=invalid_new,
        product=[*product, *product_w],
        upstream_timing=timing,
        out_of_pod=oop,
        **_client_record(parsed, cpu),
    )
    rtt_n = int(sum(h.count for h in rtt.values()))
    # The log's raw RTT samples stand for the histogram's only when they are as many as
    # it counted (the histogram observes every upstream attempt, the log one per request).
    doc["rtt_log"] = {"n": len(raw_rtt), "hist_n": rtt_n, "complete": len(raw_rtt) == rtt_n}
    ctx.shared.setdefault("c10_gateway_rtt_raw", []).append(
        list(raw_rtt) if len(raw_rtt) == rtt_n and rtt_n else None
    )
    ctx.shared.setdefault("c10_windows", []).append((start, end))
    ctx.shared.setdefault("c10_rtt", []).append({"start": start, "end": end, "replicas": rtt})
    _keep_requests(ctx, "gateway", rp, run_id, parsed)
    ctx.shared.setdefault("c10_oop_values", {}).setdefault("gateway", []).append(oop_values)
    return summary, doc, rtt


def direct_rep(
    ctx: SessionCtx, rp: RepPlan, rep: dict[str, Any] | None, gpus: int
) -> tuple[RunSummary | None, dict[str, Any], dict[str, list[float]]]:
    """One direct repetition: the same requests at the same times as the paired gateway
    repetition, with a fresh `cache_salt`, from the poolmgr container to the pod."""
    raw: dict[str, list[float]] = {"per_request": [], "per_connection": []}
    doc: dict[str, Any] = {"rep": rp.rep, "seed": rp.seed, "path": "direct", "invalid": []}
    if rep is None:
        doc["invalid_new"] = []
        doc["product"] = ["no ready replica for the direct path"]
        return None, doc, raw
    wall0 = ctx.clock.now()
    start_at = wall0 + dt.timedelta(seconds=DIRECT_START_LEAD_S)
    run_id = new_run_id()
    data = {
        "url": rep["url"],
        "server_name": rep["server_name"],
        "token": rep["token"],
        "cache_salt": secrets.token_hex(8),
        **plan_data(ctx, rp, gpus, start_at),
    }
    status, payload, obs = run_direct(ctx, rp, rep, data, run_id)
    keep_engine_pages(ctx, "direct", rp, obs)
    parsed, why = _parsed(status, payload)
    if parsed is None or parsed.get("stopped") or "summary" not in parsed:
        why = why if parsed is None else "the direct repetition was stopped or incomplete"
        doc["invalid_new"] = [f"the direct path failed: {redact(why)[:300]}"]
        doc["notes"] = list(obs.errors)
        return None, doc, raw
    summary = RunSummary.model_validate(parsed["summary"])
    missing = [k for k in DIRECT_REQUIRED if not isinstance(parsed.get(k), DIRECT_REQUIRED[k])]
    lag = parsed.get("send_lag_p99_ms")
    sat = parsed.get("client_saturated_count")
    out, invalid, _, _ = judge_outcome(
        ctx,
        rp,
        summary=summary,
        lag_p99=float(lag) if isinstance(lag, int | float) else None,
        saturated=int(sat) if isinstance(sat, int) else 0,
        unsent=parsed.get("unsent"),
        failed=dict(parsed.get("failed_by_status") or {}),
        obs=obs,
        roles=(),  # the poolmgr container also runs the manager: its own CPU rule below
        gateway=False,
    )
    doc.update(out)
    invalid += [f"the direct script printed no {k}: not measured" for k in missing]
    cpu = [float(v) for v in parsed.get("cpu_pct") or []]
    cpu_t = [float(v) for v in parsed.get("cpu_t") or []]
    invalid += gen_cpu_missing(cpu, cpu_t, rp)
    if judge.gen_cpu_at_limit(cpu):
        invalid.append(judge.GEN_CPU_LIMIT_REASON)
    t0_unix = parsed.get("t0_unix")
    t0 = dt.datetime.fromtimestamp(
        float(t0_unix) if isinstance(t0_unix, int | float) else start_at.timestamp(), dt.UTC
    )
    start = t0 + dt.timedelta(seconds=rp.warmup_s)
    end = t0 + dt.timedelta(seconds=rp.duration_s)
    raw = {
        "per_request": [float(v) for v in parsed.get("rtt_per_request_ms") or []],
        "per_connection": [float(v) for v in parsed.get("rtt_per_connection_ms") or []],
    }
    conns = parsed.get("connections") or {}
    oop_values, oop = judge.out_of_pod(parsed.get("requests"), None, path="direct")
    doc.update(
        window=[start.isoformat(), end.isoformat()],
        connections={
            "new_in_window": conns.get("new_in_window"),
            "new_total": conns.get("new_total"),
            "requests_in_window": parsed.get("requests_in_window"),
            "peak_inflight_window": parsed.get("peak_inflight_window"),
        },
        rtt_raw=judge.rtt_raw(raw["per_request"], raw["per_connection"]),
        headers_ms=judge.exact(parsed.get("headers_ms") or []),
        first_byte_ms=judge.exact(parsed.get("first_byte_ms") or []),
        salted=True,
        out_of_pod=oop,
        invalid_new=invalid,
        **_client_record(parsed, cpu),
    )
    ctx.shared.setdefault("c10_windows", []).append((start, end))
    ctx.shared.setdefault("c10_direct_rtt", []).append(
        {
            "start": start,
            "end": end,
            "ms": raw["per_request"],
            "per_connection": raw["per_connection"],
        }
    )
    _keep_requests(ctx, "direct", rp, run_id, parsed)
    ctx.shared.setdefault("c10_oop_values", {}).setdefault("direct", []).append(oop_values)
    return summary, doc, raw


# -- preflights: free, before any load


def preflight_requests(ctx: SessionCtx, endpoint: str) -> list[PreparedRequest]:
    out = []
    for i in range(PREFLIGHT_STREAMS):
        text = f"{ctx.canary()} Reply with ok."
        payload: dict[str, Any] = (
            {"messages": [{"role": "user", "content": text}]}
            if endpoint == "chat"
            else {"prompt": text}
        )
        payload["max_tokens"] = PREFLIGHT_MAX_TOKENS
        out.append(
            PreparedRequest(
                f"c10-preflight-{i}",
                "chat" if endpoint == "chat" else "completions",
                payload,
                max_tokens=PREFLIGHT_MAX_TOKENS,
            )
        )
    return out


def _upstream_connects(text: str, model: str) -> float:
    hists = parse_histograms(
        text, UPSTREAM_CONNECT_METRIC, match={"model": model, "phase": "tcp"}, by="replica"
    )
    return merged(list(hists.values())).count


def _direct_preflight(ctx: SessionCtx, data: dict[str, Any]) -> dict[str, Any]:
    try:
        return _last_json(
            ctx.poolmgr.module(
                DIRECT_MODULE,
                "c10-direct-preflight",
                new_run_id(),
                data=data,
                timeout=PREFLIGHT_TIMEOUT_S * 4,
            )
        )
    except SessionStop:
        raise
    except (AcceptanceError, ValueError) as e:
        raise AcceptanceError(f"C10's direct path preflight failed: {e}"[:400]) from None


def _gateway_preflight(
    ctx: SessionCtx, endpoint: str, key: str
) -> tuple[dict[str, Any], float, float]:
    """The gateway path's 3 streams with the trickle paused (its requests would share the
    gateway's pool), between two reads of the gateway's connection counter, sent by the
    gateway path's client program (`c10-gateway-preflight`, a child process, as its
    repetitions; the key on its stdin)."""
    trickle = ctx.trickle.paused() if ctx.trickle is not None else contextlib.nullcontext()
    data = {
        "base_url": load_url(ctx),
        "api_key": key,
        "model": ctx.model,
        "requests": [dataclasses.asdict(r) for r in preflight_requests(ctx, endpoint)],
        "request_timeout_s": PREFLIGHT_TIMEOUT_S,
    }
    with trickle:
        try:
            before = _upstream_connects(DEPS.metrics(ctx.args.gateway_metrics), ctx.model)
        except Exception as e:
            raise AcceptanceError(
                f"the gateway's metrics: {type(e).__name__}: (r) cannot be counted"
            ) from None
        try:
            raw = _last_json(
                DEPS.local_module(
                    CLIENT_MODULE,
                    "c10-gateway-preflight",
                    new_run_id(),
                    data=data,
                    timeout=PREFLIGHT_TIMEOUT_S * 4,
                )
            )
        except SessionStop:
            raise
        except (AcceptanceError, ValueError) as e:
            raise AcceptanceError(f"C10's gateway path preflight failed: {e}"[:400]) from None
        try:
            after = _upstream_connects(DEPS.metrics(ctx.args.gateway_metrics), ctx.model)
        except Exception as e:
            raise AcceptanceError(
                f"the gateway's metrics: {type(e).__name__}: (r) cannot be counted"
            ) from None
    return raw, before, after


def c10_preflight(ctx: SessionCtx, first: RepPlan, key: str) -> dict[str, Any]:
    """Both paths, 3 short canaried streams one after the other, before any load (§4 C10),
    each by its path's client program: each must succeed on one connection (the direct
    path's own count; the gateway path's client and, on the gateway's metrics, its
    upstream), the direct path must read TCP_INFO and accept `cache_salt` (and, on a paid
    pod, report cached prompt tokens), each path's bench must keep its connections, and
    each request's client times must sit next to its record, through the gateway with the
    gateway's request id (rule c2 joins on it). Every check fails C10 at once, before a
    load run; none is tried again (§9 Q11: a 5xx or a transport error is product
    behaviour, never forgiven by a second try)."""
    endpoint = first.requests[0].endpoint if first.requests else "chat"
    rep = ctx.ready_replica()
    check(rep is not None, f"{ctx.model} has no ready replica for C10's direct path")
    assert rep is not None
    out: dict[str, Any] = {}
    n = PREFLIGHT_STREAMS
    data = {
        "url": rep["url"],
        "server_name": rep["server_name"],
        "token": rep["token"],
        "model": ctx.model,
        "requests": [dataclasses.asdict(r) for r in preflight_requests(ctx, endpoint)],
        "cache_salt": secrets.token_hex(8),
        "request_timeout_s": PREFLIGHT_TIMEOUT_S,
    }
    raw = _direct_preflight(ctx, data)
    out["direct"] = raw
    check(
        raw.get("bench_drains") is True and raw.get("bench_keepalive") is True,
        "the poolmgr image's loom_bench does not keep its connections after [DONE]: the"
        " direct path would pay a handshake per request (§9 Q10)",
    )
    if raw.get("cache_salt") == "refused":
        raise AcceptanceError(
            "the pod refuses cache_salt: the direct path has no prefix-cache isolation from"
            " the gateway path (§9 Q10)"
        )
    check(
        raw.get("ok") == n and raw.get("requests") == n,
        f"C10's direct path is unavailable: HTTP {raw.get('statuses')}",
    )
    check(
        raw.get("new_connections") == 1,
        f"the direct path opened {raw.get('new_connections')} connections for {n} streams one"
        " after the other: the pod proxy or the client does not keep them",
    )
    check(
        raw.get("min_rtt_read") == n,
        "TCP_INFO min_rtt is not readable on the direct path: (a)'s RTT term cannot be measured",
    )
    check(raw.get("first_byte_read") == n, "the direct path timed no first byte")
    check(
        raw.get("bench_records") is True and raw.get("records_joined") == n,
        "the direct path's client did not time each request next to its record: rule c2"
        " cannot be measured",
    )
    if not ctx.rehearsal:  # the mock backend reports no prompt_tokens_details
        check(
            raw.get("cached_read") == n,
            "the pod reports no cached prompt tokens on the direct path: the prefix-cache"
            " rule (like-for-like, §5) cannot be applied",
        )

    since = ctx.clock.now()
    gw, before, after = _gateway_preflight(ctx, endpoint, key)
    until = ctx.clock.now() + dt.timedelta(seconds=LOG_SLACK_S)
    statuses = list(gw.get("statuses") or [])
    client_new = gw.get("new_connections")
    upstream_new = int(after - before)
    out["gateway"] = {
        "statuses": statuses,
        "client_new_connections": client_new,
        "upstream_new_connections": upstream_new,
        "records_joined": gw.get("records_joined"),
        "request_id_read": gw.get("request_id_read"),
    }
    check(
        gw.get("ok") == n and gw.get("requests") == n and statuses == [200] * n,
        f"the gateway path's preflight failed: HTTP {statuses}",
    )
    check(
        client_new == 1,
        f"the gateway path's client opened {client_new} connections for {n} streams one after"
        " the other: the gateway does not end its streams' bodies after [DONE]",
    )
    check(
        upstream_new <= GATEWAY_PREFLIGHT_MAX_NEW,
        f"the gateway opened {upstream_new} new upstream connections for {n} streams one"
        " after the other: it does not reuse its connections to the pod (§9 Q10)",
    )
    check(
        gw.get("bench_drains") is True
        and gw.get("bench_keepalive") is True
        and gw.get("bench_records") is True,
        "the driver image's loom_bench is not this release's (drain after [DONE], keep-alive,"
        " the record a transport reads)",
    )
    check(
        gw.get("records_joined") == n and gw.get("request_id_read") == n,
        f"the gateway path's client read {gw.get('request_id_read')} request ids for {n}"
        " streams: rule c2 cannot join a request to the gateway's log",
    )
    # ... and the other half of the join, before any load: each of those ids in the
    # gateway's log with its `upstream_first_byte_ms` (an unreadable log, or a gateway
    # that does not log the field, is found here, not after a paid session's load).
    ids = gw.get("request_ids")
    check(
        isinstance(ids, list) and len(ids) == n and all(isinstance(i, str) and i for i in ids),
        "the gateway path's client printed no request ids: rule c2's join to the gateway's"
        " log cannot be checked",
    )
    assert isinstance(ids, list)
    found = first_bytes_of(ctx, since, until)
    if found is None or not all(i in found for i in ids):
        found = found or {}
        reread_first_bytes(ctx, found, since, until)
    joined = sum(1 for i in ids if i in found)
    out["gateway"]["log_joined"] = joined
    check(
        joined == n,
        f"the gateway's log holds upstream_first_byte_ms for {joined} of the {n} preflight"
        " streams' request ids: rule c2 cannot join a request to its pod round trip",
    )
    return out


# -- an attempt


def attempt_planned_s(plans: Sequence[RepPlan]) -> float:
    """An attempt's planned length: both paths' repetitions, each with
    `C10_REP_OVERHEAD_S` (the gateway repetition's start lead, `GATEWAY_START_LEAD_S`,
    inside it), and the direct path's start lead (§6)."""
    return sum(2 * (p.planned_s + C10_REP_OVERHEAD_S) + DIRECT_START_LEAD_S for p in plans)


def _means(direct_docs: Sequence[dict[str, Any]], raw_req: Sequence[float]) -> dict[str, Any]:
    """Exact means over the direct repetitions (record only): the client's TTFT, the
    engine's (its histogram's sum / count) and the direct connections' min RTT."""
    client = [d["ttft_mean_ms"] for d in direct_docs if d.get("ttft_mean_ms") is not None]
    engine = [
        d["engine"]["ttft"]["mean_ms"]
        for d in direct_docs
        if (d.get("engine") or {}).get("ttft", {}).get("mean_ms") is not None
    ]
    if not client or not engine or not raw_req or len(engine) != len(direct_docs):
        return {}
    c = sum(client) / len(client)
    e = sum(engine) / len(engine)
    r = sum(raw_req) / len(raw_req)
    return {
        "client": round(c, 3),
        "engine": round(e, 3),
        "rtt": round(r, 3),
        "rest": round(c - e - r, 3),
    }


def c_rtt_term(hist: Hist, raw: Sequence[list[float] | None]) -> tuple[float, dict[str, Any]]:
    """(c)'s RTT term R_c in ms (§9 Q11, audit 2.7): never a value placed inside a
    histogram bucket above the samples. The smaller of the histogram's interpolated p95
    (the old rule's) and: the exact p95 of the gateway log's raw `upstream_min_rtt_us`
    when every gateway repetition's log holds as many samples as its histogram counted;
    else the lower edge of the bucket that holds the p95. So R_c is never above the old
    rule's term."""
    interp = hist.quantile(0.95)
    edge = hist.lower_edge(0.95)
    pooled = [v for r in raw if r is not None for v in r]
    complete = bool(raw) and all(r is not None for r in raw) and bool(pooled)
    raw_p95 = judge.exact(pooled)["p95"] if complete else None
    record: dict[str, Any] = {
        "gateway_hist_p95_ms": None if interp is None else round(interp * 1000, 3),
        "gateway_hist_interpolated": True,
        "gateway_hist_bucket_lower_ms": None if edge is None else round(edge * 1000, 3),
        "gateway_log_raw_p95_ms": raw_p95,
        "gateway_log_raw_n": len(pooled) if complete else None,
    }
    if interp is None:
        record.update(c_term_ms=0.0, c_term_source="none")
        return 0.0, record
    interp_ms = interp * 1000
    if raw_p95 is not None:
        term, source = min(interp_ms, raw_p95), "gateway log raw p95"
    else:
        term, source = min(interp_ms, (edge or 0.0) * 1000), "histogram bucket lower edge"
    if term == interp_ms:
        source = "histogram interpolated (not above the other)"
    record.update(c_term_ms=round(term, 3), c_term_source=source)
    return round(term, 3), record


def c2_pooled(values: dict[str, list[list[float]]]) -> dict[str, Any]:
    """Information only, never gated: rule c2's other aggregation, the exact p95 of every
    repetition's per-request values pooled per path, and its difference (c2 itself
    combines the repetitions' p95s as (b) does: `m4_c10_judge.c2_figures`)."""
    out: dict[str, Any] = {"gated": False}
    for path in ("gateway", "direct"):
        out[path] = judge.exact([v for rep in values.get(path) or [] for v in rep])
    g, d = out["gateway"].get("p95"), out["direct"].get("p95")
    out["diff_p95_ms"] = None if g is None or d is None else round(g - d, 3)
    return out


def run_attempt(
    ctx: SessionCtx,
    plans: list[RepPlan],
    lab: LabFigures | None,
    gpus: int,
    key: str,
    reason: str,
) -> dict[str, Any]:
    """Every plan on both paths, in `C10_ORDER`, then the verdict (`m4_c10_judge`)."""
    attempt: dict[str, Any] = {"reason": reason, "reps": [], "order": []}
    ctx.shared["c10_oop_values"] = {"gateway": [], "direct": []}
    ctx.shared["c10_attempt_no"] = int(ctx.shared.get("c10_attempt_no", -1)) + 1
    g_sum: list[RunSummary] = []
    d_sum: list[RunSummary] = []
    rtts: list[Hist] = []
    raw_req: list[float] = []
    raw_conn: list[float] = []
    gw_raw: list[list[float] | None] = []
    pods: list[str | None] = []
    # The rehearsal: the mock engine's step clock per repetition (`mock_rep_start`).
    mock_pod = ctx.shared.get("c10_mock_pod") if ctx.rehearsal else None
    for i, rp in enumerate(plans):
        for path in C10_ORDER[i % len(C10_ORDER)]:
            ctx.checkpoint()
            rep = ctx.ready_replica()
            pods.append(None if rep is None else str(rep.get("id")))
            say(
                f"   c10: rep {rp.rep} {path}, {len(rp.arrivals)} requests at {rp.rate_req_s:g}"
                " req/s"
            )
            attempt["order"].append(f"{path} {rp.rep}")
            mock_start = None if mock_pod is None else mock_rep_start(ctx, str(mock_pod))
            if path == "gateway":
                summary, doc, rtt = gateway_rep(ctx, rp, key, rep, gpus)
                g_sum.append(summary)
                rtts.extend(rtt.values())
                gw_raw.append(ctx.shared["c10_gateway_rtt_raw"][-1])
            else:
                dsum, doc, raw = direct_rep(ctx, rp, rep, gpus)
                if dsum is not None:
                    d_sum.append(dsum)
                raw_req += raw["per_request"]
                raw_conn += raw["per_connection"]
            if mock_pod is not None:
                doc["mock_clock"] = mock_rep_end(ctx, str(mock_pod), mock_start)
                if not doc["mock_clock"]["shape_held"]:
                    attempt.setdefault("invalid_attempt", []).append(
                        f"rep {rp.rep} {path}: the mock engine's 8B C10 shape was not"
                        " confirmed over the repetition"
                    )
            attempt["reps"].append(doc)
    if None in pods or len(set(pods)) > 1:
        attempt["product_events"] = [
            f"the ready pod changed within the attempt ({', '.join(str(p) for p in pods)})"
        ]
    rtt_hist_ms, rtt_record = c_rtt_term(merged(rtts), gw_raw)
    if rtt_record["c_term_source"] == "none":
        attempt.setdefault("notes", []).append("no RTT samples: (c) adds 0 ms of RTT")
    raw_rtt = judge.rtt_raw(raw_req, raw_conn)
    attempt["rtt_p95_ms"] = rtt_hist_ms
    attempt["rtt"] = {**rtt_record, "direct_raw": raw_rtt}
    attempt["means"] = _means([d for d in attempt["reps"] if d["path"] == "direct"], raw_req)
    attempt["c2_pooled"] = c2_pooled(ctx.shared["c10_oop_values"])
    judge.judge_attempt(
        attempt,
        g_sum,
        d_sum,
        rtt_hist_p95_ms=rtt_hist_ms,
        raw_rtt=raw_rtt,
        lab=lab,
        rehearsal=ctx.rehearsal,
    )
    if ctx.rehearsal:
        attempt["forms"] = rehearsal_forms(attempt, int(ctx.shared["c10_attempt_no"]))
    return attempt


def _rep_figures(reps: Sequence[dict[str, Any]], path: str) -> dict[str, Any]:
    """Each repetition's TTFT p95 and its rule-c2 record (population, joined, missing,
    the exact p95 outside the pod round trip) on one path, by repetition number."""
    out: dict[str, Any] = {}
    for r in reps:
        if r.get("path") != path:
            continue
        oop = r.get("out_of_pod")
        oop = oop if isinstance(oop, dict) else {}
        out[str(r.get("rep"))] = {
            "ttft_p95_ms": r.get("ttft_p95_ms"),
            "out_of_pod": {
                "population": oop.get("population"),
                "joined": oop.get("joined"),
                "missing": oop.get("missing"),
                "p95_ms": (oop.get("ms") or {}).get("p95"),
                "not_measured": oop.get("not_measured"),
            },
            "loop_lag_p99_ms": (r.get("loop_lag_ms") or {}).get("p99"),
            "cached_prompt_fraction": r.get("cached_prompt_fraction"),
            "mock_clock": r.get("mock_clock"),
        }
    return out


def rehearsal_forms(attempt: dict[str, Any], index: int) -> dict[str, Any]:
    """§3 step 1, §5 "The rehearsal's C10": the rehearsal's (b) form and c2 form with
    their inputs, as the paid C10's code computed them (`m4_c10_judge.judge_attempt`),
    recorded, not gated (PR #92: a rehearsal label never says pass for a check not made;
    whether the rehearsal gates them is the user's decision, not made). (b): each path's
    TTFT p95, per repetition and combined as the paid C10 combines them, and the gateway's
    minus the direct path's. c2: each path's p95 outside the pod round trip, per repetition
    (with its population and joined count) and combined, and the difference. The pooled
    form (every request in one p95 per path) is information only, as in the paid C10. (a)
    and (c) need the Lab: their labels say not measured. With them: which attempt they
    come from (`attempt`, from 0), its verdict and invalid reasons; each repetition's loop
    lag p99, prefix-cache share and mock step clock (`mock_clock`); and `like_for_like`,
    what the paid C10's like-for-like guards on (b) (loop-lag asymmetry, prefix-cache
    shares, `m4_c10_judge.b_guards`) would have said of each pair, never applied here."""
    gates = attempt.get("gates") or {}
    est = attempt.get("estimates") or {}
    reps = attempt.get("reps") or []
    rules = attempt.get("rules") or {}

    def mean(e: Any) -> float | None:
        return float(e["mean"]) if isinstance(e, dict) and e.get("mean") is not None else None

    def diff(g: float | None, d: float | None) -> float | None:
        return None if g is None or d is None else round(g - d, 3)

    g_ttft = mean((est.get("gateway") or {}).get("ttft_p95_ms"))
    d_ttft = mean((est.get("direct") or {}).get("ttft_p95_ms"))
    c2 = gates.get("c2") or {}
    g2 = float(c2["value"]) if isinstance(c2.get("value"), int | float) else None
    d2 = float(c2["direct"]) if isinstance(c2.get("direct"), int | float) else None
    lfl_pairs = []
    for p in attempt.get("pairs") or []:
        guards = p.get("b_guards") or {}
        lfl_pairs.append(
            {
                "rep": p.get("rep"),
                "loop_lag_p99_ms": p.get("loop_lag_p99_ms"),
                "cached_prompt_fraction": p.get("cached_prompt_fraction"),
                "b_easier": list(guards.get("b_easier") or []),
                "b_invalid": list(guards.get("b_invalid") or []),
            }
        )
    return {
        "gated": False,
        "label": judge.NOT_GATED,
        "attempt": index,
        "verdict": attempt.get("verdict"),
        "invalid_reasons": list(attempt.get("invalid_reasons") or []),
        "like_for_like": {
            "applied": False,
            "note": (
                "the paid C10's like-for-like guards on (b) and c2 (the loop-lag asymmetry,"
                f" {judge.LOOP_LAG_ASYM_MS:g} ms; prefix-cache share above"
                f" {judge.CACHE_FRACTION_MAX:g} or a gateway-minus-direct gap above"
                f" {judge.CACHE_FRACTION_GAP:g}), as they would have read each pair; not"
                " applied in the rehearsal: a non-empty list means the pair's (b) and c2"
                " were not like-for-like by the paid rule"
            ),
            "pairs": lfl_pairs,
        },
        "budget_ms": judge.GATEWAY_BUDGET_MS,
        "reps": {"gateway": _rep_figures(reps, "gateway"), "direct": _rep_figures(reps, "direct")},
        "b": {
            "rule": judge.RULES["b"],
            "label": rules.get("b"),
            "gateway_ttft_p95_ms": g_ttft,
            "direct_ttft_p95_ms": d_ttft,
            "diff_ms": diff(g_ttft, d_ttft),
        },
        "c2": {
            "rule": judge.RULES["c2"],
            "label": rules.get("c2"),
            "gateway_out_of_pod_p95_ms": g2,
            "direct_out_of_pod_p95_ms": d2,
            "diff_ms": diff(g2, d2),
            "not_run": c2.get("not_run"),
        },
        "c2_pooled": attempt.get("c2_pooled"),
        "a": rules.get("a"),
        "c": rules.get("c"),
    }


def _gpus(ctx: SessionCtx, phase: str) -> int:
    with contextlib.suppress(Exception):
        n = ctx.ready_pod().gpu_count
        if n:
            return int(n)
    return LAB[phase].gpus if phase in LAB else 1


RECORDS_DIR = "c10"
RECORDS_FORMAT = "loom-m4-c10-records/1"


def write_records(ctx: SessionCtx, timeline: StatsTimeline) -> dict[str, Any]:
    """C10's records file beside the report (`<acceptance dir>/c10/c10-<phase>-<UTC>.json.gz`,
    0600; not `m4-*.json`, which the verdict reads as reports): every repetition's
    per-request client rows of both paths (send, wire, headers, first byte, first token,
    last token, end, tokens, status, the request id: the gateway's on its path) and the
    whole item's `docker stats` timeline (every container, time-stamped CPU and memory).
    No prompt, key or token. Returns its name, sha256, size and counts for the report."""
    label = "rehearse" if ctx.rehearsal else ctx.phase
    stamp = ctx.clock.now().astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    reps = list(ctx.shared.get("c10_requests") or [])
    doc = {
        "format": RECORDS_FORMAT,
        "phase": label,
        "model": ctx.model,
        "release": getattr(ctx.report, "release", None),
        "times": "ms from each repetition's t0 (t0_unix)",
        "repetitions": reps,
        "stats_timeline": timeline.to_json(),
    }
    data = gzip.compress(json.dumps(doc, default=str).encode(), mtime=0)
    rel = f"{RECORDS_DIR}/c10-{label}-{stamp}.json.gz"
    path = ctx.acceptance_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    rows = 0
    for r in reps:
        table = r.get("table")
        rows += len(table.get("rows") or []) if isinstance(table, dict) else 0
    return {
        "file": rel,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "repetitions": len(reps),
        "request_rows": rows,
        "stats_timeline": timeline.summary(),
    }


def c10(ctx: SessionCtx, res: ItemResult) -> None:
    """C10: the load test (§5, §9 Q10), each repetition on the gateway path and on the
    direct path, interleaved on the same pod (`C10_ORDER`), judged by `m4_c10_judge`.
    Both paths' preflights run first. Calls `ctx.require_budget("c10 re-run", <planned
    s>)` before a re-run. Puts 20 sampled prompt substrings in `ctx.shared["c10_substrings"]`
    (C12), both paths' measured windows in `ctx.shared["c10_windows"]` (C8, C9), the
    gateway's RTT deltas in `ctx.shared["c10_rtt"]` and the direct path's raw RTT samples
    in `ctx.shared["c10_direct_rtt"]` (C8). In the rehearsal (`ctx.rehearsal`) one pair
    of the 8B set's rep 2 at its own rate and window, on the mock backend set to the 8B's
    C10 shape for C10 only (`set_mock_shape`). Keeps a `docker stats` timeline of every
    container over the whole item and writes its records file (`write_records`) whatever
    the outcome."""
    timeline = StatsTimeline()
    ctx.shared["c10_timeline"] = timeline
    ctx.shared["c10_requests"] = []
    ctx.shared["c10_attempt_no"] = -1
    stop = threading.Event()
    period = DEPS.timeline_period_s
    sampler = None
    if period:
        sampler = threading.Thread(
            target=timeline.run, args=(ctx, stop, period), name="c10-stats", daemon=True
        )
        sampler.start()
    try:
        _c10(ctx, res)
    finally:
        stop.set()
        if sampler is not None:
            sampler.join(STOP_JOIN_S)
        try:
            res.numbers["records_file"] = write_records(ctx, timeline)
        except Exception as e:  # the verdict stands; the evidence file is noted missing
            res.numbers["records_file"] = {"error": f"{type(e).__name__}"}
            res.notes.append(f"C10's records file was not written: {type(e).__name__}")


def _c10(ctx: SessionCtx, res: ItemResult) -> None:
    check(ctx.tenant is not None, "no test tenant")
    assert ctx.tenant is not None
    set_phase = REHEARSAL_SET if ctx.rehearsal else ctx.phase
    lab = None if ctx.rehearsal else lab_figures(ctx.phase, lab_roots(ctx.args))
    try:
        rset = load_set(Path(ctx.args.requests_dir), set_phase)
    except RequestSetError as e:
        raise AcceptanceError(f"request set {set_phase} (P13): {e}") from None
    try:
        plans = plan_reps(rset, rehearsal=ctx.rehearsal)
    except ValueError as e:
        raise AcceptanceError(f"request set {set_phase} (P13): {e}") from None
    first = plans[0]
    measured = [
        q for q, a in zip(first.requests, first.arrivals, strict=True) if a >= first.warmup_s
    ]
    substrings = sample_substrings(measured or first.requests)
    ctx.shared["c10_substrings"] = substrings
    ctx.shared["c10_windows"] = []
    ctx.shared["c10_rtt"] = []
    ctx.shared["c10_direct_rtt"] = []
    ctx.shared["c10_gateway_rtt_raw"] = []
    if len(substrings) < SUBSTRINGS:
        res.notes.append(f"only {len(substrings)} distinctive prompt substrings for C12")
    if lab is not None and not math.isclose(lab.rate_req_s, first.rate_req_s, rel_tol=1e-9):
        raise AcceptanceError(
            f"the request set's rate {first.rate_req_s} is not the Lab row's {lab.rate_req_s}"
        )
    gpus = _gpus(ctx, set_phase)
    res.numbers.update(
        workload=rset.info.get("workload"),
        request_set={"phase": set_phase, "sha256": rset.info.get("sha256")},
        rate_req_s=first.rate_req_s,
        window={
            "duration_s": first.duration_s,
            "warmup_s": first.warmup_s,
            "drain_timeout_s": first.drain_timeout_s,
            "repetitions": len(plans),
        },
        gpus=gpus,
        lab=None if lab is None else lab.to_json(),
        rules=judge.RULES,
    )
    res.notes.append(
        "histogram quantiles (the engine's, the gateway's overhead and RTT) are interpolated"
        " inside their buckets and only their means are exact; none decides a verdict: (c)'s"
        " RTT term is at most the interpolated p95, and comes from the gateway log's raw"
        " samples or the bucket's lower edge (§9 Q11)"
    )
    # The rehearsal: its mock engine at the 8B's C10 shape for C10 only, back as it was
    # after C10 whatever the outcome (§5 "The rehearsal's C10").
    ctx.shared["c10_mock_pod"] = None
    try:
        if ctx.rehearsal:
            set_mock_shape(ctx, res)
        _c10_measure(ctx, res, plans, lab, gpus, ctx.tenant.key)
    finally:
        shape = res.numbers.get("mock_engine")
        if isinstance(shape, dict) and shape.get("previous"):
            restore_mock_shape(ctx, res, shape)


def _c10_measure(
    ctx: SessionCtx,
    res: ItemResult,
    plans: list[RepPlan],
    lab: LabFigures | None,
    gpus: int,
    key: str,
) -> None:
    """C10 from its preflights to its verdict."""
    first = plans[0]
    res.numbers["preflight"] = c10_preflight(ctx, first, key)
    attempts: list[dict[str, Any]] = []
    res.numbers["attempts"] = attempts
    # §9 Q11: a miss is a fail; only an invalid attempt is re-run (INVALID_RERUNS, once),
    # and the verdict is the first valid attempt's (MISS_RERUNS = 0: never best of two).
    reason = "first"
    planned = attempt_planned_s(plans)
    while True:
        if attempts:
            ctx.require_budget("c10 re-run", planned)
        attempt = run_attempt(ctx, plans, lab, gpus, key, reason)
        attempts.append(attempt)
        outcome = c10_outcome([a["verdict"] for a in attempts])
        if outcome is None:
            reason = "re-run after an invalid attempt"
            continue
        break
    if ctx.rehearsal:
        res.numbers["rehearsal"] = rehearsal_numbers(attempts)
    valid = [a for a in attempts if a["verdict"] != "invalid"]
    if outcome == "not measured":
        res.numbers["verdict"] = "not measured"
        reasons = sorted(
            {i for a in attempts for r in a["reps"] for i in r.get("invalid") or []}
            | {i for a in attempts for i in a.get("invalid_reasons") or []}
        )
        raise AcceptanceError(f"not measured: every attempt was invalid ({'; '.join(reasons)})")
    final = valid[0]  # the only valid attempt: a miss is never re-run
    res.numbers["verdict"] = final["verdict"]
    if ctx.rehearsal:
        # `rehearse --local` runs the stack on this machine (CI's runner, say), not the box.
        where = "this machine (--local)" if getattr(ctx.args, "local", False) else "the box"
        res.notes.append(
            "rehearsal: the mock backend is not compared with the Lab, so (a) and (c) check"
            " only their error rates (labelled not measured, never pass); (b) and c2 are"
            " recorded, not gated (rehearsal.c10_forms, with their inputs); c2's per-request"
            " data must be complete (else not run); the mock engine ran the 8B's C10 shape"
            f" (mock_engine), on {where}'s own CPU, with the pod on {where} (no internet"
            " round trip): not vLLM"
        )
    if final["verdict"] == judge.NOT_RUN:
        why = (final.get("gates") or {}).get("c2", {}).get("not_run") or []
        raise NotRun(
            "C10 not run: rule c2's per-request data is missing or not joined"
            f" ({'; '.join(why[:5])}); never a pass"
        )
    check(
        final["verdict"] == "pass",
        f"missed: {'; '.join(final['misses'])};"
        f" observed: {'; '.join(final.get('observations') or [])}",
    )


def c10_outcome(verdicts: Sequence[str]) -> str | None:
    """C10's re-run rule over its attempts' verdicts so far (§9 Q11, "A miss is a fail"):
    None, run another attempt (the last was invalid and an invalid re-run is left); else
    the outcome: the first valid attempt's verdict ("pass" or "miss"), or "not measured"
    when every attempt was invalid. A miss is never re-run (`MISS_RERUNS` = 0)."""
    if not verdicts:
        return None
    reruns = len(verdicts) - 1
    if verdicts[-1] == "invalid" and reruns < INVALID_RERUNS:
        return None
    valid = [v for v in verdicts if v != "invalid"]
    return valid[0] if valid else "not measured"


def _mock_timing(ctx: SessionCtx, pod_id: str, changes: dict[str, Any] | None) -> dict[str, Any]:
    out = json.loads(
        ctx.poolmgr.module(MOCK_MODULE, "mock-timing", pod_id, data={"set": changes}, timeout=60)
    )
    if not isinstance(out, dict):
        raise ValueError("not a JSON object")
    return out


def set_mock_shape(ctx: SessionCtx, res: ItemResult) -> None:
    """The rehearsal: the ready pod's mock engine (the mock backend, inside the poolmgr
    container) set to the 8B's C10 shape (`C10_MOCK_SHAPE`) through `m4_mock_engine`,
    before C10's preflights. Recorded in `res.numbers["mock_engine"]` (with the timing it
    had, `previous`, as soon as the engine answered: `restore_mock_shape` puts it back).
    An engine not found, or one that did not take the shape, fails C10 before any load:
    the rehearsal's C10 is then not measured, never a pass."""
    pod = ctx.ready_pod()
    record: dict[str, Any] = {"pod_id": pod.pod_id, "shape": dict(C10_MOCK_SHAPE)}
    res.numbers["mock_engine"] = record
    try:
        out = _mock_timing(ctx, str(pod.pod_id), dict(C10_MOCK_SHAPE))
    except SessionStop:
        raise
    except (AcceptanceError, ValueError) as e:
        raise AcceptanceError(
            f"the rehearsal's mock engine was not set to the 8B's C10 shape: {e}"[:400]
            + "; C10 not measured"
        ) from None
    record["engines"] = out.get("engines")
    record["previous"] = out.get("previous")
    record["timing"] = out.get("timing")
    check(
        out.get("engines") == 1,
        f"the rehearsal's pod {pod.pod_id} has {out.get('engines')} mock engines in the poolmgr"
        " container, not 1: the 8B's C10 shape was not set; C10 not measured",
    )
    check(
        out.get("timing") == C10_MOCK_SHAPE,
        "the rehearsal's mock engine did not take the 8B's C10 shape; C10 not measured",
    )
    ctx.shared["c10_mock_pod"] = str(pod.pod_id)


def mock_rep_start(ctx: SessionCtx, pod_id: str) -> dict[str, Any]:
    """Before a rehearsal repetition: the 8B's C10 shape set again on the pod's mock
    engine, which starts its step clock's statistics again (`AsyncEngine.set_config`), so
    `mock_rep_end` reads the repetition's own. Returns {"ok": the engine answered with one
    engine at the shape, "error": why not}."""
    try:
        out = _mock_timing(ctx, pod_id, dict(C10_MOCK_SHAPE))
    except SessionStop:
        raise
    except Exception as e:
        return {"ok": False, "error": f"not reset: {type(e).__name__}"}
    if out.get("engines") != 1 or out.get("timing") != C10_MOCK_SHAPE:
        return {"ok": False, "error": f"not reset: {out.get('engines')} engines or not the shape"}
    return {"ok": True}


def mock_rep_end(ctx: SessionCtx, pod_id: str, start: dict[str, Any] | None) -> dict[str, Any]:
    """After a rehearsal repetition: the mock engine's step clock over it (from
    `mock_rep_start` to now: warm-up, window and drain), and whether the engine kept the
    8B's C10 shape throughout (`shape_held`: reset at the start and still at the shape
    now). Never raises but `SessionStop`."""
    out: dict[str, Any] = {"shape_held": False, "clock": None}
    if not start or not start.get("ok"):
        out["error"] = (start or {}).get("error") or "not reset"
        return out
    try:
        read = _mock_timing(ctx, pod_id, None)
    except SessionStop:
        raise
    except Exception as e:
        out["error"] = f"not read: {type(e).__name__}"
        return out
    out["clock"] = read.get("clock")
    out["shape_held"] = read.get("engines") == 1 and read.get("timing") == C10_MOCK_SHAPE
    if not out["shape_held"]:
        out["error"] = f"read: {read.get('engines')} engines or not the shape"
    return out


def restore_mock_shape(ctx: SessionCtx, res: ItemResult, record: dict[str, Any]) -> None:
    """After the rehearsal's C10: the step clock's statistics since their last start (the
    last repetition's start, `mock_rep_start`, or the shape's setting when no repetition
    ran; each repetition's own are in its `mock_clock`: whether the mock held the shape's
    37.75 ms step on the box), then the engine's timing as it was. A failure is noted; the
    verdict stands."""
    previous = record.get("previous")
    try:
        out = _mock_timing(ctx, str(record["pod_id"]), previous if previous else None)
    except Exception as e:  # in a `finally`: never in place of C10's own exception
        record["restored"] = False
        res.notes.append(
            f"the rehearsal's mock engine was not read or restored: {type(e).__name__}"
        )
        return
    record["clock"] = out.get("clock")
    record["restored"] = bool(previous) and out.get("timing") == previous


def rehearsal_numbers(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """§3 step 1: the `acceptance` container's peak memory and the box's free memory, and
    the last attempt's (b) and c2 forms with their inputs (`rehearsal_forms`; recorded, not
    gated)."""
    peak = 0
    free: list[int] = []
    for a in attempts:
        for r in a["reps"]:
            for name, c in (r.get("cpu") or {}).items():
                if role_of(name) == "acceptance" and c.get("peak_mem_bytes"):
                    peak = max(peak, int(c["peak_mem_bytes"]))
            if "box_mem_available_min_kb" in r:
                free.append(int(r["box_mem_available_min_kb"]))
    out: dict[str, Any] = {
        "acceptance_peak_mem_bytes": peak or None,
        "box_mem_available_min_kb": min(free) if free else None,
        "c10_forms": attempts[-1].get("forms") if attempts else None,
    }
    with contextlib.suppress(ImportError, AttributeError):
        import resource

        out["driver_maxrss_kb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return out


# ---------------------------------------------------------------------------- C8


def c8(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C8: gateway-to-pod RTT per replica over C10's gateway windows (from
    `ctx.shared["c10_rtt"]`, the gateway's histogram, quantiles interpolated), the direct
    path's raw min_rtt samples over its windows (`ctx.shared["c10_direct_rtt"]`, exact),
    the replica's RTT before C10 (C1's window included), plus 20 TCP connects from the
    poolmgr container. Waits for `lead.done`."""
    if lead.standalone:
        raise NotRun("C10 is not selected: C8 reads its windows")
    pod = ctx.ready_pod()
    res.numbers.update(pod_id=pod.pod_id, data_center=pod.data_center)
    c1 = ctx.windows.get("c1")
    if c1 is not None:
        res.numbers["c1_window"] = [c1[0].isoformat(), c1[1].isoformat()]
    try:
        page = DEPS.metrics(ctx.args.gateway_metrics)
        before = parse_histograms(page, RTT_METRIC, match={"model": ctx.model}, by="replica")
        res.numbers["before_c10"] = {k: h.summary_ms() for k, h in sorted(before.items())}
        res.notes.append(
            "before_c10: the replica's RTT histogram from its first request to C10's start"
            " (C1's calls among them; the histogram is cumulative, so C1 alone is not split out)"
        )
    except Exception as e:
        res.notes.append(f"gateway metrics before C10: {type(e).__name__}")
    check(pod.public_ip and pod.proxy_port, f"pod {pod.pod_id} has no public address")
    assert pod.public_ip is not None and pod.proxy_port is not None
    tcp = tcp_connects(ctx, pod.public_ip, pod.proxy_port)
    ms = [float(v) for v in tcp.get("ms") or []]
    res.numbers["tcp_connect"] = {
        "n": len(ms),
        "errors": int(tcp.get("errors") or 0),
        "p50_ms": round(percentile(ms, 50), 3) if ms else None,
        "p95_ms": round(percentile(ms, 95), 3) if ms else None,
        "min_ms": round(min(ms), 3) if ms else None,
    }
    while not lead.done.is_set():
        ctx.sleep(1.0)
    windows = ctx.shared.get("c10_rtt") or []
    per: dict[str, list[Hist]] = {}
    for w in windows:
        for replica, h in w["replicas"].items():
            per.setdefault(replica, []).append(h)
    res.numbers["c10_windows"] = len(windows)
    res.numbers["c10"] = {k: merged(v).summary_ms() for k, v in sorted(per.items())}
    direct = ctx.shared.get("c10_direct_rtt") or []
    res.numbers["c10_direct_raw"] = judge.rtt_raw(
        [float(v) for w in direct for v in w.get("ms") or []],
        [float(v) for w in direct for v in w.get("per_connection") or []],
    )
    res.numbers["c10_direct_windows"] = len(direct)
    check(windows, "C10 recorded no measured window")
    check(any(merged(v).count > 0 for v in per.values()), "no RTT samples in C10's windows")
    mine = res.numbers["c10"].get(pod.pod_id or "") or next(iter(res.numbers["c10"].values()))
    if mine.get("p50_ms") is not None and res.numbers["tcp_connect"]["p50_ms"] is not None:
        res.numbers["tcp_minus_rtt_p50_ms"] = round(
            res.numbers["tcp_connect"]["p50_ms"] - mine["p50_ms"], 3
        )
    res.notes.append(
        "recorded, not gated (§4 C8); never folded into the gateway's overhead. c10: the"
        " gateway's histogram per replica (quantiles interpolated in its buckets);"
        " c10_direct_raw: the direct path's per-request and per-connection min_rtt (exact)"
    )


# ---------------------------------------------------------------------------- C11


def c11(ctx: SessionCtx, res: ItemResult) -> None:
    """C11: gateway p50 added overhead against the real pod (§4 C11, §9 Q10):
    `overhead_probe.py` in the poolmgr container, 400 pairs in epochs of
    `C11_ROTATE_EVERY` on new connections on both paths (the gateway's rotation verified
    on its metrics), key and token on stdin. Fails at p50 >= 10 ms, or when an epoch's
    rotation was not verified, or the direct path did not open exactly one connection per
    epoch."""
    rep = ctx.ready_replica()
    check(rep is not None, f"{ctx.model} has no ready replica")
    check(ctx.tenant is not None, "no test tenant")
    assert rep is not None and ctx.tenant is not None
    before: dict[str, Hist] = {}
    with contextlib.suppress(Exception):
        before = parse_histograms(
            DEPS.metrics(ctx.args.gateway_metrics), OVERHEAD_METRIC, by="phase"
        )
    start = ctx.clock.now()
    out = ctx.poolmgr.script(
        overhead_program(),
        "overhead",
        data={
            "key": ctx.tenant.key,
            "token": rep["token"],
            "url": rep["url"],
            "server_name": rep["server_name"],
            "model": ctx.model,
            "pairs": C11_PAIRS,
            "extra": [
                "--rotate-every",
                str(C11_ROTATE_EVERY),
                "--gateway-metrics",
                GATEWAY_METRICS_INTERNAL,
            ],
        },
        timeout=1200,
    )
    end = ctx.clock.now()
    result = _last_json(out)
    res.numbers.update(
        {k: round(v, 3) if isinstance(v, float) else v for k, v in result.items()},
        pod_id=rep.get("id"),
    )
    try:
        after = parse_histograms(
            DEPS.metrics(ctx.args.gateway_metrics), OVERHEAD_METRIC, by="phase"
        )
        res.numbers["gateway_overhead"] = {
            k: h.summary_ms() for k, h in sorted(hist_deltas(after, before).items())
        }
        res.notes.append(
            "gateway_overhead: the gateway's own overhead histogram over the probe"
            " (pre_dispatch, settle; quantiles interpolated in its buckets, means exact)"
        )
    except Exception as e:
        res.notes.append(f"gateway metrics: {type(e).__name__}")
    res.numbers["upstream_timing"] = upstream_timing(ctx, None, (start, end), stream=False)
    p50 = result.get("overhead_p50_ms")
    check(isinstance(p50, int | float), "the probe reported no overhead_p50_ms")
    assert isinstance(p50, int | float)
    failures = []
    if float(p50) >= C11_P50_MS:
        failures.append(f"p50 overhead {float(p50):.3f} ms >= {C11_P50_MS:.0f} ms")
    epochs = result.get("epochs")
    if not result.get("gateway_metrics_read"):
        failures.append("the probe could not read the gateway's metrics: rotations not verified")
    if not isinstance(epochs, int) or result.get("gateway_rotations_verified") != epochs:
        failures.append(
            f"the gateway's connection was renewed in {result.get('gateway_rotations_verified')}"
            f" of {epochs} epochs: the route-luck average does not hold"
        )
    if result.get("stopped_early"):
        failures.append(
            f"the probe stopped after {result.get('pairs')} of {C11_PAIRS} pairs, at the first"
            " epoch whose rotation was not verified"
        )
    elif result.get("pairs") != C11_PAIRS:
        failures.append(f"the probe measured {result.get('pairs')} pairs, not {C11_PAIRS}")
    if result.get("direct_new_connections") != epochs:
        failures.append(
            f"the direct path opened {result.get('direct_new_connections')} connections in"
            f" {epochs} epochs, not one per epoch"
        )
    check(not failures, "; ".join(failures))


# ---------------------------------------------------------------------------- C19


class RequestLoop:
    """C19's light request loop: one short canaried request every `every_s`, sent from the
    clock's `sleep` while the MANUAL steps and the adoption waits run. Records every
    request with its step, its send and answer times (the box's clock, the one `docker
    inspect` and the manager's pool use) and, for a failure, its status, error code and
    `Retry-After` header as sent (None when absent; never the body's text)."""

    def __init__(self, ctx: SessionCtx, every_s: float = C19_LOOP_EVERY_S) -> None:
        self.ctx = ctx
        self.every_s = every_s
        self.step = 0
        self.last = -math.inf
        self.requests: list[dict[str, Any]] = []
        # The pool as the gateway reads it, every tick: (time, replica id, token hash).
        self.pool_obs: list[tuple[dt.datetime, str | None, str | None]] = []

    def observe(self) -> None:
        rep = self.ctx.ready_replica()
        self.pool_obs.append(
            (self.ctx.clock.now(), None if rep is None else rep.get("id"), token_hash(rep))
        )

    def tick(self) -> None:
        self.observe()
        if self.ctx.clock.monotonic() - self.last >= self.every_s:
            self.send()

    def adopted_at(
        self, after: dt.datetime, pod_id: str | None, old: str | None
    ) -> tuple[dt.datetime, dt.datetime] | None:
        """(the last read before the pod showed up re-keyed, the first read that showed
        it), both after `after`; None when it never showed up."""
        for i, (at, rid, h) in enumerate(self.pool_obs):
            if at >= after and rid == pod_id and h is not None and h != old:
                if i == 0 or self.pool_obs[i - 1][0] < after:
                    return None  # no read between the prompt and the adoption
                return self.pool_obs[i - 1][0], at
        return None

    def send(self) -> None:
        ctx = self.ctx
        self.last = ctx.clock.monotonic()
        prompt = f"{ctx.canary()} Reply with ok."
        rec: dict[str, Any] = {"step": self.step, "sent_at": ctx.clock.now()}
        self.requests.append(rec)
        try:
            r = ctx.http.post(
                "/chat/completions",
                json={
                    "model": ctx.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 4,
                },
            )
        except Exception as e:
            rec.update(answered_at=ctx.clock.now(), status=None, code=None, cause=type(e).__name__)
            return
        rec.update(answered_at=ctx.clock.now(), status=r.status_code, code=None)
        if r.status_code == 200:
            return
        rec["retry_after"] = None  # unreadable headers count as a missing Retry-After
        with contextlib.suppress(AttributeError, TypeError):
            rec["retry_after"] = r.headers.get("Retry-After")
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            rec["code"] = (r.json().get("error") or {}).get("code")
        rec["cause"] = f"HTTP {r.status_code} {rec['code']}"

    @property
    def failures(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r.get("status") != 200]

    def summary(self) -> dict[str, Any]:
        steps = sorted({r["step"] for r in self.requests})
        return {
            str(s): {
                "sent": sum(1 for r in self.requests if r["step"] == s),
                "ok": sum(1 for r in self.requests if r["step"] == s and r.get("status") == 200),
                "failed": sum(1 for r in self.failures if r["step"] == s),
                "causes": dict(Counter(f["cause"] for f in self.failures if f["step"] == s)),
                # Per header value; "None" is an HTTP answer without the header, and a
                # failure with no HTTP answer at all (an exception) is "no answer".
                "retry_after": dict(
                    Counter(
                        "no answer" if f.get("status") is None else str(f.get("retry_after"))
                        for f in self.failures
                        if f["step"] == s
                    )
                ),
            }
            for s in steps
        }

    def max_idle_s(self) -> float:
        """The longest stretch with no request in flight or due (an answer to the next
        send), seconds: a stalled loop would cover no restart window."""
        gaps = [
            (b["sent_at"] - a["answered_at"]).total_seconds()
            for a, b in itertools.pairwise(self.requests)
        ]
        return round(max(gaps, default=0.0), 3)


class _LoopClock:
    """`ctx.clock` while C19 waits: the session's clock, with the request loop ticking
    after every sleep (so `ctx.manual`'s polls drive it)."""

    def __init__(self, inner: Any, tick: Callable[[], None]) -> None:
        self.inner = inner
        self.tick = tick

    def now(self) -> dt.datetime:
        return self.inner.now()  # type: ignore[no-any-return]

    def monotonic(self) -> float:
        return float(self.inner.monotonic())

    def sleep(self, seconds: float) -> None:
        """In steps of `C19_ADOPT_POLL_S`, the loop ticking after each: the pool is read
        four times a second all through C19, so a restart window's end is known to that."""
        left = seconds
        while left > 0:
            step = min(C19_ADOPT_POLL_S, left)
            self.inner.sleep(step)
            left -= step
            self.tick()


def token_hash(rep: dict[str, Any] | None) -> str | None:
    """A hash of the replica's pod token, held in memory to tell a re-keyed replica from
    the old one; the token itself is never recorded."""
    if rep is None or not rep.get("token"):
        return None
    return hashlib.sha256(str(rep["token"]).encode()).hexdigest()


def wait_adopted(ctx: SessionCtx, pod_id: str | None, old_token: str | None) -> float | None:
    """Seconds until the model's ready replica is `pod_id` again under a new pod token (the
    recreated manager adopted and re-keyed it: the old entry, which stays in the hash until
    the new manager's first publish, never counts), or None after `ADOPT_WAIT_S`."""
    t0 = ctx.clock.monotonic()
    while True:
        rep = ctx.ready_replica()
        if rep is not None and rep.get("id") == pod_id and token_hash(rep) not in (None, old_token):
            return round(ctx.clock.monotonic() - t0, 2)
        if ctx.clock.monotonic() - t0 >= ADOPT_WAIT_S:
            return None
        ctx.sleep(C19_ADOPT_POLL_S)


def parse_docker_time(value: str) -> dt.datetime:
    """`docker inspect`'s RFC 3339 time (nanoseconds, `Z`) as an aware datetime."""
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$", value)
    if not m:
        raise ValueError(f"not a docker time: {value!r}")
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    return dt.datetime.fromisoformat(f"{m.group(1)}.{frac}{zone}")


def poolmgr_started(ctx: SessionCtx) -> dict[str, Any]:
    """The poolmgr container's id and `.State.StartedAt` (box clock)."""
    cid = ctx.poolmgr.container()
    out, _ = DEPS.docker(ctx, "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", cid)
    full, started = out.split()
    return {"id": full, "started_at": parse_docker_time(started)}


def scan_logs(ctx: SessionCtx, service: str, since: dt.datetime) -> str:
    """The `service` container's log since `since`, read again (the same evidence) up to
    `C19_LOG_READS` times when a read fails (a container just recreated). Raises when no
    read succeeds."""
    stamp = since.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    project = ctx.poolmgr.project
    last: Exception | None = None
    for n in range(C19_LOG_READS):
        if n:
            ctx.sleep(C19_LOG_EVERY_S)
        try:
            ids, _ = DEPS.docker(
                ctx, "ps", "-q",
                "--filter", f"label=com.docker.compose.project={project}",
                "--filter", f"label=com.docker.compose.service={service}",
            )  # fmt: skip
            cids = ids.split()
            check(len(cids) == 1, f"{len(cids)} {service} containers")
            stdout, stderr = DEPS.docker(ctx, "logs", "--since", stamp, cids[0], timeout=120)
            return stdout + "\n" + stderr
        except Exception as e:
            last = e
    raise AcceptanceError(f"{service} logs not read: {type(last).__name__}: {last}"[:300])


def trust_counts(text: str) -> dict[str, int]:
    return {m: text.count(m) for m in TRUST_MARKERS}


_ADOPTED = re.compile(r"adopted pod (\S+) \(\S+\) in (\d+(?:\.\d+)?) s\b")


def adoption_seconds(text: str, pod_id: str | None) -> float | None:
    """The manager's own time to adopt `pod_id`, from its `adopted pod <id> (<model>) in
    <s> s` line (the last one in `text`; docs/phase1-contracts.md §10 "Restart gap"), or
    None (no such line: a release before it, or no adoption logged)."""
    found = [float(m[2]) for m in _ADOPTED.finditer(text) if pod_id and m[1] == pod_id]
    return found[-1] if found else None


def upstream_failures(text: str, model: str) -> list[dict[str, Any]]:
    """The gateway's `upstream attempt failed` lines for `model`: their times and replicas
    (never the line or its error text)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if not isinstance(doc, dict) or doc.get("msg") != "upstream attempt failed":
            continue
        if doc.get("model") != model:
            continue
        ts = judge._ts(doc.get("ts"))
        out.append({"at": ts, "request_id": doc.get("request_id"), "replica": doc.get("replica")})
    return out


def retry_after_problem(value: Any) -> str | None:
    """Why a 503 `model_unavailable`'s `Retry-After` fails C19 (user, 2026-12-06), or
    None: it must be an integer of seconds (ASCII digits only, RFC 9110's delay-seconds;
    never an HTTP date) from `C19_RETRY_AFTER_MIN_S` to `C19_RETRY_AFTER_MAX_S`."""
    if value is None:
        return "no Retry-After"
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        return f"Retry-After {value!r} is not an integer of seconds"
    if not C19_RETRY_AFTER_MIN_S <= int(value) <= C19_RETRY_AFTER_MAX_S:
        return f"Retry-After {value!r} is outside {C19_RETRY_AFTER_MIN_S}-{C19_RETRY_AFTER_MAX_S} s"
    return None


def in_window(start: dt.datetime, end: dt.datetime, windows: dict[int, Any]) -> bool:
    return any(w is not None and w["start"] <= start and end <= w["end"] for w in windows.values())


def _prompt(ctx: SessionCtx, n: int, name: str, what: str) -> str:
    mode = SERVING_MODE.get(ctx.phase, "m4-<phase>")
    release = getattr(ctx.args, "release", None) or "<release sha>"
    return (
        f"docs/runbook-pod-ca.md step {n} ({name}): {what}; then `loom-deploy apply --release"
        f" {release} --serving {mode}` and check the step's gate. Answer"
        ' {"done": true, "apply_exit": <exit code>, "gate": true|false,'
        ' "poolmgr_started_at": "<the time apply printed>"}'
    )


def _steady(ctx: SessionCtx, loop: RequestLoop, step: int) -> None:
    """`C19_STEADY_S` of the loop with nothing changing (before step 1, after the last
    adoption): every request must succeed. It runs until both the 30 s have passed and
    the step holds `C19_STEADY_S / C19_LOOP_EVERY_S` requests: the loop sends at most every
    `every_s` from the send's start, on a 0.25 s tick, so slow answers space the sends out
    (one at 2.25 s) and 30 s alone could hold 14. A loop that still has too few after
    three times that has stalled; c19 then fails the step on its count."""
    loop.step = step
    need = math.ceil(C19_STEADY_S / C19_LOOP_EVERY_S)
    t0 = ctx.clock.monotonic()
    loop.send()
    while ctx.clock.monotonic() - t0 < C19_STEADY_S or (
        sum(1 for r in loop.requests if r["step"] == step) < need
        and ctx.clock.monotonic() - t0 < 3 * C19_STEADY_S
    ):
        ctx.sleep(C19_ADOPT_POLL_S)


def c19(ctx: SessionCtx, res: ItemResult) -> None:
    """C19: one pod CA rollover (MANUAL runbook steps 1-3 via `ctx.manual`) with a light
    canaried request loop (`ctx.canary()`).

    Pass (§4 C19, §9 Q11 and Q12; M4-1 option A, chosen 2026-12-06): every request before step 1
    (`C19_STEADY_S` of them) and after the last adoption succeeds; a failed request passes
    only if it is a 503 `model_unavailable` sent and answered inside the measured restart
    window of its step, [S_n, E_n]: S_n the recreated poolmgr container's StartedAt (after
    the step's prompt, a new container), E_n the last pool read that did not yet show the
    pod re-keyed plus the gateway's pool cache (`POOL_CACHE_TTL_S`, 1 s), and its
    `Retry-After` is an integer of seconds from 1 to 240 (`retry_after_problem`; user,
    2026-12-06: missing, not an integer, 0 or over 240 fails). Each window holds
    a request, the loop never idles over `C19_MAX_IDLE_S`, each apply exits 0 with its gate
    passed, the pod is adopted (no new row), the pod's certificate switches to the new CA,
    the manager trusts one CA after the drop, no trust marker in any manager's or the
    gateway's log, no gateway `upstream attempt failed` line for the model outside a window,
    and no `TLS handshake with <EIP> failed` or `reload failed` line in the pod proxy's log
    (B20). A timeout mid-rollover is NOT RUN (the session does not pass)."""
    check(ctx.http is not None, "no public client")
    pod = ctx.ready_pod()
    rows_before = {r.id for r in ctx.rows(ctx.model)}
    since = ctx.clock.now()
    res.numbers["pod_id"] = pod.pod_id
    problems: list[str] = []
    eip = getattr(ctx.args, "elastic_ip", None)
    if not eip:
        problems.append("no --elastic-ip: the pod proxy's handshake lines cannot be matched")
    # Read before step 1; a failure here is recorded and the rollover still runs (the
    # switch check then rests on the signer alone).
    try:
        baseline = pod_cert(ctx, pod)
    except Exception as e:
        baseline = {"error": f"{type(e).__name__}: {e}"[:200]}
    res.numbers["baseline_cert"] = baseline
    watch: Any = None
    try:
        watch = m4_items_tls.LogWatch(
            ctx,
            pod,
            {"handshake": f"TLS handshake with {eip} ", "reload_failed": "reload failed"},
        )
    except Exception as e:
        problems.append(f"the pod proxy's log not read before step 1: {type(e).__name__}")
    pid0 = None if watch is None else watch.pid
    try:
        start = poolmgr_started(ctx)
    except Exception as e:
        start = None
        problems.append(f"the poolmgr container's start not read: {type(e).__name__}")
    steps: list[dict[str, Any]] = []
    res.numbers["steps"] = steps
    windows: dict[int, dict[str, Any] | None] = {}
    proxy_reads: list[str] = []
    loop = RequestLoop(ctx)
    inner = ctx.clock
    ctx.clock = _LoopClock(inner, loop.tick)
    not_run: str | None = None
    completed = False
    previous = start
    # B20's markers over each manager's life: besides the read after its adoption, each
    # manager's log is read again (from its step's prompt) just before the next step's
    # prompt, and the last one's after the final steady 30 s, so lines it wrote after
    # its adoption are read too. (Lines between the next prompt and the recreate are
    # not: compose removes the old container.)
    rescans: list[dict[str, Any]] = []
    manager, manager_since = 0, since

    def rescan() -> None:
        try:
            counts: dict[str, Any] = trust_counts(scan_logs(ctx, "poolmgr", manager_since))
        except AcceptanceError as e:
            counts = {"error": str(e)}
        rescans.append(
            {"manager": manager, "read_at": ctx.clock.now().isoformat(), "counts": counts}
        )

    try:
        _steady(ctx, loop, 0)  # step 0: before the rollover
        for n, name, what in C19_STEPS:
            loop.step = n
            rescan()  # the manager the coming apply replaces, up to now
            prompted = ctx.clock.now()
            entry: dict[str, Any] = {"step": n, "name": name, "started_at": prompted.isoformat()}
            steps.append(entry)
            old_token = token_hash(ctx.ready_replica())
            try:
                answer = ctx.manual(f"c19-step{n}", _prompt(ctx, n, name, what))
            except NotRun as e:
                done = f"after step {n - 1} the box is mid-rollover" if n > 1 else "nothing changed"
                not_run = f"{e} ({done}: finish or undo it per docs/runbook-pod-ca.md)"
                break
            entry["answered_at"] = ctx.clock.now().isoformat()
            entry["answer"] = {
                k: answer.get(k) for k in ("done", "apply_exit", "gate", "poolmgr_started_at")
            }
            # The apply recreated the manager's container: look it up again.
            ctx.poolmgr.forget()
            adopted = wait_adopted(ctx, pod.pod_id, old_token)
            entry["adopted_after_s"] = adopted
            seen = loop.adopted_at(prompted, pod.pod_id, old_token)
            windows[n] = None
            try:
                now_start = poolmgr_started(ctx)
            except Exception as e:
                now_start = None
                entry["poolmgr"] = {"error": type(e).__name__}
                problems.append(
                    f"step {n}: the manager's start not read: restart window not measured"
                )
            if now_start is not None:
                entry["poolmgr_started_at"] = now_start["started_at"].isoformat()
                recreated = now_start["started_at"] > prompted and (
                    previous is None or now_start["id"] != previous["id"]
                )
                entry["poolmgr_recreated"] = recreated
                if not recreated:
                    problems.append(f"step {n}: the apply did not recreate the manager")
                elif seen is None:
                    if adopted is not None:
                        problems.append(
                            f"step {n}: the adoption's time not read: window not measured"
                        )
                else:
                    last_absent, _ = seen
                    windows[n] = w = {
                        "start": now_start["started_at"],
                        "end": last_absent + dt.timedelta(seconds=POOL_CACHE_TTL_S),
                    }
                    entry["window"] = {k: v.isoformat() for k, v in w.items()}
                previous = now_start
                if recreated:
                    manager, manager_since = n, prompted
            new_rows = [r.pod_id or r.id for r in ctx.rows(ctx.model) if r.id not in rows_before]
            entry["new_rows"] = len(new_rows)
            try:
                entry["cert"] = pod_cert(ctx, pod)
            except Exception as e:
                entry["cert"] = {"error": f"{type(e).__name__}: {e}"[:200]}
            # This manager's log, before the next apply recreates it (B20's markers), and
            # its own adoption time (information: no pass rule reads it).
            try:
                text = scan_logs(ctx, "poolmgr", prompted)
                entry["poolmgr_trust"] = trust_counts(text)
                entry["adoption_s"] = adoption_seconds(text, pod.pod_id)
            except AcceptanceError as e:
                entry["poolmgr_trust"] = {"error": str(e)}
                entry["adoption_s"] = None
            if watch is not None:
                proxy_reads.append(_poll_watch(ctx, watch))
            if answer.get("done") is not True or answer.get("apply_exit") != 0:
                problems.append(
                    f"step {n} ({name}): not done (apply exit {answer.get('apply_exit')})"
                )
                break
            if answer.get("gate") is not True:
                problems.append(f"step {n} ({name}): the operator's gate is {answer.get('gate')}")
            if adopted is None:
                problems.append(
                    f"step {n}: the pod was not ready again within {ADOPT_WAIT_S:.0f} s"
                )
            if new_rows:
                problems.append(f"step {n}: new serving_pods rows {new_rows} (no adoption)")
        else:  # every step answered and applied
            completed = True
            ctx.sleep(POOL_CACHE_TTL_S)  # the gateway's pool cache, after the last publish
            _steady(ctx, loop, 4)  # after step 3
            rescan()  # the last manager, through the final steady 30 s
    finally:
        ctx.clock = inner
    res.numbers["requests"] = loop.summary()
    res.numbers["failures"] = [
        {k: (v.isoformat() if isinstance(v, dt.datetime) else v) for k, v in f.items()}
        for f in loop.failures[:100]
    ]
    res.numbers["max_idle_s"] = idle = loop.max_idle_s()
    try:
        gw_text = scan_logs(ctx, "gateway", since)
    except AcceptanceError as e:
        gw_text = None
        problems.append(str(e))
    if watch is not None:
        proxy_reads.append(_poll_watch(ctx, watch))
        res.numbers["proxy_log"] = {
            "counts": dict(watch.counts),
            "rotated": watch.rotated,
            "pid_before": pid0,
            "pid_after": watch.pid,
            "read_errors": [r for r in proxy_reads if r],
        }
    # Requests: a failure passes only inside its step's measured window.
    for f in loop.failures:
        win = windows.get(f["step"])
        ok = (
            f["step"] in (1, 2, 3)
            and f.get("status") == 503
            and f.get("code") == "model_unavailable"
            and win is not None
            and win["start"] <= f["sent_at"]
            and f["answered_at"] <= win["end"]
        )
        if not ok:
            problems.append(
                f"step {f['step']}: a request failed outside a measured restart window"
                f" ({f.get('cause')}, sent {f['sent_at'].isoformat()})"
            )
            continue
        why = retry_after_problem(f.get("retry_after"))
        if why is not None:
            problems.append(
                f"step {f['step']}: a 503 model_unavailable inside the restart window had"
                f" {why} (needs an integer {C19_RETRY_AFTER_MIN_S}-{C19_RETRY_AFTER_MAX_S}"
                f" s; sent {f['sent_at'].isoformat()})"
            )
    for n, win in windows.items():
        if win is None:
            continue
        if not any(win["start"] <= r["sent_at"] <= win["end"] for r in loop.requests):
            problems.append(f"step {n}: no request inside the restart window: not measured")
    if idle > C19_MAX_IDLE_S:
        problems.append(f"the request loop idled {idle:.0f} s (> {C19_MAX_IDLE_S:.0f} s)")
    for step in (0, 4) if completed else (0,):
        sent = [r for r in loop.requests if r["step"] == step]
        if len(sent) < C19_STEADY_S / C19_LOOP_EVERY_S:
            problems.append(
                f"step {step}: {len(sent)} requests, not the steady {C19_STEADY_S:.0f} s"
            )
    # Logs (B20): counts only.
    trust: dict[str, Any] = {"poolmgr_steps": [s.get("poolmgr_trust") for s in steps]}
    for s in steps:
        counts = s.get("poolmgr_trust") or {}
        if "error" in counts:
            problems.append(f"step {s['step']}: the manager's log not scanned ({counts['error']})")
        elif any(counts.values()):
            problems.append(f"step {s['step']}: trust failures in the poolmgr log: {counts}")
    trust["poolmgr_rescans"] = rescans
    for r in rescans:
        counts = r["counts"]
        if "error" in counts:
            problems.append(
                f"manager {r['manager']}: its log not read again at {r['read_at']}"
                f" ({counts['error']})"
            )
        elif any(counts.values()):
            problems.append(
                f"manager {r['manager']}: trust failures in the poolmgr log (read at"
                f" {r['read_at']}): {counts}"
            )
    if gw_text is not None:
        trust["gateway"] = gw = trust_counts(gw_text)
        if any(gw.values()):
            problems.append(f"trust failures in the gateway log: {gw}")
        failed = upstream_failures(gw_text, ctx.model)
        outside = [u for u in failed if u["at"] is None or not in_window(u["at"], u["at"], windows)]
        trust["gateway_upstream_failures"] = {"total": len(failed), "outside": len(outside)}
        if outside:
            problems.append(
                f"{len(outside)} gateway `upstream attempt failed` line(s) for {ctx.model}"
                " outside a measured restart window"
            )
    res.numbers["trust_failures"] = trust
    if watch is not None:
        if any(proxy_reads):
            problems.append(f"the pod proxy's log not read: {[r for r in proxy_reads if r][-1]}")
        if watch.rotated or watch.pid != pid0:
            problems.append(
                f"the pod proxy's log rotated or the proxy restarted (pid {pid0} -> {watch.pid})"
            )
        if watch.counts["handshake"] or watch.counts["reload_failed"]:
            problems.append(f"the pod proxy logged {dict(watch.counts)} during the rollover (B20)")
    by_step = {s["step"]: s for s in steps if "answered_at" in s}  # the steps applied
    switched = (by_step.get(2) or {}).get("cert") or {}
    if "error" in baseline:
        problems.append(f"the pod's certificate before step 1 unread ({baseline['error']})")
    if "issuer" in switched:
        if switched["issuer"] == baseline.get("issuer"):
            problems.append("after the switch the pod still serves a certificate from the old CA")
        if switched["issuer"] != switched.get("signer"):
            problems.append("after the switch the pod's certificate is not from the signing CA")
    elif 2 in by_step:
        problems.append(f"after the switch: pod certificate unread ({switched.get('error')})")
    if 3 in by_step:
        dropped = by_step[3].get("cert") or {}
        if "trusted" not in dropped:
            problems.append(f"after the drop: the manager's trust unread ({dropped.get('error')})")
        elif len(dropped["trusted"]) != 1:
            problems.append(
                f"after the drop the manager trusts {len(dropped['trusted'])} CAs, not 1"
            )
    check(not problems, "; ".join(problems))
    if not_run is not None:  # nothing failed so far, but the rollover did not finish
        raise NotRun(not_run)


def _poll_watch(ctx: SessionCtx, watch: Any) -> str:
    """One read of the pod proxy's log from where the last stopped, retried while the
    recreated poolmgr container comes up (its offset kept: no line lost). Returns "" or
    the last error."""
    err = ""
    for n in range(C19_LOG_READS):
        if n:
            ctx.sleep(C19_LOG_EVERY_S)
        try:
            watch.poll()
            return ""
        except Exception as e:
            err = f"{type(e).__name__}"
    return err
