"""The session core of `loom-m4-acceptance` and the contract its item modules follow
(docs/phase1-m4-spec.md §3, §4, §7).

The driver (`m4_acceptance.py`) owns the CLI, the plan, C0, the step order and the report.
This module holds what both the driver and the four item modules use:

- `SessionCtx`: everything an item needs (the stack, the database, Redis, the poolmgr
  container's exec, the serving file, the trickle, the clock, the report) and the stop
  rules of §3 as methods (`checkpoint`, `sleep`, `wait_ready`, `stop_and_wait`,
  `require_budget`, `manual`);
- `PoolmgrExec`: `loom-poolmgr` and stdin-piped Python scripts in the poolmgr container,
  the only place that holds the manager's RunPod key, SSH key, client certificate and the
  pod tokens (§7 "Secrets", the `pod_tool` pattern, `acceptance.py:469-472`);
- the budget arithmetic of §3 ("M4's open cap", "Before each step") in integer
  micro-dollars, as `loom_poolmgr.spend` computes a row's cost;
- `Trickle`: one short canaried request a minute between steps, paused in counter
  windows, so a pause never reaches `idle_stop_s`.

Item modules import only this module (and `acceptance.py`'s helpers), never
`m4_acceptance`, so the driver can import them without a cycle.

An item is `def cN(ctx: SessionCtx, res: ItemResult) -> None`: it fills `res.numbers` and
`res.notes`, raises (`check`, any exception) to fail, raises `NotRun` to be recorded as
not run (a MANUAL step that timed out, a gate that is off), and lets `SessionStop` (and
its `StopRequested`) through: those end the session.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import secrets
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

from loom_devstack.acceptance import AcceptanceError, ItemResult, Report, say

# ---------------------------------------------------------------------------- constants

Phase = Literal["8b", "70b", "rehearse", "teardown"]
PAID_PHASES: tuple[Phase, ...] = ("8b", "70b")
MODEL_OF: dict[str, str] = {
    "8b": "qwen3-8b",
    "70b": "llama-3.3-70b-instruct-fp8",
    # The rehearsal runs on the mock backend (serving mode m3): the 8B's request shapes.
    "rehearse": "qwen3-8b",
}
# The serving mode `loom-deploy apply --serving` must have set for the phase (§2 P10).
SERVING_MODE: dict[str, str] = {"8b": "m4-8b", "70b": "m4-70b", "rehearse": "m3"}

MICROS_PER_USD = 1_000_000
# M4's cap. CLAUDE.md's standing approval (user, 2026-12-01): "M4 serving runs (cap $35:
# the user raised it from $20 on 2026-12-01, $5 of it for the CA rollover check C19 on
# both models and the rest as retry headroom; the spec's plan, docs/phase1-m4-spec.md §6,
# is about $25; the FP8 smoke runpod-smoke-fp8 before the 70B counts in it)". A constant,
# not a flag: only the user changes it, in CLAUDE.md first (§6).
M4_CAP_USD = Decimal("35")
M4_CAP_REASON = (
    "CLAUDE.md standing approval, user 2026-12-01: M4 cap $35 ($20, +$5 for C19 on both "
    "models, the rest retry headroom); plan about $25 (spec §6, worst case $23.22)"
)
# runpod-smoke-fp8's cap (`bench plan`, runbook-runpod.md:111): held out of the open cap
# until the smoke has run, because the bench account pays it (§3, §6).
FP8_SMOKE_CAP_USD = Decimal("1.25")
# The highest price per hour the M4 serving files' max_price_ratio 1.05 admits, disk
# included (§6: $7.98 x 1.05 + disk for the 70B, about $1.16/h for the 8B). Used for a pod
# the step is about to create (no row yet) and by `plan`.
PRICE_CEILING_USD_PER_H: dict[str, Decimal] = {
    "8b": Decimal("1.16"),
    "70b": Decimal("8.42"),
    "rehearse": Decimal("0"),  # the mock backend's pods cost nothing
    "teardown": Decimal("0"),
}
# §3 "Time boxes from the first create": 8B 120 min, 70B 100 min. The rehearsal is free;
# its box only bounds a hung run.
TIME_BOX_S: dict[str, float] = {"8b": 7200, "70b": 6000, "rehearse": 3600, "teardown": 3600}
MANUAL_TIMEOUT_S = 300.0  # §3: MANUAL steps in paid sessions wait at most 300 s
NO_CAPACITY_WAIT_S = 1800.0  # §3: "waits up to 30 min with the manager's backoff"
TRICKLE_EVERY_S = 60.0  # §3: "one short canaried request a minute"
WARM_EVERY_S = 15.0  # as ensure_ready (acceptance.py:505); a wake lives 600 s
POLL_S = 1.0  # §3: "polls serving_pods every second"
FALLBACK_SETTLE_S = 120.0  # after the fallback terminate: wait for the rows to settle
# Pool reasons that hold a model (`manager.py`, "Holds"): a wait for readiness ends.
HOLD_REASONS = ("crash_loop", "spend_cap", "price_too_high", "not_configured")
ACCEPTANCE_DIR = Path("/var/lib/loom/acceptance")
START_FILE = "m4-start.json"  # §3: M4's start and the FP8 smoke's run id and cost


def usd_micros(usd: Decimal | float | str) -> int:
    """Dollars to micro-dollars, rounded up (as `loom_poolmgr.spend.usd_micros`)."""
    value = Decimal(str(usd)) * MICROS_PER_USD
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def usd(micros: int) -> str:
    """Micro-dollars as a dollar string for the report, to the cent's hundredth."""
    return f"{Decimal(micros) / MICROS_PER_USD:.4f}"


# ---------------------------------------------------------------------------- stops


class SessionStop(AcceptanceError):
    """Ends the session: the driver stops the model, waits for no live pod, runs C18,
    writes the report and exits non-zero. `reason` is one of: budget, time_box,
    bootstrap_failed, bootstrap_timeout, no_capacity, hold, signal, preflight, error."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class StopRequested(SessionStop):
    """A signal (SIGINT, SIGTERM or SIGHUP) asked the driver to stop (§3, §7)."""

    def __init__(self, signal_name: str) -> None:
        super().__init__("signal", signal_name)
        self.signal_name = signal_name


class NotRun(Exception):
    """An item that did not run, with the reason: a MANUAL step's timeout, a gate that is
    off (C5b without the rehearsal's cut). The session goes on."""


# ---------------------------------------------------------------------------- the clock


class Clock(Protocol):
    """Time, injected so tests run the stop rules without waiting."""

    def now(self) -> dt.datetime:
        """Aware UTC wall time (compared with `serving_pods` timestamps)."""
        ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


# ---------------------------------------------------------------------------- serving_pods


@dataclass(frozen=True)
class PodRow:
    """The `serving_pods` columns the driver and the items read."""

    id: str
    model_id: str
    state: str
    created_at: dt.datetime
    pod_id: str | None = None
    pod_name: str = ""
    cost_per_hr_micros: int | None = None
    terminated_at: dt.datetime | None = None
    terminated_by: str | None = None
    failure: str | None = None
    ready_at: dt.datetime | None = None
    lease_until: dt.datetime | None = None
    public_ip: str | None = None
    proxy_port: int | None = None
    ssh_port: int | None = None
    data_center: str | None = None
    gpu_type_id: str | None = None
    gpu_count: int | None = None
    stages: dict[str, float] = field(default_factory=dict)

    @property
    def live(self) -> bool:
        """Counts toward `max_replicas`: every state but terminated (as `store.PodRow`)."""
        return self.state != "terminated"


POD_COLUMNS = (
    "id::text, model_id, state, created_at, pod_id, pod_name, cost_per_hr_micros,"
    " terminated_at, terminated_by, failure, ready_at, lease_until, public_ip, proxy_port,"
    " ssh_port, data_center, gpu_type_id, gpu_count, stages"
)


def pod_row(values: Sequence[Any]) -> PodRow:
    """A `serving_pods` row selected with `POD_COLUMNS`."""
    names = [c.strip().split("::")[0] for c in POD_COLUMNS.split(",")]
    d = dict(zip(names, values, strict=True))
    stages = d.pop("stages") or {}
    if isinstance(stages, str):
        stages = json.loads(stages)
    return PodRow(**d, stages={str(k): float(v) for k, v in dict(stages).items()})


# ---------------------------------------------------------------------------- money (§3)


def billed_micros(row: PodRow, *, since: dt.datetime, now: dt.datetime) -> int:
    """What `row` cost between `since` and `now`, rounded up: `loom_poolmgr.spend.
    billed_micros` (the row's price includes disk, `manager.py:1304-1306`)."""
    if row.cost_per_hr_micros is None:
        return 0
    start = max(row.created_at, since)
    end = min(row.terminated_at or now, now)
    if end <= start:
        return 0
    seconds = Decimal(str((end - start).total_seconds()))
    cost = Decimal(row.cost_per_hr_micros) * seconds / 3600
    return int(cost.to_integral_value(rounding=ROUND_CEILING))


def m4_to_date_micros(
    rows: Sequence[PodRow],
    *,
    started_at: dt.datetime | None,
    smoke_micros: int | None,
    now: dt.datetime,
) -> int:
    """§3: every `serving_pods` row's cost since M4's start (not month to date: the
    guard's month resets on the 1st, `spend.py:33-36`), plus the FP8 smoke's reported cost
    once it has run. Before M4's start nothing counts."""
    spent = (
        0 if started_at is None else sum(billed_micros(r, since=started_at, now=now) for r in rows)
    )
    return spent + (smoke_micros or 0)


def open_cap_micros(to_date_micros: int, *, smoke_ran: bool) -> int:
    """§3 "M4's open cap": the cap − M4-to-date, less the FP8 smoke's cap while it has not
    run (the serving balance then bounds all of M4)."""
    held = 0 if smoke_ran else usd_micros(FP8_SMOKE_CAP_USD)
    return usd_micros(M4_CAP_USD) - to_date_micros - held


def step_need_micros(
    live_rows: Sequence[PodRow],
    planned_s: float,
    lease_ttl_s: float,
    *,
    create_per_hr_micros: int = 0,
) -> int:
    """§3 "Before each step": each live pod's `cost_per_hr_micros` x (the step's planned
    length, MANUAL waits included, + `lease_ttl_s`); the `lease_ttl_s` term covers a driver
    or manager that dies mid-step. A step that creates a pod (the wake, C6's replacement)
    adds that pod at `create_per_hr_micros` (the phase's price ceiling): it has no row yet."""
    hours = Decimal(str(planned_s + lease_ttl_s)) / 3600
    total = Decimal(0)
    for r in live_rows:
        total += Decimal(r.cost_per_hr_micros or 0) * hours
    total += Decimal(create_per_hr_micros) * hours
    return int(total.to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class BudgetVerdict:
    """One application of §3's rule, as the report records it."""

    label: str
    to_date_micros: int
    need_micros: int
    open_cap_micros: int  # what is left: cap − to date (− the smoke's cap until it ran)
    smoke_ran: bool

    @property
    def ok(self) -> bool:
        return self.need_micros <= self.open_cap_micros

    def to_json(self) -> dict[str, Any]:
        return {
            "step": self.label,
            "ok": self.ok,
            "m4_to_date_usd": usd(self.to_date_micros),
            "need_usd": usd(self.need_micros),
            "open_cap_usd": usd(self.open_cap_micros),
            "cap_usd": str(M4_CAP_USD),
            "fp8_smoke_held_out": not self.smoke_ran,
        }


# ---------------------------------------------------------------------------- m4-start.json


@dataclass
class M4Start:
    """`/var/lib/loom/acceptance/m4-start.json` (§3): when M4 started (written by the
    first session's C0, before its first create) and, from the 70B's C0, the FP8 smoke's
    run id and reported cost."""

    started_at: dt.datetime | None = None
    fp8_smoke_run_id: str | None = None
    fp8_smoke_usd: Decimal | None = None

    @property
    def smoke_micros(self) -> int | None:
        return None if self.fp8_smoke_usd is None else usd_micros(self.fp8_smoke_usd)

    @classmethod
    def load(cls, path: Path) -> M4Start:
        if not path.is_file():
            return cls()
        doc = json.loads(path.read_text())
        smoke = doc.get("fp8_smoke") or {}
        started = doc.get("started_at")
        return cls(
            started_at=dt.datetime.fromisoformat(started) if started else None,
            fp8_smoke_run_id=smoke.get("run_id"),
            fp8_smoke_usd=Decimal(str(smoke["usd"])) if "usd" in smoke else None,
        )

    def save(self, path: Path) -> None:
        doc: dict[str, Any] = {
            "started_at": None if self.started_at is None else self.started_at.isoformat()
        }
        if self.fp8_smoke_run_id is not None:
            doc["fp8_smoke"] = {"run_id": self.fp8_smoke_run_id, "usd": str(self.fp8_smoke_usd)}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n")
        tmp.replace(path)


# ---------------------------------------------------------------------------- serving timing


@dataclass(frozen=True)
class Timing:
    """The serving file's values the stop rules use; defaults are the M4 files' (§3)."""

    lease_ttl_s: float = 1200
    drain_max_s: float = 600
    reconcile_every_s: float = 15
    bootstrap_timeout_s: float = 1200
    lease_renew_every_s: float = 300
    pod_state_every_s: float = 30

    @property
    def stop_fallback_s(self) -> float:
        """§3: `drain_max_s` + 2 x `reconcile_every_s` (630 s) before the fallback
        terminate."""
        return self.drain_max_s + 2 * self.reconcile_every_s

    @classmethod
    def from_serving(cls, cfg: Any) -> Timing:
        """From a `loom_platform.serving.ServingConfig`."""
        lc, h = cfg.lifecycle, cfg.health
        return cls(
            lease_ttl_s=lc.lease_ttl_s,
            drain_max_s=lc.drain_max_s,
            reconcile_every_s=lc.reconcile_every_s,
            bootstrap_timeout_s=h.bootstrap_timeout_s,
            lease_renew_every_s=lc.lease_renew_every_s,
            pod_state_every_s=h.pod_state_every_s,
        )


# ---------------------------------------------------------------------------- the poolmgr container

# (argv, stdin, timeout) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], str | None, float], tuple[int, str, str]]


def with_data(source: str, data: Any) -> str:
    """`source` with `M4_DATA = <data>` defined after its `from __future__` imports (which
    must stay the first statements), so the data travels on stdin, not in argv."""
    line = f"M4_DATA = __import__('json').loads({json.dumps(json.dumps(data))})\n"
    lines = source.splitlines(keepends=True)
    at = 0
    for i, text in enumerate(lines):
        if text.startswith("from __future__ import"):
            at = i + 1
    return "".join([*lines[:at], line, *lines[at:]])


def run_process(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
    r = subprocess.run(list(argv), input=stdin, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


class PoolmgrExec:
    """Commands in the poolmgr container (§7 "Secrets").

    - `cli(*args)`: `loom-poolmgr <args>` (warm, stop, reset, rekey, status, ...).
    - `script(source, *args, data=...)`: `python -` with `source` on stdin (the `pod_tool`
      pattern). `data` (any JSON value) reaches the script as the global `M4_DATA`, inside
      the program text on stdin, never in argv. Use it for anything that is not a plain
      identifier (prompts, canaries, CSRs may go either way; secrets never come from the
      driver at all: the script reads them inside the container).
    - `module(name, *args, data=...)`: `script` of `loom_devstack/<name>.py`.
    - `stop()`, `start()`: `docker stop|start` of the container (C15).

    Every argv is checked against `forbidden` (the tenant's API key and any other value
    the driver holds that must stay secret); a hit refuses the call. A script must print
    no secret and never the pool hash (it holds the pod token): print counts, ids, times.
    """

    def __init__(
        self,
        project: str,
        *,
        runner: Runner = run_process,
        service: str = "poolmgr",
        container_id: str | None = None,
    ) -> None:
        self.project = project
        self.service = service
        self.runner = runner
        self._cid = container_id
        self.forbidden: set[str] = set()

    def _run(self, argv: Sequence[str], stdin: str | None = None, timeout: float = 600) -> str:
        for a in argv:
            if any(s and s in a for s in self.forbidden):
                raise AcceptanceError(f"refused: a secret in the argv of docker {argv[0]}")
        code, out, err = self.runner(["docker", *argv], stdin, timeout)
        if code != 0:
            raise AcceptanceError(f"docker {' '.join(argv[:3])}: exit {code}: {err[-500:]}")
        return out

    def container(self) -> str:
        if self._cid is None:
            out = self._run(
                [
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=com.docker.compose.project={self.project}",
                    "--filter",
                    f"label=com.docker.compose.service={self.service}",
                ]
            ).split()
            if len(out) != 1:
                raise AcceptanceError(f"compose service {self.service} of {self.project}: {out}")
            self._cid = out[0]
        return self._cid

    def forget(self) -> None:
        """Look the container up again on the next call: `loom-deploy apply` recreates the
        manager's container (C19's runbook steps), so a cached id goes stale."""
        self._cid = None

    def _exec(
        self, build: Callable[[str], list[str]], stdin: str | None = None, timeout: float = 600
    ) -> str:
        """`docker exec` in the container; when the cached id names a container that is
        gone (recreated since), look it up once more and retry."""
        cached = self._cid is not None
        try:
            return self._run(build(self.container()), stdin=stdin, timeout=timeout)
        except AcceptanceError as e:
            if not cached or "No such container" not in str(e):
                raise
        self.forget()
        return self._run(build(self.container()), stdin=stdin, timeout=timeout)

    def cli(self, *args: str, timeout: float = 120) -> str:
        return self._exec(lambda cid: ["exec", cid, "loom-poolmgr", *args], timeout=timeout)

    def script(self, source: str, *args: str, data: Any = None, timeout: float = 600) -> str:
        program = with_data(source, data)
        return self._exec(
            lambda cid: ["exec", "-i", cid, "python", "-", *args], stdin=program, timeout=timeout
        )

    def module(self, name: str, *args: str, data: Any = None, timeout: float = 600) -> str:
        source = (Path(__file__).parent / f"{name}.py").read_text()
        return self.script(source, *args, data=data, timeout=timeout)

    def cat(self, path: str) -> str:
        """A file in the container that holds no secret (the serving file, a log size is
        not this: logs go through a counting script)."""
        return self._exec(lambda cid: ["exec", cid, "cat", path], timeout=60)

    def printenv_set(self, *names: str) -> dict[str, bool]:
        """Which of these environment variables are set (non-empty) in the container;
        their values never leave it."""
        out = self.module("m4_pod_ops", "env-set", data=list(names))
        got: dict[str, bool] = json.loads(out)
        return got

    def stop(self) -> None:
        self._run(["stop", self.container()], timeout=120)

    def start(self) -> None:
        self._run(["start", self.container()], timeout=120)


# ---------------------------------------------------------------------------- the box


class Platform(Protocol):
    """The box state the stop rules read and write; `ComposePlatform` in a session, a
    fake in tests."""

    def pod_rows(self, model: str | None = None) -> list[PodRow]:
        """`serving_pods` rows (one model's, or all), oldest first."""
        ...

    def pool(self, model: str) -> dict[str, Any]:
        """`loom:pool:<model>` as `acceptance.pool_of` reads it (`{}` when absent)."""
        ...

    def delete_wake(self, model: str) -> None:
        """Delete `loom:pool:<model>:wake` (`loom_platform/pool.py:35`)."""
        ...

    def orgs_with_live_keys(self) -> list[tuple[str, str]]:
        """(org id, org name) of every org holding an unrevoked API key."""
        ...


class ComposePlatform:
    def __init__(self, db: Any, redis_client: Any) -> None:
        self.db = db  # acceptance.Db
        self.redis = redis_client

    def pod_rows(self, model: str | None = None) -> list[PodRow]:
        sql = f"SELECT {POD_COLUMNS} FROM serving_pods"
        rows = (
            self.db.rows(sql + " WHERE model_id = %s ORDER BY created_at", model)
            if model is not None
            else self.db.rows(sql + " ORDER BY created_at")
        )
        return [pod_row(r) for r in rows]

    def pool(self, model: str) -> dict[str, Any]:
        from loom_devstack.acceptance import pool_of

        return pool_of(self.redis, model)

    def delete_wake(self, model: str) -> None:
        self.redis.delete(f"loom:pool:{model}:wake")

    def orgs_with_live_keys(self) -> list[tuple[str, str]]:
        rows = self.db.rows(
            "SELECT DISTINCT o.id::text, o.name FROM orgs o JOIN api_keys k ON k.org_id = o.id"
            " WHERE k.revoked_at IS NULL ORDER BY 1"
        )
        return [(str(a), str(b)) for a, b in rows]


# ---------------------------------------------------------------------------- the trickle


class Trickle:
    """§3: between steps, one short canaried request a minute, so a pause never reaches
    `idle_stop_s`. Paused in counter windows (C4, C5a, C5b: `with ctx.trickle.paused()`);
    `stop()` ends it for good (C6 on the 70B, C15, every exit path).

    `tick()` sends when a minute has passed since the last request and it is neither
    paused nor stopped; the thread `start()` starts calls it every second. Tests call
    `tick()` with a fake clock.
    """

    def __init__(
        self, send: Callable[[], None], clock: Clock, every_s: float = TRICKLE_EVERY_S
    ) -> None:
        self._send = send
        self.clock = clock
        self.every_s = every_s
        self._lock = threading.Lock()
        self._paused = 0
        self._stopped = threading.Event()
        self._last = -math.inf
        self._thread: threading.Thread | None = None
        self.sent = 0
        self.errors: list[str] = []

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused > 0

    @contextlib.contextmanager
    def paused(self) -> Iterator[None]:
        with self._lock:
            self._paused += 1
        try:
            yield
        finally:
            with self._lock:
                self._paused -= 1
                # The minute restarts after a window: a request right at its end would
                # land in the next counter read.
                self._last = self.clock.monotonic()

    def tick(self) -> bool:
        """Send one request if one is due; True when it sent."""
        with self._lock:
            if self._stopped.is_set() or self._paused:
                return False
            now = self.clock.monotonic()
            if now - self._last < self.every_s:
                return False
            self._last = now
        try:
            self._send()
            self.sent += 1
        except Exception as e:  # a trickle failure is recorded, never fatal
            self.errors.append(f"{type(e).__name__}: {e}"[:300])
        return True

    def start(self) -> None:
        def loop() -> None:
            while not self._stopped.wait(1.0):
                self.tick()

        self._thread = threading.Thread(target=loop, name="m4-trickle", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=30)


# ---------------------------------------------------------------------------- the report


class M4Report(Report):
    """M1's `Report` plus M4's session record (§4 "Every item writes its numbers to the
    JSON report"). Never holds a secret: items put counts, ids, times and sizes in
    `numbers`, never log text, keys, tokens or the pool hash."""

    def __init__(self, phase: str, model: str) -> None:
        super().__init__()
        self.phase = phase
        self.model = model
        self.release: str | None = None
        self.steps: list[dict[str, Any]] = []
        self.budget: list[dict[str, Any]] = []
        self.manual: list[dict[str, Any]] = []
        self.stop: dict[str, Any] | None = None
        self.stopping: dict[str, Any] | None = None
        self.session: dict[str, Any] = {}

    @property
    def passed(self) -> bool:
        """Every item PASS or NOT RUN, at least one item, and no stop."""
        ok = all(i.status in ("PASS", "NOT RUN") for i in self.items)
        return ok and bool(self.items) and self.stop is None

    def to_json(self) -> dict[str, Any]:
        doc = super().to_json()
        doc.update(
            driver="loom-m4-acceptance",
            phase=self.phase,
            model=self.model,
            release=self.release,
            cap_usd=str(M4_CAP_USD),
            cap_reason=M4_CAP_REASON,
            steps=self.steps,
            budget=self.budget,
            manual=self.manual,
            stop=self.stop,
            stopping=self.stopping,
            session=self.session,
            passed=self.passed,
        )
        return doc


# ---------------------------------------------------------------------------- the context


@dataclass
class Tenant:
    """The test tenant (as M2's `_tenant`, §5): `key` is secret and never printed."""

    org_id: str
    key: str


@dataclass
class Lead:
    """Given to a companion (an item overlapped with C10, §3): `done` is set when the lead
    item ends; a standalone companion (its lead not selected) gets `standalone=True` and
    a `done` that is never set, and returns once it has what it needs."""

    item: str
    done: threading.Event = field(default_factory=threading.Event)
    standalone: bool = False


@dataclass
class SessionCtx:
    """Everything an item needs. Built by `m4_acceptance`; tests build it with fakes.

    Read-only for items unless noted: phase, model, args, clock, timing, stack, db, redis,
    platform, poolmgr, serving, rehearsal, other_ip, c3_csr, acceptance_dir,
    manual_timeout_s, c5b_enabled. Items write: `shared` (documented keys, below), their
    own `ItemResult`, `report.canaries` (through `canary()`).

    `shared` keys (writer -> readers):
      "wake": {"status", "code", "retry_after_s", "at"} (driver -> C1, C7)
      "c1_calls": list of acceptance.Call (C1 -> C4)
      "c1_repeat": (first, second) request ids of C1's repeated chat prompt (C1 -> C4)
      "c1_stream_usage": per streamed call, chunk counts with and without usage (C1 -> C4)
      "c10_substrings": list[str], 20 distinctive 40-character substrings (C10 -> C12)
      "c10_windows": list of (start, end) aware UTC datetimes of C10's measured windows
                     (C10 -> C8, C9)
      "c10_rtt": per window, the gateway's RTT histogram deltas by replica (C10 -> C8)
      "pod_engine_log_bytes": {"pod_id", "bytes"} of engine.log (C13 -> C12)
      "c1_window", "c10_window": (start, end) of the item (driver, from `windows`)
      "c6_replacement": PodRow of the replacement (C6 -> C15, 8B)
      "c5b": {"cut_fired": bool, "bytes_at_cut": int, ...} (C5b -> the report's gate)
    """

    phase: str
    model: str
    args: Any
    report: M4Report
    clock: Clock
    platform: Platform
    poolmgr: PoolmgrExec
    acceptance_dir: Path = ACCEPTANCE_DIR
    timing: Timing = field(default_factory=Timing)
    serving: Any = None  # loom_platform.serving.ServingConfig, read from the poolmgr container
    stack: Any = None  # acceptance.Stack: the public URLs (gateway = https://api.<domain>/v1)
    db: Any = None  # acceptance.Db
    redis: Any = None  # redis.Redis
    http: Any = None  # httpx.Client on the public gateway URL with the tenant's key
    tenant: Tenant | None = None
    trickle: Trickle | None = None
    rehearsal: bool = False
    other_ip: str | None = None
    c3_csr: str | None = None  # base64 DER/PEM CSR from the laptop (public)
    c5b_enabled: bool = False
    c5b_gate: dict[str, Any] = field(default_factory=dict)
    manual_timeout_s: float = MANUAL_TIMEOUT_S
    start: M4Start = field(default_factory=M4Start)
    results: dict[str, ItemResult] = field(default_factory=dict)
    shared: dict[str, Any] = field(default_factory=dict)
    windows: dict[str, tuple[dt.datetime, dt.datetime]] = field(default_factory=dict)
    first_create_at: dt.datetime | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    stop_signal: str | None = None
    stopping: bool = False

    # -- the stop rules every loop goes through

    def checkpoint(self) -> None:
        """Raise when the session must end: a signal arrived (`StopRequested`), or the
        time box from the first create has passed (`SessionStop('time_box')`). Items call
        it (or `sleep`) in every loop."""
        if self.stopping:
            return
        if self.stop_event.is_set():
            raise StopRequested(self.stop_signal or "stop")
        if self.first_create_at is not None:
            elapsed = (self.clock.now() - self.first_create_at).total_seconds()
            box = TIME_BOX_S[self.phase]
            if elapsed > box:
                raise SessionStop(
                    "time_box", f"{elapsed:.0f} s since the first create > {box:.0f} s"
                )

    def sleep(self, seconds: float) -> None:
        self.checkpoint()
        self.clock.sleep(seconds)
        self.checkpoint()

    def canary(self) -> str:
        """A fresh prompt marker, registered for C12's scans."""
        c = f"m4canary{secrets.token_hex(8)}"
        self.report.canaries.add(c)
        return c

    # -- serving_pods and the pool

    def rows(self, model: str | None = None) -> list[PodRow]:
        return self.platform.pod_rows(model)

    def live_rows(self, model: str | None = None) -> list[PodRow]:
        return [r for r in self.platform.pod_rows(model) if r.live]

    def ready_replica(self, model: str | None = None) -> dict[str, Any] | None:
        """The model's first ready replica in its pool hash (holds the pod token: never
        print or record it whole; use its `id`)."""
        pool = self.platform.pool(model or self.model)
        if pool.get("state") == "ready" and pool.get("replicas"):
            rep: dict[str, Any] = pool["replicas"][0]
            return rep
        return None

    def ready_pod(self) -> PodRow:
        """The `serving_pods` row of the model's ready replica."""
        rep = self.ready_replica()
        if rep is None:
            raise AcceptanceError(f"{self.model} has no ready replica")
        for r in self.rows(self.model):
            if r.pod_id == rep["id"] or r.pod_name == rep["id"]:
                return r
        raise AcceptanceError(f"no serving_pods row for the ready replica {rep['id']}")

    def note_first_create(self, rows: Sequence[PodRow]) -> None:
        if self.first_create_at is None and rows:
            self.first_create_at = min(r.created_at for r in rows)
            self.report.session["first_create_at"] = self.first_create_at.isoformat()

    # -- §3 budget

    def budget_verdict(
        self, label: str, planned_s: float, *, creates: bool = False
    ) -> BudgetVerdict:
        now = self.clock.now()
        rows = self.rows()
        to_date = m4_to_date_micros(
            rows, started_at=self.start.started_at, smoke_micros=self.start.smoke_micros, now=now
        )
        smoke_ran = self.start.fp8_smoke_usd is not None
        create = usd_micros(PRICE_CEILING_USD_PER_H[self.phase]) if creates else 0
        need = step_need_micros(
            [r for r in rows if r.live],
            planned_s,
            self.timing.lease_ttl_s,
            create_per_hr_micros=create,
        )
        return BudgetVerdict(
            label, to_date, need, open_cap_micros(to_date, smoke_ran=smoke_ran), smoke_ran
        )

    def require_budget(self, label: str, planned_s: float, *, creates: bool = False) -> None:
        """§3 "Before each step" (and before an item's re-run, e.g. C10's): raise
        `SessionStop('budget')` when the live pods for the step's planned length plus
        `lease_ttl_s` would not fit in M4's open cap."""
        v = self.budget_verdict(label, planned_s, creates=creates)
        self.report.budget.append(v.to_json())
        if not v.ok:
            raise SessionStop(
                "budget",
                f"{label}: M4-to-date ${usd(v.to_date_micros)} + need ${usd(v.need_micros)}"
                f" > cap ${M4_CAP_USD}"
                + ("" if v.smoke_ran else f" less the FP8 smoke's ${FP8_SMOKE_CAP_USD}"),
            )

    # -- MANUAL steps

    def manual_path(self, name: str) -> Path:
        return self.acceptance_dir / "manual" / f"{self.phase}-{name}.json"

    def manual(self, name: str, prompt: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        """A MANUAL step (§3: at most `--manual-timeout-s`, 300 s in paid sessions): print
        what the operator must do and the file that answers it, then poll every 2 s for
        `<acceptance dir>/manual/<phase>-<name>.json` (a JSON object the operator writes
        on the box). Returns it; raises `NotRun` on timeout (the item is recorded as not
        run and the session goes on)."""
        timeout = self.manual_timeout_s if timeout_s is None else timeout_s
        path = self.manual_path(name)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()  # a stale answer from an earlier run never counts
        entry: dict[str, Any] = {"name": name, "prompt": prompt, "answered": False}
        self.report.manual.append(entry)
        say(f"   MANUAL {name}: {prompt}")
        say(f"   answer by writing a JSON object to {path} (waiting up to {timeout:.0f} s)")
        t0 = self.clock.monotonic()
        while True:
            if path.is_file():
                try:
                    doc = json.loads(path.read_text())
                except json.JSONDecodeError:
                    doc = None  # half written: read it again
                if isinstance(doc, dict):
                    entry.update(answered=True, after_s=round(self.clock.monotonic() - t0, 1))
                    path.unlink()
                    return doc
            if self.clock.monotonic() - t0 >= timeout:
                raise NotRun(f"MANUAL {name}: no answer within {timeout:.0f} s")
            self.sleep(2)

    # -- waiting for a pod (§3)

    def abandon_warm(self, model: str | None = None) -> None:
        """Stop warming: delete the wake key and `loom-poolmgr stop` (§3)."""
        m = model or self.model
        self.platform.delete_wake(m)
        self.poolmgr.cli("stop", m)

    def wait_ready(self, *, not_pod: str | None = None, warm: bool = True) -> float:
        """Wait until the model's pool is ready (with a replica other than `not_pod`),
        keeping a wake alive (`loom-poolmgr warm` every 15 s, as `ensure_ready`), and
        apply §3's rules while waiting, polling `serving_pods` every second:

        - a `failed` row, or a `terminated` one not for `no_capacity`, created since the
          wait began: stop warming, delete the wake key, `loom-poolmgr stop`, raise
          `SessionStop('bootstrap_failed')`; a hold (crash_loop, spend_cap,
          price_too_high, not_configured) likewise (`'hold'`);
        - a live row older than `bootstrap_timeout_s`: the same, `'bootstrap_timeout'`;
        - no live row (RunPod refused the creates: no capacity costs nothing) for 30 min:
          the same, `'no_capacity'`.

        Returns the seconds it took."""
        model = self.model
        t0 = self.clock.monotonic()
        before = {r.id for r in self.rows(model)}
        last_warm = -math.inf
        no_live_since: float | None = None
        while True:
            self.checkpoint()
            rows = [r for r in self.rows(model) if r.id not in before]
            self.note_first_create(rows)
            rep = self.ready_replica()
            if rep is not None and rep.get("id") != not_pod:
                self.report.session.setdefault("creates", 0)
                self.report.session["creates"] += len(rows)
                return self.clock.monotonic() - t0
            failed = [
                r
                for r in rows
                if r.state == "failed" or (r.state == "terminated" and r.failure != "no_capacity")
            ]
            if failed:
                self.abandon_warm()
                raise SessionStop(
                    "bootstrap_failed",
                    f"{model}: pod {failed[0].pod_id or failed[0].pod_name} {failed[0].state}"
                    f" ({failed[0].failure})",
                )
            pool = self.platform.pool(model)
            if pool.get("state") == "unavailable" and pool.get("reason") in HOLD_REASONS:
                self.abandon_warm()
                raise SessionStop("hold", f"{model}: unavailable ({pool.get('reason')})")
            live = [r for r in rows if r.live]
            now_m = self.clock.monotonic()
            if live:
                no_live_since = None
                age = (self.clock.now() - min(r.created_at for r in live)).total_seconds()
                if age > self.timing.bootstrap_timeout_s:
                    self.abandon_warm()
                    raise SessionStop(
                        "bootstrap_timeout",
                        f"{model}: not ready {age:.0f} s after its create"
                        f" (bootstrap_timeout_s {self.timing.bootstrap_timeout_s:.0f})",
                    )
            else:
                if no_live_since is None:
                    no_live_since = now_m
                if now_m - no_live_since >= NO_CAPACITY_WAIT_S:
                    self.abandon_warm()
                    raise SessionStop(
                        "no_capacity",
                        f"{model}: no pod for {NO_CAPACITY_WAIT_S:.0f} s"
                        f" (pool {pool.get('state')} {pool.get('reason')})",
                    )
            if warm and now_m - last_warm >= WARM_EVERY_S:
                self.poolmgr.cli("warm", model)
                last_warm = now_m
            self.sleep(POLL_S)

    # -- stopping (every exit path, §3)

    def stop_and_wait(self, reason: str) -> dict[str, Any]:
        """Stop the model (and any other with a live pod), wait for no live pod; after
        `drain_max_s` + 2 x `reconcile_every_s` (630 s) terminate what is left with
        `RunpodApi.terminate_pod` from the poolmgr container (`m4_pod_ops terminate`) and
        report it. Never raises: it is the last thing every exit path does."""
        self.stopping = True
        out: dict[str, Any] = {"reason": reason, "fallback_terminated": [], "errors": []}
        if self.trickle is not None:
            self.trickle.stop()
        t0 = self.clock.monotonic()
        try:
            models = {self.model} | {r.model_id for r in self.live_rows()}
        except Exception as e:
            models = {self.model}
            out["errors"].append(f"rows: {type(e).__name__}: {e}"[:300])
        for m in sorted(models):
            try:
                self.abandon_warm(m)
            except Exception as e:
                out["errors"].append(f"stop {m}: {type(e).__name__}: {e}"[:300])

        def live() -> list[PodRow]:
            try:
                return self.live_rows()
            except Exception as e:
                out["errors"].append(f"rows: {type(e).__name__}: {e}"[:300])
                return []

        left = live()
        while left and self.clock.monotonic() - t0 < self.timing.stop_fallback_s:
            self.clock.sleep(POLL_S)
            left = live()
        if left:
            if self.rehearsal:
                out["errors"].append("pods still live; no RunPod fallback on the mock backend")
            for r in left:
                if not r.pod_id or self.rehearsal:
                    continue
                try:
                    self.poolmgr.module("m4_pod_ops", "terminate", r.pod_id)
                    out["fallback_terminated"].append(r.pod_id)
                except Exception as e:
                    out["errors"].append(f"terminate {r.pod_id}: {type(e).__name__}: {e}"[:300])
            t1 = self.clock.monotonic()
            while left and self.clock.monotonic() - t1 < FALLBACK_SETTLE_S:
                self.clock.sleep(POLL_S)
                left = live()
        out["stopped_after_s"] = round(self.clock.monotonic() - t0, 1)
        out["still_live"] = [r.pod_id or r.pod_name for r in left]
        if out["fallback_terminated"]:
            say(f"   fallback: terminated {out['fallback_terminated']} from the poolmgr container")
        return out
