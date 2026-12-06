"""Per-model leaderboard ranked by $/1M output tokens at SLO, at the on-demand price.

Under the all_input cost allocation output tokens have no price of their own, so
those results rank by $/1M input tokens instead (`ranking_cost`). The on-demand
price (`cost.replica_prices`) is the public list price, so the ranking is
reproducible from the price book; spot, committed-1y and as-run costs of the same
side are shown next to it where a board has them.

One board per (model, workload, load mode): costs measured on different workloads
are not comparable. Rows are ranked cheapest first. Goodput is shown with its search
bracket, and configs whose brackets overlap are marked as tied within the search
resolution (`resolution`): their cost comes from the same grid point, so the ranking
between them is not a measured difference. Each board with two or more configs also
compares their latency at the loads they all ran (`equal_load`). Configs that failed the
quality gate, are untrusted, or have no cost at SLO are still listed, after the
ranked rows and without a rank, with the reason in their status. Recommendations
are generated from the numbers alone, so the same data always gives the same text.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from fractions import Fraction
from typing import Any

from markupsafe import Markup
from pydantic import BaseModel

from loom_bench.cost import PRICE_COLUMN_LABELS, MicrosRange, PriceColumn
from loom_bench.prices import PriceBook
from loom_bench.provenance import ContentKind
from loom_bench.records import LoadMode
from loom_bench.report.analyze import UNTRUSTING, ColdStartStat, ConfigResult, gate_label
from loom_bench.report.equal_load import (
    EQUAL_LOAD_METRICS,
    EQUAL_LOAD_NOTE,
    EQUAL_LOAD_PLACES,
    EqualLoadTable,
    equal_load_for,
    equal_load_markdown,
    slo_text,
)
from loom_bench.report.format import (
    BRACKET_NOTE,
    UNBRACKETED_NOTE,
    any_unbracketed,
    describe_slo,
    est,
    estimate_column_names,
    estimate_columns,
    goodput_bracket,
    html_env,
    load_value,
    md_table,
    micros_column_names,
    micros_columns,
    pct,
    sig,
    to_csv,
    usd,
    usd_ci,
)
from loom_bench.report.methodology import (
    DatasetRef,
    Methodology,
    methodology,
    methodology_markdown,
    public_dataset,
)
from loom_bench.report.resolution import brackets_overlap, goodput_ties
from loom_bench.report.specdec import (
    ACCEPTANCE_RATE,
    ACCEPTED_LENGTH,
    SPECDEC_NOTE,
    SpecDecTable,
    at_goodput,
    specdec_lines,
    specdec_markdown,
    specdec_rows,
    specdec_table,
)
from loom_bench.report.specdec import HEADERS as SPECDEC_HEADERS


class RowStatus(StrEnum):
    RANKED = "ranked"
    GATE_FAILED = "quality gate failed"
    QUALITY_UNVERIFIED = "quality not verified"
    UNTRUSTED = "untrusted"
    NO_COST = "no cost at SLO"


_STATUS_ORDER = list(RowStatus)


class LeaderboardRow(BaseModel):
    rank: int | None  # None: not ranked, listed after the ranked rows
    status: RowStatus
    result: ConfigResult
    cold_start: ColdStartStat | None
    recommendation: str
    goodput_ties: list[str] = []  # configs on the board whose goodput bracket overlaps

    @property
    def goodput_text(self) -> str:
        """The goodput bracket, and the configs tied with it within the search resolution."""
        text = goodput_bracket(self.result.goodput)
        if self.goodput_ties:
            text += f"; tied with {', '.join(self.goodput_ties)}"
        return text


# Price columns shown next to the on-demand ranking cost, when any row has one.
EXTRA_PRICE_COLUMNS = (PriceColumn.SPOT, PriceColumn.COMMITTED_1Y, PriceColumn.AS_RUN)


class Leaderboard(BaseModel):
    model: str
    workload: str
    load_mode: LoadMode
    content: ContentKind | None
    rows: list[LeaderboardRow]
    price_columns: list[PriceColumn]  # extra cost columns with a value in some row
    equal_load: EqualLoadTable | None = None  # latency at the loads every config ran
    specdec: SpecDecTable | None = None  # when some config speculates

    @property
    def side(self) -> str:
        """The token side every row is ranked by: "in" under all_input, else "out"."""
        return ranking_side(row.result for row in self.rows)

    @property
    def allocation(self) -> str:
        """The declared cost allocation the rows are ranked under."""
        return ", ".join(dict.fromkeys(row.result.allocation for row in self.rows))


class LeaderboardReport(BaseModel):
    title: str
    boards: list[Leaderboard]
    methodology: Methodology


def ranking_cost(
    r: ConfigResult, column: PriceColumn = PriceColumn.ON_DEMAND
) -> MicrosRange | None:
    """The side a result is ranked by ($/1M output, or $/1M input under all_input) at
    one price column; the on-demand column is the ranking itself."""
    cost = r.cost_at(column)
    if cost is None:
        return None
    return cost.input_per_mtok if r.allocation == "all_input" else cost.output_per_mtok


def ranking_side(results: Iterable[ConfigResult]) -> str:
    return "in" if any(r.allocation == "all_input" for r in results) else "out"


def price_columns(results: Sequence[ConfigResult]) -> list[PriceColumn]:
    """The extra price columns at least one of `results` has a cost in."""
    return [
        c
        for c in EXTRA_PRICE_COLUMNS
        if any((rng := ranking_cost(r, c)) is not None and rng.value is not None for r in results)
    ]


def price_header(column: PriceColumn, side: str) -> str:
    return f"$/1M {side} at SLO, {PRICE_COLUMN_LABELS[column]}"


def _out_cost(r: ConfigResult) -> int | None:
    rng = ranking_cost(r)
    return None if rng is None else rng.value


def reference_precision(r: ConfigResult) -> bool:
    """BF16 weights and KV cache at the model's dtype: the precision gates compare against."""
    return r.label.quantization in (None, "none") and r.label.kv_cache_dtype in (None, "auto")


def quality_blocks(r: ConfigResult) -> bool:
    """Whether quality keeps a config out of the ranking: a candidate ranks only on a gate
    pass against its reference (docs/PLAN.md, quality standard).

    Ranked: the gate's reference at reference precision (BF16 weights and KV cache), a
    pass, and a review the user has signed off by name with a date
    (bench/quality-signoffs.yaml). Not ranked: fail, inconclusive, a review without the
    user's sign-off ("Old limits, and REVIEW blocks", the user, 2026-12-05), a reference
    at another precision (nothing checked it), and a config at another precision that
    no gate has checked. A reference-precision config with no gate decision has nothing
    to be checked against and ranks with "not evaluated".
    """
    q = r.quality
    gate = q.gate if q is not None else None
    if gate == "baseline":
        return not reference_precision(r)
    if gate == "pass":
        return False
    if gate == "review":
        return q is None or q.signoff is None
    if gate in ("fail", "inconclusive"):
        return True
    return not reference_precision(r)


def signed_off(r: ConfigResult) -> bool:
    """A review the user signed off (bench/quality-signoffs.yaml)."""
    return r.quality is not None and r.quality.gate == "review" and r.quality.signoff is not None


def status_of(r: ConfigResult) -> RowStatus:
    if _out_cost(r) is None:
        return RowStatus.NO_COST
    if r.quality is not None and r.quality.gate == "fail":
        return RowStatus.GATE_FAILED
    if quality_blocks(r):
        return RowStatus.QUALITY_UNVERIFIED
    if not r.trusted:
        return RowStatus.UNTRUSTED
    return RowStatus.RANKED


def baseline_name(r: ConfigResult, names: Mapping[str, str] | None = None) -> str:
    """The gate reference of `r` for a reader, e.g. "BF16 (RunPod L40S)"; a bare hash
    only when the reference is not among the analysed results."""
    q = r.quality
    if q is None:
        return "the reference"
    if q.baseline_label:
        return q.baseline_label
    if names and q.baseline_config_hash is not None and q.baseline_config_hash in names:
        return names[q.baseline_config_hash]
    return q.baseline_text


def untrusted_reasons(r: ConfigResult) -> list[str]:
    return sorted({w.label for w in r.warnings if w.kind in UNTRUSTING})


def unranked_reason(r: ConfigResult, names: Mapping[str, str] | None = None) -> str:
    """Why a config with a cost at SLO is not ranked, in one clause."""
    status = status_of(r)
    if status is RowStatus.GATE_FAILED:
        return f"failed the quality gate vs {baseline_name(r, names)}"
    if status is RowStatus.QUALITY_UNVERIFIED:
        q = r.quality
        if q is not None and q.gate == "inconclusive":
            text = (
                f"quality gate inconclusive vs {baseline_name(r, names)}, so its quality is "
                "not shown to match; a candidate ranks only on a gate pass"
            )
        elif q is not None and q.gate == "review":
            why = f" ({q.divergence.text()})" if q.divergence else ""
            text = (
                f"quality needs review vs {baseline_name(r, names)}{why}; not ranked or "
                "quoted until the user signs it off (bench/quality-signoffs.yaml)"
            )
        elif q is not None and q.gate == "baseline":
            text = (
                f"the gate's reference at {r.label.precision}, not BF16, so nothing checked "
                "its quality; a reference ranks only at BF16"
            )
        else:
            text = (
                f"{r.label.precision} not gated against a BF16 reference; a candidate ranks "
                "only on a gate pass"
            )
        if not r.trusted:
            text += f"; also untrusted ({', '.join(untrusted_reasons(r))})"
        return text
    if status is RowStatus.UNTRUSTED:
        return f"untrusted ({', '.join(untrusted_reasons(r))}); rerun before relying on it"
    return status.value


def _rel(a: int, b: int) -> Fraction:
    """a relative to b: (a - b) / b."""
    return Fraction(a - b, b)


def _overlap(a: ConfigResult, b: ConfigResult) -> bool:
    """Whether the ranking-cost CIs overlap; a missing high bound is unbounded."""
    ra, rb = ranking_cost(a), ranking_cost(b)
    if ra is None or rb is None:
        return False
    inf = 2**63
    a_lo, a_hi = ra.lo or 0, inf if ra.hi is None else ra.hi
    b_lo, b_hi = rb.lo or 0, inf if rb.hi is None else rb.hi
    return a_lo <= b_hi and b_lo <= a_hi


def _quality_clause(r: ConfigResult, names: Mapping[str, str]) -> str:
    q = r.quality
    if q is not None and q.gate is None and q.tasks:
        return "quality scored, not gated"
    if q is None or q.gate is None:
        return "quality not evaluated"
    if q.gate == "baseline":
        return "quality baseline"
    base = baseline_name(r, names)
    if q.gate == "pass":
        return f"passed the quality gate vs {base}"
    if q.gate == "review":
        why = f" ({q.divergence.text()})" if q.divergence else ""
        if q.signoff is None:
            return (
                f"quality needs review vs {base}{why}; not ranked or quoted until the user "
                "signs it off"
            )
        so = q.signoff
        return (
            f"quality needs review vs {base}{why}, signed off by the user on "
            f'{so.date.isoformat()}: "{so.user_words}"'
        )
    worst = q.worst()
    detail = f" (worst: {worst.task} {worst.delta:+.3f})" if worst and worst.delta else ""
    if q.gate == "fail":
        return f"failed the quality gate vs {base}{detail}"
    return f"quality gate inconclusive vs {base}{detail}"


def _tie(r: ConfigResult) -> str:
    return (
        f"goodput brackets overlap ({goodput_bracket(r.goodput)}), so the search cannot "
        "separate them; compare latency at equal load"
    )


def recommend(
    r: ConfigResult, status: RowStatus, ranked: Sequence[ConfigResult], names: Mapping[str, str]
) -> str:
    cost = _out_cost(r)
    leader = ranked[0] if ranked else None
    lead_cost = _out_cost(leader) if leader else None
    quality = _quality_clause(r, names)

    if status is RowStatus.NO_COST:
        if r.goodput.max_load is None:
            return "No cost at SLO: no tested load met the SLO; test lower loads"
        if r.hourly_micros is None:
            return f"No cost at SLO: {r.prices.missing or 'no on-demand price for this replica'}"
        return "No cost at SLO: no token throughput measured at the goodput load"
    if status in (RowStatus.GATE_FAILED, RowStatus.QUALITY_UNVERIFIED, RowStatus.UNTRUSTED):
        if status is RowStatus.GATE_FAILED:
            text = f"Not ranked: {quality}"
        else:
            text = f"Not ranked: {unranked_reason(r, names)}"
        if leader is not None and lead_cost is not None and cost is not None and cost < lead_cost:
            text += f"; would be {pct(-_rel(cost, lead_cost))} cheaper than {leader.name}"
        return text

    assert cost is not None and leader is not None and lead_cost is not None
    if r is leader:
        if len(ranked) == 1:
            return f"Only ranked config at SLO; {quality}"
        runner = ranked[1]
        if brackets_overlap(r.goodput, runner.goodput):
            return f"Tied for cheapest at SLO with {runner.name}: {_tie(r)}; {quality}"
        runner_cost = _out_cost(runner)
        assert runner_cost is not None
        text = f"Cheapest at SLO; {pct(-_rel(cost, runner_cost))} cheaper than {runner.name}"
        if _overlap(r, runner):
            text += " (cost CIs overlap)"
        return f"{text}; {quality}"

    if brackets_overlap(r.goodput, leader.goodput):
        return f"Tied with {leader.name} at SLO: {_tie(r)}; {quality}"
    text = f"{pct(_rel(cost, lead_cost))} more expensive than {leader.name} at SLO"
    if _overlap(r, leader):
        text += " (cost CIs overlap)"
    if r.ttft_p95_ms and leader.ttft_p95_ms and r.ttft_p95_ms.mean < leader.ttft_p95_ms.mean:
        gain = 1 - r.ttft_p95_ms.mean / leader.ttft_p95_ms.mean
        text += f"; {pct(gain)} lower p95 TTFT at goodput"
    peers = [o.name for o in ranked if o is not r and brackets_overlap(r.goodput, o.goodput)]
    if peers:
        text += f"; tied with {', '.join(peers)} within the search resolution"
    return f"{text}; {quality}"


def _sort_key(r: ConfigResult) -> tuple[int, int, str]:
    cost = _out_cost(r)
    return (_STATUS_ORDER.index(status_of(r)), cost if cost is not None else 2**63, r.name)


def rank(
    results: Sequence[ConfigResult],
    cold_starts: Mapping[str, ColdStartStat] | None = None,
    names: Mapping[str, str] | None = None,
) -> list[LeaderboardRow]:
    """Rows for one board, ranked rows first (cheapest first), then unranked by status."""
    names = names or {r.config_hash: r.name for r in results}
    ordered = sorted(results, key=_sort_key)
    ranked = [r for r in ordered if status_of(r) is RowStatus.RANKED]
    rows = []
    for r in ordered:
        status = status_of(r)
        rows.append(
            LeaderboardRow(
                rank=ranked.index(r) + 1 if status is RowStatus.RANKED else None,
                status=status,
                result=r,
                cold_start=(cold_starts or {}).get(r.config_hash),
                recommendation=recommend(r, status, ranked, names),
                goodput_ties=[t.name for t in goodput_ties(r, ordered)],
            )
        )
    return rows


def quality_verified(r: ConfigResult) -> bool:
    """The gate's reference at BF16, or a gate pass against it: quality shown equal to
    BF16. A review the user signed off ranks but is not shown equal (`signed_off`)."""
    q = r.quality
    if q is None:
        return False
    return q.gate == "pass" or (q.gate == "baseline" and reference_precision(r))


def headline_row(rows: Sequence[LeaderboardRow]) -> LeaderboardRow | None:
    """The config whose cost is quoted for one board, by the site's index and pricing
    pages, the summary and the competitiveness view alike: one rule everywhere.

    Rank 1 when any config is ranked. Otherwise the cheapest untrusted config whose
    quality does not keep it out (the gate's BF16 reference, a pass, or a review the
    user signed off): quoted as a comparison point with its untrusted reason, never as
    the best config. A config whose quality gate failed, is inconclusive or needs a
    review the user has not signed off is never quoted.
    """
    for status in (RowStatus.RANKED, RowStatus.UNTRUSTED):
        found = next((row for row in rows if row.status is status), None)
        if found is not None:
            return found
    return None


def headline_basis(row: LeaderboardRow, names: Mapping[str, str] | None = None) -> str:
    """Why the quoted config is quoted: its rank, or why it is only a comparison point."""
    if row.rank is not None:
        text = f"rank {row.rank}"
    else:
        text = f"comparison point only, not ranked: {unranked_reason(row.result, names)}"
    if row.goodput_ties:
        text += f"; tied with {', '.join(row.goodput_ties)}"
    return text


def no_headline_reason(rows: Sequence[LeaderboardRow]) -> str:
    """Why `headline_row` found nothing to quote on a board."""
    blocked = [r for r in rows if r.status in (RowStatus.GATE_FAILED, RowStatus.QUALITY_UNVERIFIED)]
    if blocked:
        groups: dict[str, list[str]] = defaultdict(list)
        for row in blocked:
            r = row.result
            gate = r.quality.gate if r.quality is not None else None
            if gate == "fail":
                verdict = f"failed the quality gate vs {baseline_name(r)}"
            elif gate == "inconclusive":
                verdict = f"quality gate inconclusive vs {baseline_name(r)}"
            elif gate == "review":
                verdict = f"quality needs review vs {baseline_name(r)}, not signed off by the user"
            elif gate == "baseline":
                verdict = "the gate's reference, not at BF16"
            else:
                verdict = "not gated against a BF16 reference"
            groups[verdict].append(r.name)
        parts = "; ".join(f"{', '.join(names)}: {verdict}" for verdict, names in groups.items())
        return (
            f"no config with a cost at SLO has verified quality ({parts}); a candidate ranks "
            "only on a gate pass"
        )
    if all(row.result.goodput.max_load is None for row in rows):
        return "no tested load met the SLO"
    missing = next((row.result.prices.missing for row in rows if row.result.prices.missing), None)
    return f"no cost at SLO ({missing or 'no on-demand price or no token throughput'})"


# Workloads listed first on a model's leaderboard, most representative first: a chat
# shape, then the 1k/1k fixed shape; every other workload follows by name.
REPRESENTATIVE_WORKLOADS = ("chat", "fixed-1k-1k")


def workload_order(workload: str) -> tuple[int, str]:
    for i, name in enumerate(REPRESENTATIVE_WORKLOADS):
        if workload == name or workload.startswith(f"{name}-"):
            return i, workload
    return len(REPRESENTATIVE_WORKLOADS), workload


def build_leaderboard(
    results: Sequence[ConfigResult],
    *,
    cold_starts: Mapping[str, ColdStartStat] | None = None,
    price_book: PriceBook | None = None,
    title: str = "Loom leaderboard: cost at SLO",
) -> LeaderboardReport:
    names = {r.config_hash: r.name for r in results}
    groups: dict[tuple[str, str, LoadMode], list[ConfigResult]] = defaultdict(list)
    for r in results:
        groups[(r.model_repo or "unknown model", r.workload, r.load_mode)].append(r)
    boards = []
    ordered_groups = sorted(
        groups.items(), key=lambda kv: (kv[0][0], workload_order(kv[0][1]), kv[0][2])
    )
    for (model, workload, mode), members in ordered_groups:
        contents = {r.content for r in members}
        rows = rank(members, cold_starts, names)
        boards.append(
            Leaderboard(
                model=model,
                workload=workload,
                load_mode=mode,
                content=contents.pop() if len(contents) == 1 else None,
                rows=rows,
                price_columns=price_columns(members),
                equal_load=equal_load_for([row.result for row in rows]),
                specdec=specdec_table([row.result for row in rows]),
            )
        )
    ordered = [row.result for b in boards for row in b.rows]
    return LeaderboardReport(
        title=title, boards=boards, methodology=methodology(ordered, price_book)
    )


def quality_text(r: ConfigResult) -> str:
    q = r.quality
    if q is not None and q.gate is None and q.tasks:
        # Scored but never gated (a single-config experiment): show the scores rather
        # than hide them behind "not evaluated".
        scores = ", ".join(f"{t.task} {t.score:.3f}" for t in q.tasks)
        return f"no gate · {scores}"
    if q is None or q.gate is None:
        return "not evaluated"
    worst = q.worst()
    if worst is None or worst.delta is None:
        return gate_label(q.gate)
    return f"{worst.delta:+.3f} ({worst.task}) · {gate_label(q.gate)}"


def cold_text(c: ColdStartStat | None) -> str:
    return "n/a" if c is None else f"{sig(c.median_s)} s (median of {c.n})"


def board_title(b: Leaderboard) -> str:
    content = f", {b.content.value} content" if b.content else ""
    return f"{b.model}: {b.workload} ({b.load_mode.value.replace('_', ' ')}{content})"


MD_HEAD = (
    "#",
    "Config",
    "$/1M in at SLO (measured split)",
    "$/1M out at SLO (measured split)",
    "$/1M blended at this mix",
)
MD_TAIL = (
    "Goodput out tok/s per replica",
    "per GPU",
    "Goodput load (search bracket)",
    "p95 TTFT at goodput",
    "p95 TPOT at goodput",
    "Raw peak out tok/s (no SLO)",
    "Quality Δ / gate",
    "Cold start",
    "Status",
    "Recommendation",
)


def rank_header(b: Leaderboard) -> str:
    """The ranking column: the declared allocation's cost, the one rows are ranked by."""
    return f"Rank key: {price_header(PriceColumn.ON_DEMAND, b.side)} ({b.allocation})"


def md_headers(b: Leaderboard) -> list[str]:
    return [
        *MD_HEAD,
        rank_header(b),
        *(price_header(c, b.side) for c in b.price_columns),
        *MD_TAIL,
    ]


def split_ranges(
    r: ConfigResult,
) -> tuple[MicrosRange | None, MicrosRange | None, MicrosRange | None]:
    """(input, output, blended) at the on-demand price under the measured split."""
    s = r.split_cost
    if s is None:
        return None, None, None
    return s.input_per_mtok, s.output_per_mtok, s.total_per_mtok


def _md_row(row: LeaderboardRow, columns: Sequence[PriceColumn]) -> list[Any]:
    r = row.result
    return [
        row.rank if row.rank is not None else "–",
        f"**{r.name}**<br>{r.label.text}",
        *(usd_ci(x) for x in split_ranges(r)),
        usd_ci(ranking_cost(r)),
        *(usd_ci(ranking_cost(r, c)) for c in columns),
        est(r.goodput.output_tok_s, 1),
        est(r.goodput_output_tok_s_per_gpu, 1),
        row.goodput_text,
        est(r.ttft_p95_ms, 0, "ms"),
        est(r.tpot_p95_ms, 1, "ms"),
        f"{est(r.peak_output_tok_s, 1)} at {load_value(r.peak_load, r.load_mode)}",
        quality_text(r),
        cold_text(row.cold_start),
        row.status.value,
        row.recommendation,
    ]


LEDE = (
    "Each table lists one model on one workload. $/1M input and $/1M output split the "
    "replica's cost by measured prefill time; $/1M blended is its cost over all tokens at "
    "that workload's own input:output mix (methodology below). Rows are ranked by the rank "
    "key, the cost under the experiments' declared allocation (all_output charges the whole "
    "replica to output tokens), at the on-demand list price, cheapest first; spot, "
    "committed-1y and as-run costs of the rank key are shown where available. Every price "
    "includes the replica's storage volume. Values are point estimates (geometric means for "
    "latency and throughput) with 95% confidence intervals in brackets. Goodput is the "
    "highest tested load that met the SLO; raw peak throughput ignores the SLO and is not "
    "goodput. Only configs that passed every check are ranked: a candidate needs a quality "
    "gate pass against its reference. Unranked rows (quality gate failed or not verified, "
    "untrusted, or no cost) are listed last with the reason."
)


def render_markdown(
    report: LeaderboardReport, *, top: Sequence[str] = (), bottom: Sequence[str] = ()
) -> str:
    """The leaderboard; `top` sections (a summary) go after the title and `bottom` ones
    (competitiveness) before the methodology, as already rendered markdown."""
    parts = [f"# {report.title}", ""]
    for section in top:
        parts += [section, ""]
    parts += ["## Leaderboards", "", LEDE]
    parts += ["", BRACKET_NOTE]
    if any_unbracketed(row.result.goodput for b in report.boards for row in b.rows):
        parts += ["", UNBRACKETED_NOTE]
    for b in report.boards:
        rows = [_md_row(row, b.price_columns) for row in b.rows]
        parts += ["", f"### {board_title(b)}", "", md_table(md_headers(b), rows)]
        if b.equal_load is not None:
            parts += [
                "",
                "#### Latency at equal load",
                "",
                EQUAL_LOAD_NOTE,
                "",
                equal_load_markdown(b.equal_load),
            ]
        if b.specdec is not None:
            parts += [
                "",
                "#### Speculative decoding by load",
                "",
                SPECDEC_NOTE,
                "",
                specdec_markdown(b.specdec),
            ]
        warned = [row.result for row in b.rows if row.result.warnings]
        if warned:
            parts += ["", "**Warnings**", ""]
            for r in warned:
                parts += [f"- {r.name}: {w.message}" for w in r.warnings]
    for section in bottom:
        parts += ["", section]
    parts += ["", methodology_markdown(report.methodology)]
    return "\n".join(parts)


def render_html(
    report: LeaderboardReport, *, top: Sequence[str] = (), bottom: Sequence[str] = ()
) -> str:
    """As `render_markdown`; `top` and `bottom` are HTML fragments rendered by this
    package's autoescaping templates."""
    return (
        html_env()
        .get_template("leaderboard.html.j2")
        .render(
            report=report,
            top=[Markup(s) for s in top],
            bottom=[Markup(s) for s in bottom],
            lede=LEDE,
            rank_header=rank_header,
            split_ranges=split_ranges,
            board_title=board_title,
            price_header=price_header,
            ranking_cost=ranking_cost,
            quality_text=quality_text,
            gate_label=gate_label,
            cold_text=cold_text,
            equal_load_metrics=EQUAL_LOAD_METRICS,
            equal_load_places=EQUAL_LOAD_PLACES,
            equal_load_note=EQUAL_LOAD_NOTE,
            slo_text=slo_text,
            specdec_headers=SPECDEC_HEADERS,
            specdec_note=SPECDEC_NOTE,
            specdec_rows=specdec_rows,
            specdec_lines=specdec_lines,
            unbracketed=any_unbracketed(
                row.result.goodput for b in report.boards for row in b.rows
            ),
        )
    )


CSV_COLUMNS = [
    "model",
    "workload",
    "load_mode",
    "content",
    "rank",
    "status",
    "config",
    "config_hash",
    "label",
    *micros_column_names("split_input_per_mtok"),
    *micros_column_names("split_output_per_mtok"),
    *micros_column_names("split_blended_per_mtok"),
    *estimate_column_names("split_input_time_share"),
    "tokens_in_per_request",
    "tokens_out_per_request",
    *(
        name
        for column in PriceColumn
        for name in (
            *micros_column_names(f"{column.value}_output_per_mtok"),
            *micros_column_names(f"{column.value}_input_per_mtok"),
            *micros_column_names(f"{column.value}_blended_per_mtok"),
            f"{column.value}_hourly_micros",
            f"{column.value}_hourly_usd",
        )
    ),
    "storage_gb",
    "allocation",
    "goodput_load",
    "first_failing_load",
    "goodput_bracket",
    "goodput_at_least",
    "goodput_ties",
    *estimate_column_names("goodput_output_tok_s"),
    *estimate_column_names("goodput_output_tok_s_per_gpu"),
    *estimate_column_names("goodput_request_rate"),
    *estimate_column_names("ttft_p95_ms"),
    *estimate_column_names("tpot_p95_ms"),
    *estimate_column_names("peak_output_tok_s"),
    "peak_load",
    *estimate_column_names("spec_mean_accepted_length"),
    *estimate_column_names("spec_acceptance_rate"),
    "quality_gate",
    "quality_baseline_config_hash",
    "quality_worst_task",
    "quality_worst_delta",
    "quality_divergence",
    "cold_start_median_s",
    "cold_start_n",
    "trusted",
    "warnings",
    "recommendation",
    "slo",
    "repetitions",
    "ci_method",
    "engine",
    "image_digest",
    "model_revision",
    "gpu",
    "location",
    "git_shas",
    "dataset",
    "dataset_source",
    "price_basis",
    "as_run_price_basis",
    "price_sources",
    "price_last_checked",
    "provenance_digests",
    "reproduce_command",
]


def _price_csv(r: ConfigResult, column: PriceColumn) -> dict[str, Any]:
    cost, hourly, name = r.cost_at(column), r.prices.get(column), column.value
    return {
        **micros_columns(f"{name}_output_per_mtok", cost.output_per_mtok if cost else None),
        **micros_columns(f"{name}_input_per_mtok", cost.input_per_mtok if cost else None),
        **micros_columns(f"{name}_blended_per_mtok", cost.total_per_mtok if cost else None),
        f"{name}_hourly_micros": hourly,
        f"{name}_hourly_usd": None if hourly is None else usd(hourly, 6),
    }


def _csv_row(b: Leaderboard, row: LeaderboardRow, m: Methodology) -> dict[str, Any]:
    r = row.result
    prov = next(c for c in m.configs if c.key == r.key)
    q = r.quality
    worst = q.worst() if q else None
    dataset = public_dataset(DatasetRef.model_validate(r.provenance.get("dataset") or {}))
    split_in, split_out, split_blended = split_ranges(r)
    shape = r.tokens_per_request()
    return {
        "model": b.model,
        "workload": b.workload,
        "load_mode": b.load_mode.value,
        "content": r.content.value if r.content else None,
        "rank": row.rank,
        "status": row.status.value,
        "config": r.name,
        "config_hash": r.config_hash,
        "label": r.label.text,
        **micros_columns("split_input_per_mtok", split_in),
        **micros_columns("split_output_per_mtok", split_out),
        **micros_columns("split_blended_per_mtok", split_blended),
        **estimate_columns(
            "split_input_time_share", r.split_cost.input_time_share if r.split_cost else None
        ),
        "tokens_in_per_request": None if shape is None else round(shape[0], 1),
        "tokens_out_per_request": None if shape is None else round(shape[1], 1),
        **{k: v for column in PriceColumn for k, v in _price_csv(r, column).items()},
        "storage_gb": r.prices.storage_gb,
        "allocation": r.allocation,
        "goodput_load": r.goodput.max_load,
        "first_failing_load": r.goodput.first_failing_load,
        "goodput_bracket": goodput_bracket(r.goodput),
        "goodput_at_least": None if r.goodput.max_load is None else not r.goodput.bracketed,
        "goodput_ties": " ".join(row.goodput_ties),
        **estimate_columns("goodput_output_tok_s", r.goodput.output_tok_s),
        **estimate_columns("goodput_output_tok_s_per_gpu", r.goodput_output_tok_s_per_gpu),
        **estimate_columns("goodput_request_rate", r.goodput.request_rate),
        **estimate_columns("ttft_p95_ms", r.ttft_p95_ms),
        **estimate_columns("tpot_p95_ms", r.tpot_p95_ms),
        **estimate_columns("peak_output_tok_s", r.peak_output_tok_s),
        "peak_load": r.peak_load,
        **estimate_columns("spec_mean_accepted_length", at_goodput(r, ACCEPTED_LENGTH)),
        **estimate_columns("spec_acceptance_rate", at_goodput(r, ACCEPTANCE_RATE)),
        "quality_gate": q.gate if q else None,
        "quality_baseline_config_hash": q.baseline_config_hash if q else None,
        "quality_worst_task": worst.task if worst else None,
        "quality_worst_delta": worst.delta if worst else None,
        "quality_divergence": q.divergence.text() if q and q.divergence else None,
        "cold_start_median_s": row.cold_start.median_s if row.cold_start else None,
        "cold_start_n": row.cold_start.n if row.cold_start else None,
        "trusted": r.trusted,
        "warnings": "; ".join(w.message for w in r.warnings),
        "recommendation": row.recommendation,
        "slo": describe_slo(r.goodput.slo),
        "repetitions": m.repetitions,
        "ci_method": m.ci_method,
        "engine": prov.engine,
        "image_digest": prov.image_digest,
        "model_revision": r.model_revision,
        "gpu": prov.gpu,
        "location": prov.location,
        "git_shas": " ".join(prov.git_shas),
        "dataset": dataset.text,
        "dataset_source": dataset.source,
        "price_basis": prov.price.basis,
        "as_run_price_basis": prov.price.as_run,
        "price_sources": " ".join(prov.price.urls),
        "price_last_checked": prov.price.last_checked,
        "provenance_digests": " ".join(r.provenance_digests),
        "reproduce_command": prov.reproduce,
    }


def render_csv(report: LeaderboardReport) -> str:
    rows = [_csv_row(b, row, report.methodology) for b in report.boards for row in b.rows]
    return to_csv(rows, CSV_COLUMNS)


EQUAL_LOAD_CSV_COLUMNS = [
    "model",
    "workload",
    "load_mode",
    "load",
    "config",
    "metric",
    *estimate_column_names("value"),
    "slo_met",
    "significantly_lower",
    "verdict",
]


def render_equal_load_csv(report: LeaderboardReport) -> str:
    """One row per (board, load, config, metric): the equal-load comparison in long form."""
    rows: list[dict[str, Any]] = []
    for b in report.boards:
        t = b.equal_load
        if t is None:
            continue
        for p in t.points:
            for c in p.cells:
                for metric, _ in EQUAL_LOAD_METRICS:
                    rows.append(
                        {
                            "model": b.model,
                            "workload": b.workload,
                            "load_mode": b.load_mode.value,
                            "load": p.load,
                            "config": c.name,
                            "metric": metric,
                            **estimate_columns("value", c.metrics.get(metric)),
                            "slo_met": c.slo_met,
                            "significantly_lower": p.lower[metric] == c.name,
                            "verdict": p.verdict(metric),
                        }
                    )
    return to_csv(rows, EQUAL_LOAD_CSV_COLUMNS)
