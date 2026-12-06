"""Fakes for C10's tests (docs/phase1-m4-spec.md §4 C10, §5, §9 Q10): a prepared request set
in the `loom-m4-requests/1` format, a fake open-loop generator for the gateway path
(records built from a profile, no network, no clock), a fake closed loop for the gateway
preflight, fakes of the direct path's piped script (`m4_c10_direct`: a repetition, the
preflight, the stop), a fake gateway metrics page (RTT, overhead, new upstream
connections, the client certificate's expiry), the gateway's log and `docker stats`.

Not a test module (no `test_` prefix); `test_devstack_m4_load_c10*.py` use it.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from devstack_m4_driver_kit import T0, Kit, make_ctx

from loom_bench.client.openai_stream import PreparedRequest
from loom_bench.loadgen.arrivals import poisson
from loom_bench.loadgen.base import RunResult
from loom_bench.metrics.summary import summarize_run
from loom_bench.records import LoadMode, RequestRecord, RequestStatus
from loom_devstack import deploy
from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import MODEL_OF, M4Start, SessionCtx, Tenant

REPO = Path(__file__).resolve().parents[3]
KEY = "loom_sk_c10tenantsecret"
TOKEN = "podtoken-c10secret"
RATE_8B = 2.213363839400643  # reports/8b-config-sweep-v1/leaderboard.csv, bf16 on chat-sharegpt
WORDS = (
    "amber basil cobalt delta ember fjord garnet harbor indigo juniper kestrel lagoon "
    "meadow nickel orchid pepper quartz raven saffron tundra umber violet willow xenon"
).split()
# A profile: TTFT and TPOT (s), output tokens, send lag (s), saturated count, failed
# requests (the first `fail` get a 502), the connection counts the client reports and the
# cached prompt share (the gateway always reports cached tokens; None: no usage details).
PROFILE = {
    "ttft": 0.30, "tpot": 0.030, "tokens": 400, "lag": 0.0, "saturated": 0, "fail": 0,
    "new_in_window": 2, "loop_lag_p99": 2.0, "cached": 0.0,
}  # fmt: skip
DIRECT = {**PROFILE, "ttft": 0.295, "rtt_ms": [20.0, 21.0, 22.0, 24.0], "cpu": [30.0] * 3}


def prompt(rep: int, i: int) -> str:
    rng = np.random.default_rng(1000 * rep + i)
    words = " ".join(WORDS[int(j)] for j in rng.integers(0, len(WORDS), 40))
    return f"Question {rep}-{i}: {words}"


def write_set(
    d: Path, phase: str = "8b", *, rate: float = RATE_8B, reps: int = 3, duration: float = 10.0
) -> None:
    """A `loom-m4-requests/1` set: `duration` s windows, 2 s warmup, Poisson arrivals."""
    d.mkdir(parents=True, exist_ok=True)
    lines, meta = [], []
    for rep in range(reps):
        arrivals = poisson(rate, duration, np.random.default_rng(rep))
        for i, a in enumerate(arrivals):
            row = {
                "rep": rep,
                "i": i,
                "request_id": f"r{rep}-{i}",
                "arrival_s": float(a),
                "warmup": bool(a < 2.0),
                "endpoint": "chat",
                "path": "/v1/chat/completions",
                "expected_prompt_tokens": 50,
                "max_tokens": 400,
                "meta": {},
                "body": {
                    "model": MODEL_OF["8b"],
                    "messages": [{"role": "user", "content": prompt(rep, i)}],
                    "max_tokens": 400,
                    "ignore_eos": True,
                },
            }
            lines.append(json.dumps(row, sort_keys=True))
        meta.append({"rep": rep, "seed": 100 + rep, "requests": len(arrivals)})
    data = ("\n".join(lines) + "\n").encode()
    name = f"chat-sharegpt-{phase}.jsonl"
    (d / name).write_bytes(data)
    info = {
        "file": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "workload": "chat-sharegpt",
        "rate_req_s": rate,
        "duration_s": duration,
        "warmup_s": 2.0,
        "drain_timeout_s": 2.0,
        "request_timeout_s": 30.0,
        "max_inflight": 64,
        "repetitions": reps,
        "reps": meta,
    }
    doc = json.dumps({"format": "loom-m4-requests/1", "sets": {phase: info}}).encode()
    (d / "sets.json").write_bytes(doc)
    manifest = {name: info["sha256"], "sets.json": hashlib.sha256(doc).hexdigest()}
    (d / "manifest.json").write_text(json.dumps(manifest))


def records(
    requests: Sequence[Any], arrivals: Sequence[float], warmup_s: float, p: dict[str, Any]
) -> list[RequestRecord]:
    out = []
    for i, (req, a) in enumerate(zip(requests, arrivals, strict=False)):
        sent = float(a) + p["lag"]
        rid = req.request_id if isinstance(req, PreparedRequest) else req["request_id"]
        rec = RequestRecord(
            request_id=rid,
            status=RequestStatus.OK,
            sent_at_s=sent,
            scheduled_at_s=float(a),
            warmup=bool(a < warmup_s),
            http_status=200,
        )
        if i < p["fail"]:
            rec.status = RequestStatus.ERROR
            rec.http_status = 502
        else:
            rec.first_token_at_s = sent + p["ttft"]
            rec.finished_at_s = rec.first_token_at_s + p["tpot"] * (p["tokens"] - 1)
            rec.completion_tokens = p["tokens"]
            rec.prompt_tokens = 50
            if p["cached"] is not None:
                rec.cached_prompt_tokens = round(50 * p["cached"])
        out.append(rec)
    return out


class FakeLoad:
    """The gateway path's open loop: each call takes the next profile (the last one
    repeats) and returns a record per scheduled request, as `run_open_loop` would."""

    def __init__(self, *profiles: dict[str, Any]) -> None:
        self.profiles = list(profiles) or [{}]
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        base_url: str,
        requests: Sequence[PreparedRequest],
        arrivals: Sequence[float],
        **kw: Any,
    ) -> RunResult:
        p = {**PROFILE, **self.profiles[min(len(self.calls), len(self.profiles) - 1)]}
        self.calls.append(
            {
                "base_url": base_url,
                "n": len(arrivals),
                "arrivals": [float(a) for a in arrivals],
                "request_ids": [r.request_id for r in requests[: len(arrivals)]],
                **kw,
            }
        )
        return RunResult(
            records=records(requests, arrivals, kw["warmup_s"], p),
            mode=LoadMode.OPEN_LOOP,
            load_value=kw.get("load_value") or 0.0,
            t_measure_start_s=kw["warmup_s"],
            t_measure_end_s=kw["duration_s"],
            client_saturated_count=p["saturated"],
            meta={
                "unsent": 0,
                "connections": {
                    "new_total": p["new_in_window"] + 3,
                    "new_in_window": p["new_in_window"],
                },
                "peak_inflight_window": 4,
                "loop_lag_ms": {"n": 100, "p50": 0.5, "p99": p["loop_lag_p99"], "max": 5.0},
            },
        )


class FakeClosedLoop:
    """The gateway preflight's closed loop: `n` records, all at `status` (or, per call,
    the next of `statuses`, the last repeating), `client_new` connections."""

    def __init__(self, client_new: int = 1, status: int = 200) -> None:
        self.client_new = client_new
        self.status = status
        self.statuses: list[list[int]] = []
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, base_url: str, requests: Sequence[PreparedRequest], **kw: Any
    ) -> RunResult:
        self.calls.append({"base_url": base_url, "requests": list(requests), **kw})
        n = kw["num_requests"]
        codes = (
            self.statuses[min(len(self.calls), len(self.statuses)) - 1]
            if self.statuses
            else [self.status] * n
        )
        recs = []
        for i, req in enumerate(requests[:n]):
            rec = RequestRecord(
                request_id=req.request_id,
                status=RequestStatus.OK if codes[i] == 200 else RequestStatus.ERROR,
                sent_at_s=float(i),
                http_status=codes[i],
            )
            recs.append(rec)
        return RunResult(
            records=recs,
            mode=LoadMode.CLOSED_LOOP,
            load_value=1.0,
            t_measure_start_s=0.0,
            t_measure_end_s=3.0,
            meta={"connections": {"new_total": self.client_new}},
        )


def gateway_page(n: int, connects: float, cert_expiry: float | None) -> str:
    """The gateway's metrics after `n` scrapes: 10 RTT samples per scrape, half under
    10 ms and half in (10, 25] ms, so a window's RTT p95 is 23.5 ms; `connects` new
    upstream TCP connections so far; the client certificate's expiry."""
    model = MODEL_OF["8b"]
    rtt = "loom_gateway_upstream_rtt_seconds"
    lab = f'model="{model}",replica="pod1"'
    lines = [
        f'{rtt}_bucket{{{lab},le="0.005"}} 0',
        f'{rtt}_bucket{{{lab},le="0.01"}} {5 * n}',
        f'{rtt}_bucket{{{lab},le="0.025"}} {10 * n}',
        f'{rtt}_bucket{{{lab},le="+Inf"}} {10 * n}',
        f"{rtt}_count{{{lab}}} {10 * n}",
        f"{rtt}_sum{{{lab}}} {0.15 * n}",
    ]
    ov = "loom_gateway_overhead_seconds"
    for phase in ("pre_dispatch", "settle"):
        lines += [
            f'{ov}_bucket{{phase="{phase}",le="0.002"}} {4 * n}',
            f'{ov}_bucket{{phase="{phase}",le="0.005"}} {5 * n}',
            f'{ov}_bucket{{phase="{phase}",le="+Inf"}} {5 * n}',
            f'{ov}_count{{phase="{phase}"}} {5 * n}',
            f'{ov}_sum{{phase="{phase}"}} {0.01 * n}',
        ]
    cn = "loom_gateway_upstream_connect_seconds"
    for phase in ("tcp", "tls"):
        lab_c = f'model="{model}",replica="pod1",phase="{phase}"'
        lines += [
            f'{cn}_bucket{{{lab_c},le="0.05"}} {connects}',
            f'{cn}_bucket{{{lab_c},le="+Inf"}} {connects}',
            f"{cn}_count{{{lab_c}}} {connects}",
            f"{cn}_sum{{{lab_c}}} {0.03 * connects}",
        ]
    ph = "loom_gateway_upstream_phase_seconds"
    lab_p = f'model="{model}",stream="true",phase="headers"'
    lines += [f"{ph}_count{{{lab_p}}} {10 * n}", f"{ph}_sum{{{lab_p}}} {0.05 * n}"]
    if cert_expiry is not None:
        lines.append(f"loom_gateway_client_cert_expiry_seconds {cert_expiry}")
    return "\n".join(lines) + "\n"


def stats_lines(gateway_cpu: str = "20.0%", acceptance_cpu: str = "30.0%") -> str:
    # The driver's container by the name `loom-deploy acceptance --driver m4` gives it, so a
    # rename on either side breaks these tests (the box's project is "loom", as the kit's).
    rows = [
        {"Name": "loom-gateway-1", "CPUPerc": gateway_cpu, "MemUsage": "120MiB / 3.8GiB"},
        {"Name": deploy.m4_container(), "CPUPerc": acceptance_cpu,
         "MemUsage": "300MiB / 3.8GiB"},
        {"Name": "loom-poolmgr-1", "CPUPerc": "99%", "MemUsage": "200MiB / 3.8GiB"},
        {"Name": "other-web-1", "CPUPerc": "99%", "MemUsage": "1GiB / 3.8GiB"},
    ]  # fmt: skip
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def direct_output(data: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """What `m4_c10_direct run_rep` prints, from a profile (no network)."""
    reqs = data["requests"]
    recs = records(reqs, data["arrivals"], data["warmup_s"], p)
    summary = summarize_run(
        recs, window_s=data["duration_s"] - data["warmup_s"], gpus=int(data["gpus"])
    )
    measured = [r for r in recs if not r.warmup]
    # One CPU slice every 5 s over the measured window (the profile's values repeated).
    n = max(len(p["cpu"]), int((data["duration_s"] - data["warmup_s"]) // 5.0) + 1)
    cpu = (list(p["cpu"]) * n)[:n] if p["cpu"] and "cpu_t" not in p else list(p["cpu"])
    failed: dict[str, int] = {}
    for r in measured:
        if r.status.value in ("error", "timeout"):
            k = f"{r.status.value} {r.http_status}"
            failed[k] = failed.get(k, 0) + 1
    return {
        "summary": summary.model_dump(mode="json"),
        "client_saturated_count": p["saturated"],
        "unsent": 0,
        "send_lag_p99_ms": p["lag"] * 1000,
        "failed_by_status": failed,
        "connections": {"new_total": p["new_in_window"] + 3, "new_in_window": p["new_in_window"]},
        "requests_in_window": len(measured),
        "peak_inflight_window": 4,
        "loop_lag_ms": {"n": 100, "p50": 0.5, "p99": p["loop_lag_p99"], "max": 5.0},
        "cpu_pct": cpu,
        "cpu_t": p.get("cpu_t", [data["warmup_s"] + 5.0 * i for i in range(len(cpu))]),
        "cached_prompt_fraction": summary.cached_prompt_fraction,
        "rtt_per_request_ms": p["rtt_ms"],
        "rtt_per_connection_ms": p["rtt_ms"][:2],
        "headers_ms": [280.0, 290.0],
        "first_byte_ms": [281.0, 291.0],
        "errors": [],
        "t0_unix": data["start_at_unix"],
        "start_late_s": 0.0,
    }


def _data(stdin: str) -> dict[str, Any]:
    """`M4_DATA` from a piped program (`with_data`)."""
    line = next(ln for ln in stdin.splitlines() if ln.startswith("M4_DATA = "))
    doc: dict[str, Any] = json.loads(json.loads(line.split("loads(", 1)[1].rsplit(")", 1)[0]))
    return doc


PREFLIGHT_OK = {
    "statuses": [200, 200, 200], "ok": 3, "new_connections": 1, "min_rtt_read": 3,
    "first_byte_read": 3, "requests": 3, "cache_salt": "accepted", "bench_drains": True,
    "bench_keepalive": True, "cached_read": 3,
}  # fmt: skip


class Box:
    """The fakes C10 talks to besides `ctx`: the gateway's metrics page and log, docker
    stats, the engine's metrics and the direct path's script through the poolmgr
    container, the box's memory, the gateway preflight's closed loop."""

    def __init__(self, ctx: SessionCtx, k: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scrapes = 0
        self.metrics_fail = False
        self.metrics_fail_from: int | None = None  # fail every scrape from this one on
        # New upstream connections: the preflight's (between its 2 scrapes), then per scrape.
        self.preflight_new = 1
        self.connect_step = 2
        self.connects = 0.0
        self.cert_expiry: list[float] | None = None  # per scrape; the last repeats
        self.stats: list[str] = []  # outputs in turn; the last repeats
        self.docker_calls: list[list[str]] = []
        self.direct_profiles: list[dict[str, Any]] = [{}]
        self.direct_calls: list[dict[str, Any]] = []
        self.direct_hook: Callable[[dict[str, Any]], None] | None = None
        self.preflight: dict[str, Any] = dict(PREFLIGHT_OK)
        self.preflight_calls: list[dict[str, Any]] = []
        self.stops: list[str] = []
        self.released = threading.Event()
        self.log_lines: list[str] | None = []
        self.closed = FakeClosedLoop()
        inner = k.runner

        def metrics(url: str) -> str:
            assert url == "http://gateway:9100/metrics"
            self.scrapes += 1
            if self.metrics_fail or (
                self.metrics_fail_from is not None and self.scrapes >= self.metrics_fail_from
            ):
                raise OSError("down")
            if self.scrapes == 2:
                self.connects += self.preflight_new
            elif self.scrapes > 2:
                self.connects += self.connect_step
            exp = None
            if self.cert_expiry:
                exp = self.cert_expiry[min(self.scrapes, len(self.cert_expiry)) - 1]
            return gateway_page(self.scrapes, self.connects, exp)

        def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
            argv = list(argv)
            if argv[:2] == ["docker", "stats"]:
                self.docker_calls.append(argv)
                if not self.stats:
                    return 0, stats_lines(), ""
                return 0, self.stats[min(len(self.docker_calls), len(self.stats)) - 1], ""
            if argv[:2] == ["docker", "logs"]:
                if self.log_lines is None:
                    return 1, "", "no logs"
                return 0, "\n".join(self.log_lines) + "\n", ""
            return inner(argv, stdin, timeout)

        def direct(args: list[str], stdin: str) -> str:
            data = _data(stdin)
            self.direct_calls.append({"args": args, "data": data})
            if self.direct_hook is not None:
                self.direct_hook(data)
            n = len(self.direct_calls)
            p = {**DIRECT, **self.direct_profiles[min(n, len(self.direct_profiles)) - 1]}
            return json.dumps(direct_output(data, p)) + "\n"

        def preflight(args: list[str], stdin: str) -> str:
            self.preflight_calls.append({"args": args, "data": _data(stdin)})
            return json.dumps(self.preflight) + "\n"

        def stop(args: list[str], stdin: str) -> str:
            self.stops.append(args[1])
            self.released.set()
            return json.dumps({"found": True, "signalled": True, "killed": False}) + "\n"

        async def nosleep(seconds: float) -> None:
            return None

        ctx.poolmgr.runner = runner
        monkeypatch.setattr(load.DEPS, "metrics", metrics)
        monkeypatch.setattr(load.DEPS, "sleep", nosleep)
        monkeypatch.setattr(load.DEPS, "meminfo", lambda: {"MemAvailable": 1_500_000})
        monkeypatch.setattr(load.DEPS, "run_closed_loop", self.closed)
        k.runner.scripts["c10-direct"] = direct
        k.runner.scripts["c10-direct-preflight"] = preflight
        k.runner.scripts["c10-direct-stop"] = stop
        k.runner.scripts["engine-metrics"] = lambda args, stdin: (
            'vllm:time_to_first_token_seconds_bucket{le="0.5"} 10\n'
            'vllm:time_to_first_token_seconds_bucket{le="+Inf"} 10\n'
            "vllm:time_to_first_token_seconds_count 10\n"
            "vllm:time_to_first_token_seconds_sum 2.5\n"
        )


def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *profiles: dict[str, Any], **kw: Any
) -> tuple[SessionCtx, Kit, FakeLoad, Box]:
    phase = kw.pop("phase", "8b")
    kw.setdefault("lab_root", str(REPO))
    ctx, k = make_ctx(tmp_path, phase=phase, start=M4Start(started_at=T0), **kw)
    write_set(Path(ctx.args.requests_dir), "8b")
    ctx.tenant = Tenant("org-1", KEY)
    ctx.poolmgr.forbidden.add(KEY)
    k.platform.add_row("pod1", ready=True, gpu_count=1, public_ip="198.51.100.7", proxy_port=40001)
    k.platform.pools[ctx.model]["replicas"][0]["token"] = TOKEN
    fake = FakeLoad(*profiles)
    monkeypatch.setattr(load.DEPS, "run_open_loop", fake)
    monkeypatch.delenv(load.LAB_DIR_ENV, raising=False)
    return ctx, k, fake, Box(ctx, k, monkeypatch)


def run_c10(ctx: SessionCtx) -> ItemResult:
    res = ItemResult("c10", "C10")
    try:
        load.c10(ctx, res)
    except AcceptanceError as e:
        res.status = "FAIL"
        res.notes.append(str(e))
    return res
