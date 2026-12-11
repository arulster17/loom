"""The pool manager (docs/phase1-m2-spec.md §3, §5, §7): one process that creates,
bootstraps, health-checks, drains and terminates serving pods and writes
`loom:pool:<model>` as the gateway reads it.

Use:

    manager = PoolManager(config, deployments=..., provider=..., pod_exec=..., redis=...,
                          database_url=..., leases=..., pki=..., ssh=..., bundle=...)
    await manager.start()          # single-writer lock, then adoption (§5 table)
    await manager.reconcile_once() # one tick; `run()` calls it every reconcile_every_s
    await manager.wait_idle()      # tests: until the creates/bootstraps it started end
    await manager.stop()           # cancels its tasks, releases the lock; pods keep running

**Time.** Every timing rule reads `clock()` (epoch seconds) and every wait goes through
`sleep`, so tests drive the manager with a fake clock: advance it, call
`reconcile_once()`, then `wait_idle()`. A periodic check is due when `clock() - last >=
period`. A tick runs, in order: the admin commands; the pod listing
(`pod_state_every_s`); for each ready pod the proxy health and engine progress checks
(`proxy_health_every_s`), lease renewal (`lease_renew_every_s`) and certificate renewal;
each draining pod's drain step; retries of failed pods' terminations; the usage stream;
per model demand, creates and idle drains; spend alerts; the pool hashes. A create (and
the bootstrap after it) runs as a task the tick does not wait for, so bootstraps run in
parallel across models. A drain is advanced by the ticks (it needs no task): the pod
leaves the pool hash at once, and is terminated on the first tick at least
`2 x POOL_CACHE_TTL_S` later that sees `vllm:num_requests_running` = 0 (a failed
`/metrics` read is "try again next tick"), or `drain_max_s` after the drain started.

**Failures** (§11 "Failure and restart rules"). A pod is lost only after two consecutive
listings requested after its id was known leave it out, or a GET confirms it gone (or a
listing shows it ERROR/EXITED/TERMINATED); a lost pod is terminated before its row is
marked. A terminate RunPod refuses leaves the row `failed`, counted against
`max_replicas` and spend, and is retried every tick. A row whose pod id is unknown (an
ambiguous create, a create task that crashed or was stopped mid-way) stays `failed` and
counted until a later listing shows no pod with its name, or the pod found by name is
terminated. Any unexpected exception in a create task fails the row; a
`creating`/`bootstrapping` row with no live task is failed by the next tick.

**Demand** (§5 step 1): a live wake key `loom:pool:<model>:wake`, or a ready model with a
request within `idle_stop_s` (0: never idle): one in flight on a pod's `/metrics`, or a
settled one, seen as a change in `loom:pool:<model>:last_request` (the gateway stamps it in
`settle.lua`; the usage stream cannot carry this, billing trims each event as soon as it
stores it). Idle time runs from the last demand a tick observed. Desired replicas:
`max(min_replicas, 1 if demand else 0)`, capped at `max_replicas`.

**Holds.** `crash_loop` (more than `max_replacements_per_hour` pods failed or lost in the
last hour), `spend_cap` and `price_too_high` keep a model `unavailable` and ignore its
wakes until an admin `reset`; `not_configured` (a servable model missing from
serving.yaml) is permanent. After a restart `crash_loop` and `price_too_high` are
recomputed from the last hour's rows, counting only failures after the model's last
`reset` (kept in Redis, `loom:poolmgr:reset:<model>`), by the same rule as live; the spend
guard trips again by itself. Adopted pods count as demand at adoption, and adoption takes
every pod out of the pool hashes before re-keying them. Each pod to adopt is read by id
first (RunPod's v2 listings carry no ports); a failed read fails `start()` before any pod is
touched.

**The restart gap.** A stopped manager writes nothing: the hash keeps its last state, so
while no manager runs the gateway keeps routing to the running pods on their old tokens.
The new manager's first publish takes the replicas out; until a model's first pod is
adopted (re-keyed, lease renewed, health-checked, probed; then its model is published at
once) the model says `warming` with reason `adopting` and `ADOPTING_RETRY_AFTER_S`, before
any hold: the gateway's 503s tell clients 15 s, not the cold-start estimate. Every pod to
adopt is marked before any other row is acted on, so a failed or terminated row of the same
model never publishes `cold` while its `ready` pod waits. One adoption has
`ADOPTION_DEADLINE_S` (120 s) in all; a pod whose adoption fails or runs past it is failed,
and with no other pod adopting its model is `cold` (the cold-start estimate, which is then
true) or whatever else applies. Each adoption's time is logged (`adopted pod <id> (<model>)
in <s> s`) and observed in `loom_poolmgr_adoption_seconds{model,result}`.

**Refused pods** (docs/runpod-v2-migration-spec.md D5, D9, D10). A pod RunPod made but the
provider refuses (`PodInfo.refusal`) gets its id and cost on the row first, so its spend
counts; then no price (`price_unknown`) holds the model `price_too_high`, and a GPU, cloud
or datacenter mismatch fails the pod (counted toward `crash_loop`). A row's rate is
`max(RunPod's cost, the listed price) + disk`, and a pod of 2 or more GPUs whose cost x GPUs
is under 1.5 x the listed per-pod price is refused `price_too_high` (the cost reads per GPU).
An ambiguous create (no answer, a 5xx, or a 2xx Loom cannot use) whose pod is found by name
and terminated gets that pod's id and a cost floor (listed + disk) on the row, whether the
create's own cleanup found it, a later listing did (`_settle_by_name`), or a restarted
manager's listing did (`_adopt_all`, a live row with no pod id: such a failed row, or one
that was `creating` when the manager stopped). Still not costed: a pod a restarted
manager's listing shows by name as already gone (its billed life is not known). A 2xx Loom
cannot use repeats on every attempt, so it fails as `create_unusable` (counted toward
`crash_loop`), while a timeout or 5xx stays `create_failed` (backoff only).

**No capacity.** A create refused for capacity (or failing without making a pod) is
retried while demand lasts, `capacity.backoff_s[n]` after the n-th consecutive refusal
(the last step repeats); the pool says `unavailable` / `no_capacity` with that step as
`retry_after_s` while nothing is in flight.

**Publishing the pool hash.** Every change to a model's pods, holds or capacity is followed
by a publish of its hash, and the publishes for one model are serialized: each computes the
state once it holds the model's lock and writes it before letting the next one in. So a
state computed earlier (a tick's `warming` while a create was in flight) can never land
after a later one (that create's `no_capacity`, or a pod's `ready`); after the last write
the hash is the in-memory state. A write that fails or takes longer than
`PUBLISH_TIMEOUT_S` is logged and left to the next publish (the next tick at the latest).

**Admin commands** (`loom-poolmgr drain|stop|reset`, another process) are pushed as JSON
onto the Redis list `admin_queue` (default `ADMIN_QUEUE`; `{"op": "drain", "pod_id":
...}`, `{"op": "stop", "model": ...}`, `{"op": "reset", "model": ...}`, and the dev-only
`{"op": "local_capacity", "capacity": "on"|"off"}`, which only `provider: local` obeys:
`off` makes every create fail for capacity, the acceptance's switch), and (M3) `{"op":
"rekey"}` / `{"op": "rekey", "model": ...}`: re-issue every ready pod's server
certificate now, the path the renewal near expiry takes; each tick pops them all first.
`warm` is `request_wake`, as the gateway's.

**Gateway client certificate** (M3, docs/phase1-m3-spec.md §7). With `gateway_cert_dir`
the manager issues the gateway's client certificate (7 days) into it: at start unless the
file holds a current one (loads, from this CA, 6 days or more left), then every 24 h on
the injected clock (a failed write is retried on the next tick).

**Single writer.** `start()` takes `pg_try_advisory_lock(hashtext('loom-poolmgr'))` on a
connection it keeps for its lifetime and raises `ManagerLocked` if another manager holds
it. Adoption considers every `serving_pods` row not terminated, so tests sharing a
database clear the table first.

**Pod logs** (M4 decision D2, 2026-12-09). With `pod_log_archive` (the `runpod` provider;
the local backend archives its pods' logs itself), a pod the manager terminates while it
can still reach it (a drain, a failure, an admin stop; never a pod RunPod lost) first has
its engine log, proxy log and sampler files fetched over SSH into the archive
(`loom_poolmgr.podlogs`). The fetch runs as a task the tick does not wait for, at most
`POD_LOGS_TIMEOUT_S`; until it ends the pod's termination is "not yet" (the row stays
`draining` or `failed`, the next tick tries again), so a pod that does not answer costs
that much pod time at most, once. A fetch that fails is logged and the pod is terminated
anyway.

**Secrets.** Pod tokens live only in memory and in the pool hash; certificates and keys
only on SSH stdin. Nothing here logs a `Replica` or a token.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import math
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, TypeVar

import httpx
import psycopg
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis
from redis.exceptions import RedisError

from loom_bench.experiment import RUNPOD_GPU_TYPE_IDS
from loom_bench.prices import PriceBook
from loom_bench.providers.aws_ssm import stage_offsets
from loom_bench.providers.runpod_ssh import RemoteCommandError, SshExec, SshTarget
from loom_bench.records import Market
from loom_bench.registry import Registry
from loom_platform.db import libpq_url
from loom_platform.pool import (
    REASON_ADOPTING,
    WAKE_CHANNEL,
    PoolState,
    Replica,
    last_request_key,
    set_pool,
    wake_key,
)
from loom_platform.serving import ServingConfig
from loom_poolmgr import bootstrap, health, podlogs, spend, store
from loom_poolmgr.bootstrap import LOOPBACK_ALLOW, PodSecrets, ProxyBundle
from loom_poolmgr.leases import LeaseRecord, LeaseRecords, renew_on_pod
from loom_poolmgr.local import LocalServing
from loom_poolmgr.metrics import PoolmgrMetrics
from loom_poolmgr.pki import (
    GATEWAY_CERT_FILE,
    GATEWAY_ROTATE_EVERY_S,
    Pki,
    gateway_cert_is_current,
    write_gateway_cert,
)
from loom_poolmgr.provider import (
    PRICE_UNKNOWN,
    CreateFailed,
    Deployment,
    Endpoints,
    NoCapacity,
    PodInfo,
    ProviderError,
    ServingProvider,
    pod_name,
)
from loom_poolmgr.store import PodRow, TerminatedBy

LOCK_NAME = "loom-poolmgr"
ADMIN_QUEUE = "loom:poolmgr:admin"
# The gateway caches a pool hash for up to this long; a drain waits twice it after
# removing the pod from the hash (§5 "Idle stop and drain").
POOL_CACHE_TTL_S = 1.0
# RunPod's price region for bench/prices.yaml (Secure Cloud on demand).
RUNPOD_PRICE_REGION = "secure"
# Bootstrap: how often to look for the port mappings and sshd, and to poll serve_engine.
BOOT_POLL_S = 5.0
ENGINE_POLL_S = 5.0
# HTTP timeouts (real seconds) for the proxy calls.
HEALTH_TIMEOUT_S = 5.0
PROBE_TIMEOUT_S = 60.0
# Warming's Retry-After floor (§7).
WARMING_FLOOR_S = 15
# Retry-After while a restarted manager adopts a model's running pods (`warming`, reason
# `adopting`; docs/phase1-contracts.md §10). Adopting a pod is one SSH serve_bootstrap (the
# certificate, key, token and the ~1 MB proxy bundle; the proxy reloads), one SSH
# serve_lease, a proxy /health and a one-token probe, pods in parallel, each pod published
# as soon as its own adoption ends. Measured: the 8B's three C19 restarts on release
# 9cf1e8d (2026-12-05, a real RunPod pod) took 3.8, 3.4 and 3.1 s from the new manager's
# first log line to its `adopted pod` line (reads, re-key, lease, health and probe all in).
# 15 s (warming's floor) is about 4x that, so a client that waits it out finds the pod
# serving. It cannot count down (no tick runs while `start()` adopts): a slow adoption tells
# each new client 15 s again, for at most ADOPTION_DEADLINE_S.
ADOPTING_RETRY_AFTER_S = 15
# One pod's adoption in all (real seconds), so the short Retry-After above has a real upper
# bound: its calls alone could take 600 + 60 + 5 + 60 s (BOOTSTRAP_CALL_TIMEOUT_S,
# LEASE_CALL_TIMEOUT_S, HEALTH_TIMEOUT_S, PROBE_TIMEOUT_S). 120 s is about 30x the measured
# 3-4 s, more than any one of the lease and probe timeouts, and half of the 240 s ceiling M4
# C19 allows a Retry-After. A pod not adopted by then is failed like any failed adoption
# (then replaced: a real cold start, and the pool says `cold` with the estimate).
ADOPTION_DEADLINE_S = 120.0
# The pod-log fetch before a termination (real seconds; the module docstring, "Pod logs"):
# a few MB gzip'd over SSH takes seconds; a pod that does not answer costs this at most.
POD_LOGS_TIMEOUT_S = 60.0
# One pool-hash write (real seconds): a hung Redis must not hold the model's publish lock,
# which every create and bootstrap task of the model waits on.
PUBLISH_TIMEOUT_S = 10.0
CRASH_WINDOW_S = 3600.0
# serving_pods.failure values that are not a pod failing (they never count toward the
# crash loop).
NOT_REPLACEMENTS = (
    "no_capacity",
    "price_too_high",
    "create_failed",
    "spend_cap",
    "manager restarted",
    "stopped",
)
# Where `reset` records its time, so it survives a restart (spec §11).
RESET_KEY = "loom:poolmgr:reset:{model}"
RESET_TTL_S = 2 * int(CRASH_WINDOW_S)

log = logging.getLogger(__name__)

T = TypeVar("T")


class ManagerLocked(RuntimeError):
    """Another manager holds the single-writer lock."""


class PodLost(RuntimeError):
    """RunPod no longer lists the pod, or lists it in a gone status (ERROR, EXITED,
    TERMINATED: `provider.GONE_STATUSES`)."""


class CaExpiring(RuntimeError):
    """The pod CA expires within `server_cert_renew_before_s`: every certificate issued
    from it would be due for renewal at once (spec §11)."""


class BootstrapTimeout(RuntimeError):
    """No first token within `bootstrap_timeout_s` of the create."""


@dataclass(frozen=True)
class SshIdentity:
    """The long-lived SSH key serving pods authorize (`LOOM_POOLMGR_SSH_KEY`)."""

    key_path: Path
    public_key: str  # the authorized_keys line given to pods as LOOM_SSH_PUBKEY
    known_hosts_dir: Path  # one known_hosts file per pod id

    @classmethod
    def load(cls, key_path: Path, known_hosts_dir: Path) -> SshIdentity:
        """`key_path` and its `<key_path>.pub`."""
        public = key_path.with_name(key_path.name + ".pub").read_text().strip()
        return cls(key_path, public, known_hosts_dir)

    @classmethod
    def generate(cls, directory: Path) -> SshIdentity:
        """A fresh ed25519 key in `directory` (dev and the local backend)."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        directory.mkdir(parents=True, exist_ok=True)
        key = ed25519.Ed25519PrivateKey.generate()
        key_path = directory / "id_ed25519"
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            )
        )
        key_path.chmod(0o600)
        public = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        line = public.decode() + " loom-poolmgr"
        key_path.with_name("id_ed25519.pub").write_text(line + "\n")
        known = directory / "known_hosts"
        known.mkdir(exist_ok=True)
        return cls(key_path, line, known)

    def known_hosts(self, pod_id: str) -> Path:
        return self.known_hosts_dir / f"{pod_id}.known_hosts"


def build_deployments(
    config: ServingConfig, registry: Registry, prices: PriceBook
) -> dict[str, Deployment]:
    """One `Deployment` per model in `config.models` (`config.check_registry` passed)."""
    out: dict[str, Deployment] = {}
    # The local backend's pods cost nothing: no listed price (no price check) and no disk
    # price, so nothing accrues to the month's spend (spec §11).
    local = config.provider == "local"
    for model_id, served in config.models.items():
        spec = registry.get(model_id)
        instance_type = spec.hardware.instance_types.runpod
        listed = (
            None
            if instance_type is None or local
            else prices.instance_price(
                "runpod",
                RUNPOD_PRICE_REGION,
                instance_type,
                Market.ON_DEMAND,
                allow_unverified=True,
            ).per_hour
        )
        disk_gb = config.placement.container_disk_gb[model_id]
        try:
            disk = (
                0
                if local
                else math.ceil(
                    prices.storage_per_hour(
                        "runpod", RUNPOD_PRICE_REGION, disk_gb, allow_unverified=True
                    )
                )
            )
        except KeyError:
            disk = 0
        out[model_id] = Deployment(
            model_id=model_id,
            served=served,
            spec=spec,
            gpu_type_id=RUNPOD_GPU_TYPE_IDS[spec.hardware.gpu],
            gpu_count=spec.hardware.gpus_per_replica,
            container_disk_gb=disk_gb,
            listed_price_per_hr_micros=None if listed is None else math.ceil(listed),
            disk_per_hr_micros=disk,
        )
    return out


async def push_admin(redis: Redis, command: Mapping[str, str], *, queue: str = ADMIN_QUEUE) -> None:
    """Queue an admin command for the running manager (see the module docstring)."""
    op = command.get("op")
    if op not in ("drain", "stop", "reset", "local_capacity", "rekey"):
        raise ValueError(f"unknown admin command {command!r}")
    if op == "local_capacity" and command.get("capacity") not in ("on", "off"):
        raise ValueError(f"local_capacity takes capacity on|off: {command!r}")
    await redis.rpush(queue, json.dumps(dict(command)))


def _dt(epoch: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(epoch, dt.UTC)


def _describe(e: BaseException) -> str:
    text = str(e).strip()
    out = f"{type(e).__name__}: {text}" if text else type(e).__name__
    return out[:500]


@dataclass(eq=False)
class _Pod:
    """A live `serving_pods` row and what the manager knows about the pod in memory."""

    row: PodRow
    task: asyncio.Task[None] | None = None  # the create/bootstrap, while it runs
    # SSH maintenance (adoption's re-key, lease renewal, certificate renewal): at most one
    # in flight per pod, never awaited by a tick (spec §11).
    maint_task: asyncio.Task[None] | None = None
    endpoints: Endpoints | None = None
    token: str | None = field(default=None, repr=False)  # never logged or stored
    routable: bool = False  # in the pool hash
    health_failures: int = 0
    out_since: float | None = None  # out of routing for failed health checks since
    last_health: float = -math.inf
    last_tokens: float | None = None
    last_progress: float = 0.0
    last_lease: float = -math.inf  # last renewal written on the pod and in its record
    lease_until: float | None = None
    cert_not_after: float | None = None
    lost: bool = False  # confirmed gone while its bootstrap runs
    drain_by: TerminatedBy = "manager"
    # The pod id as soon as the create answers (the row may not have it yet).
    known_id: str | None = None
    # Lost-pod rule (spec §11): only listings requested after `watch_seq` count, and a
    # pod is lost after two consecutive misses or a GET that confirms it gone.
    watch_seq: int = 0
    misses: int = 0
    # No pod id, and a pod may exist under the row's name (ambiguous create, a create
    # cancelled or crashed mid-way): the row stays `failed` and counted until a later
    # listing shows no pod with that name, or the one found is terminated.
    pending_name: bool = False
    # Known that no pod was ever made (no capacity, a clear refusal).
    no_pod: bool = False
    terminate_by: TerminatedBy = "manager"
    counted: bool = False  # its failure was counted toward the crash loop
    # The clock when the row was created and when its drain started, as floats: a
    # timestamptz round trip may move an instant by a microsecond, and every timing rule
    # compares at `>=`.
    created: float = field(default=math.nan)
    drain_started: float | None = None
    # A `ready` row a restarted manager is adopting (from before the pool hashes drop the
    # old replicas until its re-key, lease, health check and probe end either way).
    adopting: bool = False
    # The fetch of its logs before its termination (`pod_log_archive`), once started.
    logs_task: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        if math.isnan(self.created):
            self.created = self.row.created_at.timestamp()
        if self.drain_started is None and self.row.drain_started_at is not None:
            self.drain_started = self.row.drain_started_at.timestamp()

    @property
    def model(self) -> str:
        return self.row.model_id

    @property
    def state(self) -> str:
        return self.row.state

    @property
    def pod_id(self) -> str | None:
        return self.row.pod_id or self.known_id

    @property
    def busy(self) -> bool:
        """Its create/bootstrap task owns it."""
        return self.task is not None and not self.task.done()

    def replica(self) -> Replica | None:
        if self.endpoints is None or self.pod_id is None or self.token is None:
            return None
        return Replica(
            id=self.pod_id,
            url=f"https://{self.endpoints.ip}:{self.endpoints.proxy_port}",
            server_name=self.pod_id,
            token=self.token,
        )


@dataclass
class _Capacity:
    """Consecutive create attempts that made no pod (no capacity or an error)."""

    failures: int
    last_attempt: float
    no_capacity: bool


class _Budget:
    """Month-to-date spend for one tick, read once and grown by each create it allows."""

    def __init__(self, manager: PoolManager, now: float) -> None:
        self.manager = manager
        self.now = now
        self.micros: int | None = None

    async def get(self) -> int:
        if self.micros is None:
            self.micros = await self.manager._db_call(spend.month_to_date_micros, _dt(self.now))
        return self.micros


class PoolManager:
    def __init__(
        self,
        config: ServingConfig,
        *,
        deployments: Mapping[str, Deployment],
        provider: ServingProvider,
        pod_exec: SshExec,
        redis: Redis,
        database_url: str,
        leases: LeaseRecords,
        pki: Pki,
        ssh: SshIdentity,
        bundle: ProxyBundle,
        servable: tuple[str, ...] = (),
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        admin_queue: str = ADMIN_QUEUE,
        metrics: PoolmgrMetrics | None = None,
        extra_allow: tuple[str, ...] = (),
        gateway_cert_dir: Path | None = None,
        pod_log_archive: Path | None = None,
    ) -> None:
        """
        - `config`: the validated serving.yaml (`loom_platform.serving.load_serving`).
        - `deployments`: per configured model (`build_deployments`).
        - `provider`: where pods come from (`RunpodServing`, `LocalServing`).
        - `pod_exec`: how scripts reach a pod (`OpenSshExec`; the local backend's own;
          tests: `FakeServingExec`; the protocol is in `loom_poolmgr.bootstrap`).
        - `redis`: pool hashes, wake and last-request keys, the admin queue.
        - `database_url`: `serving_pods` and the lock; `start()` connects, `stop()` closes.
        - `leases`: lease records (`S3LeaseRecords`; tests: `MemoryLeaseRecords`).
        - `pki`: the CA for pod server certificates, the manager's client certificate and
          its trust bundle (each pod's `ca.crt`).
        - `ssh`: the key pods authorize.
        - `bundle`: the pinned proxy bundle serve_bootstrap installs.
        - `servable`: every servable model id in the registry; those missing from
          `config.models` are written `unavailable` / `not_configured`.
        - `http`: the client for pod proxies (default: one built on
          `pki.client_ssl_context()`, closed by `stop()`).
        - `clock`, `sleep`: injected time.
        - `admin_queue`: the Redis list admin commands arrive on (`push_admin(queue=)`).
        - `metrics`: Prometheus metrics (default: a registry of its own).
        - `extra_allow`: CIDRs added to every pod proxy's allowlist (dev only, the local
          backend's `LOOM_POOLMGR_ALLOW_CIDRS`).
        - `gateway_cert_dir`: where the gateway's client certificate is written
          (`LOOM_POOLMGR_GATEWAY_CERT_DIR`; None: not issued).
        - `pod_log_archive`: where a reachable pod's logs go before its termination
          (`$LOOM_POOLMGR_STATE_DIR/pod-logs` for `runpod`; None: not fetched).
        """
        self.config = config
        self.deployments = dict(deployments)
        self.provider = provider
        self.pod_exec = pod_exec
        self.redis = redis
        self.database_url = database_url
        self.leases = leases
        self.pki = pki
        self.ssh = ssh
        self.bundle = bundle
        self.servable = servable
        self.http = http
        self.clock = clock
        self.sleep = sleep
        self.admin_queue = admin_queue
        self.metrics = metrics or PoolmgrMetrics()
        self.extra_allow = tuple(extra_allow)
        self.gateway_cert_dir = gateway_cert_dir
        self.pod_log_archive = pod_log_archive
        self._gateway_cert_next = math.inf
        self._own_http = http is None
        self._pods: dict[uuid.UUID, _Pod] = {}
        self._holds: dict[str, str] = {}
        # One per model: pool-hash writes for a model are serialized (see `_publish`).
        self._publish_locks: dict[str, asyncio.Lock] = {}
        self._failures: dict[str, list[float]] = {}
        self._capacity: dict[str, _Capacity] = {}
        self._last_demand: dict[str, float] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_listing = -math.inf
        self._listing_seq = 0
        self._reset_at: dict[str, float] = {}
        # Per model, the `last_request` stamp last seen (None: no key).
        self._last_request: dict[str, Any] = {}
        # False on a tick whose stamp read failed: demand is unknown, so nothing idles.
        self._requests_known = True
        self._db: AsyncConnectionPool | None = None
        self._lock_conn: psycopg.AsyncConnection[Any] | None = None
        self._in_tick = False
        self._stopped = False
        self._ca_warned = False

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Take the single-writer lock (raise `ManagerLocked` if held), connect, then
        adopt (§5 "Restart and adoption"): re-key and probe each `loom-serve-*` pod with
        a live row (failure: `failed`, terminate), terminate orphans (`terminated_by =
        manager`), mark rows whose pod is gone `terminated` (`terminated_by = runpod`),
        and rewrite every pool hash from scratch. Returns once adoption has finished."""
        left = self._ca_left(self.clock())
        if left <= self.config.lifecycle.server_cert_renew_before_s:
            raise CaExpiring(
                f"the pod CA expires in {left / 86400:.1f} days, within server_cert_renew_before_s"
                f" ({self.config.lifecycle.server_cert_renew_before_s} s): issue a new CA"
            )
        conn = await psycopg.AsyncConnection.connect(libpq_url(self.database_url), autocommit=True)
        try:
            cur = await conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (LOCK_NAME,))
            got = await cur.fetchone()
        except BaseException:
            await conn.close()
            raise
        if got is None or not got[0]:
            await conn.close()
            raise ManagerLocked("another loom-poolmgr holds the single-writer lock")
        self._lock_conn = conn
        self._stopped = False
        try:
            self._db = AsyncConnectionPool(
                libpq_url(self.database_url),
                min_size=1,
                max_size=4,
                kwargs={"autocommit": True},
                open=False,
            )
            await self._db.open(wait=True)
            if self.http is None:
                self.http = httpx.AsyncClient(
                    verify=self.pki.client_ssl_context(), timeout=HEALTH_TIMEOUT_S, trust_env=False
                )
            # Requests settled before this start are not demand (adoption counts its own).
            self._last_request = await self._read_last_requests()
            self.metrics.spend_cap.set(spend.usd_micros(self.config.spend.monthly_cap_usd))
            self.metrics.ca_expiry.set(left)
            self.metrics.init_models(self._published_models())
            await self._adopt_all()
            self._gateway_cert(self.clock(), at_start=True)
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Cancel the manager's tasks and release the lock (close its connections).
        Pods keep running: a restarted manager adopts them. Idempotent."""
        if self._stopped:
            return
        self._stopped = True
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        if self._own_http and self.http is not None:
            with contextlib.suppress(Exception):
                await self.http.aclose()
            self.http = None
        if self._db is not None:
            with contextlib.suppress(Exception):
                await self._db.close()
            self._db = None
        if self._lock_conn is not None:
            with contextlib.suppress(Exception):
                await self._lock_conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))", (LOCK_NAME,)
                )
            with contextlib.suppress(Exception):
                await self._lock_conn.close()
            self._lock_conn = None

    async def wait_idle(self) -> None:
        """Wait until every task this manager started (creates and bootstraps) has
        finished. For tests; `run()` never calls it."""
        while True:
            pending = [t for t in self._tasks if not t.done()]
            if not pending:
                return
            await asyncio.wait(pending)

    async def run(self, stop: asyncio.Event) -> None:
        """`reconcile_once()` every `reconcile_every_s` until `stop` is set (a wake
        published on `loom:pool:wake` starts a tick early). Call `start()` first and
        `stop()` after."""
        woken = asyncio.Event()
        listener = asyncio.ensure_future(self._wake_listener(woken))
        try:
            while not stop.is_set():
                await self._check_lock()
                started = self.clock()
                woken.clear()
                try:
                    await self.reconcile_once()
                except Exception:
                    log.exception("reconcile tick failed")
                delay = max(0.0, started + self.config.lifecycle.reconcile_every_s - self.clock())
                waits = [
                    asyncio.ensure_future(self.sleep(delay)),
                    asyncio.ensure_future(stop.wait()),
                    asyncio.ensure_future(woken.wait()),
                ]
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waits:
                        w.cancel()
        finally:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await listener

    async def _check_lock(self) -> None:
        """The single-writer lock lives as long as its connection: once that is gone,
        another manager may hold it, so this one must stop."""
        conn = self._lock_conn
        try:
            if conn is None or conn.closed:
                raise psycopg.OperationalError("the lock connection is closed")
            await conn.execute("SELECT 1")
        except psycopg.Error as e:
            raise ManagerLocked(f"lost the single-writer lock ({e}); stopping") from None

    async def _wake_listener(self, woken: asyncio.Event) -> None:
        try:
            pubsub = self.redis.pubsub()
            await pubsub.subscribe(WAKE_CHANNEL)
            try:
                async for msg in pubsub.listen():
                    if msg.get("type") == "message" and _str(msg.get("data") or "") in (
                        self.config.models
                    ):
                        woken.set()
            finally:
                await pubsub.aclose()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("wake listener stopped (%s); ticking on the schedule only", e)

    # ------------------------------------------------------------------ the tick

    async def reconcile_once(self) -> None:
        """One tick (see the module docstring). Raises only on a bug; provider, SSH and
        pod failures are handled and logged."""
        if self._in_tick:
            raise RuntimeError("reconcile_once() is not re-entrant")
        if self._db is None:
            raise RuntimeError("start() the manager first")
        self._in_tick = True
        t0 = time.perf_counter()
        try:
            now = self.clock()
            self.metrics.ca_expiry.set(self._ca_left(now))
            await self._admin_commands(now)
            if now >= self._gateway_cert_next:
                try:
                    self._gateway_cert(now, at_start=False)
                except Exception as e:
                    log.error("issuing the gateway's client certificate failed: %s", _describe(e))
            if now - self._last_listing >= self.config.health.pod_state_every_s:
                self._listing_seq += 1
                seq = self._listing_seq
                try:
                    listing = await self.provider.list()
                except ProviderError as e:
                    log.warning("pod listing failed: %s", e)
                else:
                    self._last_listing = now
                    await self._observe(listing, seq, now)
            await self._check_pods(now)
            await self._observe_requests(now)
            budget = _Budget(self, now)
            for model in self.config.models:
                await self._reconcile_model(model, now, budget)
            await self._spend_alerts(now, budget)
            await self._publish_all(now)
        finally:
            self._in_tick = False
            self.metrics.reconcile.observe(time.perf_counter() - t0)

    async def _admin_commands(self, now: float) -> None:
        while True:
            raw: Any = await self.redis.lpop(self.admin_queue)
            if raw is None:
                return
            try:
                cmd = json.loads(raw)
                op = cmd["op"]
            except (ValueError, KeyError, TypeError):
                log.error("ignoring a malformed admin command")
                continue
            if op == "reset":
                model = str(cmd.get("model"))
                hold = self._holds.pop(model, None)
                self._failures.pop(model, None)
                self._reset_at[model] = now
                try:
                    await self.redis.set(RESET_KEY.format(model=model), repr(now), ex=RESET_TTL_S)
                except Exception as e:
                    log.error("recording the reset of %s failed: %s", model, _describe(e))
                log.warning("admin reset of %s (hold was %s)", model, hold)
            elif op == "stop":
                model = str(cmd.get("model"))
                log.warning("admin stop of %s: draining its pods", model)
                await self.redis.delete(wake_key(model))
                self._last_demand.pop(model, None)
                for pod in self._model_pods(model):
                    await self._admin_remove(pod, now)
                await self._publish(model, now)
            elif op == "drain":
                pod_id = str(cmd.get("pod_id"))
                found = [p for p in self._pods.values() if p.pod_id == pod_id]
                if not found:
                    log.warning("admin drain of %s: no such live pod", pod_id)
                for pod in found:
                    log.warning("admin drain of pod %s (%s)", pod_id, pod.model)
                    await self._admin_remove(pod, now)
                    await self._publish(pod.model, now)
            elif op == "rekey":
                model_arg = cmd.get("model")
                targets = [
                    p
                    for p in self._pods.values()
                    if p.state == "ready" and (model_arg is None or p.model == str(model_arg))
                ]
                log.warning(
                    "admin rekey of %s: %d ready pod(s)", model_arg or "every model", len(targets)
                )
                for pod in targets:
                    prev = pod.maint_task
                    pod.maint_task = self._spawn(
                        self._rekey_now(pod, prev), f"admin rekey of {pod.pod_id}"
                    )
            elif op == "local_capacity":
                capacity = cmd.get("capacity")
                if self.config.provider != "local" or not isinstance(self.provider, LocalServing):
                    log.error("ignoring local_capacity: provider %s", self.config.provider)
                elif capacity not in ("on", "off"):
                    log.error("ignoring local_capacity %r", capacity)
                else:
                    self.provider.no_capacity = capacity == "off"
                    log.warning("local backend: capacity %s (admin, dev)", capacity)
            else:
                log.error("ignoring unknown admin command %r", op)

    async def _admin_remove(self, pod: _Pod, now: float) -> None:
        if pod.state == "ready":
            await self._start_drain(pod, now, by="admin")
        elif pod.state in ("creating", "bootstrapping"):
            if pod.task is not None and not pod.task.done():
                pod.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pod.task
            # Without a pod id the create may still finish on RunPod's side: the row stays
            # counted until a later listing settles it by name.
            await self._terminate(pod, by="admin", failure="stopped by admin")

    async def _observe(self, listing: list[PodInfo], seq: int, now: float) -> None:
        """The pod-state rule (§5 "Health rules", first row; §11 "Failure and restart
        rules"), rows waiting on a name, and orphans. Only a listing requested after a
        pod's id was known (`seq > watch_seq`) says anything about it."""
        by_id = {p.pod_id: p for p in listing}
        by_name = {p.name: p for p in listing}
        for pod in list(self._pods.values()):
            if pod.state == "terminated" or seq <= pod.watch_seq:
                continue
            if pod.pod_id is None:
                if pod.pending_name and not pod.busy:
                    await self._settle_by_name(pod, by_name.get(pod.row.pod_name), now)
                continue
            if pod.state == "failed":
                continue  # its termination is retried each tick
            info = by_id.get(pod.pod_id)
            if info is not None and not info.gone:
                pod.misses = 0
                continue
            if info is None:
                pod.misses += 1
                if pod.misses < 2:
                    try:
                        info = await self.provider.get(pod.pod_id)
                    except ProviderError as e:
                        log.warning("GET of pod %s failed: %s", pod.pod_id, e)
                        continue
                    if info is not None and not info.gone:
                        continue  # the listing lags: the pod is there
            if pod.busy:
                pod.lost = True  # its bootstrap notices on its next check
                continue
            await self._lost(pod, info, now)
        tracked_ids = {p.pod_id for p in self._pods.values()}
        tracked_names = {p.row.pod_name for p in self._pods.values()}
        for info in listing:
            if not info.managed or info.pod_id in tracked_ids or info.name in tracked_names:
                continue
            row = await self._db_call(store.by_pod_id, info.pod_id)
            if row is None:
                await self._terminate_orphan(info)
            elif not row.live:
                # Its row says terminated but RunPod still lists it: terminate again.
                log.info("pod %s is still listed after its termination: terminating", info.pod_id)
                with contextlib.suppress(ProviderError):
                    await self.provider.terminate(info.pod_id)

    async def _lost(self, pod: _Pod, info: PodInfo | None, now: float) -> None:
        """A pod RunPod lost (gone, EXITED, TERMINATED): out of routing, terminated
        (idempotent; an EXITED pod still bills for its disk), then its row is marked. A
        failed terminate leaves the row `failed` and counted, retried each tick."""
        state = "gone" if info is None else info.status
        log.warning("pod %s (%s) is %s: out of routing", pod.pod_id, pod.model, state)
        pod.routable = False
        failure = "pod_lost" if pod.state == "ready" else None
        if failure is not None:
            self._count_failure(pod, failure, now)
        await self._publish(pod.model, now)
        await self._terminate(pod, by="runpod", failure=failure)
        await self._publish(pod.model, now)

    async def _settle_by_name(self, pod: _Pod, info: PodInfo | None, now: float) -> None:
        """A row without a pod id, against a listing requested after it went `failed`:
        no pod by its name means none exists; one found is terminated. The one found was
        billed since its create: like the pod an ambiguous create's own cleanup finds, its
        row gets its id and the same cost floor (listed + disk) before the terminate, so
        its spend counts."""
        if info is None:
            log.info("no pod named %s exists: its row is closed", pod.row.pod_name)
            pod.no_pod = True
        else:
            log.warning("terminating pod %s, found by the name %s", info.pod_id, pod.row.pod_name)
            pod.known_id = info.pod_id
            floor = self._cost_floor(pod.model)
            if floor:
                await self._update(pod, pod_id=info.pod_id, **floor)
        pod.pending_name = False
        await self._terminate(pod, by=pod.terminate_by)
        await self._publish(pod.model, now)

    def _cost_floor(self, model: str) -> dict[str, Any]:
        """The row fields of a pod found only by its name (its create's answer never gave
        a price): GPU type and count, and the cost floor listed + disk. Empty for a model
        no longer configured (its row stays uncosted, as before)."""
        dep = self.deployments.get(model)
        if dep is None:
            return {}
        floor = (dep.listed_price_per_hr_micros or 0) + dep.disk_per_hr_micros
        return {
            "cost_per_hr_micros": floor or None,
            "gpu_type_id": dep.gpu_type_id,
            "gpu_count": dep.gpu_count,
        }

    async def _terminate_orphan(self, info: PodInfo) -> None:
        log.error(
            "orphan serving pod %s (%s) has no live serving_pods row: terminating it",
            info.pod_id,
            info.name,
        )
        try:
            await self.provider.terminate(info.pod_id)
        except ProviderError as e:
            log.error("terminating orphan %s failed: %s", info.pod_id, e)
            return
        self.metrics.orphans.inc()

    async def _check_pods(self, now: float) -> None:
        """Health, progress, leases and certificates of ready pods; drains; failed pods'
        terminations. Pods are checked concurrently."""
        jobs: list[Coroutine[Any, Any, None]] = []
        for pod in list(self._pods.values()):
            if pod.busy:
                continue
            if pod.state in ("creating", "bootstrapping"):
                # Its task is gone (crashed, cancelled, or a failure it could not record).
                jobs.append(self._fail(pod, "internal: the create task ended unfinished", now=now))
            elif pod.state == "ready":
                jobs.append(self._check_ready(pod, now))
            elif pod.state == "draining":
                jobs.append(self._check_draining(pod, now))
            elif pod.state == "failed" and pod.pod_id is not None:
                jobs.append(self._retry_terminate(pod))
            elif pod.state == "failed" and not pod.pending_name:
                pod.pending_name = True  # settled by name on a later listing
                pod.watch_seq = self._listing_seq
        if jobs:
            results = await asyncio.gather(*jobs, return_exceptions=True)
            for r in results:
                if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError):
                    log.error("pod check failed: %s", _describe(r), exc_info=r)

    async def _check_ready(self, pod: _Pod, now: float) -> None:
        h = self.config.health
        replica = pod.replica()
        if replica is None:
            await self._fail(pod, "internal: ready pod without endpoints or token", now=now)
            return
        if now - pod.last_health >= h.proxy_health_every_s:
            pod.last_health = now
            assert self.http is not None
            ok = await health.proxy_health(self.http, replica, timeout_s=HEALTH_TIMEOUT_S)
            if ok:
                if not pod.routable:
                    log.warning(
                        "pod %s (%s) is healthy again: back in routing", pod.pod_id, pod.model
                    )
                pod.health_failures = 0
                pod.out_since = None
                pod.routable = True
            else:
                pod.health_failures += 1
                if pod.routable and pod.health_failures >= h.proxy_health_failures:
                    log.warning(
                        "pod %s (%s) failed %d health checks: out of routing",
                        pod.pod_id,
                        pod.model,
                        pod.health_failures,
                    )
                    pod.routable = False
                    pod.out_since = now
                    await self._publish(pod.model, now)
                if pod.out_since is not None and now - pod.out_since >= h.unhealthy_grace_s:
                    await self._fail(pod, "unhealthy", now=now)
                    return
            try:
                m = await health.engine_metrics(self.http, replica, timeout_s=HEALTH_TIMEOUT_S)
            except httpx.HTTPError:
                m = None
            if m is not None:
                if m.requests_running > 0:
                    self._last_demand[pod.model] = now
                stalled = (
                    m.requests_running > 0
                    and pod.last_tokens is not None
                    and m.generation_tokens_total == pod.last_tokens
                )
                if not stalled:
                    pod.last_tokens = m.generation_tokens_total
                    pod.last_progress = now
                elif now - pod.last_progress >= h.progress_stall_s:
                    await self._fail(pod, "progress_stall", now=now)
                    return
        self._start_maintenance(pod, now)

    def _ca_left(self, now: float) -> float:
        """Seconds until the pod CA expires."""
        return self.pki.ca.cert.not_valid_after_utc.timestamp() - now

    def _gateway_cert(self, now: float, *, at_start: bool) -> None:
        """Issue the gateway's client certificate into `gateway_cert_dir` (spec §7): at
        start unless the file already holds a current one, and on each 24 h rotation.
        The next rotation is 24 h from now; it is not moved by a failure."""
        directory = self.gateway_cert_dir
        if directory is None:
            return
        path = directory / GATEWAY_CERT_FILE
        if at_start and gateway_cert_is_current(path, self.pki.ca, now):
            log.info("the gateway's client certificate in %s is current", directory)
        else:
            issued = write_gateway_cert(directory, self.pki.ca, now=now)
            log.info(
                "issued the gateway's client certificate into %s (expires %s)",
                directory,
                issued.not_after.isoformat(),
            )
        self._gateway_cert_next = now + GATEWAY_ROTATE_EVERY_S

    def _cert_due(self, pod: _Pod, now: float) -> bool:
        """The pod's server certificate is due for renewal, and the CA can issue one that
        is not (otherwise: an error, once, and no re-key on every tick)."""
        lc = self.config.lifecycle
        expires = pod.cert_not_after
        if pod.state != "ready" or expires is None or expires - now > lc.server_cert_renew_before_s:
            return False
        if self._ca_left(now) <= lc.server_cert_renew_before_s:
            if not self._ca_warned:
                self._ca_warned = True
                log.error(
                    "the pod CA expires in %.0f s, within server_cert_renew_before_s: no "
                    "certificate renewals until the manager runs with a new CA",
                    self._ca_left(now),
                )
            return False
        return True

    def _start_maintenance(self, pod: _Pod, now: float) -> None:
        """Start the pod's SSH maintenance (lease, certificate) as its own task when due
        and none is in flight: a hung pod never stalls the tick."""
        if pod.maint_task is not None and not pod.maint_task.done():
            return
        lease_due = now - pod.last_lease >= self.config.lifecycle.lease_renew_every_s
        if not lease_due and not self._cert_due(pod, now):
            return
        pod.maint_task = self._spawn(self._maintain(pod, now), f"maintenance of {pod.pod_id}")

    async def _maintain(self, pod: _Pod, now: float) -> None:
        """Lease renewal and certificate renewal, when due."""
        lc = self.config.lifecycle
        if now - pod.last_lease >= lc.lease_renew_every_s:
            await self._renew_lease(pod, now)
            if pod.state not in ("ready", "draining"):
                return
        expires = pod.cert_not_after
        if expires is not None and self._cert_due(pod, now):
            try:
                await self._rekey(pod, new_token=False)
                log.info("renewed the server certificate of pod %s", pod.pod_id)
            except Exception as e:
                log.warning("certificate renewal of pod %s failed: %s", pod.pod_id, _describe(e))
                if expires <= now:
                    await self._fail(pod, "certificate_expired", now=now)

    async def _rekey_now(self, pod: _Pod, after: asyncio.Task[None] | None) -> None:
        """The admin `rekey`: a new server certificate delivered over SSH now, after the
        pod's maintenance task in flight (if any) has finished. The pod keeps its token
        and stays in routing; a failure is logged and the pod's own renewal rule goes on."""
        if after is not None and not after.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(after)
        if pod.state != "ready":
            return
        try:
            await self._rekey(pod, new_token=False)
            log.warning("admin rekey: new server certificate on pod %s (%s)", pod.pod_id, pod.model)
        except Exception as e:
            log.error("admin rekey of pod %s failed: %s", pod.pod_id, _describe(e))

    async def _check_draining(self, pod: _Pod, now: float) -> None:
        self._start_maintenance(pod, now)
        if pod.state != "draining":
            return
        elapsed = now - (pod.drain_started if pod.drain_started is not None else now)
        if elapsed < 2 * POOL_CACHE_TTL_S:
            return
        if elapsed < self.config.lifecycle.drain_max_s:
            replica = pod.replica()
            if replica is not None:
                assert self.http is not None
                try:
                    m = await health.engine_metrics(self.http, replica, timeout_s=HEALTH_TIMEOUT_S)
                except httpx.HTTPError as e:
                    # Unknown, not zero: try again next tick, until drain_max_s.
                    log.info("draining pod %s: /metrics failed (%s)", pod.pod_id, _describe(e))
                    return
                if m.requests_running > 0:
                    return
        log.info("pod %s (%s) drained after %.0f s: terminating", pod.pod_id, pod.model, elapsed)
        await self._terminate(pod, by=pod.drain_by, keep_state=True)
        await self._publish(pod.model, now)

    async def _retry_terminate(self, pod: _Pod) -> None:
        if await self._terminate(pod, by=pod.terminate_by):
            await self._publish(pod.model, self.clock())

    async def _read_last_requests(self) -> dict[str, Any]:
        models = list(self.config.models)
        if not models:
            return {}
        values: list[Any] = await self.redis.mget([last_request_key(m) for m in models])
        return dict(zip(models, values, strict=True))

    async def _observe_requests(self, now: float) -> None:
        """A model whose `last_request` stamp changed since the last tick settled a request
        in between: demand now. A failed read only delays this (the stamp stays), and
        that tick drains nothing for idleness."""
        try:
            stamps = await self._read_last_requests()
        except RedisError as e:
            log.warning("reading the last-request stamps failed: %s", _describe(e))
            self._requests_known = False
            return
        self._requests_known = True
        for model, stamp in stamps.items():
            if stamp is not None and stamp != self._last_request.get(model):
                self._last_demand[model] = now
            self._last_request[model] = stamp

    async def _reconcile_model(self, model: str, now: float, budget: _Budget) -> None:
        served = self.config.models[model]
        pods = self._model_pods(model)
        wake = bool(await self.redis.exists(wake_key(model)))
        if wake:
            self._last_demand[model] = now
        ready = sorted(
            (p for p in pods if p.state == "ready"),
            key=lambda p: (p.row.created_at, p.row.pod_name),
        )
        inflight = [p for p in pods if p.state in ("creating", "bootstrapping")]
        idle_for = now - self._last_demand.get(model, -math.inf)
        demand = wake or (
            bool(ready) and (served.idle_stop_s == 0 or idle_for < served.idle_stop_s)
        )
        desired = min(max(served.min_replicas, 1 if demand else 0), served.max_replicas)
        active = len(ready) + len(inflight)
        if desired > active:
            dep = self.deployments.get(model)
            if dep is None:
                return
            for _ in range(desired - active):
                if not await self._try_create(dep, now, budget):
                    break
        elif (
            not demand and served.idle_stop_s > 0 and len(ready) > desired and self._requests_known
        ):
            for pod in ready[desired:]:
                log.info("pod %s (%s) idle for %.0f s: draining", pod.pod_id, model, idle_for)
                await self._start_drain(pod, now, by="manager")

    async def _try_create(self, dep: Deployment, now: float, budget: _Budget) -> bool:
        model = dep.model_id
        served = dep.served
        if model in self._holds:
            return False
        cap = self._capacity.get(model)
        if cap is not None and now < cap.last_attempt + self._backoff(cap.failures):
            return False
        if len(self._model_pods(model)) >= served.max_replicas:
            return False
        lc = self.config.lifecycle
        listed = dep.listed_price_per_hr_micros or 0
        cap_micros = spend.usd_micros(self.config.spend.monthly_cap_usd)
        month = await budget.get()
        if not spend.guard_allows(month, listed, lc.lease_ttl_s, cap_micros):
            self._holds[model] = "spend_cap"
            self.metrics.creates.labels(model, "spend_cap").inc()
            log.error(
                "spend cap: refusing a %s pod (month to date $%.2f + $%.2f/h x %d s lease "
                "> cap $%.2f); `loom-poolmgr reset %s` once there is room",
                model,
                month / 1e6,
                listed / 1e6,
                lc.lease_ttl_s,
                cap_micros / 1e6,
                model,
            )
            return False
        row = await self._db_call(
            store.insert_creating,
            model_id=model,
            pod_name=pod_name(model, now),
            created_at=_dt(now),
            max_replicas=served.max_replicas,
        )
        if row is None:
            return False
        budget.micros = month + math.ceil(Fraction(listed * lc.lease_ttl_s, 3600))
        pod = _Pod(row, created=now)
        self._pods[row.id] = pod
        pod.task = self._spawn(self._create_and_bootstrap(pod, dep), f"create {row.pod_name}")
        log.info("creating %s for %s", row.pod_name, model)
        return True

    def _backoff(self, failures: int) -> float:
        steps = self.config.capacity.backoff_s
        return float(steps[min(max(failures, 1), len(steps)) - 1])

    async def _start_drain(self, pod: _Pod, now: float, *, by: TerminatedBy) -> None:
        pod.routable = False
        pod.drain_by = by
        pod.drain_started = now
        await self._update(pod, state="draining", drain_started_at=_dt(now))
        await self._publish(pod.model, now)

    async def _spend_alerts(self, now: float, budget: _Budget) -> None:
        cap_micros = spend.usd_micros(self.config.spend.monthly_cap_usd)
        month = await self._db_call(spend.month_to_date_micros, _dt(now))
        self.metrics.spend_month.set(month)
        crossed = spend.crossed_fractions(month, cap_micros, self.config.spend.alert_fractions)
        if not crossed:
            return
        for fraction in await self._db_call(spend.record_alerts, _dt(now), crossed):
            log.error(
                "serving spend alert: month to date $%.2f is %.0f%% of the $%.2f cap",
                month / 1e6,
                fraction * 100,
                cap_micros / 1e6,
            )

    # ------------------------------------------------------------------ pools

    def _model_pods(self, model: str) -> list[_Pod]:
        return [p for p in self._pods.values() if p.model == model]

    def _pool_state(self, model: str, now: float) -> PoolState:
        unavailable_s = self.config.capacity.unavailable_retry_after_s
        served = self.config.models.get(model)
        if served is None:
            return PoolState(model, "unavailable", unavailable_s, reason="not_configured")
        pods = self._model_pods(model)
        ready = sorted(
            (p for p in pods if p.state == "ready" and p.routable),
            key=lambda p: (p.row.created_at, p.row.pod_name),
        )
        replicas = tuple(r for r in (p.replica() for p in ready) if r is not None)
        if replicas:
            return PoolState(model, "ready", 0, replicas)
        if any(p.adopting for p in pods):
            # Running pods being re-keyed serve again within seconds, whatever a hold says
            # (a routable pod wins over a hold too): never the cold-start estimate.
            return PoolState(model, "warming", ADOPTING_RETRY_AFTER_S, reason=REASON_ADOPTING)
        hold = self._holds.get(model)
        if hold is not None:
            return PoolState(model, "unavailable", unavailable_s, reason=hold)
        inflight = [p for p in pods if p.state in ("creating", "bootstrapping")]
        cap = self._capacity.get(model)
        if cap is not None and cap.no_capacity and not inflight:
            return PoolState(
                model, "unavailable", int(self._backoff(cap.failures)), reason="no_capacity"
            )
        if inflight:
            oldest = min(p.created for p in inflight)
            left = math.ceil(served.cold_start_estimate_s - (now - oldest))
            return PoolState(model, "warming", max(WARMING_FLOOR_S, left))
        return PoolState(model, "cold", served.cold_start_estimate_s)

    async def _publish(self, model: str, now: float | None = None) -> None:
        """Write the model's pool hash. The state is computed only once this call holds
        the model's lock, and written before the lock is released: a tick's publish and a
        task's (a create failing for capacity, a pod becoming ready) each write the state
        as it is when they write, in turn, so the last write is the current state. Without
        the lock, a state computed before a change could be written after the change's
        own publish and stay until the next tick (CI run 44883606259: `warming` 60 after
        a 4th refused create)."""
        lock = self._publish_locks.get(model)
        if lock is None:
            lock = self._publish_locks[model] = asyncio.Lock()
        async with lock:
            at = self.clock() if now is None else max(now, self.clock())
            state = self._pool_state(model, at)
            self.metrics.set_pool_reason(model, state.reason)
            try:
                await asyncio.wait_for(set_pool(self.redis, state), PUBLISH_TIMEOUT_S)
            except Exception as e:
                log.error("writing the pool hash of %s failed: %s", model, _describe(e))

    def _published_models(self) -> list[str]:
        models = list(self.config.models)
        models += [m for m in self.servable if m not in self.config.models]
        return models

    async def _publish_all(self, now: float) -> None:
        counts: dict[str, dict[str, int]] = {m: {} for m in self.config.models}
        for pod in self._pods.values():
            by_state = counts.setdefault(pod.model, {})
            by_state[pod.state] = by_state.get(pod.state, 0) + 1
        self.metrics.set_pods(counts)
        for model in self._published_models():
            await self._publish(model, now)

    # ------------------------------------------------------------------ create and bootstrap

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task[None]) -> None:
            self._tasks.discard(t)
            exc = None if t.cancelled() else t.exception()
            if exc is not None:
                log.error("%s failed: %s", name, _describe(exc), exc_info=exc)

        task.add_done_callback(done)
        return task

    def _capacity_failure(self, model: str, at: float, *, no_capacity: bool) -> None:
        cap = self._capacity.get(model)
        failures = 1 if cap is None else cap.failures + 1
        self._capacity[model] = _Capacity(failures, at, no_capacity)

    async def _create_and_bootstrap(self, pod: _Pod, dep: Deployment) -> None:
        """The create task. Whatever goes wrong, the row ends `failed` and its pod is
        terminated (by name when its id is unknown); a failure it cannot even record is
        picked up by the next tick (a creating/bootstrapping row with no live task)."""
        try:
            await self._create_and_bootstrap_inner(pod, dep)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error(
                "create task of %s failed unexpectedly: %s",
                pod.row.pod_name,
                _describe(e),
                exc_info=e,
            )
            try:
                await self._fail(pod, f"internal: {_describe(e)}", now=self.clock())
            except Exception as again:
                log.error(
                    "failing %s failed too (the next tick retries): %s",
                    pod.row.pod_name,
                    _describe(again),
                )
            await self._publish(dep.model_id)

    async def _create_and_bootstrap_inner(self, pod: _Pod, dep: Deployment) -> None:
        model = dep.model_id
        created = pod.created
        lc = self.config.lifecycle
        env = {
            "LOOM_MANAGED": "true",
            "LOOM_ROLE": "serving",
            "LOOM_MODEL": model,
            "LOOM_LEASE_EPOCH": str(int(created) + lc.lease_ttl_s),
            "LOOM_SSH_PUBKEY": self.ssh.public_key,
        }
        try:
            info = await self.provider.create(dep, pod.row.pod_name, env)
        except NoCapacity as e:
            log.warning("no capacity for %s: %s", model, e)
            self.metrics.creates.labels(model, "no_capacity").inc()
            self._capacity_failure(model, created, no_capacity=True)
            pod.no_pod = True
            await self._terminated(pod, by="manager", failure="no_capacity")
            await self._publish(model)
            return
        except ProviderError as e:
            log.error("create of %s failed: %s", pod.row.pod_name, e)
            self.metrics.creates.labels(model, "error").inc()
            self._capacity_failure(model, created, no_capacity=False)
            failure = f"create_failed: {e}"[:500]
            if isinstance(e, CreateFailed) and e.ambiguous:
                if e.unusable:
                    # A 2xx Loom cannot use repeats on every attempt: counted toward
                    # `crash_loop` (not a NOT_REPLACEMENTS prefix), so a persistent one holds
                    # the model rather than looping on the backoff (spec D10).
                    failure = f"create_unusable: {e}"[:500]
                if e.cleaned:
                    # The pod the create made anyway was found by name and terminated. It
                    # was billed for its short life: record its id and a cost floor (listed
                    # + disk; RunPod's own price never arrived), so its spend counts.
                    pod.known_id = e.cleaned[0]
                    floor = (dep.listed_price_per_hr_micros or 0) + dep.disk_per_hr_micros
                    await self._update(
                        pod,
                        pod_id=e.cleaned[0],
                        cost_per_hr_micros=floor or None,
                        gpu_type_id=dep.gpu_type_id,
                        gpu_count=dep.gpu_count,
                    )
                    self._count_failure(pod, failure, self.clock())
                    await self._terminated(pod, by="manager", failure=failure)
                else:
                    # A pod may still appear under this name: keep the row counted until
                    # a later listing settles it.
                    await self._fail(pod, failure, now=self.clock())
            else:
                pod.no_pod = True
                await self._terminated(pod, by="manager", failure=failure)
            await self._publish(model)
            return
        pod.known_id = info.pod_id
        pod.watch_seq = self._listing_seq
        self._capacity.pop(model, None)
        now = self.clock()
        api_cost = info.cost_per_hr_micros
        listed = dep.listed_price_per_hr_micros
        # Spend never counts less than the listed price (docs/runpod-v2-migration-spec.md
        # D10): whether RunPod's v2 `cost` is per pod or per GPU is unverified on
        # multi-GPU pods. The disk is billed apart from `cost`.
        cost = max(api_cost or 0, listed or 0) + dep.disk_per_hr_micros
        await self._update(
            pod,
            pod_id=info.pod_id,
            cost_per_hr_micros=cost,
            gpu_type_id=dep.gpu_type_id,
            gpu_count=dep.gpu_count,
            data_center=info.data_center,
            stages={"pod_created": round(now - created, 3)},
        )
        if info.refusal is not None:
            await self._refused(pod, info)
            await self._publish(model)
            return
        ratio = Decimal(str(self.config.spend.max_price_ratio))
        if (
            listed is not None
            and api_cost is not None
            and dep.gpu_count >= 2
            and api_cost * dep.gpu_count * 2 < listed * 3
        ):
            # cost x count < 1.5 x listed: RunPod's `cost` reads as per GPU, where Loom
            # (prices.yaml, the ratio guard, the spend) needs per pod (D10). A real price cut
            # deeper than 25% on a 2-GPU pod trips this too: update bench/prices.yaml.
            log.error(
                "pod %s (%s) has %d GPUs and costs $%.4f/h, under 1.5 x bench/prices.yaml "
                "$%.4f: RunPod's cost looks per GPU, not per pod; terminating; check the "
                "price, then `loom-poolmgr reset %s`",
                info.pod_id,
                model,
                dep.gpu_count,
                api_cost / 1e6,
                listed / 1e6,
                model,
            )
            self.metrics.creates.labels(model, "price_too_high").inc()
            self._holds[model] = "price_too_high"
            await self._fail(pod, "price_too_high", now=now)
            await self._publish(model)
            return
        if listed is not None and api_cost is not None and Decimal(api_cost) > listed * ratio:
            log.error(
                "pod %s (%s) costs $%.4f/h, above bench/prices.yaml $%.4f x %s: terminating; "
                "update the price list or the ratio, then `loom-poolmgr reset %s`",
                info.pod_id,
                model,
                api_cost / 1e6,
                listed / 1e6,
                ratio,
                model,
            )
            self.metrics.creates.labels(model, "price_too_high").inc()
            self._holds[model] = "price_too_high"
            await self._fail(pod, "price_too_high", now=now)
            await self._publish(model)
            return
        self.metrics.creates.labels(model, "ok").inc()
        try:
            await self._bootstrap(pod, dep, info)
        except asyncio.CancelledError:
            raise
        except PodLost as e:
            now = self.clock()
            log.warning("pod %s (%s) lost during bootstrap: %s", pod.pod_id, model, e)
            failure = "pod_lost_during_bootstrap"
            self._count_failure(pod, failure, now)
            await self._terminate(pod, by="runpod", failure=failure)
        except Exception as e:
            log.error("bootstrap of pod %s (%s) failed: %s", pod.pod_id, model, _describe(e))
            if isinstance(e, bootstrap.EngineStartFailed):
                # The failure keeps 500 characters; the log gets the whole tail.
                log.error(
                    "pod %s (%s) serve_engine stderr:\n%s",
                    pod.pod_id,
                    model,
                    e.stderr[-bootstrap.ENGINE_LOG_TAIL_CHARS :].rstrip(),
                )
            await self._fail(pod, f"bootstrap: {_describe(e)}", now=self.clock())
        await self._publish(model)

    async def _refused(self, pod: _Pod, info: PodInfo) -> None:
        """The provider made the pod but refuses it (`PodInfo.refusal`; its id and cost are
        already on the row, so it is billed). No price: hold the model `price_too_high`, as
        the ratio guard does (the hold outlives a restart and needs a `reset`); any other
        refusal (wrong GPU or cloud, outside the datacenters) is a counted failure, so a
        repeating one ends in `crash_loop`. Both terminate the pod through `_fail`."""
        model = pod.model
        now = self.clock()
        if info.refusal == PRICE_UNKNOWN:
            log.error(
                "pod %s (%s): RunPod reported no cost for it, so the price check cannot run; "
                "terminating; once RunPod reports one, `loom-poolmgr reset %s`",
                info.pod_id,
                model,
                model,
            )
            self.metrics.creates.labels(model, "price_too_high").inc()
            self._holds[model] = "price_too_high"
            await self._fail(pod, "price_too_high", now=now)
            return
        refusal = info.refusal or "refused"
        log.error("pod %s (%s) refused at create: %s", info.pod_id, model, refusal)
        self.metrics.creates.labels(model, "error").inc()
        await self._fail(pod, refusal, now=now)

    async def _bootstrap(self, pod: _Pod, dep: Deployment, info: PodInfo) -> None:
        h = self.config.health
        created = pod.created
        # §11: the timeout runs from the row's created_at (as stored, to the microsecond).
        deadline = pod.row.created_at.timestamp() + h.bootstrap_timeout_s
        assert pod.pod_id is not None
        pod_id = pod.pod_id

        async def check() -> None:
            if pod.lost:
                raise PodLost(f"{pod_id} is gone")
            if self.clock() >= deadline:
                raise BootstrapTimeout(f"no first token within {h.bootstrap_timeout_s} s")

        stages: dict[str, float] = dict(pod.row.stages)
        endpoints = None if info.gone else self.provider.endpoints(info)
        while endpoints is None:
            if info.gone:
                raise PodLost(f"{pod_id} is {info.status}")
            await check()
            await self.sleep(BOOT_POLL_S)
            await check()
            try:
                found = await self.provider.get(pod_id)
            except ProviderError as e:
                log.warning("GET of pod %s failed: %s", pod_id, e)
                continue
            if found is None:
                raise PodLost(f"{pod_id} is gone (GET answers 404)")
            info = found
            endpoints = None if info.gone else self.provider.endpoints(info)
        pod.endpoints = endpoints
        stages["pod_running"] = round(self.clock() - created, 3)
        await self._update(
            pod,
            state="bootstrapping",
            public_ip=endpoints.ip,
            proxy_port=endpoints.proxy_port,
            ssh_port=endpoints.ssh_port,
            data_center=info.data_center or pod.row.data_center,
            stages=stages,
        )
        await self._publish(pod.model)
        target = self._target(pod)
        await bootstrap.wait_for_ssh(
            self.pod_exec,
            target,
            timeout_s=max(0.0, deadline - self.clock()),
            poll_s=BOOT_POLL_S,
            clock=self.clock,
            sleep=self.sleep,
            check=check,
        )
        stages["ssh_online"] = round(self.clock() - created, 3)
        await self._renew_lease(pod, self.clock(), strict=True)
        await check()
        await self._rekey(pod, new_token=True)
        await check()
        # serve_engine gets what is left of the bootstrap now (after SSH, the lease and
        # serve_bootstrap) less ENGINE_SCRIPT_MARGIN_S, so a start that hangs fails on the
        # pod with its log tail (EngineStartFailed) rather than as a BootstrapTimeout with
        # none.
        left = math.floor(deadline - self.clock())
        start_s = left - bootstrap.ENGINE_SCRIPT_MARGIN_S
        if start_s <= 0:
            raise BootstrapTimeout(
                f"no first token within {h.bootstrap_timeout_s} s: {max(left, 0)} s left "
                "before serve_engine, too little to start the engine (it ends "
                f"{bootstrap.ENGINE_SCRIPT_MARGIN_S} s before the deadline)"
            )
        script = bootstrap.engine_script(
            dep,
            stall_s=h.bootstrap_stall_s,
            ready_timeout_s=h.bootstrap_timeout_s,
            start_timeout_s=start_s,
        )
        pod_stages = await bootstrap.start_engine(
            self.pod_exec,
            target,
            script,
            timeout_s=float(left),
            poll_s=ENGINE_POLL_S,
            check_host=check,
            sleep=self.sleep,
            # A failure the script reported and the poll read just after the deadline
            # keeps its reason and log tail.
            deadline_errors=(BootstrapTimeout,),
            label=f"pod {pod_id} ({pod.model})",
        )
        stages.update(stage_offsets(pod_stages, created))
        replica = pod.replica()
        assert replica is not None and self.http is not None
        while not await health.proxy_health(self.http, replica, timeout_s=HEALTH_TIMEOUT_S):
            await check()
            await self.sleep(BOOT_POLL_S)
            await check()
        served_model = bootstrap.engine_launch(dep).served_model
        await health.probe(self.http, replica, served_model, timeout_s=PROBE_TIMEOUT_S)
        await check()
        # A full lease at ready. The one renewal above (at ssh_online) may be more than
        # lease_ttl_s - 2 x lease_renew_every_s old by now (a long engine start), and a
        # ready pod whose lease ends that soon fails on its first failed renewal. A refusal
        # fails the bootstrap only by the rule ticks use (the lease ends within 2 renewal
        # periods); otherwise the pod goes ready and the next tick retries (`last_lease`
        # is still the ssh_online renewal's).
        renew_at = self.clock()
        try:
            await self._renew_lease(pod, renew_at, strict=True)
        except (RemoteCommandError, OSError) as e:
            lc = self.config.lifecycle
            if pod.lease_until is None or pod.lease_until - renew_at <= 2 * lc.lease_renew_every_s:
                raise
            log.warning(
                "lease renewal of pod %s at ready failed (retried next tick): %s",
                pod_id,
                _describe(e),
            )
        now = self.clock()
        stages = dict(sorted(stages.items(), key=lambda kv: kv[1]))
        await self._update(pod, state="ready", ready_at=_dt(now), stages=stages)
        pod.routable = True
        pod.last_health = now
        pod.last_progress = now
        for stage, offset in stages.items():
            self.metrics.cold_start.labels(pod.model, stage).observe(offset)
        log.info("pod %s (%s) ready %.0f s after its create", pod_id, pod.model, now - created)

    def _target(self, pod: _Pod) -> SshTarget:
        assert pod.endpoints is not None and pod.pod_id is not None
        return bootstrap.ssh_target(
            pod.endpoints.ip,
            pod.endpoints.ssh_port,
            self.ssh.key_path,
            self.ssh.known_hosts(pod.pod_id),
        )

    def _allow(self) -> tuple[str, ...]:
        base = tuple(self.config.network.gateway_egress_cidrs) or LOOPBACK_ALLOW
        return tuple(dict.fromkeys(base + self.extra_allow))

    async def _rekey(self, pod: _Pod, *, new_token: bool) -> None:
        """Deliver a new server certificate (and, with `new_token`, a new token) and have
        the proxy start or reload with it."""
        assert pod.pod_id is not None
        issued = self.pki.ca.issue_server(
            pod.pod_id, days=self.config.lifecycle.server_cert_days, now=self.clock()
        )
        token = pod.token if pod.token is not None and not new_token else secrets.token_urlsafe(32)
        delivered = PodSecrets(
            server_cert=issued.cert_pem(),
            server_key=issued.key_pem(),
            # The pod's client-trust bundle: the manager's (both CAs during a rollover).
            ca_cert=self.pki.trust_pem,
            token=token,
            allow=self._allow(),
        )
        await bootstrap.deliver(
            self.pod_exec,
            self._target(pod),
            delivered,
            self.bundle,
            proxy_port=self.config.network.proxy_port,
        )
        pod.token = token
        pod.cert_not_after = issued.not_after.timestamp()
        await self._update(pod, cert_not_after=issued.not_after)

    async def _renew_lease(self, pod: _Pod, now: float, *, strict: bool = False) -> bool:
        """serve_lease over SSH, then the lease record. `strict` (bootstrap) raises when
        the pod refuses; otherwise a failure is retried next tick, and the pod fails only
        once its lease ends within 2 renewal periods."""
        lc = self.config.lifecycle
        assert pod.pod_id is not None
        epoch = int(now) + lc.lease_ttl_s
        try:
            await renew_on_pod(
                self.pod_exec, self._target(pod), epoch, timeout_s=bootstrap.LEASE_CALL_TIMEOUT_S
            )
        except (RemoteCommandError, OSError) as e:
            self.metrics.lease_renewals.labels("error").inc()
            if strict:
                raise
            log.warning("lease renewal of pod %s failed: %s", pod.pod_id, _describe(e))
            if pod.lease_until is not None and pod.lease_until - now <= 2 * lc.lease_renew_every_s:
                await self._fail(pod, "lease_renewal_failed", now=now)
            return False
        pod.lease_until = float(epoch)
        await self._update(pod, lease_until=_dt(epoch))
        try:
            await self.leases.put(
                LeaseRecord(
                    pod_id=pod.pod_id,
                    pod_name=pod.row.pod_name,
                    model=pod.model,
                    lease_until=_dt(epoch),
                    written_at=_dt(now),
                )
            )
        except Exception as e:
            self.metrics.lease_renewals.labels("error").inc()
            log.warning("lease record of pod %s not written: %s", pod.pod_id, _describe(e))
            return False
        pod.last_lease = now
        self.metrics.lease_renewals.labels("ok").inc()
        return True

    # ------------------------------------------------------------------ failure and termination

    def _count_failure(self, pod: _Pod, failure: str, now: float) -> None:
        """Count `failure` toward the crash loop, once per pod, when it is one (the same
        rule as `_load_holds` applies to rows after a restart)."""
        if pod.counted or not _counts(failure):
            return
        pod.counted = True
        model = pod.model
        self.metrics.replacements.labels(model, failure.split(":")[0]).inc()
        recent = [t for t in self._failures.get(model, []) if now - t < CRASH_WINDOW_S]
        recent.append(now)
        self._failures[model] = recent
        limit = self.config.lifecycle.max_replacements_per_hour
        if len(recent) > limit and self._holds.get(model) != "crash_loop":
            self._holds[model] = "crash_loop"
            log.error(
                "crash loop: %d %s pods failed or were lost in the last hour (limit %d); no "
                "new pods until `loom-poolmgr reset %s`",
                len(recent),
                model,
                limit,
                model,
            )

    async def _fail(self, pod: _Pod, failure: str, *, now: float) -> None:
        """Out of routing, `failed`, then terminate (retried each tick until it works)."""
        if pod.state in ("failed", "terminated"):
            return
        log.error("pod %s (%s) failed: %s", pod.pod_id or pod.row.pod_name, pod.model, failure)
        pod.routable = False
        self._count_failure(pod, failure, now)
        await self._update(pod, state="failed", failure=failure[:500])
        await self._publish(pod.model, now)
        await self._terminate(pod, by="manager")

    async def _terminate(
        self,
        pod: _Pod,
        *,
        by: TerminatedBy,
        failure: str | None = None,
        keep_state: bool = False,
    ) -> bool:
        """Terminate the pod (never stop) and mark its row `terminated`. When RunPod
        refuses, or the pod id is unknown and a pod may exist under the row's name, the
        row stays live (and counted against `max_replicas` and spend) as `failed` (or as
        it is, with `keep_state`) and False is returned; ticks retry."""
        if pod.state == "terminated":
            return True
        pod.routable = False
        pod.terminate_by = by
        fields: dict[str, Any] = {}
        if failure is not None and pod.row.failure is None:
            fields["failure"] = failure[:500]
        pod_id = pod.pod_id
        if pod_id is None and not pod.no_pod:
            pod.pending_name = True
            pod.watch_seq = self._listing_seq
            if pod.state != "failed":
                await self._update(pod, state="failed", **fields)
            return False
        if pod_id is not None and not self._logs_kept(pod, by):
            # Its logs are being fetched (a task): terminated on a later tick.
            if not keep_state and pod.state != "failed":
                await self._update(pod, state="failed", **fields)
            return False
        if pod_id is not None:
            try:
                await self.provider.terminate(pod_id)
            except ProviderError as e:
                log.error("terminating pod %s failed (retried next tick): %s", pod_id, e)
                if not keep_state and pod.state != "failed":
                    await self._update(pod, state="failed", **fields)
                return False
        await self._terminated(pod, by=by, failure=failure)
        return True

    def _logs_kept(self, pod: _Pod, by: TerminatedBy) -> bool:
        """Whether the pod may be terminated now as far as its logs go (the module
        docstring, "Pod logs"): no archive, a pod RunPod lost (`by="runpod"`) or one never
        reached (no endpoints), or its fetch has ended. Otherwise its fetch is started
        (once) and False returned."""
        if self.pod_log_archive is None or by == "runpod" or pod.lost:
            return True
        if pod.endpoints is None or pod.pod_id is None:
            return True
        if pod.logs_task is None:
            pod.logs_task = self._spawn(self._fetch_logs(pod, by), f"log fetch of {pod.pod_id}")
            return False
        return pod.logs_task.done()

    async def _fetch_logs(self, pod: _Pod, by: TerminatedBy) -> None:
        """The pod's logs into `pod_log_archive` (`loom_poolmgr.podlogs`), at most
        `POD_LOGS_TIMEOUT_S`; a failure is logged, never raised."""
        assert self.pod_log_archive is not None and pod.pod_id is not None
        archive, pod_id = self.pod_log_archive, pod.pod_id
        why = f"before its termination by {by}, row state {pod.state}"
        try:
            res = await asyncio.wait_for(
                self.pod_exec.run(
                    self._target(pod), podlogs.FETCH_SCRIPT, timeout_s=POD_LOGS_TIMEOUT_S
                ),
                POD_LOGS_TIMEOUT_S + 5,
            )
        except Exception as e:
            log.warning("pod %s: logs not fetched: %s", pod_id, _describe(e))
            return
        if res.returncode != 0:
            log.warning(
                "pod %s: logs not fetched (ssh exit %s): %s",
                pod_id,
                res.returncode,
                res.stderr.strip()[-200:],
            )
            return
        written, problems = await asyncio.to_thread(
            podlogs.archive_fetched, archive, pod_id, res.stdout, why=why
        )
        for problem in problems:
            log.warning("pod %s: log fetch: %s", pod_id, problem)
        log.info(
            "pod %s: %d log files archived before its termination: %s",
            pod_id,
            len(written),
            ", ".join(p.name for p in written) or "none",
        )

    async def _terminated(self, pod: _Pod, *, by: TerminatedBy, failure: str | None = None) -> None:
        fields: dict[str, Any] = {
            "state": "terminated",
            "terminated_by": by,
            "terminated_at": _dt(self.clock()),
        }
        if failure is not None and pod.row.failure is None:
            fields["failure"] = failure[:500]
        if pod.row.pod_id is None and pod.known_id is not None:
            fields["pod_id"] = pod.known_id
        pod.routable = False
        await self._update(pod, **fields)
        self._pods.pop(pod.row.id, None)
        if pod.pod_id is not None:
            try:
                await self.leases.delete(pod.pod_id)
            except Exception as e:
                log.warning("deleting the lease record of %s failed: %s", pod.pod_id, _describe(e))

    # ------------------------------------------------------------------ adoption

    async def _adopt_all(self) -> None:
        now = self.clock()
        await self._load_holds(now)
        rows = await self._db_call(store.live_rows)
        self._listing_seq += 1
        listing = await self.provider.list()
        by_id = {p.pod_id: p for p in listing}
        by_name = {p.name: p for p in listing}
        matched: set[str] = set()
        adopt: list[tuple[_Pod, PodInfo]] = []
        # Every read before any action: a provider error here (a listing or a GET) fails
        # start() with no pod failed or terminated, and the restarted manager tries again.
        found: list[tuple[PodRow, PodInfo | None, str | None]] = []
        for row in rows:
            info = by_id.get(row.pod_id) if row.pod_id else by_name.get(row.pod_name)
            listed_id = None if info is None else info.pod_id
            if info is None and row.pod_id is not None:
                info = await self.provider.get(row.pod_id)  # the listing may lag
            elif (
                info is not None
                and not info.gone
                and row.state == "ready"
                and row.model_id in self.config.models
            ):
                # A listing record has no ports (RunPod v2: `runtime` is null in listings),
                # so a pod to adopt is read by id. Here, not in `_adopt`, whose failures
                # terminate the pod (docs/runpod-v2-migration-spec.md D4).
                info = await self.provider.get(info.pod_id)
            found.append((row, info, listed_id))
        # Every pod first, each one to adopt marked `adopting`, before any row is acted on:
        # failing or terminating a row publishes its model, which must then already say
        # `warming`/`adopting` if a `ready` pod of that model waits (not `cold`).
        built: list[tuple[_Pod, PodRow, PodInfo | None, str | None]] = []
        for row, info, listed_id in found:
            pod = _Pod(row, watch_seq=self._listing_seq)
            self._pods[row.id] = pod
            pod.adopting = (
                info is not None
                and not info.gone
                and row.state == "ready"
                and row.model_id in self.config.models
            )
            built.append((pod, row, info, listed_id))
        for pod, row, info, listed_id in built:
            known_id = info.pod_id if info is not None else listed_id
            if known_id is not None:
                matched.add(known_id)
                pod.known_id = known_id
            if info is None or info.gone:
                log.warning(
                    "pod %s (%s) went away while no manager ran",
                    row.pod_id or row.pod_name,
                    row.model_id,
                )
                if row.pod_id is None and known_id is None:
                    pod.no_pod = True  # the listing shows no pod with its name
                await self._terminate(pod, by="runpod")
                continue
            if row.pod_id is None:
                # Found by name: an ambiguous create's `failed` row, or one `creating` when
                # the manager stopped. RunPod billed it since its create, so it gets the
                # same cost floor as in `_settle_by_name` before it is failed and terminated.
                await self._update(pod, pod_id=info.pod_id, **self._cost_floor(row.model_id))
            if pod.adopting:
                adopt.append((pod, info))
            elif row.state == "draining":
                await self._terminate(pod, by="manager")
            else:
                reason = (
                    f"manager restarted while {row.state}"
                    if row.state in ("creating", "bootstrapping")
                    else row.failure or "not configured"
                )
                await self._fail(pod, reason, now=now)
                if pod.state == "failed":
                    await self._terminate(pod, by="manager")
        for info in listing:
            if info.managed and info.pod_id not in matched:
                await self._terminate_orphan(info)
        # Nothing is routable until re-keyed: the pool hashes lose every old replica (and
        # token) before a re-key starts. A model with a pod to adopt says `warming` /
        # `adopting` meanwhile (ADOPTING_RETRY_AFTER_S), not `cold`.
        await self._publish_all(now)
        if adopt:
            # Each pod's re-key runs in its maintenance slot, so the first ticks never
            # start a second SSH session on it; start() waits for them (not a tick).
            tasks = []
            for pod, info in adopt:
                pod.maint_task = self._spawn(self._adopt(pod, info), f"adoption of {pod.pod_id}")
                tasks.append(pod.maint_task)
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._publish_all(self.clock())

    def _adoption_endpoints(self, pod: _Pod, info: PodInfo) -> Endpoints:
        """Where to reach a pod to adopt: the provider's fresh endpoints, else (a RUNNING
        pod whose read has none now) the address its row was bootstrapped with.

        Live (smoke 57733138, 2026-12-04; docs/runpod-v2-migration-spec.md D4, "Runtime
        gaps"), a pod that had served answered GETs for about 30 s without a usable
        22/tcp (the bench saw it; the responses were not logged). `endpoints()` is also
        None for a RUNNING pod with a null `dataCenterId` (D9), which this adopts on the
        row's address too: placement was checked at bootstrap. A pod that is not RUNNING
        still fails, as before (a restarting container has lost the proxy's state). The
        stored address needs no grace period: the re-key, the strict lease renewal,
        health and the probe that follow prove it, and a wrong one fails adoption as a
        missing one did. Fresh endpoints always win (and are written back)."""
        endpoints = self.provider.endpoints(info)
        row = pod.row
        stored = (
            Endpoints(ip=row.public_ip, proxy_port=row.proxy_port, ssh_port=row.ssh_port)
            if row.public_ip is not None and row.proxy_port is not None and row.ssh_port is not None
            else None
        )
        if endpoints is not None:
            if stored is not None and stored != endpoints:
                log.warning(
                    "pod %s (%s): RunPod's address %s (proxy %d, ssh %d) differs from its "
                    "row's %s (proxy %d, ssh %d); using RunPod's",
                    info.pod_id,
                    pod.model,
                    endpoints.ip,
                    endpoints.proxy_port,
                    endpoints.ssh_port,
                    stored.ip,
                    stored.proxy_port,
                    stored.ssh_port,
                )
            return endpoints
        if stored is None or info.status != "RUNNING":
            raise PodLost(f"{info.pod_id} has no endpoints")
        log.warning(
            "pod %s (%s): RUNNING but this read has no usable endpoints (%s); adopting it "
            "on the stored address %s (proxy %d, ssh %d)",
            info.pod_id,
            pod.model,
            "no datacenter yet"
            if info.data_center is None
            else "runtime null, a port missing or split across IPs",
            stored.ip,
            stored.proxy_port,
            stored.ssh_port,
        )
        return stored

    async def _adopt(self, pod: _Pod, info: PodInfo) -> None:
        """Re-key, renew the lease, health-check and probe one pod, then publish its model
        at once (a model's 503s end with its first adopted pod, not with the last pod of
        any model). A failure fails the pod; its model then says what it would without
        the pod (`cold` with the cold-start estimate unless another pod is adopting).
        However it ends, the pod no longer counts as adopting."""
        try:
            await self._adopt_pod(pod, info)
        finally:
            pod.adopting = False

    async def _adopt_pod(self, pod: _Pod, info: PodInfo) -> None:
        t0 = time.perf_counter()
        deadline = asyncio.timeout(ADOPTION_DEADLINE_S)
        try:
            async with deadline:
                endpoints = self._adoption_endpoints(pod, info)
                pod.endpoints = endpoints
                await self._rekey(pod, new_token=True)
                await self._renew_lease(pod, self.clock(), strict=True)
                replica = pod.replica()
                assert replica is not None and self.http is not None
                if not await health.proxy_health(self.http, replica, timeout_s=HEALTH_TIMEOUT_S):
                    raise RuntimeError("proxy health check failed")
                dep = self.deployments.get(pod.model)
                served_model = (
                    pod.model if dep is None else bootstrap.engine_launch(dep).served_model
                )
                await health.probe(self.http, replica, served_model, timeout_s=PROBE_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            took = time.perf_counter() - t0
            why = (
                f"not done within {ADOPTION_DEADLINE_S:g} s"
                if isinstance(e, TimeoutError) and deadline.expired()
                else _describe(e)
            )
            log.error(
                "adopting pod %s (%s) failed after %.1f s: %s", pod.pod_id, pod.model, took, why
            )
            self.metrics.adoption.labels(pod.model, "failed").observe(took)
            pod.adopting = False  # before `_fail` publishes the model
            await self._fail(pod, f"adoption: {why}", now=self.clock())
            return
        took = time.perf_counter() - t0
        now = self.clock()
        await self._update(
            pod,
            public_ip=endpoints.ip,
            proxy_port=endpoints.proxy_port,
            ssh_port=endpoints.ssh_port,
        )
        pod.routable = True
        pod.adopting = False  # before the publish below
        pod.last_health = now
        pod.last_progress = now
        # §11: an adopted pod counts as demand now (no idle drain on the first tick).
        self._last_demand[pod.model] = now
        log.info("adopted pod %s (%s) in %.1f s", pod.pod_id, pod.model, took)
        self.metrics.adoption.labels(pod.model, "ok").observe(took)
        await self._publish(pod.model, now)

    async def _load_holds(self, now: float) -> None:
        """`crash_loop` and `price_too_high` from the last hour's rows, counting only
        failures after the model's last `reset` (spec §11), by the rule `_count_failure`
        applies live."""
        for model in self.config.models:
            raw: Any = await self.redis.get(RESET_KEY.format(model=model))
            if raw is not None:
                with contextlib.suppress(ValueError):
                    self._reset_at[model] = float(_str(raw))
        window = now - CRASH_WINDOW_S
        rows = await self._db_call(store.rows_since, _dt(window))
        price: set[str] = set()
        for row in rows:
            if row.failure is None or row.model_id not in self.config.models:
                continue
            at = row.terminated_at.timestamp() if row.terminated_at is not None else now
            if at < window or at <= self._reset_at.get(row.model_id, -math.inf):
                continue
            if row.failure == "price_too_high":
                price.add(row.model_id)
            elif _counts(row.failure):
                self._failures.setdefault(row.model_id, []).append(at)
        limit = self.config.lifecycle.max_replacements_per_hour
        for model, times in self._failures.items():
            if len(times) > limit:
                self._holds[model] = "crash_loop"
                log.error("crash loop: %s had %d failed pods in the last hour", model, len(times))
        for model in price:
            self._holds.setdefault(model, "price_too_high")
            log.error("%s: a pod was refused as priced too high in the last hour", model)

    # ------------------------------------------------------------------ database

    async def _db_call(self, fn: Callable[..., Awaitable[T]], *args: Any, **kw: Any) -> T:
        if self._db is None:
            raise RuntimeError("the manager is not started")
        async with self._db.connection() as conn:
            return await fn(conn, *args, **kw)

    async def _update(self, pod: _Pod, **fields: Any) -> None:
        pod.row = await self._db_call(store.update, pod.row.id, **fields)


def _counts(failure: str) -> bool:
    """Whether a `serving_pods.failure` is a pod failing (counted toward the crash
    loop), not a refusal or a restart."""
    return not failure.startswith(NOT_REPLACEMENTS)


def _str(v: bytes | str) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)
