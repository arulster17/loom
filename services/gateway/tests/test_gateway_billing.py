"""Billing-critical paths: aborted streams, upstream loss, retries before the first byte
only, revocation within 5 s, tenant isolation, and no balance overshoot under load."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

import httpx
import openai
import psycopg
import pytest
from gateway_loop_watch import LoopWatch
from gateway_m3_kit import wait_until
from gateway_testkit import HIGH_LIMITS, replica, set_ready

from loom_platform import errors
from loom_platform.limiter import org_key
from loom_platform.pool import Replica
from loom_platform.pricing import Price, cost_micros

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Count."}]
QWEN = Price(77_000, 77_000, 368_000)


async def _stream_text(stack, key: str, **body) -> tuple[int, list]:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": stack.small, "messages": MESSAGES, "stream": True, **body},
        )
    objs = []
    for event in r.text.split("\n\n"):
        if event.startswith("data: "):
            p = event[6:]
            objs.append(p if p == "[DONE]" else json.loads(p))
    return r.status_code, objs


# ------------------------------------------------------------------ aborts


async def test_client_abort_bills_the_tokens_the_engine_sent(stack):
    """A client that hangs up is billed every token the gateway received from the engine
    (contracts §9 "Stream reading"): at least what it read, at most what the engine
    generated before the gateway closed the upstream."""
    t = await stack.tenant()
    stack.engine.behavior.tokens = 50
    stack.engine.behavior.token_delay_s = 0.25
    received = 0
    async with (
        httpx.AsyncClient(timeout=30) as c,
        c.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {t.key}"},
            json={"model": stack.small, "messages": MESSAGES, "stream": True},
        ) as r,
    ):
        assert r.status_code == 200
        async for line in r.aiter_lines():
            if line.startswith("data: {"):
                delta = json.loads(line[6:])["choices"][0]["delta"]
                if delta.get("content"):
                    received += 1
            if received == 4:
                break  # leaving the block closes the connection mid-stream
    [event] = await stack.wait_events(1)
    assert event.status == "aborted"
    assert event.prompt_tokens == 11
    assert event.cost_micros == cost_micros(QWEN, 11, event.completion_tokens, 0)
    assert event.ttft_ms is not None
    assert await stack.reserved(t) == (0, 0)
    assert await stack.usage(t) == event.cost_micros

    # The gateway closed the upstream stream, so the engine stopped generating.
    async def engine_stopped() -> bool:
        return stack.engine.aborted == 1

    assert await wait_until(engine_stopped, 5.0)
    generated = stack.engine.generated[0]
    # Billed at least what the client read; unbilled at most the token the engine had
    # yielded and the gateway had not yet received when it closed the upstream.
    assert received <= event.completion_tokens <= generated <= event.completion_tokens + 1
    # Promptness (this test's bound before PR #35, `generated in (4, 5)`; gate audit 2.16):
    # the gateway closes the upstream within one token time (0.25 s) of the hang-up, so
    # the engine generated at most the one token it was making when the client left.
    assert generated <= received + 1


async def test_client_abort_without_engine_usage_is_flagged(stack):
    """Contract gap check: an engine without per-chunk usage leaves an aborted stream
    with no engine count; it is billed nothing and counted in usage_missing."""
    t = await stack.tenant()
    stack.engine.behavior.tokens = 50
    stack.engine.behavior.token_delay_s = 0.25
    stack.engine.behavior.continuous_usage = False
    async with (
        httpx.AsyncClient(timeout=30) as c,
        c.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {t.key}"},
            json={"model": stack.small, "messages": MESSAGES, "stream": True},
        ) as r,
    ):
        n = 0
        async for line in r.aiter_lines():
            n += line.startswith("data: ")
            if n == 3:
                break
    [event] = await stack.wait_events(1)
    assert event.status == "aborted" and event.completion_tokens == 0
    metrics = stack.gateway.metrics.render().decode()
    assert f'loom_gateway_usage_missing_total{{model="{stack.small}"}} 1.0' in metrics


async def test_upstream_lost_mid_stream_is_not_retried(make_stack):
    stack = await make_stack(engines=("e1", "e2"))
    t = await stack.tenant()
    e1, e2 = stack.engines["e1"], stack.engines["e2"]
    e1.behavior.tokens = 10
    e1.behavior.drop_after = 3
    status, objs = await _stream_text(stack, t.key)
    assert status == 200
    content = [o for o in objs if isinstance(o, dict) and "choices" in o]
    assert "".join(o["choices"][0]["delta"].get("content") or "" for o in content) == (
        "tok1 tok2 tok3 "
    )
    assert objs[-2]["error"]["code"] == "upstream_lost"
    assert objs[-2]["error"]["type"] == "server_error"
    assert objs[-1] == "[DONE]"
    [event] = await stack.wait_events(1)
    assert event.status == "aborted" and event.completion_tokens == 3
    assert e2.requests == []  # tokens had reached the client: never retried
    assert await stack.reserved(t) == (0, 0)

    # The SDK surfaces the error chunk as an exception after the tokens.
    e2.behavior.tokens, e2.behavior.drop_after = 10, 3
    stream = await stack.openai(t).chat.completions.create(
        model=stack.small, messages=MESSAGES, stream=True
    )
    with pytest.raises(openai.APIError):
        async for _ in stream:
            pass


async def test_request_timeout_cuts_the_stream(make_stack):
    stack = await make_stack(request_timeout_s=1)
    t = await stack.tenant()
    stack.engine.behavior.tokens = 20
    stack.engine.behavior.token_delay_s = 0.3
    t0 = time.monotonic()
    _, objs = await _stream_text(stack, t.key)
    assert time.monotonic() - t0 < 3
    assert objs[-2]["error"]["code"] == "upstream_lost" and objs[-1] == "[DONE]"
    [event] = await stack.wait_events(1)
    assert event.status == "aborted"
    assert 1 <= event.completion_tokens <= 4


@pytest.mark.parametrize("stream", [False, True])
async def test_request_timeout_before_the_first_byte(make_stack, stream):
    """A replica that never answers is cut at LOOM_REQUEST_TIMEOUT_S, retries included,
    so the settle lands well inside the reservation's TTL."""
    stack = await make_stack(engines=("e1", "e2"), request_timeout_s=1)
    t = await stack.tenant()
    for e in stack.engines.values():
        e.behavior.first_token_delay_s = 3
    t0 = time.monotonic()
    with pytest.raises(openai.APIStatusError) as err:
        await stack.openai(t).chat.completions.create(
            model=stack.small, messages=MESSAGES, stream=stream
        )
    assert time.monotonic() - t0 < 2.5
    assert err.value.status_code == 502 and err.value.code == "upstream_lost"
    [event] = await stack.wait_events(1)
    assert event.cost_micros == 0 if stream else event.cost_micros > 0
    assert await stack.reserved(t) == (0, 0)
    assert stack.gateway.router.inflight("e1") == 0
    # A non-streaming call cut mid-flight is billed an estimate of the work done
    # (docs/m3-review-fixes-spec.md G4: aborted, usage_estimated, not usage_missing); a
    # stream cut before its first byte is an error and bills nothing.
    metrics = stack.gateway.metrics.render().decode()
    missing = f'loom_gateway_usage_missing_total{{model="{stack.small}"}} 1.0' in metrics
    estimated = f'loom_gateway_usage_estimated_total{{model="{stack.small}"}} 1.0' in metrics
    assert (event.status, missing, estimated) == (
        ("error", False, False) if stream else ("aborted", False, True)
    )


# ------------------------------------------------------------------ retries


@pytest.mark.parametrize("stream", [False, True])
async def test_retry_on_another_replica_before_first_byte(make_stack, stream):
    stack = await make_stack(engines=("e1", "e2"))
    t = await stack.tenant()
    e1, e2 = stack.engines["e1"], stack.engines["e2"]
    e1.behavior.fail_status = 503
    resp = await stack.openai(t).chat.completions.create(
        model=stack.small, messages=MESSAGES, stream=stream
    )
    if stream:
        text = "".join([c.choices[0].delta.content or "" async for c in resp if c.choices])
    else:
        text = resp.choices[0].message.content
    assert text == "tok1 tok2 tok3 tok4 tok5 "
    assert (len(e1.requests), len(e2.requests)) == (1, 1)
    [event] = await stack.wait_events(1)  # billed once
    assert event.status == "ok" and event.completion_tokens == 5
    # The failed replica is tried last for a while.
    await stack.openai(t).chat.completions.create(model=stack.small, messages=MESSAGES)
    assert (len(e1.requests), len(e2.requests)) == (1, 2)


async def test_retry_when_stream_dies_before_its_first_event(make_stack):
    stack = await make_stack(engines=("e1", "e2"))
    t = await stack.tenant()
    stack.engines["e1"].behavior.drop_after = -1  # 200, then the connection drops
    status, objs = await _stream_text(stack, t.key)
    assert status == 200 and objs[-1] == "[DONE]"
    assert not any(isinstance(o, dict) and "error" in o for o in objs)
    assert len(stack.engines["e2"].requests) == 1
    [event] = await stack.wait_events(1)
    assert event.status == "ok"


async def test_retry_on_connection_refused(make_stack, redis_client):
    stack = await make_stack()
    t = await stack.tenant()
    dead = Replica("dead", "https://127.0.0.1:9", "mock-pod-1", "pod-token-test")
    await set_ready(redis_client, stack.small, [dead, replica("e1", stack.ports["e1"])])
    r = await stack.openai(t).chat.completions.create(model=stack.small, messages=MESSAGES)
    assert r.choices[0].message.content
    metrics = stack.gateway.metrics.render().decode()
    assert f'loom_gateway_upstream_retries_total{{model="{stack.small}"}} 1.0' in metrics


async def test_every_replica_failing_is_502_and_unbilled(make_stack):
    stack = await make_stack(engines=("e1", "e2", "e3"))
    t = await stack.tenant()
    for e in stack.engines.values():
        e.behavior.fail_status = 500
    for stream in (False, True):
        with pytest.raises(openai.APIStatusError) as err:
            await stack.openai(t).chat.completions.create(
                model=stack.small, messages=MESSAGES, stream=stream
            )
        assert err.value.status_code == 502 and err.value.code == "upstream_lost"
    # One retry per request: two of the three replicas, never all three.
    assert sum(len(e.requests) for e in stack.engines.values()) == 4
    events = await stack.events()
    assert [(e.status, e.cost_micros) for e in events] == [("error", 0), ("error", 0)]
    assert await stack.reserved(t) == (0, 0)


# ------------------------------------------------------------------ mTLS


@pytest.mark.parametrize("case", ["no_client_cert", "rogue_client_cert", "wrong_server_name"])
async def test_mtls_is_enforced(make_stack, certs, redis_client, case):
    overrides: dict = {}
    if case == "no_client_cert":
        overrides = {"gateway_client_cert": None, "gateway_client_key": None}
    elif case == "rogue_client_cert":
        overrides = {
            "gateway_client_cert": str(certs.rogue_client_cert),
            "gateway_client_key": str(certs.rogue_client_key),
        }
    stack = await make_stack(**overrides)
    if case == "wrong_server_name":
        r = replica("e1", stack.ports["e1"])
        await set_ready(redis_client, stack.small, [Replica(r.id, r.url, "other-pod", r.token)])
    t = await stack.tenant()
    with pytest.raises(openai.APIStatusError) as err:
        await stack.openai(t).chat.completions.create(model=stack.small, messages=MESSAGES)
    assert err.value.status_code == 502
    assert stack.engine.requests == []  # nothing got past the handshake


async def test_plain_http_replica_for_local_dev(make_stack):
    stack = await make_stack(tls=False)
    t = await stack.tenant()
    r = await stack.openai(t).chat.completions.create(model=stack.small, messages=MESSAGES)
    assert r.usage.completion_tokens == 5


async def test_plain_http_replica_is_never_used_outside_dev(make_stack):
    """Outside LOOM_ENV=dev the pod token (and the prompt) never go over plain http."""
    stack = await make_stack(tls=False, env="prod")
    t = await stack.tenant()
    with pytest.raises(openai.APIStatusError) as e:
        await stack.openai(t).chat.completions.create(model=stack.small, messages=MESSAGES)
    assert e.value.status_code == 502 and e.value.code == "upstream_lost"
    assert stack.engine.requests == []
    assert await stack.reserved(t) == (0, 0)


# ------------------------------------------------------------------ revocation


async def _auth_refuses(stack, key: str, status: int, t0: float, limit_s: float) -> float:
    """Seconds from `t0` until the gateway refuses `key` with `status`.

    The gateway runs in this event loop, so this calls its Authenticator's `authenticate`
    (the first thing every request does, `app.py`) directly, every 10 ms, and returns
    when a call that refused the key had returned: when the gateway stopped accepting
    the key, to within one probe. Polling with whole requests instead (issue #69) also
    counted each accepted poll's round trip through the gateway and the engine, and the
    refusing request's own, which under `-n auto` CPU load passed 1 s by themselves."""
    authorization = f"Bearer {key}"
    while time.monotonic() - t0 < limit_s:
        try:
            await stack.gateway.auth.authenticate(authorization)
        except errors.ApiError as e:
            assert e.status == status, e
            return time.monotonic() - t0
        await asyncio.sleep(0.01)
    raise AssertionError(f"still not {status} after {limit_s} s")


async def _refused_request(stack, key: str) -> httpx.Response:
    async with httpx.AsyncClient() as c:
        return await c.post(
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": stack.small, "messages": MESSAGES, "max_tokens": 1},
        )


async def _revoke(pg_url: str, sql: str, arg: uuid.UUID) -> None:
    async with await psycopg.AsyncConnection.connect(pg_url) as conn:
        await conn.execute(sql, (arg,))  # type: ignore[arg-type]
        await conn.commit()


@pytest.mark.parametrize("listen", [True, False])
async def test_revoked_key_fails_within_5s(make_stack, listen):
    stack = await make_stack(auth_listen=listen)
    t = await stack.tenant(key_limits=HIGH_LIMITS, org_limits=HIGH_LIMITS)
    other = await stack.tenant(key_limits=HIGH_LIMITS, org_limits=HIGH_LIMITS)
    client = stack.openai(t)
    await client.chat.completions.create(model=stack.small, messages=MESSAGES, max_tokens=1)
    await client.chat.completions.create(model=stack.small, messages=MESSAGES, max_tokens=1)
    await _revoke(stack.pg_url, "UPDATE api_keys SET revoked_at = now() WHERE id = %s", t.key_id)
    t0 = time.monotonic()
    refused_s = await _auth_refuses(stack, t.key, 401, t0, 6.0)
    assert refused_s < 5.0
    if listen:
        assert refused_s < 1.0  # the NOTIFY dropped the cached record at once
    # A request now gets the refusal, within 5 s of the commit (contracts §6).
    r = await _refused_request(stack, t.key)
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key", r.text
    assert time.monotonic() - t0 < 5.0
    # Other keys are untouched.
    await stack.openai(other).chat.completions.create(
        model=stack.small, messages=MESSAGES, max_tokens=1
    )


async def test_suspended_org_fails_within_5s(stack):
    t = await stack.tenant(key_limits=HIGH_LIMITS, org_limits=HIGH_LIMITS)
    await stack.openai(t).chat.completions.create(
        model=stack.small, messages=MESSAGES, max_tokens=1
    )
    await _revoke(stack.pg_url, "UPDATE orgs SET status = 'suspended' WHERE id = %s", t.org_id)
    t0 = time.monotonic()
    refused_s = await _auth_refuses(stack, t.key, 403, t0, 6.0)
    assert refused_s < 1.0  # the NOTIFY dropped the org's cached records at once
    # A request now gets the refusal, within 5 s of the commit (contracts §6).
    r = await _refused_request(stack, t.key)
    assert r.status_code == 403 and r.json()["error"]["code"] == "org_suspended", r.text
    assert time.monotonic() - t0 < 5.0


# ------------------------------------------------------------------ tenants


async def test_cross_tenant_isolation(stack):
    a = await stack.tenant()
    b = await stack.tenant()
    poor = await stack.tenant(credit_micros=10)
    spoof = {
        "OpenAI-Organization": str(b.org_id),
        "X-Loom-Org-Id": str(b.org_id),
        "X-Loom-Request-Id": str(uuid.uuid4()),
    }
    client = stack.track(
        openai.AsyncOpenAI(
            base_url=f"{stack.url}/v1", api_key=a.key, max_retries=0, default_headers=spoof
        )
    )
    raw = await client.chat.completions.with_raw_response.create(
        model=stack.small, messages=MESSAGES, user=str(b.org_id)
    )
    assert raw.headers["x-loom-request-id"] != spoof["X-Loom-Request-Id"]
    stream = await client.chat.completions.create(model=stack.small, messages=MESSAGES, stream=True)
    async for _ in stream:
        pass
    events = await stack.wait_events(2)
    assert {(e.org_id, e.api_key_id) for e in events} == {(a.org_id, a.key_id)}
    assert await stack.usage(a) == sum(e.cost_micros for e in events)
    # B was never charged, never even loaded.
    assert await stack.redis.get(org_key(b.org_id, "usage")) is None

    # A key with no money cannot draw on another org's balance.
    poor_client = stack.track(
        openai.AsyncOpenAI(
            base_url=f"{stack.url}/v1",
            api_key=poor.key,
            max_retries=0,
            default_headers={"OpenAI-Organization": str(b.org_id)},
        )
    )
    with pytest.raises(openai.APIStatusError) as err:
        await poor_client.chat.completions.create(model=stack.small, messages=MESSAGES)
    assert err.value.status_code == 402
    assert await stack.redis.get(org_key(b.org_id, "usage")) is None
    assert len(await stack.events()) == 2


def _overshoot_diagnosis(
    watch: LoopWatch, others: list[str], records: list[logging.LogRecord]
) -> str:
    """Issue #74 (cause not found yet): every answer that was neither 200 nor 402, the
    gateway's refusal and auth-invalidation records with their error class, and what
    kept the shared event loop from running, per wave."""
    lines = ["answers neither 200 nor 402:", *(others or ["none"]), "gateway records:"]
    for r in records:
        msg = r.getMessage()
        fields = getattr(r, "fields", None) or {}
        if msg in ("redis unavailable", "postgres unavailable"):
            detail = f"error {fields.get('error')}"
        elif msg == "rejected" and fields.get("http_status") not in (402, None):
            detail = (
                f"{fields.get('code')} {fields.get('latency_ms')} ms {fields.get('request_id')}"
            )
        elif msg == "auth invalidation failed" and r.exc_info and r.exc_info[1]:
            detail = f"error {type(r.exc_info[1]).__name__}"
        else:
            continue
        w = watch.window_at(r.created)
        lines.append(f"  [{w.name if w else '?'}] {msg}: {detail}")
    return "\n".join([*lines, watch.report()])


async def test_balance_cannot_overshoot_under_concurrency(stack, caplog):
    """Contracts §6 worst-case overshoot: zero when the engine honours max_tokens."""
    async with LoopWatch() as watch:  # diagnostics only (#74): never asserted on
        watch.window("tenant, before wave 1")
        credit = 10_000
        t = await stack.tenant(credit_micros=credit, key_limits=HIGH_LIMITS, org_limits=HIGH_LIMITS)
        stack.engine.behavior.tokens = "max"  # every request generates its full max_tokens
        stack.engine.behavior.first_token_delay_s = 0.2
        others: list[str] = []  # answers neither 200 nor 402, for the failure message

        async def one(stream: bool) -> int:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(
                    f"{stack.url}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {t.key}"},
                    json={
                        "model": stack.small,
                        "messages": MESSAGES,
                        "max_tokens": 2000,
                        "stream": stream,
                    },
                )
                await r.aread()
                if r.status_code not in (200, 402) and (w := watch.current) is not None:
                    others.append(
                        f"  [{w.name}] +{time.perf_counter() - w.t0:.2f}s {r.status_code}"
                        f" {r.headers.get('x-loom-request-id')} {r.text[:200]}"
                    )
                return r.status_code

        statuses: list[int] = []
        for wave in range(1, 5):  # waves until the money runs out
            watch.window(f"wave {wave}")
            statuses += await asyncio.gather(*(one(i % 2 == 0) for i in range(40)))
    ok, refused = statuses.count(200), statuses.count(402)
    assert ok + refused == len(statuses), _overshoot_diagnosis(watch, others, caplog.records)
    assert ok >= 10 and refused > 0
    events = await stack.wait_events(ok)
    assert len(events) == ok
    assert all(e.completion_tokens == 2000 for e in events)
    usage = await stack.usage(t)
    assert usage == sum(e.cost_micros for e in events)
    assert usage <= credit  # zero overshoot
    assert await stack.reserved(t) == (0, 0)
    assert credit - usage < 1000  # and it was nearly all spent
