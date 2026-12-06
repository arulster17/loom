import csv
import io

import pytest

from loom_bench.cost import NA_PREFILL_SATURATED, CostAllocation, PriceColumn
from loom_bench.report.analyze import (
    ColdStartStat,
    Quality,
    TaskQuality,
    analyze_runs,
    default_price_resolver,
    with_quality,
)
from loom_bench.report.format import UNBRACKETED_NOTE
from loom_bench.report.leaderboard import (
    CSV_COLUMNS,
    RowStatus,
    build_leaderboard,
    cold_text,
    headline_row,
    md_headers,
    no_headline_reason,
    quality_text,
    render_csv,
    render_html,
    render_markdown,
)

from .factories import (
    REVIEW_DIVERGENCE,
    SLO,
    TTFT_SGLANG,
    assert_self_contained,
    eval_row,
    gate_row,
    legacy_pass_over_absolute_details,
    legacy_review_details,
    make_runs,
    measured_details,
    review_details,
    signoff_for,
)


@pytest.fixture(scope="module")
def results(all_runs, price_book):
    single = make_runs(
        "sglang-1rep", engine="sglang", ttft=TTFT_SGLANG, reps=(1,), latency_scale=0.5
    )
    out = analyze_runs(
        [*all_runs, *single],
        slo=SLO,
        allocation=CostAllocation.all_output(),
        price_resolver=default_price_resolver(price_book),
    )
    h = {r.name: r.config_hash for r in out}
    evals = [
        eval_row(h["vllm-bf16"], "gsm8k", 0.80),
        eval_row(h["sglang-bf16"], "gsm8k", 0.79),
        eval_row(h["vllm-awq"], "gsm8k", 0.70),
    ]
    gates = [
        gate_row(h["vllm-bf16"], h["sglang-bf16"], "pass", measured_details({"gsm8k": "pass"})),
        gate_row(h["vllm-bf16"], h["vllm-awq"], "fail"),
    ]
    return with_quality(out, evals, gates, signoffs=[])


@pytest.fixture(scope="module")
def report(results, price_book):
    sglang = next(r for r in results if r.name == "sglang-bf16")
    cold = {sglang.config_hash: ColdStartStat(median_s=95.4, n=3)}
    return build_leaderboard(results, cold_starts=cold, price_book=price_book)


def test_one_board_per_model_and_workload(report):
    (board,) = report.boards
    assert board.model == "Qwen/Qwen3-8B"
    assert board.workload == "chat"
    assert board.content.value == "realistic"


def test_ranking_cheapest_first_then_gate_failed_then_untrusted(report):
    rows = report.boards[0].rows
    assert report.boards[0].price_columns == [PriceColumn.SPOT, PriceColumn.AS_RUN]
    assert [(r.rank, r.result.name, r.status) for r in rows] == [
        (1, "sglang-bf16", RowStatus.RANKED),
        (2, "vllm-bf16", RowStatus.RANKED),
        (None, "vllm-awq", RowStatus.GATE_FAILED),
        (None, "sglang-1rep", RowStatus.UNTRUSTED),
    ]
    # the gated and untrusted rows are cheaper than the leader, and still not ranked
    leader_cost = rows[0].result.cost.output_per_mtok.value
    assert rows[2].result.cost.output_per_mtok.value < leader_cost
    assert rows[3].result.cost.output_per_mtok.value < leader_cost


def test_recommendations_are_generated_from_numbers(report):
    recs = {r.result.name: r.recommendation for r in report.boards[0].rows}
    assert recs["sglang-bf16"] == (
        "Cheapest at SLO; 33% cheaper than vllm-bf16; passed the quality gate vs "
        "BF16 (AWS g6e.xlarge)"
    )
    assert recs["vllm-bf16"] == (
        "50% more expensive than sglang-bf16 at SLO; 14% lower p95 TTFT at goodput; "
        "quality baseline"
    )
    assert recs["vllm-awq"] == (
        "Not ranked: failed the quality gate vs BF16 (AWS g6e.xlarge) (worst: gsm8k -0.100); "
        "would be 25% cheaper than sglang-bf16"
    )
    assert recs["sglang-1rep"] == (
        "Not ranked: untrusted (goodput not bracketed, single repetition); rerun before "
        "relying on it; would be 26% cheaper than sglang-bf16"
    )


def test_single_ranked_and_no_cost_recommendations(price_book):
    results = analyze_runs(
        [*make_runs("only"), *make_runs("slow", latency_scale=10)],
        slo=SLO,
        allocation=CostAllocation.all_output(),
        price_resolver=default_price_resolver(price_book),
    )
    rows = build_leaderboard(results).boards[0].rows
    assert [(r.result.name, r.status) for r in rows] == [
        ("only", RowStatus.RANKED),
        ("slow", RowStatus.NO_COST),
    ]
    assert rows[0].recommendation == "Only ranked config at SLO; quality not evaluated"
    assert rows[1].recommendation == (
        "No cost at SLO: no tested load met the SLO; test lower loads"
    )


def test_scores_without_a_gate_are_shown_not_hidden(price_book):
    # A single-config experiment (the 70B) evaluates quality but has nothing to gate
    # against; its scores used to be reported as "not evaluated".
    (result,) = analyze_runs(
        make_runs("only"),
        slo=SLO,
        allocation=CostAllocation.all_output(),
        price_resolver=default_price_resolver(price_book),
    )
    tasks = [
        TaskQuality(
            task=t,
            task_version="1",
            n=n,
            score=s,
            ci_low=None,
            ci_high=None,
            baseline_score=None,
            delta=None,
        )
        for t, n, s in [("gsm8k", 1319, 0.9553), ("tool_calling", 60, 0.45)]
    ]
    scored = result.model_copy(
        update={"quality": Quality(gate=None, baseline_config_hash=None, tasks=tasks)}
    )
    assert quality_text(scored) == "no gate · gsm8k 0.955, tool_calling 0.450"
    (row,) = build_leaderboard([scored]).boards[0].rows
    assert row.recommendation == "Only ranked config at SLO; quality scored, not gated"
    assert quality_text(result) == "not evaluated"


def test_scores_without_a_gate_show_strict_tool_calling_beside_the_headline(price_book):
    (result,) = analyze_runs(
        make_runs("only"),
        slo=SLO,
        allocation=CostAllocation.all_output(),
        price_resolver=default_price_resolver(price_book),
    )
    evals = [
        eval_row(result.config_hash, "tool_calling_strict", 0.95),
        eval_row(result.config_hash, "gsm8k", 0.9553),
        eval_row(result.config_hash, "tool_calling", 0.45),
    ]
    (scored,) = with_quality([result], evals, [], signoffs=[])
    assert quality_text(scored) == (
        "no gate · gsm8k 0.955, tool_calling 0.450, tool_calling_strict 0.950"
    )
    md = render_markdown(build_leaderboard([scored]))
    assert "tool_calling 0.450, tool_calling_strict 0.950" in md


def test_markdown_table_and_footer(report, price_book):
    md = render_markdown(report)
    assert "| " + " | ".join(md_headers(report.boards[0])) + " |" in md
    assert (
        "| $/1M in at SLO (measured split) | $/1M out at SLO (measured split) | "
        "$/1M blended at this mix | Rank key: $/1M out at SLO, on-demand (all_output) | "
        "$/1M out at SLO, spot | $/1M out at SLO, as run | Goodput out tok/s per replica"
    ) in md
    row = next(line for line in md.splitlines() if line.startswith("| 1 |"))
    cells = [c.strip() for c in row.strip("|").split(" | ")]
    assert cells[1].startswith("**sglang-bf16**<br>sglang 0.5.21 · BF16 weights · 1×L40S")
    # this fixture's ~0.35 s TTFT at 6 req/s puts two requests in prefill: no split
    assert cells[2] == cells[3] == f"n/a ({NA_PREFILL_SATURATED})"
    assert cells[4] == "$0.2906 [0.2834, 0.2979]"  # blended: 1 / (600 + 1200 tok/s)
    assert cells[5] == "$0.8717 [0.8503, 0.8936]"  # rank key: on-demand, 200 GB included
    assert cells[6] == "$0.8613 [0.8402, 0.8830]"  # spot from the price book
    assert cells[7] == "$0.8717 [0.8503, 0.8936]"  # as run: an on-demand host
    assert cells[8] == "600.0 [585.3, 615.1]"  # geometric mean, log-t CI
    assert cells[10] == "6 req/s (fails at 8)"
    assert cells[11] == "413 [393, 434] ms"
    assert cells[13] == "800.0 [780.4, 820.2] at 8 req/s"
    assert cells[14] == "-0.010 (gsm8k) · pass"
    assert cells[15] == "95 s (median of 3)"
    assert "- sglang-1rep: load 2 req/s: 1 completed repetition; no confidence interval" in md
    for needle in (
        "## Methodology and provenance",
        "- **SLO:** TTFT p95 ≤ 600 ms, TPOT p95 ≤ 60 ms, error rate ≤ 1.00%",
        "- **Load generation:** open loop",
        "- **Content:** realistic",
        "- **Dataset:** ShareGPT_V3 (license: apache-2.0)",
        "- **Repetitions:** 1–3 per load point",
        "two-sided 95% Student-t interval",
        "the value shown is the geometric mean",
        "  - latency percentiles and means (ms): geometric mean, Student-t interval on the "
        "log scale (log_t)",
        "  - error rate, SLO attainment, cache fractions and hit rates: arithmetic mean of "
        "per-run proportions, Student-t interval clipped to [0, 1] (t_clipped)",
        "- **Cost allocation (ranking):** all_output",
        "- **Input/output split (headline):** Headline $/1M input and $/1M output use the "
        "prefill_time split",
        f"- **Price book last checked:** {price_book.last_checked.isoformat()}",
        "aws/us-east-1 g6e.xlarge + 200 GB EBS gp3 volume, from the price book: on-demand "
        "$1.8829/h; spot $1.8605/h; committed 1y n/a",
        "the spot price is an indicative average and moves hourly",
        "As run: $1.7219/h, spot host: spot $1.700000/h observed at launch in us-east-1a "
        "(2026-10-01T00:00:00+00:00) + 200 GB EBS gp3 volume",
        "As run: $1.8829/h, on_demand host: price-book on-demand price + 200 GB EBS gp3 volume",
        "commit `0123456789abcdef0123456789abcdef01234567`",
        "digest `sha256:8a8a",
        "Qwen/Qwen3-8B @ b968826d9c46dd6066d109eabc6255188de91218",
        "CUDA 13.0, driver 580.65",
    ):
        assert needle in md, needle
    for row in report.boards[0].rows:
        assert f"`bench reproduce {row.result.reproduce_run_id()}`" in md


def test_csv_has_integer_micros_and_formatted_usd(report):
    text = render_csv(report)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert list(rows[0]) == CSV_COLUMNS
    assert [r["config"] for r in rows] == ["sglang-bf16", "vllm-bf16", "vllm-awq", "sglang-1rep"]
    first = rows[0]
    micros = int(first["on_demand_output_per_mtok_micros"])
    assert first["on_demand_output_per_mtok_usd"] == f"${micros / 1e6:.6f}"
    assert (
        int(first["on_demand_output_per_mtok_lo_micros"])
        < micros
        < int(first["on_demand_output_per_mtok_hi_micros"])
    )
    assert first["on_demand_input_per_mtok_micros"] == ""
    assert first["on_demand_input_per_mtok_na_reason"] == "all cost allocated to output"
    assert first["on_demand_output_per_mtok_na_reason"] == ""
    assert first["goodput_output_tok_s_ci_method"] == "log_t"
    assert first["on_demand_hourly_micros"] == "1882918"
    assert first["on_demand_hourly_usd"] == "$1.882918"
    assert first["spot_hourly_micros"] == "1860518"
    assert first["committed_1y_hourly_micros"] == ""
    assert first["committed_1y_output_per_mtok_micros"] == ""
    assert first["as_run_hourly_micros"] == "1882918"
    assert rows[2]["as_run_hourly_micros"] == "1721918"  # vllm-awq ran on spot
    assert int(rows[2]["as_run_output_per_mtok_micros"]) < int(
        rows[2]["on_demand_output_per_mtok_micros"]
    )
    assert first["storage_gb"] == "200"
    assert first["as_run_price_basis"].startswith("$1.8829/h, on_demand host")
    assert (
        first["rank"] == "1"
        and rows[2]["rank"] == ""
        and rows[2]["status"] == "quality gate failed"
    )
    assert first["quality_gate"] == "pass" and rows[2]["quality_gate"] == "fail"
    assert first["cold_start_median_s"] == "95.4"
    assert first["goodput_load"] == "6.0" and first["first_failing_load"] == "8.0"
    assert first["trusted"] == "True" and rows[3]["trusted"] == "False"
    assert first["reproduce_command"].startswith("bench reproduce ")
    assert first["slo"] == "TTFT p95 ≤ 600 ms, TPOT p95 ≤ 60 ms, error rate ≤ 1.00%"
    assert first["price_last_checked"] == "2026-10-04"
    assert first["dataset"] == "ShareGPT_V3 (license: apache-2.0)"
    assert len(first["provenance_digests"].split()) == 12


ALLOWED_URL_PREFIXES = (
    "https://b0.p.awsstatic.com/pricing/",
    "https://aws.amazon.com/ebs/pricing/",
    "https://instances.vantage.sh/",
    "https://huggingface.co/datasets/",
)


def test_html_is_self_contained_with_dark_mode(report):
    html = render_html(report)
    assert_self_contained(html, ALLOWED_URL_PREFIXES)
    assert "@media (prefers-color-scheme: dark)" in html
    assert "<title>Loom leaderboard: cost at SLO</title>" in html
    assert '<span class="badge gate_failed">quality gate failed</span>' in html
    assert "Cheapest at SLO; 33% cheaper than vllm-bf16" in html
    assert "Methodology and provenance" in html
    for row in report.boards[0].rows:
        assert f"<code>bench reproduce {row.result.reproduce_run_id()}</code>" in html


def _review_board(results, price_book, details, *, signed=False):
    h = {r.name: r.config_hash for r in results}
    review = gate_row(h["vllm-bf16"], h["sglang-bf16"], "review", details)
    gates = [review, gate_row(h["vllm-bf16"], h["vllm-awq"], "fail")]
    evals = [eval_row(h["vllm-bf16"], "gsm8k", 0.80), eval_row(h["sglang-bf16"], "gsm8k", 0.80)]
    signoffs = [signoff_for(review, "sglang-bf16")] if signed else []
    report = build_leaderboard(
        with_quality(results, evals, gates, signoffs=signoffs), price_book=price_book
    )
    return report, {r.result.name: r for r in report.boards[0].rows}


def test_an_unsigned_review_is_not_ranked_or_quoted(results, price_book):
    # Until 2026-12-05 a review ranked like a pass (rank 1 here). "Old limits, and
    # REVIEW blocks" (the user): unranked and never quoted until the user signs it off.
    report, rows = _review_board(results, price_book, review_details())
    sglang = rows["sglang-bf16"]
    assert sglang.result.quality.gate == "review" and sglang.result.quality.signoff is None
    assert (sglang.rank, sglang.status) == (None, RowStatus.QUALITY_UNVERIFIED)
    assert sglang.recommendation.startswith(
        f"Not ranked: quality needs review vs BF16 (AWS g6e.xlarge) ({REVIEW_DIVERGENCE}); "
        "not ranked or quoted until the user signs it off (bench/quality-signoffs.yaml)"
    )
    board = report.boards[0]
    head = headline_row(board.rows)
    assert head is not None and head.result.name != "sglang-bf16"
    assert headline_row([sglang]) is None
    assert (
        "sglang-bf16: quality needs review vs BF16 (AWS g6e.xlarge), not signed off by the user"
        in (no_headline_reason([sglang]))
    )
    assert "+0.000 (gsm8k) · needs review" in render_markdown(report)
    assert '<span class="badge review">needs review</span>' in render_html(report)
    csv_rows = {r["config"]: r for r in csv.DictReader(io.StringIO(render_csv(report)))}
    assert csv_rows["sglang-bf16"]["quality_gate"] == "review"
    assert csv_rows["sglang-bf16"]["quality_divergence"] == REVIEW_DIVERGENCE
    assert csv_rows["vllm-awq"]["quality_divergence"] == ""


def test_a_review_the_user_signed_off_is_ranked_with_their_words(results, price_book):
    report, rows = _review_board(results, price_book, review_details(), signed=True)
    sglang = rows["sglang-bf16"]
    assert (sglang.rank, sglang.status) == (1, RowStatus.RANKED)
    assert sglang.recommendation.endswith(
        f"quality needs review vs BF16 (AWS g6e.xlarge) ({REVIEW_DIVERGENCE}), signed off "
        'by the user on 2026-12-05: "ok to rank sglang-bf16"'
    )
    assert headline_row(report.boards[0].rows) is sglang


def test_a_signoff_naming_another_config_is_refused(results, price_book):
    # The user signs off a config by name: words naming vllm-awq never rank sglang-bf16,
    # even with sglang-bf16's hashes and decision pinned.
    h = {r.name: r.config_hash for r in results}
    review = gate_row(h["vllm-bf16"], h["sglang-bf16"], "review", review_details())
    misnamed = signoff_for(review, "vllm-awq")
    with pytest.raises(ValueError, match="is 'sglang-bf16' here, not 'vllm-awq'"):
        with_quality(results, [], [review], signoffs=[misnamed])


def test_a_signoff_cannot_rank_a_decision_stored_under_the_old_rule(results, price_book):
    # Every REVIEW stored under 5dc44a8 was past the hard limits: it stands as a fail,
    # and a sign-off naming it is refused rather than ranking it.
    _, rows = _review_board(results, price_book, legacy_review_details())
    assert rows["sglang-bf16"].status is RowStatus.GATE_FAILED
    assert rows["sglang-bf16"].result.quality.gate == "fail"
    with pytest.raises(ValueError, match="which is fail, not review"):
        _review_board(results, price_book, legacy_review_details(), signed=True)


def test_a_legacy_pass_past_the_hard_limits_is_not_ranked(results, price_book):
    h = {r.name: r.config_hash for r in results}
    gates = [
        gate_row(h["vllm-bf16"], h["sglang-bf16"], "pass", legacy_pass_over_absolute_details())
    ]
    report = build_leaderboard(with_quality(results, [], gates, signoffs=[]), price_book=price_book)
    sglang = next(r for r in report.boards[0].rows if r.result.name == "sglang-bf16")
    assert sglang.status is RowStatus.GATE_FAILED and sglang.rank is None


def test_a_reference_not_at_bf16_is_not_ranked(results, price_book):
    # vllm-awq (AWQ weights) as a gate's reference: nothing checked its quality.
    h = {r.name: r.config_hash for r in results}
    gates = [gate_row(h["vllm-awq"], h["sglang-bf16"], "pass")]
    report = build_leaderboard(with_quality(results, [], gates, signoffs=[]), price_book=price_book)
    awq = next(r for r in report.boards[0].rows if r.result.name == "vllm-awq")
    assert awq.result.quality.gate == "baseline"
    assert awq.status is RowStatus.QUALITY_UNVERIFIED and awq.rank is None
    assert "the gate's reference at AWQ, not BF16" in awq.recommendation


def test_html_escapes_untrusted_text(results, price_book):
    hostile = results[0].model_copy(update={"display_name": "<script>x</script>"})
    html = render_html(build_leaderboard([hostile], price_book=price_book))
    assert "<script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html


def test_unallocated_price_is_na_not_zero(report):
    md = render_markdown(report)
    row = next(line for line in md.splitlines() if line.startswith("| 1 |"))
    cells = [c.strip() for c in row.strip("|").split(" | ")]
    # a split that does not apply reads n/a with its reason, never $0
    assert cells[2] == f"n/a ({NA_PREFILL_SATURATED})"
    assert "$0.0000" not in md
    html = render_html(report)
    assert f'n/a<span class="ci">{NA_PREFILL_SATURATED}</span>' in html
    # the CSV keeps the declared allocation's columns, n/a input included
    first = next(csv.DictReader(io.StringIO(render_csv(report))))
    assert first["on_demand_input_per_mtok_na_reason"] == "all cost allocated to output"
    assert "$0.0000" not in html


def test_all_input_ranks_by_input_cost(all_runs, price_book):
    results = analyze_runs(
        all_runs,
        slo=SLO,
        allocation=CostAllocation.all_input(),
        price_resolver=default_price_resolver(price_book),
    )
    rows = build_leaderboard(results).boards[0].rows
    ranked = [r for r in rows if r.status is RowStatus.RANKED]
    # vllm-awq is cheapest, but AWQ weights no gate has checked are not ranked
    assert [r.result.name for r in ranked] == ["sglang-bf16", "vllm-bf16"]
    awq = next(r for r in rows if r.result.name == "vllm-awq")
    assert awq.status is RowStatus.QUALITY_UNVERIFIED
    assert all(r.result.cost.output_per_mtok.na_reason for r in rows)
    costs = [r.result.cost.input_per_mtok.value for r in ranked]
    assert costs == sorted(costs)


def test_unbracketed_goodput_is_marked_and_explained_once(report):
    md = render_markdown(report)
    rows = {
        cells[1].split("**")[1]: cells
        for line in md.splitlines()
        if line.startswith("| ") and "**" in line
        for cells in [[c.strip() for c in line.strip("|").split(" | ")]]
    }
    assert rows["sglang-bf16"][10] == "6 req/s (fails at 8)"  # bracketed: 8 failed
    # every tested load met the SLO; its [8, ∞) bracket overlaps vllm-awq's [8, 10)
    assert rows["sglang-1rep"][10] == "≥8 req/s (none failed); tied with vllm-awq"
    assert md.count(UNBRACKETED_NOTE) == 1
    assert render_html(report).count(UNBRACKETED_NOTE) == 1


def test_cold_start_keeps_two_significant_figures():
    assert cold_text(ColdStartStat(median_s=0.23, n=1)) == "0.23 s (median of 1)"
    assert cold_text(ColdStartStat(median_s=1.3282, n=2)) == "1.3 s (median of 2)"
    assert cold_text(ColdStartStat(median_s=95.4, n=3)) == "95 s (median of 3)"
    assert cold_text(ColdStartStat(median_s=123.4, n=1)) == "123 s (median of 1)"


def test_provenance_is_per_workload_not_per_config(price_book):
    runs = [*make_runs("vllm-bf16"), *make_runs("vllm-bf16", workload="code")]
    results = analyze_runs(
        runs,
        slo=SLO,
        allocation=CostAllocation.all_output(),
        price_resolver=default_price_resolver(price_book),
    )
    assert len({r.config_hash for r in results}) == 1 and len(results) == 2
    report = build_leaderboard(results, price_book=price_book)
    rows = list(csv.DictReader(io.StringIO(render_csv(report))))
    by_workload = {r["workload"]: r["reproduce_command"] for r in rows}
    expected = {r.workload: f"bench reproduce {r.reproduce_run_id()}" for r in results}
    assert by_workload == expected and len(set(by_workload.values())) == 2
    md = render_markdown(report)
    assert "### vllm-bf16 · chat, open loop (`" in md
    assert "### vllm-bf16 · code, open loop (`" in md
