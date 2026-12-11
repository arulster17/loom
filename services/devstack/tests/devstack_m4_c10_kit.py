"""Fakes for C10's tests (docs/phase1-m4-spec.md §4 C10, §5, §9 Q10, Q14): a prepared request
set in the `loom-m4-requests/1` format, fakes of both paths' client program
(`m4_c10_direct`: a repetition with its per-request rows, the preflight, the stop; the
gateway path's as the driver's local process, the direct path's piped into the poolmgr
container; records built from a profile, no network, no clock), a fake gateway metrics
page (RTT, overhead, new upstream connections, the client certificate's expiry), the
gateway's log (by default a request line per gateway row, so rule c2 can join them) and
`docker stats`.

Not a test module (no `test_` prefix); `test_devstack_m4_load_c10*.py` use it.
"""

from __future__ import annotations

import datetime as dt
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
from loom_bench.metrics.summary import summarize_run
from loom_bench.records import RequestRecord, RequestStatus
from loom_devstack import deploy
from loom_devstack import m4_c10_direct as client
from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import MODEL_OF, M4Start, NotRun, SessionCtx, Tenant

REPO = Path(__file__).resolve().parents[3]
KEY = "loom_sk_c10tenantsecret"
TOKEN = "podtoken-c10secret"
RATE_8B = 2.213363839400643  # reports/8b-config-sweep-v1/leaderboard.csv, bf16 on chat-sharegpt
WORDS = (
    "amber basil cobalt delta ember fjord garnet harbor indigo juniper kestrel lagoon "
    "meadow nickel orchid pepper quartz raven saffron tundra umber violet willow xenon"
).split()
# A profile: TTFT and TPOT (s), output tokens, send lag (s), saturated count, failed
# requests (the first `fail` get a 502), the connection counts the client reports, the
# cached prompt share (the gateway always reports cached tokens; None: no usage details),
# the generator's CPU slices and each request's time outside the pod round trip (rule c2,
# ms: client TTFT minus the pod's first byte).
PROFILE = {
    "ttft": 0.30, "tpot": 0.030, "tokens": 400, "lag": 0.0, "saturated": 0, "fail": 0,
    "new_in_window": 2, "loop_lag_p99": 2.0, "cached": 0.0, "rtt_ms": [], "cpu": [20.0] * 3,
    "oop_ms": 5.0,
}  # fmt: skip
DIRECT = {**PROFILE, "ttft": 0.295, "rtt_ms": [20.0, 21.0, 22.0, 24.0], "cpu": [30.0] * 3,
          "oop_ms": 3.5}  # fmt: skip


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
    """The gateway path's client program (`c10-gateway`, a local process in the driver):
    each call takes the next profile (the last one repeats) and prints what the program
    would, with a row per request whose `x_request_id` is the gateway's; `log_lines` gets
    the gateway's request line for each of them (`upstream_first_byte_ms` = the client's
    TTFT - the profile's `oop_ms`). `hook`, when set, runs with the data first."""

    def __init__(self, *profiles: dict[str, Any]) -> None:
        self.profiles = list(profiles) or [{}]
        self.calls: list[dict[str, Any]] = []
        self.log_lines: list[str] = []
        self.hook: Callable[[dict[str, Any]], None] | None = None

    def __call__(self, args: list[str], data: dict[str, Any]) -> str:
        if self.hook is not None:
            self.hook(data)
        p = {**PROFILE, **self.profiles[min(len(self.calls), len(self.profiles) - 1)]}
        n = len(data["arrivals"])
        self.calls.append(
            {
                "args": args,
                "n": n,
                "arrivals": [float(a) for a in data["arrivals"]],
                "request_ids": [r["request_id"] for r in data["requests"][:n]],
                "load_value": data["rate_req_s"],
                **{k: v for k, v in data.items() if k not in ("arrivals", "requests")},
            }
        )
        out = client_output(data, p, "gateway", len(self.calls))
        self.log_lines += gateway_log_lines(data, out["requests"], p["oop_ms"])
        return json.dumps(out) + "\n"


def gateway_log_lines(data: dict[str, Any], table: dict[str, Any], oop_ms: float) -> list[str]:
    """The gateway's `request` line for each ok row with a first token, as the gateway logs
    it at the settle (no RTT field: (c)'s RTT term stays the bucket's lower edge)."""
    t0 = dt.datetime.fromtimestamp(float(data["start_at_unix"]), dt.UTC)
    f = {k: i for i, k in enumerate(table["fields"])}
    out = []
    for row in table["rows"]:
        if row[f["status"]] != "ok" or row[f["first_token_ms"]] is None:
            continue
        sent, done = row[f["sent_ms"]], row[f["done_ms"]]
        ttft = row[f["first_token_ms"]] - sent
        doc = {
            "ts": (t0 + dt.timedelta(milliseconds=done)).isoformat(timespec="milliseconds"),
            "msg": "request", "model": data["model"], "stream": True, "status": "ok",
            "request_id": row[f["x_request_id"]], "latency_ms": done - sent,
            "ttft_ms": ttft, "upstream_first_byte_ms": round(ttft - oop_ms, 3),
        }  # fmt: skip
        out.append(json.dumps(doc))
    return out


class FakeGatewayPreflight:
    """The gateway path's preflight (`c10-gateway-preflight`): `n` streams, all at
    `status` (or, per call, the next of `statuses`, the last repeating), `client_new`
    connections, the gateway's request ids read (`ids`). `log_lines` gets the gateway's
    request line for each id it printed (all of them unless `logged` says how many)."""

    def __init__(self, client_new: int = 1, status: int = 200) -> None:
        self.client_new = client_new
        self.status = status
        self.ids: int | None = None  # None: one per stream
        self.logged: int | None = None  # None: every printed id is in the gateway's log
        self.statuses: list[list[int]] = []
        self.calls: list[dict[str, Any]] = []
        self.log_lines: list[str] = []

    def __call__(self, args: list[str], data: dict[str, Any]) -> str:
        self.calls.append({"args": args, "requests": list(data["requests"]), "data": data})
        n = len(data["requests"])
        codes = (
            self.statuses[min(len(self.calls), len(self.statuses)) - 1]
            if self.statuses
            else [self.status] * n
        )
        read = n if self.ids is None else self.ids
        ids = [f"gwp-{len(self.calls)}-{i}" for i in range(read)]
        for rid in ids[: len(ids) if self.logged is None else self.logged]:
            doc = {
                # Before every repetition's window (the split and (c)'s RTT never see it).
                "ts": "2026-12-07T11:00:00.000+00:00", "msg": "request",
                "model": data["model"], "stream": True, "status": "ok", "request_id": rid,
                "latency_ms": 100.0, "ttft_ms": 50.0, "upstream_first_byte_ms": 40.0,
            }  # fmt: skip
            self.log_lines.append(json.dumps(doc))
        return json.dumps({
            "statuses": codes, "ok": sum(1 for c in codes if c == 200),
            "new_connections": self.client_new, "requests": n, "first_byte_read": n,
            "min_rtt_read": 0, "cached_read": n, "records_joined": n,
            "request_id_read": read, "request_ids": ids, "path": "gateway",
            "bench_drains": True, "bench_keepalive": True, "bench_records": True,
        }) + "\n"  # fmt: skip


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


def client_rows(
    recs: list[RequestRecord], p: dict[str, Any], path: str, call: int
) -> dict[str, Any]:
    """The program's per-request rows (`m4_c10_direct.REQUEST_FIELDS`) for `recs`: wire
    0.5 ms after the send, the pod's first byte so that TTFT - first byte (from the wire)
    is the profile's `oop_ms` on the direct path; each row's min_rtt the profile's
    `row_min_rtt_ms` (default 30 ms direct, 0.05 ms gateway), or, with the profile's
    `row_without_min_rtt`, no such field (a client from before it)."""
    rows = []
    for i, r in enumerate(recs):
        sent = r.sent_at_s * 1000
        ft = None if r.first_token_at_s is None else r.first_token_at_s * 1000
        wire = sent + 0.5
        fb = None if ft is None else ft - p["oop_ms"]
        if fb is not None and path == "direct":
            fb = (ft - sent) - p["oop_ms"] + wire  # first byte - wire = TTFT - oop
        row = {
            "request_id": r.request_id,
            "x_request_id": f"{'gw' if path == 'gateway' else 'd'}-{call}-{i}",
            "status": r.status.value, "http_status": r.http_status, "warmup": r.warmup,
            "scheduled_ms": None if r.scheduled_at_s is None else r.scheduled_at_s * 1000,
            "sent_ms": sent, "wire_ms": wire, "headers_ms": fb, "first_byte_ms": fb,
            "first_token_ms": ft, "last_token_ms": None if r.finished_at_s is None else
            r.finished_at_s * 1000, "done_ms": None if r.finished_at_s is None else
            r.finished_at_s * 1000, "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens, "cached_tokens": r.cached_prompt_tokens,
            "new_conn": i == 0, "conn": 0,
            "min_rtt_ms": p.get("row_min_rtt_ms", 30.0 if path == "direct" else 0.05),
        }  # fmt: skip
        rows.append([row[f] for f in client.REQUEST_FIELDS])
    fields = list(client.REQUEST_FIELDS)
    if p.get("row_without_min_rtt"):  # a client from before the field (2026-12-11)
        at = fields.index("min_rtt_ms")
        fields.pop(at)
        rows = [r[:at] + r[at + 1 :] for r in rows]
    return {"fields": fields, "rows": rows, "joined": len(rows)}


def client_output(
    data: dict[str, Any], p: dict[str, Any], path: str = "direct", call: int = 1
) -> dict[str, Any]:
    """What `m4_c10_direct run_rep` prints on either path, from a profile (no network)."""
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
        "path": path,
        "requests": client_rows(recs, p, path, call),
    }


def direct_output(data: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    return client_output(data, p, "direct")


def _data(stdin: str) -> dict[str, Any]:
    """`M4_DATA` from a piped program (`with_data`)."""
    line = next(ln for ln in stdin.splitlines() if ln.startswith("M4_DATA = "))
    doc: dict[str, Any] = json.loads(json.loads(line.split("loads(", 1)[1].rsplit(")", 1)[0]))
    return doc


PREFLIGHT_OK = {
    "statuses": [200, 200, 200], "ok": 3, "new_connections": 1, "min_rtt_read": 3,
    "first_byte_read": 3, "requests": 3, "cache_salt": "accepted", "bench_drains": True,
    "bench_keepalive": True, "cached_read": 3, "bench_records": True, "records_joined": 3,
    "request_id_read": 3, "path": "direct",
}  # fmt: skip


# The mock engine's timing before the rehearsal sets C10's shape (`loom_bench.mock`'s
# defaults, as `/mock/timing` reports them).
MOCK_DEFAULT_TIMING = {
    "step_base_ms": 6.0, "decode_ms_per_seq": 0.15, "prefill_ms_per_token": 0.06,
    "first_token_delay_ms": 0.0, "first_token_delay_ms_per_token": 0.0, "step_clock": False,
}  # fmt: skip
MOCK_CLOCK = {"steps": 7000, "empty_steps": 3, "slips": 0, "late_max_ms": 4.2,
              "late_mean_ms": 0.6}  # fmt: skip


class FakeMockEngine:
    """`m4_mock_engine mock-timing <pod id>` in the poolmgr container: the rehearsal's
    mock engine, one per pod (`engines`), its timing as set (`timing`), every call's pod
    id and change (`calls`). `take` False: a change is not taken (the timing stays).
    `lose_on_reads`: the reads (calls without a change, counted from 1) before which the
    engine is back at its default timing (a restarted engine)."""

    def __init__(self) -> None:
        self.engines = 1
        self.take = True
        self.timing: dict[str, Any] = dict(MOCK_DEFAULT_TIMING)
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.lose_on_reads: set[int] = set()
        self.reads = 0

    def __call__(self, args: list[str], stdin: str) -> str:
        assert args[0] == "mock-timing" and len(args) == 2, args
        change = _data(stdin)["set"]
        self.calls.append((args[1], change))
        if change is None:
            self.reads += 1
            if self.reads in self.lose_on_reads:
                self.timing = dict(MOCK_DEFAULT_TIMING)
        if self.engines != 1:
            return json.dumps({"engines": self.engines}) + "\n"
        before = dict(self.timing)
        if change is not None and self.take:
            self.timing.update(change)
        return json.dumps({
            "engines": 1, "previous": before if change is not None else None,
            "timing": self.timing, "clock": MOCK_CLOCK,
        }) + "\n"  # fmt: skip


class Box:
    """The fakes C10 talks to besides `ctx`: the gateway's metrics page and log, docker
    stats, the engine's metrics and the direct path's script through the poolmgr
    container, the box's memory, the gateway path's client program as the driver's local
    process (`fake`, its preflight `closed`, its stop), the rehearsal's mock engine
    (`mock`). The gateway's log holds the preflight's request lines, then the gateway
    client's own (`auto_log`), then `log_lines`; `log_lines` None: no log at all.
    `hide_reads` > 0: that many next log reads lack the gateway client's lines (Docker's
    log copier behind)."""

    def __init__(
        self, ctx: SessionCtx, k: Kit, monkeypatch: pytest.MonkeyPatch, fake: FakeLoad
    ) -> None:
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
        self.auto_log = True
        self.hide_reads = 0
        self.log_reads = 0
        self.closed = FakeGatewayPreflight()
        self.local_calls: list[list[str]] = []
        self.mock = FakeMockEngine()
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
                self.log_reads += 1
                if self.log_lines is None:
                    return 1, "", "no logs"
                shown = self.auto_log and self.hide_reads <= 0
                self.hide_reads -= 1
                lines = self.closed.log_lines + (fake.log_lines if shown else []) + self.log_lines
                return 0, "\n".join(lines) + "\n", ""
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

        def local_module(name: str, *args: str, data: Any = None, timeout: float = 600) -> str:
            assert name == "m4_c10_direct" and len(args) == 2, args
            assert all(KEY not in a for a in args)  # the key travels in the data only
            self.local_calls.append(list(args))
            if args[0] == "c10-gateway":
                return fake(list(args), data)
            if args[0] == "c10-gateway-preflight":
                return self.closed(list(args), data)
            raise AssertionError(args)

        def local_stop(run_id: str) -> None:
            self.stops.append(run_id)
            self.released.set()

        ctx.poolmgr.runner = runner
        monkeypatch.setattr(load.DEPS, "metrics", metrics)
        monkeypatch.setattr(load.DEPS, "sleep", nosleep)
        monkeypatch.setattr(load.DEPS, "meminfo", lambda: {"MemAvailable": 1_500_000})
        monkeypatch.setattr(load.DEPS, "local_module", local_module)
        monkeypatch.setattr(load.DEPS, "local_stop", local_stop)
        monkeypatch.setattr(load.DEPS, "timeline_period_s", None)
        k.runner.scripts["c10-direct"] = direct
        k.runner.scripts["c10-direct-preflight"] = preflight
        k.runner.scripts["c10-direct-stop"] = stop
        k.runner.scripts["mock-timing"] = self.mock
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
    monkeypatch.delenv(load.LAB_DIR_ENV, raising=False)
    return ctx, k, fake, Box(ctx, k, monkeypatch, fake)


def run_c10(ctx: SessionCtx) -> ItemResult:
    res = ItemResult("c10", "C10")
    try:
        load.c10(ctx, res)
    except AcceptanceError as e:
        res.status = "FAIL"
        res.notes.append(str(e))
    except NotRun as e:  # as the session's item runner records it
        res.status = "NOT RUN"
        res.notes.append(str(e))
    return res
