"""The acceptance drivers' admin commands and the gateway's pool cache
(`loom_devstack.acceptance`: `poolmgr_applied`, `stop_model`, `wait_gateway_pool_cache`;
`loom_devstack.m2_acceptance.M2.unavailable_503`).

`loom-poolmgr stop|reset|drain|rekey|local-capacity` only queue a command; the manager
applies it on its next tick. CI run 48422084338 (M2 alone on a fresh stack) failed
`cold_wake_ready` because `stop_model` returned while its stop was still queued (the
model was already cold), and `no_capacity` because its second request came 0.5 s after
the first and the gateway answered from that request's cached pool. These tests drive
the helpers against fakes of the manager's queue and tick count, and of the gateway's
cache, on a fake clock: each fails on the old helpers."""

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
    `end_unpopped` ends a tick that started before the command was queued."""

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps
        self.queue: list[tuple[str, ...]] = []
        self.popped: list[tuple[str, ...]] = []
        self.applied: list[tuple[str, ...]] = []
        self.ticks = 0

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
        else:
            assert action == "idle", action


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
NO_CAPACITY = {"state": "unavailable", "reason": "no_capacity", "retry_after_s": "30"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(acceptance, "time", c)
    monkeypatch.setattr(m2_acceptance, "time", c)
    return c


def wire(monkeypatch: pytest.MonkeyPatch, clock: Clock, steps: list[str]) -> Manager:
    manager = Manager(steps)
    clock.on_sleep.append(manager.step)
    monkeypatch.setattr(acceptance, "poolmgr", manager.cli)
    monkeypatch.setattr(acceptance, "poolmgr_ticks", lambda stack: manager.ticks)
    return manager


def test_stop_model_on_a_cold_model_returns_only_after_the_stop_was_applied(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The fresh-stack case: pods 0 and the pool cold before the stop is applied. The old
    `stop_model` returned at once, with the stop still queued."""
    manager = wire(monkeypatch, clock, ["idle"] * 40 + ["pop", "apply", "end"])
    r = Redis(manager, COLD)
    acceptance.stop_model(STACK, r, Db(), MODEL)  # type: ignore[arg-type]
    assert manager.applied == [("stop", MODEL)]
    assert not manager.queue and not manager.popped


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
    old driver's second request got the first one's cached `cold`."""
    manager = Manager([])
    r = Redis(manager, COLD)
    gateway = Gateway(clock, r)
    acc = M2.__new__(M2)
    acc.model = MODEL
    acc.redis = r  # type: ignore[assignment]
    acc.post = gateway.post  # type: ignore[method-assign]
    res = ItemResult("no_capacity", "t")
    acc.unavailable_503(res, "no_capacity")
    assert res.numbers["pool_reason"] == "no_capacity"
    assert "no GPU capacity" in res.numbers["message"]
    assert res.numbers["retry_after_s"] == 30
