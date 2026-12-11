"""`runpod` provider: one RunPod Secure Cloud pod per host, the engine image as the pod's
container, driven over direct SSH.

The pod is the host and its engine image is part of the host (`HostRequest.image`), so
cells on different images get different pods, each with an honest cold start; a warm
restart stops and restarts the engine process inside the same container.

Safety rails, in the order they act:
1. the runner's budget guard accrues `Host.hourly_micros`: the larger of the pod's API
   `cost` (RunPod REST v2) and the prices.yaml on-demand price, plus its container disk.
   A pod is terminated before any work when its API price is missing, above prices.yaml
   x `max_price_ratio`, or looks per GPU on a multi-GPU pod; when the create answer's
   GPU type, GPU count or cloud is not what was asked for; when it carries a persistent
   volume (`mounts.persistent`, billed apart from `cost`); or when it was placed outside
   the spec's `data_center_ids` (the provision then fails; no other pod is created, D9).
   A pinned pod whose API
   `dataCenterId` is still null when it runs is placed by the datacenter RunPod injects
   into it (`RUNPOD_DC_ID`, read over SSH before any weight download): outside the list,
   or not readable, it is terminated;
2. the pod's start command arms a TTL watchdog first, at an absolute epoch (a container
   restart cannot extend it), which terminates the pod with the pod-scoped key RunPod
   injects;
3. the scheduled RunPod reaper Lambda (`runpod_reaper_lambda`, every 15 minutes once
   deployed) and `bench reap` terminate managed pods past their TTL; both read the TTL
   back from the name `pod_name` builds and the `LOOM_*` env `pod_env` sets.
Pods are only ever terminated, never stopped: a stopped pod keeps billing for its disk.

What a run records about its pods (docs/runpod-v2-migration-spec.md §9 step 7), as
provider events the runner writes to `events.jsonl` (`take_events`): each create
answer's `id`, `status`, `cost`, `gpu`, `cloud`, `dataCenterId` and `mounts` exactly as
RunPod sent them (`pod_create_answer`; also in `Host.info` and the price basis of every
run on the pod); each terminate's answer (`pod_terminated`: the DELETE's status, and
whether a 404 `pod not found` was taken as already gone); each pod refused for its
placement (`pod_misplaced`: where it was placed, how long it lived, its API price); and
each pod refused before its engine started, for any reason (`pod_refused`: the reason,
the stage, its life and its money). That includes a pod a failed create made anyway,
found by its name and terminated (`create_failed`); and a failed create whose pod the
search by name could not find, or whose search failed (`pod_create_unknown`: whether a
pod exists is not known; $0 with the note "unknown pod: RunPod's billing is the record",
held like a refused pod until it is named). A pod refused at create never
becomes a host, so the runner adds its `accrued_micros` to the bench's spend (the owner,
2026-12-11: "Yes, count refused pods' money in the bench's spend"); an estimate, RunPod's
billing is the record. For a persistent volume the estimate leaves out the volume's own
charge (`excludes`): RunPod's billing has it.

Secrets: the pod env carries the HF token only as the RunPod secret reference
`{{ RUNPOD_SECRET_<hf_secret_name> }}`, plus `LOOM_*` values and the runner's SSH
public key; never AWS credentials and never a URL. Job inputs and outputs move through
presigned S3 URLs that reach the pod only inside scripts on SSH stdin. Jobs and evals
run as an unprivileged uid that cannot read PID 1's environment; the engine start and
every job check that (`loom-sys job_isolation ok`).
"""

from __future__ import annotations

import asyncio
import atexit
import copy
import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NoReturn

import boto3  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from loom_bench.engines import engine_process_argv, metrics_path
from loom_bench.experiment import RUNPOD_GPU_TYPE_IDS, RunpodProviderSpec
from loom_bench.jobs import EvalJob, EvalJobResult, LoadJob, LoadJobResult, TokenizerSpec
from loom_bench.money import Micros, cost_for_seconds
from loom_bench.prices import HOURS_PER_MONTH, PriceBook, load_prices
from loom_bench.provenance import PriceBasis
from loom_bench.providers import export_requirements, runpod_layout, runpod_reaper
from loom_bench.providers.aws_ssm import parse_markers, render_script, stage_offsets
from loom_bench.providers.base import (
    Endpoint,
    EngineLaunch,
    EngineStartFailed,
    Host,
    HostLost,
    HostRequest,
    capacity_backoff,
)
from loom_bench.providers.runpod_api import (
    GRAPHQL_URL,
    REST_URL,
    RunpodApi,
    RunpodApiError,
    TerminateAnswer,
    check_rest_url,
    cuda_floor,
    public_ssh,
    usd_to_micros,
)
from loom_bench.providers.runpod_ssh import (
    SSH_UNREACHABLE,
    OpenSshExec,
    RemoteCommandError,
    SshExec,
    SshTarget,
    generate_keypair,
    run_detached,
)
from loom_bench.providers.weights import (
    Checkpoint,
    HostWeights,
    WeightsPlan,
    checkpoint_sizes,
    fetch_bytes,
    flat,
)
from loom_bench.records import Market
from loom_bench.refused_pods import UNKNOWN_EVENT, UNKNOWN_NOTE, UNKNOWN_REASON
from loom_bench.registry import load_registry, read_yaml
from loom_bench.tokenize import hf_cache_folder
from loom_bench.workloads.profiles import DatasetDownload

PROVIDER_NAME = "runpod"
TEMPLATE_DIR = "runpod_scripts"
EXPERIMENT_TAG = "loom:experiment"
POD_NAME_TAG = "loom:pod-name"
SETTINGS_PATH_ENV = "LOOM_RUNPOD_CONFIG"
SETTINGS_ENV_PREFIX = "LOOM_RUNPOD_"
MANAGED_ENV = runpod_reaper.MANAGED_ENV
TTL_ENV = runpod_reaper.TTL_ENV
SSH_PUBKEY_ENV = "LOOM_SSH_PUBKEY"
# v2 pod statuses that can no longer serve (D6); PROVISIONING and STARTING are waited
# out, and an unknown future status is "not gone" (the ready timeout ends the wait).
GONE_STATES = frozenset({"TERMINATED", "EXITED", "ERROR"})
ENGINE_HOST = "127.0.0.1"
STOP_TIMEOUT_S = 60
# Weight download allowance on top of the engine's ready timeout (Llama 70B is ~141 GB).
DOWNLOAD_ALLOWANCE_S = 3600
# An engine start ends this long before the pod's TTL, leaving time to read its logs and
# tear the pod down: a start that hangs fails with its stderr tail, not as HostLost when
# the TTL watchdog terminates the pod (bb8c6d53).
START_TTL_MARGIN_S = 300
# The start script's own deadline comes this long before the runner's timeout, so the
# script fails first, with its log tail. The runner adds it to the start's allowance; a
# start the TTL limits has it taken from the script's share instead.
START_SCRIPT_MARGIN_S = 60
# How long one nvidia-smi call in the start may take (it can hang on a broken GPU).
SMI_TIMEOUT_S = 120
# The weight download's stall guard (start_engine's wait_weights): a download that adds
# under WEIGHTS_MIN_PROGRESS_BYTES to the weights cache within WEIGHTS_STALL_S is stalled
# (a trickle too: smoke run 3 on 2026-12-04 got 656 B/s on stuck connections), and is
# killed and started again, at most WEIGHTS_RESTARTS times, before the start fails; an
# attempt that exits non-zero is restarted too (unless its error is lasting: HTTP 401,
# 403 or 404). Attempts alternate the xet and plain HTTP transports. 64 MiB in 120 s is
# about 0.5 MiB/s, two orders of magnitude under a healthy pod's download (16 GB in under
# 9 min on the first smoke). Both transports notice a dead connection and retry it
# in-process well inside 120 s: the HTTP path reads with a 10 s timeout (5 retries, then
# it exits after about 66 s), and start_engine sets hf_xet's read timeout to 30 s
# (HF_XET_CLIENT_READ_TIMEOUT; hf_xet's own default, 300 s, outlasts the window). With
# the host facts' nvidia-smi calls, (1 + WEIGHTS_RESTARTS) stall windows fit M4's serving
# window (loom_poolmgr.bootstrap keeps the same numbers).
WEIGHTS_STALL_S = 120
WEIGHTS_MIN_PROGRESS_BYTES = 64 * 1024 * 1024
WEIGHTS_RESTARTS = 3
# The weight download's too-slow check (start_engine's wait_weights): from its second
# WEIGHTS_STALL_S window on, a download whose bytes left (WEIGHTS_EXPECTED_BYTES, the
# registry's `hf.size_bytes` of the checkpoints it fetches, less those done) need more
# than 5/4 of the time to the start's deadline less this allowance, at the larger of the
# last window's rate and the attempt's, is restarted once on the other transport, then
# fails the start (smoke run 4, 2026-12-04: a steady 6 MB/s in EU-NL-1 passed the stall
# guard and took 46 min for Qwen3-8B). The allowance is what the start keeps after the
# weights for the engine. It errs toward not killing: it is under every engine start
# measured from weights_ready to first token (Qwen3-8B 80-150 s, Llama 3.3 70B FP8 on
# 2x H100 133-139 s), so a download the check fails could not have been followed by a
# working engine before the deadline even with the fastest start seen. A too-slow
# verdict with under WEIGHTS_STALL_S to the deadline less the allowance fails the start
# at once, with no restart. The deadline check is per start: it does not know the work
# the run still has after it (a smoke's warm restart onto its FP8 checkpoint, its jobs),
# so a run whose downloads must leave time for the rest sets a floor, the provider
# spec's `weights_min_bytes_per_s` (WEIGHTS_MIN_BYTES_PER_S; 0, none, by default).
# loom_poolmgr.bootstrap keeps the same allowance.
WEIGHTS_ENGINE_ALLOWANCE_S = 60
# Run-time allowance for a job on top of its own time budget (Python + wheel install, drain).
JOB_ALLOWANCE_S = 900
LOAD_JOB_CMD = ("job", "run")
# run_job.sh's dataset variables for a job that reads no pinned dataset.
NO_DATASET: dict[str, str] = {"DATA_URL": "", "DATA_SHA256": "", "DATA_PATH": ""}
EVAL_JOB_CMD = ("quality", "job")
LMEVAL_EXTRA = "lmeval"

_SAFE_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
SafeId = Annotated[str, StringConstraints(pattern=_SAFE_ID)]
_SAFE_ID_RE = re.compile(_SAFE_ID)
# A profile window's trace collection: archive, upload (traces are capped in size).
PROFILE_COLLECT_TIMEOUT_S = 600
_TRACE_DIR_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_PREFIX = r"^[a-z0-9][a-z0-9-]{0,63}$"
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_PINNED_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*[a-z0-9]@sha256:[0-9a-f]{64}$")
# RunPod documents no limit on the start command (v2 `cmd`; a create body is capped at
# 102,400 bytes); keep the rendered start command small.
MAX_START_CMD_BYTES = 8192
POD_NAME_MAX = 191  # RunPod's documented limit on `name`
# A multi-GPU pod whose API cost x GPU count is under this x the listed per-pod price looks
# priced per GPU, not per pod (D10: v2's scale is unverified for multi-GPU pods).
PER_GPU_COST_FACTOR = Fraction(3, 2)
# The create answer's keys a run records, exactly as answered: what closing the v2
# migration needs seen (docs/runpod-v2-migration-spec.md §9 step 7). Never `env` (it
# holds Loom's own values and the HF secret's reference) or anything else.
CREATE_ANSWER_KEYS = ("id", "status", "cost", "gpu", "cloud", "dataCenterId", "mounts")
# How long the pod-side placement read (`read_placement`: one file read over SSH) may
# take. Copied from SMI_TIMEOUT_S, the start's limit on one quick pod-side call; a read
# that does not finish leaves the placement unknown, and the pod is terminated.
PLACEMENT_READ_TIMEOUT_S = SMI_TIMEOUT_S

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class _StockWatch:
    """What one stock wait last saw: the stocked datacenters (logged on change) and
    whether the availability query is failing (logged once)."""

    seen: list[str] | None = None
    failed: bool = False


def check_url(url: str) -> str:
    """A URL safe to place inside a double-quoted curl config line (`url = "..."`)."""
    if not url.startswith("https://") or any(c in url for c in '"\\\n\r'):
        raise ValueError("URL must be https and contain no quote, backslash or newline")
    return url


class RunpodSettings(BaseModel):
    """Laptop-side settings: `$LOOM_RUNPOD_CONFIG` (YAML), overridden by `LOOM_RUNPOD_*`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bucket: Annotated[str, StringConstraints(min_length=3)]
    s3_region: str = "us-east-1"
    owner: SafeId
    name_prefix: Annotated[str, StringConstraints(pattern=_PREFIX)] = "loom-bench"
    # RunPod secret holding the HF token; pods reference it, never its value.
    hf_secret_name: str = "hf_token"
    rest_url: str = REST_URL
    graphql_url: str = GRAPHQL_URL
    max_ttl_s: Annotated[int, Field(gt=0)] = 8 * 3600
    wheel_path: Path | None = None
    client_python_url: str = runpod_layout.CLIENT_PYTHON_URL
    client_python_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = (
        runpod_layout.CLIENT_PYTHON_SHA256
    )
    # Also authorize the account's registered SSH key (RunPod's PUBLIC_KEY), for debugging.
    authorize_account_key: bool = True
    poll_interval_s: Annotated[float, Field(gt=0)] = 5.0
    job_timeout_s: Annotated[int, Field(gt=0)] = 7200
    presign_expiry_s: Annotated[int, Field(gt=0, le=7 * 24 * 3600)] = 6 * 3600
    pod_ready_timeout_s: Annotated[int, Field(gt=0)] = 900
    ssh_online_timeout_s: Annotated[int, Field(gt=0)] = 600
    # Refuse a pod whose API price is above prices.yaml x this.
    max_price_ratio: Annotated[Decimal, Field(ge=1)] = Decimal("1.25")
    # How long to keep retrying a pod create that RunPod refuses for lack of stock.
    # Nothing is billed while waiting; 0 fails on the first refusal.
    capacity_wait_s: Annotated[int, Field(ge=0)] = 1800
    # During that wait, how often to read RunPod's per-datacenter GPU availability; a
    # create goes out only when an allowed datacenter shows stock (`provision`).
    availability_poll_s: Annotated[float, Field(gt=0)] = 30.0
    # Fail an engine start whose engine makes no progress for this long before it is
    # healthy (engine.log after launch), or whose first completion does not answer
    # within it (874110b6 hung silently after NCCL init until the 1800 s ready timeout).
    # The weights step has its own guard (WEIGHTS_STALL_S above): raising this gives a
    # slow download no more time.
    engine_stall_s: Annotated[int, Field(gt=0)] = 600

    @field_validator("hf_secret_name")
    @classmethod
    def _not_aws(cls, v: str) -> str:
        if not _SECRET_NAME_RE.match(v):
            raise ValueError("hf_secret_name must be letters, digits and underscores")
        if v.lower().startswith("aws"):
            raise ValueError("pods must never reference the aws_* RunPod secrets")
        return v

    @field_validator("graphql_url", "client_python_url")
    @classmethod
    def _https(cls, v: str) -> str:
        return check_url(v)

    @field_validator("rest_url")
    @classmethod
    def _rest_v2(cls, v: str) -> str:
        """RunPod REST v2 only: a stale `rest.runpod.io/v1` setting fails at load (D12)."""
        return check_rest_url(check_url(v))


def load_runpod_settings(
    path: Path | str | None = None, env: Mapping[str, str] | None = None
) -> RunpodSettings:
    """Settings from a YAML file (`path` or `$LOOM_RUNPOD_CONFIG`), overridden by
    `LOOM_RUNPOD_<FIELD>` environment variables."""
    env = os.environ if env is None else env
    path = path or env.get(SETTINGS_PATH_ENV)
    data: dict[str, Any] = dict(read_yaml(Path(path)) or {}) if path else {}
    for field in RunpodSettings.model_fields:
        value = env.get(SETTINGS_ENV_PREFIX + field.upper())
        if value is not None:
            data[field] = value
    return RunpodSettings.model_validate(data)


def pod_loss(
    pod: Mapping[str, Any] | None, host_id: str, launched_at: datetime, now: datetime
) -> HostLost | None:
    """Why `pod` can no longer serve, or None if it can. v2 gives no reason (v1's
    `lastStatusChange` is gone), so `reason_message` is None."""
    state = "not-found" if pod is None else str(pod.get("status") or "")
    if pod is not None and state not in GONE_STATES:
        return None
    return HostLost(
        host_id,
        state=state.lower(),
        reason_code=None,
        reason_message=None,
        detected_at=now,
        seconds_since_launch=(now - launched_at).total_seconds(),
    )


def _data_center(pod: Mapping[str, Any]) -> str | None:
    """A pod's datacenter: v2's top-level `dataCenterId` ("string or null", assigned by
    the scheduler), or None. v2 has no `machine.location` to fall back on (D9)."""
    value = pod.get("dataCenterId")
    return (value.strip() or None) if isinstance(value, str) else None


def _positive_cost(value: Any) -> Any:
    """`value` if it is a positive number (v2 `cost`, USD/h), else None: missing, null, 0,
    a bool or a string are not a price Loom understands (D10)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if value > 0 and math.isfinite(value) else None


def _answer_mismatch(pod: Mapping[str, Any], body: Mapping[str, Any]) -> str | None:
    """Why a create answer is not the pod that was asked for (D5): its `gpu.id`,
    `gpu.count` (v2's default 1 when missing) and `cloud` must equal the request."""
    asked = body["gpu"]
    gpu = pod.get("gpu")
    if not isinstance(gpu, Mapping):
        return f"answer has no gpu (asked for {asked['count']}x {asked['id']})"
    count = gpu.get("count", 1)
    whole = isinstance(count, int) and not isinstance(count, bool)
    if gpu.get("id") != asked["id"] or not whole or count != asked["count"]:
        return (
            f"answer's gpu is {count!r}x {gpu.get('id')!r}, "
            f"asked for {asked['count']}x {asked['id']!r}"
        )
    if pod.get("cloud") != body["cloud"]:
        return f"answer's cloud is {pod.get('cloud')!r}, asked for {body['cloud']!r}"
    return None


def _refused_rate(cost: Any, listed: Micros, disk: Micros) -> Micros:
    """The rate a refused pod is accrued at: the one a host on it would have had (the
    larger of its API `cost` and prices.yaml, plus its container disk; `_provision`).
    `cost` is the price that was judged: the create answer's, or, when the answer had
    no positive one, the follow-up GET's (`read_cost`)."""
    api = _positive_cost(cost)
    return max(usd_to_micros(api) if api is not None else 0, listed) + disk


def _short_error(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:500]


def unknown_create_facts(
    name: str,
    create_error: BaseException,
    *,
    lived_s: float,
    search_error: str | None,
) -> dict[str, Any]:
    """The `pod_create_unknown` event's facts: a create that got no usable answer (no
    answer, a 5xx, or a 2xx Loom cannot use) and whose pod the search by name then could
    not find (`search_error` None: the search found no pod) or could not run.

    The pod's id is not known, so `pod` holds the pod's name: the operator names it with
    `--after-refused-pod <pod name>`, after checking RunPod's pod list for a pod of that
    name and RunPod's billing for its charge, and telling the owner. The bench cannot
    know whether a pod exists, so its money is recorded as $0 (`accrued_micros` 0) with
    the note "unknown pod: RunPod's billing is the record". `terminated` is None: not
    known. If such a pod exists, its own TTL watchdog (once its container starts) and the
    RunPod reaper (which reads the TTL back from the name) end it."""
    status = getattr(create_error, "status", None)
    search = (
        f"the search by name failed ({search_error})"
        if search_error is not None
        else "the search by name found no pod"
    )
    return {
        "pod": name,
        "pod_id": None,
        "name": name,
        "stage": "create",
        "reason": UNKNOWN_REASON,
        "error": (
            f"the create of pod {name} got no usable answer ({_short_error(create_error)}) and"
            f" {search}: whether RunPod made a pod is not known"
        )[:500],
        "create_status": status,
        "create_error": _short_error(create_error),
        "search_error": search_error,
        "search_found": None if search_error is not None else 0,
        "terminated": None,
        "lived_s": round(lived_s, 3),
        "hourly_micros": None,
        "accrued_micros": 0,
        "accrued_by": "unknown",
        "money_note": UNKNOWN_NOTE,
    }


# What a persistent-volume refusal's money estimate leaves out: the volume bills apart
# from the pod's `cost` (D5), and the bench has no price for it.
VOLUME_EXCLUDED = "persistent volume charge"


def _create_answer(pod: Mapping[str, Any]) -> dict[str, Any]:
    """The create answer's `CREATE_ANSWER_KEYS`, each value a copy of what RunPod sent
    (null stays null, a key left out stays out)."""
    return {k: copy.deepcopy(pod[k]) for k in CREATE_ANSWER_KEYS if k in pod}


def _persistent_volume(pod: Mapping[str, Any]) -> Any:
    """The create answer's `mounts.persistent` when it names one (not None), else None.
    Loom asks for no volume; a persistent one would bill apart from `cost` (D5)."""
    mounts = pod.get("mounts")
    return mounts.get("persistent") if isinstance(mounts, Mapping) else None


class PodRefused(RuntimeError):
    """A pod the bench created and then refused before its engine started: the create
    answer failed a check (`_check_created`), or its placement read in the pod did. The
    pod is terminated, and the refusal recorded (`pod_refused`), before this is raised.

    `reason` is a short code the record keeps: `not_asked_for`, `persistent_volume`,
    `no_price`, `price_above_ratio`, `per_gpu_price`, `misplaced`,
    `placement_unknown` or `create_failed` (a pod a failed create made anyway, found by
    its name). `facts` are extra fields for the record (the volume, the datacenter, the
    create's HTTP status, `read_cost`: the price the follow-up GET read when the create
    answer had none, and `excludes`: what the money estimate leaves out)."""

    def __init__(self, message: str, *, pod_id: str, reason: str, **facts: Any) -> None:
        super().__init__(message)
        self.pod_id = pod_id
        self.reason = reason
        self.facts = facts


class PodMisplaced(PodRefused):
    """A pod placed outside the spec's `data_center_ids`, or whose placement could not be
    read (`data_center` None). The pod is terminated before this is raised."""

    def __init__(self, message: str, *, pod_id: str, data_center: str | None) -> None:
        super().__init__(
            message,
            pod_id=pod_id,
            reason="misplaced" if data_center else "placement_unknown",
            data_center=data_center,
        )
        self.data_center = data_center


def _rm_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


class RunpodProvider:
    name = PROVIDER_NAME

    def __init__(
        self,
        settings: RunpodSettings,
        *,
        spec: RunpodProviderSpec,
        api: RunpodApi,
        prices: PriceBook | None = None,
        s3: Any = None,
        ssh: SshExec | None = None,
        wheel_path: Path | None = None,
        requirements: Callable[[str], str] = export_requirements,
        clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ssh_dir: Path | None = None,
        weight_sizes: Mapping[Checkpoint, int] | None = None,
    ) -> None:
        self.settings = settings
        self.spec = spec
        self.api = api
        self.prices = prices if prices is not None else load_prices()
        self.s3 = s3 or boto3.client("s3", region_name=settings.s3_region)
        self.ssh = ssh or OpenSshExec()
        self.wheel_path = wheel_path or settings.wheel_path
        self.requirements = requirements
        self._requirements: dict[str, str] = {}  # extra -> exported requirements.txt
        self.clock = clock
        self.sleep = sleep
        self._ssh_dir = ssh_dir
        self._key: tuple[Path, str] | None = None
        self.weights = HostWeights()  # what each pod's HF cache holds
        # Each pinned checkpoint's size (the registry's `hf.size_bytes`), for the start
        # script's too-slow check; a checkpoint missing here turns the check off.
        self.weight_sizes: Mapping[Checkpoint, int] = (
            weight_sizes if weight_sizes is not None else checkpoint_sizes(load_registry().models)
        )
        # Each pod's last public SSH address (ip, port), and the pods in a gap now: a
        # ready pod's GET can lack a public 22/tcp for a while (D4, "Runtime gaps").
        self._ssh_addr: dict[str, tuple[str, int]] = {}
        self._runtime_gap: set[str] = set()
        # What the runner writes to the run's events (`take_events`), oldest first.
        self._events: list[dict[str, Any]] = []

    # -- events ---------------------------------------------------------------------

    def take_events(self) -> list[dict[str, Any]]:
        """The events recorded since the last call, each `{"kind": ..., **data}`, and
        forget them. The runner writes them to the run's `events.jsonl`."""
        out, self._events = self._events, []
        return out

    def _event(self, kind: str, **data: Any) -> None:
        self._events.append({"kind": kind, "observed_at": self.clock().isoformat(), **data})

    def _terminate(self, pod_id: str, reason: str) -> TerminateAnswer:
        """Terminate `pod_id` and record what the terminate got back (`pod_terminated`).
        A terminate that raises is recorded as failed and re-raised."""
        try:
            answer = self.api.terminate_pod_answer(pod_id)
        except Exception as e:
            self._event("pod_terminate_failed", pod=pod_id, reason=reason, error=str(e)[:500])
            raise
        self._event("pod_terminated", pod=pod_id, reason=reason, **answer.record())
        return answer

    def _refused(
        self,
        pod_id: str,
        error: BaseException,
        *,
        stage: str,
        launched_at: datetime,
        hourly_micros: Micros,
        terminated: bool,
    ) -> None:
        """Record a pod refused before its engine started (`pod_refused`): why, at which
        stage, whether the terminate went through, and its money.

        At `create` the pod never became a host, so the budget guard never accrued it:
        `accrued_micros` is what the runner adds to the bench's spend for it (the
        BudgetGuard's `add_refused`). It is priced the way any pod is accrued: the
        host's rate (the larger of the API `cost` and prices.yaml, plus the container
        disk; `hourly_micros`) times its life, from just before the create to the
        terminate's answer. That is an estimate; RunPod's billing is the record of what it
        charged. At `start` the pod is a host already, and its own spend rows count it
        until its teardown, so `accrued_micros` is None (never a second count). When the
        error's facts carry `excludes` (a persistent volume), the estimate is known to
        leave that charge out, and the event says so."""
        lived_s = max((self.clock() - launched_at).total_seconds(), 0.0)
        refused = error if isinstance(error, PodRefused) else None
        at_create = stage == "create"
        self._event(
            "pod_refused",
            pod=pod_id,
            stage=stage,
            reason=refused.reason if refused is not None else "error",
            error=str(error)[:500],
            terminated=terminated,
            lived_s=round(lived_s, 3),
            hourly_micros=hourly_micros,
            accrued_micros=cost_for_seconds(hourly_micros, lived_s) if at_create else None,
            accrued_by="refusal" if at_create else "host",
            **(refused.facts if refused is not None else {}),
        )

    def _create_unknown(
        self,
        name: str,
        create_error: RunpodApiError,
        *,
        launched_at: datetime,
        search_error: str | None,
    ) -> None:
        """Record a create whose pod is not known (`pod_create_unknown`): the create got
        no usable answer, and the search by `name` raised (`search_error`) or found no
        pod. The facts: `unknown_create_facts`."""
        lived_s = max((self.clock() - launched_at).total_seconds(), 0.0)
        facts = unknown_create_facts(name, create_error, lived_s=lived_s, search_error=search_error)
        log.warning("%s", facts["error"])
        self._event(UNKNOWN_EVENT, **facts)

    def _misplaced(
        self,
        pod_id: str,
        *,
        data_center: str | None,
        source: str,
        launched_at: datetime,
        cost: Any,
    ) -> None:
        """Record a pod refused for its placement (`pod_misplaced`): where it was placed
        (None: not readable), what said so, how long it lived (create to terminated),
        its API price as answered, and that price over its life (an estimate: RunPod's
        billing is the record of what it charged)."""
        lived_s = max((self.clock() - launched_at).total_seconds(), 0.0)
        positive = _positive_cost(cost)
        self._event(
            "pod_misplaced",
            pod=pod_id,
            data_center=data_center,
            allowed=list(self.spec.data_center_ids or []),
            source=source,
            lived_s=round(lived_s, 3),
            cost=cost,
            est_cost_micros=(
                cost_for_seconds(usd_to_micros(positive), lived_s) if positive is not None else None
            ),
        )

    # -- SSH identity -----------------------------------------------------------

    def _ssh_root(self) -> Path:
        if self._ssh_dir is None:
            # Short path under /tmp: ControlMaster socket paths are limited to ~104 bytes.
            base = "/tmp" if os.path.isdir("/tmp") else None
            self._ssh_dir = Path(tempfile.mkdtemp(prefix="loom-rp-", dir=base))
            atexit.register(_rm_tree, self._ssh_dir)
        self._ssh_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._ssh_dir, 0o700)
        return self._ssh_dir

    def _keypair(self) -> tuple[Path, str]:
        """This runner's SSH key (one per provider instance, never written to results)."""
        if self._key is None:
            self._key = generate_keypair(self._ssh_root() / "key")
        return self._key

    def _ssh_address(self, host: Host, pod: Mapping[str, Any]) -> tuple[str, int]:
        """The pod's public SSH (ip, port): `runtime.ports` of this read, remembered.

        Live (smoke 57733138, 2026-12-04; docs/runpod-v2-migration-spec.md D4, "Runtime
        gaps"), a pod that had served answered for about 30 s without a usable 22/tcp in
        `runtime.ports`, then jobs worked again on it. The responses were not logged:
        `runtime` may have been null or lacked the entry, and the status was only "not
        gone" (`check_host` let it through), RUNNING or not. So while a pod that is not
        gone has no address, the one last seen is used; a fresh address always wins. No
        grace period: a pod whose sshd is really gone fails `run_detached`'s unreachable
        limit, and a gone pod raises `HostLost` from `check_host`. A pod never seen with
        an address raises as before."""
        pod_id = host.host_id
        fresh = public_ssh(pod)
        known = self._ssh_addr.get(pod_id)
        if fresh is not None:
            if pod_id in self._runtime_gap:
                self._runtime_gap.discard(pod_id)
                log.info("%s: runtime is back (%s:%d)", pod_id, *fresh)
            if known is not None and known != fresh:
                log.warning("%s: SSH address moved from %s:%d to %s:%d", pod_id, *known, *fresh)
            self._ssh_addr[pod_id] = fresh
            return fresh
        status = str(pod.get("status") or "")
        if known is not None and status not in GONE_STATES:
            if pod_id not in self._runtime_gap:
                self._runtime_gap.add(pod_id)
                log.warning(
                    "%s: %s but this read has no public 22/tcp (runtime null or no 22/tcp "
                    "entry); using the last known SSH address %s:%d",
                    pod_id,
                    status or "no status",
                    *known,
                )
            return known
        raise RuntimeError(f"{pod_id}: no public SSH address yet")

    def _target(self, host: Host, pod: Mapping[str, Any]) -> SshTarget:
        addr = self._ssh_address(host, pod)
        root = self._ssh_root()
        control = root / "cm"
        control.mkdir(mode=0o700, exist_ok=True)
        return SshTarget(
            host=addr[0],
            port=addr[1],
            key_path=self._keypair()[0],
            known_hosts=root / f"known_hosts-{host.host_id}",
            control_dir=control,
        )

    # -- provisioning -------------------------------------------------------------

    def _validate_request(self, req: HostRequest) -> str:
        if req.cloud != "runpod":
            raise ValueError(f"runpod needs cloud 'runpod', got {req.cloud!r}")
        if req.region not in (None, self.spec.cloud_type):
            raise ValueError(f"request region {req.region} != cloud type {self.spec.cloud_type}")
        if req.market is not Market.ON_DEMAND:
            raise ValueError(f"runpod pods are on_demand, not {req.market}")
        if not req.instance_type:
            raise ValueError("instance_type is required")
        if not req.image or not _PINNED_RE.match(req.image):
            raise ValueError(f"image must be pinned as repo@sha256:<digest>, got {req.image!r}")
        if req.disk_gb <= 0:
            raise ValueError("disk_gb (the container disk) must be positive")
        if not 0 < req.ttl_s <= self.settings.max_ttl_s:
            raise ValueError(f"ttl_s must be in (0, {self.settings.max_ttl_s}], got {req.ttl_s}")
        experiment = req.tags.get(EXPERIMENT_TAG)
        if not experiment or not _SAFE_ID_RE.match(experiment):
            raise ValueError(f"tags[{EXPERIMENT_TAG!r}] must match {_SAFE_ID}")
        if POD_NAME_TAG in req.tags:
            raise ValueError(f"tag {POD_NAME_TAG!r} is set by the provider")
        it = self.prices.instance("runpod", self.spec.cloud_type, req.instance_type)
        if it.gpu_count != req.gpus:
            raise ValueError(
                f"{req.instance_type} is priced for {it.gpu_count} GPUs, request has {req.gpus}"
            )
        return experiment

    def _gpu_type_id(self, instance_type: str) -> str:
        if self.spec.gpu_type_id:
            return self.spec.gpu_type_id
        gpu = self.prices.instance("runpod", self.spec.cloud_type, instance_type).gpu
        try:
            return RUNPOD_GPU_TYPE_IDS[gpu]
        except KeyError:
            raise ValueError(f"no RunPod GPU type id for {gpu}; set provider.gpu_type_id") from None

    def _disk_micros(self, disk_gb: int) -> Micros:
        storage = self.prices.region("runpod", self.spec.cloud_type).storage
        if storage is None:
            raise KeyError(f"no storage price for runpod/{self.spec.cloud_type}")
        return math.ceil(Fraction(storage.per_gb_month * disk_gb, HOURS_PER_MONTH))

    def pod_name(self, experiment: str, ttl_at: datetime) -> str:
        """`{prefix}-{experiment[:8]}-{ttl_epoch}-{nonce}`: the reaper reads the TTL back."""
        nonce = secrets.token_hex(3)
        name = f"{self.settings.name_prefix}-{experiment[:8]}-{int(ttl_at.timestamp())}-{nonce}"
        return name[:POD_NAME_MAX]

    def start_command(self, ttl_at: datetime) -> str:
        script = render_script(
            "pod_start",
            template_dir=TEMPLATE_DIR,
            TTL_EPOCH=int(ttl_at.timestamp()),
            STAGE_FILE=runpod_layout.STAGE_FILE,
            LOOM_ROOT=runpod_layout.LOOM_ROOT,
            SSH_DIR=runpod_layout.SSH_DIR,
            SSHD_CONFIG=runpod_layout.SSHD_CONFIG,
            CTL_ROOT=runpod_layout.CTL_ROOT,
            JOB_UID=runpod_layout.JOB_UID,
            JOB_USER=runpod_layout.JOB_USER,
            JOB_HOME=runpod_layout.JOB_HOME,
            AUTHORIZE_ACCOUNT_KEY=int(self.settings.authorize_account_key),
            GRAPHQL_URL=self.settings.graphql_url,
        )
        if len(script.encode()) > MAX_START_CMD_BYTES:
            raise ValueError(f"pod start command is over {MAX_START_CMD_BYTES} bytes")
        return script

    def pod_env(self, experiment: str, ttl_at: datetime, pubkey: str) -> dict[str, str]:
        """The pod's environment: readable by anyone with the account key, so it holds
        the HF secret only as RunPod's reference, Loom's own values and a public key."""
        return {
            "HF_TOKEN": "{{ RUNPOD_SECRET_" + self.settings.hf_secret_name + " }}",
            MANAGED_ENV: "true",
            TTL_ENV: str(int(ttl_at.timestamp())),
            "LOOM_EXPERIMENT": experiment,
            "LOOM_OWNER": self.settings.owner,
            SSH_PUBKEY_ENV: pubkey,
        }

    def pod_body(
        self,
        req: HostRequest,
        *,
        name: str,
        experiment: str,
        ttl_at: datetime,
        pubkey: str,
        data_centers: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """The RunPod REST v2 create body (`CreatePodRequest`, docs/runpod-v2-migration-spec.md
        §4.2). `data_centers` (datacenters seen with stock) aims where RunPod may place
        the pod; otherwise the spec's `data_center_ids`, else any.

        One GPU type with its count and a CUDA floor: `minCudaVersion` is the lowest of
        `allowed_cuda_versions` (D1; v2's `allowedCudaVersions` matches exactly, and no
        host reports "13.0" itself). The start script goes in `cmd` with `entrypoint`
        `bash -c`, so its argv stays exact (`args` would be shell-split). No `mounts`: no
        volume is asked for (v1 needed `volumeInGb: 0`); every v2 pod is on-demand.
        `startSsh` only with `authorize_account_key`: v2 injects the account's registered
        key (`PUBLIC_KEY`) only then (D5)."""
        assert req.instance_type is not None
        body: dict[str, Any] = {
            "name": name,
            "image": req.image,
            "cloud": self.spec.cloud_type.upper(),
            "gpu": {
                "id": self._gpu_type_id(req.instance_type),
                "count": req.gpus,
                "minCudaVersion": cuda_floor(self.spec.allowed_cuda_versions),
            },
            "disk": req.disk_gb,
            "ports": ["22/tcp"],
            "entrypoint": ["bash", "-c"],
            "cmd": [self.start_command(ttl_at)],
            "env": self.pod_env(experiment, ttl_at, pubkey),
        }
        if self.settings.authorize_account_key:
            body["startSsh"] = True
        if data_centers:
            body["dataCenterIds"] = list(data_centers)
        elif self.spec.data_center_ids:
            body["dataCenterIds"] = list(self.spec.data_center_ids)
        return body

    def _create(
        self,
        body: Mapping[str, Any],
        *,
        launched_at: datetime,
        listed: Micros,
        disk: Micros,
    ) -> dict[str, Any]:
        """POST /pods; when the request fails without a clear refusal, terminate any pod
        it created anyway (found by its unique name, over every page) before re-raising:
        no answer, a 5xx (never a capacity refusal in v2, D2), or any 2xx Loom cannot use
        (D2): a 202 (a queued create Loom never asks for: `create_pod` cancelled the
        entry; this catches a pod it had already become), a 201 whose body is not JSON or
        has no pod id, or another 2xx. The pool manager's `_create` does the same.

        Each pod found that way was created and billed, and is refused before its engine
        started: it is recorded as `pod_refused` (reason `create_failed`) and accrued in
        the bench's spend, priced from `launched_at` (taken before the POST) to the
        terminate's answer at `_refused_rate` (its listed `cost` when that is higher). The
        owner's rule of 2026-12-11 then holds the next RunPod run as for any refused pod.

        When the search by name raises, or finds no pod, whether RunPod made a pod is not
        known: a pod may exist and bill that the bench cannot see (the list can lag a
        create). That is recorded as `pod_create_unknown` (`_create_unknown`) and held
        like a refused pod until it is named.

        Any other error out of the create (not a `RunpodApiError`: `RunpodApi` turns every
        httpx request error into one, so this is a bug or an error it did not foresee)
        is taken as no usable answer too (status None): the request may have been sent,
        so the pod is searched for, recorded and held the same way (the review of
        d884ea4), and the original error is raised."""
        try:
            return self.api.create_pod(body)
        except Exception as raised:
            e = (
                raised
                if isinstance(raised, RunpodApiError)
                else RunpodApiError("POST", "/pods", None, _short_error(raised))
            )
            if e.status is None or e.status >= 500 or 200 <= e.status < 300:
                name = str(body["name"])
                try:
                    found = self.api.find_pods_by_name(name)
                except Exception as search:
                    self._create_unknown(
                        name, e, launched_at=launched_at, search_error=_short_error(search)
                    )
                    raise
                if not found:
                    self._create_unknown(name, e, launched_at=launched_at, search_error=None)
                # Every pod found is terminated and recorded, even when an earlier one's
                # terminate raised: the first such error is raised after the last pod.
                failed: Exception | None = None
                for pod in found:
                    pod_id = str(pod["id"])
                    error = PodRefused(
                        f"pod {pod_id} was made by a create that failed ({e}); terminated",
                        pod_id=pod_id,
                        reason="create_failed",
                        create_status=e.status,
                    )
                    terminated = False
                    try:
                        self._terminate(pod_id, "create failed; found by name")
                        terminated = True
                    except Exception as stop:
                        failed = failed or stop
                    finally:
                        self._refused(
                            pod_id,
                            error,
                            stage="create",
                            launched_at=launched_at,
                            hourly_micros=_refused_rate(pod.get("cost"), listed, disk),
                            terminated=terminated,
                        )
                if failed is not None:
                    raise failed from e
            raise

    def _provision(self, req: HostRequest, data_centers: Sequence[str] | None = None) -> Host:
        experiment = self._validate_request(req)
        assert req.instance_type is not None
        region = self.spec.cloud_type
        listed = self.prices.instance_price(
            "runpod", region, req.instance_type, Market.ON_DEMAND, allow_unverified=True
        ).per_hour
        disk = self._disk_micros(req.disk_gb)
        now = self.clock()
        ttl_at = now + timedelta(seconds=req.ttl_s)
        name = self.pod_name(experiment, ttl_at)
        pubkey = self._keypair()[1]
        body = self.pod_body(
            req,
            name=name,
            experiment=experiment,
            ttl_at=ttl_at,
            pubkey=pubkey,
            data_centers=data_centers,
        )
        pod = self._create(body, launched_at=now, listed=listed, disk=disk)
        pod_id = str(pod["id"])
        created_s = (self.clock() - now).total_seconds()
        answer = _create_answer(pod)
        log.info("RunPod create answer for %s: %s", pod_id, answer)
        self._event("pod_create_answer", pod=pod_id, answer=answer)
        # The API price judged for this pod: the create answer's, else the follow-up GET's.
        judged: Any = answer.get("cost")
        try:
            observed, cost, pod = self._check_created(req, body, pod, listed, data_centers)
            judged = cost
            # Building the host below can still fail (a bug, a price missing for the
            # disk): the pod exists and bills, so it is terminated and accrued as well.
            return self._host(
                req,
                body,
                pod,
                pod_id=pod_id,
                name=name,
                answer=answer,
                launched_at=now,
                ttl_at=ttl_at,
                created_s=created_s,
                observed=observed,
                cost=cost,
                listed=listed,
                disk=disk,
            )
        except BaseException as e:
            misplaced = isinstance(e, PodMisplaced)
            if isinstance(e, PodRefused) and _positive_cost(judged) is None:
                judged = e.facts.get("read_cost")
            # The rate a host on this pod would have accrued at (`_host`'s `instance +
            # disk`): the larger of the price judged and prices.yaml, plus the disk.
            rate = _refused_rate(judged, listed, disk)
            terminated = False
            try:
                self._terminate(
                    pod_id, "placed outside data_center_ids" if misplaced else "refused at create"
                )
                terminated = True
            finally:
                if isinstance(e, PodMisplaced):
                    self._misplaced(
                        pod_id,
                        data_center=e.data_center,
                        source="create_answer",
                        launched_at=now,
                        cost=answer.get("cost"),
                    )
                self._refused(
                    pod_id,
                    e,
                    stage="create",
                    launched_at=now,
                    hourly_micros=rate,
                    terminated=terminated,
                )
            raise

    def _host(
        self,
        req: HostRequest,
        body: Mapping[str, Any],
        pod: Mapping[str, Any],
        *,
        pod_id: str,
        name: str,
        answer: dict[str, Any],
        launched_at: datetime,
        ttl_at: datetime,
        created_s: float,
        observed: Micros,
        cost: Any,
        listed: Micros,
        disk: Micros,
    ) -> Host:
        """The host on a created pod that passed `_check_created`."""
        region = self.spec.cloud_type
        now = launched_at
        data_center = _data_center(pod)
        as_run = self.prices.with_storage(
            "runpod", region, Fraction(observed), req.disk_gb, allow_unverified=True
        )
        basis = PriceBasis(
            market=Market.ON_DEMAND,
            source="observed_api",
            observed_at=now,
            availability_zone=data_center,
            storage_gb=req.disk_gb,
            create_answer=answer,
        )
        instance = max(observed, listed)
        tags = {**req.tags, POD_NAME_TAG: name}
        return Host(
            provider=PROVIDER_NAME,
            host_id=pod_id,
            request=req,
            hourly_micros=instance + disk,
            launched_at=now,
            ttl_at=ttl_at,
            as_run_micros=as_run,
            price_basis=basis,
            info={
                "pod_name": name,
                "cloud_type": region,
                "instance_type": req.instance_type,
                "gpu_type_id": body["gpu"]["id"],
                "data_center": data_center,
                "create_answer": copy.deepcopy(answer),
                "pod_created_s": round(created_s, 3),
                "accrual_basis": {
                    "api_cost_per_hr": str(cost),
                    "api_micros_per_hour": observed,
                    "prices_yaml_micros_per_hour": listed,
                    "disk_micros_per_hour": disk,
                },
                "tags": tags,
            },
        )

    def _check_created(
        self,
        req: HostRequest,
        body: Mapping[str, Any],
        pod: dict[str, Any],
        listed: Micros,
        data_centers: Sequence[str] | None,
    ) -> tuple[Micros, Any, dict[str, Any]]:
        """(the API price in micros/h, the raw `cost`, the pod record) of a created pod,
        or `PodRefused` (a RuntimeError) when it must not be used (the caller terminates
        it, and records and accrues it, `_refused`):
        - the answer's gpu.id, gpu.count or cloud differ from the request (D5);
        - no positive `cost` in the answer nor in one follow-up GET, or that GET fails
          (D10: the price guard would be off); a later refusal of a pod priced by that GET
          carries the GET's cost in its facts (`read_cost`);
        - the price is above prices.yaml x `max_price_ratio`;
        - the answer's `mounts.persistent` names a volume: Loom asks for none, and it would
          bill apart from `cost` (D5; docs/runpod-v2-migration-spec.md §9 step 7, "stop
          and decide");
        - a multi-GPU pod whose cost x GPUs is under 1.5 x the listed per-pod price: it
          looks priced per GPU (D10);
        - a datacenter outside the spec's `data_center_ids` (D9): `PodMisplaced`, which
          fails the provision. Outside a stock-steered list only warns: steering aims,
          the spec restricts."""
        pod_id = str(pod["id"])
        mismatch = _answer_mismatch(pod, body)
        if mismatch is not None:
            raise PodRefused(
                f"pod {pod_id} is not the pod asked for: {mismatch}; terminated",
                pod_id=pod_id,
                reason="not_asked_for",
            )
        persistent = _persistent_volume(pod)
        if persistent is not None:
            raise PodRefused(
                f"pod {pod_id}'s create answer has a persistent volume ({persistent!r}), which "
                "Loom never asks for and which bills apart from its cost; terminated",
                pod_id=pod_id,
                reason="persistent_volume",
                volume=copy.deepcopy(persistent),
                # The pod's money estimate leaves the volume out: it bills apart, at a
                # price the bench does not have. RunPod's billing has it.
                excludes=VOLUME_EXCLUDED,
            )
        cost = _positive_cost(pod.get("cost"))
        if cost is None:
            try:
                fresh = self.api.get_pod(pod_id)
            except Exception as e:
                raise PodRefused(
                    f"pod {pod_id}: the create answer has no cost and reading it failed "
                    f"({e}); terminated",
                    pod_id=pod_id,
                    reason="no_price",
                ) from e
            if fresh is not None:
                pod = fresh
            cost = _positive_cost(pod.get("cost"))
            if cost is None:
                raise PodRefused(
                    f"pod {pod_id} has no positive cost ({pod.get('cost')!r}) in its create "
                    "answer or on a second read: the price guard cannot run; terminated",
                    pod_id=pod_id,
                    reason="no_price",
                )
            try:
                return self._check_priced(req, body, pod, listed, data_centers, cost)
            except PodRefused as e:
                # The price judged came from the GET, not the create answer (which stays
                # as RunPod sent it, F1): the refusal carries it, so the pod is accrued
                # at the price that was judged (`_provision`, `_refused_rate`).
                e.facts["read_cost"] = cost
                raise
        return self._check_priced(req, body, pod, listed, data_centers, cost)

    def _check_priced(
        self,
        req: HostRequest,
        body: Mapping[str, Any],
        pod: dict[str, Any],
        listed: Micros,
        data_centers: Sequence[str] | None,
        cost: Any,
    ) -> tuple[Micros, Any, dict[str, Any]]:
        """`_check_created`'s checks once the pod has a positive `cost` (from the create
        answer, or from the follow-up GET): the price guard, the per-GPU price, and the
        placement."""
        pod_id = str(pod["id"])
        observed = usd_to_micros(cost)
        if Fraction(observed) > Fraction(listed) * Fraction(self.settings.max_price_ratio):
            raise PodRefused(
                f"pod {pod_id} costs {observed / 1e6:.4f} $/h, above prices.yaml "
                f"{listed / 1e6:.4f} x {self.settings.max_price_ratio}: terminated; "
                "update bench/prices.yaml or raise max_price_ratio",
                pod_id=pod_id,
                reason="price_above_ratio",
            )
        gpus = int(body["gpu"]["count"])
        if gpus >= 2 and Fraction(observed) * gpus < Fraction(listed) * PER_GPU_COST_FACTOR:
            raise PodRefused(
                f"pod {pod_id} ({gpus} GPUs) costs {observed / 1e6:.4f} $/h, which looks "
                f"per GPU: x{gpus} is under 1.5 x the listed per-pod {listed / 1e6:.4f} $/h; "
                "terminated (a real price cut: update bench/prices.yaml)",
                pod_id=pod_id,
                reason="per_gpu_price",
                # The refusal is accrued at the larger of this cost and the listed per-pod
                # price (`_refused_rate`). If RunPod bills this cost per GPU, the pod's
                # real rate is cost x GPUs, up to 1.5 x the listed price, so the estimate
                # can be low by that much. Recorded, not priced: RunPod's billing is the
                # record (the rule itself is unchanged).
                per_gpu_times_count_micros=observed * gpus,
                estimate_note=(
                    f"the API cost looks per GPU: if RunPod bills it x{gpus}"
                    f" ({observed * gpus / 1e6:.4f} $/h), this estimate at the larger of the"
                    " API cost and the listed per-pod price can be low; RunPod's billing is"
                    " the record"
                ),
            )
        data_center = _data_center(pod)
        allowed = self.spec.data_center_ids
        if data_center is not None and allowed and data_center not in allowed:
            raise PodMisplaced(
                f"pod {pod_id} was placed in {data_center}, outside the spec's "
                f"data_center_ids {', '.join(allowed)}; terminated",
                pod_id=pod_id,
                data_center=data_center,
            )
        if data_center is not None and data_centers and data_center not in data_centers:
            log.warning(
                "pod %s was placed in %s, not in the stocked %s it was aimed at",
                pod_id,
                data_center,
                ", ".join(data_centers),
            )
        return observed, cost, pod

    async def provision(self, req: HostRequest) -> Host:
        """Create the pod. While RunPod has no matching GPU in stock, keep trying for up
        to `capacity_wait_s`; each attempt gets a fresh name and TTL, so time spent
        waiting never shortens the pod's life.

        The first create goes out at once. After a stock refusal, RunPod's per-datacenter
        availability (`RunpodApi.gpu_stock`) is read every `availability_poll_s`, and the
        next create goes out only when an allowed datacenter shows stock, aimed at those
        datacenters. A create refused while the same datacenters still show stock waits
        out the backoff (`base.CAPACITY_BACKOFF_S`) before the next; a datacenter newly showing
        stock is tried at once. If the availability query fails, the wait falls back to
        blind creates on the backoff schedule: a broken signal never blocks a run.

        A pod RunPod places outside the spec's `data_center_ids` (v2 calls the create's
        list "preferred") is not retried: it is terminated at once (`_provision`,
        recorded as `pod_misplaced` and `pod_refused`) and the provision fails (D9). Such
        a pod is created and billed (its estimate is accrued in the bench's spend, as
        every refused pod's is), and creating another one is the owner's decision: "No
        automatic retry of a misplaced pod" (the owner, 2026-12-11).
        """
        start = self.clock()
        deadline = start + timedelta(seconds=self.settings.capacity_wait_s)
        backoff = capacity_backoff()
        target: list[str] | None = None  # datacenters the next create is aimed at
        state = _StockWatch()
        while True:
            try:
                return await asyncio.to_thread(self._provision, req, target)
            except RunpodApiError as e:
                if not e.no_capacity:
                    raise
                left = (deadline - self.clock()).total_seconds()
                if left <= 0:
                    raise
                refused = target
                retry_at = self.clock() + timedelta(seconds=min(next(backoff), left))
                log.warning(
                    "RunPod refused a %s create for lack of stock%s (waited %.0f s, %.0f s left)",
                    req.instance_type,
                    f" in {', '.join(refused)}" if refused else "",
                    (self.clock() - start).total_seconds(),
                    left,
                )
            target = await self._wait_for_stock(req, start, deadline, retry_at, refused, state)

    async def _wait_for_stock(
        self,
        req: HostRequest,
        start: datetime,
        deadline: datetime,
        retry_at: datetime,
        refused: list[str] | None,
        state: _StockWatch,
    ) -> list[str] | None:
        """Wait until a create is worth sending; the datacenters to aim it at (None: the
        spec's own, as a blind create)."""
        assert req.instance_type is not None
        gpu = self._gpu_type_id(req.instance_type)
        allowed = self.spec.data_center_ids
        while True:
            now = self.clock()
            if now >= deadline:
                return None  # one last create at the deadline, as the blind wait does
            try:
                listed = await asyncio.to_thread(self.api.gpu_stock, gpu)
            except Exception as e:
                if not state.failed:
                    log.warning(
                        "RunPod availability query failed (%s); blind creates on the backoff "
                        "schedule instead",
                        str(e)[:200],
                    )
                    state.failed = True
                await self.sleep(
                    max(
                        0.0, min((retry_at - now).total_seconds(), (deadline - now).total_seconds())
                    )
                )
                return None
            if state.failed:
                log.info("RunPod availability query works again")
                state.failed = False
            stocked = [dc for dc in listed if allowed is None or dc in allowed]
            waited = (now - start).total_seconds()
            if stocked != state.seen:
                log.warning(
                    "RunPod %s stock: %s (waited %.0f s)",
                    gpu,
                    ", ".join(stocked) if stocked else "none in any allowed datacenter",
                    waited,
                )
                state.seen = stocked
            new = refused is not None and bool(set(stocked) - set(refused))
            if stocked and (now >= retry_at or refused is None or new):
                return stocked
            await self.sleep(
                min(self.settings.availability_poll_s, (deadline - now).total_seconds())
            )

    # -- host state ---------------------------------------------------------------

    async def check_host(self, host: Host) -> dict[str, Any]:
        """The pod; raise `HostLost` if it is gone, exited or terminated."""
        pod = await asyncio.to_thread(self.api.get_pod, host.host_id)
        lost = pod_loss(pod, host.host_id, host.launched_at, self.clock())
        if lost is not None:
            raise lost
        assert pod is not None
        return pod

    async def _wait_for_ssh_address(self, host: Host) -> dict[str, Any]:
        """The pod once it is RUNNING with a public SSH address (v2 `runtime.ports`, read
        by id). With the spec's `data_center_ids`, a RUNNING pod the API places outside
        them is terminated and fails; one whose `dataCenterId` is still null is returned,
        and `start_engine` reads its placement in the pod before anything else (D9)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.pod_ready_timeout_s
        allowed = self.spec.data_center_ids
        while True:
            pod = await self.check_host(host)
            running = pod.get("status") == "RUNNING"
            data_center = _data_center(pod)
            if running and allowed and data_center is not None and data_center not in allowed:
                await self._refuse_placement(
                    host,
                    data_center=data_center,
                    source="api_running",
                    why=f"runs in {data_center}, outside the spec's data_center_ids "
                    f"{', '.join(allowed)}",
                )
            if running and public_ssh(pod) is not None:
                return pod
            if loop.time() > deadline:
                raise TimeoutError(
                    f"{host.host_id}: no public SSH address after "
                    f"{self.settings.pod_ready_timeout_s}s"
                )
            await self.sleep(self.settings.poll_interval_s)

    async def _wait_for_ssh(self, host: Host, target: SshTarget) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.ssh_online_timeout_s
        while True:
            res = await self.ssh.run(target, "echo loom-online\n", timeout_s=60)
            if res.returncode == 0 and "loom-online" in res.stdout:
                return
            if res.returncode != SSH_UNREACHABLE:
                raise RuntimeError(f"{host.host_id}: SSH probe exited {res.returncode}")
            await self.check_host(host)
            if loop.time() > deadline:
                raise TimeoutError(
                    f"{host.host_id}: SSH not reachable after {self.settings.ssh_online_timeout_s}s"
                )
            await self.sleep(self.settings.poll_interval_s)

    async def _refuse_placement(
        self, host: Host, *, data_center: str | None, source: str, why: str
    ) -> NoReturn:
        """Terminate a pod whose placement is outside the spec's `data_center_ids` or
        unknown, record it (`pod_refused`, `pod_misplaced`), and raise `PodMisplaced`. The run's
        teardown then finds it already gone."""
        reason = "placed outside data_center_ids" if data_center else "placement unknown"
        error = PodMisplaced(
            f"{host.host_id} {why}; terminated", pod_id=host.host_id, data_center=data_center
        )
        terminated = False
        answer = host.info.get("create_answer")
        try:
            await asyncio.to_thread(self._terminate, host.host_id, reason)
            terminated = True
        finally:
            # Both records, even when the terminate raised.
            # A host already: its own spend rows count it until its teardown.
            self._refused(
                host.host_id,
                error,
                stage="start",
                launched_at=host.launched_at,
                hourly_micros=host.hourly_micros,
                terminated=terminated,
            )
            self._misplaced(
                host.host_id,
                data_center=data_center,
                source=source,
                launched_at=host.launched_at,
                cost=answer.get("cost") if isinstance(answer, Mapping) else None,
            )
        raise error

    async def _check_placement_in_pod(self, host: Host) -> str:
        """The pod's own datacenter, read in the pod before any weight download, when the
        spec pins `data_center_ids` and the API's `dataCenterId` is still null at
        RUNNING (seen on 2026-12-04, run 2: null while RUNNING with 22/tcp mapped).
        RunPod injects it into the container as `RUNPOD_DC_ID`. Inside the list it is
        returned; outside, unset, or not readable, the pod is terminated and
        `PodMisplaced` raised: an unknown placement never counts as inside the list."""
        allowed = self.spec.data_center_ids or []
        script = render_script(
            "read_placement", template_dir=TEMPLATE_DIR, PROC1_ENVIRON=runpod_layout.PROC1_ENVIRON
        )
        try:
            stdout = await self._run(
                host, script, timeout_s=PLACEMENT_READ_TIMEOUT_S, what="read placement"
            )
        except RemoteCommandError as e:
            await self._refuse_placement(
                host,
                data_center=None,
                source="pod_side",
                why=f"has a null dataCenterId and its own datacenter could not be read ({e})",
            )
        _, system = parse_markers(stdout)
        data_center = system.get("data_center") or None
        if "loom-placement-done" not in stdout or data_center is None:
            await self._refuse_placement(
                host,
                data_center=None,
                source="pod_side",
                why="has a null dataCenterId and no RUNPOD_DC_ID in the pod",
            )
        if data_center not in allowed:
            await self._refuse_placement(
                host,
                data_center=data_center,
                source="pod_side",
                why=f"runs in {data_center} (RUNPOD_DC_ID in the pod; dataCenterId null), "
                f"outside the spec's data_center_ids {', '.join(allowed)}",
            )
        log.info(
            "%s: dataCenterId null at RUNNING; the pod says %s, inside the spec's list",
            host.host_id,
            data_center,
        )
        return data_center

    async def _run(self, host: Host, script: str, *, timeout_s: float, what: str) -> str:
        pod = await self.check_host(host)

        async def check() -> None:
            await self.check_host(host)

        return await run_detached(
            self.ssh,
            self._target(host, pod),
            script,
            what=f"{host.host_id}: {what}",
            timeout_s=timeout_s,
            poll_s=self.settings.poll_interval_s,
            check_host=check,
            ctl_root=runpod_layout.CTL_ROOT,
            sleep=self.sleep,
            # A timed-out script keeps the markers it printed (a start's host facts).
            stdout_on_timeout=True,
        )

    # -- engine -------------------------------------------------------------------

    @staticmethod
    def start_allowance_s(launch: EngineLaunch, weights: WeightsPlan) -> int:
        """How long an engine start may take, TTL aside: the ready timeout, plus the
        download allowance when it fetches weights."""
        return math.ceil(launch.ready_timeout_s) + (DOWNLOAD_ALLOWANCE_S if weights.fetch else 0)

    def engine_script(
        self,
        launch: EngineLaunch,
        *,
        warm: bool,
        weights: WeightsPlan,
        start_timeout_s: int | None = None,
    ) -> str:
        """The rendered start_engine; `start_timeout_s` is the script's own deadline
        (default: the full allowance)."""
        if start_timeout_s is None:
            start_timeout_s = self.start_allowance_s(launch, weights)
        return render_script(
            "start_engine",
            template_dir=TEMPLATE_DIR,
            WARM=int(warm),
            FETCH_WEIGHTS=flat(weights.fetch),
            CACHED_WEIGHTS=flat(weights.cached),
            WEIGHTS_DIR=runpod_layout.WEIGHTS_DIR,
            PORT=launch.port,
            SERVED_MODEL=launch.served_model,
            READY_TIMEOUT_S=math.ceil(launch.ready_timeout_s),
            ENGINE_STALL_S=self.settings.engine_stall_s,
            WEIGHTS_STALL_S=WEIGHTS_STALL_S,
            WEIGHTS_MIN_PROGRESS_BYTES=WEIGHTS_MIN_PROGRESS_BYTES,
            WEIGHTS_RESTARTS=WEIGHTS_RESTARTS,
            WEIGHTS_EXPECTED_BYTES=fetch_bytes(weights.fetch, self.weight_sizes),
            WEIGHTS_ENGINE_ALLOWANCE_S=WEIGHTS_ENGINE_ALLOWANCE_S,
            WEIGHTS_MIN_BYTES_PER_S=self.spec.weights_min_bytes_per_s or 0,
            START_TIMEOUT_S=start_timeout_s,
            SMI_TIMEOUT_S=SMI_TIMEOUT_S,
            LOG_DIR=runpod_layout.LOG_DIR,
            STAGE_FILE=runpod_layout.STAGE_FILE,
            ENGINE_ENV=[f"{k}={v}" for k, v in sorted(launch.env.items())],
            ENGINE_CMD=engine_process_argv(launch, host=ENGINE_HOST),
            ENGINE_PIDFILE=runpod_layout.ENGINE_PIDFILE,
            PROC1_ENVIRON=runpod_layout.PROC1_ENVIRON,
            JOB_UID=runpod_layout.JOB_UID,
            JOB_HOME=runpod_layout.JOB_HOME,
            SCAN_DIRS=list(runpod_layout.SECRET_SCAN_DIRS),
        )

    async def start_engine(self, host: Host, launch: EngineLaunch, *, warm: bool) -> Endpoint:
        if launch.image != host.request.image:
            raise ValueError(
                f"{host.host_id} was created for {host.request.image}, not {launch.image}: "
                "a pod serves one engine image"
            )
        t0 = host.launched_at if not warm else self.clock()
        controller: dict[str, float] = {}
        pod: dict[str, Any] | None = None
        pod_placement: str | None = None  # read in the pod (`_check_placement_in_pod`)
        if not warm:
            controller["pod_created"] = float(host.info.get("pod_created_s", 0.0))
            pod = await self._wait_for_ssh_address(host)
            controller["pod_running"] = (self.clock() - t0).total_seconds()
            await self._wait_for_ssh(host, self._target(host, pod))
            controller["ssh_online"] = (self.clock() - t0).total_seconds()
            if self.spec.data_center_ids and _data_center(pod) is None:
                pod_placement = await self._check_placement_in_pod(host)
        # Every checkpoint the engine loads must be on the pod before it starts offline:
        # a warm restart onto a checkpoint no earlier start downloaded fetches it too.
        weights = self.weights.plan(host.host_id, launch, warm=warm)
        # End before the pod's TTL (with time to read the logs and tear down), so a start
        # that hangs fails with its stderr tail rather than as HostLost with nothing. The
        # script's own deadline (`script_s`) comes START_SCRIPT_MARGIN_S before the
        # runner's timeout, so it fails first, with its log tail.
        allowance = self.start_allowance_s(launch, weights)
        to_ttl = math.floor((host.ttl_at - self.clock()).total_seconds())
        script_s = min(allowance, to_ttl - START_TTL_MARGIN_S - START_SCRIPT_MARGIN_S)
        if script_s <= 0:
            stages = {k: round(v, 3) for k, v in controller.items()}
            raise EngineStartFailed(
                f"{host.host_id}: {to_ttl}s left to the pod's TTL: no time to start "
                f"{launch.engine} {launch.served_model} (it keeps {START_TTL_MARGIN_S}s "
                "for logs and teardown)",
                stages=stages,
                system={"pod_id": host.host_id},
            )
        if script_s < allowance:
            log.info(
                "%s: engine start limited to %ds (of %ds) by the pod's TTL",
                host.host_id,
                script_s,
                allowance,
            )
        try:
            stdout = await self._run(
                host,
                self.engine_script(launch, warm=warm, weights=weights, start_timeout_s=script_s),
                timeout_s=script_s + START_SCRIPT_MARGIN_S,
                what=f"start {launch.engine} {launch.served_model} ({launch.model_repo})",
            )
        except RemoteCommandError as e:
            # The script prints the host's facts and stages as it goes: keep what it
            # reported before failing (the GPU topology, for a hang at NCCL init).
            failed_stages, failed_system = parse_markers(e.stdout)
            if "weights_ready" in failed_stages:
                self.weights.downloaded(host.host_id, weights)
            stages = {k: round(v, 3) for k, v in controller.items()}
            stages.update(stage_offsets(failed_stages, t0.timestamp()))
            raise EngineStartFailed(
                str(e), stages=stages, system={**failed_system, "pod_id": host.host_id}
            ) from e
        pod_stages, system = parse_markers(stdout)
        self.weights.downloaded(host.host_id, weights)
        if system.get("job_isolation") != "ok":
            raise RuntimeError(f"{host.host_id}: engine start did not prove job isolation")
        stages = {k: round(v, 3) for k, v in controller.items()}
        stages.update(stage_offsets(pod_stages, t0.timestamp()))
        stages = dict(sorted(stages.items(), key=lambda kv: kv[1]))
        info: dict[str, Any] = {
            **system,
            "pod_id": host.host_id,
            "cloud_type": host.info.get("cloud_type"),
            "instance_type": host.info.get("instance_type"),
            "gpu_type_id": host.info.get("gpu_type_id"),
            "data_center": host.info.get("data_center") or system.get("data_center"),
        }
        if pod is not None:
            info["data_center"] = _data_center(pod) or pod_placement or info["data_center"]
        if pod_placement is not None:
            # The pin was checked on the pod's own RUNPOD_DC_ID, the API's being null.
            info["data_center_checked_in_pod"] = pod_placement
        if "gpus" in info:
            info["gpus"] = [g.strip() for g in str(info["gpus"]).split(",") if g.strip()]
        if "gpu_count" in info:
            try:
                info["gpu_count"] = int(info["gpu_count"])
            except ValueError:
                info["gpu_count"] = len(info.get("gpus", []))
        base = f"http://{ENGINE_HOST}:{launch.port}"
        return Endpoint(
            base_url=f"{base}/v1",
            metrics_url=f"{base}{metrics_path(launch.engine)}",
            engine=launch.engine,
            served_model=launch.served_model,
            start_stages=stages,
            warm=warm,
            system=info,
        )

    async def stop_engine(self, host: Host) -> None:
        script = render_script(
            "stop_engine",
            template_dir=TEMPLATE_DIR,
            ENGINE_PIDFILE=runpod_layout.ENGINE_PIDFILE,
            STOP_TIMEOUT_S=STOP_TIMEOUT_S,
        )
        await self._run(host, script, timeout_s=STOP_TIMEOUT_S * 3 + 60, what="stop engine")

    # -- jobs -----------------------------------------------------------------------

    def _job_timeout_s(self, job: LoadJob) -> int:
        if job.duration_s is None:
            return self.settings.job_timeout_s + JOB_ALLOWANCE_S
        budget = job.duration_s + job.warmup_s + job.request_timeout_s + job.drain_timeout_s
        return math.ceil(budget) + JOB_ALLOWANCE_S

    def _presign(self, method: str, key: str) -> str:
        url = self.s3.generate_presigned_url(
            method,
            Params={"Bucket": self.settings.bucket, "Key": key},
            ExpiresIn=self.settings.presign_expiry_s,
        )
        return check_url(str(url))

    def job_prefix(self, host: Host, run_id: str) -> str:
        if not _SAFE_ID_RE.match(run_id):
            raise ValueError(f"run_id must match {_SAFE_ID}")
        return f"runs/{host.request.tags[EXPERIMENT_TAG]}/{run_id}/"

    def _pod_tokenizer(
        self, spec: TokenizerSpec | None
    ) -> tuple[TokenizerSpec | None, dict[str, str]]:
        """`spec` pointed at the snapshot the engine start downloaded in the pod (read in
        place: the job has no HF token), and the run_job.sh variables that check it."""
        if spec is None or spec.kind != "hf":
            return spec, {"MODEL_CACHE_DIR": "", "MODEL_REVISION": ""}
        repo, revision = spec.repo, spec.revision
        if repo is None or not _HF_REPO_RE.match(repo):
            raise ValueError(f"hf tokenizer repo must be org/name, got {repo!r}")
        if revision is None or not _COMMIT_RE.match(revision):
            raise ValueError(f"hf tokenizer {repo} needs a pinned commit, got {revision!r}")
        cache = f"{runpod_layout.WEIGHTS_DIR}/hub/{hf_cache_folder(repo)}"
        local = spec.model_copy(update={"local_dir": f"{cache}/snapshots/{revision}"})
        return local, {"MODEL_CACHE_DIR": cache, "MODEL_REVISION": revision}

    def _stage(
        self,
        host: Host,
        run_id: str,
        body: str,
        *,
        command: tuple[str, ...],
        model_cache: Mapping[str, str],
        extras: str = "",
        sample_gpu: bool = False,
        data: Mapping[str, str] | None = None,
    ) -> tuple[str, str]:
        """Upload the job JSON, the wheel and its locked requirements; return (key prefix,
        rendered script). The presigned URLs exist only inside the returned script."""
        if self.wheel_path is None:
            raise ValueError("no bench wheel: set RunpodSettings.wheel_path or pass wheel_path")
        wheel = Path(self.wheel_path)
        prefix = self.job_prefix(host, run_id)
        if extras not in self._requirements:
            self._requirements[extras] = self.requirements(extras)
        reqs = self._requirements[extras].encode()
        bucket = self.settings.bucket
        self.s3.put_object(
            Bucket=bucket,
            Key=prefix + "job.json",
            Body=body.encode(),
            ContentType="application/json",
        )
        self.s3.put_object(
            Bucket=bucket, Key=prefix + "requirements.txt", Body=reqs, ContentType="text/plain"
        )
        self.s3.upload_file(str(wheel), bucket, prefix + wheel.name)
        script = render_script(
            "run_job",
            template_dir=TEMPLATE_DIR,
            WORK_DIR=f"{runpod_layout.JOBS_DIR}/{run_id}",
            ENV_ROOT=runpod_layout.CLIENT_ENV_ROOT,
            PYTHON_DIR=runpod_layout.PYTHON_DIR,
            PYTHON_URL=check_url(self.settings.client_python_url),
            PYTHON_SHA256=self.settings.client_python_sha256,
            JOB_URL=self._presign("get_object", prefix + "job.json"),
            WHEEL_URL=self._presign("get_object", prefix + wheel.name),
            WHEEL_NAME=wheel.name,
            WHEEL_SHA256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
            REQS_URL=self._presign("get_object", prefix + "requirements.txt"),
            REQS_SHA256=hashlib.sha256(reqs).hexdigest(),
            BENCH_CMD=command,
            RESULT_URL=self._presign("put_object", prefix + "result.json"),
            GPU_CSV_URL=self._presign("put_object", prefix + "gpu.csv") if sample_gpu else "",
            SAMPLE_GPU=int(sample_gpu),
            PROC1_ENVIRON=runpod_layout.PROC1_ENVIRON,
            JOB_UID=runpod_layout.JOB_UID,
            JOB_HOME=runpod_layout.JOB_HOME,
            PROC_ROOT=runpod_layout.PROC_ROOT,
            **model_cache,
            **(data or NO_DATASET),
        )
        return prefix, script

    @staticmethod
    def _pod_dataset(workload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """The job's workload reading its pinned dataset where run_job.sh downloads it
        (`DATA_DIR/<sha256>/<file name>`), and the run_job.sh variables that fetch and
        check it. A workload without a `download` block is returned as is."""
        download = workload.get("download")
        if not download:
            return dict(workload), dict(NO_DATASET)
        spec = DatasetDownload.model_validate(download)
        path = f"{runpod_layout.DATA_DIR}/{spec.sha256}/{PurePosixPath(spec.filename).name}"
        return {**workload, "path": path}, {
            "DATA_URL": spec.url,
            "DATA_SHA256": spec.sha256,
            "DATA_PATH": path,
        }

    def _stage_job(self, host: Host, job: LoadJob) -> tuple[str, str]:
        tokenizer, model_cache = self._pod_tokenizer(job.tokenizer)
        workload, data = self._pod_dataset(job.workload)
        return self._stage(
            host,
            job.run_id,
            job.model_copy(update={"tokenizer": tokenizer, "workload": workload}).model_dump_json(),
            command=LOAD_JOB_CMD,
            model_cache=model_cache,
            sample_gpu=job.sample_gpu,
            data=data,
        )

    def _stage_eval(self, host: Host, job: EvalJob) -> tuple[str, str]:
        selected = [t for t in job.suite.tasks if job.tasks is None or t.name in job.tasks]
        lmeval = any(t.kind == "lm_eval" for t in selected)
        tokenizer, model_cache = self._pod_tokenizer(job.tokenizer)
        return self._stage(
            host,
            job.run_id,
            job.model_copy(update={"tokenizer": tokenizer}).model_dump_json(),
            command=EVAL_JOB_CMD,
            model_cache=model_cache,
            extras=LMEVAL_EXTRA if lmeval else "",
        )

    def _read(self, key: str) -> bytes:
        body = self.s3.get_object(Bucket=self.settings.bucket, Key=key)["Body"]
        return bytes(body.read())

    def _fetch_result(self, prefix: str, job: LoadJob) -> LoadJobResult:
        result = LoadJobResult.model_validate_json(self._read(prefix + "result.json"))
        if job.sample_gpu:
            csv = self._read(prefix + "gpu.csv").decode()
            result = result.model_copy(update={"nvidia_smi_csv": csv})
        return result

    @staticmethod
    def _check_job_output(host: Host, stdout: str) -> None:
        _, system = parse_markers(stdout)
        if system.get("job_isolation") != "ok" or "loom-job-done" not in stdout:
            raise RuntimeError(f"{host.host_id}: job finished without its isolation check")

    async def run_job(self, host: Host, job: LoadJob) -> LoadJobResult:
        prefix, script = await asyncio.to_thread(self._stage_job, host, job)
        stdout = await self._run(
            host, script, timeout_s=self._job_timeout_s(job), what=f"job {job.run_id}"
        )
        self._check_job_output(host, stdout)
        return await asyncio.to_thread(self._fetch_result, prefix, job)

    async def run_eval(self, host: Host, job: EvalJob) -> EvalJobResult:
        """Run the eval in the pod, where the engine listens. Bounded by `job_timeout_s`."""
        prefix, script = await asyncio.to_thread(self._stage_eval, host, job)
        stdout = await self._run(
            host,
            script,
            timeout_s=self.settings.job_timeout_s + JOB_ALLOWANCE_S,
            what=f"eval {job.run_id}",
        )
        self._check_job_output(host, stdout)
        raw = await asyncio.to_thread(self._read, prefix + "result.json")
        return EvalJobResult.model_validate_json(raw)

    async def collect_profile(
        self, host: Host, run_id: str, trace_dir: str, max_bytes: int
    ) -> bytes:
        """The trace files a profile window left in `trace_dir`, as one .tar.gz: a root
        script archives them, uploads the archive to the run's S3 prefix through a
        presigned URL and deletes them (loom_bench.profile.capture)."""
        if not _TRACE_DIR_RE.match(trace_dir) or ".." in trace_dir:
            raise ValueError(f"trace_dir must be an absolute plain path, got {trace_dir!r}")
        key = self.job_prefix(host, run_id) + "trace.tar.gz"
        script = render_script(
            "collect_profile",
            template_dir=TEMPLATE_DIR,
            TRACE_DIR=trace_dir,
            MAX_BYTES=int(max_bytes),
            UPLOAD_URL=self._presign("put_object", key),
        )
        stdout = await self._run(
            host, script, timeout_s=PROFILE_COLLECT_TIMEOUT_S, what=f"collect profile {run_id}"
        )
        if "loom-profile-done" not in stdout:
            raise RuntimeError(f"{host.host_id}: trace collection for {run_id} did not finish")
        return await asyncio.to_thread(self._read, key)

    # -- teardown -------------------------------------------------------------------

    async def teardown(self, host: Host) -> None:
        """Terminate (never stop) the pod; a pod that is already gone is fine. What the
        terminate got back is recorded (`pod_terminated`)."""
        await asyncio.to_thread(self._terminate, host.host_id, "teardown")
        self.weights.forget(host.host_id)
        self._ssh_addr.pop(host.host_id, None)
        self._runtime_gap.discard(host.host_id)

    async def reap(self, now: datetime) -> list[str]:
        return await asyncio.to_thread(
            runpod_reaper.reap, self.api, now, prefix=self.settings.name_prefix
        )
