"""`bench`: the Benchmark Lab command line.

Exit codes: 0 ok, 1 failed, 2 invalid input, 3 refused by the planner (over a
cap), 4 stopped before a step that would pass the cap, 5 hard budget abort,
6 reproduction or comparison outside normal variance, 7 quality gate blocked, 8 finished
but some runs or quality evals failed (every load run failing marks the experiment failed
and exits 1; a gate missing a side is inconclusive). Every gate verdict but a pass
blocks: fail, inconclusive and needs review alike (hard divergence limits; "Old limits,
and REVIEW blocks", the user, 2026-12-05). `bench quality gate` exits 7 on a blocked
verdict; `bench run` records and reports its gates (blocked ones are never ranked) and
takes its exit code from its runs, not its gates.
`bench compare` exits 2 when nothing in the two experiments matched.

Experiment and run ids can be given in full or as a unique prefix of at least 4 hex
digits, like git's short hashes (`7a8237d0`); an ambiguous or unknown one exits 2.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from loom_bench.budget import load_budget
from loom_bench.experiment import (
    ExpansionError,
    Experiment,
    is_smoke,
    load_experiment,
    smoke_spec_names,
)
from loom_bench.money import format_usd
from loom_bench.plan import Plan, PlanError
from loom_bench.prices import load_prices
from loom_bench.registry import load_registry
from loom_bench.report.analyze import ColdStartStat, ConfigResult
from loom_bench.report.compare import render_markdown as render_compare_markdown
from loom_bench.runner import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_REFUSED,
    Outcome,
    PlanRefused,
    ReproduceOutcome,
    RunnerContext,
    plan_experiment,
    reap,
    reproduce,
    run_experiment,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from loom_bench.cost import CostAllocation
    from loom_bench.prices import PriceBook
    from loom_bench.slo import Slo

EXIT_INVALID = 2
EXIT_MISMATCH = 6
EXIT_GATE_BLOCKED = 7

app = typer.Typer(
    name="bench",
    help="Loom Benchmark Lab: reproducible latency, throughput, cost and quality benchmarks.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
db_app = typer.Typer(help="Results database.", no_args_is_help=True)
job_app = typer.Typer(help="Load jobs (run on the GPU host by cloud providers).")
app.add_typer(db_app, name="db")
app.add_typer(job_app, name="job")
quality_app = typer.Typer(help="Quality suites and the regression gate.", no_args_is_help=True)
app.add_typer(quality_app, name="quality")
site_app = typer.Typer(help="Public results site (docs/site.md).", no_args_is_help=True)
app.add_typer(site_app, name="site")
waitlist_app = typer.Typer(help="Waitlist demand signal (docs/waitlist.md).", no_args_is_help=True)
app.add_typer(waitlist_app, name="waitlist")

console = Console()
err = Console(stderr=True)

DbOpt = Annotated[
    str | None,
    typer.Option("--db", help="Database URL (default: $LOOM_DATABASE_URL, else local Postgres)."),
]
OutOpt = Annotated[Path, typer.Option("--out", help="Directory for Parquet and provenance files.")]
AfterRefusedOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--after-refused-pod",
        help=(
            "The id of a pod the last RunPod run refused before its engine started (for a "
            "create whose pod is not known, the pod's name). "
            "Give it only after the owner was told of that refusal: the owner's rule of "
            "2026-12-11, 'record it with its cost and tell me before creating another'. "
            "Without it, the next RunPod run is refused (exit 3). Once per refused pod."
        ),
    ),
]


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=err, show_path=False)],
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


# What a bad file, id or option raises while it is read: reported as invalid input
# (exit 2) with the message, never as a traceback.
INPUT_ERRORS = (ValidationError, OSError, yaml.YAMLError, ValueError, LookupError)


@contextmanager
def _invalid_input(what: str) -> Iterator[None]:
    try:
        yield
    except INPUT_ERRORS as e:
        err.print(f"[red]{what}:[/red]\n{e}")
        raise typer.Exit(EXIT_INVALID) from None


def _experiment_ids(session: Session, values: Sequence[str]) -> list[uuid.UUID]:
    """Experiment ids given in full or as a unique prefix (`repo.resolve_experiment_id`),
    in order, without repeats; an unknown or ambiguous one exits 2."""
    from loom_bench.store import repo

    out: list[uuid.UUID] = []
    for value in values:
        try:
            found = repo.resolve_experiment_id(session, value)
        except (ValueError, LookupError) as e:
            err.print(f"[red]{escape(str(e))}")
            raise typer.Exit(EXIT_INVALID) from None
        if found not in out:
            out.append(found)
    return out


def _load(path: Path) -> Experiment:
    with _invalid_input(f"invalid experiment {path}"):
        return load_experiment(path)


def _db(db: str | None) -> str | None:
    """`db` once the database it names (--db, else $LOOM_DATABASE_URL, else local
    Postgres) accepts a connection. Every command calls this before it touches the
    database, so an unreachable one is a one-line message and exit 2, not a traceback."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError, DBAPIError

    from loom_bench.store.db import database_url, get_engine

    url = database_url(db)
    try:
        with get_engine(url).connect():
            pass
    except ArgumentError as e:  # not a URL, or no driver for it
        err.print(f"[red]invalid database URL:[/red] {escape(str(e))}")
        raise typer.Exit(EXIT_INVALID) from None
    except DBAPIError:
        shown = make_url(url).render_as_string(hide_password=True)
        err.print(
            f"[red]cannot reach the database {escape(shown)}:[/red] "
            "pass --db URL or set LOOM_DATABASE_URL",
            soft_wrap=True,
        )
        raise typer.Exit(EXIT_INVALID) from None
    return db


def _context(
    db: str | None, out: Path, after_refused_pods: Sequence[str] | None = None
) -> RunnerContext:
    from loom_bench.store.db import upgrade

    upgrade(_db(db))
    with _invalid_input("invalid configuration (config/models.yaml, bench/*.yaml)"):
        return RunnerContext(
            db_url=db,
            out_dir=out,
            registry=load_registry(),
            prices=load_prices(),
            budget=load_budget(),
            after_refused_pods=frozenset(after_refused_pods or ()),
        )


def _plan(exp: Experiment, ctx: RunnerContext) -> Plan:
    try:
        _, plan = plan_experiment(exp, ctx)
    except (ExpansionError, PlanError) as e:
        err.print(f"[red]cannot plan {exp.name}:[/red] {e}")
        raise typer.Exit(EXIT_INVALID) from None
    return plan


def _secs(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.2f} h"
    if seconds >= 60:
        return f"{seconds / 60:.1f} min"
    return f"{seconds:.1f} s"


def render_plan(plan: Plan) -> None:
    table = Table(title=f"Plan: {plan.experiment} ({plan.provider})", show_lines=False)
    for col in ("host", "step", "what", "time"):
        table.add_column(col)
    for host in plan.hosts:
        for i, step in enumerate(host.steps):
            # Labels carry literal brackets (a quality subset, "[phase0]"), not markup.
            label = escape(step.label)
            table.add_row(host.key if i == 0 else "", step.kind, label, _secs(step.seconds))
        table.add_row(
            "",
            "[bold]host total",
            f"accrued at {format_usd(host.hourly_micros)}/h, {host.market}, "
            f"TTL {_secs(host.ttl_s)}",
            f"[bold]{_secs(host.seconds)} = {format_usd(host.cost_micros, 2)}",
            end_section=True,
        )
    console.print(table)
    caps = plan.caps
    summary = Table.grid(padding=(0, 2))
    summary.add_row("cells / max runs", f"{plan.n_cells} / {plan.n_runs_max}")
    summary.add_row("estimated time", _secs(plan.total_seconds))
    summary.add_row("estimated spend", format_usd(plan.total_micros, 2))
    summary.add_row("worst case (all hosts to TTL)", format_usd(plan.ttl_worst_micros, 2))
    summary.add_row(
        "caps",
        f"experiment {format_usd(caps.max_spend, 2)}, per-experiment "
        f"{format_usd(caps.per_experiment, 2)}, overall {format_usd(caps.overall, 2)} "
        f"({format_usd(caps.overall_spent + caps.carried_over, 2)} already spent: "
        f"{format_usd(caps.overall_spent, 2)} in this DB + "
        f"{format_usd(caps.carried_over, 2)} carried over)",
    )
    summary.add_row("effective cap", f"[bold]{format_usd(caps.effective, 2)}")
    console.print(summary)
    for note in plan.notes:
        console.print(f"[yellow]note:[/yellow] {note}")
    if plan.refusals:
        console.print(
            Panel(
                "\n".join(plan.refusals),
                title="[bold red]REFUSED",
                border_style="red",
            )
        )


def _analyze_experiments(
    session: Session,
    experiment_ids: list[uuid.UUID],
    slo: Slo,
    allocation: CostAllocation,
    prices: PriceBook,
) -> list[ConfigResult]:
    """ConfigResults with quality for these experiments: the one analysis behind
    `bench report`, the results site and the summary printed after `bench run`."""
    from loom_bench.quality.signoff import load_signoffs
    from loom_bench.report import analyze_runs, default_price_resolver, with_quality
    from loom_bench.store import repo

    runs = [run for i in experiment_ids for run in repo.list_runs(session, experiment_id=i)]
    results = analyze_runs(
        runs, slo=slo, allocation=allocation, price_resolver=default_price_resolver(prices)
    )
    return with_quality(
        results,
        repo.list_eval_runs(session, experiment_ids),
        repo.list_gate_decisions(session, experiment_ids),
        signoffs=load_signoffs(),
    )


def _run_results(exp: Experiment, ctx: RunnerContext, outcome: Outcome) -> list[ConfigResult]:
    """The report's analysis of the runs just recorded; empty without an SLO."""
    if exp.slo is None or not outcome.run_ids:
        return []
    from loom_bench.store.db import session_scope

    try:
        with session_scope(ctx.db_url) as s:
            return _analyze_experiments(
                s, [outcome.experiment_id], exp.slo, exp.cost_allocation.allocation(), ctx.prices
            )
    except (KeyError, ValueError, TypeError) as e:  # e.g. no price-book entry for the host
        err.print(f"[yellow]cannot analyse the runs for the summary:[/] {e}")
        return []


def render_goodput(results: list[ConfigResult]) -> None:
    """Goodput and cost at SLO per sweep, priced and trusted exactly as `bench report`
    does: on-demand (the ranking price) and as run."""
    from loom_bench.report.format import UNBRACKETED_NOTE, est, goodput_load, usd_ci

    if not results:
        return
    table = Table(title="Goodput at SLO (as in bench report)")
    columns = ("cell", "workload", "goodput load", "out tok/s", "$/1M out on-demand")
    for col in (*columns, "$/1M out as run", "trusted"):
        table.add_column(col)
    table.add_column("main warning", overflow="fold")
    for r in results:
        warning = r.main_warning
        table.add_row(
            r.name,
            r.workload,
            goodput_load(r.goodput),  # the unit (req/s, concurrent) gives the load mode
            est(r.goodput.output_tok_s, 1),
            usd_ci(r.cost.output_per_mtok if r.cost else None),
            usd_ci(r.as_run_cost.output_per_mtok if r.as_run_cost else None),
            "yes" if r.trusted else "[red]no[/]",
            "" if warning is None else warning.label,
        )
    if any(r.goodput.max_load is not None and not r.goodput.bracketed for r in results):
        table.caption = UNBRACKETED_NOTE
    console.print(table)


def render_refused(outcome: Outcome) -> None:
    """Each pod refused before its engine started, with what the owner asked for."""
    from loom_bench.refused_pods import REFUSED_EVENT, UNKNOWN_EVENT, UNKNOWN_NOTE, excluded_note

    lines = []
    for e in outcome.events:
        if e.get("kind") == UNKNOWN_EVENT:
            lines.append(
                f"pod name {e.get('pod')}: {e.get('error')}; recorded as $0 ({UNKNOWN_NOTE})."
                " Check RunPod's pod list for a pod of that name and RunPod's billing for its"
                " charge"
            )
            continue
        if e.get("kind") != REFUSED_EVENT:
            continue
        accrued = e.get("accrued_micros")
        money = (
            f"about {format_usd(int(accrued))} accrued for it (an estimate)"
            if isinstance(accrued, int)
            else "accrued with its host's spend"
        )
        done = "terminated" if e.get("terminated") else "terminate FAILED: check RunPod"
        lines.append(
            f"pod {e.get('pod')}: {e.get('reason')} at {e.get('stage')}; {done}; {money}"
            f"{excluded_note(e)}"
        )
    if lines:
        lines.append(
            "Tell the owner before another pod is created (the owner's rule of 2026-12-11); "
            "the next RunPod run needs --after-refused-pod <pod id> (for a create whose pod "
            "is not known: <pod name>) after that."
        )
        console.print(
            Panel(
                escape("\n".join(lines)),
                title="[bold red]POD REFUSED BEFORE ITS ENGINE STARTED",
                border_style="red",
            )
        )


def render_outcome(outcome: Outcome, results: list[ConfigResult] | None = None) -> None:
    color = {"completed": "green", "aborted": "red", "failed": "red"}[outcome.status.value]
    if outcome.status.value == "completed" and outcome.exit_code != EXIT_OK:
        color = "yellow"  # finished with failed runs or evals
    console.print(
        f"[bold {color}]{outcome.status.value}[/] experiment {outcome.experiment_id}: "
        f"{len(outcome.run_ids)} runs, spent {format_usd(outcome.spent_micros)}"
    )
    if outcome.reason:
        console.print(f"[{color}]reason:[/] {outcome.reason}")
    render_refused(outcome)
    for g in outcome.gates:
        verdict = "[red]BLOCKED" if g.blocked else "[green]allowed"
        console.print(f"quality gate {g.cell} vs {g.baseline}: {g.decision} ({verdict}[/])")
    render_goodput(results or [])


@app.command()
def plan(experiment: Path, db: DbOpt = None, after_refused_pod: AfterRefusedOpt = None) -> None:
    """Show hosts, step times and estimated spend against the caps."""
    exp = _load(experiment)
    p = _plan(exp, _context(db, Path("results"), after_refused_pod))
    render_plan(p)
    raise typer.Exit(EXIT_OK if p.ok else EXIT_REFUSED)


@app.command()
def run(
    experiment: Path,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the plan and stop.")] = False,
    db: DbOpt = None,
    out: OutOpt = Path("results"),
    after_refused_pod: AfterRefusedOpt = None,
) -> None:
    """Plan, check the caps, then run the experiment. Refuses if over budget."""
    exp = _load(experiment)
    ctx = _context(db, out, after_refused_pod)
    p = _plan(exp, ctx)
    render_plan(p)
    if not p.ok:
        raise typer.Exit(EXIT_REFUSED)
    if dry_run:
        raise typer.Exit(EXIT_OK)
    _setup_logging()
    try:
        outcome = asyncio.run(run_experiment(exp, ctx))
    except PlanRefused as e:
        render_plan(e.plan)
        raise typer.Exit(EXIT_REFUSED) from None
    except Exception as e:  # provider setup; the experiment is already marked failed
        err.print(f"[red]experiment {exp.name} failed:[/red] {type(e).__name__}: {e}")
        raise typer.Exit(EXIT_FAILED) from None
    render_outcome(outcome, _run_results(exp, ctx, outcome))
    raise typer.Exit(outcome.exit_code)


def render_reproduce(result: ReproduceOutcome) -> None:
    for w in result.warnings:
        err.print(Panel(w, title="[bold yellow]WARNING", border_style="yellow"))
    render_outcome(result.outcome)
    if result.comparison is None:
        console.print("[yellow]no comparison: the original or the new run did not complete")
        return
    console.print(Markdown(render_compare_markdown(result.comparison)))
    if result.comparison.verdict == "nothing_matched":
        console.print(
            "[bold red]NOT reproduced: the reproduction's config hash differs from the "
            "original's, so no load point matched"
        )
        return
    console.print(
        "[bold green]reproduced within normal variance"
        if result.comparison.within_normal_variance
        else "[bold red]NOT reproduced: outside normal variance"
    )


@app.command("reproduce")
def reproduce_cmd(
    ref: Annotated[
        str, typer.Argument(help="Run id (or a unique prefix), or a run's provenance.json.")
    ],
    db: DbOpt = None,
    out: OutOpt = Path("results"),
    spec: Annotated[
        Path | None, typer.Option(help="Experiment spec, when not next to provenance.json.")
    ] = None,
    tolerance: Annotated[float, typer.Option(help="Relative difference accepted.")] = 0.25,
    after_refused_pod: AfterRefusedOpt = None,
) -> None:
    """Re-run one stored run from its provenance and compare with the original."""
    ctx = _context(db, out, after_refused_pod)
    _setup_logging()
    try:
        result = asyncio.run(reproduce(ref, ctx, spec_path=spec, tolerance=tolerance))
    except PlanRefused as e:
        render_plan(e.plan)
        raise typer.Exit(EXIT_REFUSED) from None
    except INPUT_ERRORS as e:
        err.print(f"[red]cannot reproduce {ref}:[/red] {e}")
        raise typer.Exit(EXIT_INVALID) from None
    render_reproduce(result)
    if result.outcome.exit_code != EXIT_OK:
        raise typer.Exit(result.outcome.exit_code)
    raise typer.Exit(EXIT_OK if result.ok else EXIT_MISMATCH)


def _ec2_client() -> list[object] | None:
    """An EC2 client per region of the configured AWS settings (hosts may run in any of
    them), or None when AWS is not set up."""
    try:
        import boto3  # type: ignore[import-untyped]

        from loom_bench.providers.aws_ec2 import load_aws_settings

        settings = load_aws_settings()
    except (ImportError, ValidationError, FileNotFoundError):
        return None
    return [boto3.client("ec2", region_name=r) for r in settings.region_names]


def _runpod_reaper() -> tuple[object, str] | None:
    """A RunPod API client and the pod name prefix, or None without an API key."""
    from loom_bench.providers.runpod import RunpodSettings, load_runpod_settings
    from loom_bench.providers.runpod_api import RunpodApi, load_runpod_api_key

    key = load_runpod_api_key()
    if key is None:
        return None
    try:
        settings = load_runpod_settings()
        prefix, rest, graphql = settings.name_prefix, settings.rest_url, settings.graphql_url
    except (ValidationError, FileNotFoundError) as e:
        # Safe (the defaults are RunPod REST v2), but say why: a stale rest_url or
        # LOOM_RUNPOD_REST_URL must not go unnoticed (D12).
        logging.getLogger(__name__).warning(
            "RunPod settings did not load, so bench reap uses the defaults "
            "(name prefix, RunPod REST v2 URL): %s",
            e,
        )
        fields = RunpodSettings.model_fields
        prefix = fields["name_prefix"].default
        rest, graphql = fields["rest_url"].default, fields["graphql_url"].default
    return RunpodApi(key, rest_url=rest, graphql_url=graphql), prefix


@app.command("reap")
def reap_cmd(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List, do not terminate.")] = False,
    db: DbOpt = None,
) -> None:
    """Terminate resources whose TTL passed (for when a runner died).

    Covers every provider's DB-recorded resources; when AWS settings are configured
    ($LOOM_AWS_CONFIG or LOOM_AWS_*), every Loom-tagged EC2 instance; and with a RunPod
    API key (RUNPOD_API_KEY or the Keychain), every Loom-managed RunPod pod. Exits 1
    when a pod's terminate failed (shown as `terminate failed`; run it again).
    """
    from loom_bench.store.db import upgrade

    upgrade(_db(db))
    ec2 = _ec2_client()
    if ec2 is None:
        console.print("[yellow]AWS not configured: EC2 instances are not reaped")
    runpod = _runpod_reaper()
    if runpod is None:
        console.print("[yellow]No RunPod API key: RunPod pods are not reaped")
    reaped = asyncio.run(
        reap(
            db,
            dry_run=dry_run,
            ec2=ec2,
            runpod=runpod[0] if runpod else None,
            runpod_prefix=runpod[1] if runpod else "loom-bench",
        )
    )
    table = Table(title="Expired resources")
    for col in ("provider", "resource", "experiment", "ttl", "action"):
        table.add_column(col)
    for r in reaped:
        table.add_row(
            r.provider,
            r.resource_id,
            str(r.experiment_id or "-"),
            r.ttl_at.isoformat() if r.ttl_at else "-",
            r.action,
        )
    console.print(table if reaped else "no expired resources")
    failed = [r.resource_id for r in reaped if r.action == "terminate failed"]
    if failed:
        console.print(f"[red]terminating {', '.join(failed)} failed; they are still running")
        raise typer.Exit(1)


@db_app.command("upgrade")
def db_upgrade(db: DbOpt = None) -> None:
    """Apply schema migrations up to head."""
    from loom_bench.store.db import database_url, upgrade

    upgrade(_db(db))
    console.print(f"database at head: {database_url(db).split('@')[-1]}")


@app.command()
def export(
    fmt: Annotated[Literal["csv", "parquet"], typer.Argument(metavar="csv|parquet")],
    out: Annotated[Path, typer.Option("--out", help="Output file.")],
    experiment: Annotated[
        str | None, typer.Option(help="Experiment id or unique prefix (default: all).")
    ] = None,
    db: DbOpt = None,
) -> None:
    """One row per run: summary and provenance flattened into columns."""
    from loom_bench.store import repo
    from loom_bench.store.db import session_scope
    from loom_bench.store.export import export_runs_csv, export_runs_parquet

    with session_scope(_db(db)) as s:
        exp_id = _experiment_ids(s, [experiment])[0] if experiment else None
        runs = repo.list_runs(s, experiment_id=exp_id)
        path = (export_runs_csv if fmt == "csv" else export_runs_parquet)(runs, out)
    console.print(f"wrote {len(runs)} runs to {path}")


@job_app.command("run")
def job_run(
    in_: Annotated[Path, typer.Option("--in", help="LoadJob JSON.")],
    out: Annotated[Path, typer.Option("--out", help="Where to write the LoadJobResult JSON.")],
) -> None:
    """Execute one LoadJob here (used on GPU hosts)."""
    from loom_bench.jobexec import execute_load_job
    from loom_bench.jobs import LoadJob

    with _invalid_input(f"invalid load job {in_}"):
        job = LoadJob.model_validate_json(in_.read_text())
    try:
        result = asyncio.run(execute_load_job(job))
    except Exception as e:
        err.print(f"[red]job {job.run_id} failed:[/red] {type(e).__name__}: {e}")
        raise typer.Exit(EXIT_FAILED) from None
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(result.model_dump_json())


@app.command("mock-server")
def mock_server(
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    host: Annotated[str, typer.Option(help="Interface to bind.")] = "127.0.0.1",
    config: Annotated[Path | None, typer.Option(help="YAML of MockConfig fields.")] = None,
) -> None:
    """Run the OpenAI-compatible mock backend (simulated batching GPU)."""
    import uvicorn

    from loom_bench.mock.config import MockConfig
    from loom_bench.mock.server import create_app

    with _invalid_input(f"invalid mock config {config}"):
        cfg = MockConfig.from_yaml(config) if config else MockConfig()
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="info")


ExperimentsOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--experiment",
        "-e",
        help="Experiment id or unique prefix, repeatable "
        "(default: every completed experiment but reproductions).",
    ),
]
ReportDirOpt = Annotated[Path, typer.Option("--out", help="Directory for the report files.")]


def _analyze(
    db: str | None, experiments: list[str] | None, *, slo_overrides: Sequence[str] = ()
) -> tuple[list[ConfigResult], dict[str, ColdStartStat]]:
    """ConfigResults (with quality) and cold-start stats for the selected experiments,
    judged against their SLO, or against it with `slo_overrides` applied (see
    `slo.override_slo`)."""
    from sqlalchemy import select

    from loom_bench.report import cold_starts_by_config
    from loom_bench.store import repo
    from loom_bench.store.db import session_scope, upgrade
    from loom_bench.store.models import BenchExperiment

    upgrade(_db(db))
    with session_scope(db) as s:
        stmt = select(BenchExperiment)
        if experiments:
            stmt = stmt.where(BenchExperiment.id.in_(_experiment_ids(s, experiments)))
        else:
            stmt = stmt.where(
                BenchExperiment.status == "completed",
                BenchExperiment.name.not_like("%--reproduce"),
            )
        rows = list(s.scalars(stmt))
        if not experiments:  # smoke runs share config hashes with real ones: never by default
            smoke_names = smoke_spec_names()
            rows = [r for r in rows if not is_smoke(r.spec, smoke_names)]
        if not rows:
            err.print("[red]no matching experiments")
            raise typer.Exit(EXIT_INVALID)
        all_specs = [Experiment.model_validate(r.spec) for r in rows]
        # Quality-only experiments (no workloads) add eval runs and gates, nothing to rank.
        specs = [x for x in all_specs if x.workloads]
        if not specs:
            err.print("[red]the selected experiments ran no load; add the ones that did")
            raise typer.Exit(EXIT_INVALID)
        slo = specs[0].slo
        same = all(x.slo == slo and x.cost_allocation == specs[0].cost_allocation for x in specs)
        if slo is None or not same:
            err.print(
                "[red]selected experiments must all declare the same slo and cost_allocation; "
                "pick them with --experiment"
            )
            raise typer.Exit(EXIT_INVALID)
        if slo_overrides:
            from loom_bench.slo import override_slo

            with _invalid_input("invalid --alt-slo"):
                slo = override_slo(slo, slo_overrides)
        ids = [r.id for r in rows]
        allocation = specs[0].cost_allocation.allocation()
        results = _analyze_experiments(s, ids, slo, allocation, load_prices())
        return results, cold_starts_by_config(repo.list_cold_starts(s, ids), results)


def _written(paths: list[Path]) -> None:
    for p in paths:
        console.print(f"wrote {p}")


@app.command()
def report(
    experiment: ExperimentsOpt = None,
    out: ReportDirOpt = Path("reports"),
    db: DbOpt = None,
    alt_slo: Annotated[
        list[str] | None,
        typer.Option(
            "--alt-slo",
            help="Also write leaderboard.alt-slo.* judged with this SLO target replaced, "
            "repeatable: tpot_ms.p95=100 or max_error_rate=0.02. The main leaderboard "
            "keeps the experiments' SLO.",
        ),
    ] = None,
) -> None:
    """Leaderboard with a summary on top and a competitiveness section (md, html, csv;
    latency at equal load in leaderboard.equal_load.csv, competitiveness in
    leaderboard.competitiveness.csv), ranked by $/1M output tokens at SLO."""
    from loom_bench.prices import load_competitors
    from loom_bench.report import render_leaderboard, write_reports
    from loom_bench.report.format import describe_slo

    results, cold = _analyze(db, experiment)
    registry, competitors = load_registry(), load_competitors()
    alt, alt_cold = _analyze(db, experiment, slo_overrides=alt_slo) if alt_slo else ([], {})
    rendered = render_leaderboard(
        results,
        cold_starts=cold,
        price_book=load_prices(),
        registry=registry,
        competitors=competitors,
        alt_results=alt or None,
    )
    console.print(Markdown(rendered["md"]))
    _written(write_reports(out, leaderboard=rendered))
    if alt_slo:
        declared = describe_slo(results[0].goodput.slo) if results else "?"
        used = describe_slo(alt[0].goodput.slo) if alt else "?"
        title = (
            f"Alternative SLO view, not the experiments' SLO: {used} "
            f"(the experiments declare {declared}; the main leaderboard uses that)"
        )
        rendered_alt = render_leaderboard(
            alt,
            cold_starts=alt_cold,
            price_book=load_prices(),
            title=title,
            registry=registry,
            competitors=competitors,
            view_note=f"Alternative SLO view ({used}), not the declared SLO ({declared}).",
        )
        console.print(Markdown(rendered_alt["md"]))
        _written(write_reports(out, **{"leaderboard.alt-slo": rendered_alt}))


@app.command()
def competitiveness(
    experiment: ExperimentsOpt = None,
    out: ReportDirOpt = Path("reports"),
    db: DbOpt = None,
    include_aggregators: Annotated[bool, typer.Option(help="Include resellers.")] = False,
    include_unverified: Annotated[bool, typer.Option(help="Include unverified listings.")] = False,
) -> None:
    """Our cost at SLO and price vs competitors' list prices, with margin flags."""
    from loom_bench.prices import load_competitors
    from loom_bench.report import render_competitiveness, write_reports

    results, _ = _analyze(db, experiment)
    rendered = render_competitiveness(
        results,
        load_registry(),
        load_competitors(),
        price_book=load_prices(),
        include_aggregators=include_aggregators,
        include_unverified=include_unverified,
    )
    console.print(Markdown(rendered["md"]))
    _written(write_reports(out, competitiveness=rendered))


@app.command("compare")
def compare_cmd(
    a: Annotated[str, typer.Argument(help="Experiment id or unique prefix (A).")],
    b: Annotated[str, typer.Argument(help="Experiment id or unique prefix (B).")],
    match_by: Annotated[
        Literal["config_hash", "cell_key", "workload"],
        typer.Option(help="How sweeps are paired across A and B."),
    ] = "config_hash",
    tolerance: Annotated[float, typer.Option(help="Relative difference accepted.")] = 0.10,
    cell_a: Annotated[
        list[str] | None,
        typer.Option("--cell-a", help="Only these cells of A (cell key; repeatable)."),
    ] = None,
    cell_b: Annotated[
        list[str] | None,
        typer.Option("--cell-b", help="Only these cells of B (cell key; repeatable)."),
    ] = None,
    out: Annotated[Path | None, typer.Option("--out", help="Write compare.md/json here.")] = None,
    db: DbOpt = None,
) -> None:
    """Per-metric deltas between two experiments, judged on the cells and loads both ran.

    Exit 0 when every matched metric is within normal variance, 6 when one is outside,
    2 when nothing matched. Cells or loads in only one experiment are listed, not judged,
    and so are config differences between paired sweeps (--match-by cell_key/workload).
    --cell-a/--cell-b keep only some cells of a side, e.g. one engine's sweep of a
    multi-cell experiment against another experiment's other engine, matched by workload.
    """
    from loom_bench.report import write_reports
    from loom_bench.report.compare import compare, render_json
    from loom_bench.store import repo
    from loom_bench.store.db import session_scope

    with session_scope(_db(db)) as s:
        id_a, id_b = (_experiment_ids(s, [ref])[0] for ref in (a, b))
        runs_a = repo.list_runs(s, experiment_id=id_a)
        runs_b = repo.list_runs(s, experiment_id=id_b)
    for exp_id, runs, keep, label in (
        (id_a, runs_a, cell_a, "--cell-a"),
        (id_b, runs_b, cell_b, "--cell-b"),
    ):
        known = sorted({r.cell_key for r in runs if r.cell_key is not None})
        unknown = sorted(set(keep or ()) - set(known))
        if unknown:
            err.print(
                f"[red]{label}: {exp_id} has no cell {', '.join(unknown)}[/red] "
                f"(its cells: {', '.join(known) or 'none'})"
            )
            raise typer.Exit(EXIT_INVALID)
    if cell_a:
        runs_a = [r for r in runs_a if r.cell_key in cell_a]
    if cell_b:
        runs_b = [r for r in runs_b if r.cell_key in cell_b]
    if not runs_a or not runs_b:
        err.print("[red]both experiments need runs")
        raise typer.Exit(EXIT_INVALID)
    try:
        c = compare(
            runs_a,
            runs_b,
            match_by=match_by,
            rel_tol=tolerance,
            label_a=str(id_a),
            label_b=str(id_b),
        )
    except ValueError as e:  # e.g. two sweeps of one side share a workload
        err.print(f"[red]cannot pair the sweeps:[/red] {e} (keep one with --cell-a/--cell-b)")
        raise typer.Exit(EXIT_INVALID) from None
    md = render_compare_markdown(c)
    console.print(Markdown(md))
    if out is not None:
        _written(write_reports(out, compare={"md": md, "json": render_json(c)}))
    if c.verdict == "nothing_matched":
        err.print(
            f"[red]nothing to compare:[/red] no sweep or load point of {id_a} matches one "
            f"of {id_b} by {match_by} (try --match-by cell_key or workload)"
        )
        raise typer.Exit(EXIT_INVALID)
    raise typer.Exit(EXIT_OK if c.within_normal_variance else EXIT_MISMATCH)


@quality_app.command("run")
def quality_run(
    suite: Annotated[str, typer.Argument(help="Suite name (bench/evals/<name>.yaml) or path.")],
    base_url: Annotated[str, typer.Option(help="OpenAI-compatible base URL, with /v1.")],
    model: Annotated[str, typer.Option(help="Served model name.")],
    out: Annotated[Path, typer.Option("--out", help="Per-item samples JSON.")] = Path(
        "quality-samples.json"
    ),
    only: Annotated[list[str] | None, typer.Option(help="Run only these tasks.")] = None,
    allow_code_exec: Annotated[
        bool, typer.Option(help="Run code_exec tasks (executes model output in the sandbox).")
    ] = False,
) -> None:
    """Run a pinned suite against one endpoint and print per-task scores."""
    from loom_bench.experiment import load_quality_suite
    from loom_bench.quality.runner import run_suite
    from loom_bench.runner import write_samples

    with _invalid_input(f"invalid quality suite {suite}"):
        s = load_quality_suite(suite)
    result = asyncio.run(
        run_suite(
            s,
            base_url,
            model,
            workdir=out.parent / f"{out.stem}-work",
            allow_code_exec=allow_code_exec,
            only=only,
        )
    )
    table = Table(title=f"Suite {result.suite} on {model}")
    for col in ("task", "n", "score", "95% CI"):
        table.add_column(col)
    for name, run in result.tasks.items():
        est = run.estimate
        ci = "-" if est.lo is None else f"{est.lo:.3f} .. {est.hi:.3f}"
        table.add_row(name, str(est.n), f"{est.mean:.3f}", ci)
    console.print(table)
    console.print(f"wrote {write_samples(out, suite, result)}")


@quality_app.command("job")
def quality_job(
    in_: Annotated[Path, typer.Option("--in", help="EvalJob JSON.")],
    out: Annotated[Path, typer.Option("--out", help="Where to write the EvalJobResult JSON.")],
) -> None:
    """Execute one EvalJob here (used on GPU hosts); harness output goes next to --out."""
    from loom_bench.jobs import EvalJob
    from loom_bench.quality.runner import execute_eval_job

    with _invalid_input(f"invalid eval job {in_}"):
        job = EvalJob.model_validate_json(in_.read_text())
    workdir = out.parent / f"eval-{job.run_id}"
    try:
        result = asyncio.run(execute_eval_job(job, workdir))
    except Exception as e:
        err.print(f"[red]eval job {job.run_id} failed:[/red] {type(e).__name__}: {e}")
        raise typer.Exit(EXIT_FAILED) from None
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(result.model_dump_json())


@quality_app.command("gate")
def quality_gate(
    baseline: Annotated[str, typer.Option(help="Experiment id or config hash of the baseline.")],
    candidate: Annotated[str, typer.Option(help="Experiment id or config hash to gate.")],
    suite: Annotated[
        str | None, typer.Option(help="Suite for the policy (default: the one recorded).")
    ] = None,
    db: DbOpt = None,
) -> None:
    """Re-decide the gate from stored per-item samples; exit 7 when blocked (any verdict
    but a pass). The policy (--suite, else the recorded suite) must be at least as
    strict as the recorded suite and as the policy stored with the pair's latest
    decision, with the same bootstrap seed and draw count; exit 2 otherwise."""
    from loom_bench.runner import gate_stored

    with _invalid_input("cannot re-decide the gate"):
        decision, base_hash, cand_hash = gate_stored(_db(db), baseline, candidate, suite=suite)
    console.print(f"baseline {base_hash[:12]} -> candidate {cand_hash[:12]}")
    console.print(decision.summary())
    raise typer.Exit(EXIT_GATE_BLOCKED if decision.blocked else EXIT_OK)


SiteConfigOpt = Annotated[
    Path | None, typer.Option("--config", help="Site config YAML (default site/config.yaml).")
]


@site_app.command("export")
def site_export(
    experiment: Annotated[
        list[str] | None,
        typer.Option(
            "--experiment",
            "-e",
            help="Experiment id or unique prefix, repeatable (default: the experiments "
            "pinned in the site config under publish.experiments).",
        ),
    ] = None,
    out: Annotated[Path | None, typer.Option("--out", help="Snapshot directory.")] = None,
    slo: Annotated[
        Path | None, typer.Option(help="SLO YAML, if the runs do not record one.")
    ] = None,
    config: SiteConfigOpt = None,
    db: DbOpt = None,
) -> None:
    """Write the results snapshot the site shows (default site/data).

    Without -e it exports exactly the experiments pinned in site/config.yaml
    (publish.experiments); there is no "newest of each name" default. With -e the
    snapshot is for a preview unless the same experiments are pinned: the deploy
    workflow's `bench site build --require-pinned` refuses anything else.
    """
    from loom_bench.site import export_snapshot, load_site_config
    from loom_bench.site.config import DEFAULT_SITE_CONFIG, DEFAULT_SNAPSHOT_DIR
    from loom_bench.slo import Slo
    from loom_bench.store.db import session_scope
    from loom_bench.store.models import BenchExperiment

    out = out or DEFAULT_SNAPSHOT_DIR
    config = config or DEFAULT_SITE_CONFIG
    with _invalid_input(f"invalid SLO file {slo}"):
        target = Slo.from_yaml(slo.read_text(encoding="utf-8")) if slo else None
    with _invalid_input(f"invalid site config {config}"):
        pinned = load_site_config(config).publish.experiments
    chosen: Sequence[str | uuid.UUID] = experiment or pinned
    with session_scope(_db(db)) as s, _invalid_input("cannot export the snapshot"):
        manifest = export_snapshot(s, out, chosen, slo=target)
        table = Table(
            title="Experiments chosen with -e" if experiment else f"Experiments pinned in {config}"
        )
        for col in ("experiment", "name", "status", "created"):
            table.add_column(col)
        for exp_id in manifest.experiment_ids:
            row = s.get(BenchExperiment, uuid.UUID(exp_id))
            assert row is not None
            table.add_row(exp_id, row.name, row.status, f"{row.created_at:%Y-%m-%d %H:%M}")
    if manifest.experiment_ids:
        console.print(table)
    configs = sum(m.configs for m in manifest.models)
    console.print(
        f"wrote {out}: {len(manifest.experiment_ids)} experiments, {configs} configs, "
        f"{manifest.run_count} runs"
    )
    if not chosen:
        console.print(
            f"[yellow]no experiments pinned in {config} (publish.experiments): "
            "the snapshot has no results"
        )
    elif experiment and set(manifest.experiment_ids) != {str(i) for i in pinned}:
        console.print(
            f"[yellow]these are not the experiments pinned in {config} (publish.experiments): "
            "use this snapshot for a local preview, or pin them before committing it; "
            "the deploy build refuses it until then"
        )


@site_app.command("build")
def site_build(
    data: Annotated[Path | None, typer.Option(help="Snapshot directory.")] = None,
    config: SiteConfigOpt = None,
    out: Annotated[Path | None, typer.Option("--out", help="Build directory.")] = None,
    require_pinned: Annotated[
        bool,
        typer.Option(
            "--require-pinned",
            help="Refuse a snapshot that does not hold exactly the experiments pinned in "
            "the site config (the deploy workflow sets this).",
        ),
    ] = False,
) -> None:
    """Render the static site from a snapshot (default site/data -> site/_build)."""
    from loom_bench.site import build_site, load_site_config, load_snapshot
    from loom_bench.site.config import (
        DEFAULT_BUILD_DIR,
        DEFAULT_SITE_CONFIG,
        DEFAULT_SNAPSHOT_DIR,
    )
    from loom_bench.site.snapshot import check_pinned

    out = out or DEFAULT_BUILD_DIR
    data = data or DEFAULT_SNAPSHOT_DIR
    with _invalid_input("cannot build the site"):
        cfg = load_site_config(config or DEFAULT_SITE_CONFIG)
        if require_pinned:
            check_pinned(load_snapshot(data).manifest, cfg.publish.experiments)
        pages = build_site(data, out, cfg)
    console.print(f"wrote {len(pages)} pages to {out}")


@waitlist_app.command("count")
def waitlist_count_cmd(
    db: DbOpt = None,
    record: Annotated[
        bool, typer.Option(help="Also add the count to the table in docs/waitlist.md.")
    ] = True,
    docs: Annotated[Path | None, typer.Option(help="Waitlist doc to record into.")] = None,
    source: Annotated[str, typer.Option(help="Source column text.")] = "waitlist_signups table",
) -> None:
    """Count signups in `waitlist_signups` and record it as a demand signal."""
    from loom_bench.site import record_count, waitlist_count
    from loom_bench.store.db import session_scope

    with session_scope(_db(db)) as s:
        count = waitlist_count(s)
    console.print(f"{count} signups")
    if record:
        console.print(f"recorded in {record_count(docs, count, source)}")


@app.command("draft-misses")
def draft_misses_cmd(
    experiment: Annotated[str, typer.Argument(help="Experiment id or unique prefix.")],
    cell: Annotated[str, typer.Option(help="Cell key of a speculating config.")],
    workload: Annotated[str | None, typer.Option(help="Only this workload label.")] = None,
    threshold: Annotated[
        float, typer.Option(help="Tokens per chunk at or below which a request counts as low.")
    ] = 1.2,
    out: Annotated[Path | None, typer.Option("--out", help="Write draft_misses.md/json.")] = None,
    db: DbOpt = None,
) -> None:
    """Which outputs the EAGLE3 draft could not predict: per request, tokens per chunk
    against the share of output tokens outside the draft head's vocabulary and how
    repetitive the output is. Needs runs stored with the variant's `store_output_text`.
    The head (repo, revision) is read from the runs' speculative config; its vocabulary
    and the target's tokenizer are fetched from Hugging Face (a few hundred KB)."""
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer as HfTok

    from loom_bench.report.draft_misses import analyze_outputs, draft_vocab_from_hub, markdown
    from loom_bench.store import repo
    from loom_bench.store.db import session_scope
    from loom_bench.store.parquet import read_requests

    with session_scope(_db(db)) as s:
        (exp_id,) = _experiment_ids(s, [experiment])
        runs = [
            r
            for r in repo.list_runs(s, experiment_id=exp_id)
            if r.cell_key == cell
            and (workload is None or r.workload == workload)
            and r.status == "completed"
            and r.requests_uri
        ]
    if not runs:
        err.print(f"[red]no completed runs of cell {cell!r} in {exp_id}")
        raise typer.Exit(EXIT_INVALID)
    prov = runs[0].provenance
    spec = (prov.get("engine") or {}).get("args", {}).get("speculative_config") or {}
    if not spec.get("model") or not spec.get("revision"):
        err.print(f"[red]cell {cell!r} has no draft model in its speculative config: {spec}")
        raise typer.Exit(EXIT_INVALID)
    model = prov["model"]
    tok_path = hf_hub_download(model["repo"], "tokenizer.json", revision=model["revision"])
    tok = HfTok.from_file(tok_path)
    report = analyze_outputs(
        ((str(r.id), rec) for r in runs for rec in read_requests(str(r.requests_uri))),
        encode=lambda text: tok.encode(text, add_special_tokens=False).ids,
        decode_token=lambda i: tok.decode([i]),
        draft_vocab=draft_vocab_from_hub(spec["model"], spec["revision"]),
        threshold=threshold,
    )
    text = markdown(report)
    console.print(Markdown(text))
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / "draft_misses.md").write_text(text + "\n")
        (out / "draft_misses.json").write_text(report.model_dump_json(indent=2))
        console.print(f"wrote {out / 'draft_misses.md'}, {out / 'draft_misses.json'}")


# `bench roofline` and `bench profile ...` live in their own package.
from loom_bench.profile.cli import register as _register_profile  # noqa: E402

_register_profile(app)
