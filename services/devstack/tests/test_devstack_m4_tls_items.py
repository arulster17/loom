"""C1, C2, C3 (box side) and C17 (docs/phase1-m4-spec.md §4) on the driver's fakes: a
`serving_pods` row and pool hash, the poolmgr container's `m4_tls_ops` answered by a
fake pod (its proxy log, pid and certificate; the log scan and C3's signing are the real
functions), the public gateway as an `httpx.MockTransport`, and a clock that moves only
when slept on. Every test also checks that the pod token and the tenant's key never
reach an argv, a script's stdin, stdout or the report.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from devstack_m4_driver_kit import Kit, make_ctx
from devstack_m4_tls_kit import make_pod_ca

from loom_devstack import m4_items_tls as tls
from loom_devstack import m4_tls_ops as ops
from loom_devstack.acceptance import AcceptanceError, Call, ItemResult
from loom_devstack.m4_session import Lead, NotRun, SessionCtx, Tenant

POD = "pod8babc123"
IP, PORT, SSH = "198.51.100.7", 40001, 40022
EIP = "44.212.10.20"
LAPTOP = "203.0.114.9"
TOKEN = "pod-token-must-never-leak-5f3a"
KEY = "sk-loom-tenant-key-must-never-leak"


def data_of(stdin: str) -> Any:
    """`M4_DATA` as `m4_session.with_data` put it into the program text."""
    for line in stdin.splitlines():
        if line.startswith("M4_DATA = "):
            arg = line[len("M4_DATA = __import__('json').loads(") : -1]
            return json.loads(json.loads(arg))
    raise AssertionError("no M4_DATA in the program")


class FakePod:
    """The pod as `m4_tls_ops` sees it: the proxy's log, pid and server certificate."""

    def __init__(self, k: Kit) -> None:
        self.k = k
        self.log = b""
        self.pid = 4242
        self.alive = True
        self.serial = "a1"
        self.not_before = "2026-12-07T11:00:00+00:00"
        self.peer_calls = 0
        self.wrong_name_refused = True
        self.san = [POD]

    def line(self, message: str, at: dt.datetime | None = None, level: str = "WARNING") -> None:
        t = at or self.k.clock.now()
        stamp = t.strftime("%Y-%m-%d %H:%M:%S") + f",{t.microsecond // 1000:03d}"
        self.log += f"{stamp} {level} loom_podproxy {message}\n".encode()

    def proxy_state(self, args: list[str], stdin: str) -> str:
        d = data_of(stdin)
        assert (d["host"], d["ssh_port"], d["pod_id"]) == (IP, SSH, POD)
        off = d["offset"]
        head = f"pid={self.pid}\nalive={int(self.alive)}\nsize={len(self.log)}\n---log---\n"
        raw = head.encode() + (b"" if off is None else self.log[off:])
        return json.dumps(ops.parse_proxy_state(raw, off, d["patterns"], d["ip"]))

    def peer(self, args: list[str], stdin: str) -> str:
        d = data_of(stdin)
        assert (d["host"], d["port"], d["server_name"]) == (IP, PORT, POD)
        self.peer_calls += 1
        return json.dumps(
            {
                "san": self.san,
                "cn": POD,
                "serial": self.serial,
                "not_before": self.not_before,
                "not_after": "2026-12-14T11:00:00+00:00",
                "tls_version": "TLSv1.3",
                "wrong_name_refused": self.wrong_name_refused,
                "wrong_name_error": "SSLCertVerificationError: CERTIFICATE_VERIFY_FAILED",
            }
        )


def box(tmp_path: Path, **args: Any) -> tuple[SessionCtx, Kit, FakePod]:
    ctx, k = make_ctx(tmp_path, **args)
    k.platform.add_row(
        POD, ready=True, public_ip=IP, proxy_port=PORT, ssh_port=SSH, data_center="EU-RO-1"
    )
    k.platform.pools[ctx.model]["replicas"][0]["token"] = TOKEN
    pod = FakePod(k)
    k.runner.scripts["tls-proxy-state"] = pod.proxy_state
    k.runner.scripts["tls-peer"] = pod.peer
    ctx.tenant = Tenant("org-1", KEY)
    ctx.poolmgr.forbidden.add(KEY)
    return ctx, k, pod


def assert_no_secrets(ctx: SessionCtx, k: Kit, *texts: str) -> None:
    blobs = [json.dumps(c) for c in k.runner.calls] + [s or "" for s in k.runner.stdins]
    blobs.append(json.dumps(ctx.report.to_json(), default=str))
    blobs += list(texts)
    for blob in blobs:
        assert TOKEN not in blob
        assert KEY not in blob


# ---------------------------------------------------------------------------- the gateway


def sse(*events: dict[str, Any]) -> Iterator[bytes]:
    for e in events:
        yield f"data: {json.dumps(e)}\n\n".encode()
    yield b"data: [DONE]\n\n"


def usage(prompt: int, completion: int, *, cost: int | None = None, cached: int = 0) -> Any:
    u: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": cached},
    }
    if cost is not None:
        u["cost_micros"] = cost
    return u


class Gateway:
    """The public gateway for the SDK calls: completions and chat, streamed with
    per-chunk usage (when asked) and a final usage chunk with `cost_micros`."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.n = 0
        self.per_chunk_usage = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        body = json.loads(request.content)
        self.requests.append(body)
        self.n += 1
        rid = f"00000000-0000-0000-0000-{self.n:012d}"
        chat = request.url.path.endswith("/chat/completions")
        prompt_text = body["messages"][0]["content"] if chat else body["prompt"]
        prompt = 90 if len(prompt_text) > 200 else 12
        cached = 80 if chat and not body.get("stream") and prompt == 90 else 0
        headers = {"x-loom-request-id": rid, "x-loom-cost-micros": "40"}
        if not body.get("stream"):
            u = usage(prompt, 4, cost=40, cached=cached)
            if chat:
                doc = {
                    "id": rid,
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok then"},
                            "finish_reason": "length",
                        }
                    ],
                    "usage": u,
                }
            else:
                doc = {
                    "id": rid,
                    "object": "text_completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {"index": 0, "text": "1 2 3", "finish_reason": "length", "logprobs": None}
                    ],
                    "usage": u,
                }
            return httpx.Response(200, json=doc, headers=headers)
        assert body["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
        events = []
        for i in range(3):
            choice: dict[str, Any] = (
                {"index": 0, "delta": {"content": f"w{i} "}, "finish_reason": None}
                if chat
                else {"index": 0, "text": f"w{i} ", "finish_reason": None, "logprobs": None}
            )
            event: dict[str, Any] = {
                "id": rid,
                "object": "chat.completion.chunk" if chat else "text_completion",
                "created": 1,
                "model": body["model"],
                "choices": [choice],
            }
            if self.per_chunk_usage:
                event["usage"] = usage(prompt, i + 1)
            events.append(event)
        events.append(
            {
                "id": rid,
                "object": "chat.completion.chunk" if chat else "text_completion",
                "created": 1,
                "model": body["model"],
                "choices": [],
                "usage": usage(prompt, 3, cost=40),
            }
        )
        return httpx.Response(
            200, headers=headers | {"content-type": "text/event-stream"}, content=sse(*events)
        )


def public_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(
        base_url="https://api.example.test/v1",
        headers={"Authorization": f"Bearer {KEY}"},
        transport=httpx.MockTransport(handler),
    )


# ---------------------------------------------------------------------------- C1


def c1_box(tmp_path: Path) -> tuple[SessionCtx, Kit, FakePod, Gateway]:
    ctx, k, pod = box(tmp_path)
    gw = Gateway()
    ctx.http = public_client(gw)
    ctx.shared["wake"] = {
        "status": 503,
        "code": "model_unavailable",
        "retry_after_s": "240",
        "at": k.clock.now().isoformat(),
    }
    return ctx, k, pod, gw


def test_c1_passes_and_hands_c4_its_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, k, _pod, gw = c1_box(tmp_path)
    res = ItemResult("c1", "")
    tls.c1(ctx, res)
    calls = ctx.shared["c1_calls"]
    assert len(calls) == 4 and all(isinstance(c, Call) for c in calls)
    assert gw.requests[2]["messages"] == gw.requests[3]["messages"]  # the same prompt twice
    assert gw.requests[2]["stream"] is True and not gw.requests[3].get("stream")
    assert calls[3].cached_tokens == 80
    assert [c.prompt_tokens for c in calls] == [12, 12, 90, 90]
    assert ctx.shared["c1_stream_usage"]["chat_stream"] == {
        "chunks": 4,
        "choice_chunks": 3,
        "choice_chunks_with_usage": 3,
    }
    assert res.numbers["pod_id"] == POD and res.numbers["data_center"] == "EU-RO-1"
    assert res.numbers["url"] == f"https://{IP}:{PORT}"
    assert res.numbers["tls"]["san"] == [POD]
    assert res.numbers["wake"] == {
        "status": 503,
        "code": "model_unavailable",
        "retry_after_s": "240",
    }
    canaries = [c for c in ctx.report.canaries if any(c in json.dumps(r) for r in gw.requests)]
    assert len(canaries) == 3  # each prompt carries one (the repeat shares its canary)
    assert k.runner.script_calls == [["tls-peer"]]
    assert_no_secrets(ctx, k, capsys.readouterr().out)


def test_c1_fails_on_a_wrong_pool_hash_san_or_name_check(tmp_path: Path) -> None:
    ctx, k, pod, _ = c1_box(tmp_path)
    k.platform.pools[ctx.model]["replicas"][0]["url"] = f"https://{IP}:40999"
    pod.san = ["other-pod"]
    pod.wrong_name_refused = False
    ctx.shared["wake"]["status"] = 200
    with pytest.raises(AcceptanceError) as e:
        tls.c1(ctx, ItemResult("c1", ""))
    text = str(e.value)
    assert "503" in text and "URL" in text and "SAN" in text and "another name" in text
    assert TOKEN not in text


def test_c1_records_chunks_without_usage_for_c4(tmp_path: Path) -> None:
    ctx, _, _, gw = c1_box(tmp_path)
    gw.per_chunk_usage = False
    tls.c1(ctx, ItemResult("c1", ""))  # C4 checks it, not C1
    assert ctx.shared["c1_stream_usage"]["completions_stream"]["choice_chunks_with_usage"] == 0


def test_c1_needs_the_drivers_wake(tmp_path: Path) -> None:
    ctx, _, _, _ = c1_box(tmp_path)
    del ctx.shared["wake"]
    with pytest.raises(AcceptanceError, match="wake"):
        tls.c1(ctx, ItemResult("c1", ""))


# ---------------------------------------------------------------------------- C2


def c2_result(no_token: int = 403, no_cert_bytes: int = 0) -> dict[str, Any]:
    refused = {"handshake": True, "response_bytes": no_cert_bytes, "http_status": None}
    return {
        "no_cert": refused | {"end": "SSLError: TLSV13_ALERT_CERTIFICATE_REQUIRED"},
        "throwaway_ca": {"handshake": True, "response_bytes": 0, "http_status": None}
        | {"end": "SSLError: TLSV1_ALERT_UNKNOWN_CA"},
        "no_token": {"handshake": True, "response_bytes": 120, "http_status": no_token}
        | {"end": "eof"},
    }


def test_c2_passes_with_two_handshake_failures_and_a_403(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, k, pod = box(tmp_path, elastic_ip=EIP)
    pod.line(f"TLS handshake with {EIP} failed: an older one, before C2")

    def probes(args: list[str], stdin: str) -> str:
        assert data_of(stdin) == {"host": IP, "port": PORT, "server_name": POD}
        pod.line(f"TLS handshake with {EIP} failed: PEER_DID_NOT_RETURN_A_CERTIFICATE")
        pod.line(f"TLS handshake with {EIP} failed: CERTIFICATE_VERIFY_FAILED")
        pod.line(f"{EIP} GET /health -> 403 0B 0.4ms", level="INFO")
        return json.dumps(c2_result())

    k.runner.scripts["tls-c2"] = probes
    res = ItemResult("c2", "")
    tls.c2(ctx, res)
    assert res.numbers["log"] == {"handshake_failed": 2, "refused": 0, "rotated": False}
    assert res.numbers["cases"]["no_token"]["http_status"] == 403
    assert k.clock.t == 0  # the lines were there at the first read
    assert_no_secrets(ctx, k, capsys.readouterr().out)


def test_c2_fails_on_a_response_a_missing_line_or_no_403(tmp_path: Path) -> None:
    ctx, k, pod = box(tmp_path, elastic_ip=EIP)

    def probes(args: list[str], stdin: str) -> str:
        pod.line(f"TLS handshake with {EIP} failed: CERTIFICATE_VERIFY_FAILED")
        return json.dumps(c2_result(no_token=200, no_cert_bytes=55))

    k.runner.scripts["tls-c2"] = probes
    with pytest.raises(AcceptanceError) as e:
        tls.c2(ctx, ItemResult("c2", ""))
    text = str(e.value)
    assert "no_cert: an HTTP response" in text and "no_token: 200" in text
    assert "1 'TLS handshake with <EIP> failed' lines, not 2" in text
    assert k.clock.t >= tls.LOG_SETTLE_S  # it waited for the second line, then gave up


def test_c2_needs_the_elastic_ip(tmp_path: Path) -> None:
    ctx, _, _ = box(tmp_path, elastic_ip=None)
    with pytest.raises(AcceptanceError, match="elastic-ip"):
        tls.c2(ctx, ItemResult("c2", ""))


# ---------------------------------------------------------------------------- C3


def c3_box(tmp_path: Path) -> tuple[SessionCtx, Kit, FakePod]:
    ctx, k, pod = box(tmp_path, other_ip=LAPTOP)
    pki = make_pod_ca(tmp_path / "pki")
    ctx.c3_csr = tls.make_key_and_csr(tmp_path / "laptop")
    k.runner.scripts["tls-sign-csr"] = lambda args, stdin: json.dumps(
        ops.sign_csr(
            data_of(stdin)["csr"],
            ca_cert_pem=pki.ca_cert.read_bytes(),
            ca_key_pem=pki.ca_key.read_bytes(),
            trust_pem=pki.bundle.read_bytes(),
            now=k.clock.now(),
        )
    )
    return ctx, k, pod


def at(k: Kit, when: float, fn: Callable[[], None]) -> None:
    done = False

    def hook(t: float) -> None:
        nonlocal done
        if t >= when and not done:
            done = True
            fn()

    k.clock.on_sleep.append(hook)


def laptop_report(ctx: SessionCtx, k: Kit, serial: str, **over: Any) -> dict[str, Any]:
    doc = {
        "item": "c3",
        "serial": serial,
        "tcp_connected": True,
        "bytes_received": 0,
        "server_hello": False,
        "handshake_completed": False,
        "key_matches": True,
        "valid_at_probe": True,
        "probe_time": k.clock.now().isoformat(),
        "key_deleted": True,
        "cert_deleted": True,
        "laptop_ip": LAPTOP,
        "pass": True,
    }
    return doc | over


def test_c3_passes_on_the_refused_line_and_the_laptops_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, k, pod = c3_box(tmp_path)
    pod.line(f"refused connection from {LAPTOP}: source address not allowed")  # before C3
    res = ItemResult("c3", "")
    serial: list[str] = []

    def probe() -> None:
        pod.line("refused connection from 192.0.2.50: source address not allowed")  # a scanner
        pod.line(f"refused connection from {LAPTOP}: source address not allowed")

    def answer() -> None:
        path = ctx.manual_path("c3")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(laptop_report(ctx, k, serial[0])))

    at(k, 20, probe)
    at(k, 30, answer)
    k.clock.on_sleep.insert(0, lambda t: serial or serial.append(res.numbers["serial"]))
    tls.c3(ctx, res, Lead("c10"))
    out = capsys.readouterr().out
    assert res.numbers["log"]["refused"] == 1
    assert res.numbers["log"]["refused_in_validity"] == 1
    assert res.numbers["log"]["handshake"] == 0 and res.numbers["log"]["other_lines"] == 0
    assert res.numbers["laptop"]["serial"] == res.numbers["serial"]
    assert res.numbers["ca_in_trust"] is True
    assert ctx.report.manual[-1]["answered"] is True
    assert k.clock.t == 30  # it stopped as soon as it had both
    # What the operator copies to the laptop: the certificate, the pod and its id.
    assert f"--pod {IP}:{PORT} --server-name {POD} --client-cert " in out
    assert not res.notes
    assert_no_secrets(ctx, k, out)


def test_c3_without_the_other_ip_hosts_report_is_not_run(tmp_path: Path) -> None:
    """The box half alone is not C3's pass row (§9 Q11): without the report C3 is NOT RUN
    (the session incomplete), even after C10 ended. The old rule passed on the box half."""
    ctx, k, pod = c3_box(tmp_path)
    lead = Lead("c10")
    at(k, 10, lambda: pod.line(f"refused connection from {LAPTOP}: source address not allowed"))
    at(k, 60, lead.done.set)
    res = ItemResult("c3", "")
    with pytest.raises(NotRun, match="report was not handed"):
        tls.c3(ctx, res, lead)
    assert res.numbers["laptop"] is None and res.numbers["log"]["refused"] == 1
    assert k.clock.t >= ctx.manual_timeout_s


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"laptop_ip": None}, "its address None is not --other-ip"),
        ({"laptop_ip": "8.8.8.8"}, "its address 8.8.8.8 is not --other-ip"),
        ({"cert_deleted": False}, "certificate file was not deleted"),
        ({"pass": False}, "its own probe did not pass"),
        ({"key_deleted": None}, "key file was not deleted"),
    ],
)
def test_c3_fails_on_a_report_missing_a_check(
    tmp_path: Path, over: dict[str, Any], why: str
) -> None:
    ctx, k, pod = c3_box(tmp_path)
    res = ItemResult("c3", "")

    def both() -> None:
        pod.line(f"refused connection from {LAPTOP}: source address not allowed")
        path = ctx.manual_path("c3")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(laptop_report(ctx, k, res.numbers["serial"], **over)))

    at(k, 10, both)
    with pytest.raises(AcceptanceError, match=why):
        tls.c3(ctx, res, Lead("c10"))


def test_c3_is_not_run_when_no_probe_arrives(tmp_path: Path) -> None:
    ctx, k, pod = c3_box(tmp_path)
    at(k, 10, lambda: pod.line("refused connection from 192.0.2.50: source address not allowed"))
    with pytest.raises(NotRun, match="no probe"):
        tls.c3(ctx, ItemResult("c3", ""), Lead("c10"))
    assert k.clock.t >= ctx.manual_timeout_s


def test_c3_fails_when_the_probe_reached_tls(tmp_path: Path) -> None:
    ctx, k, pod = c3_box(tmp_path)
    at(k, 10, lambda: pod.line(f"TLS handshake with {LAPTOP} failed: PEER_DID_NOT_RETURN"))
    with pytest.raises(AcceptanceError, match="got past the address check"):
        tls.c3(ctx, ItemResult("c3", ""), Lead("c10"))


def test_c3_fails_on_a_laptop_report_that_saw_bytes(tmp_path: Path) -> None:
    ctx, k, pod = c3_box(tmp_path)
    res = ItemResult("c3", "")

    def both() -> None:
        pod.line(f"refused connection from {LAPTOP}: source address not allowed")
        path = ctx.manual_path("c3")
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = laptop_report(ctx, k, res.numbers["serial"], bytes_received=7, server_hello=True)
        path.write_text(json.dumps(doc))

    at(k, 10, both)
    with pytest.raises(AcceptanceError) as e:
        tls.c3(ctx, res, Lead("c10"))
    assert "7 bytes back" in str(e.value) and "ServerHello" in str(e.value)


def test_c3_without_its_arguments_is_not_run(tmp_path: Path) -> None:
    ctx, _, _ = box(tmp_path, other_ip=None)
    with pytest.raises(NotRun, match="other-ip"):
        tls.c3(ctx, ItemResult("c3", ""), Lead("c10"))


def test_c3_refuses_a_certificate_outside_the_trust_bundle(tmp_path: Path) -> None:
    ctx, k, _ = c3_box(tmp_path)
    good = k.runner.scripts["tls-sign-csr"]
    k.runner.scripts["tls-sign-csr"] = lambda a, s: json.dumps(
        json.loads(good(a, s)) | {"ca_in_trust": False}
    )
    with pytest.raises(AcceptanceError, match="trust bundle"):
        tls.c3(ctx, ItemResult("c3", ""), Lead("c10"))
    assert not ctx.report.manual  # nothing printed for the laptop


# ---------------------------------------------------------------------------- C17


class Db:
    def __init__(self, status: str = "ok") -> None:
        self.status = status
        self.asked: list[list[str]] = []

    def usage(self, ids: list[str], timeout_s: float = 30) -> dict[str, dict[str, Any]]:
        self.asked.append(ids)
        return {i: {"status": self.status} for i in ids}


def c17_box(
    tmp_path: Path, *, reload_delay_s: float = 2.0, chunks: int = 12
) -> tuple[SessionCtx, Kit, FakePod, dict[str, Any]]:
    ctx, k, pod = box(tmp_path)
    state: dict[str, Any] = {"rekeys": 0, "bodies": []}

    def rekey(argv: list[str]) -> None:
        if argv[:1] != ["rekey"]:
            return
        assert argv == ["rekey", "--model", ctx.model]
        state["rekeys"] += 1
        when = k.clock.now() + dt.timedelta(seconds=reload_delay_s)
        pod.line(
            "reloaded certificate, key, client CA, token and allowlist"
            f" (allowed sources: {EIP}/32)",
            at=when,
            level="INFO",
        )
        pod.serial = "b2"
        pod.not_before = "2026-12-07T11:55:00+00:00"
        state["manager_log"] = (
            f"WARNING loom_poolmgr admin rekey: new server certificate on pod {POD} ({ctx.model})\n"
        )

    k.runner.cli_hooks.append(rekey)
    inner = k.runner

    def runner(argv: Any, stdin: str | None, timeout: float) -> tuple[int, str, str]:
        if list(argv[:2]) == ["docker", "logs"]:
            return 0, "", state.get("manager_log", "")
        return inner(argv, stdin, timeout)

    ctx.poolmgr.runner = runner

    def gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        state["bodies"].append(body)
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [], "usage": usage(5, 1)})

        def stream() -> Iterator[bytes]:
            for i in range(chunks):
                k.clock.t += 1  # the engine's pace: a chunk a second
                ev = {"choices": [{"index": 0, "delta": {"content": f"t{i}"}}]}
                yield f"data: {json.dumps(ev)}\n\n".encode()
            yield f"data: {json.dumps({'choices': [], 'usage': usage(20, chunks)})}\n\n".encode()
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, headers={"x-loom-request-id": "rid-17"}, content=stream())

    ctx.http = public_client(gateway)
    ctx.db = Db()
    return ctx, k, pod, state


def test_c17_passes_when_the_proxy_reloads_during_the_stream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, k, _pod, state = c17_box(tmp_path)
    res = ItemResult("c17", "")
    tls.c17(ctx, res)
    n = res.numbers
    assert state["rekeys"] == 1
    assert n["content_chunks"] == 12 and n["completion_tokens"] == 12
    assert n["reloads"] == 1 and n["pid_before"] == n["pid_after"] == 4242
    assert n["serial_before"] == "a1" and n["serial_after"] == "b2"
    assert n["manager_rekey_lines"] == 1 and n["usage_status"] == "ok"
    assert n["after_request_status"] == 200
    assert n["first_chunk_at"] < n["rekey_at"] < n["done_at"]
    first = state["bodies"][0]
    assert first["min_tokens"] == first["max_tokens"] == tls.C17_TOKENS
    assert any(c in first["messages"][0]["content"] for c in ctx.report.canaries)
    assert ctx.db.asked == [["rid-17"]]
    assert_no_secrets(ctx, k, capsys.readouterr().out)


def test_c17_fails_when_the_reload_comes_after_done_or_the_pid_changes(tmp_path: Path) -> None:
    ctx, k, pod, _ = c17_box(tmp_path, reload_delay_s=20)

    def restart(argv: list[str]) -> None:  # the proxy restarted instead of reloading
        if argv[:1] == ["rekey"]:
            pod.pid = 5555

    k.runner.cli_hooks.append(restart)
    with pytest.raises(AcceptanceError) as e:
        tls.c17(ctx, ItemResult("c17", ""))
    text = str(e.value)
    assert "no reload line between the first chunk and [DONE]" in text
    assert "proxy pid 4242 -> 5555" in text


def test_c17_fails_when_the_stream_ends_before_the_rekey(tmp_path: Path) -> None:
    ctx, _, _, state = c17_box(tmp_path, chunks=3)
    with pytest.raises(AcceptanceError, match="before the rekey"):
        tls.c17(ctx, ItemResult("c17", ""))
    assert state["rekeys"] == 0


def test_c17_needs_a_live_proxy_pid(tmp_path: Path) -> None:
    ctx, _, pod, _ = c17_box(tmp_path)
    pod.alive = False
    with pytest.raises(AcceptanceError, match="pid file"):
        tls.c17(ctx, ItemResult("c17", ""))
