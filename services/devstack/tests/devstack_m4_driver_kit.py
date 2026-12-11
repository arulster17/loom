"""Fakes for `loom-m4-acceptance`'s tests (docs/phase1-m4-spec.md §7 "Tests": offline,
deterministic, no RunPod): a clock that moves only when slept on, the box's
`serving_pods` and pool hashes in memory, a docker runner that answers the poolmgr
container's commands, and `make_ctx` that wires them into a `SessionCtx`.

Not a test module (no `test_` prefix). The item modules' tests reuse it:

    ctx, k = make_ctx(tmp_path, phase="8b")
    k.platform.add_row("pod1", ready=True)          # a live, ready pod at the ratio price
    k.runner.scripts["list-pods"] = lambda args, stdin: "[]"
    k.clock.on_sleep.append(lambda t: ...)          # move the box along with time
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from loom_devstack.m4_session import (
    MODEL_OF,
    M4Report,
    M4Start,
    PodRow,
    PoolmgrExec,
    SessionCtx,
    Timing,
)

T0 = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)
PRICE_8B = 1_160_000  # $1.16/h, the 8B's ratio price (spec §6)
PRICE_70B = 9_240_000  # $9.24/h, the 70B's ratio price (spec §6; $8.42 before 2026-12-11)


class FakeClock:
    """`now()` and `monotonic()` move only in `sleep`, which then calls `on_sleep` hooks
    with the new monotonic time (the box's fakes move with it)."""

    def __init__(self, start: dt.datetime = T0) -> None:
        self.start = start
        self.t = 0.0
        self.on_sleep: list[Callable[[float], None]] = []
        self.slept = 0

    def now(self) -> dt.datetime:
        return self.start + dt.timedelta(seconds=self.t)

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        self.slept += 1
        for hook in list(self.on_sleep):
            hook(self.t)


class FakePlatform:
    """`serving_pods` rows, pool hashes, deleted wake keys and orgs with live keys.
    `read_error` (an exception) makes every `pod_rows` read raise it, as a broken
    connection does; `reconnects` counts `reconnect()` calls."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.rows: list[PodRow] = []
        self.pools: dict[str, dict[str, Any]] = {}
        self.wakes_deleted: list[str] = []
        self.orgs: list[tuple[str, str]] = []
        self.read_error: Exception | None = None
        self.reconnects = 0

    def pod_rows(self, model: str | None = None) -> list[PodRow]:
        if self.read_error is not None:
            raise self.read_error
        return [r for r in self.rows if model is None or r.model_id == model]

    def reconnect(self) -> None:
        self.reconnects += 1

    def pool(self, model: str) -> dict[str, Any]:
        return dict(self.pools.get(model, {}))

    def delete_wake(self, model: str) -> None:
        self.wakes_deleted.append(model)

    def orgs_with_live_keys(self) -> list[tuple[str, str]]:
        return list(self.orgs)

    # -- helpers

    def add_row(
        self,
        pod_id: str,
        *,
        model: str = MODEL_OF["8b"],
        state: str = "bootstrapping",
        price: int | None = PRICE_8B,
        created_at: dt.datetime | None = None,
        ready: bool = False,
        **over: Any,
    ) -> PodRow:
        row = PodRow(
            id=f"row-{pod_id}",
            model_id=model,
            state="ready" if ready else state,
            created_at=created_at or self.clock.now(),
            pod_id=pod_id,
            pod_name=f"loom-serve-{pod_id}",
            cost_per_hr_micros=price,
            **over,
        )
        self.rows.append(row)
        if ready:
            self.set_ready(model, pod_id)
        return row

    def set_ready(self, model: str, pod_id: str) -> None:
        self.pools[model] = {
            "state": "ready",
            "replicas": [
                {"id": pod_id, "url": "https://198.51.100.7:40001", "server_name": pod_id}
            ],
        }

    def update(self, pod_id: str, **fields: Any) -> None:
        self.rows = [replace(r, **fields) if r.pod_id == pod_id else r for r in self.rows]

    def terminate_all(self, by: str = "manager") -> None:
        now = self.clock.now()
        self.rows = [
            replace(r, state="terminated", terminated_at=now, terminated_by=by) if r.live else r
            for r in self.rows
        ]
        for model in list(self.pools):
            self.pools[model] = {"state": "cold", "replicas": []}


@dataclass
class FakeRunner:
    """The `docker` command line as `PoolmgrExec` runs it. `cli_hooks` get the
    `loom-poolmgr` argv; `scripts` map a piped script's first argument (`preflight`,
    `list-pods`, `terminate`, ...) to a function of (args, stdin) returning stdout."""

    calls: list[list[str]] = field(default_factory=list)
    stdins: list[str | None] = field(default_factory=list)
    cli: list[list[str]] = field(default_factory=list)
    cli_hooks: list[Callable[[list[str]], None]] = field(default_factory=list)
    scripts: dict[str, Callable[[list[str], str], str]] = field(default_factory=dict)
    script_calls: list[list[str]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)

    def __call__(
        self, argv: Sequence[str], stdin: str | None, timeout: float
    ) -> tuple[int, str, str]:
        argv = list(argv)
        self.calls.append(argv)
        self.stdins.append(stdin)
        assert argv[0] == "docker"
        sub = argv[1]
        if sub == "ps":
            return 0, "cid-poolmgr\n", ""
        if sub in ("stop", "start"):
            return 0, argv[2] + "\n", ""
        if sub == "exec" and argv[2] == "-i":
            assert argv[4:6] == ["python", "-"], argv
            args = argv[6:]
            self.script_calls.append(args)
            fn = self.scripts.get(args[0] if args else "")
            if fn is None:
                return 1, "", f"no fake for script {args}"
            return 0, fn(args, stdin or ""), ""
        if sub == "exec" and argv[3] == "loom-poolmgr":
            self.cli.append(argv[4:])
            for hook in list(self.cli_hooks):
                hook(argv[4:])
            return 0, f"{' '.join(argv[4:])} queued\n", ""
        if sub == "exec" and argv[3] == "cat":
            if argv[4] in self.files:
                return 0, self.files[argv[4]], ""
            return 1, "", "no such file"
        return 1, "", f"unexpected docker call {argv}"

    def cli_count(self, *prefix: str) -> int:
        return sum(1 for c in self.cli if c[: len(prefix)] == list(prefix))


@dataclass
class Kit:
    clock: FakeClock
    platform: FakePlatform
    runner: FakeRunner


def box_args(tmp_path: Path, **over: Any) -> argparse.Namespace:
    """The arguments `box_ctx` would parse, pointed at `tmp_path`."""
    acc = tmp_path / "acceptance"
    values: dict[str, Any] = {
        "command": "run",
        "phase": "8b",
        "domain": "example.test",
        "release": "a" * 40,
        "release_json": None,
        "elastic_ip": "44.212.10.20",
        "project": "loom",
        "database_url": None,
        "redis_url": None,
        "gateway_metrics": "http://gateway:9100/metrics",
        "acceptance_dir": str(acc),
        "requests_dir": str(acc / "requests"),
        "lab_root": str(tmp_path / "app"),
        "json": None,
        "manual_timeout_s": 300.0,
        "only": None,
        "other_ip": "203.0.114.9",
        "c3_csr": None,
        "fp8_smoke": None,
        "fp8_smoke_usd": None,
        "fp8_smoke_record": None,
        "selected": (),
    }
    values.update(over)
    return argparse.Namespace(**values)


def make_ctx(
    tmp_path: Path,
    *,
    phase: str = "8b",
    timing: Timing | None = None,
    start: M4Start | None = None,
    **args: Any,
) -> tuple[SessionCtx, Kit]:
    """A `SessionCtx` on the fakes; `args` override `box_args`."""
    clock = FakeClock()
    platform = FakePlatform(clock)
    runner = FakeRunner()

    def stop_hook(argv: list[str]) -> None:  # by default the manager stops at once
        if argv[:1] == ["stop"]:
            platform.terminate_all()

    runner.cli_hooks.append(stop_hook)
    ns = box_args(tmp_path, phase=phase, **args)
    model = MODEL_OF.get(phase, MODEL_OF["8b"])
    ctx = SessionCtx(
        phase=phase,
        model=model,
        args=ns,
        report=M4Report(phase, model),
        clock=clock,
        platform=platform,
        poolmgr=PoolmgrExec("loom", runner=runner),
        acceptance_dir=Path(ns.acceptance_dir),
        timing=timing or Timing(),
        rehearsal=phase == "rehearse",
        other_ip=ns.other_ip,
        manual_timeout_s=ns.manual_timeout_s,
        start=start or M4Start(),
    )
    return ctx, Kit(clock, platform, runner)


def answer_manual(
    ctx: SessionCtx, clock: FakeClock, name: str, doc: dict[str, Any], at: float
) -> None:
    """Write the operator's answer to MANUAL step `name` once the clock reaches `at`."""
    path = ctx.manual_path(name)

    def hook(t: float) -> None:
        if t >= at and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(doc))
            clock.on_sleep.remove(hook)

    clock.on_sleep.append(hook)
