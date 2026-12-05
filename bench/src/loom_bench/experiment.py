"""Experiment specs (`bench/experiments/*.yaml`) and their expansion into cells.

A cell is one fully resolved serving configuration: the registry entry with a
variant's overrides and one sweep point applied, the rendered engine launch and
the hardware it runs on. Its `config_hash` identifies the setup across
experiments. Workloads, load points and repetitions are run inside a cell.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import random
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    StringConstraints,
    ValidationError,
    model_validator,
)

from loom_bench.cost import CostAllocation
from loom_bench.engines import profiler_trace_dir, render_launch, validate_engine_env
from loom_bench.jobs import TokenizerSpec
from loom_bench.loadgen.arrivals import parse_arrivals
from loom_bench.loadgen.base import LOAD_GENERATORS
from loom_bench.mock.config import MockConfig
from loom_bench.money import parse_usd
from loom_bench.profile.spec import ProfileSpec, check_cell_profile, check_profile
from loom_bench.provenance import canonical_json, config_hash
from loom_bench.providers.base import EngineLaunch
from loom_bench.quality.suite import Suite, load_suite
from loom_bench.records import LoadMode
from loom_bench.registry import REPO_ROOT, ModelSpec, Registry, read_yaml
from loom_bench.slo import SearchScale, Slo
from loom_bench.workloads import WorkloadProfile, load_profile

EXPERIMENTS_DIR = REPO_ROOT / "bench" / "experiments"

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]*$")]


def _usd(value: Any) -> int:
    if isinstance(value, float):
        raise ValueError('write money as a string, e.g. "$1.50"')
    return parse_usd(value)


UsdMicros = Annotated[int, BeforeValidator(_usd), Field(ge=0)]
# A declared hourly price for a mock or local host: positive, or omitted for no price.
HourlyPrice = Annotated[int, BeforeValidator(_usd), Field(gt=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- providers ------------------------------------------------------------------


class MockProviderSpec(MockConfig):
    """Mock backend settings plus a simulated hourly price so cost math runs end to end.
    Without `hourly_price` results have no cost at SLO and are not ranked."""

    kind: Literal["mock"]
    hourly_price: HourlyPrice | None = None

    def mock_config(self, overrides: Mapping[str, Any] | None = None) -> MockConfig:
        base = self.model_dump(exclude={"kind", "hourly_price"})
        return MockConfig.model_validate({**base, **(overrides or {})})


class LocalProviderSpec(_Strict):
    """An OpenAI-compatible endpoint you already run (any engine, or `bench mock-server`).

    Not provisioned or billed by Loom, so it has no price unless `hourly_price` declares
    what its hardware costs; without one, results have no cost at SLO and are not ranked.
    """

    kind: Literal["local"]
    base_url: str  # including the API prefix, e.g. http://127.0.0.1:8000/v1
    metrics_url: str | None = None
    engine: Literal["vllm", "sglang", "mock"]
    served_model: str
    tokenizer: Literal["hf", "simple"] = "hf"
    hourly_price: HourlyPrice | None = None


class AwsEc2ProviderSpec(_Strict):
    kind: Literal["aws_ec2"]
    region: str = "us-east-1"
    instance_type: str | None = None  # default: the cell's hardware.instance_types.aws
    market: Literal["spot", "on_demand"] = "spot"
    disk_gb: PositiveInt = 200
    # Set in the engine container's environment (validated: no secret names), as on
    # runpod. Part of the cell's launch, so its config hash once set; empty changes
    # nothing. E.g. NCCL_P2P_DISABLE=1.
    engine_env: dict[str, str] = Field(default_factory=dict)


# RunPod GPU type ids by registry GPU name; `provider.gpu_type_id` covers the others.
RUNPOD_GPU_TYPE_IDS: dict[str, str] = {
    # The SXM part: "H100" alone also names RunPod's PCIe and NVL cards. Every H100 in
    # bench/prices.yaml is SXM (loom_bench.plan, HBM bandwidth); a PCIe or NVL H100 needs
    # its own GPU name.
    "H100": "NVIDIA H100 80GB HBM3",
    # The SXM part, 141 GB at 4.8 TB/s (loom_bench.plan); "H200 NVL" is RunPod's PCIe card.
    "H200": "NVIDIA H200",
    "L40S": "NVIDIA L40S",
    "L40": "NVIDIA L40",
    "RTX 6000 Ada": "NVIDIA RTX 6000 Ada Generation",
}


# The CUDA floors Loom accepts for a RunPod pod: REST v1's `allowedCudaVersions` enum (a
# 400 on 2026-11-02 rejected "13.1"/"13.2": "value must be one of '13.0', '12.9', ...
# '11.8'"), kept as is (docs/runpod-v2-migration-spec.md D1). REST v2 gets the lowest
# listed version as `gpu.minCudaVersion`, a numeric floor that hosts reporting newer
# CUDA (13.2 today) meet; v2's own `allowedCudaVersions` matches exactly and is not sent.
RunpodCudaVersion = Literal[
    "13.0", "12.9", "12.8", "12.7", "12.6", "12.5", "12.4", "12.3", "12.2", "12.1", "12.0", "11.8"
]


class RunpodProviderSpec(_Strict):
    """RunPod pods, always on-demand (uninterruptible). The engine runs as the pod's
    own container, so each engine image gets its own pod (see `hardware_for`)."""

    kind: Literal["runpod"]
    cloud_type: Literal["secure"] = "secure"
    instance_type: str | None = None  # default: the cell's hardware.instance_types.runpod
    gpu_type_id: str | None = None  # default: RUNPOD_GPU_TYPE_IDS[hardware.gpu]
    container_disk_gb: PositiveInt = 80
    # CUDA versions the host driver must support; the pinned vLLM image needs 13.0. Only
    # `RunpodCudaVersion` values load. The pod create sends the lowest as v2's
    # `gpu.minCudaVersion` floor (D1), so hosts with newer drivers qualify. Part of the
    # config hash: the stored value stays a list.
    allowed_cuda_versions: Annotated[list[RunpodCudaVersion], Field(min_length=1)] = Field(
        default_factory=lambda: list[RunpodCudaVersion](["13.0"])
    )
    data_center_ids: Annotated[list[str], Field(min_length=1)] | None = None  # None: any
    # A floor in bytes per second for the weight download of every engine start that
    # fetches weights of known size (start_engine's too-slow check): slower, at the
    # larger of its last window's and its attempt's rate, and the download is restarted
    # once on the other transport, then fails the start. None: no floor; the check then
    # judges only against the start's own deadline, which on a cold start the pod's TTL
    # sets and which knows nothing of the run's later fetches and jobs. For a run whose
    # downloads must leave time for the rest (runpod-smoke-fp8). Not part of the config
    # hash (`_runpod_hardware`).
    weights_min_bytes_per_s: PositiveInt | None = None
    # Set in the engine's environment (validated: no secret names). It is part of the
    # cell's launch, so its config hash. A multi-GPU pod must decide NCCL peer-to-peer
    # explicitly (see RUNPOD_NCCL_P2P_VARS): RunPod can place a pod's GPUs on both CPU
    # sockets, where P2P is reported available but NCCL hangs at init.
    engine_env: dict[str, str] = Field(default_factory=dict)


# A multi-GPU RunPod pod's engine_env must set one of these. Experiment 874110b6
# (4x L40S, GPU0 on the other socket: SYS links) hung after NCCL init until the ready
# timeout; a 4-rank all_reduce on the same topology hung by default and passed with
# NCCL_P2P_DISABLE=1 (docs/runbook-runpod.md).
RUNPOD_NCCL_P2P_VARS = ("NCCL_P2P_DISABLE", "NCCL_P2P_LEVEL")


ProviderSpec = Annotated[
    MockProviderSpec | LocalProviderSpec | AwsEc2ProviderSpec | RunpodProviderSpec,
    Field(discriminator="kind"),
]


# --- variants -------------------------------------------------------------------


class EnginePatch(_Strict):
    name: str | None = None
    version: str | None = None
    image: str | None = None
    # Merged over the registry args (null removes a key); reset when `name` switches engine.
    args: dict[str, Any] | None = None
    chat_template_kwargs: dict[str, Any] | None = None


class HFPatch(_Strict):
    """Point at a different checkpoint, e.g. a pre-quantized repo."""

    repo: str | None = None
    revision: str | None = None
    license: str | None = None
    gated: Literal[False, "auto", "manual"] | None = None
    size_bytes: int | None = None
    quant_method: str | None = None


class HardwarePatch(_Strict):
    gpu: str | None = None
    gpus_per_replica: int | None = None
    instance_types: dict[str, str] | None = None


class ParallelismPatch(_Strict):
    tp: int | None = None
    pp: int | None = None
    ep: int | None = None


class Variant(_Strict):
    """Named overrides of the registry entry; the patched spec is re-validated."""

    name: Slug
    # Another registry entry to patch instead of the experiment's `model`: another
    # checkpoint of the same model (e.g. its FP8 row) served next to it, so a BF16
    # baseline and its FP8 candidate share one host. Its cells are that entry's own
    # config (id, display name, checkpoint), and the quality suite must cover it.
    model: str | None = None
    engine: EnginePatch | None = None
    hf: HFPatch | None = None
    hardware: HardwarePatch | None = None
    parallelism: ParallelismPatch | None = None
    quantization: str | None = None
    kv_cache_dtype: str | None = None
    max_context: int | None = None
    # Replaces the entry's clouds. With `hardware.instance_types`, it lets a spec that ran
    # on other hardware than today's registry row restate the row it ran on, so it still
    # expands to the config hashes it recorded (the 70B L40S and H100 specs).
    clouds: list[str] | None = None
    mock: dict[str, Any] = Field(default_factory=dict)  # MockConfig overrides, mock provider
    # Cells on the same hardware (and on runpod, the same engine image) share one host
    # through warm restarts. Variants naming different host groups get separate hosts,
    # each with its own cold start and TTL, run one after the other: a sweep longer than
    # one host's TTL limit is split this way. Only the host key changes, never the
    # config hash, so a cell's results compare with the same config run elsewhere.
    host_group: Slug | None = None
    # Keep each load request's generated text in its per-request Parquet row
    # (`output_text`), e.g. to see what a speculative draft failed to predict. Not
    # serving config: the config hash does not move; runs record it in the spec.
    store_output_text: bool = False


class Sample(_Strict):
    """Random search: `random` points drawn without replacement from the sweep grid."""

    random: PositiveInt
    seed: int = 0


# --- workloads and load -----------------------------------------------------------

# Arrival kinds whose intensity is a single rate the sweep value replaces. A trace's
# rate is its mean rate over the run (`arrivals.trace_offsets_at_rate`).
RATE_FIELDS = {
    "constant": "rate",
    "poisson": "rate",
    "gamma": "rate",
    "diurnal": "mean_rate",
    "trace": "rate",
}


class LoadSearch(_Strict):
    """Bisect [lo, hi] for the highest load meeting the SLO (`slo.bisect_next_load`).

    `scale: geometric` climbs from `lo` by `step` until a load fails, then bisects
    geometrically; it spends the fewest points in overload. `linear` (the default,
    kept for older specs) tests `lo`, then `hi`, then arithmetic midpoints.
    `descend: N` steps down from a failing `lo` by `step` up to N times before giving up
    (default 0: a failing `lo` ends the search).
    """

    lo: PositiveFloat
    hi: PositiveFloat
    rel_tol: PositiveFloat = 0.05
    max_points: Annotated[int, Field(ge=2)] = 8
    scale: SearchScale = "linear"
    step: Annotated[float, Field(gt=1)] = 2.0
    descend: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.lo >= self.hi:
            raise ValueError("search needs lo < hi")
        return self


class LoadSpec(_Strict):
    mode: LoadMode
    values: list[PositiveFloat] | None = None
    search: LoadSearch | None = None
    duration_s: PositiveFloat | None = None
    num_requests: PositiveInt | None = None
    warmup_s: NonNegativeFloat | None = None
    warmup_requests: Annotated[int, Field(ge=0)] | None = None
    arrival: dict[str, Any] | None = None  # open loop; `rate` comes from the load value
    request_timeout_s: PositiveFloat = 600.0
    drain_timeout_s: NonNegativeFloat = 60.0
    max_inflight: PositiveInt = 4096
    scrape_interval_s: PositiveFloat = 1.0

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.values is None) == (self.search is None):
            raise ValueError("give exactly one of load.values or load.search")
        if self.values is not None:
            if not self.values:
                raise ValueError("load.values must not be empty")
            if len(set(self.values)) != len(self.values):
                raise ValueError("load.values must not repeat")
        if self.mode is LoadMode.OPEN_LOOP:
            if self.duration_s is None or self.num_requests is not None:
                raise ValueError("open loop needs duration_s (num_requests is closed loop only)")
            if self.warmup_requests is not None:
                raise ValueError("open loop warms up by time: use warmup_s")
            if (self.warmup_s or 0.0) >= self.duration_s:
                raise ValueError("warmup_s must be shorter than duration_s (warmup is inside it)")
            kind = (self.arrival or {}).get("kind", "poisson")
            if kind not in RATE_FIELDS:
                raise ValueError(
                    f"arrival kind {kind!r} has no single rate to sweep; use one of "
                    f"{sorted(RATE_FIELDS)}"
                )
            if self.arrival and RATE_FIELDS[kind] in self.arrival:
                raise ValueError(f"arrival.{RATE_FIELDS[kind]} comes from the load value")
            if kind == "trace" and "time_scale" in (self.arrival or {}):
                raise ValueError("trace arrival speed comes from the load value: drop time_scale")
            self.arrival_for(1.0)
        else:
            if (self.duration_s is None) == (self.num_requests is None):
                raise ValueError("closed loop needs exactly one of duration_s or num_requests")
            if self.warmup_s is not None:
                raise ValueError("closed loop warms up by count: use warmup_requests")
            if self.arrival is not None:
                raise ValueError("arrival applies to open loop only")
            if self.values is not None and any(v != int(v) for v in self.values):
                raise ValueError("closed-loop values are concurrencies and must be integers")
        return self

    def arrival_for(self, rate: float) -> dict[str, Any]:
        """Resolved ArrivalSpec (as JSON) at `rate` requests/s."""
        template = dict(self.arrival or {"kind": "poisson"})
        template.setdefault("kind", "poisson")
        template[RATE_FIELDS[template["kind"]]] = rate
        return parse_arrivals(template).model_dump(mode="json")


class WorkloadEntry(_Strict):
    profile: str  # name in bench/workloads/ or a YAML path
    label: Slug | None = None  # defaults to the profile name; must be unique
    overrides: dict[str, Any] = Field(default_factory=dict)
    load: LoadSpec

    @property
    def name(self) -> str:
        return self.label or Path(self.profile).stem

    def resolve(self) -> WorkloadProfile:
        return load_profile(self.profile, self.overrides or None)


# --- budget, cost, quality --------------------------------------------------------


class BudgetSpec(_Strict):
    max_spend: UsdMicros
    ttl_minutes: PositiveFloat  # hard host lifetime; every host self-destructs at this age
    accrual_interval_s: PositiveFloat = 10.0  # guard accrual period = worst-case overshoot

    @property
    def ttl_s(self) -> int:
        return math.ceil(self.ttl_minutes * 60)


class CostAllocationSpec(_Strict):
    method: Literal["all_output", "all_input", "weighted", "prefill_time"] = "all_output"
    output_input_ratio: str | int | None = None

    def allocation(self) -> CostAllocation:
        if self.method == "weighted":
            if self.output_input_ratio is None:
                raise ValueError("weighted allocation needs output_input_ratio")
            return CostAllocation.weighted(self.output_input_ratio)
        return CostAllocation(self.method)

    @model_validator(mode="after")
    def _valid(self) -> Self:
        self.allocation()
        return self


ConfigHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class StoredBaseline(_Strict):
    """A baseline config already evaluated in an earlier experiment: its stored per-item
    samples, divergence reference and noise floor (`results/<experiment>/evals/<hash>/`)
    stand in for a baseline cell, so a candidate is gated against them without paying to
    serve the baseline again (`runner.load_stored_baseline`)."""

    experiment: uuid.UUID
    config_hash: ConfigHash


class QualitySpec(_Strict):
    """Pinned eval suite run on every cell; non-baseline cells are gated against the
    baseline variant's cell with the same sweep point (policy from the suite). The
    baseline cell also captures the divergence reference each candidate is scored on.

    With `baseline` instead of `baseline_variant`, every cell is a candidate, gated
    against that stored config and scored on its stored divergence reference."""

    suite: str  # `bench/evals/<name>.yaml` by name, or a suite YAML path from the repo root
    subset: Slug | None = None  # a named subset of the suite's tasks; None runs them all
    baseline_variant: Slug | None = None
    baseline: StoredBaseline | None = None
    allow_code_exec: bool = False  # code_exec tasks run model output in the sandbox
    # Smoke experiments only: cap every task near this many items (`Suite.limited`).
    limit: PositiveInt | None = None
    # Independent passes of the suite per cell, pooled into per-item mean scores
    # (`pool_replicates`) so engine nondeterminism averages out of the gate. The
    # divergence half runs on the last pass only.
    replicates: Annotated[int, Field(ge=1, le=10)] = 1

    @model_validator(mode="after")
    def _one_baseline(self) -> Self:
        if (self.baseline_variant is None) == (self.baseline is None):
            raise ValueError("quality needs exactly one of baseline_variant or baseline")
        return self

    def load(self) -> Suite:
        suite = load_quality_suite(self.suite)
        return suite if self.limit is None else suite.limited(self.limit)

    def task_names(self, suite: Suite) -> list[str] | None:
        """The EvalJob task list: None for the whole suite."""
        return None if self.subset is None else [t.name for t in suite.select(self.subset)]


def load_quality_suite(ref: str) -> Suite:
    """A suite by name (`bench/evals/<name>.yaml`) or by YAML path from the repo root."""
    path = Path(ref)
    if path.suffix in (".yaml", ".yml") and not path.is_absolute():
        return load_suite(REPO_ROOT / path)
    return load_suite(ref)


# --- experiment -----------------------------------------------------------------


class Experiment(_Strict):
    name: Slug
    description: str
    model: str
    provider: ProviderSpec
    variants: Annotated[list[Variant], Field(min_length=1)]
    sweep: dict[str, Annotated[list[Any], Field(min_length=1)]] = Field(default_factory=dict)
    sample: Sample | None = None
    # Empty only for a quality-only experiment: evals and gates, no load runs.
    workloads: list[WorkloadEntry] = Field(default_factory=list)
    repetitions: PositiveInt = 3
    allow_single_run: bool = False
    # A smoke check of the real path at minimal scale. Its cells share config hashes with
    # the real experiment's, so it is left out of default reports and the results site;
    # `quality.limit` is allowed only here.
    smoke: bool = False
    slo: Slo | None = None
    cost_allocation: CostAllocationSpec = Field(default_factory=CostAllocationSpec)
    budget: BudgetSpec
    quality: QualitySpec | None = None
    loadgen: str = "native"
    seed: int = 0
    # Optional engine profile windows (loom_bench.profile.spec): extra short jobs after a
    # cell's load points; never load runs, never in goodput.
    profile: ProfileSpec | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names = [v.name for v in self.variants]
        if len(set(names)) != len(names):
            raise ValueError(f"variant names must be unique: {names}")
        if not self.workloads and self.quality is None:
            raise ValueError(
                "an experiment needs workloads, or a quality section to be quality-only"
            )
        labels = [w.name for w in self.workloads]
        if len(set(labels)) != len(labels):
            raise ValueError(f"workload labels must be unique (set `label`): {labels}")
        if self.repetitions == 1 and not self.allow_single_run:
            raise ValueError(
                "repetitions: 1 gives no confidence interval; set allow_single_run: true "
                "to run it anyway (results are flagged untrusted)"
            )
        if self.sample is not None and not self.sweep:
            raise ValueError("sample needs a sweep to draw from")
        if self.loadgen not in LOAD_GENERATORS:
            raise ValueError(f"unknown loadgen {self.loadgen!r}; known {sorted(LOAD_GENERATORS)}")
        if any(w.load.search is not None for w in self.workloads) and self.slo is None:
            raise ValueError("load.search needs an slo to search against")
        if (
            self.quality is not None
            and self.quality.baseline_variant is not None
            and self.quality.baseline_variant not in names
        ):
            raise ValueError(f"quality.baseline_variant {self.quality.baseline_variant!r} unknown")
        # A smoke may gate against a stored baseline too, but only one evaluated at its own
        # item limit (an earlier smoke's): `runner.load_stored_baseline` refuses any task
        # whose stored item count differs from the planned one, so a capped smoke never
        # pairs with a full-size baseline, nor a real run with a smoke's.
        if self.quality is not None and self.quality.limit is not None and not self.smoke:
            raise ValueError("quality.limit is for smoke experiments only (set smoke: true)")
        is_mock = self.provider.kind == "mock"
        for v in self.variants:
            if v.mock and not is_mock:
                raise ValueError(f"variant {v.name}: `mock` overrides need provider kind mock")
        if not is_mock and any(k.startswith("mock.") for k in self.sweep):
            raise ValueError("mock.* sweep knobs need provider kind mock")
        if self.profile is not None:
            check_profile(
                self.profile,
                provider_kind=self.provider.kind,
                workloads={w.name: w.load for w in self.workloads},
                variant_args={
                    v.name: dict((v.engine.args if v.engine else None) or {}) for v in self.variants
                },
                variant_engines={
                    v.name: v.engine.name if v.engine else None for v in self.variants
                },
            )
        return self

    @property
    def trusted(self) -> bool:
        return self.repetitions >= 2


def load_experiment(path: str | Path) -> Experiment:
    return Experiment.model_validate(read_yaml(Path(path)))


def smoke_spec_names(experiments_dir: Path = EXPERIMENTS_DIR) -> frozenset[str]:
    """Names of the shipped experiment specs that are smoke checks (`smoke: true`)."""
    names = set()
    for path in sorted(experiments_dir.glob("*.yaml")):
        doc = read_yaml(path)
        if isinstance(doc, Mapping) and doc.get("smoke") is True and doc.get("name"):
            names.add(str(doc["name"]))
    return frozenset(names)


def is_smoke(spec: Mapping[str, Any] | None, smoke_names: frozenset[str]) -> bool:
    """Whether a stored experiment spec is a smoke check, kept out of default reports.

    True when the spec sets `smoke: true`, or when it carries the name of a shipped smoke
    spec (`smoke_names`): smoke runs recorded before the flag existed (runpod-smoke
    32b9a262 and 17d0cb33) have no flag but the same name, and share config hashes with
    the real runs just the same.
    """
    if not spec:
        return False
    return spec.get("smoke") is True or spec.get("name") in smoke_names


# --- expansion ------------------------------------------------------------------


class Cell(BaseModel):
    """One resolved serving configuration on one kind of host."""

    model_config = ConfigDict(frozen=True)

    key: str
    variant: str
    knobs: dict[str, Any]
    spec: ModelSpec
    mock: MockConfig | None
    launch: EngineLaunch
    host_key: str
    hardware: dict[str, Any]
    tokenizer: TokenizerSpec
    config: dict[str, Any]
    config_hash: str
    # The variant's `store_output_text`: load jobs keep generated text (not hashed).
    store_output_text: bool = False

    @property
    def gpus(self) -> int:
        return self.spec.hardware.gpus_per_replica


class ExpansionError(ValueError):
    pass


def _merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _set_path(doc: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Set dotted `path` in a copy of `doc`; a null value removes the key (default applies)."""
    head, _, rest = path.partition(".")
    out = dict(doc)
    if not rest:
        if value is None:
            out.pop(head, None)
        else:
            out[head] = value
        return out
    child = out.get(head)
    if child is None:
        child = {}
    if not isinstance(child, dict):
        raise ExpansionError(f"sweep knob {path!r}: {head!r} is not a mapping")
    out[head] = _set_path(child, rest, value)
    return out


def apply_variant(base: ModelSpec, variant: Variant) -> dict[str, Any]:
    """Registry entry with the variant's overrides, as an unvalidated dict.

    Switching engine needs its image and version and drops the other engine's
    args; an arg set to null is removed; the registry's max_context is a cap.
    """
    doc = base.model_dump(mode="json")
    patch = variant.model_dump(
        exclude_none=True, exclude={"name", "model", "mock", "host_group", "store_output_text"}
    )
    engine = patch.pop("engine", {})
    args = (variant.engine.args if variant.engine else None) or {}
    if "name" in engine and engine["name"] != base.engine.name:
        if "image" not in engine or "version" not in engine:
            raise ExpansionError(
                f"variant {variant.name}: switching engine to {engine['name']} needs image "
                "and version"
            )
        doc["engine"]["args"] = {}
    engine.pop("args", None)
    doc["engine"].update(engine)
    for key, value in args.items():
        if value is None:
            doc["engine"]["args"].pop(key, None)
        else:
            doc["engine"]["args"][key] = value
    if variant.max_context is not None and variant.max_context > base.max_context:
        raise ExpansionError(
            f"variant {variant.name}: max_context {variant.max_context} exceeds the registry "
            f"cap {base.max_context}"
        )
    return _merge(doc, patch)


def sweep_points(exp: Experiment) -> list[dict[str, Any]]:
    """Grid points in a stable order; `sample` draws a seeded subset of them."""
    if not exp.sweep:
        return [{}]
    keys = sorted(exp.sweep)
    grid = [
        dict(zip(keys, combo, strict=True))
        for combo in itertools.product(*(exp.sweep[k] for k in keys))
    ]
    if exp.sample is not None and exp.sample.random < len(grid):
        picked = random.Random(exp.sample.seed).sample(range(len(grid)), exp.sample.random)
        grid = [grid[i] for i in sorted(picked)]
    return grid


def _knob_label(value: Any) -> str:
    return value if isinstance(value, str) else canonical_json(value)


def cell_key(variant: str, knobs: Mapping[str, Any]) -> str:
    if not knobs:
        return variant
    inner = ",".join(f"{k}={_knob_label(knobs[k])}" for k in sorted(knobs))
    return f"{variant}[{inner}]"


MOCK_CONFIG_ARG = "--config-json"


def mock_launch(spec: ModelSpec, mock: MockConfig) -> EngineLaunch:
    """The mock backend stands in for the engine; its whole config is its command line."""
    return EngineLaunch(
        engine="mock",
        image="",
        model_repo=spec.hf.repo,
        model_revision=spec.hf.revision,
        served_model=spec.id,
        args=[MOCK_CONFIG_ARG, canonical_json(mock)],
        gpus=spec.hardware.gpus_per_replica,
    )


def mock_config_from_launch(launch: EngineLaunch) -> MockConfig:
    try:
        raw = launch.args[launch.args.index(MOCK_CONFIG_ARG) + 1]
    except (ValueError, IndexError):
        raise ValueError(f"mock launch needs {MOCK_CONFIG_ARG} <json>") from None
    return MockConfig.model_validate_json(raw)


def local_launch(spec: ModelSpec, provider: LocalProviderSpec) -> EngineLaunch:
    """What is known about an endpoint someone else started: engine and model, no command."""
    return EngineLaunch(
        engine=provider.engine,
        image="",
        model_repo=spec.hf.repo,
        model_revision=spec.hf.revision,
        served_model=provider.served_model,
        args=[],
        gpus=spec.hardware.gpus_per_replica,
    )


def _launch(exp: Experiment, spec: ModelSpec, mock: MockConfig | None) -> EngineLaunch:
    if mock is not None:
        return mock_launch(spec, mock)
    if isinstance(exp.provider, LocalProviderSpec):
        return local_launch(spec, exp.provider)
    launch = render_launch(spec)
    if isinstance(exp.provider, RunpodProviderSpec):
        launch = _runpod_engine_env(exp.provider, spec, launch)
    elif isinstance(exp.provider, AwsEc2ProviderSpec):
        launch = _with_engine_env(launch, _engine_env(exp.provider.engine_env))
    return launch


def _engine_env(env: dict[str, str]) -> dict[str, str]:
    try:
        return validate_engine_env(env)
    except ValueError as e:
        raise ExpansionError(f"provider.engine_env: {e}") from None


def _with_engine_env(launch: EngineLaunch, env: dict[str, str]) -> EngineLaunch:
    if not env:
        return launch
    return launch.model_copy(update={"env": {**launch.env, **env}})


def _runpod_engine_env(
    p: RunpodProviderSpec, spec: ModelSpec, launch: EngineLaunch
) -> EngineLaunch:
    env = _engine_env(p.engine_env)
    if launch.gpus > 1 and not any(v in env for v in RUNPOD_NCCL_P2P_VARS):
        raise ExpansionError(
            f"{spec.id}: a {launch.gpus}-GPU RunPod pod must set "
            f"{' or '.join(RUNPOD_NCCL_P2P_VARS)} in provider.engine_env: pods can span "
            "CPU sockets, where NCCL peer-to-peer hangs at init (docs/runbook-runpod.md)"
        )
    return _with_engine_env(launch, env)


def hardware_for(exp: Experiment, spec: ModelSpec) -> tuple[str, dict[str, Any]]:
    """(host group key, hardware description) for a cell's spec."""
    p = exp.provider
    gpus = spec.hardware.gpus_per_replica
    if p.kind == "mock":
        hw = {"provider": "mock", "gpu": spec.hardware.gpu, "gpus": gpus}
        return f"mock/{gpus}x{spec.hardware.gpu}", hw
    if p.kind == "local":
        hw = {"provider": "local", "engine": p.engine, "served_model": p.served_model}
        return f"local/{p.base_url}", hw
    if p.kind == "runpod":
        return _runpod_hardware(p, spec)
    instance = p.instance_type or spec.hardware.instance_types.aws
    if instance is None:
        raise ExpansionError(f"{spec.id}: no aws instance type in the registry or provider")
    hw = {
        "provider": "aws_ec2",
        "cloud": "aws",
        "region": p.region,
        "instance_type": instance,
        "market": p.market,
        "disk_gb": p.disk_gb,
        "gpu": spec.hardware.gpu,
        "gpus": gpus,
    }
    return f"aws/{p.region}/{instance}/{p.market}/{p.disk_gb}gb", hw


def _runpod_hardware(p: RunpodProviderSpec, spec: ModelSpec) -> tuple[str, dict[str, Any]]:
    """A pod runs one engine image, so the image is part of the host key: cells on
    different images (vLLM vs SGLang) get separate pods, each with an honest cold start,
    and cells on the same image share a pod through warm restarts."""
    instance = p.instance_type or spec.hardware.instance_types.runpod
    if instance is None:
        raise ExpansionError(f"{spec.id}: no runpod instance type in the registry or provider")
    gpu_type_id = p.gpu_type_id or RUNPOD_GPU_TYPE_IDS.get(spec.hardware.gpu)
    if gpu_type_id is None:
        raise ExpansionError(
            f"{spec.id}: no RunPod GPU type id for {spec.hardware.gpu}; set provider.gpu_type_id"
        )
    hw = {
        "provider": "runpod",
        "cloud": "runpod",
        "region": p.cloud_type,
        "instance_type": instance,
        "market": "on_demand",
        "gpu": spec.hardware.gpu,
        "gpus": spec.hardware.gpus_per_replica,
        "gpu_type_id": gpu_type_id,
        "disk_gb": p.container_disk_gb,
        "allowed_cuda_versions": list(p.allowed_cuda_versions),
    }
    digest = spec.engine.image.partition("@sha256:")[2][:12]
    key = f"runpod/{p.cloud_type}/{instance}/{p.container_disk_gb}gb/{spec.engine.name}@{digest}"
    return key, hw


def tokenizer_for(exp: Experiment, spec: ModelSpec) -> TokenizerSpec:
    p = exp.provider
    if p.kind == "mock" or (p.kind == "local" and p.tokenizer == "simple"):
        return TokenizerSpec(kind="simple")
    return TokenizerSpec(kind="hf", repo=spec.hf.repo, revision=spec.hf.revision)


def serving_model_doc(spec: ModelSpec) -> dict[str, Any]:
    """The registry entry as a cell's config records it: the spec dump with `pricing`
    null. A price says nothing about how the model is served, and it changes for business
    reasons; every config hash stored before prices existed has `pricing: null` in it, so
    pricing a row (or repricing it) never moves its cells' config hashes. Reports and the
    competitiveness view read prices from the registry by model id.

    `tool_call_parsers` keeps the engines every stored hash already recorded (vLLM and
    SGLang) and the cell's own engine: a parser for an engine added later
    says nothing about how a vLLM cell is served, and recording it would move every
    stored hash of that model (7a8237d0's bf16 cell, the stored baselines)."""
    doc = {**spec.model_dump(mode="json"), "pricing": None}
    keep = HASHED_PARSER_ENGINES | {spec.engine.name}
    doc["tool_call_parsers"] = {k: v for k, v in doc["tool_call_parsers"].items() if k in keep}
    return doc


# Engines whose tool-call parsers every cell's config records (they were in the registry
# before any later engine; see `serving_model_doc`).
HASHED_PARSER_ENGINES = frozenset({"vllm", "sglang"})


def build_cell(
    exp: Experiment,
    *,
    variant: str,
    knobs: Mapping[str, Any],
    spec: ModelSpec,
    mock: MockConfig | None,
    host_group: str | None = None,
    store_output_text: bool = False,
) -> Cell:
    launch = _launch(exp, spec, mock)
    host_key, hardware = hardware_for(exp, spec)
    if host_group is not None:
        host_key = f"{host_key}/group={host_group}"
    config: dict[str, Any] = {
        "model": serving_model_doc(spec),
        "launch": launch.model_dump(mode="json"),
        "hardware": hardware,
    }
    return Cell(
        key=cell_key(variant, knobs),
        variant=variant,
        knobs=dict(knobs),
        spec=spec,
        mock=mock,
        launch=launch,
        host_key=host_key,
        hardware=hardware,
        tokenizer=tokenizer_for(exp, spec),
        config=config,
        config_hash=config_hash(config),
        store_output_text=store_output_text,
    )


def expand(exp: Experiment, registry: Registry) -> list[Cell]:
    """Cells in a deterministic order: variants as declared, then sweep grid order."""
    cells: list[Cell] = []
    for variant in exp.variants:
        try:
            base = registry.get(variant.model or exp.model)
        except KeyError as e:
            raise ExpansionError(str(e)) from None
        patched = apply_variant(base, variant)
        for knobs in sweep_points(exp):
            model_doc, mock_over = patched, dict(variant.mock)
            for path, value in sorted(knobs.items()):
                if path.startswith("mock."):
                    mock_over = _set_path(mock_over, path.removeprefix("mock."), value)
                else:
                    model_doc = _set_path(model_doc, path, value)
            key = cell_key(variant.name, knobs)
            try:
                spec = ModelSpec.model_validate(model_doc)
                # The dump leaves base_model out (it is not part of the config hash);
                # the cell still serves this registry entry, so it keeps the relation.
                spec = spec.model_copy(update={"base_model": base.base_model})
                mock = (
                    exp.provider.mock_config({"models": [spec.id], **mock_over})
                    if isinstance(exp.provider, MockProviderSpec)
                    else None
                )
                cells.append(
                    build_cell(
                        exp,
                        variant=variant.name,
                        knobs=knobs,
                        spec=spec,
                        mock=mock,
                        host_group=variant.host_group,
                        store_output_text=variant.store_output_text,
                    )
                )
            except ExpansionError as e:  # already names the problem
                raise ExpansionError(f"cell {key}: {e}") from None
            except ValueError as e:  # pydantic ValidationError, or a launch that cannot render
                raise ExpansionError(f"cell {key}: invalid overrides:\n{e}") from None
    keys = [c.key for c in cells]
    if len(set(keys)) != len(keys):
        raise ExpansionError(f"duplicate cell keys: {keys}")
    if exp.profile is not None and exp.provider.kind != "mock":
        for c in cells:
            try:
                check_cell_profile(
                    exp.profile, engine=c.launch.engine, trace_dir=profiler_trace_dir(c.launch)
                )
            except ValueError as e:
                raise ExpansionError(f"cell {c.key}: {e}") from None
    if exp.provider.kind == "local" and len(cells) != 1:
        raise ExpansionError(
            "the local provider benchmarks one running endpoint: declare one variant, no sweep"
        )
    for w in exp.workloads:
        try:
            w.resolve()
        except (FileNotFoundError, ValidationError) as e:
            raise ExpansionError(f"workload {w.name}: {e}") from None
    if exp.quality is not None:
        try:
            suite = exp.quality.load()
        except (FileNotFoundError, ValidationError) as e:
            raise ExpansionError(f"quality suite {exp.quality.suite}: {e}") from None
        # Every cell's registry entry: a variant may serve another checkpoint (`model`).
        for model_id in dict.fromkeys([exp.model, *(c.spec.id for c in cells)]):
            if not suite.covers(model_id):
                pinned = [suite.model, *suite.also_models]
                raise ExpansionError(
                    f"quality suite {suite.suite} is pinned for {pinned}, not {model_id}"
                )
        try:
            selected = suite.select(exp.quality.subset)
        except ValueError as e:
            raise ExpansionError(str(e)) from None
        runs_code = [
            t.name
            for t in selected
            if t.kind == "code_exec" or (t.kind == "lm_eval" and t.params.get("unsafe_code"))
        ]
        if runs_code and not exp.quality.allow_code_exec:
            raise ExpansionError(
                f"quality tasks {runs_code} execute model-written code; set "
                "quality.allow_code_exec: true or pick a subset without them"
            )
    return cells


def derive_seed(*parts: Any) -> int:
    """Stable 31-bit seed from experiment seed, workload, load value and repetition."""
    digest = hashlib.sha256(canonical_json(list(parts)).encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
