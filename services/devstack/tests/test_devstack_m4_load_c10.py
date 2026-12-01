"""C10, M4's load test against the Lab (docs/phase1-m4-spec.md §4 C10, §5), on fakes: the
prepared request set in the `loom-m4-requests/1` format, the Lab's real CSVs from the
repository, a fake open-loop generator (records built from a profile, no network, no
clock), a fake gateway metrics page, fake `docker stats`. Covers the pass rule (§9 Q3,
RTT p95 + 10 ms), the invalid-run rules, the re-runs and their budget check, "not
measured", the windows and substrings handed to C8, C9 and C12, and the secrets rule.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from devstack_m4_driver_kit import T0, Kit, make_ctx

from loom_bench.client.openai_stream import PreparedRequest
from loom_bench.loadgen.arrivals import poisson
from loom_bench.loadgen.base import RunResult
from loom_bench.records import LoadMode, RequestRecord, RequestStatus
from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import MODEL_OF, M4Start, SessionCtx, SessionStop, Tenant

REPO = Path(__file__).resolve().parents[3]
KEY = "loom_sk_c10tenantsecret"
TOKEN = "podtoken-c10secret"
RATE_8B = 2.213363839400643  # reports/8b-config-sweep-v1/leaderboard.csv, bf16 on chat-sharegpt
WORDS = (
    "amber basil cobalt delta ember fjord garnet harbor indigo juniper kestrel lagoon "
    "meadow nickel orchid pepper quartz raven saffron tundra umber violet willow xenon"
).split()


# ---------------------------------------------------------------------------- fixtures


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


class FakeLoad:
    """The open-loop generator: each call takes the next profile (the last one repeats)
    and returns a record per scheduled request, as `run_open_loop` would."""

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
        p = {"ttft": 0.30, "tpot": 0.030, "tokens": 400, "lag": 0.0, "saturated": 0, "fail": 0}
        p.update(self.profiles[min(len(self.calls), len(self.profiles) - 1)])
        self.calls.append({"base_url": base_url, "n": len(arrivals), **kw})
        records = []
        for i, (req, a) in enumerate(zip(requests, arrivals, strict=False)):
            sent = float(a) + p["lag"]
            rec = RequestRecord(
                request_id=req.request_id,
                status=RequestStatus.OK,
                sent_at_s=sent,
                scheduled_at_s=float(a),
                warmup=bool(a < kw["warmup_s"]),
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
            records.append(rec)
        return RunResult(
            records=records,
            mode=LoadMode.OPEN_LOOP,
            load_value=kw.get("load_value") or 0.0,
            t_measure_start_s=kw["warmup_s"],
            t_measure_end_s=kw["duration_s"],
            client_saturated_count=p["saturated"],
            meta={"unsent": 0},
        )


def gateway_page(n: int, model: str = MODEL_OF["8b"], replica: str = "pod1") -> str:
    """The gateway's metrics after `n` scrapes: 10 RTT samples per scrape, half under
    10 ms and half in (10, 25] ms, so a window's RTT p95 is 23.5 ms."""
    rtt = "loom_gateway_upstream_rtt_seconds"
    lab = f'model="{model}",replica="{replica}"'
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
    return "\n".join(lines) + "\n"


def stats_lines(gateway_cpu: str = "20.0%", acceptance_cpu: str = "30.0%") -> str:
    rows = [
        {"Name": "loom-gateway-1", "CPUPerc": gateway_cpu, "MemUsage": "120MiB / 3.8GiB"},
        {"Name": "loom-acceptance-run-1a2b", "CPUPerc": acceptance_cpu,
         "MemUsage": "300MiB / 3.8GiB"},
        {"Name": "other-web-1", "CPUPerc": "99%", "MemUsage": "1GiB / 3.8GiB"},
    ]  # fmt: skip
    return "\n".join(json.dumps(r) for r in rows) + "\n"


class Box:
    """The fakes C10 talks to besides `ctx`: the gateway's metrics page, docker stats,
    the engine's metrics through the poolmgr container, the box's memory."""

    def __init__(self, ctx: SessionCtx, k: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scrapes = 0
        self.metrics_fail = False
        self.stats: list[str] = []  # outputs in turn; the last repeats
        self.docker_calls: list[list[str]] = []
        inner = k.runner

        def metrics(url: str) -> str:
            assert url == "http://gateway:9100/metrics"
            if self.metrics_fail:
                raise OSError("down")
            self.scrapes += 1
            return gateway_page(self.scrapes)

        def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
            argv = list(argv)
            if argv[:2] == ["docker", "stats"]:
                self.docker_calls.append(argv)
                if not self.stats:
                    return 0, stats_lines(), ""
                return 0, self.stats[min(len(self.docker_calls), len(self.stats)) - 1], ""
            return inner(argv, stdin, timeout)

        async def nosleep(seconds: float) -> None:
            return None

        ctx.poolmgr.runner = runner
        monkeypatch.setattr(load.DEPS, "metrics", metrics)
        monkeypatch.setattr(load.DEPS, "sleep", nosleep)
        monkeypatch.setattr(load.DEPS, "meminfo", lambda: {"MemAvailable": 1_500_000})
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


# ---------------------------------------------------------------------------- the Lab


def test_lab_figures_come_from_the_lab_csvs() -> None:
    """§5's table, read from the repository's CSVs (P12), not from numbers in code."""
    f8 = load.lab_figures("8b", [REPO])
    assert (f8.workload, f8.config) == ("chat-sharegpt", "bf16")
    assert f8.rate_req_s == pytest.approx(2.213, abs=1e-3)
    assert (round(f8.ttft_p95_ms.mean), round(f8.ttft_p95_ms.lo), round(f8.ttft_p95_ms.hi)) == (
        339, 318, 361,
    )  # fmt: skip
    assert (f8.tpot_p95_ms.mean, f8.tpot_p95_ms.hi) == pytest.approx((40.8, 42.7), abs=0.05)
    assert (f8.output_tok_s.mean, f8.output_tok_s.lo) == pytest.approx((718.1, 627.6), abs=0.05)
    f70 = load.lab_figures("70b", [REPO])
    assert (f70.workload, f70.config, f70.rate_req_s) == ("fixed-1k-1k", "vllm-tp2-fp8", 2.0)
    assert (round(f70.ttft_p95_ms.lo), round(f70.ttft_p95_ms.hi)) == (275, 336)
    assert f70.tpot_p95_ms.hi == pytest.approx(34.25, abs=0.01)
    assert f70.output_tok_s.lo == pytest.approx(1982.9, abs=0.05)
    assert f70.sweep is not None and f70.sweep["row"]["ttft_p95_ms"] == "304.2"


def test_lab_files_are_found_under_lab_root_or_the_image_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = load.LAB["8b"].leaderboard
    with pytest.raises(AcceptanceError, match="P12"):
        load.find_lab_file(rel, [tmp_path])
    image = tmp_path / "lab"
    (image / rel).parent.mkdir(parents=True)
    (image / rel).write_bytes((REPO / rel).read_bytes())
    monkeypatch.setenv(load.LAB_DIR_ENV, str(image))
    args = type("A", (), {"lab_root": str(tmp_path / "app")})()
    assert load.find_lab_file(rel, load.lab_roots(args)) == image / rel


# ---------------------------------------------------------------------------- the request set


def test_request_set_is_read_and_checked(tmp_path: Path) -> None:
    write_set(tmp_path, "8b")
    rset = load.load_request_set(tmp_path, "8b")
    assert [r.rep for r in rset.reps] == [0, 1, 2]
    assert all(len(r.arrivals) == len(r.requests) > 10 for r in rset.reps)
    assert rset.reps[0].requests[0].payload["messages"][0]["content"] == prompt(0, 0)
    with pytest.raises(AcceptanceError, match="no set for 70b"):
        load.load_request_set(tmp_path, "70b")
    # The driver's C0 accepts the same directory.
    assert m4.check_request_sets(tmp_path, "8b") == []
    path = tmp_path / "chat-sharegpt-8b.jsonl"
    good = path.read_bytes()
    path.write_bytes(good.replace(b"Question", b"Questiom"))
    with pytest.raises(AcceptanceError, match="sha256"):
        load.load_request_set(tmp_path, "8b")
    path.write_bytes(good)
    sets = tmp_path / "sets.json"
    sets.write_bytes(sets.read_bytes() + b" ")
    with pytest.raises(AcceptanceError, match="does not match the manifest"):
        load.load_request_set(tmp_path, "8b")
    (tmp_path / "sets.json").write_text(json.dumps({"x": "y"}))
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    manifest["sets.json"] = hashlib.sha256(sets.read_bytes()).hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(AcceptanceError, match="loom-m4-requests/1"):
        load.load_request_set(tmp_path, "8b")


def test_substrings_are_distinctive_lines_and_deterministic(tmp_path: Path) -> None:
    write_set(tmp_path, "8b")
    reqs = load.load_request_set(tmp_path, "8b").reps[0].requests
    subs = load.sample_substrings(reqs)
    assert subs == load.sample_substrings(reqs)
    assert len(subs) == 20 and len(set(subs)) == 20
    texts = [load.prompt_text(r) for r in reqs]
    for s in subs:
        assert len(s) == 40 and "\n" not in s and len(set(s)) >= 12
        assert any(s in t for t in texts)
    completion = PreparedRequest("c", "completions", {"prompt": "x" * 10})
    assert load.sample_substrings([completion]) == []


# ---------------------------------------------------------------------------- histograms


def test_histogram_quantiles_follow_prometheus() -> None:
    page = gateway_page(3)
    h = load.parse_histograms(page, load.RTT_METRIC, match={"model": MODEL_OF["8b"]}, by="replica")
    assert set(h) == {"pod1"} and h["pod1"].count == 30
    d = h["pod1"].minus(
        load.parse_histograms(gateway_page(2), load.RTT_METRIC, by="replica")["pod1"]
    )
    assert d.count == 10
    assert d.quantile(0.5) == pytest.approx(0.01)
    assert d.quantile(0.95) == pytest.approx(0.0235)
    assert load.Hist().quantile(0.5) is None
    inf_only = load.Hist({0.01: 0.0, float("inf"): 4.0}, 4.0, 1.0)
    assert inf_only.quantile(0.5) == 0.01
    assert load.parse_histograms(page, load.RTT_METRIC, match={"model": "other"}) == {}


# ---------------------------------------------------------------------------- C10


def test_c10_passes_within_the_lab_and_hands_over_windows_and_substrings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, fake, box = setup(tmp_path, monkeypatch)
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    n = res.numbers
    assert n["verdict"] == "pass" and len(n["attempts"]) == 1
    assert n["rate_req_s"] == pytest.approx(RATE_8B) and n["gpus"] == 1
    assert n["lab"]["ttft_p95_ms"]["hi"] == pytest.approx(360.854)
    attempt = n["attempts"][0]
    assert attempt["verdict"] == "pass" and attempt["rtt_p95_ms"] == pytest.approx(23.5)
    assert attempt["bounds"]["ttft_p95_ms_max"] == pytest.approx(360.854 + 23.5 + 10)
    assert attempt["estimates"]["ttft_p95_ms"]["mean"] == pytest.approx(300.0)
    assert attempt["estimates"]["tpot_p95_ms"]["mean"] == pytest.approx(30.0)
    assert attempt["estimates"]["ttft_p95_ms"]["n"] == 3
    rep = attempt["reps"][0]
    assert rep["rtt"]["pod1"]["p95_ms"] == pytest.approx(23.5)
    assert rep["gateway_overhead"]["pre_dispatch"]["n"] == 5
    assert rep["engine"]["ttft"]["n"] == 0  # the fake engine page does not move
    assert rep["cpu"]["loom-gateway-1"]["max_pct"] == 20.0
    assert "other-web-1" not in rep["cpu"]
    assert rep["invalid"] == [] and rep["box_mem_available_min_kb"] == 1_500_000
    # Each repetition: the Lab's window, through the gateway inside the compose network,
    # with the tenant key in the header and the model the session serves.
    assert len(fake.calls) == 3
    for call in fake.calls:
        assert call["base_url"] == "http://gateway:8080/v1"
        assert (call["duration_s"], call["warmup_s"], call["drain_timeout_s"]) == (10, 2, 2)
        assert call["api_key"] == KEY and call["model"] == MODEL_OF["8b"]
        assert call["load_value"] == pytest.approx(RATE_8B)
    # C8, C9, C12 read these.
    windows = ctx.shared["c10_windows"]
    assert len(windows) == 3 and all(e - s == load.dt.timedelta(seconds=8) for s, e in windows)
    assert [w["start"] for w in ctx.shared["c10_rtt"]] == [s for s, _ in windows]
    assert len(ctx.shared["c10_substrings"]) == 20
    # docker stats every 5 s over the 8 s measured window: 2 samples per repetition.
    assert len(box.docker_calls) == 6
    # Nothing secret in the report or in any argv.
    text = json.dumps(n, default=str)
    assert KEY not in text and TOKEN not in text
    assert all(KEY not in a and TOKEN not in a for argv in k.runner.calls for a in argv)
    # The pod token reached the engine-metrics script on stdin only.
    assert any(s and TOKEN in s for s in k.runner.stdins)


def test_c10_ttft_bound_adds_the_rtt_p95(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """380 ms is above the Lab's high + 10 ms but within it + the 23.5 ms RTT p95."""
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"ttft": 0.380})
    assert run_c10(ctx).status == "PASS"
    ctx, _, _, box = setup(tmp_path / "b", monkeypatch, {"ttft": 0.380})
    box.metrics_fail = True
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["attempts"][0]["rtt_p95_ms"] == 0
    assert "no RTT samples" in res.numbers["attempts"][0]["notes"][0]


def test_c10_reruns_a_miss_once_after_the_budget_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, fake, _ = setup(
        tmp_path, monkeypatch, {"ttft": 0.5}, {"ttft": 0.5}, {"ttft": 0.5}, {"ttft": 0.3}
    )
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    first, second = res.numbers["attempts"]
    assert first["verdict"] == "miss" and second["reason"] == "re-run after a miss"
    assert first["misses"][0].startswith("TTFT p95 500.0 >")
    assert any("engine" in c or "network" in c for c in first["likely_causes"])
    assert len(fake.calls) == 6
    assert [b["step"] for b in ctx.report.budget] == ["c10 re-run"]
    assert ctx.report.budget[0]["ok"] is True


def test_c10_fails_after_a_second_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, fake, _ = setup(tmp_path, monkeypatch, {"tpot": 0.050})
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    assert len(res.numbers["attempts"]) == 2 and len(fake.calls) == 6
    assert any("TPOT p95 50.0 > 42.681" in n for n in res.notes), res.notes
    assert any("decode is slower" in n for n in res.notes)


def test_c10_error_rate_over_one_percent_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"fail": 3})
    res = run_c10(ctx)
    assert res.status == "FAIL"
    attempt = res.numbers["attempts"][0]
    assert attempt["misses"][0].startswith("error rate") and attempt["error_rate"] > 0.01
    assert any("failed requests by status" in c for c in attempt["likely_causes"])


@pytest.mark.parametrize(
    ("profile", "stats", "reason"),
    [
        ({"saturated": 2}, None, "client_saturated_count 2 > 0"),
        ({"lag": 0.080}, None, "send lag p99 80.0 ms > 50 ms"),
        ({}, ("99.5%", "30%"), "the gateway container sat at its CPU limit"),
        ({}, ("20%", "97%"), "the acceptance container sat at its CPU limit"),
    ],
)
def test_c10_invalid_runs_are_rerun_once_then_not_measured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: dict[str, Any],
    stats: tuple[str, str] | None,
    reason: str,
) -> None:
    ctx, _, fake, box = setup(tmp_path, monkeypatch, profile)
    if stats is not None:
        # 18 s measured: 4 samples 5 s apart, enough for 3 in a row at the limit.
        write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
        box.stats = [stats_lines(*stats)]
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "not measured"
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "invalid"]
    assert any(reason in n for n in res.notes), res.notes
    assert len(fake.calls) == 6


def test_c10_cpu_at_limit_needs_three_samples_in_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load.at_cpu_limit([96, 97, 99]) and not load.at_cpu_limit([96, 50, 97, 99])
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
    hot, cool = stats_lines("99%"), stats_lines("10%")
    box.stats = [hot, hot, cool, hot] * 6  # never 3 hot samples in a row in a window
    assert run_c10(ctx).status == "PASS"


def test_c10_invalid_then_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"saturated": 1}, {}, {}, {})
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "pass"]
    assert res.numbers["attempts"][1]["reason"] == "re-run after an invalid attempt"
    assert len(ctx.shared["c10_windows"]) == 6


def test_c10_miss_then_invalid_then_invalid_reports_the_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    miss, invalid = {"ttft": 0.6}, {"saturated": 1}
    ctx, _, fake, _ = setup(tmp_path, monkeypatch, miss, miss, miss, invalid)
    res = run_c10(ctx)
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["miss", "invalid", "invalid"]
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    assert len(fake.calls) == 9 and len(ctx.report.budget) == 2


def test_c10_rerun_refused_by_the_budget_stops_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, fake, _ = setup(tmp_path, monkeypatch, {"ttft": 0.6})
    k.platform.update("pod1", cost_per_hr_micros=100_000_000)  # $100/h
    with pytest.raises(SessionStop, match="budget"):
        load.c10(ctx, ItemResult("c10", ""))
    assert len(fake.calls) == 3 and ctx.report.budget[-1]["ok"] is False


def test_c10_stops_on_a_signal_mid_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch)
    cancelled: list[bool] = []

    async def hang(*args: Any, **kw: Any) -> RunResult:
        ctx.stop_signal = "SIGTERM"
        ctx.stop_event.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        raise AssertionError("unreachable")

    monkeypatch.setattr(load.DEPS, "run_open_loop", hang)
    with pytest.raises(SessionStop, match="SIGTERM"):
        load.c10(ctx, ItemResult("c10", ""))
    assert cancelled == [True]


def test_c10_refuses_a_set_at_another_rate_than_the_lab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, fake, _ = setup(tmp_path, monkeypatch)
    write_set(Path(ctx.args.requests_dir), "8b", rate=3.0)
    res = run_c10(ctx)
    assert res.status == "FAIL" and "not the Lab row's" in res.notes[0]
    assert fake.calls == []


def test_c10_rehearsal_runs_low_rate_without_the_lab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, fake, _ = setup(tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no"))
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    assert res.numbers["lab"] is None and res.numbers["rate_req_s"] == load.REHEARSAL_RATE
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert (call["duration_s"], call["warmup_s"]) == (90.0, 15.0)
    assert 20 < call["n"] < 80
    reh = res.numbers["rehearsal"]
    assert reh["acceptance_peak_mem_bytes"] == 300 * 2**20
    assert reh["box_mem_available_min_kb"] == 1_500_000
    assert "bounds" not in res.numbers["attempts"][0]
