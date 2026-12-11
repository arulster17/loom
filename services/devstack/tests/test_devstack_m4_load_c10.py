"""C10, M4's load test against the Lab (docs/phase1-m4-spec.md §4 C10, §5, §9 Q3 and
Q10), on fakes (`devstack_m4_c10_kit`): the prepared request set, the Lab's real CSVs from
the repository, both paths' generators, the gateway's metrics and log, `docker stats`.
Covers the Lab's figures, the request set, the histograms, the run of an attempt on both
paths in their order, the old rule (c) kept, the invalid-run rules, the re-runs and their
budget check, "not measured", the preflights, a stop mid-run on either path, the windows
and substrings handed to C8, C9 and C12, and the secrets rule. The gates' own logic:
`test_devstack_m4_load_c10_gates.py`.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_c10_kit import (
    KEY,
    MOCK_CLOCK,
    MOCK_DEFAULT_TIMING,
    RATE_8B,
    REPO,
    TOKEN,
    FakeGatewayPreflight,
    gateway_page,
    prompt,
    run_c10,
    setup,
    stats_lines,
    write_set,
)

from loom_bench.client.openai_stream import PreparedRequest
from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_c10_direct as direct
from loom_devstack import m4_c10_judge as judge
from loom_devstack import m4_items_load as load
from loom_devstack import m4_requests
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import MODEL_OF, SessionStop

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


def test_request_set_is_read_with_m4_requests(tmp_path: Path) -> None:
    """C10 reads the set with `m4_requests.load_set` (tested with the builder in
    test_devstack_m4_plumbing_requests.py); C0 accepts the same directory."""
    write_set(tmp_path, "8b")
    rset = m4_requests.load_set(tmp_path, "8b")
    assert [r.rep for r in rset.reps] == [0, 1, 2]
    assert all(len(r.arrivals) == len(r.requests) > 10 for r in rset.reps)
    assert rset.reps[0].requests[0].payload["messages"][0]["content"] == prompt(0, 0)
    assert m4.check_request_sets(tmp_path, "8b", None) == []
    assert load.check_load_inputs(tmp_path, "8b", [REPO]) != []  # not the Lab's window
    path = tmp_path / "chat-sharegpt-8b.jsonl"
    path.write_bytes(path.read_bytes().replace(b"Question", b"Questiom"))
    with pytest.raises(m4_requests.RequestSetError, match="sha256"):
        m4_requests.load_set(tmp_path, "8b")


def test_substrings_are_distinctive_lines_and_deterministic(tmp_path: Path) -> None:
    write_set(tmp_path, "8b")
    reqs = m4_requests.load_set(tmp_path, "8b").reps[0].requests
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
    page = gateway_page(3, 0, None)
    h = load.parse_histograms(page, load.RTT_METRIC, match={"model": MODEL_OF["8b"]}, by="replica")
    assert set(h) == {"pod1"} and h["pod1"].count == 30
    d = h["pod1"].minus(
        load.parse_histograms(gateway_page(2, 0, None), load.RTT_METRIC, by="replica")["pod1"]
    )
    assert d.count == 10
    assert d.quantile(0.5) == pytest.approx(0.01)
    assert d.quantile(0.95) == pytest.approx(0.0235)
    assert load.Hist().quantile(0.5) is None
    inf_only = load.Hist({0.01: 0.0, float("inf"): 4.0}, 4.0, 1.0)
    assert inf_only.quantile(0.5) == 0.01
    assert load.parse_histograms(page, load.RTT_METRIC, match={"model": "other"}) == {}


# ---------------------------------------------------------------------------- C10


def test_c10_passes_on_both_paths_and_hands_over_windows_and_substrings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, fake, box = setup(tmp_path, monkeypatch)
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    n = res.numbers
    assert n["verdict"] == "pass" and len(n["attempts"]) == 1
    assert n["rate_req_s"] == pytest.approx(RATE_8B) and n["gpus"] == 1
    assert n["lab"]["ttft_p95_ms"]["hi"] == pytest.approx(360.854)
    assert set(n["rules"]) == {"a", "b", "c", "c2", "r", "order"}
    attempt = n["attempts"][0]
    # G D | D G | D G: each plan on both paths, each path at the same mean position (the
    # engine's drift shared), and never two gateway repetitions in a row.
    assert attempt["order"] == [
        "gateway 0", "direct 0", "direct 1", "gateway 1", "direct 2", "gateway 2",
    ]  # fmt: skip
    paths = [o.split()[0] for o in attempt["order"]]
    assert all(not (a == b == "gateway") for a, b in itertools.pairwise(paths))
    assert (
        sum(i for i, p in enumerate(paths) if p == "gateway")
        == sum(i for i, p in enumerate(paths) if p == "direct") + 1
    )  # G 0+3+5 = 8, D 1+2+4 = 7: as D G | G D | D G (1+2+5, 0+3+4)
    # (c)'s RTT term (§9 Q11): the histogram interpolates 23.5 ms inside its (10, 50] ms
    # bucket; without the gateway log's raw samples the term is the bucket's lower edge.
    assert attempt["verdict"] == "pass" and attempt["rtt_p95_ms"] == pytest.approx(10.0)
    assert attempt["rtt"]["gateway_hist_p95_ms"] == pytest.approx(23.5)
    assert attempt["rtt"]["c_term_source"] == "histogram bucket lower edge"
    assert attempt["bounds"]["ttft_p95_ms_max"] == pytest.approx(360.854 + 10.0 + 10)
    assert attempt["product"] == [] and attempt["rules"] == dict.fromkeys(
        ["c", "r", "a", "b", "c2"], "pass"
    )
    est = attempt["estimates"]
    assert est["gateway"]["ttft_p95_ms"]["mean"] == pytest.approx(300.0)
    assert est["direct"]["ttft_p95_ms"]["mean"] == pytest.approx(295.0)
    assert est["gateway"]["tpot_p95_ms"]["mean"] == pytest.approx(30.0)
    assert est["gateway"]["ttft_p95_ms"]["n"] == est["direct"]["ttft_p95_ms"]["n"] == 3
    gates = attempt["gates"]
    assert gates["b"]["bound"] == pytest.approx(305.0) and gates["b"]["pass"]
    # (a)'s RTT term: the smaller exact p95 (per connection: 20, 21 x 3 reps).
    assert attempt["rtt"]["direct_raw"]["p95_ms"] == pytest.approx(21.0)
    assert gates["a"]["ttft_p95_ms"]["bound"] == pytest.approx(360.854 + 21.0, abs=1e-3)
    assert gates["r"]["pass"] and [p["slack"] for p in attempt["pairs"]] == [5, 5, 5]
    gw = [r for r in attempt["reps"] if r["path"] == "gateway"]
    dr = [r for r in attempt["reps"] if r["path"] == "direct"]
    assert len(gw) == len(dr) == 3
    assert gw[0]["rtt"]["pod1"]["p95_ms"] == pytest.approx(23.5)
    assert gw[0]["gateway_overhead"]["pre_dispatch"]["n"] == 5
    assert gw[0]["connections"]["upstream_new_in_window"] == 2
    assert gw[0]["upstream_timing"]["phase_means_ms"]["headers"]["mean_ms"] == pytest.approx(5.0)
    assert gw[0]["cpu"]["loom-gateway-1"]["max_pct"] == 20.0
    assert "other-web-1" not in gw[0]["cpu"]
    assert gw[0]["invalid"] == [] and gw[0]["invalid_new"] == [] and gw[0]["product"] == []
    assert gw[0]["box_mem_available_min_kb"] == 1_500_000
    # The poolmgr container at 99% (it runs the manager too) is recorded, never a rule.
    assert dr[0]["cpu"]["loom-poolmgr-1"]["max_pct"] == 99.0 and dr[0]["invalid_new"] == []
    assert dr[0]["salted"] and dr[0]["rtt_raw"]["per_request"]["n"] == 4
    assert "rtt" not in dr[0]  # the gateway's histogram is not the direct path's
    # Each gateway repetition: the client program as the driver's own process (c3, the
    # user's decision D3, 2026-12-09), the Lab's window, through the gateway in the
    # compose network, the key on its stdin, the session's model; the program keeps its
    # connections 60 s and measures its loop's lag on both paths.
    assert len(fake.calls) == 3
    for call in fake.calls:
        assert call["args"][0] == "c10-gateway" and call["args"][1].startswith("c10-")
        assert call["base_url"] == "http://gateway:8080/v1"
        assert (call["duration_s"], call["warmup_s"], call["drain_timeout_s"]) == (10, 2, 2)
        assert call["api_key"] == KEY and call["model"] == MODEL_OF["8b"]
        assert call["load_value"] == pytest.approx(RATE_8B)
        assert "token" not in call and "cache_salt" not in call
    assert direct.KEEPALIVE_S == load.CLIENT_KEEPALIVE_S == 60.0
    # Both paths get the same plan fields, the same lead mechanism (start_at_unix).
    plan_keys = set(load.plan_data(ctx, load.plan_reps(
        m4_requests.load_set(Path(ctx.args.requests_dir), "8b"), rehearsal=False)[0], 1,
        load.dt.datetime.now(load.dt.UTC)))  # fmt: skip
    assert plan_keys - {"requests"} <= set(fake.calls[0])  # the kit keeps request_ids
    assert plan_keys <= set(box.direct_calls[0]["data"])
    # Each direct repetition: the same requests at the same times, its own salt, the pod.
    assert len(box.direct_calls) == 3
    salts = {c["data"]["cache_salt"] for c in box.direct_calls}
    assert len(salts) == 3
    first = box.direct_calls[0]["data"]
    assert first["url"] == "https://198.51.100.7:40001" and first["server_name"] == "pod1"
    assert first["token"] == TOKEN  # on the direct script's stdin (argv checked below)
    assert first["requests"][0]["payload"]["messages"][0]["content"] == prompt(0, 0)
    # Each pair (rep i on both paths, in either order) sends the same requests at the
    # same times: the direct path gets rep i's plan, not another rep's.
    assert len({tuple(c["arrivals"]) for c in fake.calls}) == 3  # the reps differ
    for i, (gw_call, d_call) in enumerate(zip(fake.calls, box.direct_calls, strict=True)):
        d = d_call["data"]
        assert d["arrivals"] == gw_call["arrivals"], i
        assert [r["request_id"] for r in d["requests"]] == gw_call["request_ids"], i
        assert gw_call["request_ids"][0] == f"r{i}-0"
    # The preflights ran first, on both paths.
    assert n["preflight"]["gateway"] == {
        "statuses": [200, 200, 200], "client_new_connections": 1, "upstream_new_connections": 1,
        "records_joined": 3, "request_id_read": 3, "log_joined": 3,
    }  # fmt: skip
    assert len(box.preflight_calls) == 1 and len(box.closed.calls) == 1
    pre_req = box.closed.calls[0]["requests"]
    assert all("m4canary" in r["payload"]["messages"][0]["content"] for r in pre_req)
    assert box.closed.calls[0]["data"]["api_key"] == KEY
    assert n["preflight"]["direct"]["records_joined"] == 3
    # C8, C9, C12 read these: both paths' windows for C9; the gateway's RTT and the
    # direct path's raw samples for C8.
    windows = ctx.shared["c10_windows"]
    assert len(windows) == 6 and all(e - s == load.dt.timedelta(seconds=8) for s, e in windows)
    assert len(ctx.shared["c10_rtt"]) == 3 and len(ctx.shared["c10_direct_rtt"]) == 3
    assert len(ctx.shared["c10_substrings"]) == 20
    # docker stats every 5 s over the 8 s measured window: 2 samples per repetition.
    assert len(box.docker_calls) == 12
    # Nothing secret in the report or in any argv.
    text = json.dumps(n, default=str)
    assert KEY not in text and TOKEN not in text
    assert all(KEY not in a and TOKEN not in a for argv in k.runner.calls for a in argv)
    # The pod token reached the scripts on stdin only.
    assert any(s and TOKEN in s and "c10-direct" not in s for s in k.runner.stdins)


def test_c10_rtt_term_is_never_inside_a_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """385 ms on the gateway path passed the old rule (Lab high + 23.5 ms interpolated + 10
    ms = 394.354) but not the bucket's lower edge (Lab high + 10 + 10 = 380.854): (c)
    misses (§9 Q11, audit 2.7). 380 ms passes both."""
    ctx, _, _, box = setup(tmp_path, monkeypatch, {"ttft": 0.385})
    box.direct_profiles = [{"ttft": 0.380}]
    res = run_c10(ctx)
    assert res.status == "FAIL" and len(res.numbers["attempts"]) == 1
    assert res.numbers["attempts"][0]["misses"][0].startswith("TTFT p95 385.0 > 380.854")
    ctx, _, _, box = setup(tmp_path / "ok", monkeypatch, {"ttft": 0.380})
    box.direct_profiles = [{"ttft": 0.375}]
    assert run_c10(ctx).status == "PASS"
    # Metrics gone after the preflight: no RTT samples, so (c) adds 0 ms and misses. A miss
    # of the old rule stays a miss although the gateway windows are also invalid now.
    ctx, _, _, box = setup(tmp_path / "b", monkeypatch, {"ttft": 0.380})
    box.direct_profiles = [{"ttft": 0.375}]
    box.metrics_fail_from = 3
    res = run_c10(ctx)
    first = res.numbers["attempts"][0]
    assert res.status == "FAIL" and first["rtt_p95_ms"] == 0
    assert "no RTT samples" in first["notes"][0]
    assert first["verdict"] == "miss" and first["invalid_reasons"]


def test_c10_a_miss_is_a_fail_and_never_re_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§9 Q11 ("A miss is a fail", the user, 2026-12-05): a missed attempt is not re-run,
    even when the next one would have passed. The old rule re-ran it once and passed on
    the second try (best of two)."""
    ctx, _, fake, box = setup(
        tmp_path, monkeypatch, {"ttft": 0.5}, {"ttft": 0.5}, {"ttft": 0.5}, {"ttft": 0.3}
    )
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    (first,) = res.numbers["attempts"]
    assert first["misses"][0].startswith("TTFT p95 500.0 >")
    assert "likely_causes" not in first
    obs = " ".join(first["observations"])
    assert "(b): the gateway path's TTFT p95 is 205.0 ms over the direct path's" in obs
    assert "not measured causes" in obs
    assert len(fake.calls) == 3 and len(box.direct_calls) == 3
    assert [b["step"] for b in ctx.report.budget] == []  # no re-run, no re-run budget
    assert load.MISS_RERUNS == 0 and load.INVALID_RERUNS == 1
    # An (invalid) re-run's budget covers both paths: 3 x (2 x (10 + 2 + 30) + 20) s.
    assert load.attempt_planned_s(load.plan_reps(
        m4_requests.load_set(Path(ctx.args.requests_dir), "8b"), rehearsal=False
    )) == 3 * (2 * (10 + 2 + 30) + 20)  # fmt: skip


def test_c10_fails_on_the_first_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, fake, _ = setup(tmp_path, monkeypatch, {"tpot": 0.050})
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    assert len(res.numbers["attempts"]) == 1 and len(fake.calls) == 3
    assert any("TPOT p95 50.0 > 42.681" in n for n in res.notes), res.notes


def test_c10_error_rate_over_one_percent_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"fail": 3})
    res = run_c10(ctx)
    assert res.status == "FAIL"
    attempt = res.numbers["attempts"][0]
    assert any(m.startswith("error rate") for m in attempt["misses"])
    assert attempt["estimates"]["gateway"]["error_rate"] > 0.01
    # The gateway's 5xx count as a product event whatever the client's state.
    assert any(m.startswith("gateway 5xx rate") for m in attempt["product"])
    assert any("failed requests by status" in c for c in attempt["observations"])


def test_c10_direct_errors_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    box.direct_profiles = [{"fail": 3}]
    res = run_c10(ctx)
    assert res.status == "FAIL"
    assert res.numbers["attempts"][0]["misses"][0].startswith("direct error rate")


@pytest.mark.parametrize(
    ("profile", "stats", "reason"),
    [
        ({"saturated": 2}, None, "client_saturated_count 2 > 0"),
        ({"lag": 0.080}, None, "send lag p99 80.0 ms > 50 ms"),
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


def test_c10_a_cpu_bound_gateway_is_a_miss_not_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§9 Q11: the gateway is the thing under test; at its CPU limit it is a miss ("gateway
    CPU-bound"), never re-run. The old rule called it invalid and re-ran it."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
    box.stats = [stats_lines("99.5%", "30%")]
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    (first,) = res.numbers["attempts"]
    assert any("gateway CPU-bound" in p for p in first["product"]), first["product"]
    assert len(fake.calls) == 3


def test_c10_a_cpu_bound_gateway_is_a_miss_even_with_a_lagging_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lagging client sends less load: a saturated gateway is then a stronger miss, not
    a reason to re-run."""
    ctx, _, _, box = setup(tmp_path, monkeypatch, {"saturated": 2})
    write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
    box.stats = [stats_lines("99.5%", "30%")]
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "miss" and len(res.numbers["attempts"]) == 1


def test_c10_a_docker_stats_error_makes_the_attempt_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing stats sample is a missing measurement (§9 Q11): invalid, re-run once,
    then not measured. The old rule added a note and passed."""
    ctx, _, _, _ = setup(tmp_path, monkeypatch)
    inner = ctx.poolmgr.runner
    seen = {"n": 0}

    def runner(argv: Any, stdin: Any, timeout: float) -> tuple[int, str, str]:
        if list(argv)[:2] == ["docker", "stats"]:
            seen["n"] += 1
            if seen["n"] % 3 == 0:  # every third call fails
                return 1, "", "daemon busy"
        return inner(argv, stdin, timeout)  # type: ignore[no-any-return]

    ctx.poolmgr.runner = runner
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "not measured"
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "invalid"]
    assert any("missing stats sample" in n for n in res.notes), res.notes


def test_c10_a_sample_without_the_acceptance_container_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    only_gw = "\n".join(ln for ln in stats_lines().splitlines() if "acceptance" not in ln)
    box.stats = [only_gw + "\n"]
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "not measured"
    assert any("has no acceptance container" in n for n in res.notes), res.notes


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"send_lag_p99_ms": None}, "no send-lag samples"),
        ({"cpu_t": []}, "missing generator CPU slices"),
        ({"cpu_pct": [], "cpu_t": []}, "missing generator CPU slices"),
        ({"client_saturated_count": None}, "printed no client_saturated_count"),
        ({"t0_unix": None}, "printed no t0_unix"),
    ],
)
def test_c10_a_missing_direct_figure_is_invalid_never_a_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], reason: str
) -> None:
    """The old code read a missing send lag as 0.0, a missing saturation count as 0 and
    a missing t0 as the planned start: a pass on data never measured."""
    ctx, k, _, _ = setup(tmp_path, monkeypatch)
    real = k.runner.scripts["c10-direct"]

    def direct(args: list[str], stdin: str) -> str:
        doc = json.loads(real(args, stdin))
        doc.update(change)
        return json.dumps(doc) + "\n"

    k.runner.scripts["c10-direct"] = direct
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "not measured", res.numbers["verdict"]
    assert any(reason in n for n in res.notes), res.notes


def test_c10_cpu_at_limit_needs_three_samples_in_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load.at_cpu_limit([96, 97, 99]) and not load.at_cpu_limit([96, 50, 97, 99])
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
    hot, cool = stats_lines("99%"), stats_lines("10%")
    box.stats = [hot, hot, cool, hot] * 12  # never 3 hot samples in a row in a window
    assert run_c10(ctx).status == "PASS"


def test_c10_invalid_then_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"saturated": 1}, {}, {}, {})
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "pass"]
    assert res.numbers["attempts"][1]["reason"] == "re-run after an invalid attempt"
    assert len(ctx.shared["c10_windows"]) == 12


def test_c10_invalid_then_miss_fails_on_the_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalid, miss = {"saturated": 1}, {"ttft": 0.6}
    ctx, _, fake, _ = setup(tmp_path, monkeypatch, invalid, invalid, invalid, miss)
    res = run_c10(ctx)
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "miss"]
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    assert len(fake.calls) == 6 and len(ctx.report.budget) == 1


def test_c10_rerun_refused_by_the_budget_stops_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, fake, _ = setup(tmp_path, monkeypatch, {"saturated": 1})  # invalid: a re-run
    # $200/h: the re-run's step and a lease (over 1200 s) need more than $66, above the
    # open cap of $50.00 ($52.50 less two FP8 smoke caps held out).
    k.platform.update("pod1", cost_per_hr_micros=200_000_000)
    with pytest.raises(SessionStop, match="budget"):
        load.c10(ctx, ItemResult("c10", ""))
    assert len(fake.calls) == 3 and ctx.report.budget[-1]["ok"] is False
    assert float(ctx.report.budget[-1]["need_usd"]) > 66


def test_c10_stops_on_a_signal_mid_gateway_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal during a gateway repetition: the driver stops its client process (the
    stop marker and SIGTERM, `m4_c10_direct.stop`), waits for it, and the stop goes on."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)

    def hang(data: dict[str, Any]) -> None:
        ctx.stop_signal = "SIGTERM"
        ctx.stop_event.set()
        assert box.released.wait(10), "the gateway client was never stopped"

    fake.hook = hang
    with pytest.raises(SessionStop, match="SIGTERM"):
        load.c10(ctx, ItemResult("c10", ""))
    run_id = fake.calls[0]["args"][1] if fake.calls else None
    gateway_run = [c for c in box.local_calls if c[0] == "c10-gateway"]
    assert box.stops == [gateway_run[0][1]] and run_id in (None, gateway_run[0][1])
    assert box.direct_calls == []  # the first repetition: gateway


def test_c10_stops_the_direct_generator_in_the_container_on_a_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal during a direct repetition: the driver runs the stop script (killing
    `docker exec` would leave the generator running in the container), waits for the
    exec to return, and the stop goes on."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)

    def hang(data: dict[str, Any]) -> None:
        ctx.stop_signal = "SIGTERM"
        ctx.stop_event.set()
        assert box.released.wait(10), "the stop script never ran"

    box.direct_hook = hang
    with pytest.raises(SessionStop, match="SIGTERM"):
        load.c10(ctx, ItemResult("c10", ""))
    run_id = box.direct_calls[0]["args"][1]
    assert box.stops == [run_id] and run_id.startswith("c10-")
    assert len(fake.calls) == 1  # the first pair's gateway repetition ran before it


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"cache_salt": "refused", "ok": 0, "statuses": [400] * 3}, "refuses cache_salt"),
        ({"ok": 1, "statuses": [200, 502, 502]}, "direct path is unavailable"),
        ({"new_connections": 3}, "opened 3 connections for 3 streams"),
        ({"min_rtt_read": 0}, "TCP_INFO min_rtt is not readable"),
        ({"bench_drains": False}, "does not keep its connections after [DONE]"),
    ],
)
def test_c10_direct_preflight_fails_before_any_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], message: str
) -> None:
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.preflight.update(change)
    res = run_c10(ctx)
    assert res.status == "FAIL" and any(message in n for n in res.notes), res.notes
    assert fake.calls == [] and box.direct_calls == [] and "attempts" not in res.numbers


def test_c10_preflight_is_never_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 502 in either path's preflight is product behaviour: C10 fails at once, before
    any load (§9 Q11). The old rule tried each path once more and let the second try
    decide."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.preflight.update(ok=2, statuses=[502, 200, 200], cache_salt="unknown")
    res = run_c10(ctx)
    assert res.status == "FAIL" and any("direct path is unavailable" in n for n in res.notes)
    assert len(box.preflight_calls) == 1 and fake.calls == []
    ctx, _, fake, box = setup(tmp_path / "b", monkeypatch)
    box.closed.statuses = [[200, 502, 200], [200, 200, 200]]
    res = run_c10(ctx)
    assert res.status == "FAIL"
    assert any("preflight failed: HTTP [200, 502" in n for n in res.notes), res.notes
    assert len(box.closed.calls) == 1 and fake.calls == []


def test_c10_direct_preflight_is_asked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deterministic failure (more than one connection) is not retried; a refused salt
    is not either."""
    for change in ({"new_connections": 3}, {"cache_salt": "refused", "ok": 0}):
        ctx, _, _, box = setup(tmp_path / str(len(change)), monkeypatch)
        box.preflight.update(change)
        assert run_c10(ctx).status == "FAIL"
        assert len(box.preflight_calls) == 1


def test_c10_paid_preflight_needs_cached_tokens_from_the_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without prompt_tokens_details the prefix-cache rule cannot be applied: a paid C10
    fails before any load; the rehearsal's mock reports none and is not asked."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.preflight["cached_read"] = 0
    res = run_c10(ctx)
    assert res.status == "FAIL" and any("no cached prompt tokens" in n for n in res.notes)
    assert fake.calls == []
    ctx, _, _, box = setup(
        tmp_path / "r", monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no")
    )
    box.preflight["cached_read"] = 0
    assert run_c10(ctx).status == "PASS"


@pytest.mark.parametrize(
    ("profile", "reason"),
    [
        ({"saturated": 2}, "client_saturated_count 2 > 0"),
        ({"lag": 0.080}, "send lag p99 80.0 ms > 50 ms"),
        ({"cpu": [96.0, 97.0, 99.0]}, "the direct generator sat at its CPU limit"),
        ({"loop_lag_p99": 9.0}, "the direct generator's loop lag p99 9.0 ms"),
        ({"cached": None}, "no cached prompt share on the direct path"),
    ],
)
def test_c10_a_direct_generator_that_fell_behind_makes_the_attempt_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: dict[str, Any], reason: str
) -> None:
    """The direct path's own invalid rules: a slow direct generator would make (b)
    easier, so it is never measured as a pass. Both attempts invalid: not measured."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.direct_profiles = [profile]
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "not measured"
    assert [a["verdict"] for a in res.numbers["attempts"]] == ["invalid", "invalid"]
    assert any(reason in n for n in res.notes), res.notes
    assert len(fake.calls) == 6 and len(box.direct_calls) == 6


def test_c10_a_failed_direct_exec_stops_the_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exec that fails (its timeout, the docker CLI) may leave the generator running
    in the container: the driver stops it at once, before the next repetition."""
    ctx, k, _, box = setup(tmp_path, monkeypatch)

    def broken(args: list[str], stdin: str) -> str:
        box.direct_calls.append({"args": args})
        raise TimeoutError("docker exec timed out")

    k.runner.scripts["c10-direct"] = broken
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "not measured"
    assert box.stops == [c["args"][1] for c in box.direct_calls] and len(box.stops) == 6
    assert any("the direct path failed: TimeoutError" in n for n in res.notes), res.notes


@pytest.mark.parametrize(
    ("upstream", "client", "message"),
    [
        (3, 1, "the gateway opened 3 new upstream connections for 3 streams"),
        (1, 3, "the gateway path's client opened 3 connections"),
    ],
)
def test_c10_gateway_preflight_catches_a_gateway_that_does_not_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: int, client: int, message: str
) -> None:
    """Today's gateway (9cf1e8d) opens one upstream connection per stream: caught in
    seconds, before any load, never after a 36-minute attempt."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.preflight_new = upstream
    box.closed.client_new = client
    res = run_c10(ctx)
    assert res.status == "FAIL" and any(message in n for n in res.notes), res.notes
    assert fake.calls == [] and box.direct_calls == []


def test_c10_a_gateway_that_does_not_reuse_under_load_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(r): 30 new upstream connections in a gateway window against the direct path's 2
    is a miss: C10 fails without a re-run."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    box.connect_step = 30
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    first = res.numbers["attempts"][0]
    assert first["gates"]["r"]["pass"] is False
    assert any(m.startswith("connection reuse (rep 0)") for m in first["misses"])
    assert len(res.numbers["attempts"]) == 1


def test_c10_a_gateway_tls_reload_in_a_window_is_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The certificate's expiry jumping up (a reload: a new pool) is the gateway's own
    behaviour under load: a product event, a miss (§9 Q11). PR #73's first rule called it
    invalid and re-ran it."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    # Scrapes: 2 preflight, then the first gateway window (3, 4).
    box.cert_expiry = [86400.0 - i for i in range(3)] + [200000.0] * 100
    box.connect_step = 30
    res = run_c10(ctx)
    (first,) = res.numbers["attempts"]
    assert first["verdict"] == "miss" and res.status == "FAIL"
    assert any("client certificate changed" in r for r in first["product"])


def test_c10_pod_changed_within_the_attempt_is_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, _, box = setup(tmp_path, monkeypatch)
    calls = {"n": 0}

    def swap(data: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:  # after the first repetition the pool names another pod
            k.platform.pools[ctx.model]["replicas"][0]["id"] = "pod2"

    box.direct_hook = swap
    res = run_c10(ctx)
    (first,) = res.numbers["attempts"]
    assert first["verdict"] == "miss"
    assert any("the ready pod changed" in r for r in first["product"])


def test_c10_a_gateway_that_does_not_answer_its_metrics_page_is_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused connection to the gateway's metrics page is the gateway not answering:
    a miss; a client-side read error (OSError in the kit) is invalid instead."""
    import httpx

    ctx, _, _, box = setup(tmp_path, monkeypatch)
    real = load.DEPS.metrics

    def metrics(url: str) -> str:
        if box.scrapes >= 2:
            box.scrapes += 1
            raise httpx.ConnectError("refused")
        return real(url)  # type: ignore[no-any-return]

    monkeypatch.setattr(load.DEPS, "metrics", metrics)
    res = run_c10(ctx)
    (first,) = res.numbers["attempts"]
    assert first["verdict"] == "miss"
    assert any("did not answer its metrics page" in p for p in first["product"])


def test_c10_a_failed_direct_script_is_invalid_and_reports_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k, _, _ = setup(tmp_path, monkeypatch)
    k.runner.scripts["c10-direct"] = lambda args, stdin: "not json\n"
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "not measured"
    assert any("the direct path failed" in n for n in res.notes)
    assert TOKEN not in json.dumps(res.numbers, default=str)


def test_c10_refuses_a_set_at_another_rate_than_the_lab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    write_set(Path(ctx.args.requests_dir), "8b", rate=3.0)
    res = run_c10(ctx)
    assert res.status == "FAIL" and "not the Lab row's" in res.notes[0]
    assert fake.calls == [] and box.preflight_calls == []


def test_c10_rehearsal_runs_one_pair_at_the_8bs_rate_and_window_on_the_mock_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3 step 1, §5 "The rehearsal's C10": one pair of the 8B set's rep 2 at the set's own
    rate and window, through the paid C10's client program, records, (b) and c2, with the
    mock engine at the 8B's C10 shape for C10 only; (b) and c2 recorded with their inputs,
    not gated; no Lab."""
    ctx, _, fake, box = setup(
        tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no")
    )
    box.direct_profiles = [{"ttft": 0.1}]  # (b) misses by far, but is recorded only
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    assert res.numbers["lab"] is None and res.numbers["rate_req_s"] == pytest.approx(RATE_8B)
    assert res.numbers["window"] == {
        "duration_s": 10.0, "warmup_s": 2.0, "drain_timeout_s": 2.0, "repetitions": 1,
    }  # fmt: skip
    assert len(fake.calls) == 1 and len(box.direct_calls) == 1
    attempt = res.numbers["attempts"][0]
    assert attempt["order"] == [f"gateway {load.REHEARSAL_REP}", f"direct {load.REHEARSAL_REP}"]
    assert attempt["gates"]["b"]["gated"] is False and attempt["gates"]["b"]["pass"] is False
    # The report never says "pass" for a check the rehearsal did not make or gate.
    assert attempt["rules"] == {
        "c": judge.LAB_NOT_COMPARED,
        "r": "pass",
        "a": judge.LAB_NOT_COMPARED,
        "b": judge.NOT_GATED,
        "c2": judge.NOT_GATED,
    }
    # Both paths send rep 2 itself: its arrivals and requests, at the set's window.
    rset = m4_requests.load_set(Path(ctx.args.requests_dir), "8b")
    rep2 = next(r for r in rset.reps if r.rep == load.REHEARSAL_REP)
    call, d = fake.calls[0], box.direct_calls[0]["data"]
    assert (call["duration_s"], call["warmup_s"], call["drain_timeout_s"]) == (10.0, 2.0, 2.0)
    assert call["arrivals"] == d["arrivals"] == [float(a) for a in rep2.arrivals]
    assert call["request_ids"] == [q.request_id for q in rep2.requests]
    assert call["load_value"] == pytest.approx(RATE_8B)
    reh = res.numbers["rehearsal"]
    assert reh["acceptance_peak_mem_bytes"] == 300 * 2**20
    assert reh["box_mem_available_min_kb"] == 1_500_000
    assert "bounds" not in attempt
    # (b) and c2 with their inputs: per repetition and combined, recorded, not gated.
    forms = reh["c10_forms"]
    assert forms == attempt["forms"] and forms["gated"] is False
    assert forms["label"] == judge.NOT_GATED and forms["budget_ms"] == 10.0
    assert forms["b"]["gateway_ttft_p95_ms"] == pytest.approx(300.0)
    assert forms["b"]["direct_ttft_p95_ms"] == pytest.approx(100.0)
    assert forms["b"]["diff_ms"] == pytest.approx(200.0) and forms["b"]["label"] == judge.NOT_GATED
    assert forms["c2"]["gateway_out_of_pod_p95_ms"] == pytest.approx(5.0)
    assert forms["c2"]["direct_out_of_pod_p95_ms"] == pytest.approx(3.5)
    assert forms["c2"]["diff_ms"] == pytest.approx(1.5) and forms["c2"]["label"] == judge.NOT_GATED
    rep_no = str(load.REHEARSAL_REP)
    g_rep, d_rep = forms["reps"]["gateway"][rep_no], forms["reps"]["direct"][rep_no]
    assert g_rep["ttft_p95_ms"] == pytest.approx(300.0)
    assert g_rep["out_of_pod"]["population"] == g_rep["out_of_pod"]["joined"] > 0
    assert d_rep["out_of_pod"]["missing"] == 0 and d_rep["out_of_pod"]["p95_ms"] == 3.5
    assert forms["c2_pooled"]["gated"] is False
    assert forms["a"] == forms["c"] == judge.LAB_NOT_COMPARED
    # Which attempt the forms come from, and its verdict, next to them.
    assert forms["attempt"] == 0 and forms["verdict"] == attempt["verdict"] == "pass"
    assert forms["invalid_reasons"] == attempt["invalid_reasons"] == []
    # Each repetition's like-for-like inputs, and what the paid guards would have said.
    assert g_rep["loop_lag_p99_ms"] is not None and "cached_prompt_fraction" in g_rep
    lfl = forms["like_for_like"]
    assert lfl["applied"] is False and [p["rep"] for p in lfl["pairs"]] == [load.REHEARSAL_REP]
    assert lfl["pairs"][0]["b_easier"] == lfl["pairs"][0]["b_invalid"] == []
    # The mock engine: the 8B's C10 shape before the preflights, again at each
    # repetition's start (its step clock per repetition), read at each one's end, back as
    # it was after.
    shape, read = ("pod1", load.C10_MOCK_SHAPE), ("pod1", None)
    assert box.mock.calls == [shape, shape, read, shape, read, ("pod1", MOCK_DEFAULT_TIMING)]
    assert box.mock.timing == MOCK_DEFAULT_TIMING
    assert g_rep["mock_clock"] == d_rep["mock_clock"] == {"shape_held": True, "clock": MOCK_CLOCK}
    me = res.numbers["mock_engine"]
    assert me["shape"] == me["timing"] == load.C10_MOCK_SHAPE and me["engines"] == 1
    assert me["previous"] == MOCK_DEFAULT_TIMING and me["restored"] is True
    assert me["clock"] == MOCK_CLOCK


def test_c10_rehearsal_repetition_without_the_mock_shape_makes_the_attempt_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repetition over which the mock engine did not keep the 8B's C10 shape (here: the
    engine is back at its default timing when read at the gateway repetition's end) did
    not measure the rehearsal's load: the attempt is invalid (re-run once), never a pass,
    and the forms say which attempt they come from."""
    ctx, _, fake, box = setup(
        tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no")
    )
    box.mock.lose_on_reads = {1}
    res = run_c10(ctx)
    attempts = res.numbers["attempts"]
    assert [a["verdict"] for a in attempts] == ["invalid", "pass"], attempts[0]["invalid_reasons"]
    reasons = attempts[0]["invalid_reasons"]
    assert any("mock engine's 8B C10 shape was not confirmed" in r for r in reasons), reasons
    first = {r["path"]: r["mock_clock"] for r in attempts[0]["reps"]}
    assert first["gateway"]["shape_held"] is False and first["direct"]["shape_held"] is True
    assert attempts[0]["forms"]["attempt"] == 0 and attempts[0]["forms"]["verdict"] == "invalid"
    forms = res.numbers["rehearsal"]["c10_forms"]
    assert forms["attempt"] == 1 and forms["verdict"] == "pass"
    assert res.status == "PASS" and len(fake.calls) == 2


def test_c10_rehearsal_mock_engine_unreachable_mid_c10_is_never_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mock engine found at C10's start and gone at every repetition: every attempt is
    invalid and C10 is not measured, never a pass."""
    ctx, k, _, box = setup(tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no"))
    inner = box.mock

    def gone_after_first(args: list[str], stdin: str) -> str:
        out = inner(args, stdin)
        return out if len(inner.calls) == 1 else json.dumps({"engines": 0}) + "\n"

    k.runner.scripts["mock-timing"] = gone_after_first
    res = run_c10(ctx)
    attempts = res.numbers["attempts"]
    assert [a["verdict"] for a in attempts] == ["invalid", "invalid"]
    assert res.status == "FAIL" and res.numbers["verdict"] == "not measured"
    assert all(not r["mock_clock"]["shape_held"] for a in attempts for r in a["reps"])


def test_c10_rehearsal_mock_shape_set_before_the_preflights_and_restored_on_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shape is set before any C10 request (the preflights included) and put back
    whatever the outcome: here a preflight that fails C10."""
    ctx, _, fake, box = setup(
        tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no")
    )
    seen: list[dict[str, Any]] = []

    class Spy(FakeGatewayPreflight):
        def __call__(self, args: list[str], data: dict[str, Any]) -> str:
            seen.append(dict(box.mock.timing))
            return super().__call__(args, data)

    box.closed = Spy(client_new=3)  # the gateway path's preflight fails C10
    res = run_c10(ctx)
    assert res.status == "FAIL" and fake.calls == []
    assert seen == [load.C10_MOCK_SHAPE]
    assert [c[1] for c in box.mock.calls] == [load.C10_MOCK_SHAPE, MOCK_DEFAULT_TIMING]
    assert res.numbers["mock_engine"]["restored"] is True


@pytest.mark.parametrize(
    ("change", "message"),
    [({"engines": 0}, "has 0 mock engines"), ({"take": False}, "did not take")],
)
def test_c10_rehearsal_without_the_mock_shape_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], message: str
) -> None:
    """An engine not found (or two), or one that did not take the shape: C10 fails before
    any load, never a pass on the mock's other timing; an engine that answered gets its
    timing back."""
    ctx, _, fake, box = setup(
        tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no")
    )
    for k, v in change.items():
        setattr(box.mock, k, v)
    res = run_c10(ctx)
    assert res.status == "FAIL" and any(message in n for n in res.notes), res.notes
    assert any("C10 not measured" in n for n in res.notes)
    assert fake.calls == [] and box.direct_calls == [] and box.preflight_calls == []
    restores = 0 if change.get("engines") == 0 else 1
    assert len(box.mock.calls) == 1 + restores


def test_a_paid_c10_never_touches_a_mock_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    res = run_c10(ctx)
    assert res.status == "PASS" and "mock_engine" not in res.numbers
    assert box.mock.calls == [] and "c10_forms" not in json.dumps(res.numbers)


def test_c10_rehearsal_gates_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _, box = setup(tmp_path, monkeypatch, phase="rehearse", lab_root=str(tmp_path / "no"))
    box.connect_step = 40
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"


def test_c10_records_the_gateways_log_split_when_its_release_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    # The window opens at the client's t0 (its start lead after the kit's clock) + warm-up.
    base = load.dt.datetime(2026, 12, 7, 12, 0, 5, tzinfo=load.dt.UTC) + load.dt.timedelta(
        seconds=load.GATEWAY_START_LEAD_S
    )
    lines = []
    for i in range(20):
        doc = {
            "ts": (base + load.dt.timedelta(seconds=i * 0.2)).isoformat(timespec="milliseconds"),
            "msg": "request", "model": MODEL_OF["8b"], "stream": True, "status": 200,
            "latency_ms": 900.0, "ttft_ms": 250.0 + i, "org_id": "org-secret-1",
            "request_id": "req-secret-1", "upstream_headers_ms": 40.0 + i,
            "upstream_first_byte_ms": 41.0 + i, "upstream_new_connection": i == 0,
        }  # fmt: skip
        lines.append(json.dumps(doc))
    box.log_lines = lines
    box.auto_log = False  # only these lines (rule c2 then has none to join: not run)
    res = run_c10(ctx)
    gw = next(r for r in res.numbers["attempts"][0]["reps"] if r["path"] == "gateway")
    log = gw["upstream_timing"]["log"]
    assert log["requests"] == 20 and log["upstream_new_connection"] == 1
    assert log["upstream_headers_ms"]["p50"] == pytest.approx(49.5)
    assert log["pre_dispatch_ms"] == "not available"
    text = json.dumps(res.numbers, default=str)
    assert "org-secret-1" not in text and "req-secret-1" not in text
    # Without `docker logs` from the first repetition on (or before the release that logs
    # the split): not available, and rule c2 cannot join a request to its pod round trip:
    # C10 is not run (never a pass; before rule c2 this passed). Without it already at
    # the preflight, C10 fails before any load (test_devstack_m4_load_c10_client.py).
    ctx, _, fake, box = setup(tmp_path / "b", monkeypatch)
    fake.hook = lambda data: setattr(box, "log_lines", None)
    res = run_c10(ctx)
    gw = next(r for r in res.numbers["attempts"][0]["reps"] if r["path"] == "gateway")
    assert gw["upstream_timing"]["log"] == "not available"
    assert res.status == "NOT RUN" and res.numbers["verdict"] == judge.NOT_RUN
    oop = gw["out_of_pod"]
    assert oop["missing_by_reason"] == {"not in the gateway's log": oop["population"]}
    assert oop["population"] > 0 and oop["joined"] == 0


def test_c0_refuses_a_set_without_max_tokens(tmp_path: Path) -> None:
    req = PreparedRequest("x", "chat", {"messages": []})
    assert not load.has_max_tokens(req)
    assert load.has_max_tokens(PreparedRequest("x", "chat", {"max_completion_tokens": 5}))
    assert not load.has_max_tokens(
        PreparedRequest("x", "completions", {"max_completion_tokens": 5})
    )


# ---------------------------------------------------------------------------- the driver


def test_role_of_reads_the_drivers_container_by_its_box_name() -> None:
    """On the box the driver runs as `<project>-m4-acceptance` (`loom-deploy acceptance
    --driver m4`): the old match (`-acceptance-`) never saw it, so every sample lacked the
    acceptance container and every C10 attempt was invalid."""
    from loom_devstack import deploy

    assert deploy.m4_container() == "loom-m4-acceptance"
    assert load.role_of(deploy.m4_container()) == "acceptance"
    assert load.role_of("loom-acceptance-run-1a2b") == "acceptance"  # a plain compose run
    assert load.role_of("loom-gateway-1") == "gateway"
    assert load.role_of("loom-poolmgr-1") == "poolmgr"
    assert load.role_of("loom-web-1") is None
    obs = load.Observation(planned_samples=1)
    obs.samples = [{"loom-gateway-1": {"cpu_pct": 5.0}, "loom-m4-acceptance": {"cpu_pct": 9.0}}]
    obs.sample_at = [0.0]
    assert load.stats_missing(obs) == []


def test_c10_local_measures_the_drivers_own_cpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rehearse --local`: the driver runs on the host, the dev stack has no acceptance
    container; each sample holds the driver process's own CPU under the acceptance role,
    so §5's rule and the completeness rule are measured, not dropped."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    ctx.args.local = True
    only_gw = "\n".join(ln for ln in stats_lines().splitlines() if "acceptance" not in ln)
    box.stats = [only_gw + "\n"]
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "pass", res.notes
    name = load.local_driver_name(ctx)
    assert load.role_of(name) == "acceptance"
    reps = [r for r in res.numbers["attempts"][0]["reps"] if r["path"] == "gateway"]
    assert reps and all(name in r["cpu"] for r in reps)


def test_c10_local_driver_at_its_cpu_limit_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver's process busy a whole core (CPU time moving as fast as the wall clock):
    the acceptance rule (95% x 3 samples) makes the attempt invalid, as on the box."""
    clock = {"t": 0.0}

    def busy() -> tuple[float, float]:
        clock["t"] += 1.0
        return clock["t"], clock["t"]

    monkeypatch.setattr(load, "_process_clock", busy)
    obs = load.Observation()
    ctx, _, _, _ = setup(tmp_path, monkeypatch)
    ctx.args.local = True
    load._driver_cpu(obs)
    for _ in range(3):
        load._sample(ctx, obs)
    name = load.local_driver_name(ctx)
    values = [s[name]["cpu_pct"] for s in obs.samples]
    assert values == [100.0, 100.0, 100.0]
    assert load.at_cpu_limit(values)
    # Without --local no such entry: the box's container stands for the driver.
    ctx.args.local = False
    obs2 = load.Observation()
    load._sample(ctx, obs2)
    assert name not in obs2.samples[0]
