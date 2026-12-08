"""Metrics and logs: the Prometheus series exist and move; logs never carry prompts,
completions or keys."""

from __future__ import annotations

import logging
import re
import string
import uuid

import openai
import pytest

from loom_gateway.logs import JsonFormatter

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

# The prompt's distinctive part. Its letters are all outside 0-9a-f, so it cannot occur
# by chance in a logged uuid (request ids are uuid4), a hex token, a timestamp or a
# number; the old marker "4931" matched a request id's tail (issue #75).
SECRET_MARKER = "zqxvwkjy"
SECRET_PROMPT = f"my bank PIN is {SECRET_MARKER}, do not repeat it"
# Tail forced onto every uuid4 during the test: the old marker, and the tail of the
# request id that failed run 47003552140. Lines carrying ids are still checked.
ID_TAIL = "4931"


def test_secret_marker_cannot_occur_in_ids_or_numbers():
    marker = SECRET_MARKER.lower()
    # Nothing a log line carries by chance is made of these: uuids and hex tokens,
    # ISO timestamps (lowercased), decimal numbers.
    chance_chars = set(string.hexdigits.lower()) | set("-:.+t")
    assert chance_chars.isdisjoint(marker), marker
    # A uuid cannot end with the marker (the old "4931" could).
    with pytest.raises(ValueError):
        uuid.UUID(hex=uuid.uuid4().hex[: 32 - len(marker)] + marker)
    with pytest.raises(ValueError):
        float(marker)


async def test_metrics_and_logs(stack, caplog, monkeypatch):
    t = await stack.tenant()
    real_uuid4 = uuid.uuid4

    def uuid4_with_tail() -> uuid.UUID:
        return uuid.UUID(hex=real_uuid4().hex[: -len(ID_TAIL)] + ID_TAIL)

    monkeypatch.setattr(uuid, "uuid4", uuid4_with_tail)
    client = stack.openai(t)
    stack.engine.behavior.token_delay_s = 0.01
    with caplog.at_level(logging.DEBUG):
        await client.chat.completions.create(
            model=stack.small, messages=[{"role": "user", "content": SECRET_PROMPT}]
        )
        stream = await client.chat.completions.create(
            model=stack.small,
            messages=[{"role": "user", "content": SECRET_PROMPT}],
            stream=True,
        )
        async for _ in stream:
            pass
        await stack.wait_events(2)
        with pytest.raises(openai.AuthenticationError):
            await stack.openai("loom_sk_" + "x" * 12 + "_" + "y" * 40).chat.completions.create(
                model=stack.small, messages=[{"role": "user", "content": SECRET_PROMPT}]
            )

    fmt = JsonFormatter()
    lines = [fmt.format(r) for r in caplog.records if r.name.startswith("loom_gateway")]
    assert any('"msg":"request"' in ln for ln in lines)
    assert any('"msg":"rejected"' in ln for ln in lines)
    # The forced request ids reached the log lines that are checked below.
    rid = re.compile(r'"request_id":"[0-9a-f-]{32}' + ID_TAIL + '"')
    assert any(rid.search(ln) and '"msg":"rejected"' in ln for ln in lines)
    assert any(rid.search(ln) and '"msg":"request"' in ln for ln in lines)
    for ln in lines:
        assert SECRET_MARKER not in ln.lower() and "PIN" not in ln
        assert "tok1" not in ln  # completions either
        assert t.key not in ln and t.key[20:] not in ln

    text = stack.gateway.metrics.render().decode()
    m = stack.small
    for needle in (
        f'loom_gateway_requests_total{{endpoint="chat",model="{m}",status="200"}} 2.0',
        'loom_gateway_requests_total{endpoint="chat",model="-",status="401"} 1.0',
        'loom_gateway_errors_total{code="invalid_api_key"} 1.0',
        f'loom_gateway_ttft_seconds_count{{model="{m}"}} 1.0',
        f'loom_gateway_stream_tokens_per_second_count{{model="{m}"}} 1.0',
        f'loom_gateway_inflight_requests{{model="{m}"}} 0.0',
        'loom_gateway_overhead_seconds_count{phase="pre_dispatch"} 2.0',
        'loom_gateway_overhead_seconds_count{phase="settle"} 2.0',
        f'loom_gateway_tokens_total{{kind="completion",model="{m}"}} 10.0',
        # Gateway-to-pod RTT (plan §4 "Latency"): both responses; one new connection,
        # the stream reused it.
        f'loom_gateway_upstream_rtt_seconds_count{{model="{m}",replica="e1"}} 2.0',
        f'loom_gateway_upstream_connect_seconds_count{{model="{m}",phase="tls",replica="e1"}} 1.0',
    ):
        assert needle in text, needle
