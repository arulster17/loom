"""The gateway-to-pod RTT metric through the real gateway (plan §4 "Latency", §13 row M4;
contracts §9).

- `loom_gateway_upstream_rtt_seconds{model, replica}`: one sample per upstream response,
  the kernel's min_rtt of the connection that carried it.
- `loom_gateway_upstream_connect_seconds{model, replica, phase}`: new connections only,
  `tcp` (connect) and `tls` (handshake).

Each test starts a fresh stack (a fresh registry), so the counts are exact. Values get
only loose range checks (min_rtt in (0, 1) s on loopback, connect times in (0, 10) s): no
timing asserts.
"""

from __future__ import annotations

import openai
import pytest
from gateway_testkit import POD_TOKEN, set_ready

from loom_platform.pool import Replica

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
