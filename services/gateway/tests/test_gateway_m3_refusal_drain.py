"""A refusal before the body (contracts §8 step 1) drops the unread body first, within
bounds (M3 Stage B, m3-b: a 401 sent while Caddy was still forwarding the body reached
the client cut off).

Raw HTTP/1.1 over one socket against the gateway under uvicorn: the refusal comes only
once the whole body is in, complete, and the connection takes a second request. Past
LOOM_MAX_BODY_BYTES or `DISCARD_BODY_S` the refusal goes out without the rest; a declared
length over the cap (413) is not drained at all. A routing refusal (404 unknown path, 405
wrong method) is drained like an auth refusal.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

import loom_gateway.app as gateway_app
from loom_platform.apikeys import generate_api_key

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

BODY = json.dumps({"model": "x", "messages": [{"role": "user", "content": "hi" * 200}]}).encode()


async def connect(stack):  # type: ignore[no-untyped-def]
    host, port = stack.url.removeprefix("http://").split(":")
    return await asyncio.open_connection(host, int(port))


def head(key: str, length: int | None, path: str = "/v1/chat/completions") -> bytes:
    framing = f"Content-Length: {length}" if length is not None else "Transfer-Encoding: chunked"
    return (
        f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        f"Authorization: Bearer {key}\r\n{framing}\r\n\r\n"
    ).encode()


async def response(
    reader: asyncio.StreamReader, timeout_s: float = 10
) -> tuple[int, dict[str, str], bytes]:
    """One complete response: status, lower-cased headers, the whole Content-Length body."""
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout_s)
    lines = raw.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = dict(
        (k.strip().lower(), v.strip()) for k, v in (ln.split(":", 1) for ln in lines[1:] if ln)
    )
    body = await asyncio.wait_for(reader.readexactly(int(headers["content-length"])), timeout_s)
    return status, headers, body


async def nothing_yet(reader: asyncio.StreamReader, wait_s: float = 0.4) -> bool:
    try:
        await asyncio.wait_for(reader.read(1), wait_s)
    except TimeoutError:
        return True
    return False


@pytest.mark.parametrize("who", ["unknown", "malformed", "suspended"])
async def test_an_early_refusal_waits_for_the_body_and_keeps_the_connection(stack, who):
    if who == "unknown":
        key, want = generate_api_key().plaintext, (401, "invalid_api_key")
    elif who == "malformed":
        key, want = "not-a-key", (401, "invalid_api_key")
    else:
        key = (await stack.tenant(status="suspended")).key
        want = (403, None)
    reader, writer = await connect(stack)
    try:
        # Headers and half the body, then a pause: no refusal while the body is coming.
        writer.write(head(key, len(BODY)) + BODY[:100])
        await writer.drain()
        assert await nothing_yet(reader), "refused before the body was in"
        writer.write(BODY[100:])
        await writer.drain()
        status, headers, body = await response(reader)
        assert status == want[0]
        assert headers.get("connection", "").lower() != "close"
        err = json.loads(body)["error"]
        if want[1] is not None:
            assert err["code"] == want[1]
        # The same connection takes the next request.
        writer.write(b"GET /v1/models HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        status, _, body = await response(reader)
        assert status == 200 and json.loads(body)["object"] == "list"
    finally:
        writer.close()
    assert stack.engine.requests == []
    assert await stack.events() == []


@pytest.mark.parametrize(
    ("path", "want"),
    [("/v1/embeddings", (404, "not_found")), ("/v1/models", (405, "invalid_request"))],
)
async def test_a_routing_refusal_waits_for_the_body_and_keeps_the_connection(stack, path, want):
    """A path the gateway lacks (404) or a wrong method (405) is refused by routing, before
    the handler: it too comes only once the whole body is in."""
    reader, writer = await connect(stack)
    try:
        writer.write(head(generate_api_key().plaintext, len(BODY), path) + BODY[:100])
        await writer.drain()
        assert await nothing_yet(reader), "refused before the body was in"
        writer.write(BODY[100:])
        await writer.drain()
        status, headers, body = await response(reader)
        assert status == want[0]
        assert headers.get("connection", "").lower() != "close"
        assert json.loads(body)["error"]["code"] == want[1]
        writer.write(b"GET /v1/models HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        status, _, body = await response(reader)
        assert status == 200 and json.loads(body)["object"] == "list"
    finally:
        writer.close()
    assert stack.engine.requests == []
    assert await stack.events() == []


async def test_a_routing_refusal_without_a_body_is_at_once(stack, monkeypatch):
    monkeypatch.setattr(gateway_app, "DISCARD_BODY_S", 30)
    reader, writer = await connect(stack)
    try:
        t0 = time.monotonic()
        writer.write(b"GET /v1/embeddings HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        status, _, body = await response(reader, timeout_s=20)
        took = time.monotonic() - t0
    finally:
        writer.close()
    assert status == 404 and json.loads(body)["error"]["code"] == "not_found"
    assert took < 10, took  # well under the 30 s bound


async def test_a_stalled_body_is_waited_for_only_the_time_bound(stack, monkeypatch):
    monkeypatch.setattr(gateway_app, "DISCARD_BODY_S", 0.5)
    reader, writer = await connect(stack)
    try:
        writer.write(head(generate_api_key().plaintext, 1_000_000) + b'{"model":')
        await writer.drain()
        t0 = time.monotonic()
        status, _, body = await response(reader, timeout_s=10)
        took = time.monotonic() - t0
    finally:
        writer.close()
    assert status == 401 and json.loads(body)["error"]["code"] == "invalid_api_key"
    assert 0.4 <= took < 5, took


async def test_a_body_past_the_cap_is_not_drained_to_the_end(make_stack, monkeypatch):
    """Chunked (no declared length), more than LOOM_MAX_BODY_BYTES and never finished: the
    drop stops at the cap and the refusal goes out long before the time bound."""
    monkeypatch.setattr(gateway_app, "DISCARD_BODY_S", 30)
    stack = await make_stack(max_body_bytes=2048)
    reader, writer = await connect(stack)
    try:
        chunk = b"x" * 4096
        writer.write(head(generate_api_key().plaintext, None) + b"%x\r\n" % len(chunk) + chunk)
        writer.write(b"\r\n")
        await writer.drain()
        t0 = time.monotonic()
        status, _, _ = await response(reader, timeout_s=20)
        took = time.monotonic() - t0
    finally:
        writer.close()
    assert status == 401
    assert took < 10, took  # well under the 30 s bound


async def test_a_declared_length_over_the_cap_is_refused_without_draining(make_stack, monkeypatch):
    monkeypatch.setattr(gateway_app, "DISCARD_BODY_S", 30)
    stack = await make_stack(max_body_bytes=2048)
    reader, writer = await connect(stack)
    try:
        writer.write(head(generate_api_key().plaintext, 4096) + b'{"model":')
        await writer.drain()
        t0 = time.monotonic()
        status, _, body = await response(reader, timeout_s=20)
        took = time.monotonic() - t0
    finally:
        writer.close()
    assert status == 413 and json.loads(body)["error"]["code"] == "request_too_large"
    assert took < 10, took  # well under the 30 s bound
