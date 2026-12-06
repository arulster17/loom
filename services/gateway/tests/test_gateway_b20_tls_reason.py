"""B20's gateway half: the `upstream attempt failed` line carries the failure's reason
(docs/runbook-pod-ca.md, "Trust scan, every rollover"; docs/phase1-m3-acceptance.md B20).

The line used to hold only the exception's class, so a pod certificate the gateway
rejects and a refused connection both read `ConnectError`, and no trust filter could see
a trust failure. Now (`loom_gateway.upstream_error`) it keeps `error` and adds `reason`
(the message and what it wraps), `tls`, `tls_reason` and `trust`.

- The positive control in code: a real TLS handshake against a server whose certificate
  chains to a CA the gateway does not trust logs `tls` `verify_failed`, `tls_reason`
  `CERTIFICATE_VERIFY_FAILED` and `trust` true, and its JSON line is found by the
  runbook's filter (`$.msg` = `upstream attempt failed` and `$.trust` true) and by the
  raw marker `CERTIFICATE_VERIFY_FAILED`.
- A refused connection logs the same `error` (`ConnectError`) with a different reason
  (`ConnectionRefusedError`), no `tls` and `trust` false: the filter does not find it.
- The trust probe (`loom_gateway.trust_probe`): a request file makes the gateway send one
  handshake through its real upstream client; against the untrusted server it logs the
  same line with `probe` true, found by the same filter; against a trusted pod it logs
  that the certificate was accepted (the control failed).
- No pod token and no byte strings in the line.

The stack tests need Postgres and Redis; the handshake-only ones need neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import ssl
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from gateway_m3_cert_kit import chat, issue, new_ca
from gateway_testkit import (
    POD_TOKEN,
    SERVER_NAME,
    Certs,
    FakeEngine,
    mtls_server_config,
    replica,
    serve,
    set_ready,
)

from loom_gateway.logs import JsonFormatter
from loom_gateway.trust_probe import PROBE_FILE, TrustProbe, parse_request
from loom_gateway.upstream_error import REASON_MAX, TRUST_MARKERS, describe, plain

MSG = "upstream attempt failed"


def runbook_filter(doc: dict[str, Any]) -> bool:
    """The runbook's CloudWatch filter, `{ $.msg = "upstream attempt failed" && $.trust IS
    TRUE }`, on one parsed line."""
    return doc.get("msg") == MSG and doc.get("trust") is True


def lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    fmt = JsonFormatter()
    return [fmt.format(r) for r in caplog.records if r.getMessage() == MSG]


@contextlib.contextmanager
def refused_port() -> Iterator[int]:
    """A loopback port that refuses every connection while the block runs: bound, never
    listening, and held, so no other test (flake-check runs this file under `-n auto`)
    can take it in between, as it could a port freed after binding."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        yield int(s.getsockname()[1])


def untrusted_files(directory: Path) -> tuple[Path, Path]:
    """A pod server certificate (SAN mock-pod-1, 127.0.0.1) from a CA nobody trusts."""
    leaf = issue(new_ca("loom-b20-untrusted"), server=True)
    directory.mkdir(parents=True, exist_ok=True)
    crt, key = directory / "untrusted.crt", directory / "untrusted.key"
    crt.write_bytes(leaf.cert_pem())
    key.write_bytes(leaf.key_pem())
    return crt, key


def untrusted_server(certs: Certs, directory: Path) -> Any:
    """A pod (FakeEngine behind uvicorn's mTLS) that accepts the gateway's client
    certificate but presents one from an untrusted CA."""
    crt, key = untrusted_files(directory)
    return serve(
        FakeEngine("untrusted").app(),
        ssl_certfile=str(crt),
        ssl_keyfile=str(key),
        ssl_ca_certs=str(certs.ca),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
    )


def gateway_tls(certs: Certs) -> ssl.SSLContext:
    """The gateway's upstream context (routing.TlsSource._build): the pod CA only, TLS
    1.3, the client certificate."""
    ctx = ssl.create_default_context(cafile=str(certs.ca))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(certs.client_cert), str(certs.client_key))
    return ctx


async def handshake_error(certs: Certs, port: int) -> httpx.HTTPError:
    async with httpx.AsyncClient(verify=gateway_tls(certs), trust_env=False, timeout=10) as c:
        try:
            await c.get(
                f"https://127.0.0.1:{port}/health",
                headers={"X-Loom-Pod-Token": POD_TOKEN},
                extensions={"sni_hostname": SERVER_NAME},
            )
        except httpx.HTTPError as e:
            return e
    raise AssertionError("the request succeeded")


# ------------------------------------------------------------------ handshakes alone


async def test_an_untrusted_pod_certificate_reads_as_a_trust_failure(
    certs: Certs, tmp_path: Path
) -> None:
    async with untrusted_server(certs, tmp_path) as port:
        e = await handshake_error(certs, port)
    assert type(e).__name__ == "ConnectError"
    f = describe(e, secrets=(POD_TOKEN,))
    assert f.error == "ConnectError", "the old field changed"
    assert f.tls == "verify_failed", f
    assert f.tls_reason == "CERTIFICATE_VERIFY_FAILED", f
    assert f.trust is True, f
    assert "CERTIFICATE_VERIFY_FAILED" in f.reason, f.reason
    assert "certificate verify failed" in f.reason, f.reason
    assert len(f.reason) <= REASON_MAX


async def test_a_refused_connection_reads_differently_and_is_not_a_trust_failure(
    certs: Certs,
) -> None:
    with refused_port() as port:
        e = await handshake_error(certs, port)
    assert type(e).__name__ == "ConnectError"
    f = describe(e, secrets=(POD_TOKEN,))
    assert f.error == "ConnectError"
    assert f.tls is None and f.tls_reason is None, f
    assert f.trust is False, f
    assert "ConnectionRefusedError" in f.reason, f.reason
    assert not any(m in f.reason for m in TRUST_MARKERS), f.reason


async def test_a_trusted_pod_answers(certs: Certs, tmp_path: Path) -> None:
    """The control's other side: the same client trusts a pod from its own CA."""
    async with (
        serve(FakeEngine("trusted").app(), **mtls_server_config(certs)) as port,
        httpx.AsyncClient(verify=gateway_tls(certs), trust_env=False) as c,
    ):
        url = f"https://127.0.0.1:{port}/health"
        r = await c.get(url, extensions={"sni_hostname": SERVER_NAME})
    assert r.status_code == 200


# ------------------------------------------------------------------ the reason itself


def test_tls_alerts_from_the_peer_are_trust_failures() -> None:
    for reason, trust in (
        ("TLSV1_ALERT_UNKNOWN_CA", True),
        ("SSLV3_ALERT_BAD_CERTIFICATE", True),
        ("TLSV13_ALERT_CERTIFICATE_REQUIRED", True),
        ("SSLV3_ALERT_CERTIFICATE_EXPIRED", True),
        ("TLSV1_ALERT_INTERNAL_ERROR", False),
    ):
        inner = ssl.SSLError(1, f"[SSL: {reason}] alert (_ssl.c:1000)")
        e = httpx.ReadError(f"[SSL: {reason}] alert (_ssl.c:1000)")
        e.__cause__ = inner
        f = describe(e)
        assert f.tls == "peer_alert" and f.tls_reason == reason, f
        assert f.trust is trust, (reason, f)


def test_other_tls_errors_are_tls_but_not_trust() -> None:
    e = httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF (_ssl.c:1000)")
    e.__cause__ = ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF (_ssl.c:1000)")
    f = describe(e)
    assert f.tls == "tls_error" and f.trust is False, f


def test_a_marker_anywhere_in_the_reason_is_a_trust_failure() -> None:
    e = httpx.RemoteProtocolError("peer said: certificate required")
    assert describe(e).trust is True
    long = httpx.ReadError("x" * (2 * REASON_MAX) + " CERTIFICATE_VERIFY_FAILED")
    f = describe(long)
    assert f.trust is True and len(f.reason) <= REASON_MAX, "a marker past the cut was lost"


def test_the_pod_token_and_byte_strings_never_reach_the_reason() -> None:
    e = httpx.LocalProtocolError(
        f"Illegal header value b'{POD_TOKEN}' after bytearray(b'HTTP/1.1 200 OK\\r\\nx: y')"
    )
    e.__cause__ = ValueError(f"token {POD_TOKEN} rejected")
    f = describe(e, secrets=(POD_TOKEN,))
    assert POD_TOKEN not in f.reason, f.reason
    assert "HTTP/1.1" not in f.reason and "b'" not in f.reason, f.reason
    assert "<redacted>" in f.reason


def test_a_failure_without_an_exception_keeps_its_word() -> None:
    f = plain("status 502")
    assert f.fields() == {
        "error": "status 502",
        "reason": "status 502",
        "tls": None,
        "tls_reason": None,
        "trust": False,
    }


def test_probe_requests_are_checked() -> None:
    ok = json.dumps({"url": "https://caddy:443/", "server_name": "api.jacamar.dev"}).encode()
    assert parse_request(ok) == ("https://caddy:443/", "api.jacamar.dev")
    assert parse_request(b'{"url": "https://caddy/"}') == ("https://caddy/", "caddy")
    for bad in (b"", b"[]", b'{"url": "http://caddy/"}', b'{"url": 1}', b"x" * 5000):
        with pytest.raises(ValueError):
            parse_request(bad)


# ------------------------------------------------------------------ through the gateway


async def route_to(stack: Any, port: int, rid: str) -> None:
    await set_ready(stack.redis, stack.small, [replica(rid, port)])


async def test_the_gateway_logs_an_untrusted_pod_as_a_trust_failure(
    make_stack: Any, certs: Certs, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stack = await make_stack()
    tenant = await stack.tenant()
    port = await stack.track_server(untrusted_server(certs, tmp_path))
    await route_to(stack, port, "untrusted")
    caplog.set_level(logging.WARNING, logger="loom_gateway.request")
    assert await chat(stack, tenant.key, stack.small) == 502

    [line] = lines(caplog)
    doc = json.loads(line)
    assert runbook_filter(doc), doc
    assert doc["error"] == "ConnectError" and doc["replica"] == "untrusted"
    assert doc["tls"] == "verify_failed" and doc["tls_reason"] == "CERTIFICATE_VERIFY_FAILED"
    assert doc["probe"] is False
    assert "CERTIFICATE_VERIFY_FAILED" in line  # the raw marker filter finds it too
    assert POD_TOKEN not in line and tenant.key not in line


async def test_the_gateway_logs_a_refused_pod_without_a_trust_reason(
    make_stack: Any, caplog: pytest.LogCaptureFixture
) -> None:
    stack = await make_stack()
    tenant = await stack.tenant()
    caplog.set_level(logging.WARNING, logger="loom_gateway.request")
    with refused_port() as port:
        await route_to(stack, port, "gone")
        assert await chat(stack, tenant.key, stack.small) == 502

    [line] = lines(caplog)
    doc = json.loads(line)
    assert not runbook_filter(doc), doc
    assert doc["error"] == "ConnectError" and doc["replica"] == "gone"
    assert doc["tls"] is None and doc["trust"] is False and doc["probe"] is False
    assert "ConnectionRefusedError" in doc["reason"], doc["reason"]
    assert not any(m in line for m in TRUST_MARKERS), line


async def wait_line(caplog: pytest.LogCaptureFixture, msg: str, timeout_s: float = 10) -> str:
    fmt = JsonFormatter()
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        found = [fmt.format(r) for r in caplog.records if r.getMessage() == msg]
        if found:
            assert len(found) == 1, found
            return found[0]
        assert asyncio.get_running_loop().time() < deadline, f"no {msg!r} line"
        await asyncio.sleep(0.1)


def request_probe(directory: Path, port: int) -> Path:
    path = directory / PROBE_FILE
    tmp = directory / f".{PROBE_FILE}.tmp"
    tmp.write_text(
        json.dumps({"url": f"https://127.0.0.1:{port}/health", "server_name": SERVER_NAME})
    )
    tmp.replace(path)  # as the runbook writes it: whole, by a rename
    return path


async def test_the_trust_probe_is_found_by_the_runbooks_filter(
    make_stack: Any, certs: Certs, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    stack = await make_stack(settle_spool_path=str(spool_dir / "settle-spool.jsonl"))
    assert stack.gateway.trust_probe is not None
    port = await stack.track_server(untrusted_server(certs, tmp_path / "untrusted"))
    caplog.set_level(logging.WARNING, logger="loom_gateway.request")
    path = request_probe(spool_dir, port)

    doc = json.loads(line := await wait_line(caplog, MSG))
    assert not path.exists(), "the request file was not consumed"
    assert runbook_filter(doc), doc
    assert doc["probe"] is True and doc["replica"] == "trust-probe" and doc["model"] is None
    assert doc["tls"] == "verify_failed" and "CERTIFICATE_VERIFY_FAILED" in doc["reason"]
    assert POD_TOKEN not in line
    # It is no pod attempt: nothing counted against a replica.
    assert stack.gateway.metrics.registry.get_sample_value(
        "loom_gateway_upstream_failures_total", {"model": stack.small, "replica": "trust-probe"}
    ) in (None, 0.0)


async def test_a_trust_probe_against_a_trusted_server_says_the_control_failed(
    make_stack: Any, certs: Certs, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    stack = await make_stack(settle_spool_path=str(spool_dir / "settle-spool.jsonl"))
    port = await stack.track_server(serve(FakeEngine("ok").app(), **mtls_server_config(certs)))
    caplog.set_level(logging.WARNING, logger="loom_gateway.request")
    request_probe(spool_dir, port)

    accepted = "trust probe: the upstream TLS context accepted the server's certificate"
    doc = json.loads(await wait_line(caplog, accepted))
    assert doc["level"] == "error" and doc["probe"] is True and doc["status"] == 200
    assert not lines(caplog), "an accepted handshake was logged as a failure"


async def test_a_bad_probe_request_is_refused_and_removed(
    certs: Certs, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / PROBE_FILE
    path.write_text('{"url": "http://plain/"}')
    async with httpx.AsyncClient(verify=gateway_tls(certs), trust_env=False) as c:
        probe = TrustProbe(c, path)
        caplog.set_level(logging.ERROR, logger="loom_gateway.request")
        assert await probe.check() is None
    assert not path.exists()
    assert any("trust probe: request refused" in r.getMessage() for r in caplog.records)
