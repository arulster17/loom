"""M4 acceptance items on load and the CA rollover: C8 (a companion of C10), C10, C11,
C19 (docs/phase1-m4-spec.md §4, §5).

- C10 (§5 "Load test"): the Lab's own requests at the Lab's own times (the prepared sets,
  P13), open loop through `http://gateway:8080/v1` from the `acceptance` container, 3
  repetitions, combined as the Lab combines them (bench's `log_mean_ci`: geometric mean
  over repetitions, log-t interval), judged by §9 Q3's rule against the Lab row read from
  the Lab's CSVs (P12). A run where the client or a container fell behind is invalid, not
  failed. One re-run after an invalid attempt, one after a miss.
- C8 (§5 "RTT"): `loom_gateway_upstream_rtt_seconds` per replica over C10's measured
  windows (C10 snapshots the histogram at each window's start and end and hands the deltas
  over in `ctx.shared["c10_rtt"]`), plus 20 TCP connects from the poolmgr container.
- C11: M1 item d's `overhead_probe.py` piped into the poolmgr container against the real
  pod, 400 pairs; the tenant key and the pod token travel on stdin (`M4_DATA`), never in
  argv (§7 "Secrets"; item d passes `--api-key` in argv, which M4 refuses).
- C19: runbook-pod-ca.md steps 1-3 as MANUAL steps while a light canaried request loop
  runs; failures per step with cause, the manager's adoption after each restart, the pod's
  certificate issuer before and after the switch, and the trust-failure lines (B20's list)
  in the gateway's and the manager's logs, counted, never printed.

The prepared request sets are read in the layout `loom-m4-requests build` writes (branch
`m4-acceptance-plumbing`, `loom_devstack.m4_requests`): `manifest.json`, a flat
`{<file name>: <sha256>}` (what C0's `check_request_sets` checks), `sets.json`
(`loom-m4-requests/1`: `sets.<phase>` naming `<workload>-<phase>.jsonl`, its sha256, size,
window and repetitions), one JSON line per request. `load_request_set` is a minimal reader
of that layout, kept here until `m4_requests.load_set` is on this branch. The Lab CSVs are
found under `--lab-root` (`ctx.args.lab_root`, default `/app`, where the image puts them),
else under `LOOM_M4_LAB_DIR`.

Every number goes to `res.numbers`; nothing here prints or records a key, a token, the
pool hash or log text. Scripts piped into the poolmgr container print counts, times,
serials and CA names only.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from loom_bench.client.openai_stream import PreparedRequest
from loom_bench.loadgen import native
from loom_bench.loadgen.arrivals import poisson
from loom_bench.loadgen.base import RunResult
from loom_bench.metrics.summary import RunSummary, summarize_run
from loom_bench.stats import log_mean_ci, percentile
from loom_devstack.acceptance import AcceptanceError, ItemResult, check, say
from loom_devstack.m4_session import SERVING_MODE, Lead, NotRun, PodRow, SessionCtx

# ---------------------------------------------------------------------------- constants

# §5: the generator runs in the compose network, past Caddy (m3-d measures that hop).
GATEWAY_INTERNAL = "http://gateway:8080/v1"
LAB_DIR_ENV = "LOOM_M4_LAB_DIR"
REQUESTS_FORMAT = "loom-m4-requests/1"
SETS_FILE = "sets.json"  # the sets' provenance; manifest.json names it with its sha256


@dataclass(frozen=True)
class LabTarget:
    """The Lab row C10 is judged against (§5's table)."""

    leaderboard: str  # repository-relative CSV
    workload: str
    config: str
    gpus: int
    sweep: str | None = None  # the load-sweep CSV (70B), recorded as a cross-check


LAB: dict[str, LabTarget] = {
    "8b": LabTarget("reports/8b-config-sweep-v1/leaderboard.csv", "chat-sharegpt", "bf16", 1),
    "70b": LabTarget(
        "reports/70b-h100-v2/leaderboard.csv",
        "fixed-1k-1k",
        "vllm-tp2-fp8",
        2,
        sweep="docs/img/data/70b-h100-9f0853d7-load-sweep.csv",
    ),
}
# §3 step 1: the rehearsal runs the open-loop generator at a low rate on the mock backend,
# with the 8B's requests; one repetition, no Lab comparison (the mock is not an engine).
REHEARSAL_SET = "8b"
REHEARSAL_RATE = 0.5
REHEARSAL_DURATION_S = 90.0
REHEARSAL_WARMUP_S = 15.0
REHEARSAL_DRAIN_S = 30.0
# §5's table: the Lab's window (duration, warmup, drain; the profiles cited there) and its
# 3 repetitions. C0 checks the prepared set against them before any paid pod exists.
LAB_WINDOW: dict[str, tuple[float, float, float]] = {
    "8b": (255.0, 45.0, 60.0),
    "70b": (180.0, 30.0, 90.0),
}
LAB_REPETITIONS = 3

# §9 Q3, the pass rule; §5, the invalid-run rules.
RTT_MARGIN_MS = 10.0  # TTFT p95 <= Lab high + RTT p95 + 10 ms
MAX_ERROR_RATE = 0.01
SEND_LAG_P99_MS = 50.0
# Neither the gateway nor `acceptance` has a CPU limit (`deploy/compose.prod.yml`); each is
# one Python process, so one core (100% in `docker stats`) is where it stalls. A window is
# invalid when either sits at >= 95% of that for 3 samples in a row (15 s at 5 s apart).
CPU_LIMIT_PCT = 100.0
CPU_AT_LIMIT = 0.95
CPU_AT_LIMIT_RUN = 3
STATS_EVERY_S = 5.0
INVALID_RERUNS = 1
MISS_RERUNS = 1
SUBSTRINGS = 20  # C12: 20 distinctive 40-character substrings of C10's prompts
SUBSTRING_LEN = 40

RTT_METRIC = "loom_gateway_upstream_rtt_seconds"
OVERHEAD_METRIC = "loom_gateway_overhead_seconds"
ENGINE_TTFT = "vllm:time_to_first_token_seconds"
ENGINE_E2E = "vllm:e2e_request_latency_seconds"

TCP_CONNECTS = 20
C11_PAIRS = 400
C11_P50_MS = 10.0

C19_LOOP_EVERY_S = 2.0  # the light request loop: one short canaried request every 2 s
ADOPT_WAIT_S = 180.0  # after each step: the recreated manager re-keys and publishes the pod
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

# §5: the differences between the Lab's runs and M4's, named when a figure misses.
CONFIG_DIFFERENCES = (
    "the Lab's generator ran on the pod over loopback: M4 adds the gateway, mTLS and the RTT",
    "the served engine adds --enable-prompt-tokens-details (plan §9)",
    "the gateway asks for usage on every chunk (continuous_usage_stats, plan §8)",
)


# ---------------------------------------------------------------------------- injectable I/O


class Deps:
    """The I/O the items do outside `ctx`, replaced in tests: the open-loop generator, its
    async sleep, the gateway's metrics page, `docker` commands from the `acceptance`
    container (stats, logs, ps) and the box's memory."""

    def __init__(self) -> None:
        self.run_open_loop: Callable[..., Any] = native.run_open_loop
        self.sleep: Callable[[float], Any] = asyncio.sleep

    def metrics(self, url: str) -> str:
        return httpx.get(url, timeout=10, trust_env=False).text

    def docker(self, ctx: SessionCtx, *argv: str, timeout: float = 60) -> tuple[str, str]:
        code, out, err = ctx.poolmgr.runner(["docker", *argv], None, timeout)
        if code != 0:
            raise AcceptanceError(f"docker {' '.join(argv[:2])}: exit {code}: {err[-300:]}")
        return out, err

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


class RequestSetError(AcceptanceError):
    pass


@dataclass(frozen=True)
class Repetition:
    rep: int
    seed: int
    arrivals: list[float]  # seconds from the run's start, one per request
    requests: list[PreparedRequest]
    warmup: list[bool]


@dataclass(frozen=True)
class RequestSet:
    phase: str
    info: dict[str, Any]  # the manifest's entry: window, rate, repetitions, sources
    reps: list[Repetition]


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RequestSetError(f"{path}: {e}") from None


def load_request_set(d: Path, phase: str) -> RequestSet:
    """The phase's set: `<d>/manifest.json` (`{file name: sha256}`), `<d>/sets.json`
    (`loom-m4-requests/1`) checked against it, and the phase's JSONL checked against both
    (sha256) and `sets.json` (size)."""
    manifest = _read_json(d / "manifest.json")
    if not isinstance(manifest, dict) or not all(isinstance(v, str) for v in manifest.values()):
        raise RequestSetError(f"{d / 'manifest.json'} is not a {{file name: sha256}} map")
    sets_raw = (d / SETS_FILE).read_bytes() if (d / SETS_FILE).is_file() else None
    if sets_raw is None or manifest.get(SETS_FILE) != hashlib.sha256(sets_raw).hexdigest():
        raise RequestSetError(f"{d / SETS_FILE} is missing or does not match the manifest")
    doc = _read_json(d / SETS_FILE)
    if not isinstance(doc, dict) or doc.get("format") != REQUESTS_FORMAT:
        raise RequestSetError(f"{d / SETS_FILE} is not a {REQUESTS_FORMAT} document")
    info = (doc.get("sets") or {}).get(phase)
    if not isinstance(info, dict):
        raise RequestSetError(f"{d / SETS_FILE} has no set for {phase}")
    name = str(info.get("file"))
    path = d / name
    if not path.is_file():
        raise RequestSetError(f"{path} is missing")
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if len(data) != info.get("bytes") or sha != info.get("sha256") or manifest.get(name) != sha:
        raise RequestSetError(f"{path} does not match the manifest's sha256 and size")
    rows: dict[int, list[dict[str, Any]]] = {}
    for line in data.decode("utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows.setdefault(int(row["rep"]), []).append(row)
    reps = []
    for meta in info.get("reps") or []:
        got = rows.get(int(meta["rep"]), [])
        if len(got) != int(meta["requests"]):
            raise RequestSetError(
                f"set {phase} rep {meta['rep']}: {len(got)} requests, manifest {meta['requests']}"
            )
        reps.append(
            Repetition(
                rep=int(meta["rep"]),
                seed=int(meta["seed"]),
                arrivals=[float(r["arrival_s"]) for r in got],
                requests=[
                    PreparedRequest(
                        request_id=str(r["request_id"]),
                        endpoint=r["endpoint"],
                        payload=dict(r["body"]),
                        expected_prompt_tokens=r.get("expected_prompt_tokens"),
                        max_tokens=r.get("max_tokens"),
                        meta=dict(r.get("meta") or {}),
                    )
                    for r in got
                ],
                warmup=[bool(r["warmup"]) for r in got],
            )
        )
    if not reps:
        raise RequestSetError(f"set {phase} has no repetitions")
    return RequestSet(phase, info, reps)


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
        rset = load_request_set(requests_dir, phase)
    except (AcceptanceError, OSError, ValueError, KeyError, TypeError) as e:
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
    return out


def plan_reps(rset: RequestSet, *, rehearsal: bool) -> list[RepPlan]:
    info = rset.info
    timeout = float(info.get("request_timeout_s") or 600.0)
    inflight = int(info.get("max_inflight") or 4096)
    if rehearsal:
        first = rset.reps[0]
        rng = np.random.default_rng(first.seed)
        arrivals = [float(a) for a in poisson(REHEARSAL_RATE, REHEARSAL_DURATION_S, rng)]
        n = len(first.requests)
        reqs = [first.requests[i % n] for i in range(len(arrivals))]
        return [
            RepPlan(
                0,
                first.seed,
                arrivals,
                reqs,
                REHEARSAL_DURATION_S,
                REHEARSAL_WARMUP_S,
                REHEARSAL_DRAIN_S,
                timeout,
                inflight,
                REHEARSAL_RATE,
            )
        ]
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
        for r in rset.reps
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
# certificate; only the engine's TTFT and end-to-end histograms are printed.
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
keep = ("vllm:time_to_first_token_seconds", "vllm:e2e_request_latency_seconds")
print("\\n".join(line for line in r.text.splitlines() if line.startswith(keep)))
"""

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
    return ctx.poolmgr.script(
        ENGINE_METRICS_SRC,
        "engine-metrics",
        data={"url": rep["url"], "server_name": rep["server_name"], "token": rep["token"]},
        timeout=60,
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
    """The compose service a container name belongs to, for the two §5 watches."""
    if "-gateway-" in name:
        return "gateway"
    if "-acceptance-" in name:
        return "acceptance"
    return None


def docker_stats(ctx: SessionCtx) -> dict[str, dict[str, Any]]:
    """One `docker stats --no-stream` sample of the project's containers: CPU % (of one
    core) and memory in bytes, by container name."""
    out, _ = DEPS.docker(ctx, "stats", "--no-stream", "--format", "{{json .}}", timeout=60)
    prefix = f"{ctx.poolmgr.project}-"
    sample: dict[str, dict[str, Any]] = {}
    for line in out.splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            d = json.loads(line)
            name = str(d.get("Name") or "")
            if not name.startswith(prefix):
                continue
            cpu = float(str(d.get("CPUPerc") or "0").rstrip("%") or 0)
            mem = _mem_bytes(str(d.get("MemUsage") or "").split("/")[0])
            sample[name] = {"cpu_pct": cpu, "mem_bytes": mem}
    return sample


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
    mem_available_kb: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _snapshot(ctx: SessionCtx, rep: dict[str, Any] | None, obs: Observation) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    try:
        snap["gateway"] = DEPS.metrics(ctx.args.gateway_metrics)
    except Exception as e:
        obs.errors.append(f"gateway metrics: {type(e).__name__}"[:200])
    if rep is not None:
        try:
            snap["engine"] = engine_metrics(ctx, rep)
        except Exception as e:
            obs.errors.append(f"engine metrics: {type(e).__name__}"[:200])
    return snap


def _sample(ctx: SessionCtx, obs: Observation) -> None:
    try:
        obs.samples.append(docker_stats(ctx))
    except Exception as e:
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

    await until(rp.warmup_s)
    obs.start = await asyncio.to_thread(_snapshot, ctx, rep, obs)
    offset = rp.warmup_s
    while offset < rp.duration_s:
        await asyncio.to_thread(_sample, ctx, obs)
        offset = min(offset + STATS_EVERY_S, rp.duration_s)
        await until(offset)
    obs.end = await asyncio.to_thread(_snapshot, ctx, rep, obs)


def run_rep(
    ctx: SessionCtx, rp: RepPlan, key: str, rep: dict[str, Any] | None
) -> tuple[RunResult, Observation, dt.datetime]:
    """One repetition: the open loop and its observer, `ctx.checkpoint()` every second
    (a signal or the time box cancels the run and propagates)."""
    obs = Observation()
    wall0 = ctx.clock.now()

    async def main() -> RunResult:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        run = asyncio.create_task(
            DEPS.run_open_loop(
                GATEWAY_INTERNAL,
                rp.requests,
                rp.arrivals,
                duration_s=rp.duration_s,
                warmup_s=rp.warmup_s,
                max_inflight=rp.max_inflight,
                drain_timeout_s=rp.drain_timeout_s,
                request_timeout_s=rp.request_timeout_s,
                model=ctx.model,
                load_value=rp.rate_req_s,
                api_key=key,
            )
        )
        watch = asyncio.create_task(_observe(ctx, rp, rep, obs, t0))
        try:
            while not run.done():
                await asyncio.wait({run}, timeout=1.0)
                ctx.checkpoint()
            result: RunResult = run.result()
            await watch
            return result
        finally:
            for t in (run, watch):
                if not t.done():
                    t.cancel()
            await asyncio.gather(run, watch, return_exceptions=True)

    return asyncio.run(main()), obs, wall0


def _rounded(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


def judge_rep(
    ctx: SessionCtx, rp: RepPlan, result: RunResult, obs: Observation, gpus: int
) -> tuple[RunSummary, dict[str, Any], dict[str, Hist]]:
    """The repetition's numbers, its invalid reasons (§5) and its RTT deltas by replica."""
    summary = summarize_run(result.records, window_s=rp.duration_s - rp.warmup_s, gpus=gpus)
    measured = [r for r in result.records if not r.warmup]
    lags = [r.queue_delay_s * 1000 for r in measured if r.queue_delay_s is not None]
    lag_p99 = percentile(lags, 99) if lags else 0.0
    invalid: list[str] = []
    if result.client_saturated_count > 0:
        invalid.append(f"client_saturated_count {result.client_saturated_count} > 0")
    if lag_p99 > SEND_LAG_P99_MS:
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
        if role is not None and at_limit:
            invalid.append(f"the {role} container sat at its CPU limit ({name})")
    notes = list(obs.errors)
    if not obs.samples:
        notes.append("no docker stats sample: the CPU rule could not be applied")

    def page(which: str, snap: dict[str, Any]) -> str:
        return str(snap.get(which) or "")

    model = {"model": ctx.model}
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
    failed = Counter(
        f"{r.status.value} {r.http_status}"
        for r in measured
        if r.status.value in ("error", "timeout")
    )
    doc = {
        "rep": rp.rep,
        "seed": rp.seed,
        "counts": summary.counts,
        "error_rate": summary.error_rate,
        "failed_by_status": dict(sorted(failed.items())),
        "ttft_p95_ms": _rounded(summary.ttft_ms.p95),
        "tpot_p95_ms": _rounded(summary.tpot_ms.p95),
        "output_tok_s": _rounded(summary.throughput.output_tok_s),
        "client_saturated_count": result.client_saturated_count,
        "unsent": result.meta.get("unsent"),
        "send_lag_p99_ms": round(lag_p99, 3),
        "cpu": cpu,
        "rtt": {k: h.summary_ms() for k, h in sorted(rtt.items())},
        "gateway_overhead": {k: h.summary_ms() for k, h in sorted(overhead.items())},
        "engine": engine,
        "invalid": invalid,
        "notes": notes,
    }
    if obs.mem_available_kb:
        doc["box_mem_available_min_kb"] = min(obs.mem_available_kb)
    return summary, doc, rtt


def _estimate(values: Sequence[float | None]) -> dict[str, Any] | None:
    vals = [v for v in values if v is not None]
    if not vals or len(vals) != len(values) or any(v <= 0 for v in vals):
        return None
    e = log_mean_ci(vals)
    return {"mean": round(e.mean, 3), "lo": _rounded(e.lo), "hi": _rounded(e.hi), "n": e.n}


def likely_causes(attempt: dict[str, Any], lab: LabFigures | None) -> list[str]:
    """A miss's likely cause, from what the attempt recorded (§4 C10: "reported with its
    likely cause")."""
    causes: list[str] = []
    misses = attempt.get("misses") or []
    reps = attempt.get("reps") or []
    pre = [(r.get("gateway_overhead") or {}).get("pre_dispatch", {}).get("p99_ms") for r in reps]
    pre_high = [p for p in pre if p is not None and p > RTT_MARGIN_MS]
    if any(m.startswith("error rate") for m in misses):
        statuses: Counter[str] = Counter()
        for r in reps:
            statuses.update(r.get("failed_by_status") or {})
        causes.append(f"failed requests by status: {dict(statuses)}")
    if any(m.startswith("TTFT") for m in misses):
        engine_p95 = [(r.get("engine") or {}).get("ttft", {}).get("p95_ms") for r in reps]
        known = [e for e in engine_p95 if e is not None]
        if pre_high:
            causes.append(f"the gateway's pre-dispatch overhead p99 reached {max(pre_high)} ms")
        if lab is not None and known and max(known) > lab.ttft_p95_ms.hi:
            causes.append(
                f"the engine's own TTFT p95 ({max(known)} ms) is above the Lab's high: "
                "the engine, not the network"
            )
        elif known:
            causes.append("the engine's own TTFT is within the Lab's: the network or the gateway")
    if any(m.startswith("TPOT") for m in misses):
        causes.append("decode is slower than the Lab's: the engine or the served config")
    if any(m.startswith("output") for m in misses):
        causes.append("fewer output tokens per second: slower decode or failed requests")
    if misses:
        causes.extend(CONFIG_DIFFERENCES)
    return causes


def judge_attempt(
    attempt: dict[str, Any], summaries: list[RunSummary], rtt_p95_ms: float, lab: LabFigures | None
) -> None:
    """§9 Q3 on the attempt's combined figures; fills `estimates`, `misses`, `verdict`."""
    est = {
        "ttft_p95_ms": _estimate([s.ttft_ms.p95 for s in summaries]),
        "tpot_p95_ms": _estimate([s.tpot_ms.p95 for s in summaries]),
        "output_tok_s": _estimate([s.throughput.output_tok_s for s in summaries]),
    }
    attempted = sum(s.counts["ok"] + s.counts["error"] + s.counts["timeout"] for s in summaries)
    failed = sum(s.counts["error"] + s.counts["timeout"] for s in summaries)
    error_rate = failed / attempted if attempted else 1.0
    misses: list[str] = []
    if error_rate > MAX_ERROR_RATE:
        misses.append(f"error rate {error_rate:.4f} > {MAX_ERROR_RATE}")
    if lab is not None:
        ttft_bound = lab.ttft_p95_ms.hi + rtt_p95_ms + RTT_MARGIN_MS
        rules = (
            ("TTFT p95", est["ttft_p95_ms"], ttft_bound, "<="),
            ("TPOT p95", est["tpot_p95_ms"], lab.tpot_p95_ms.hi, "<="),
            ("output tok/s", est["output_tok_s"], lab.output_tok_s.lo, ">="),
        )
        attempt["bounds"] = {
            "ttft_p95_ms_max": round(ttft_bound, 3),
            "tpot_p95_ms_max": lab.tpot_p95_ms.hi,
            "output_tok_s_min": lab.output_tok_s.lo,
            "error_rate_max": MAX_ERROR_RATE,
        }
        for label, e, bound, op in rules:
            if e is None:
                misses.append(f"{label}: no value")
            elif (op == "<=" and e["mean"] > bound) or (op == ">=" and e["mean"] < bound):
                misses.append(f"{label} {e['mean']} {'>' if op == '<=' else '<'} {bound:.3f}")
    attempt.update(estimates=est, error_rate=round(error_rate, 6), rtt_p95_ms=rtt_p95_ms)
    attempt["misses"] = misses
    if any(r["invalid"] for r in attempt["reps"]):
        attempt["verdict"] = "invalid"
    else:
        attempt["verdict"] = "miss" if misses else "pass"
    if attempt["verdict"] == "miss":
        attempt["likely_causes"] = likely_causes(attempt, lab)


def run_attempt(
    ctx: SessionCtx,
    plans: list[RepPlan],
    lab: LabFigures | None,
    gpus: int,
    key: str,
    reason: str,
) -> dict[str, Any]:
    attempt: dict[str, Any] = {"reason": reason, "reps": []}
    summaries: list[RunSummary] = []
    rtts: list[Hist] = []
    for rp in plans:
        ctx.checkpoint()
        rep = ctx.ready_replica()
        say(f"   c10: rep {rp.rep}, {len(rp.arrivals)} requests at {rp.rate_req_s:g} req/s")
        result, obs, wall0 = run_rep(ctx, rp, key, rep)
        summary, doc, rtt = judge_rep(ctx, rp, result, obs, gpus)
        start = wall0 + dt.timedelta(seconds=rp.warmup_s)
        end = wall0 + dt.timedelta(seconds=rp.duration_s)
        doc["window"] = [start.isoformat(), end.isoformat()]
        ctx.shared.setdefault("c10_windows", []).append((start, end))
        ctx.shared.setdefault("c10_rtt", []).append({"start": start, "end": end, "replicas": rtt})
        attempt["reps"].append(doc)
        summaries.append(summary)
        rtts.extend(rtt.values())
    p95 = merged(rtts).quantile(0.95)
    if p95 is None:
        attempt.setdefault("notes", []).append("no RTT samples: the pass rule adds 0 ms of RTT")
    judge_attempt(attempt, summaries, round((p95 or 0.0) * 1000, 3), lab)
    return attempt


def _gpus(ctx: SessionCtx, phase: str) -> int:
    with contextlib.suppress(Exception):
        n = ctx.ready_pod().gpu_count
        if n:
            return int(n)
    return LAB[phase].gpus if phase in LAB else 1


def c10(ctx: SessionCtx, res: ItemResult) -> None:
    """C10: the load test against the Lab (§5). Calls `ctx.require_budget("c10 re-run",
    <planned s>)` before a re-run. Puts 20 sampled prompt substrings in
    `ctx.shared["c10_substrings"]` (C12), the measured windows in `ctx.shared["c10_windows"]`
    (C8, C9) and their RTT deltas in `ctx.shared["c10_rtt"]` (C8). In the rehearsal
    (`ctx.rehearsal`) a low rate on the mock backend."""
    check(ctx.tenant is not None, "no test tenant")
    assert ctx.tenant is not None
    set_phase = REHEARSAL_SET if ctx.rehearsal else ctx.phase
    lab = None if ctx.rehearsal else lab_figures(ctx.phase, lab_roots(ctx.args))
    rset = load_request_set(Path(ctx.args.requests_dir), set_phase)
    plans = plan_reps(rset, rehearsal=ctx.rehearsal)
    first = plans[0]
    measured = [
        q for q, a in zip(first.requests, first.arrivals, strict=True) if a >= first.warmup_s
    ]
    substrings = sample_substrings(measured or first.requests)
    ctx.shared["c10_substrings"] = substrings
    ctx.shared["c10_windows"] = []
    ctx.shared["c10_rtt"] = []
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
    )
    attempts: list[dict[str, Any]] = []
    res.numbers["attempts"] = attempts
    invalid_left, miss_left, reason = INVALID_RERUNS, MISS_RERUNS, "first"
    planned = sum(p.planned_s for p in plans) + 30 * len(plans)
    while True:
        if attempts:
            ctx.require_budget("c10 re-run", planned)
        attempt = run_attempt(ctx, plans, lab, gpus, ctx.tenant.key, reason)
        attempts.append(attempt)
        if attempt["verdict"] == "invalid" and invalid_left:
            invalid_left -= 1
            reason = "re-run after an invalid attempt"
            continue
        if attempt["verdict"] == "miss" and miss_left:
            miss_left -= 1
            reason = "re-run after a miss"
            continue
        break
    if ctx.rehearsal:
        res.numbers["rehearsal"] = rehearsal_numbers(attempts)
    valid = [a for a in attempts if a["verdict"] != "invalid"]
    if not valid:
        res.numbers["verdict"] = "not measured"
        reasons = sorted({i for a in attempts for r in a["reps"] for i in r["invalid"]})
        raise AcceptanceError(f"not measured: every attempt was invalid ({'; '.join(reasons)})")
    final = valid[-1]
    res.numbers["verdict"] = final["verdict"]
    if ctx.rehearsal:
        res.notes.append("rehearsal: the mock backend is not compared with the Lab")
    check(
        final["verdict"] == "pass",
        f"missed: {'; '.join(final['misses'])};"
        f" likely: {'; '.join(final.get('likely_causes', []))}",
    )


def rehearsal_numbers(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """§3 step 1: the `acceptance` container's peak memory and the box's free memory."""
    peak = 0
    free: list[int] = []
    for a in attempts:
        for r in a["reps"]:
            for name, c in r["cpu"].items():
                if role_of(name) == "acceptance" and c.get("peak_mem_bytes"):
                    peak = max(peak, int(c["peak_mem_bytes"]))
            if "box_mem_available_min_kb" in r:
                free.append(int(r["box_mem_available_min_kb"]))
    out: dict[str, Any] = {
        "acceptance_peak_mem_bytes": peak or None,
        "box_mem_available_min_kb": min(free) if free else None,
    }
    with contextlib.suppress(ImportError, AttributeError):
        import resource

        out["driver_maxrss_kb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return out


# ---------------------------------------------------------------------------- C8


def c8(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C8: gateway-to-pod RTT per replica over C10's measured windows (from
    `ctx.shared["c10_rtt"]`), the replica's RTT before C10 (C1's window included), plus 20
    TCP connects from the poolmgr container. Waits for `lead.done`."""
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
    check(windows, "C10 recorded no measured window")
    check(any(merged(v).count > 0 for v in per.values()), "no RTT samples in C10's windows")
    mine = res.numbers["c10"].get(pod.pod_id or "") or next(iter(res.numbers["c10"].values()))
    if mine.get("p50_ms") is not None and res.numbers["tcp_connect"]["p50_ms"] is not None:
        res.numbers["tcp_minus_rtt_p50_ms"] = round(
            res.numbers["tcp_connect"]["p50_ms"] - mine["p50_ms"], 3
        )
    res.notes.append("recorded, not gated (§4 C8); never folded into the gateway's overhead")


# ---------------------------------------------------------------------------- C11


def c11(ctx: SessionCtx, res: ItemResult) -> None:
    """C11: gateway p50 added overhead against the real pod: `overhead_probe.py` in the
    poolmgr container, 400 pairs, key and token on stdin."""
    rep = ctx.ready_replica()
    check(rep is not None, f"{ctx.model} has no ready replica")
    check(ctx.tenant is not None, "no test tenant")
    assert rep is not None and ctx.tenant is not None
    before: dict[str, Hist] = {}
    with contextlib.suppress(Exception):
        before = parse_histograms(
            DEPS.metrics(ctx.args.gateway_metrics), OVERHEAD_METRIC, by="phase"
        )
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
        },
        timeout=1200,
    )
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
            "p99: the gateway's own overhead histogram over the probe (pre_dispatch, settle);"
            " the probe reports p50 and p90 of each path"
        )
    except Exception as e:
        res.notes.append(f"gateway metrics: {type(e).__name__}")
    p50 = result.get("overhead_p50_ms")
    check(isinstance(p50, int | float), "the probe reported no overhead_p50_ms")
    assert isinstance(p50, int | float)
    check(float(p50) < C11_P50_MS, f"p50 overhead {float(p50):.3f} ms >= {C11_P50_MS:.0f} ms")


# ---------------------------------------------------------------------------- C19


class RequestLoop:
    """C19's light request loop: one short canaried request every `every_s`, sent from the
    clock's `sleep` while the MANUAL steps wait. Records per step what was sent and each
    failure with its cause (status and error code, never text)."""

    def __init__(self, ctx: SessionCtx, every_s: float = C19_LOOP_EVERY_S) -> None:
        self.ctx = ctx
        self.every_s = every_s
        self.step = 0
        self.last = -math.inf
        self.sent: Counter[int] = Counter()
        self.ok: Counter[int] = Counter()
        self.failures: list[dict[str, Any]] = []

    def tick(self) -> None:
        if self.ctx.clock.monotonic() - self.last >= self.every_s:
            self.send()

    def send(self) -> None:
        ctx = self.ctx
        self.last = ctx.clock.monotonic()
        self.sent[self.step] += 1
        at = ctx.clock.now().isoformat()
        prompt = f"{ctx.canary()} Reply with ok."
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
            self.failures.append(
                {"step": self.step, "at": at, "status": None, "cause": type(e).__name__}
            )
            return
        if r.status_code == 200:
            self.ok[self.step] += 1
            return
        code = None
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            code = (r.json().get("error") or {}).get("code")
        if r.status_code == 503 and code == "model_unavailable":
            cause = "manager restart gap (503 model_unavailable)"
        else:
            cause = f"HTTP {r.status_code} {code}"
        self.failures.append({"step": self.step, "at": at, "status": r.status_code, "cause": cause})

    def summary(self) -> dict[str, Any]:
        steps = sorted(set(self.sent) | {f["step"] for f in self.failures})
        return {
            str(s): {
                "sent": self.sent[s],
                "ok": self.ok[s],
                "failed": sum(1 for f in self.failures if f["step"] == s),
                "causes": dict(Counter(f["cause"] for f in self.failures if f["step"] == s)),
            }
            for s in steps
        }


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
        self.inner.sleep(seconds)
        self.tick()


def wait_adopted(ctx: SessionCtx, pod_id: str | None) -> float | None:
    """Seconds until the model's ready replica is `pod_id` again (the recreated manager
    adopted and re-keyed it), or None after `ADOPT_WAIT_S`."""
    t0 = ctx.clock.monotonic()
    while True:
        rep = ctx.ready_replica()
        if rep is not None and rep.get("id") == pod_id:
            return round(ctx.clock.monotonic() - t0, 1)
        if ctx.clock.monotonic() - t0 >= ADOPT_WAIT_S:
            return None
        ctx.sleep(2.0)


def trust_failures(ctx: SessionCtx, since: dt.datetime) -> dict[str, Any]:
    """B20's trust markers in the gateway's and the (current) manager's logs since
    `since`: counts per marker, never a line."""
    out: dict[str, Any] = {}
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    project = ctx.poolmgr.project
    for service in ("gateway", "poolmgr"):
        try:
            ids, _ = DEPS.docker(
                ctx, "ps", "-q",
                "--filter", f"label=com.docker.compose.project={project}",
                "--filter", f"label=com.docker.compose.service={service}",
            )  # fmt: skip
            cids = ids.split()
            check(len(cids) == 1, f"{len(cids)} {service} containers")
            stdout, stderr = DEPS.docker(ctx, "logs", "--since", stamp, cids[0], timeout=120)
            text = stdout + "\n" + stderr
            out[service] = {m: text.count(m) for m in TRUST_MARKERS}
        except Exception as e:
            out[service] = {"error": f"{type(e).__name__}: {e}"[:200]}
    return out


def _prompt(ctx: SessionCtx, n: int, name: str, what: str) -> str:
    mode = SERVING_MODE.get(ctx.phase, "m4-<phase>")
    release = getattr(ctx.args, "release", None) or "<release sha>"
    return (
        f"docs/runbook-pod-ca.md step {n} ({name}): {what}; then `loom-deploy apply --release"
        f" {release} --serving {mode}` and check the step's gate. Answer"
        ' {"done": true, "apply_exit": <exit code>, "gate": true|false,'
        ' "poolmgr_started_at": "<the time apply printed>"}'
    )


def c19(ctx: SessionCtx, res: ItemResult) -> None:
    """C19: one pod CA rollover (MANUAL runbook steps 1-3 via `ctx.manual`) with a light
    canaried request loop (`ctx.canary()`)."""
    check(ctx.http is not None, "no public client")
    pod = ctx.ready_pod()
    rows_before = {r.id for r in ctx.rows(ctx.model)}
    since = ctx.clock.now()
    res.numbers["pod_id"] = pod.pod_id
    # Read before step 1; a failure here is recorded and the rollover still runs (the
    # switch check then rests on the signer alone).
    try:
        baseline = pod_cert(ctx, pod)
    except Exception as e:
        baseline = {"error": f"{type(e).__name__}: {e}"[:200]}
    res.numbers["baseline_cert"] = baseline
    steps: list[dict[str, Any]] = []
    res.numbers["steps"] = steps
    loop = RequestLoop(ctx)
    inner = ctx.clock
    ctx.clock = _LoopClock(inner, loop.tick)
    problems: list[str] = []
    not_run: str | None = None
    try:
        loop.send()  # step 0: before the rollover
        for n, name, what in C19_STEPS:
            loop.step = n
            entry: dict[str, Any] = {
                "step": n,
                "name": name,
                "started_at": ctx.clock.now().isoformat(),
            }
            steps.append(entry)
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
            entry["adopted_after_s"] = adopted = wait_adopted(ctx, pod.pod_id)
            new_rows = [r.pod_id or r.id for r in ctx.rows(ctx.model) if r.id not in rows_before]
            entry["new_rows"] = len(new_rows)
            try:
                entry["cert"] = pod_cert(ctx, pod)
            except Exception as e:
                entry["cert"] = {"error": f"{type(e).__name__}: {e}"[:200]}
            if answer.get("done") is not True or answer.get("apply_exit") not in (0, None):
                problems.append(
                    f"step {n} ({name}): not done (apply exit {answer.get('apply_exit')})"
                )
                break
            if answer.get("gate") is False:
                problems.append(f"step {n} ({name}): the operator's gate failed")
            if adopted is None:
                problems.append(
                    f"step {n}: the pod was not ready again within {ADOPT_WAIT_S:.0f} s"
                )
            if new_rows:
                problems.append(f"step {n}: new serving_pods rows {new_rows} (no adoption)")
        loop.step = 4  # after step 3
        loop.send()
    finally:
        ctx.clock = inner
    res.numbers["requests"] = loop.summary()
    res.numbers["failures"] = loop.failures[:100]
    res.numbers["trust_failures"] = trust = trust_failures(ctx, since)
    res.notes.append(
        "requests: per step (0 before step 1, 4 after step 3); failures in the manager-restart"
        " gaps are recorded with step and cause, as B20"
    )
    if not_run is not None:
        raise NotRun(not_run)
    for service, counts in trust.items():
        if "error" in counts:
            problems.append(f"{service} logs not scanned: {counts['error']}")
        elif any(counts.values()):
            problems.append(f"trust failures in the {service} log: {counts}")
    by_step = {s["step"]: s for s in steps}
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
    dropped = (by_step.get(3) or {}).get("cert") or {}
    if "trusted" in dropped and len(dropped["trusted"]) != 1:
        problems.append(f"after the drop the manager trusts {len(dropped['trusted'])} CAs, not 1")
    check(not problems, "; ".join(problems))
