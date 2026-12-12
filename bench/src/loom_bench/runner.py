"""Experiment orchestration.

experiment row -> plan + cap check -> per host group: provision -> cold start ->
per cell (warm restart between configs): per workload, load points (fixed or
bisected on the SLO) x repetitions -> LoadJob -> provider.run_job -> Parquet +
summary + provenance -> EvalJob -> provider.run_eval (the baseline variant
captures the divergence reference; every other cell is scored against it and
gated against the baseline) -> teardown (always) -> completed, or failed when every
load run failed (`judge_runs`). With `quality.baseline` the baseline is a config
evaluated in an earlier experiment (`load_stored_baseline`): every cell is a candidate,
scored on that config's stored reference and gated against its stored samples.

A failed eval job does not end the experiment: it is recorded (event, experiment
reason, exit 8), the other engines still run, and a gate missing either side is
`inconclusive` and blocked. An eval whose divergence half failed keeps its task scores;
its gate (or, for a failed capture, every candidate's) has an inconclusive divergence
check with the error as reason, and the experiment ends with exit 8. Budget outcomes and
a lost host still end it.

Warmup is excluded from every summary and each load point is repeated; a single
repetition is never trusted (see `metrics.aggregate`).
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from loom_bench import __version__
from loom_bench.budget import (
    BudgetAbort,
    BudgetConfig,
    BudgetExceeded,
    BudgetGuard,
    BudgetStop,
    billable_spend,
    caps_for,
    is_billable,
)
from loom_bench.cost import PriceColumn, ReplicaPrices
from loom_bench.experiment import (
    Cell,
    Experiment,
    LoadSpec,
    StoredBaseline,
    WorkloadEntry,
    derive_seed,
    expand,
    hardware_for,
    load_quality_suite,
    mock_config_from_launch,
    tokenizer_for,
)
from loom_bench.jobs import DivergenceMode, EvalJob, LoadJob, LoadJobResult
from loom_bench.metrics.aggregate import AggregateSummary, aggregate_runs
from loom_bench.metrics.gpu import parse_gpu_record, summarize_gpu_record
from loom_bench.metrics.prometheus import summarize_scrapes
from loom_bench.metrics.summary import RunSummary, summarize_run
from loom_bench.mock.config import MockConfig
from loom_bench.plan import EVAL_CONCURRENCY, Estimator, Plan, build_plan
from loom_bench.prices import PriceBook, UnverifiedPriceError
from loom_bench.provenance import (
    ContentKind,
    DatasetInfo,
    EngineInfo,
    GitInfo,
    HardwareInfo,
    LoadgenInfo,
    LoadInfo,
    ModelInfo,
    ParallelismInfo,
    Provenance,
    WorkloadInfo,
    build_provenance,
    canonical_json,
    config_hash,
    git_info,
    to_jsonable,
)
from loom_bench.providers import make_provider
from loom_bench.providers.base import (
    Endpoint,
    EngineLaunch,
    EngineStartFailed,
    Host,
    HostLost,
    HostRequest,
    Provider,
    SpotInterrupted,
)
from loom_bench.quality.divergence import DivergenceResult, ReferenceLogprobs
from loom_bench.quality.gate import GateDecision, looser_than, recorded_policy
from loom_bench.quality.runner import (
    SuiteResult,
    TaskRun,
    gate_against_baseline,
    pool_replicates,
    record_gate,
    record_suite_result,
    score_estimate,
    suite_result_of,
)
from loom_bench.quality.sanity import SanityResult
from loom_bench.quality.suite import Suite, SuiteTask
from loom_bench.quality.tasks import build_task
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.records import LoadMode, Market
from loom_bench.refused_pods import (
    ACK_EVENT,
    HELD_EVENTS,
    refused_before_engine,
    refused_pod_refusals,
    write_record,
)
from loom_bench.registry import REPO_ROOT, ModelSpec, Registry, read_yaml
from loom_bench.report.analyze import costs_at, default_price_resolver
from loom_bench.report.compare import Comparison, compare
from loom_bench.run_record import write_run_record
from loom_bench.slo import bisect_next_load, find_goodput, slo_met
from loom_bench.store import repo
from loom_bench.store.db import session_scope
from loom_bench.store.models import (
    BenchEvalRun,
    BenchExperiment,
    BenchGateDecision,
    BenchRun,
    ExperimentStatus,
    TerminatedBy,
)
from loom_bench.store.parquet import write_requests
from loom_bench.workloads import WorkloadProfile

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 3
EXIT_BUDGET_STOP = 4
EXIT_BUDGET_ABORT = 5
EXIT_RUNS_FAILED = 8  # finished, but some load runs or quality evals failed

RUN_COMPLETED = "completed"
RUN_FAILED = "failed"
RUN_ABORTED = "aborted"
RUN_INTERRUPTED = "interrupted"  # spot reclaim
RUN_HOST_LOST = "host_lost"

RESOURCE_TYPES = {"aws_ec2": "ec2_instance", "runpod": "runpod_pod", "mock": "mock_server"}
# Providers whose jobs run on a GPU host and can sample nvidia-smi alongside the load.
GPU_SAMPLING_PROVIDERS = frozenset({"aws_ec2", "runpod"})


@dataclass
class RunnerContext:
    db_url: str | None
    out_dir: Path
    registry: Registry
    prices: PriceBook
    budget: BudgetConfig
    repo_dir: Path = REPO_ROOT
    provider: Provider | None = None  # default: make_provider(experiment.provider)
    # Pods refused before their engine started in the last RunPod run, named by the
    # operator after the owner was told (`--after-refused-pod`; `refused_pod_refusals`).
    after_refused_pods: frozenset[str] = frozenset()


class PlanRefused(Exception):
    def __init__(self, plan: Plan, experiment_id: uuid.UUID | None = None) -> None:
        super().__init__("; ".join(plan.refusals))
        self.plan = plan
        self.experiment_id = experiment_id


class GoodputCost(BaseModel):
    hourly_micros: int | None
    output_per_mtok_micros: int | None
    total_per_mtok_micros: int | None


class GoodputRow(BaseModel):
    """One sweep's goodput, priced per price column exactly as `bench report` prices it
    (`default_price_resolver`); `price_error` says why a column has no price."""

    cell: str
    config_hash: str
    workload: str
    load_mode: LoadMode
    points: list[tuple[float, bool]]
    max_load: float | None
    bracketed: bool
    trusted: bool
    output_tok_s: float | None
    costs: dict[PriceColumn, GoodputCost]
    price_error: str | None


@dataclass
class _Baseline:
    key: str  # the baseline cell's key; "<experiment[:8]>/<hash[:12]>" for a stored one
    config_hash: str
    result: SuiteResult
    # None when the suite has no divergence section, or its capture failed (`why`)
    reference: ReferenceLogprobs | None
    divergence_error: str | None = None
    # From an earlier experiment (`quality.baseline`): the gate pairs the tasks both
    # sides ran and lists the others as not gated.
    stored: bool = False


class GateRow(BaseModel):
    cell: str
    baseline: str
    decision: str  # pass | review | fail | inconclusive
    blocked: bool


@dataclass
class Outcome:
    experiment_id: uuid.UUID
    status: ExperimentStatus
    reason: str | None
    plan: Plan
    run_ids: list[uuid.UUID]
    spent_micros: int
    goodput: list[GoodputRow]
    exit_code: int
    events: list[dict[str, Any]] = field(default_factory=list)
    gates: list[GateRow] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(UTC)


def plan_experiment(
    exp: Experiment, ctx: RunnerContext, *, exclude: uuid.UUID | None = None
) -> tuple[list[Cell], Plan]:
    """Cells and plan. A stored quality baseline that cannot be loaded, or that cannot
    pair with this experiment's suite, is a refusal: found before anything is paid for."""
    cells = expand(exp, ctx.registry)
    with session_scope(ctx.db_url) as s:
        prior = billable_spend(s, exclude=exclude)
        refused = refused_pod_refusals(s, exp, ctx.after_refused_pods, exclude=exclude)
    caps = caps_for(exp.budget.max_spend, ctx.budget, prior)
    plan = build_plan(exp, cells, prices=ctx.prices, caps=caps)
    plan.refusals.extend(refused)
    quality = exp.quality
    if quality is not None and quality.baseline is not None:
        suite = quality.load()
        try:
            base = load_stored_baseline(ctx.db_url, quality.baseline, suite, quality.subset)
        except (LookupError, ValueError, OSError) as e:
            plan.refusals.append(f"quality.baseline: {e}")
        else:
            planned = {t.name for t in suite.select(quality.subset)}
            shared = sorted(planned & base.result.tasks.keys())
            note = f"quality gated against stored baseline {base.key} on {', '.join(shared)}"
            ungated = sorted(planned - base.result.tasks.keys())
            if ungated:
                note += f"; not gated (the baseline never ran them): {', '.join(ungated)}"
            plan.notes.append(note)
    return cells, plan


def load_stored_baseline(
    db_url: str | None, stored: StoredBaseline, suite: Suite, subset: str | None
) -> _Baseline:
    """The baseline config `stored` as its own experiment evaluated it: per-item samples,
    divergence reference and noise floor, checked against `suite` before anything runs.

    Raises LookupError when the experiment has no eval of that config (or its files are
    gone), ValueError when it cannot pair with `suite`: another suite, a failed
    divergence capture, a reference of another config or shape, no task in common with
    `subset`, or a native task whose version changed since (rerun the baseline).
    """
    with session_scope(db_url) as s:
        rows = list(
            s.scalars(
                select(BenchEvalRun)
                .where(
                    BenchEvalRun.experiment_id == stored.experiment,
                    BenchEvalRun.config_hash == stored.config_hash,
                )
                .order_by(BenchEvalRun.created_at.desc())
            )
        )
    label = f"{str(stored.experiment)[:8]}/{stored.config_hash[:12]}"
    if not rows:
        raise LookupError(
            f"experiment {stored.experiment} has no eval runs of config {stored.config_hash}"
        )
    uri = rows[0].samples_uri
    if uri is None:
        raise LookupError(f"the eval runs of {label} have no per-item samples")
    _, result = read_samples(uri)
    if result.suite != suite.suite:
        raise ValueError(f"{label} ran suite {result.suite}, this experiment runs {suite.suite}")
    divs = read_sample_divergences(uri)
    if divs.error is not None:
        raise ValueError(f"{label}'s divergence capture failed ({divs.error}): rerun it")
    reference = None
    if suite.divergence is not None:
        path = Path(uri).parent / "reference.json"
        if not path.is_file():
            raise LookupError(f"{label} has no divergence reference at {path}")
        reference = ReferenceLogprobs.model_validate_json(path.read_text())
        if reference.config_hash != stored.config_hash:
            raise ValueError(f"{path} was captured on config {reference.config_hash}")
        div = suite.divergence
        if (reference.top_k, reference.max_new_tokens) != (div.top_k, div.max_new_tokens):
            raise ValueError(
                f"{label}'s reference has top_k {reference.top_k} and {reference.max_new_tokens}"
                f" tokens; the suite asks for {div.top_k} and {div.max_new_tokens}"
            )
    tasks: list[SuiteTask] = suite.select(subset)
    if not {t.name for t in tasks} & result.tasks.keys():
        raise ValueError(
            f"{label} ran {sorted(result.tasks)}, none of the tasks this experiment runs"
        )
    # What can be checked before running; item ids, content hashes and data versions
    # are checked again by the gate.
    for t in tasks:
        ran = result.tasks.get(t.name)
        if ran is None:
            continue
        planned = t.planned_items()
        if planned is not None and planned != len(ran.items):
            raise ValueError(
                f"{t.name}: {label} scored {len(ran.items)} items, this run plans {planned}; "
                "they would not pair"
            )
        if t.kind == "lm_eval":  # lm-eval versions are known at run time
            continue
        version = build_task(t.kind, t.name, t.params).version
        if ran.version.split("+", 1)[0] != version:
            raise ValueError(
                f"{t.name}: {label} ran version {ran.version}, this suite runs {version}; "
                "rerun the baseline"
            )
    return _Baseline(
        key=label,
        config_hash=stored.config_hash,
        result=result,
        reference=reference,
        stored=True,
    )


def _host_request(exp: Experiment, cell: Cell, experiment_id: uuid.UUID) -> HostRequest:
    hw = cell.hardware
    return HostRequest(
        cloud=hw.get("cloud"),
        region=hw.get("region"),
        instance_type=hw.get("instance_type"),
        market=Market(hw.get("market", Market.LOCAL.value)),
        gpus=cell.gpus,
        disk_gb=hw.get("disk_gb", 0),
        image=cell.launch.image or None,
        ttl_s=exp.budget.ttl_s,
        tags={
            "loom:experiment": str(experiment_id),
            "loom:experiment-name": exp.name,
        },
    )


def _extra_body(cell: Cell, profile: WorkloadProfile) -> dict[str, Any]:
    kwargs = cell.spec.engine.chat_template_kwargs
    if kwargs and profile.endpoint == "chat":
        return {"chat_template_kwargs": dict(kwargs)}
    return {}


def _engine_args(cell: Cell) -> dict[str, Any]:
    """Engine args as configured; for the mock, its settings that differ from defaults."""
    if cell.mock is None:
        return dict(cell.spec.engine.args)
    defaults = MockConfig().model_dump()
    return {
        k: v
        for k, v in cell.mock.model_dump().items()
        if k != "models" and (k not in defaults or v != defaults[k])
    }


class _Executor:
    """Runs the cells of one experiment; owns hosts until they are torn down."""

    def __init__(
        self,
        exp: Experiment,
        ctx: RunnerContext,
        *,
        experiment_id: uuid.UUID,
        git: GitInfo,
        guard: BudgetGuard,
        provider: Provider,
        plan: Plan,
        workloads: Sequence[tuple[WorkloadEntry, WorkloadProfile]],
        repetitions: Sequence[int],
        stored_baseline: _Baseline | None = None,
    ) -> None:
        self.exp = exp
        self.ctx = ctx
        self.experiment_id = experiment_id
        self.git = git
        self.guard = guard
        self.provider = provider
        self.est = Estimator(exp)
        self.hourly = {h.key: h.hourly_micros for h in plan.hosts}
        self.workloads = workloads
        self.repetitions = repetitions
        self.run_dir = ctx.out_dir / str(experiment_id)
        self.live: dict[str, Host] = {}
        self.recorded: set[str] = set()
        self.done: dict[tuple[str, str, float, int], RunSummary] = {}
        self.run_ids: list[uuid.UUID] = []
        self.run_statuses: Counter[str] = Counter()
        self.goodput: list[GoodputRow] = []
        self.events: list[dict[str, Any]] = []
        self.suite = exp.quality.load() if exp.quality is not None else None
        self.baselines: dict[str, _Baseline] = {}
        self.stored_baseline = stored_baseline  # gates every cell when set
        self.failed_baselines: dict[str, tuple[Cell, str]] = {}  # knobs -> (cell, why)
        self.eval_statuses: Counter[str] = Counter()
        self.divergence_failures = 0  # evals whose scores stand but whose divergence failed
        self.eval_hosts: set[str] = set()  # hosts whose client env has the eval harness
        self.gates: list[GateRow] = []

    def event(self, kind: str, **data: Any) -> None:
        entry = {"at": _now().isoformat(), "kind": kind, **data}
        self.events.append(entry)
        with (self.run_dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(canonical_json(entry) + "\n")

    def _provider_events(self) -> None:
        """Write the events a provider recorded about its hosts (`take_events`, optional:
        the runpod provider's create and terminate answers and refused placements). A
        pod refused before its engine started (`pod_refused`), and a create whose pod is
        not known (`pod_create_unknown`, $0), also go into the bench's spend
        (`BudgetGuard.add_refused`), where max_spend, the overall cap and the next `bench
        plan` read them."""
        take = getattr(self.provider, "take_events", None)
        if take is None:
            return
        for entry in take():
            data = dict(entry)
            kind = str(data.pop("kind"))
            self.event(kind, **data)
            if kind in HELD_EVENTS:
                self.guard.add_refused(data, at=_now())

    # --- hosts -----------------------------------------------------------------

    async def _provision(self, cell: Cell) -> Host:
        self.guard.check_next(
            self.est.cold_start_s(cell),
            extra_hourly_micros=self.hourly[cell.host_key],
            what=f"provisioning {cell.host_key}",
        )
        # Not cancellable: a half-created host must come back so it can be torn down.
        try:
            host = await self.provider.provision(_host_request(self.exp, cell, self.experiment_id))
        finally:
            self._provider_events()
        self.live[host.host_id] = host
        self.guard.add_host(host)
        if host.provider in RESOURCE_TYPES:  # local endpoints are not ours to reap
            with session_scope(self.ctx.db_url) as s:
                repo.record_resource(
                    s,
                    provider=host.provider,
                    resource_type=RESOURCE_TYPES[host.provider],
                    resource_id=host.host_id,
                    # Where it runs: aws_ec2 may launch outside the requested region.
                    region=host.info.get("region") or host.request.region,
                    experiment_id=self.experiment_id,
                    tags=host.info.get("tags", host.request.tags),
                    created_at=host.launched_at,
                    ttl_at=host.ttl_at,
                )
            self.recorded.add(host.host_id)
        self.event("provisioned", host=host.host_id, hourly_micros=host.hourly_micros)
        return host

    async def teardown(self, host: Host) -> None:
        try:
            await self.provider.teardown(host)
        except Exception:
            log.exception("teardown of %s failed; its TTL and the reaper remain", host.host_id)
            self.event("teardown_failed", host=host.host_id)
            raise
        finally:
            self.guard.remove_host(host, at=_now())
            self.live.pop(host.host_id, None)
            self._provider_events()
        if host.host_id in self.recorded:
            with session_scope(self.ctx.db_url) as s:
                repo.mark_terminated(
                    s, provider=host.provider, resource_id=host.host_id, by=TerminatedBy.RUNNER
                )
        self.event("torn_down", host=host.host_id)

    async def teardown_all(self) -> None:
        for host in list(self.live.values()):
            try:
                await self.teardown(host)
            except Exception:
                continue

    # --- cells -----------------------------------------------------------------

    def _baseline_for(self, cell: Cell) -> _Baseline | None:
        if self.stored_baseline is not None:
            return self.stored_baseline
        return self.baselines.get(canonical_json(cell.knobs))

    async def run(self, cells: Sequence[Cell]) -> None:
        if self.stored_baseline is not None:
            stored = self.stored_baseline
            self.event(
                "stored_baseline",
                baseline=stored.key,
                config_hash=stored.config_hash,
                tasks=sorted(stored.result.tasks),
                reference=stored.reference is not None,
            )
        if self.exp.quality is not None:  # baselines are evaluated before their candidates
            base = self.exp.quality.baseline_variant
            cells = sorted(cells, key=lambda c: c.variant != base)
        groups: dict[str, list[Cell]] = {}
        for cell in cells:
            groups.setdefault(cell.host_key, []).append(cell)
        for group in groups.values():
            await self._run_group(group)

    async def _run_group(self, cells: list[Cell]) -> None:
        pending = list(cells)
        interrupted = False
        while pending:
            host = await self._provision(pending[0])
            try:
                started: list[Cell] = []  # this host's cells so far, in start order
                while pending:
                    await self._run_cell(host, pending[0], started)
                    started.append(pending.pop(0))
            except SpotInterrupted as e:
                self.event(
                    "spot_interruption",
                    host=host.host_id,
                    cell=pending[0].key,
                    reason_code=e.reason_code,
                    seconds_since_launch=e.seconds_since_launch,
                )
                if interrupted:
                    raise
                interrupted = True
                log.warning(
                    "spot interruption on %s; retrying %s on a new host",
                    host.host_id,
                    pending[0].key,
                )
            finally:
                if host.host_id in self.live:
                    await self.teardown(host)

    async def _run_cell(self, host: Host, cell: Cell, started: Sequence[Cell]) -> None:
        warm = bool(started)
        start_s = self.est.warm_start_s(started, cell) if warm else self.est.cold_start_s(cell)
        self.guard.check_next(start_s, what=f"starting {cell.key}")
        if warm:
            await self.guard.guarded(self.provider.stop_engine(host))
        try:
            endpoint = await self.guard.guarded(
                self.provider.start_engine(host, cell.launch, warm=warm)
            )
        except EngineStartFailed as e:
            self.event(
                "engine_start_failed",
                host=host.host_id,
                cell=cell.key,
                warm=warm,
                stages=e.stages,
                system=e.system,
                error=str(e)[-2000:],
            )
            raise
        stages = endpoint.start_stages
        with session_scope(self.ctx.db_url) as s:
            repo.record_cold_start(
                s,
                experiment_id=self.experiment_id,
                kind="warm" if warm else "cold",
                stages=stages,
                total_s=max(stages.values(), default=0.0),
                resource_id=host.host_id,
                config_hash=cell.config_hash,
            )
        self.event(
            "engine_started",
            host=host.host_id,
            cell=cell.key,
            warm=warm,
            stages=stages,
            system=endpoint.system,
        )
        for entry, profile in self.workloads:
            await self._run_workload(host, cell, endpoint, entry, profile)
        if self.exp.profile is not None:
            # Profile windows: extra jobs, never load runs (loom_bench.profile.capture).
            from loom_bench.profile.capture import run_profiles

            await run_profiles(self, host, cell, endpoint)
        if self.suite is not None:
            await self._run_quality_or_record_failure(host, cell, endpoint, self.suite)

    def _eval_job(
        self, cell: Cell, endpoint: Endpoint, suite: Suite, *, with_divergence: bool = True
    ) -> EvalJob:
        quality = self.exp.quality
        assert quality is not None
        divergence: DivergenceMode | None = None
        reference = None
        if suite.divergence is not None and with_divergence:
            if cell.variant == quality.baseline_variant:
                divergence = "capture_and_floor"
            elif (base := self._baseline_for(cell)) is not None and base.reference is not None:
                divergence, reference = "score", base.reference
            # no baseline results or reference (its eval or capture failed): nothing to
            # score divergence against
        return EvalJob(
            run_id=str(uuid.uuid4()),
            suite=suite,
            tasks=quality.task_names(suite),
            base_url=endpoint.base_url,
            served_model=endpoint.served_model,
            extra_body=suite.extra_body(),
            allow_code_exec=quality.allow_code_exec,
            tokenizer=cell.tokenizer,
            seed=suite.seed,
            concurrency=EVAL_CONCURRENCY,
            divergence=divergence,
            reference=reference,
        )

    async def _run_quality_or_record_failure(
        self, host: Host, cell: Cell, endpoint: Endpoint, suite: Suite
    ) -> None:
        """Run the quality suite; a failed eval is recorded and the experiment goes on.

        Budget outcomes and a lost host still propagate: they end the experiment.
        """
        quality = self.exp.quality
        assert quality is not None
        try:
            await self._run_quality(host, cell, endpoint, suite)
        except (BudgetExceeded, HostLost):
            raise
        except Exception as e:
            reason = f"{type(e).__name__}: {e}"
            log.exception("quality suite on %s failed", cell.key)
            self.eval_statuses[RUN_FAILED] += 1
            self.event("quality_failed", cell=cell.key, config_hash=cell.config_hash, error=reason)
            if cell.variant == quality.baseline_variant:
                self.failed_baselines[canonical_json(cell.knobs)] = (cell, reason)
            else:
                base = self._baseline_for(cell)
                self._record_inconclusive(
                    cell,
                    (base.key, base.config_hash) if base else None,
                    f"candidate eval failed: {reason}",
                )
            return
        self.eval_statuses[RUN_COMPLETED] += 1

    def _record_inconclusive(
        self, cell: Cell, baseline: tuple[str, str] | None, reason: str
    ) -> None:
        """A gate with a side missing: inconclusive and blocked, never a pass.
        `baseline` is (key, config hash) when the baseline is known."""
        key, base_hash = baseline or ("", "")
        with session_scope(self.ctx.db_url) as s:
            repo.record_gate_decision(
                s,
                experiment_id=self.experiment_id,
                baseline_config_hash=base_hash,
                candidate_config_hash=cell.config_hash,
                decision="inconclusive",
                details={"decision": "inconclusive", "blocked": True, "reasons": [reason]},
            )
        row = GateRow(
            cell=cell.key,
            baseline=key,
            decision="inconclusive",
            blocked=True,
        )
        self.gates.append(row)
        self.event("gate", **row.model_dump(), reasons=[reason])

    async def _run_quality(self, host: Host, cell: Cell, endpoint: Endpoint, suite: Suite) -> None:
        quality = self.exp.quality
        assert quality is not None
        is_baseline = cell.variant == quality.baseline_variant
        # The last pass also runs the divergence half (after its tasks); the others only
        # score the tasks. Last, so an engine the divergence requests take down costs only
        # the divergence: 46938d1f's engine died in pass 1's divergence, and pass 2
        # found it dead and lost the whole suite.
        last = quality.replicates - 1
        job = self._eval_job(cell, endpoint, suite)
        passes = []
        for rep in range(quality.replicates):
            this = (
                job if rep == last else self._eval_job(cell, endpoint, suite, with_divergence=False)
            )
            setup = 0.0 if host.host_id in self.eval_hosts else self.est.eval_setup_s()
            self.guard.check_next(
                self.est.eval_s(cell, divergence=rep == last) + setup,
                what=f"quality suite pass {rep + 1}/{quality.replicates} on {cell.key}",
            )
            got = await self.guard.guarded(self.provider.run_eval(host, this))
            self.eval_hosts.add(host.host_id)
            passes.append(got)
        out = passes[last]
        result = pool_replicates([suite_result_of(p) for p in passes])
        if out.divergence_error is not None:
            self.divergence_failures += 1
            self.event(
                "divergence_failed",
                cell=cell.key,
                config_hash=cell.config_hash,
                mode=job.divergence,
                error=out.divergence_error,
            )
        evals_dir = self.run_dir / "evals" / cell.config_hash[:16]
        samples = write_samples(
            evals_dir / "samples.json",
            quality.suite,
            result,
            divergence=out.divergence,
            reference_config_hash=job.reference.config_hash if job.reference else None,
            self_divergence=out.reference.self_divergence if out.reference else None,
            divergence_error=out.divergence_error,
        )
        prov = build_provenance(cell.config, **self._serving_sections(host, cell, endpoint))
        with session_scope(self.ctx.db_url) as s:
            record_suite_result(
                s,
                experiment_id=self.experiment_id,
                config_hash=cell.config_hash,
                result=result,
                provenance=prov,
                samples_uri=str(samples),
            )
        scores = {name: run.estimate.mean for name, run in result.tasks.items()}
        seconds = {name: round(run.seconds, 1) for name, run in result.tasks.items()}
        self.event(
            "quality",
            cell=cell.key,
            suite=result.suite,
            eval_job=job.run_id,
            scores=scores,
            seconds=seconds,
            replicates=result.replicates,
            replicate_means={
                name: run.provenance.get("replicate_means") for name, run in result.tasks.items()
            },
        )
        if is_baseline:
            reference = None
            if out.reference is not None:
                reference = out.reference.model_copy(
                    update={"config_hash": cell.config_hash, "provenance": to_jsonable(prov)}
                )
                path = evals_dir / "reference.json"
                path.write_text(reference.model_dump_json())
                floor = reference.self_divergence
                self.event(
                    "reference_captured",
                    cell=cell.key,
                    config_hash=cell.config_hash,
                    prompts=len(reference.prompts),
                    path=str(path),
                    self_divergence=None if floor is None else floor.model_dump(mode="json"),
                )
            self.baselines[canonical_json(cell.knobs)] = _Baseline(
                cell.key, cell.config_hash, result, reference, out.divergence_error
            )
            return
        base = self._baseline_for(cell)
        if base is None:
            failed = self.failed_baselines.get(canonical_json(cell.knobs))
            if failed is None:
                self._record_inconclusive(cell, None, "its baseline cell has no quality results")
            else:
                self._record_inconclusive(
                    cell,
                    (failed[0].key, failed[0].config_hash),
                    f"baseline eval failed: {failed[1]}",
                )
            return
        decision = gate_against_baseline(
            base.result,
            result,
            suite,
            out.divergence,
            self_divergence=base.reference.self_divergence if base.reference else None,
            divergence_error=_missing_divergence(suite, base, out.divergence_error),
            only_shared_tasks=base.stored,
        )
        with session_scope(self.ctx.db_url) as s:
            record_gate(
                s,
                experiment_id=self.experiment_id,
                baseline_config_hash=base.config_hash,
                candidate_config_hash=cell.config_hash,
                decision=decision,
            )
        row = GateRow(
            cell=cell.key,
            baseline=base.key,
            decision=decision.decision.value,
            blocked=decision.blocked,
        )
        self.gates.append(row)
        self.event("gate", **row.model_dump(), reasons=decision.reasons)

    async def _run_workload(
        self,
        host: Host,
        cell: Cell,
        endpoint: Endpoint,
        entry: WorkloadEntry,
        profile: WorkloadProfile,
    ) -> None:
        load, slo = entry.load, self.exp.slo
        points: list[tuple[float, AggregateSummary]] = []
        history: list[tuple[float, bool]] = []

        async def point(value: float) -> None:
            agg = await self._run_point(host, cell, endpoint, entry, profile, value)
            met = agg is not None and slo is not None and slo_met(slo, agg).met
            history.append((value, met))
            if agg is not None:
                points.append((value, agg))

        if load.values is not None:
            for value in load.values:
                await point(value)
        else:
            assert slo is not None
            while (nxt := next_search_load(load, history)) is not None:
                await point(nxt)

        if slo is None or not points:
            return
        goodput = find_goodput(slo, points, load.mode)
        prov = build_provenance(cell.config, **self._serving_sections(host, cell, endpoint))
        prices: ReplicaPrices | None = None
        try:
            prices = default_price_resolver(self.ctx.prices)(prov.model_dump(mode="json"))
            error = prices.missing
        except (KeyError, UnverifiedPriceError) as e:
            error = str(e)
        allocation = self.exp.cost_allocation.allocation()
        costs = {}
        for column in PriceColumn:
            hourly = prices.get(column) if prices else None
            cost = costs_at(hourly, goodput, allocation)
            costs[column] = GoodputCost(
                hourly_micros=hourly,
                output_per_mtok_micros=cost.output_per_mtok.value if cost else None,
                total_per_mtok_micros=cost.total_per_mtok.value if cost else None,
            )
        self.goodput.append(
            GoodputRow(
                cell=cell.key,
                config_hash=cell.config_hash,
                workload=entry.name,
                load_mode=load.mode,
                points=sorted(history),
                max_load=goodput.max_load,
                bracketed=goodput.bracketed,
                trusted=goodput.trusted,
                output_tok_s=goodput.output_tok_s.mean if goodput.output_tok_s else None,
                costs=costs,
                price_error=error,
            )
        )

    async def _run_point(
        self,
        host: Host,
        cell: Cell,
        endpoint: Endpoint,
        entry: WorkloadEntry,
        profile: WorkloadProfile,
        value: float,
    ) -> AggregateSummary | None:
        summaries = []
        for rep in self.repetitions:
            key = (cell.key, entry.name, value, rep)
            summary = self.done.get(key)
            if summary is None:
                summary = await self._run_once(host, cell, endpoint, entry, profile, value, rep)
            if summary is not None:
                self.done[key] = summary
                summaries.append(summary)
        return aggregate_runs(summaries) if summaries else None

    def _job(
        self,
        cell: Cell,
        endpoint: Endpoint,
        load: LoadSpec,
        profile: WorkloadProfile,
        value: float,
        seed: int,
    ) -> LoadJob:
        return LoadJob(
            run_id=str(uuid.uuid4()),
            base_url=endpoint.base_url,
            metrics_url=endpoint.metrics_url,
            engine=endpoint.engine,
            served_model=endpoint.served_model,
            loadgen=self.exp.loadgen,
            workload=profile.model_dump(mode="json"),
            tokenizer=cell.tokenizer,
            mode=load.mode,
            load_value=value,
            arrival=load.arrival_for(value) if load.mode is LoadMode.OPEN_LOOP else None,
            duration_s=load.duration_s,
            num_requests=load.num_requests,
            warmup_s=load.warmup_s or 0.0,
            warmup_requests=load.warmup_requests or 0,
            request_timeout_s=load.request_timeout_s,
            drain_timeout_s=load.drain_timeout_s,
            max_inflight=load.max_inflight,
            seed=seed,
            scrape_interval_s=load.scrape_interval_s,
            sample_gpu=self.exp.provider.kind in GPU_SAMPLING_PROVIDERS,
            extra_body=_extra_body(cell, profile),
            keep_output=cell.store_output_text,
        )

    def provenance(
        self,
        host: Host,
        cell: Cell,
        endpoint: Endpoint,
        entry: WorkloadEntry,
        profile: WorkloadProfile,
        mode: LoadMode,
        value: float,
        seed: int,
        rep: int,
    ) -> Provenance:
        dataset = DatasetInfo(**profile.dataset.model_dump()) if profile.dataset else DatasetInfo()
        return build_provenance(
            cell.config,
            **self._serving_sections(host, cell, endpoint),
            loadgen=LoadgenInfo(
                name=self.exp.loadgen, version=__version__ if self.exp.loadgen == "native" else None
            ),
            workload=WorkloadInfo(
                name=entry.name,
                profile_hash=config_hash(profile),
                content=ContentKind(profile.content),
            ),
            dataset=dataset,
            load=LoadInfo(mode=mode, value=value, seed=seed),
            repetition=rep,
        )

    def _serving_sections(self, host: Host, cell: Cell, endpoint: Endpoint) -> dict[str, Any]:
        """Provenance sections describing what served: git, engine, model, hardware, and
        the as-run price with its basis (never the budget accrual rate)."""
        system = endpoint.system
        launch, hw = cell.launch, cell.hardware
        image = launch.image or None
        digest = system.get("image_digest") or (
            image.split("@", 1)[1] if image and "@" in image else None
        )
        engine = system.get("engine") or endpoint.engine
        version = system.get("engine_version") or (
            cell.spec.engine.version if engine == cell.spec.engine.name else None
        )
        # Real instance types fix the GPU; local endpoints report nothing we can trust.
        gpu_type = system.get("gpu_name") or (
            cell.spec.hardware.gpu if hw.get("instance_type") else None
        )
        return dict(
            git=self.git,
            engine=EngineInfo(
                name=engine,
                version=version,
                image=image,
                image_digest=digest,
                args=_engine_args(cell),
            ),
            cuda_version=system.get("cuda_version"),
            driver_version=system.get("driver_version"),
            model=ModelInfo(
                repo=cell.spec.hf.repo,
                revision=cell.spec.hf.revision,
                quantization=cell.spec.quantization,
            ),
            hardware=HardwareInfo(
                gpu_type=gpu_type,
                gpu_count=system.get("gpu_count") or cell.gpus,
                instance_type=hw.get("instance_type"),
            ),
            parallelism=ParallelismInfo(
                tp=cell.spec.parallelism.tp,
                pp=cell.spec.parallelism.pp,
                ep=cell.spec.parallelism.ep,
            ),
            cloud=hw.get("cloud"),
            # The region the host ran in, which prices its as-run cost; the config (and
            # so its hash) keeps the experiment's region, so the same hardware in another
            # region compares as the same config.
            region=host.info.get("region") or hw.get("region"),
            market=host.request.market,
            hourly_micros=host.as_run_micros,
            price_basis=host.price_basis,
        )

    def _summarize(self, cell: Cell, endpoint: Endpoint, result: LoadJobResult) -> RunSummary:
        server = (
            summarize_scrapes(
                endpoint.engine,
                result.scrapes,
                speculative="--speculative-config" in cell.launch.args,
            )
            if result.scrapes
            else None
        )
        gpu = (
            summarize_gpu_record(parse_gpu_record(result.nvidia_smi_csv))
            if result.nvidia_smi_csv
            else None
        )
        window = result.t_measure_end_s - result.t_measure_start_s
        return summarize_run(
            result.request_records(),
            window_s=window if window > 0 else None,
            gpus=cell.gpus,
            slo=self.exp.slo,
            server=server,
            gpu=gpu,
        )

    def _record(
        self,
        *,
        run_id: uuid.UUID,
        cell: Cell,
        entry: WorkloadEntry,
        load: LoadSpec,
        value: float,
        rep: int,
        prov: Provenance,
        status: str,
        started_at: datetime,
        summary: dict[str, Any] | None = None,
        result: LoadJobResult | None = None,
    ) -> None:
        run_dir = self.run_dir / "runs" / str(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        requests_uri = (
            write_requests(result.request_records(), run_dir / "requests.parquet")
            if result is not None
            else None
        )
        (run_dir / "provenance.json").write_text(prov.model_dump_json(indent=2))
        with session_scope(self.ctx.db_url) as s:
            repo.record_run(
                s,
                run_id=run_id,
                experiment_id=self.experiment_id,
                config_hash=cell.config_hash,
                provenance=prov,
                status=status,
                summary=summary,
                cell_key=cell.key,
                workload=entry.name,
                load_mode=load.mode,
                load_value=value,
                repetition=rep,
                requests_uri=requests_uri,
                started_at=started_at,
                finished_at=_now(),
            )
        self.run_ids.append(run_id)
        self.run_statuses[status] += 1

    async def _run_once(
        self,
        host: Host,
        cell: Cell,
        endpoint: Endpoint,
        entry: WorkloadEntry,
        profile: WorkloadProfile,
        value: float,
        rep: int,
    ) -> RunSummary | None:
        load = entry.load
        label = f"{cell.key} / {entry.name} @ {value:g} rep {rep}"
        self.guard.check_next(self.est.run_s(cell, load, profile, value), what=f"run {label}")
        seed = derive_seed(self.exp.seed, entry.name, value, rep)
        job = self._job(cell, endpoint, load, profile, value, seed)
        prov = self.provenance(host, cell, endpoint, entry, profile, load.mode, value, seed, rep)
        started_at = _now()
        record = functools.partial(
            self._record,
            run_id=uuid.UUID(job.run_id),
            cell=cell,
            entry=entry,
            load=load,
            value=value,
            rep=rep,
            prov=prov,
            started_at=started_at,
        )
        try:
            result = await self.guard.guarded(self.provider.run_job(host, job))
        except BudgetExceeded:
            record(status=RUN_ABORTED)
            raise
        except HostLost as e:
            status = RUN_INTERRUPTED if isinstance(e, SpotInterrupted) else RUN_HOST_LOST
            record(status=status, summary={"error": str(e)})
            raise
        except Exception as e:
            log.exception("run %s failed", label)
            record(status=RUN_FAILED, summary={"error": f"{type(e).__name__}: {e}"})
            return None
        try:
            summary = self._summarize(cell, endpoint, result)
        except ValueError as e:
            record(
                status=RUN_FAILED, summary={"error": str(e), "client": result.meta}, result=result
            )
            return None
        doc = {
            **summary.model_dump(mode="json"),
            "client": {
                **result.meta,
                "timeline": result.timeline,
                "client_saturated_count": result.client_saturated_count,
            },
        }
        record(status=RUN_COMPLETED, summary=doc, result=result)
        log.info(
            "%s: p95 TTFT %s ms, %.1f out tok/s",
            label,
            _fmt(summary.ttft_ms.p95),
            summary.throughput.output_tok_s,
        )
        return summary


def next_search_load(load: LoadSpec, history: Sequence[tuple[float, bool]]) -> float | None:
    """The next point of `load.search` given the (load, met) points so far, or None when
    the search is done: converged, out of points, or about to repeat a load (closed-loop
    concurrency is rounded to whole requests)."""
    search = load.search
    assert search is not None
    if len(history) >= search.max_points:
        return None
    nxt = bisect_next_load(
        history,
        search.lo,
        search.hi,
        search.rel_tol,
        scale=search.scale,
        step=search.step,
        descend=search.descend,
    )
    if nxt is None:
        return None
    if load.mode is LoadMode.CLOSED_LOOP:
        nxt = float(max(round(nxt), 1))
    if any(v == nxt for v, _ in history):
        return None
    return nxt


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.1f}"


def judge_runs(
    statuses: Counter[str], evals: Counter[str] | None = None, divergence_failed: int = 0
) -> tuple[ExperimentStatus, str | None, int]:
    """The outcome of an experiment that ran to the end, from its load runs' and quality
    evals' statuses, and how many evals kept their scores but lost their divergence.

    Every load run failed: `failed`. Some load runs or any eval or divergence failed:
    `completed`, with the counts as the reason and a non-zero exit, so a sweep with holes
    never looks finished. Reports only use completed runs, and a gate missing a side (or
    its divergence) is inconclusive.
    """
    total = sum(statuses.values())
    bad = total - statuses[RUN_COMPLETED]
    evals = evals or Counter()
    eval_total = sum(evals.values())
    eval_bad = eval_total - evals[RUN_COMPLETED]
    detail = ", ".join(f"{n} {s}" for s, n in sorted(statuses.items()) if s != RUN_COMPLETED)
    reasons: list[str] = []
    if bad:
        if bad == total:
            reason = f"all {total} runs failed ({detail})"
            if eval_bad:
                reason += f"; {eval_bad} of {eval_total} quality evals failed"
            return ExperimentStatus.FAILED, reason, EXIT_FAILED
        reasons.append(f"{bad} of {total} runs failed ({detail})")
    if eval_bad:
        reasons.append(f"{eval_bad} of {eval_total} quality evals failed")
    if divergence_failed:
        reasons.append(f"divergence failed in {divergence_failed} of {eval_total} quality evals")
    if not reasons:
        return ExperimentStatus.COMPLETED, None, EXIT_OK
    return ExperimentStatus.COMPLETED, "; ".join(reasons), EXIT_RUNS_FAILED


def _finish(
    ctx: RunnerContext,
    experiment_id: uuid.UUID,
    status: ExperimentStatus,
    reason: str | None = None,
) -> int:
    with session_scope(ctx.db_url) as s:
        exp = repo.update_experiment_status(s, experiment_id, status, abort_reason=reason)
        return exp.spent_micros


async def run_experiment(exp: Experiment, ctx: RunnerContext) -> Outcome:
    """Run `exp` end to end. Raises PlanRefused before anything is provisioned."""
    started_at = _now()
    git = git_info(ctx.repo_dir)
    with session_scope(ctx.db_url) as s:
        row = repo.create_experiment(
            s,
            name=exp.name,
            spec=exp.model_dump(mode="json"),
            git=git,
            budget_micros=exp.budget.max_spend,
        )
        experiment_id = row.id
    cells, plan = plan_experiment(exp, ctx, exclude=experiment_id)
    if not plan.ok:
        reason = "refused by planner: " + "; ".join(plan.refusals)
        spent = _finish(ctx, experiment_id, ExperimentStatus.ABORTED, reason)
        # The run's own record even so (no pod, no spend): M4's driver matches the start
        # its check allowed to it (loom_bench.run_record).
        run_dir = ctx.out_dir / str(experiment_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        _write_run_records(
            run_dir,
            exp,
            experiment_id=experiment_id,
            git=git,
            status=ExperimentStatus.ABORTED,
            reason=reason,
            spent=spent,
            events=[],
            started_at=started_at,
        )
        raise PlanRefused(plan, experiment_id)
    workloads = [(w, w.resolve()) for w in exp.workloads]
    stored = None
    if exp.quality is not None and exp.quality.baseline is not None:  # the plan checked it
        stored = load_stored_baseline(
            ctx.db_url, exp.quality.baseline, exp.quality.load(), exp.quality.subset
        )
    return await _execute(
        exp,
        ctx,
        experiment_id=experiment_id,
        git=git,
        cells=cells,
        plan=plan,
        workloads=workloads,
        repetitions=range(exp.repetitions),
        stored_baseline=stored,
        started_at=started_at,
    )


def _write_run_records(
    run_dir: Path,
    exp: Experiment,
    *,
    experiment_id: uuid.UUID,
    git: GitInfo,
    status: ExperimentStatus,
    reason: str | None,
    spent: int,
    events: Sequence[Mapping[str, Any]],
    started_at: datetime,
) -> None:
    """The run's records for M4's driver: `refused-before-engine.json` when its pods were
    all refused before any engine started (not one of the FP8 smoke's two runs), and
    every run's own `run-record.json` (its commit, times and pass rule facts,
    `--fp8-smoke-record`; loom_bench.run_record)."""
    ended_at = _now()
    refused = refused_before_engine(events)
    if refused is not None:
        write_record(
            run_dir,
            experiment_id=experiment_id,
            experiment=exp.name,
            git_sha=git.sha,
            status=status.value,
            reason=reason,
            spent_micros=spent,
            refused=refused,
            started_at=started_at,
            ended_at=ended_at,
        )
    write_run_record(
        run_dir,
        experiment_id=experiment_id,
        experiment=exp.name,
        git_sha=git.sha,
        git_dirty=git.dirty,
        status=status.value,
        reason=reason,
        spent_micros=spent,
        events=events,
        started_at=started_at,
        ended_at=ended_at,
    )


async def _execute(
    exp: Experiment,
    ctx: RunnerContext,
    *,
    experiment_id: uuid.UUID,
    git: GitInfo,
    cells: Sequence[Cell],
    plan: Plan,
    workloads: Sequence[tuple[WorkloadEntry, WorkloadProfile]],
    repetitions: Sequence[int],
    stored_baseline: _Baseline | None = None,
    started_at: datetime | None = None,
) -> Outcome:
    started_at = started_at or _now()
    run_dir = ctx.out_dir / str(experiment_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "spec.json").write_text(json.dumps(exp.model_dump(mode="json"), indent=2))
    try:
        provider = ctx.provider or make_provider(exp.provider, prices=ctx.prices, work_dir=run_dir)
    except Exception as e:
        setup_reason = f"provider setup: {e}"
        spent = _finish(ctx, experiment_id, ExperimentStatus.FAILED, setup_reason)
        _write_run_records(
            run_dir,
            exp,
            experiment_id=experiment_id,
            git=git,
            status=ExperimentStatus.FAILED,
            reason=setup_reason,
            spent=spent,
            events=[],
            started_at=started_at,
        )
        raise
    with session_scope(ctx.db_url) as s:
        repo.update_experiment_status(s, experiment_id, ExperimentStatus.RUNNING)
    guard = BudgetGuard(
        db_url=ctx.db_url,
        experiment_id=experiment_id,
        cap_micros=plan.caps.effective,
        overall_cap_micros=plan.caps.overall,
        carried_over_micros=plan.caps.carried_over,
        billable=is_billable(exp.provider.kind),
        interval_s=exp.budget.accrual_interval_s,
    )
    ex = _Executor(
        exp,
        ctx,
        experiment_id=experiment_id,
        git=git,
        guard=guard,
        provider=provider,
        plan=plan,
        workloads=workloads,
        repetitions=repetitions,
        stored_baseline=stored_baseline,
    )
    status, reason, code = ExperimentStatus.COMPLETED, None, EXIT_OK
    interrupted: BaseException | None = None
    if ctx.after_refused_pods:  # the operator's word that the owner was told (refused_pods)
        ex.event(ACK_EVENT, pods=sorted(ctx.after_refused_pods))
    guard.start()
    try:
        await ex.run(cells)
    except BudgetStop as e:
        status, reason, code = ExperimentStatus.ABORTED, e.reason, EXIT_BUDGET_STOP
    except BudgetAbort as e:
        status, reason, code = ExperimentStatus.ABORTED, e.reason, EXIT_BUDGET_ABORT
    except Exception as e:
        log.exception("experiment %s failed", exp.name)
        status, reason, code = ExperimentStatus.FAILED, f"{type(e).__name__}: {e}", EXIT_FAILED
    except BaseException as e:  # Ctrl-C or cancellation: clean up, record, re-raise
        status, reason, code = (
            ExperimentStatus.FAILED,
            f"interrupted: {type(e).__name__}",
            EXIT_FAILED,
        )
        interrupted = e
    finally:
        await ex.teardown_all()
        await guard.stop()
    if guard.tripped.is_set() and status is ExperimentStatus.COMPLETED:
        status, reason, code = ExperimentStatus.ABORTED, guard.reason, EXIT_BUDGET_ABORT
    if status is ExperimentStatus.COMPLETED:
        status, reason, code = judge_runs(ex.run_statuses, ex.eval_statuses, ex.divergence_failures)
    spent = _finish(ctx, experiment_id, status, reason)
    _write_run_records(
        run_dir,
        exp,
        experiment_id=experiment_id,
        git=git,
        status=status,
        reason=reason,
        spent=spent,
        events=ex.events,
        started_at=started_at,
    )
    if interrupted is not None:
        raise interrupted
    (run_dir / "goodput.json").write_text(
        json.dumps([g.model_dump(mode="json") for g in ex.goodput], indent=2)
    )
    return Outcome(
        experiment_id=experiment_id,
        status=status,
        reason=reason,
        plan=plan,
        run_ids=ex.run_ids,
        spent_micros=spent,
        goodput=ex.goodput,
        exit_code=code,
        events=ex.events,
        gates=ex.gates,
    )


# --- quality -----------------------------------------------------------------------


def _missing_divergence(suite: Suite, base: _Baseline, candidate_error: str | None) -> str | None:
    """Why a divergence the suite asks for is missing from a candidate's gate, if it is."""
    if candidate_error is not None:
        return f"candidate divergence failed: {candidate_error}"
    if suite.divergence is None or base.reference is not None:
        return None
    if base.divergence_error is not None:
        return f"baseline divergence capture failed: {base.divergence_error}"
    return "the baseline has no divergence reference"


def write_samples(
    path: Path,
    suite_ref: str,
    result: SuiteResult,
    *,
    divergence: DivergenceResult | None = None,
    reference_config_hash: str | None = None,
    self_divergence: DivergenceResult | None = None,
    divergence_error: str | None = None,
) -> Path:
    """Per-item scores of one suite run, so a gate can be re-decided later, with the
    candidate's divergence (from the reference captured on `reference_config_hash`) or
    the baseline's self-divergence, or why the divergence failed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "suite": result.suite,
        "suite_ref": suite_ref,
        "model": result.model,
        "started_at": result.started_at.isoformat(),
        "finished_at": result.finished_at.isoformat(),
        "sanity": result.sanity.model_dump(mode="json"),
        "divergence": None if divergence is None else divergence.model_dump(mode="json"),
        "divergence_reference": reference_config_hash,
        "self_divergence": (
            None if self_divergence is None else self_divergence.model_dump(mode="json")
        ),
        "divergence_error": divergence_error,
        "replicates": result.replicates,
        "tasks": {
            name: {
                "kind": run.kind,
                "version": run.version,
                "provenance": run.provenance,
                "seconds": run.seconds,
                "items": [i.model_dump(mode="json") for i in run.items],
            }
            for name, run in result.tasks.items()
        },
    }
    path.write_text(json.dumps(doc))
    return path


def read_samples(path: str | Path) -> tuple[str, SuiteResult]:
    """(suite reference, SuiteResult) from `write_samples` output."""
    doc = json.loads(Path(path).read_text())
    tasks = {}
    for name, t in doc["tasks"].items():
        items = [ItemResult.model_validate(i) for i in t["items"]]
        tasks[name] = TaskRun(
            name=name,
            kind=t["kind"],
            version=t["version"],
            items=items,
            estimate=score_estimate(items),
            provenance=t["provenance"],
            seconds=t.get("seconds", 0.0),
        )
    result = SuiteResult(
        suite=doc["suite"],
        model=doc["model"],
        tasks=tasks,
        sanity=SanityResult.model_validate(doc["sanity"]),
        started_at=datetime.fromisoformat(doc["started_at"]),
        finished_at=datetime.fromisoformat(doc["finished_at"]),
        replicates=doc.get("replicates", 1),
    )
    return doc["suite_ref"], result


@dataclass
class SampleDivergences:
    divergence: DivergenceResult | None
    reference_config_hash: str | None  # the config whose reference `divergence` is from
    self_divergence: DivergenceResult | None
    error: str | None = None  # why this run's divergence (capture or score) failed


def read_sample_divergences(path: str | Path) -> SampleDivergences:
    """Divergences stored with `write_samples`; None where absent (older samples too)."""
    doc = json.loads(Path(path).read_text())
    div, floor = doc.get("divergence"), doc.get("self_divergence")
    return SampleDivergences(
        divergence=None if div is None else DivergenceResult.model_validate(div),
        reference_config_hash=doc.get("divergence_reference"),
        self_divergence=None if floor is None else DivergenceResult.model_validate(floor),
        error=doc.get("divergence_error"),
    )


@dataclass
class _EvalRef:
    experiment_id: uuid.UUID
    config_hash: str
    samples_uri: str


def _gate_ref(s: Session, ref: str) -> uuid.UUID | str:
    """An experiment id or a config hash that has eval runs, each in full or as a unique
    prefix (`repo.match_prefix`); an experiment id comes back as a UUID."""
    exp_id = _uuid(ref)
    if exp_id is not None:
        return exp_id
    what = "an experiment id or config hash"
    experiments = repo.match_prefix(
        [str(i) for i in s.scalars(select(BenchExperiment.id))], ref, what
    )
    hashes = repo.match_prefix(
        list(s.scalars(select(BenchEvalRun.config_hash).distinct())), ref, what
    )
    found = repo.unique_match([*experiments, *hashes], ref, "experiment or evaluated config hash")
    return uuid.UUID(found) if found in experiments else found


def _latest_eval(s: Session, ref: str) -> _EvalRef:
    """Latest recorded suite run for a config hash, or for an experiment's only config
    (either given in full or as a unique prefix)."""
    resolved = _gate_ref(s, ref)
    column = (
        BenchEvalRun.experiment_id if isinstance(resolved, uuid.UUID) else BenchEvalRun.config_hash
    )
    rows = list(
        s.scalars(
            select(BenchEvalRun).where(column == resolved).order_by(BenchEvalRun.created_at.desc())
        )
    )
    if not rows:
        raise LookupError(f"no eval runs for {ref}")
    configs = {r.config_hash for r in rows}
    if len(configs) > 1:
        raise LookupError(f"experiment {ref} evaluated {len(configs)} configs; pass a config hash")
    if rows[0].samples_uri is None:
        raise LookupError(f"eval runs for {ref} have no per-item samples")
    return _EvalRef(rows[0].experiment_id, rows[0].config_hash, rows[0].samples_uri)


def gate_stored(
    db_url: str | None, baseline: str, candidate: str, *, suite: str | None = None
) -> tuple[GateDecision, str, str]:
    """Re-decide the gate from stored per-item samples (and the stored divergence and
    noise floor, where present) and record it on the candidate's experiment. Returns
    (decision, baseline config hash, candidate config hash).

    A re-decision never waives what was recorded (`looser_than`, which also refuses
    another bootstrap seed or draw count, a re-roll): the policy it uses (the `suite`
    override, else the recorded suite as its file reads now) must be at least as strict
    as the policy stored with the latest decision on this (baseline, candidate) pair,
    where one exists, and an override at least as strict as the recorded suite's file.
    Raises ValueError, recording nothing, otherwise."""
    with session_scope(db_url) as s:
        base, cand = _latest_eval(s, baseline), _latest_eval(s, candidate)
        prior = s.scalars(
            select(BenchGateDecision)
            .where(
                BenchGateDecision.baseline_config_hash == base.config_hash,
                BenchGateDecision.candidate_config_hash == cand.config_hash,
            )
            .order_by(BenchGateDecision.created_at.desc())
            .limit(1)
        ).first()
        prior_id = None if prior is None else prior.id
        prior_doc = None if prior is None else (prior.details or {}).get("policy")
    _, base_result = read_samples(base.samples_uri)
    suite_ref, cand_result = read_samples(cand.samples_uri)
    policy = load_quality_suite(suite_ref)
    file_policy = policy.policy()
    if suite is not None:
        override = load_quality_suite(suite)
        looser = looser_than(override.policy(), file_policy, cand_result.tasks)
        if looser:
            raise ValueError(
                f"suite {suite} is looser than the recorded suite {suite_ref} "
                f"({'; '.join(looser)}); a stored gate is re-decided only under limits at "
                "least as strict"
            )
        policy = override
    if prior_id is not None:
        if not isinstance(prior_doc, dict):
            raise ValueError(
                f"gate decision {prior_id} recorded no policy, so a re-decision cannot be "
                "shown to be at least as strict; nothing recorded"
            )
        looser = looser_than(
            policy.policy(), recorded_policy(prior_doc, file_policy), cand_result.tasks
        )
        if looser:
            name = suite if suite is not None else f"the recorded suite {suite_ref} as it reads now"
            raise ValueError(
                f"{name} is looser than the policy recorded with gate decision {prior_id} "
                f"({'; '.join(looser)}); a stored gate is re-decided only under limits at "
                "least as strict"
            )
    base_div = read_sample_divergences(base.samples_uri)
    measured = read_sample_divergences(cand.samples_uri)
    # A candidate's divergence only applies against the baseline whose reference it used.
    divergence = measured.divergence if measured.reference_config_hash == base.config_hash else None
    error = None
    if measured.error is not None:
        error = f"candidate divergence failed: {measured.error}"
    elif divergence is None and measured.divergence is not None:
        ref = measured.reference_config_hash
        error = (
            "the candidate's divergence was scored against "
            f"{'an unrecorded reference' if ref is None else ref[:12]}, not this "
            f"baseline {base.config_hash[:12]}"
        )
    elif divergence is None and base_div.error is not None:
        error = f"baseline divergence capture failed: {base_div.error}"
    decision = gate_against_baseline(
        base_result,
        cand_result,
        policy,
        divergence,
        self_divergence=base_div.self_divergence,
        divergence_error=error,
        # Across experiments the two sides may have run different task lists (a task
        # added since): the shared ones are gated, the rest listed as not gated.
        only_shared_tasks=base.experiment_id != cand.experiment_id,
    )
    with session_scope(db_url) as s:
        record_gate(
            s,
            experiment_id=cand.experiment_id,
            baseline_config_hash=base.config_hash,
            candidate_config_hash=cand.config_hash,
            decision=decision,
        )
    return decision, base.config_hash, cand.config_hash


# --- reproduce -------------------------------------------------------------------


@dataclass
class ReproduceOutcome:
    original_run_id: uuid.UUID | None
    new_run_id: uuid.UUID | None
    outcome: Outcome
    warnings: list[str]
    comparison: Comparison | None  # original point's repetitions (A) vs the new run (B)

    @property
    def ok(self) -> bool:
        return (
            self.outcome.status is ExperimentStatus.COMPLETED
            and self.comparison is not None
            and self.comparison.within_normal_variance
        )


def cell_from_provenance(exp: Experiment, prov: Provenance, key: str) -> Cell:
    """The exact cell a run used, rebuilt from its stored resolved config."""
    cfg = prov.config
    spec = ModelSpec.model_validate(cfg["model"])
    launch = EngineLaunch.model_validate(cfg["launch"])
    mock = mock_config_from_launch(launch) if launch.engine == "mock" else None
    host_key, hardware = hardware_for(exp, spec)
    if hardware != cfg["hardware"]:
        raise ValueError(
            f"stored hardware {cfg['hardware']} does not match the experiment's provider "
            f"({hardware})"
        )
    cell = Cell(
        key=key,
        variant=key.split("[", 1)[0],
        knobs={},
        spec=spec,
        mock=mock,
        launch=launch,
        host_key=host_key,
        hardware=hardware,
        tokenizer=tokenizer_for(exp, spec),
        config=cfg,
        config_hash=config_hash(cfg),
    )
    if cell.config_hash != prov.config_hash:
        raise ValueError("stored config does not hash to the recorded config_hash")
    return cell


def _load_spec_doc(path: Path) -> dict[str, Any]:
    if path.suffix in (".yaml", ".yml"):
        return read_yaml(path)
    return json.loads(path.read_text())


@dataclass
class _Original:
    prov: Provenance
    spec_doc: dict[str, Any]
    run_id: uuid.UUID | None = None
    cell_key: str | None = None
    point_runs: list[BenchRun] = field(default_factory=list)  # every rep of its load point


def _point_runs(s: Session, run: BenchRun) -> list[BenchRun]:
    return [
        r
        for r in repo.list_runs(s, experiment_id=run.experiment_id, config_hash=run.config_hash)
        if r.workload == run.workload and r.load_value == run.load_value
    ]


def _load_original(ref: str, db_url: str | None, spec_path: Path | None) -> _Original:
    """From a run id, or a `runs/<run id>/provenance.json` written by `bench run`."""
    path = Path(ref)
    from_file = path.suffix == ".json" and path.is_file()
    prov = Provenance.model_validate_json(path.read_text()) if from_file else None
    with session_scope(db_url) as s:
        # A run id may be a unique prefix, like the experiment ids `bench` takes.
        run_id = _uuid(path.parent.name) if from_file else repo.resolve_run_id(s, ref)
        run = repo.get_run(s, run_id) if run_id is not None else None
        if run is None and not from_file:
            raise LookupError(f"no run {ref}")
        if spec_path is not None:
            spec_doc = _load_spec_doc(spec_path)
        elif from_file:
            spec_doc = _load_spec_doc(path.parents[2] / "spec.json")
        else:
            exp_row = s.get(BenchExperiment, run.experiment_id)  # type: ignore[union-attr]
            spec_doc = exp_row.spec  # type: ignore[union-attr]
        if run is None:
            return _Original(prov=prov, spec_doc=spec_doc)  # type: ignore[arg-type]
        return _Original(
            prov=prov or Provenance.model_validate(run.provenance),
            spec_doc=spec_doc,
            run_id=run.id,
            cell_key=run.cell_key,
            point_runs=_point_runs(s, run),
        )


def _uuid(text: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(text)
    except ValueError:
        return None


async def reproduce(
    ref: str,
    ctx: RunnerContext,
    *,
    spec_path: Path | None = None,
    tolerance: float = 0.25,
) -> ReproduceOutcome:
    """Re-run one stored run from its provenance and compare it with the original.

    `ref` is a run id in the results DB or a run's `provenance.json`, whose
    experiment spec is read from `<results>/<experiment>/spec.json` unless
    `spec_path` is given. The comparison (`report.compare`) puts the original
    load point's repetitions against the new run.
    """
    orig = _load_original(ref, ctx.db_url, spec_path)
    prov = orig.prov
    exp = Experiment.model_validate(orig.spec_doc)

    warnings: list[str] = []
    current = git_info(ctx.repo_dir)
    if prov.git.sha != current.sha:
        warnings.append(f"git sha differs: original {prov.git.sha}, now {current.sha}")
    if current.dirty:
        warnings.append("working tree is dirty: uncommitted changes may change results")
    if prov.git.dirty:
        warnings.append("the original run was made from a dirty working tree")

    cell = cell_from_provenance(exp, prov, orig.cell_key or f"reproduce-{prov.config_hash[:12]}")
    entry = next((w for w in exp.workloads if w.name == prov.workload.name), None)
    if entry is None:
        raise LookupError(f"workload {prov.workload.name!r} is not in the experiment spec")
    profile = entry.resolve()
    if config_hash(profile) != prov.workload.profile_hash:
        warnings.append(
            f"workload {entry.name} resolves differently now (profile hash changed); "
            "requests will not match the original"
        )
    if prov.load.value is None or prov.repetition is None:
        raise ValueError("provenance lacks the load value or repetition")
    value, rep = prov.load.value, prov.repetition
    if derive_seed(exp.seed, entry.name, value, rep) != prov.load.seed:
        raise ValueError("the spec derives a different seed than the original run used")

    entry_one = entry.model_copy(
        update={"load": entry.load.model_copy(update={"values": [value], "search": None})}
    )
    exp_one = exp.model_copy(update={"workloads": [entry_one], "repetitions": 1, "quality": None})
    with session_scope(ctx.db_url) as s:
        prior = billable_spend(s)
        refused = refused_pod_refusals(s, exp, ctx.after_refused_pods)
    caps = caps_for(exp.budget.max_spend, ctx.budget, prior)
    plan = build_plan(exp_one, [cell], prices=ctx.prices, caps=caps)
    plan.refusals.extend(refused)
    if not plan.ok:
        raise PlanRefused(plan)
    with session_scope(ctx.db_url) as s:
        experiment_id = repo.create_experiment(
            s,
            name=f"{exp.name}--reproduce",
            spec=orig.spec_doc,
            git=current,
            budget_micros=exp.budget.max_spend,
        ).id
    outcome = await _execute(
        exp_one,
        ctx,
        experiment_id=experiment_id,
        git=current,
        cells=[cell],
        plan=plan,
        workloads=[(entry_one, profile)],
        repetitions=[rep],
    )
    new_id = outcome.run_ids[0] if outcome.run_ids else None
    comparison = None
    if new_id is not None and orig.point_runs:
        with session_scope(ctx.db_url) as s:
            new_runs = repo.list_runs(s, experiment_id=experiment_id)
        if any(r.status == RUN_COMPLETED for r in new_runs) and any(
            r.status == RUN_COMPLETED for r in orig.point_runs
        ):
            # By config hash, strictly: a reproduction that hashes differently from
            # the original matches nothing and so is never "within" (`ok` is False).
            comparison = compare(
                orig.point_runs,
                new_runs,
                match_by="config_hash",
                rel_tol=tolerance,
                label_a="original",
                label_b="reproduction",
            )
    return ReproduceOutcome(
        original_run_id=orig.run_id,
        new_run_id=new_id,
        outcome=outcome,
        warnings=warnings,
        comparison=comparison,
    )


# --- reaper ------------------------------------------------------------------------


class ReapedResource(BaseModel):
    provider: str
    resource_id: str
    experiment_id: uuid.UUID | None
    ttl_at: datetime | None  # None: found by a provider reaper, never recorded in this DB
    action: str  # terminated | gone | would terminate | terminate failed | skipped: ...


async def reap(
    db_url: str | None,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    ec2: Any = None,
    runpod: Any = None,
    runpod_prefix: str = "loom-bench",
) -> list[ReapedResource]:
    """Terminate resources whose TTL passed and mark the DB rows reaped.

    Mock servers die with the process that started them, so an expired mock
    resource not running in this process is already gone and is only marked.
    With an `ec2` client, `aws_reaper` also terminates every Loom-managed
    instance past its TTL tag, recorded here or not; an expired recorded
    instance AWS no longer lists ended itself at its TTL (`self-ttl`). With a
    RunPod API client (`runpod`), `runpod_reaper` does the same for pods named
    `{runpod_prefix}-…` that carry `LOOM_MANAGED=true`; an expired recorded pod
    RunPod no longer lists was terminated by its own TTL watchdog. A pod whose
    terminate failed (`runpod_reaper.ReapFailed`) is still running: its action is
    `terminate failed` and its row stays live, so the next run retries it.
    """
    from loom_bench.providers.mock import MockProvider

    now = now or _now()
    with session_scope(db_url) as s:
        expired = [
            (r.provider, r.resource_id, r.experiment_id, r.ttl_at)
            for r in repo.list_expired_resources(s, now)
        ]
    killed = set() if dry_run else set(await MockProvider().reap(now))
    aws_ids: list[str] = []
    if ec2 is not None:
        from loom_bench.providers import aws_reaper

        # One client per region hosts may run in (EC2 is regional), or a single client.
        clients = list(ec2) if isinstance(ec2, list | tuple) else [ec2]
        aws_ids = await asyncio.to_thread(aws_reaper.reap_regions, clients, now, dry_run=dry_run)
    pod_ids: list[str] = []
    pod_failed: list[str] = []
    if runpod is not None:
        from loom_bench.providers import runpod_reaper

        try:
            pod_ids = await asyncio.to_thread(
                runpod_reaper.reap, runpod, now, prefix=runpod_prefix, dry_run=dry_run
            )
        except runpod_reaper.ReapFailed as e:
            # Those still run: never "gone", never marked terminated; the next run retries.
            pod_ids, pod_failed = e.reaped, e.failed
    out: list[ReapedResource] = []
    for provider, resource_id, experiment_id, ttl_at in expired:
        by = TerminatedBy.REAPER
        if provider == "aws_ec2" and ec2 is None:
            action = "skipped: aws not configured"
        elif provider == "runpod" and runpod is None:
            action = "skipped: runpod not configured"
        elif dry_run:
            action = "would terminate"
        elif provider == "runpod" and resource_id in pod_failed:
            action = "terminate failed"
        elif provider in ("aws_ec2", "runpod"):
            gone = resource_id not in (aws_ids if provider == "aws_ec2" else pod_ids)
            action, by = ("gone", TerminatedBy.SELF_TTL) if gone else ("terminated", by)
        else:
            action = "terminated" if resource_id in killed else "gone"
        if not dry_run and action in ("terminated", "gone"):
            with session_scope(db_url) as s:
                repo.mark_terminated(s, provider=provider, resource_id=resource_id, by=by, at=now)
        out.append(
            ReapedResource(
                provider=provider,
                resource_id=resource_id,
                experiment_id=experiment_id,
                ttl_at=ttl_at,
                action=action,
            )
        )
    recorded = {r[1] for r in expired}
    out += [
        ReapedResource(
            provider=provider,
            resource_id=rid,
            experiment_id=None,
            ttl_at=None,
            action=action,
        )
        for provider, ids, action in (
            ("aws_ec2", aws_ids, "would terminate" if dry_run else "terminated"),
            ("runpod", pod_ids, "would terminate" if dry_run else "terminated"),
            ("runpod", pod_failed, "terminate failed"),
        )
        for rid in ids
        if rid not in recorded
    ]
    return out
