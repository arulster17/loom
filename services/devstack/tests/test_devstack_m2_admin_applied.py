"""The acceptance drivers' admin commands and the gateway's pool cache
(`loom_devstack.acceptance`: `poolmgr_applied`, `stop_model`, `wait_gateway_pool_cache`;
`loom_devstack.m2_acceptance.M2.unavailable_503`).

`loom-poolmgr stop|reset|drain|rekey|local-capacity` only queue a command; the manager
applies it on its next tick. CI run 48422084338 (M2 alone on a fresh stack) failed
`cold_wake_ready` because `stop_model` returned while its stop was still queued (the
model was already cold), and `no_capacity` because its second request came 0.5 s after
the first and the gateway answered from that request's cached pool. These tests drive
the helpers against fakes of the manager's queue, tick count and container start, and of
the gateway's cache, on a fake clock: each fails on the old helpers. Also here: a manager
restart during the wait fails it, and the checks whose cleanup is a queued command
(`no_capacity`, `spend_cap`) report their own error first when that cleanup fails too."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from prometheus_client import generate_latest

from loom_devstack import acceptance, m2_acceptance
from loom_devstack.acceptance import AcceptanceError, ItemResult, Stack
from loom_devstack.m2_acceptance import M2

MODEL = "qwen3-8b"
STACK = Stack("", "http://gw/v1", "", "", "", "loom-ci", "", "")


class Clock:
    """`time` as the helpers use it: every sleep advances the clock, then runs `on_sleep`."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.on_sleep: list[Callable[[], None]] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s
        for hook in self.on_sleep:
            hook()


class Manager:
    """The manager's admin path as a driver sees it: the queue in Redis and the count of
    ended ticks. One scripted step per driver sleep: `pop` takes every queued command (a
    tick's start), `apply` applies what was popped, `end` ends the tick (count + 1),
    `end_unpopped` ends a tick that started before the command was queued. `restart`: the
    manager restarts (count 0, a new start time) and what it popped is lost; `crash`:
    a tick pops the queue, then the manager restarts before applying it."""

    def __init__(self, steps: list[str], ticks: int = 0) -> None:
        self.steps = steps
        self.queue: list[tuple[str, ...]] = []
        self.popped: list[tuple[str, ...]] = []
        self.applied: list[tuple[str, ...]] = []
        self.ticks = ticks
        self.starts = 1

    def cli(self, stack: Stack, *args: str) -> str:
        assert stack is STACK
        self.queue.append(args)
        return f"{' '.join(args)} queued"

    def step(self) -> None:
        action = self.steps.pop(0) if self.steps else "idle"
        if action == "pop":
            self.popped += self.queue
            self.queue.clear()
        elif action == "apply":
            self.applied += self.popped
            self.popped = []
        elif action in ("end", "end_unpopped"):
            self.ticks += 1
        elif action in ("restart", "crash"):
            if action == "crash":
                self.queue.clear()
            self.popped = []
            self.ticks = 0
            self.starts += 1
        else:
            assert action == "idle", action

    def started(self, stack: Stack) -> str:
        assert stack is STACK
        return f"poolmgr-container start {self.starts}"


class Redis:
    """The keys the helpers read: the admin queue, the model's pool hash and wake key."""

    def __init__(self, manager: Manager, pool: dict[str, str]) -> None:
        self.manager = manager
        self.pool = pool
        self.wake = False

    def llen(self, key: str) -> int:
        assert key == "loom:poolmgr:admin"
        return len(self.manager.queue)

    def hgetall(self, key: str) -> dict[str, str]:
        assert key == f"loom:pool:{MODEL}"
        return dict(self.pool)

    def exists(self, key: str) -> int:
        assert key == f"loom:pool:{MODEL}:wake"
        return int(self.wake)


class Db:
    def one(self, sql: str, *args: Any) -> int:
        assert "serving_pods" in sql and args == (MODEL,)
        return 0  # no live pod: the model is already cold


COLD = {"state": "cold", "retry_after_s": "240", "replicas": "[]"}
# The manager pops the stop only after 40 of the driver's sleeps (a tick still to come).
FRESH_STACK_STOP = ["idle"] * 40 + ["pop", "apply", "end"]
NO_CAPACITY = {"state": "unavailable", "reason": "no_capacity", "retry_after_s": "30"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(acceptance, "time", c)
    monkeypatch.setattr(m2_acceptance, "time", c)
    return c


def wire(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, steps: list[str], ticks: int = 0
) -> Manager:
    manager = Manager(steps, ticks)
    clock.on_sleep.append(manager.step)
    monkeypatch.setattr(acceptance, "poolmgr", manager.cli)
    monkeypatch.setattr(acceptance, "poolmgr_ticks", lambda stack: manager.ticks)
    monkeypatch.setattr(acceptance, "poolmgr_started", manager.started)
    return manager


def old_stop_model(stack: Stack, r: Any, db: Any, model: str, timeout_s: float = 120) -> float:
    """`stop_model` as it was before PR #121 (6326e2a): it returned once the pool was
    cold and no pod was live, without waiting for its stop to be applied."""
    t0 = acceptance.time.monotonic()
    acceptance.poolmgr(stack, "stop", model)
    while acceptance.time.monotonic() - t0 < timeout_s:
        if acceptance.live_pods(db, model) == 0 and acceptance.pool_of(r, model).get("state") == (
            "cold"
        ):
            return acceptance.time.monotonic() - t0
        acceptance.time.sleep(1)
    raise AcceptanceError(f"{model}: not stopped within {timeout_s} s")


def test_stop_model_on_a_cold_model_returns_only_after_the_stop_was_applied(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The fresh-stack case: pods 0 and the pool cold before the stop is applied. The old
    `stop_model` returned at once, with the stop still queued."""
    manager = wire(monkeypatch, clock, list(FRESH_STACK_STOP))
    r = Redis(manager, COLD)
    acceptance.stop_model(STACK, r, Db(), MODEL)  # type: ignore[arg-type]
    assert stop_was_applied(manager)


def stop_was_applied(manager: Manager) -> bool:
    return manager.applied == [("stop", MODEL)] and not manager.queue and not manager.popped


def test_the_fresh_stack_check_catches_the_old_stop_model(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The test above fails on the old helper by its behaviour, not only by the missing
    `poolmgr_ticks`: the old `stop_model` returns with its stop still queued."""
    manager = wire(monkeypatch, clock, list(FRESH_STACK_STOP))
    old_stop_model(STACK, Redis(manager, COLD), Db(), MODEL)
    assert manager.queue == [("stop", MODEL)]
    assert not stop_was_applied(manager)


def test_stop_model_returns_once_the_gateway_can_see_the_cold_pool(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    manager = wire(monkeypatch, clock, ["pop", "apply", "end"])
    seen: list[float] = []
    real_pool_of = acceptance.pool_of

    def pool_of(r: Any, model: str) -> dict[str, Any]:
        seen.append(clock.now)
        return real_pool_of(r, model)

    monkeypatch.setattr(acceptance, "pool_of", pool_of)
    acceptance.stop_model(STACK, Redis(manager, COLD), Db(), MODEL)  # type: ignore[arg-type]
    assert clock.now >= seen[-1] + acceptance.GATEWAY_POOL_CACHE_MAX_S


def test_poolmgr_applied_waits_past_the_pop_until_the_tick_ends(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """Popped is not applied: the queue is empty from the tick's start, the command
    applied later in that tick. Returning on an empty queue alone would be early."""
    manager = wire(monkeypatch, clock, ["pop", "idle", "idle", "apply", "idle", "end"])
    r = Redis(manager, COLD)
    out = acceptance.poolmgr_applied(STACK, r, "local-capacity", "off")  # type: ignore[arg-type]
    assert out == "local-capacity off queued"
    assert manager.applied == [("local-capacity", "off")]


def test_poolmgr_applied_ignores_a_tick_that_ended_without_popping_it(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """A tick already past its admin commands when the CLI queued ends first: its count
    says nothing about the command (a count read before the CLI and one tick more would
    return here, before the apply)."""
    manager = wire(monkeypatch, clock, ["end_unpopped", "idle", "pop", "idle", "apply", "end"])
    r = Redis(manager, COLD)
    acceptance.poolmgr_applied(STACK, r, "reset", MODEL)  # type: ignore[arg-type]
    assert manager.applied == [("reset", MODEL)]


def test_poolmgr_applied_fails_when_no_tick_pops_the_command(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    manager = wire(monkeypatch, clock, [])
    with pytest.raises(AcceptanceError, match="still queued"):
        acceptance.poolmgr_applied(STACK, Redis(manager, COLD), "stop", MODEL)  # type: ignore[arg-type]
    assert manager.applied == []


def test_poolmgr_applied_fails_when_no_tick_ends_after_the_pop(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    manager = wire(monkeypatch, clock, ["pop"])
    with pytest.raises(AcceptanceError, match="no manager tick ended"):
        acceptance.poolmgr_applied(STACK, Redis(manager, COLD), "stop", MODEL)  # type: ignore[arg-type]


def test_poolmgr_applied_fails_at_once_when_the_count_falls(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The manager popped the command, then restarted before applying it: its count
    starts again from 0. The old helper waited on, and returned once the new manager's
    count had passed the read, with the command never applied."""
    steps = ["pop", "restart"] + ["end"] * 6
    manager = wire(monkeypatch, clock, steps, ticks=5)
    with pytest.raises(AcceptanceError, match=r"restarted .*\(tick count 0 after 5\)"):
        acceptance.poolmgr_applied(STACK, Redis(manager, COLD), "stop", MODEL)  # type: ignore[arg-type]
    assert manager.applied == []
    assert manager.steps == ["end"] * 6  # failed at the first read after the restart


def test_poolmgr_applied_fails_when_the_manager_restarted_before_the_read(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """A tick popped the command and the manager restarted before applying it, all
    before the queue was seen empty: the count read is the new manager's, and its next
    tick passes it. Only the container's start time shows the restart."""
    manager = wire(monkeypatch, clock, ["crash", "end"], ticks=5)
    with pytest.raises(AcceptanceError, match=r"restarted .* start 1'.* start 2'"):
        acceptance.poolmgr_applied(STACK, Redis(manager, COLD), "stop", MODEL)  # type: ignore[arg-type]
    assert manager.applied == []


def test_stop_model_keeps_its_one_budget(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    """The apply wait counts against stop_model's own timeout, not on top of it."""
    manager = wire(monkeypatch, clock, [])
    t0 = clock.now
    with pytest.raises(AcceptanceError, match="still queued"):
        acceptance.stop_model(STACK, Redis(manager, COLD), Db(), MODEL, timeout_s=20)  # type: ignore[arg-type]
    assert clock.now - t0 < 21


@pytest.mark.parametrize("args", [(), ("warm", MODEL), ("status",)])
def test_poolmgr_applied_refuses_a_command_the_manager_does_not_queue(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, args: tuple[str, ...]
) -> None:
    manager = wire(monkeypatch, clock, [])
    with pytest.raises(ValueError, match="not a queued admin command"):
        acceptance.poolmgr_applied(STACK, Redis(manager, COLD), *args)  # type: ignore[arg-type]
    assert manager.queue == []


def test_the_queued_commands_and_the_queue_are_the_managers() -> None:
    from loom_poolmgr.manager import ADMIN_QUEUE, push_admin

    assert acceptance.ADMIN_QUEUE == ADMIN_QUEUE

    class Pushed:
        def __init__(self) -> None:
            self.keys: list[str] = []

        async def rpush(self, key: str, value: str) -> None:
            self.keys.append(key)

    pushed = Pushed()
    for command in sorted(acceptance.QUEUED_COMMANDS):
        op = command.replace("-", "_")
        body = {"op": op, "model": MODEL, "pod_id": "p", "capacity": "on"}
        asyncio.run(push_admin(pushed, body))  # type: ignore[arg-type]
    assert pushed.keys == [ADMIN_QUEUE] * len(acceptance.QUEUED_COMMANDS)
    with pytest.raises(ValueError):
        asyncio.run(push_admin(pushed, {"op": "warm", "model": MODEL}))  # type: ignore[arg-type]


def test_reconcile_ticks_reads_the_managers_own_metrics() -> None:
    from loom_poolmgr.metrics import PoolmgrMetrics

    metrics = PoolmgrMetrics()
    assert acceptance.reconcile_ticks(generate_latest(metrics.registry).decode()) == 0
    metrics.reconcile.observe(0.01)
    metrics.reconcile.observe(0.02)
    assert acceptance.reconcile_ticks(generate_latest(metrics.registry).decode()) == 2
    with pytest.raises(AcceptanceError, match="carry no"):
        acceptance.reconcile_ticks("loom_poolmgr_reconcile_seconds_sum 0.03\n")


def test_the_cache_bound_is_the_gateways() -> None:
    from loom_gateway.settings import GatewaySettings
    from loom_poolmgr.manager import POOL_CACHE_TTL_S

    field = GatewaySettings.model_fields["pool_cache_ttl_s"]
    (most,) = [m.le for m in field.metadata if getattr(m, "le", None) is not None]
    assert most <= acceptance.GATEWAY_POOL_CACHE_MAX_S
    assert acceptance.GATEWAY_POOL_CACHE_MAX_S >= POOL_CACHE_TTL_S


class Gateway:
    """The gateway's pool cache (`loom_gateway.routing.Router.pool`): a read lives
    `ttl` from when it was made. The first 503 sets the wake; the manager's tick it wakes
    makes the pool `unavailable` / `no_capacity` at the driver's next sleep."""

    def __init__(self, clock: Clock, r: Redis, ttl: float = 1.0) -> None:
        self.clock, self.r, self.ttl = clock, r, ttl
        self.cached: tuple[float, dict[str, str]] | None = None
        clock.on_sleep.append(self.tick)

    def tick(self) -> None:
        if self.r.wake:
            self.r.pool = dict(NO_CAPACITY)

    def post(self, **_: Any) -> httpx.Response:
        now = self.clock.now
        if self.cached is not None and self.cached[0] > now:
            pool = self.cached[1]
        else:
            pool = dict(self.r.pool)
            self.cached = (now + self.ttl, pool)
        self.r.wake = True
        if pool["state"] == "unavailable":
            message = "no GPU capacity is available for it right now"
        else:
            message = "it is starting up"
        body = {"error": {"code": "model_unavailable", "message": message}}
        return httpx.Response(503, json=body, headers={"retry-after": pool["retry_after_s"]})


def test_unavailable_503_asks_the_gateway_only_once_its_cache_has_expired(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """CI run 48422084338: the pool said `no_capacity` 0.5 s after the first 503, and the
    old driver's second request got the first one's cached `cold`. The second request
    must wait the gateway's whole cache bound from when the driver saw the state: a
    read the gateway made just before that moment lives until then."""
    manager = Manager([])
    r = Redis(manager, COLD)
    gateway = Gateway(clock, r)
    posts: list[float] = []
    seen: list[tuple[float, str | None]] = []
    real_pool_of = m2_acceptance.pool_of

    def pool_of(redis: Any, model: str) -> dict[str, Any]:
        pool = real_pool_of(redis, model)
        seen.append((clock.now, pool.get("reason")))
        return pool

    def post(**body: Any) -> httpx.Response:
        posts.append(clock.now)
        return gateway.post(**body)

    monkeypatch.setattr(m2_acceptance, "pool_of", pool_of)
    acc = M2.__new__(M2)
    acc.model = MODEL
    acc.redis = r  # type: ignore[assignment]
    acc.post = post  # type: ignore[method-assign]
    res = ItemResult("no_capacity", "t")
    acc.unavailable_503(res, "no_capacity")
    assert res.numbers["pool_reason"] == "no_capacity"
    assert "no GPU capacity" in res.numbers["message"]
    assert res.numbers["retry_after_s"] == 30
    saw_state_at = next(t for t, reason in seen if reason == "no_capacity")
    assert len(posts) == 2
    assert posts[1] >= saw_state_at + acceptance.GATEWAY_POOL_CACHE_MAX_S


class Failing:
    """A stand-in for `poolmgr_applied` whose calls are recorded; `fail_on` raises."""

    def __init__(self, fail_on: tuple[str, ...]) -> None:
        self.fail_on = fail_on
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, stack: Stack, r: Any, *args: str, deadline: float | None = None) -> str:
        self.calls.append(args)
        if args == self.fail_on:
            raise AcceptanceError(f"loom-poolmgr {' '.join(args)}: popped, but no tick ended")
        return "queued"


class SpendDb:
    """The rows `spend_cap` reads and writes: a count of `serving_pods`, the alerts."""

    def __init__(self) -> None:
        self.pods = 3
        self.sql: list[str] = []
        self.conn = self

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql.append(sql)
        if sql.startswith("INSERT INTO serving_pods"):
            self.pods += 1
        elif sql.startswith("DELETE FROM serving_pods"):
            self.pods -= 1

    def one(self, sql: str, *args: Any) -> int:
        assert sql == "SELECT count(*) FROM serving_pods", sql
        return self.pods

    def rows(self, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        return []

    def close(self) -> None:
        pass


def run_one(
    monkeypatch: pytest.MonkeyPatch,
    check_name: str,
    reset_fails: tuple[str, ...],
    body_error: str | None,
) -> tuple[ItemResult, Failing, SpendDb]:
    """Run one M2 check through `m2_acceptance.run` with the manager's admin path, the
    stop and the gateway's 503 check faked; `body_error` makes the check's body fail."""
    applied = Failing(reset_fails)
    db = SpendDb()
    monkeypatch.setattr(m2_acceptance, "poolmgr_applied", applied)
    monkeypatch.setattr(m2_acceptance, "stop_model", lambda *a, **k: 0.0)
    monkeypatch.setattr(m2_acceptance, "live_pods", lambda db, model: 0)
    monkeypatch.setattr(m2_acceptance, "ensure_ready", lambda *a, **k: 0.0)
    acc = M2.__new__(M2)
    acc.stack, acc.model = STACK, MODEL
    acc.redis = object()  # type: ignore[assignment]
    acc.db = db  # type: ignore[assignment]
    acc.close = lambda: None  # type: ignore[method-assign]

    def unavailable_503(res: ItemResult, reason: str) -> None:
        if body_error is not None:
            raise AcceptanceError(body_error)

    acc.unavailable_503 = unavailable_503  # type: ignore[method-assign]
    monkeypatch.setattr(m2_acceptance, "M2", lambda stack, model: acc)
    monkeypatch.setattr(m2_acceptance, "say", lambda *a: None)
    report = acceptance.Report()
    m2_acceptance.run(STACK, MODEL, report, (check_name,))
    (res,) = report.items
    return res, applied, db


CLEANUPS = [
    ("no_capacity", ("local-capacity", "on")),
    ("spend_cap", ("reset", MODEL)),
]


@pytest.mark.parametrize(("check_name", "cleanup"), CLEANUPS)
def test_a_failed_check_reports_its_own_error_when_its_cleanup_fails_too(
    monkeypatch: pytest.MonkeyPatch, check_name: str, cleanup: tuple[str, ...]
) -> None:
    """The body fails, then the cleanup's `poolmgr_applied` times out too: the note must
    name the body's error first (a plain `finally:` reported only the cleanup's), keep
    the cleanup's after it, and the cleanup must still have been tried."""
    body = f"pool not unavailable / {check_name} within 60 s"
    res, applied, db = run_one(monkeypatch, check_name, cleanup, body)
    assert res.status == "FAIL"
    assert res.notes[0] == f"AcceptanceError: {body}"
    assert "the cleanup after it failed too" in res.notes[1]
    assert " ".join(cleanup) in res.notes[1]
    # The check's own cleanup, then the run loop's `local-capacity on` after any failure.
    assert applied.calls[-2:] == [cleanup, ("local-capacity", "on")]
    if check_name == "spend_cap":
        assert db.pods == 3  # the synthetic row was deleted
        assert db.sql[-1].startswith("DELETE FROM serving_pods")


@pytest.mark.parametrize(("check_name", "cleanup"), CLEANUPS)
def test_a_passing_body_still_fails_its_check_when_the_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch, check_name: str, cleanup: tuple[str, ...]
) -> None:
    res, applied, _ = run_one(monkeypatch, check_name, cleanup, None)
    assert res.status == "FAIL"
    assert res.notes[0].startswith("AcceptanceError: loom-poolmgr " + " ".join(cleanup))
    assert applied.calls[-2:] == [cleanup, ("local-capacity", "on")]
