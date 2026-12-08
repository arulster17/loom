"""The gateway with the manager in the loop (docs/phase1-m2-spec.md §13 items 20-22; §1
"What M1 already covers"; §7; §8 "Nothing else changes").

A real gateway app (`loom_gateway.app.create_app`, real Redis and Postgres, served by
uvicorn on a loopback port) routes to pods that a real `PoolManager` created and
published in `loom:pool:<model>`. The pods are `poolmgr_fakes`' fake serving pods: a real
`loom-podproxy` (mTLS with the certificate the manager issued, the token it delivered) in
front of the bench mock engine. Nothing here writes the pool hash but the manager: the
gateway sees exactly what the manager publishes.

The gateway's client certificate and pod CA are the ones `Pki.generate` writes next to
the manager's (`loom-gateway.{crt,key}`, `ca.crt`), as `loom-poolmgr issue-ca` does in
dev. Each test has model ids of its own (`unique_model_id`), so parallel tests never share
a pool hash, a wake key or a usage stream.

These need Linux (the gateway imports `fcntl`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg
import pytest
import uvicorn
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    PodBehaviour,
    bring_up,
    deployment,
    env_fixture,  # noqa: F401
    metric_value,
    proxy_get,
    serving_config,
    step,
    tick,
    unique_model_id,
    wait_until,
)
from redis.asyncio import Redis
from redis.asyncio.connection import Connection

from loom_bench.registry import Registry, load_registry
from loom_billing.consumer import UsageConsumer
from loom_gateway.app import Gateway, create_app
from loom_gateway.settings import GatewaySettings
from loom_platform.db import open_pool
from loom_platform.ledger import approve_org
from loom_platform.limiter import org_key
from loom_platform.pool import PoolState, Replica, last_request_key, pool_key, wake_key
from loom_platform.serving import ServingConfig
from loom_platform.testing import (  # noqa: F401
    DEFAULT_REDIS,
    REDIS_ENV,
    create_api_key,
    create_org,
    create_user,
    pg_url,
    redis_client,
)
from loom_platform.usage import UsageEvent
from loom_poolmgr.manager import PoolManager
from loom_poolmgr.pki import GATEWAY_CN

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Count slowly."}]
# The gateway's own fallback estimate for these models: never what a 503 from a pool the
# manager wrote may carry (proves Retry-After comes from the pool hash).
GATEWAY_ESTIMATE_S = 999
# The harness's gateways get these Redis timeouts instead of the product's (connect 1 s,
# each read 2 s; issue #86). redis-py measures both with an asyncio timer, so it also
# counts the time the event loop runs nothing else; here that loop is shared by the
# gateway, the manager, the pods' proxies and the client, and under `-n auto` it can
# stall for over a second while Redis has already answered: the product's values then
# turn a stall into a 503 `service_unavailable` ("redis unavailable", TimeoutError),
# which no test here is about. The read timeout covers the handshake reads right after
# a connect (CLIENT SETINFO, SELECT) and every command's reply. A Redis that is really
# down still fails every test here. `test_a_loop_stall_at_a_gateways_first_redis_connect`
# and `test_a_loop_stall_at_a_gateways_redis_read` show both sides.
HARNESS_REDIS_CONNECT_TIMEOUT_S = 10.0
HARNESS_REDIS_SOCKET_TIMEOUT_S = 10.0
# The gateway's log lines for a request it refused because a store failed. The captured
# log prints only the message, not the error class in its `fields` (issue #86 could not
# tell a timeout from a reset), so the harness collects them as "<message>: <error>"
# (`GatewayUnderTest.refusals`) and the status asserts print them.
REFUSAL_LINES = ("redis unavailable", "postgres unavailable")


class _Refusals(logging.Handler):
    def __init__(self, out: list[str]) -> None:
        super().__init__(logging.WARNING)
        self.out = out

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message in REFUSAL_LINES:
            fields = getattr(record, "fields", None) or {}
            self.out.append(f"{message}: {fields.get('error')}")


# ------------------------------------------------------------------ gateway harness


@contextlib.asynccontextmanager
async def serve(app: Any) -> AsyncIterator[int]:
    """Run an ASGI app with uvicorn in this event loop on a free loopback port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            lifespan="on",
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=5,
        )
    )
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("the gateway exited during startup")
            await asyncio.sleep(0.005)
        yield port
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 10)
        sock.close()


@dataclass(frozen=True)
class Tenant:
    org_id: uuid.UUID
    key_id: uuid.UUID
    key: str


async def make_tenant(database_url: str, *, credit_micros: int = 5_000_000) -> Tenant:
    """An approved org with `credit_micros` of credit and one API key."""
    conn = await psycopg.AsyncConnection.connect(database_url)
    try:
        admin = await create_user(conn, role="admin")
        org = await create_org(conn, owner=admin)
        await approve_org(conn, org, admin, credit_micros)
        key_id, key = await create_api_key(conn, org)
        await conn.commit()
    finally:
        await conn.close()
    return Tenant(org, key_id, key.plaintext)


@dataclass
class GatewayUnderTest:
    url: str
    app: Any
    redis: Redis
    stream: str
    database_url: str
    models: list[str]
    tenants: list[Tenant] = field(default_factory=list)
    # Every refusal line ("redis unavailable: TimeoutError") of this test's gateways
    # (they share one logger), in order: put it in a failed status assert's message.
    refusals: list[str] = field(default_factory=list)

    @property
    def gateway(self) -> Gateway:
        gw: Gateway = self.app.state.gateway
        return gw

    async def tenant(self) -> Tenant:
        t = await make_tenant(self.database_url)
        self.tenants.append(t)
        return t

    async def events(self) -> list[UsageEvent]:
        entries = await self.redis.xrange(self.stream)
        return [UsageEvent.from_stream_fields(fields) for _, fields in entries]

    async def wait_events(self, count: int, timeout_s: float = 10.0) -> list[UsageEvent]:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            events = await self.events()
            if len(events) >= count or asyncio.get_running_loop().time() > deadline:
                return events
            await asyncio.sleep(0.02)

    async def reserved(self, t: Tenant) -> tuple[int, int]:
        """(org reservation sum, org in-flight reservations)."""
        rsum = await self.redis.get(org_key(t.org_id, "rsum"))
        n = await self.redis.zcard(org_key(t.org_id, "rsv:exp"))
        return int(rsum or 0), int(n)

    async def usage(self, t: Tenant) -> int:
        return int(await self.redis.get(org_key(t.org_id, "usage")) or 0)

    def metrics(self) -> str:
        return self.gateway.metrics.render().decode()

    async def post(self, t: Tenant, model: str, **body: Any) -> httpx.Response:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
            return await c.post(
                f"{self.url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {t.key}"},
                json={"model": model, "messages": MESSAGES, **body},
            )


GatewayFactory = Callable[..., Awaitable[GatewayUnderTest]]


@pytest.fixture
async def make_gateway(
    env: FakeServing,
    pg_url: str,  # noqa: F811
    redis_client: Redis,  # noqa: F811
) -> AsyncIterator[GatewayFactory]:
    """Build a real gateway app serving `models` (copies of the registry's qwen3-8b row
    under the test's own ids), trusting the manager's pod CA with the dev gateway client
    certificate `Pki.generate` wrote."""
    base = load_registry().get("qwen3-8b")
    pki_dir = env.root / "pki"
    refusals: list[str] = []
    gw_log = logging.getLogger("loom_gateway")
    handler = _Refusals(refusals)
    gw_log.addHandler(handler)
    old_level = gw_log.level
    if gw_log.getEffectiveLevel() > logging.WARNING:
        gw_log.setLevel(logging.WARNING)
    async with contextlib.AsyncExitStack() as es:
        es.callback(gw_log.setLevel, old_level)
        es.callback(gw_log.removeHandler, handler)
        made: list[GatewayUnderTest] = []

        async def build(models: list[str], **overrides: Any) -> GatewayUnderTest:
            registry = Registry(models=[base.model_copy(update={"id": m}) for m in models])
            settings = GatewaySettings(
                **{
                    "database_url": pg_url,
                    "redis_url": os.environ.get(REDIS_ENV) or DEFAULT_REDIS,
                    "redis_connect_timeout_s": HARNESS_REDIS_CONNECT_TIMEOUT_S,
                    "redis_socket_timeout_s": HARNESS_REDIS_SOCKET_TIMEOUT_S,
                    "usage_stream": f"loom:test:usage:{uuid.uuid4().hex}",
                    "pool_cache_ttl_s": 0,
                    "log_level": "WARNING",
                    "env": "dev",
                    "gateway_client_cert": str(pki_dir / f"{GATEWAY_CN}.crt"),
                    "gateway_client_key": str(pki_dir / f"{GATEWAY_CN}.key"),
                    "pod_ca_cert": str(env.pki.ca_cert_path),
                    **overrides,
                }
            )
            app = create_app(
                settings,
                registry=registry,
                cold_start_s={m: GATEWAY_ESTIMATE_S for m in models},
            )
            port = await es.enter_async_context(serve(app))
            gw = GatewayUnderTest(
                url=f"http://127.0.0.1:{port}",
                app=app,
                redis=redis_client,
                stream=settings.usage_stream,
                database_url=pg_url,
                models=list(models),
                refusals=refusals,
            )
            made.append(gw)
            return gw

        try:
            yield build
        finally:
            await es.aclose()
            for gw in made:
                keys = [gw.stream]
                for m in gw.models:
                    keys += [pool_key(m), wake_key(m), last_request_key(m)]
                await redis_client.delete(*keys)
                for t in gw.tenants:
                    org_keys = [k async for k in redis_client.scan_iter(f"loom:org:{t.org_id}:*")]
                    if org_keys:
                        await redis_client.delete(*org_keys)


def loop_manager(env: FakeServing, config: ServingConfig, gw: GatewayUnderTest) -> PoolManager:
    """`env.manager(config)` with the real deployments; the gateway reaches it only through
    Redis (the pool hash, wake keys, and the `last_request` stamps settle writes)."""
    manager = PoolManager(
        config,
        deployments={m: deployment(config, m) for m in config.models},
        provider=env.provider(config),
        pod_exec=env.pods,
        redis=env.redis,
        database_url=env.database_url,
        leases=env.leases,
        pki=env.pki,
        ssh=env.ssh,
        bundle=env.bundle,
        clock=env.clock,
        sleep=env.clock.sleep,
        admin_queue=env.admin_queue,
    )
    env.managers.append(manager)
    return manager


# ------------------------------------------------------------------ helpers


def sse(text: str) -> list[dict[str, Any] | str]:
    """The `data:` payloads of an SSE body ("[DONE]" kept as a string)."""
    out: list[dict[str, Any] | str] = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        data = line.removeprefix("data: ").strip()
        out.append(data if data == "[DONE]" else json.loads(data))
    return out


def content_of(events: list[dict[str, Any] | str]) -> str:
    return "".join(
        (e["choices"][0].get("delta") or {}).get("content") or ""
        for e in events
        if isinstance(e, dict) and e.get("choices")
    )


def error_of(r: httpx.Response) -> dict[str, Any]:
    body = r.json()
    assert set(body) == {"error"}, body
    err: dict[str, Any] = body["error"]
    return err


def retries(gw: GatewayUnderTest, model: str) -> float:
    prefix = f'loom_gateway_upstream_retries_total{{model="{model}"}} '
    for line in gw.metrics().splitlines():
        if line.startswith(prefix):
            return float(line.removeprefix(prefix))
    return 0.0


async def row_of(env: FakeServing, pod: FakePod) -> dict[str, Any]:
    (row,) = [r for r in await env.rows(pod.model) if r["pod_name"] == pod.name]
    return row


async def nothing_billed(gw: GatewayUnderTest, t: Tenant) -> None:
    """No reservation left behind and no charge for this tenant."""
    assert await gw.reserved(t) == (0, 0)
    assert await gw.usage(t) == 0
    assert all(e.cost_micros == 0 for e in await gw.events() if e.org_id == t.org_id)


async def kill_engine(env: FakeServing, pod_id: str) -> None:
    """Kill a pod's engine (as `kill -9`) and wait until it is gone: its proxy then
    fails every request before the first byte."""
    engine = env.pods.pod(pod_id).engine
    assert engine is not None
    env.pods.kill_engine(pod_id)
    await wait_until(lambda: not engine.running)


async def engine_running(client: httpx.AsyncClient, replica: Replica) -> float:
    """`vllm:num_requests_running` of a replica's engine, read through its proxy."""
    r = await proxy_get(client, replica, "/metrics")
    assert r.status_code == 200, r.text
    return metric_value(r.text, "vllm:num_requests_running")


class GatewayStream:
    """A long streaming chat completion through the gateway, held open in the background
    (an open request on one replica) until `close()`."""

    def __init__(self, gw: GatewayUnderTest, t: Tenant, model: str) -> None:
        self.gw, self.t, self.model = gw, t, model
        self.first = asyncio.Event()
        self.stop = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def start(self, timeout_s: float = 15.0) -> GatewayStream:
        self.task = asyncio.ensure_future(self._run())
        waiter = asyncio.ensure_future(self.first.wait())
        await asyncio.wait({waiter, self.task}, timeout=timeout_s, return_when="FIRST_COMPLETED")
        waiter.cancel()
        if self.task.done():
            self.task.result()
        assert self.first.is_set(), "the busy stream sent no token"
        return self

    async def close(self) -> None:
        self.stop.set()
        if self.task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.task, 15)

    async def _run(self) -> None:
        body = {
            "model": self.model,
            "messages": MESSAGES,
            "max_tokens": 2000,
            "min_tokens": 1500,  # ~30 s on the mock: open for the whole test
            "stream": True,
        }
        async with (
            httpx.AsyncClient(timeout=60, trust_env=False) as c,
            c.stream(
                "POST",
                f"{self.gw.url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.t.key}"},
                json=body,
            ) as r,
        ):
            assert r.status_code == 200, (await r.aread(), self.gw.refusals)
            async for line in r.aiter_lines():
                if line.startswith("data: {") and content_of(sse(line)):
                    self.first.set()
                if self.stop.is_set():
                    return


async def two_ready(env: FakeServing, manager: PoolManager, model: str) -> PoolState:
    """Tick until the manager publishes two ready replicas (min_replicas: 2)."""
    for _ in range(10):
        await tick(manager, env.clock, advance=1)
        pool = await env.pool(model)
        if pool.routable and len(pool.replicas) == 2:
            return pool
    raise AssertionError(f"{model} never got two ready replicas: {await env.pool(model)}")


# ------------------------------------------------------------------ item 20


async def test_engine_killed_mid_stream_bills_the_streamed_tokens_and_the_pod_is_replaced(
    env: FakeServing, make_gateway: GatewayFactory
) -> None:
    """Item 20: the pod's engine process is killed mid-stream. The client gets the tokens
    so far, an `upstream_lost` error chunk and `[DONE]`; the usage event bills exactly
    the tokens streamed (the last per-chunk usage the client saw); the manager marks the
    pod failed, terminates it and replaces it, and the replacement serves through the
    gateway."""
    model = unique_model_id()
    gw = await make_gateway([model])
    manager = loop_manager(env, serving_config([model]), gw)
    await manager.start()
    pod = await bring_up(env, manager, model)
    t = await gw.tenant()

    body = {
        "model": model,
        "messages": MESSAGES,
        "max_tokens": 400,
        "min_tokens": 200,  # ~4 s of tokens on the mock: the kill lands mid-stream
        "stream": True,
        "stream_options": {"include_usage": True, "continuous_usage_stats": True},
    }
    events: list[dict[str, Any] | str] = []
    content = 0
    killed = False
    async with (
        httpx.AsyncClient(timeout=60, trust_env=False) as c,
        c.stream(
            "POST",
            f"{gw.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {t.key}"},
            json=body,
        ) as r,
    ):
        assert r.status_code == 200, (await r.aread(), gw.refusals)
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            data = line.removeprefix("data: ").strip()
            ev: dict[str, Any] | str = data if data == "[DONE]" else json.loads(data)
            events.append(ev)
            if isinstance(ev, dict) and ev.get("choices"):
                if (ev["choices"][0].get("delta") or {}).get("content"):
                    content += 1
                if content == 10 and not killed:
                    env.pods.kill_engine(pod.pod_id)
                    killed = True
    assert killed, f"the stream ended after {content} content chunks, before the kill"

    assert events[-1] == "[DONE]"
    errors = [e for e in events if isinstance(e, dict) and "error" in e]
    assert errors and errors[-1]["error"]["code"] == "upstream_lost", errors
    usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
    assert usages, "no per-chunk usage reached the client"
    last = usages[-1]
    assert 10 <= last["completion_tokens"] < 200  # cut mid-way

    [event] = await gw.wait_events(1)
    assert event.status == "aborted"
    assert (event.prompt_tokens, event.completion_tokens) == (
        last["prompt_tokens"],
        last["completion_tokens"],
    )
    assert event.cost_micros > 0
    assert await gw.reserved(t) == (0, 0)
    assert await gw.usage(t) == event.cost_micros

    # The manager sees the dead engine on its health checks: failed, terminated, replaced.
    replacement: PoolState | None = None
    for _ in range(40):
        await env.wake(model)  # clients keep asking (as the gateway's 503 wakes)
        await tick(manager, env.clock, advance=5)
        pool = await env.pool(model)
        if pool.routable and all(rep.id != pod.pod_id for rep in pool.replicas):
            replacement = pool
            break
    assert replacement is not None, f"never replaced: {await env.pool(model)}"
    old = await row_of(env, pod)
    assert old["failure"], old
    assert old["state"] in ("failed", "terminated"), old
    assert not env.runpod.has(pod.pod_id), "the failed pod was not terminated"
    live = [p for p in env.pods.live() if p.model == model]
    assert [p.pod_id for p in live] == [replacement.replicas[0].id]
    assert len(env.runpod.creates()) == 2

    # The replacement serves through the gateway, billed normally.
    r2 = await gw.post(t, model, max_tokens=8)
    assert r2.status_code == 200, (r2.text, gw.refusals)
    events2 = await gw.wait_events(2)
    assert len(events2) == 2 and events2[1].status == "ok"
    assert events2[1].completion_tokens == r2.json()["usage"]["completion_tokens"]


# ------------------------------------------------------------------ item 21


@pytest.mark.parametrize("stream", [False, True])
async def test_failure_before_first_byte_is_retried_once_on_the_second_replica(
    env: FakeServing, make_gateway: GatewayFactory, stream: bool
) -> None:
    """Item 21: two pods (`max_replicas: 2`). The gateway picks the replica with the
    fewest of its open requests: a long stream (another tenant's) keeps one replica busy,
    so the idle one is tried first, and its engine is dead, so its proxy fails before the
    first byte. The gateway retries once on the busy replica, the client gets a normal
    answer, and it is billed once."""
    model = unique_model_id()
    gw = await make_gateway([model])
    config = serving_config({model: {"min_replicas": 2, "max_replicas": 2}})
    manager = loop_manager(env, config, gw)
    await manager.start()
    pool = await two_ready(env, manager, model)
    assert pool.replicas[0].id != pool.replicas[1].id

    busy = await GatewayStream(gw, await gw.tenant(), model).start()
    try:
        client = env.client()
        running = {rep.id: await engine_running(client, rep) for rep in pool.replicas}
        loaded = [rid for rid, n in running.items() if n > 0]
        assert len(loaded) == 1, running
        (dead,) = [rep.id for rep in pool.replicas if rep.id not in loaded]
        await kill_engine(env, dead)
        t = await gw.tenant()

        r = await gw.post(
            t,
            model,
            max_tokens=8,
            stream=stream,
            **({"stream_options": {"include_usage": True}} if stream else {}),
        )
    finally:
        await busy.close()
    assert r.status_code == 200, (r.text, gw.refusals)
    request_id = r.headers["x-loom-request-id"]
    if stream:
        events = sse(r.text)
        assert events[-1] == "[DONE]"
        assert not any(isinstance(e, dict) and "error" in e for e in events), events
        assert content_of(events)
        usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
        completion = usages[-1]["completion_tokens"]
    else:
        assert r.json()["choices"][0]["message"]["content"]
        completion = r.json()["usage"]["completion_tokens"]

    assert retries(gw, model) == 1.0
    await gw.wait_events(2)  # this request's and the busy stream's
    await asyncio.sleep(0.5)
    mine = [e for e in await gw.events() if e.org_id == t.org_id]
    assert len(mine) == 1, mine  # billed once: the failed attempt is not an event
    [event] = mine
    assert str(event.id) == request_id
    assert event.status == "ok" and event.completion_tokens == completion
    assert event.cost_micros > 0
    assert await gw.reserved(t) == (0, 0)
    assert await gw.usage(t) == event.cost_micros


@pytest.mark.parametrize("stream", [False, True])
async def test_failure_before_first_byte_with_one_replica_is_502_and_unbilled(
    env: FakeServing, make_gateway: GatewayFactory, stream: bool
) -> None:
    """Item 21: with one replica there is nowhere to retry: 502 `upstream_lost`, nothing
    billed, the reservation released."""
    model = unique_model_id()
    gw = await make_gateway([model])
    manager = loop_manager(env, serving_config([model]), gw)
    await manager.start()
    pod = await bring_up(env, manager, model)
    await kill_engine(env, pod.pod_id)
    t = await gw.tenant()

    r = await gw.post(t, model, max_tokens=8, stream=stream)
    assert r.status_code == 502, (r.text, gw.refusals)
    assert error_of(r)["code"] == "upstream_lost"
    assert retries(gw, model) == 0.0
    await gw.wait_events(1)
    await nothing_billed(gw, t)


# ------------------------------------------------------------------ item 22


async def test_cold_then_warming_is_503_with_the_pools_retry_after(
    env: FakeServing, make_gateway: GatewayFactory
) -> None:
    """Item 22, `cold` and `warming`: the manager publishes the model `cold` with its
    `cold_start_estimate_s`; the gateway answers 503 `model_unavailable` with that as
    Retry-After (not its own estimate) and sets the wake key; the manager starts a pod
    (held in bootstrap), publishes `warming`, and the next 503 carries the warming
    hash's `retry_after_s`. Nothing is reserved or billed."""
    model = unique_model_id()
    gw = await make_gateway([model])
    manager = loop_manager(env, serving_config({model: {"cold_start_estimate_s": 77}}), gw)
    env.pods.behaviour_for[model] = PodBehaviour(engine="hang")  # stays bootstrapping
    await manager.start()
    await gw.redis.delete(wake_key(model))
    await tick(manager, env.clock, advance=1)
    pool = await env.pool(model)
    assert (pool.state, pool.retry_after_s) == ("cold", 77)
    t = await gw.tenant()

    r = await gw.post(t, model, max_tokens=8)
    assert r.status_code == 503, r.text
    assert error_of(r)["code"] == "model_unavailable", (r.text, gw.refusals)
    assert r.headers["retry-after"] == "77"
    assert await gw.redis.exists(wake_key(model)), "the cold 503 did not wake the model"
    await nothing_billed(gw, t)

    for _ in range(10):
        await step(manager, env.clock, advance=1)
        pool = await env.pool(model)
        if pool.state == "warming":
            break
    assert pool.state == "warming", pool
    assert len(env.runpod.creates()) == 1  # the gateway's wake started exactly one pod

    r = await gw.post(t, model, max_tokens=8)
    assert r.status_code == 503, r.text
    assert error_of(r)["code"] == "model_unavailable", (r.text, gw.refusals)
    assert r.headers["retry-after"] == str(pool.retry_after_s)
    assert 15 <= pool.retry_after_s <= 77
    await nothing_billed(gw, t)


async def test_no_capacity_is_503_no_gpu_capacity_with_the_backoff_retry_after(
    env: FakeServing, make_gateway: GatewayFactory
) -> None:
    """Item 22, `unavailable`: a wake from the gateway's cold 503 meets no capacity (no
    US datacenter has stock); the manager publishes `unavailable` / `no_capacity` with
    the first backoff step, and the gateway answers 503 `model_unavailable` "no GPU
    capacity" with that Retry-After. Nothing is reserved or billed."""
    model = unique_model_id()
    gw = await make_gateway([model])
    manager = loop_manager(env, serving_config([model]), gw)  # backoff_s: [10, 20, 40]
    await manager.start()
    env.runpod.stock = [["EUR-IS-2"]]
    await gw.redis.delete(wake_key(model))
    await tick(manager, env.clock, advance=1)
    t = await gw.tenant()

    r = await gw.post(t, model, max_tokens=8)
    assert r.status_code == 503, (r.text, gw.refusals)
    assert error_of(r)["code"] == "model_unavailable", (r.text, gw.refusals)
    assert await gw.redis.exists(wake_key(model))

    await tick(manager, env.clock, advance=1)
    pool = await env.pool(model)
    assert (pool.state, pool.reason, pool.retry_after_s) == ("unavailable", "no_capacity", 10)

    r = await gw.post(t, model, max_tokens=8)
    assert r.status_code == 503, r.text
    err = error_of(r)
    assert err["code"] == "model_unavailable", (r.text, gw.refusals)
    assert "no GPU capacity" in err["message"]
    assert r.headers["retry-after"] == "10"
    await nothing_billed(gw, t)
    assert env.runpod.creates() == [] and env.pods.of(model) == []


async def test_served_request_counts_as_demand_after_billing_trims_its_usage_event(
    env: FakeServing,
    make_gateway: GatewayFactory,
    pg_url: str,  # noqa: F811
) -> None:
    """Regression (CI run 43949281009, M2 acceptance `idle_stop`: drained 11 s early).
    Billing's consumer stores each usage event and then XTRIMs it, usually long before the
    manager's next tick, so a request a ready model served must reach the manager some
    other way: the gateway stamps `loom:pool:<model>:last_request` when it settles the
    request, and idle time runs from the tick that sees the stamp change (spec §5 "Idle
    stop and drain"; contracts §10)."""
    model = unique_model_id()
    gw = await make_gateway([model])
    manager = loop_manager(env, serving_config({model: {"idle_stop_s": 60}}), gw)
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.wake(model)
    await step(manager, env.clock, advance=0)  # the manager observes this demand now
    t_wake = env.clock()
    await env.redis.delete(wake_key(model))  # no demand from here on but the request
    while env.clock() < t_wake + 40:
        await step(manager, env.clock, advance=5)

    t = await gw.tenant()
    r = await gw.post(t, model, max_tokens=4)
    assert r.status_code == 200, (r.text, gw.refusals)
    assert len(await gw.wait_events(1)) == 1
    db = await open_pool(pg_url, min_size=1, max_size=2)
    try:
        consumer = UsageConsumer(
            db,
            gw.redis,
            stream=gw.stream,
            group=f"billing-{uuid.uuid4().hex[:8]}",
            consumer="c1",
            dead_stream=gw.stream + ":dead",
            block_ms=10,
        )
        stored = await consumer.drain()
    finally:
        await db.close()
    assert stored.inserted == 1
    assert await gw.redis.xlen(gw.stream) == 0, "billing trims what it stored"
    t_used = env.clock()

    # The wake alone would drain at t_wake + 60 (= t_used + 20); the request keeps the pod.
    while env.clock() < t_used + 55:
        await step(manager, env.clock, advance=5)
        pool = await env.pool(model)
        assert any(rep.id == pod.pod_id for rep in pool.replicas), env.clock() - t_used
    for _ in range(4):
        await step(manager, env.clock, advance=5)
        if not (await env.pool(model)).routable:
            break
    # Seen on the first tick after the request (t_used + 5 at the latest).
    assert t_used + 60 <= env.clock() <= t_used + 65, env.clock() - t_used
    assert (await env.pool(model)).state != "ready"
    await gw.redis.delete(gw.stream + ":dead", last_request_key(model))


# ------------------------------------------------------------------ the harness itself

LOOP_STALL_S = 1.5  # at a connect: above the product's 1 s, below the harness's
READ_STALL_S = 2.5  # at a read: above the product's 2 s, below the harness's


async def test_a_loop_stall_at_a_gateways_first_redis_connect(
    env: FakeServing, make_gateway: GatewayFactory
) -> None:
    """Issue #86, on purpose: the event loop runs nothing else for LOOP_STALL_S once a
    gateway's first Redis connect has started (as a CPU-starved worker's loop does under
    `-n auto`), while Redis itself answers at once. With the product's connect timeout
    (1 s) the request fails 503 `service_unavailable`, logged "redis unavailable" with
    `TimeoutError`, and nothing is reserved or billed; the harness's gateway
    (HARNESS_REDIS_CONNECT_TIMEOUT_S) connects through every such stall and its request
    gets to the pool lookup (a cold pool: 503 `model_unavailable`). Only the connect
    timeout differs between the two gateways."""
    product_s = GatewaySettings.model_fields["redis_connect_timeout_s"].default
    assert product_s < LOOP_STALL_S < HARNESS_REDIS_CONNECT_TIMEOUT_S
    assert LOOP_STALL_S < HARNESS_REDIS_SOCKET_TIMEOUT_S  # no read times out here
    model = unique_model_id()
    product = await make_gateway([model], redis_connect_timeout_s=product_s)
    harness = await make_gateway([model])
    connects: list[tuple[float | None, bool]] = []  # (its connect timeout, connected)

    class StalledConnect(Connection):
        async def _connect(self) -> None:
            # Runs at the loop's next step, the connect's timeout already running.
            asyncio.get_running_loop().call_soon(time.sleep, LOOP_STALL_S)
            try:
                await super()._connect()
            except BaseException:
                connects.append((self.socket_connect_timeout, False))
                raise
            connects.append((self.socket_connect_timeout, True))

    def outcomes(timeout_s: float) -> set[bool]:
        return {ok for s, ok in connects if s == timeout_s}

    # Before any Redis call: the gateways open their connections lazily, so every one
    # they open from here on stalls (auth invalidations from the new tenants included;
    # a failed one logs "auth invalidation failed", not a refusal).
    for gw in (product, harness):
        gw.gateway.redis.connection_pool.connection_class = StalledConnect
    t_product = await product.tenant()
    t_harness = await harness.tenant()

    r = await product.post(t_product, model, max_tokens=8)
    assert r.status_code == 503, r.text
    assert error_of(r)["code"] == "service_unavailable"
    assert outcomes(product_s) == {False}, connects  # each stalled connect timed out
    assert product.refusals == ["redis unavailable: TimeoutError"], product.refusals
    await nothing_billed(product, t_product)

    r = await harness.post(t_harness, model, max_tokens=8)
    assert r.status_code == 503, (r.text, harness.refusals)
    assert error_of(r)["code"] == "model_unavailable", (r.text, harness.refusals)
    assert r.headers["retry-after"] == str(GATEWAY_ESTIMATE_S)  # no pool hash: cold
    assert outcomes(HARNESS_REDIS_CONNECT_TIMEOUT_S) == {True}, connects  # each got through
    assert harness.refusals == ["redis unavailable: TimeoutError"]  # the product's only
    await nothing_billed(harness, t_harness)


@pytest.mark.parametrize("where", ["handshake", "command"])
async def test_a_loop_stall_at_a_gateways_redis_read(
    make_gateway: GatewayFactory,
    pg_url: str,  # noqa: F811
    where: str,
) -> None:
    """Issue #86's read side, on purpose: the event loop runs nothing else for
    READ_STALL_S while a gateway's Redis read is pending, the read's timeout already
    running, and Redis answers at once. The stalled read is the first one after each
    connect (`handshake`: a CLIENT SETINFO reply, before the connection is usable) or the
    first command reply after the handshake (`command`: the request's auth lookup). With
    the product's read timeout (2 s) the request fails 503 `service_unavailable`, logged
    "redis unavailable" with `TimeoutError`, and nothing is reserved or billed; the
    harness's gateway (HARNESS_REDIS_SOCKET_TIMEOUT_S) reads through every such stall and
    its request gets to the pool lookup (a cold pool: 503 `model_unavailable`). Only the
    read timeout differs between the two gateways."""
    product_s = GatewaySettings.model_fields["redis_socket_timeout_s"].default
    assert product_s < READ_STALL_S < HARNESS_REDIS_SOCKET_TIMEOUT_S
    assert READ_STALL_S < HARNESS_REDIS_CONNECT_TIMEOUT_S  # no connect times out here
    model = unique_model_id()
    # The tenants before the gateways: their auth listeners LISTEN after these commits,
    # so no invalidation reaches them, and every Redis read below is a request's own.
    t_product = await make_tenant(pg_url)
    t_harness = await make_tenant(pg_url)
    product = await make_gateway([model], redis_socket_timeout_s=product_s)
    harness = await make_gateway([model])
    product.tenants.append(t_product)
    harness.tenants.append(t_harness)
    reads: list[tuple[float | None, bool]] = []  # (its read timeout, read)

    class StalledRead(Connection):
        _stall_next = False

        async def on_connect_check_health(self, check_health: bool = True) -> None:
            self._stall_next = where == "handshake"
            await super().on_connect_check_health(check_health=check_health)
            self._stall_next = where == "command"

        async def _read_response_from_parser(
            self, disable_decoding: bool = False, push_request: bool | None = False
        ) -> Any:
            # `read_response` calls this inside its `socket_timeout` timer.
            if not self._stall_next:
                return await super()._read_response_from_parser(
                    disable_decoding=disable_decoding, push_request=push_request
                )
            self._stall_next = False
            try:
                # Blocks the loop on purpose: it runs nothing else meanwhile.
                time.sleep(READ_STALL_S)  # noqa: ASYNC251
                # The next wait: a timer that expired during the stall fires before this
                # one (it is due later), so an expired read is cancelled here.
                await asyncio.sleep(0.01)
                response = await super()._read_response_from_parser(
                    disable_decoding=disable_decoding, push_request=push_request
                )
            except BaseException:
                reads.append((self.socket_timeout, False))
                raise
            reads.append((self.socket_timeout, True))
            return response

    def outcomes(timeout_s: float) -> set[bool]:
        return {ok for s, ok in reads if s == timeout_s}

    # Before any Redis call: the gateways open their connections lazily.
    for gw in (product, harness):
        gw.gateway.redis.connection_pool.connection_class = StalledRead

    r = await product.post(t_product, model, max_tokens=8)
    assert r.status_code == 503, r.text
    assert error_of(r)["code"] == "service_unavailable"
    assert outcomes(product_s) == {False}, reads  # each stalled read timed out
    assert product.refusals == ["redis unavailable: TimeoutError"], product.refusals
    await nothing_billed(product, t_product)

    r = await harness.post(t_harness, model, max_tokens=8)
    assert r.status_code == 503, (r.text, harness.refusals)
    assert error_of(r)["code"] == "model_unavailable", (r.text, harness.refusals)
    assert r.headers["retry-after"] == str(GATEWAY_ESTIMATE_S)  # no pool hash: cold
    assert outcomes(HARNESS_REDIS_SOCKET_TIMEOUT_S) == {True}, reads  # each got through
    assert harness.refusals == ["redis unavailable: TimeoutError"]  # the product's only
    await nothing_billed(harness, t_harness)
