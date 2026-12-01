"""The gateway-to-pod RTT metric through the real gateway (plan §4 "Latency", §13 row M4;
contracts §9).

- `loom_gateway_upstream_rtt_seconds{model, replica}`: one sample per upstream response,
  the kernel's min_rtt of the connection that carried it.
- `loom_gateway_upstream_connect_seconds{model, replica, phase}`: new connections only,
  `tcp` (connect) and `tls` (handshake).
- Both leave /metrics with their replica when it leaves the model's pool (T10).
- Under uvloop, a 502 with `connection: close` on a kept-alive connection is retried like
  any 502 (T11).

Each test starts a fresh stack (a fresh registry), so the counts are exact. Values get
only loose range checks (min_rtt in (0, 1) s on loopback, connect times in (0, 10) s): no
timing asserts.
"""

from __future__ import annotations

import os
import sys
import uuid
from typing import Any

import httpx
import openai
import pytest
import redis
import uvloop
from gateway_testkit import (
    POD_TOKEN,
    Certs,
    FakeEngine,
    make_tenant,
    mtls_server_config,
    replica,
    serve,
    set_ready,
)
from prometheus_client import generate_latest
from redis.asyncio import Redis

from loom_bench.registry import Registry
from loom_gateway.app import create_app
from loom_gateway.settings import GatewaySettings
from loom_platform.pool import Replica, pool_key, wake_key
from loom_platform.testing import DEFAULT_REDIS, REDIS_ENV

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Hello there."}]


def value(stack, name: str, **labels: str) -> float | None:
    v = stack.gateway.metrics.registry.get_sample_value(name, labels)
    return None if v is None else float(v)


def rtt(stack, suffix: str = "count") -> float | None:
    return value(
        stack, f"loom_gateway_upstream_rtt_seconds_{suffix}", model=stack.small, replica="e1"
    )


def connect(stack, phase: str, suffix: str = "count") -> float | None:
    return value(
        stack,
        f"loom_gateway_upstream_connect_seconds_{suffix}",
        model=stack.small,
        replica="e1",
        phase=phase,
    )


async def chat(stack, client) -> None:
    await client.chat.completions.create(model=stack.small, messages=MESSAGES, max_tokens=5)


async def test_one_request_records_rtt_and_one_new_connection(stack):
    """T5: one chat request on a new mTLS connection: one RTT sample, one tcp and one tls."""
    client = stack.openai(await stack.tenant())
    await chat(stack, client)

    assert rtt(stack) == 1
    total = rtt(stack, "sum")
    assert total is not None and 0 < total < 1
    assert connect(stack, "tcp") == 1
    assert connect(stack, "tls") == 1
    for phase in ("tcp", "tls"):  # wall time on a loaded runner: a loose bound only
        s = connect(stack, phase, "sum")
        assert s is not None and 0 < s < 10, (phase, s)


async def test_a_kept_alive_connection_adds_rtt_not_connects(stack):
    """T6: a second request right after the first reuses the pooled connection: the RTT
    count grows, the connect counts stay at one (connect = per new connection)."""
    client = stack.openai(await stack.tenant())
    await chat(stack, client)
    await chat(stack, client)

    assert rtt(stack) == 2
    assert connect(stack, "tcp") == 1
    assert connect(stack, "tls") == 1


async def test_plain_http_upstream_has_no_tls_phase(make_stack):
    """T7: a plain-HTTP replica (dev): a tcp sample, no tls series at all."""
    stack = await make_stack(tls=False)
    client = stack.openai(await stack.tenant())
    await chat(stack, client)

    assert rtt(stack) == 1
    assert connect(stack, "tcp") == 1
    assert connect(stack, "tls") is None


async def test_a_failed_handshake_counts_tcp_but_no_tls_or_rtt(stack):
    """T8: the pod's certificate does not name the replica's server name: the handshake
    fails, the request answers 502 upstream_lost and counts in upstream_failures. The TCP
    connect happened (tcp >= 1); no handshake completed and no response came (tls and
    rtt absent or 0)."""
    port = stack.ports["e1"]
    wrong = Replica(
        id="e1",
        url=f"https://127.0.0.1:{port}",
        server_name="not-in-the-certificate",
        token=POD_TOKEN,
    )
    await set_ready(stack.redis, stack.small, [wrong])
    client = stack.openai(await stack.tenant())

    with pytest.raises(openai.APIStatusError) as err:
        await chat(stack, client)
    assert err.value.status_code == 502 and err.value.code == "upstream_lost"
    assert stack.engine.requests == []  # nothing got past the handshake

    failures = value(stack, "loom_gateway_upstream_failures_total", model=stack.small, replica="e1")
    assert failures is not None and failures >= 1
    tcp = connect(stack, "tcp")
    assert tcp is not None and tcp >= 1
    assert connect(stack, "tls") in (None, 0)
    assert rtt(stack) in (None, 0)


async def test_a_replica_that_left_the_pool_leaves_metrics(stack_e1_e2):
    """T10: pod ids change at every wake (contracts §10). When a replica leaves the
    model's pool, its RTT and connect series leave the gateway's /metrics; the replica
    still in the pool keeps its own."""
    stack = stack_e1_e2
    client = stack.openai(await stack.tenant())
    await chat(stack, client)  # e1: first in the pool, nothing in flight
    assert rtt(stack) == 1

    await set_ready(stack.redis, stack.small, [replica("e2", stack.ports["e2"])])
    await chat(stack, client)  # loads the new pool (no pool cache in tests): e2 only

    assert rtt(stack) is None
    assert connect(stack, "tcp") is None and connect(stack, "tls") is None
    e2 = value(stack, "loom_gateway_upstream_rtt_seconds_count", model=stack.small, replica="e2")
    assert e2 == 1
    text = generate_latest(stack.gateway.metrics.registry).decode()
    assert f'model="{stack.small}",replica="e1"' not in text
    assert f'model="{stack.small}",replica="e2"' in text


@pytest.fixture
async def stack_e1_e2(make_stack):
    return await make_stack(engines=("e1", "e2"))


# ------------------------------------------------------------------ uvloop (T11)
#
# Production runs the gateway under uvloop (loom_gateway.__main__), whose cached
# PseudoSocket raises ValueError, not OSError, once its connection is closed. pytest-asyncio
# runs the stack above on asyncio, so this test builds its own small stack in uvloop.run,
# as test_gateway_overhead.py does.


def _redis_url() -> str:
    explicit = os.environ.get(REDIS_ENV)
    url = explicit or DEFAULT_REDIS
    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).ping()
    except redis.ConnectionError as e:
        if explicit:
            raise
        pytest.skip(f"Redis not reachable: {e}")
    return url


async def _closing_502_on_a_kept_alive_connection(
    pg_url: str, redis_url: str, certs: Certs, registry: Registry
) -> dict[str, Any]:
    model = registry.models[0].id
    e1, e2 = FakeEngine("e1"), FakeEngine("e2")
    rds = Redis.from_url(redis_url)
    stream = f"loom:test:usage:{uuid.uuid4().hex}"
    settings = GatewaySettings(
        database_url=pg_url,
        redis_url=redis_url,
        usage_stream=stream,
        pool_cache_ttl_s=0,
        log_level="WARNING",
        gateway_client_cert=str(certs.client_cert),
        gateway_client_key=str(certs.client_key),
        pod_ca_cert=str(certs.ca),
    )
    tenant = await make_tenant(pg_url, key_limits=None)
    body = {"model": model, "messages": MESSAGES, "max_tokens": 5}
    try:
        app = create_app(settings, registry=registry)
        async with (
            serve(e1.app(), **mtls_server_config(certs)) as p1,
            serve(e2.app(), **mtls_server_config(certs)) as p2,
            serve(app) as gw_port,
            httpx.AsyncClient(timeout=30) as client,
        ):
            await set_ready(rds, model, [replica("e1", p1), replica("e2", p2)])
            url = f"http://127.0.0.1:{gw_port}/v1/chat/completions"
            auth = {"Authorization": f"Bearer {tenant.key}"}
            first = await client.post(url, json=body, headers=auth)  # e1, kept alive
            assert first.status_code == 200, first.text
            e1.behavior.fail_status, e1.behavior.fail_close = 502, True
            second = await client.post(url, json=body, headers=auth)
            gw = app.state.gateway
            reg = gw.metrics.registry

            def sample(name: str, **labels: str) -> float | None:
                return reg.get_sample_value(name, {"model": model, **labels})

            return {
                "status": second.status_code,
                "text": second.text,
                "e1_requests": len(e1.requests),
                "e2_requests": len(e2.requests),
                "failures_e1": sample("loom_gateway_upstream_failures_total", replica="e1"),
                "retries": sample("loom_gateway_upstream_retries_total"),
                "inflight": (gw.router.inflight("e1"), gw.router.inflight("e2")),
                "rtt_e1": sample("loom_gateway_upstream_rtt_seconds_count", replica="e1"),
                "rtt_e2": sample("loom_gateway_upstream_rtt_seconds_count", replica="e2"),
            }
    finally:
        keys = [k async for k in rds.scan_iter(f"loom:org:{tenant.org_id}:*")]
        await rds.delete(stream, pool_key(model), wake_key(model), *keys)
        await rds.aclose()


def test_a_closing_502_on_a_kept_alive_connection_is_retried(pg_url, certs, test_registry):
    """T11: a non-streamed request goes to e1 over the connection a first request left
    open; e1 answers 502 with `connection: close` (as the pod proxy does for a lost
    engine). The attempt fails like any 502: counted, e1 released, retried on e2, 200.
    The RTT is read before the body closes the connection, so both e1 responses have
    a sample."""
    r = uvloop.run(
        _closing_502_on_a_kept_alive_connection(pg_url, _redis_url(), certs, test_registry)
    )
    assert r["status"] == 200, r["text"]
    assert (r["e1_requests"], r["e2_requests"]) == (2, 1)
    assert r["failures_e1"] == 1
    assert r["retries"] == 1
    assert r["inflight"] == (0, 0)
    if sys.platform == "linux":
        assert (r["rtt_e1"], r["rtt_e2"]) == (2, 1)
