"""M4 acceptance items on the TLS path: C1, C2, C3 (box side, overlapped with C10, and
the laptop side of `--external`), C17 (docs/phase1-m4-spec.md §4).

Everything that needs the pod CA, the manager's client certificate or SSH key runs in
the poolmgr container through `m4_tls_ops.py`, piped on stdin with its arguments in
`M4_DATA` (§7 "Secrets"); it prints counts, serials, times and sizes only. The pool hash
(it holds the pod token) is read for its `url`, `server_name` and `id` and never printed.

Shared keys this module writes (`ctx.shared`), besides the contract's "c1_calls":
  "c1_stream_usage": {"completions_stream" | "chat_stream": {"chunks", "choice_chunks",
               "choice_chunks_with_usage"}}: per-chunk usage the client saw (C4: "every
               streamed chunk carries usage")

C3's MANUAL half: the box run prints the certificate and the laptop's command; the laptop
prints a JSON report, which the operator may write to `<acceptance dir>/manual/<phase>
-c3.json` for the box run to check (else it goes into the results note, §8). The box run
polls the proxy log for the laptop's refused line, at most `ctx.manual_timeout_s`.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import datetime as dt
import ipaddress
import json
import os
import socket
import ssl
import sys
from pathlib import Path
from typing import Any, cast

from loom_devstack.acceptance import (
    AcceptanceError,
    Call,
    ItemResult,
    check,
    say,
    sdk_chat,
    sdk_completion,
    sse_events,
)
from loom_devstack.m4_session import Lead, NotRun, PodRow, SessionCtx

OPS = "m4_tls_ops"  # the script piped into the poolmgr container
POLL_S = 5.0  # C3: how often the box run reads the proxy log
LOG_SETTLE_S = 30.0  # C2, C17: how long a log line may take to show up
CLOCK_SKEW_S = 2.0  # C17: pod clock vs box clock when comparing the reload's time
C3_MINUTES = 15  # spec §4: the throwaway certificate's validity
RELOADED = "reloaded certificate, key, client CA, token and allowlist"  # proxy.py:545-548
ADMIN_REKEY = "admin rekey: new server certificate on pod {pod} "  # manager.py:1004
C17_TOKENS = 2000  # min_tokens = max_tokens (spec §4 C17)
C17_REKEY_AFTER = 5  # content chunks before `loom-poolmgr rekey`
C1_MIN_PROMPT_TOKENS = 64  # C4: vLLM caches whole 16-token blocks
# A prompt of well over 64 tokens for C4's cached-token check: the same text twice.
FILLER = (
    "This is an acceptance check of a serving platform. The pool manager starts one pod "
    "at a time on a cloud GPU, the gateway reaches it over mutual TLS, and every request "
    "is billed from the token counts the engine reports. Please read this paragraph "
    "carefully, then reply with one short sentence that says what the paragraph is "
    "about, without repeating any of its words in the same order, and stop there. The "
    "paragraph is long on purpose so that its first blocks of tokens can be cached."
)
LAPTOP_KEY = "c3-probe.key"
LAPTOP_CERT = "c3-probe.crt"
CHECKIP_URL = "https://checkip.amazonaws.com"
PROBE_TIMEOUT_S = 10.0


# ---------------------------------------------------------------------------- helpers


def ops(ctx: SessionCtx, cmd: str, data: dict[str, Any], timeout: float = 120) -> dict[str, Any]:
    """One `m4_tls_ops` command in the poolmgr container; its last stdout line is JSON."""
    out = ctx.poolmgr.module(OPS, cmd, data=data, timeout=timeout).strip().splitlines()
    check(out, f"{cmd}: no output from the poolmgr container")
    doc = json.loads(out[-1])
    check(isinstance(doc, dict), f"{cmd}: not a JSON object")
    return cast(dict[str, Any], doc)


def proxy_target(row: PodRow) -> dict[str, Any]:
    check(row.public_ip and row.proxy_port and row.pod_id, f"pod {row.id}: no public proxy")
    return {"host": row.public_ip, "port": row.proxy_port, "server_name": row.pod_id}


def ssh_target(row: PodRow) -> dict[str, Any]:
    check(row.public_ip and row.ssh_port and row.pod_id, f"pod {row.id}: no public SSH")
    return {"host": row.public_ip, "ssh_port": row.ssh_port, "pod_id": row.pod_id}


def refused_line(ip: str) -> str:
    """`proxy.py:240`, the refusal before TLS."""
    return f"refused connection from {ip}: source address not allowed"


def parse_time(value: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(value)
    return t if t.tzinfo is not None else t.replace(tzinfo=dt.UTC)


class LogWatch:
    """The pod proxy's log from the moment it is made: counts and times of the lines
    holding each pattern, read over SSH from the poolmgr container (`tls-proxy-state`),
    each poll from where the last one stopped. Also the proxy's pid and whether it
    lives. Never holds log text."""

    def __init__(
        self, ctx: SessionCtx, row: PodRow, patterns: dict[str, str], ip: str | None = None
    ) -> None:
        self.ctx = ctx
        self.row = row
        self.patterns = patterns
        self.ip = ip
        self.counts = dict.fromkeys(patterns, 0)
        self.times: dict[str, list[str]] = {name: [] for name in patterns}
        self.ip_other = 0
        self.rotated = False
        first = self._state(None)
        self.offset: int = int(first["offset"])
        self.pid: int | None = first.get("pid")
        self.alive: bool = bool(first.get("alive"))

    def _state(self, offset: int | None) -> dict[str, Any]:
        data = ssh_target(self.row) | {
            "offset": offset,
            "patterns": self.patterns,
            "ip": self.ip,
        }
        return ops(self.ctx, "tls-proxy-state", data)

    def poll(self) -> None:
        st = self._state(self.offset)
        self.offset = int(st["offset"])
        self.pid = st.get("pid")
        self.alive = bool(st.get("alive"))
        self.rotated = self.rotated or bool(st.get("rotated"))
        for name in self.patterns:
            self.counts[name] += int((st.get("counts") or {}).get(name, 0))
            self.times[name].extend((st.get("times") or {}).get(name, []))
        self.ip_other += int(st.get("ip_other") or 0)


class Failures:
    """Collects every failed check of an item, so the report lists all of them."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def check(self, cond: object, message: str) -> None:
        if not cond:
            self.messages.append(message)

    def raise_any(self) -> None:
        if self.messages:
            raise AcceptanceError("; ".join(self.messages))


# ---------------------------------------------------------------------------- C1


def sdk_client(ctx: SessionCtx) -> Any:
    """The OpenAI SDK on the session's public client (`ctx.http`: the public gateway URL,
    the tenant's key, the box's TLS trust). Never closed here: the session owns it."""
    from openai import OpenAI

    check(ctx.http is not None and ctx.tenant is not None, "no public client or tenant")
    assert ctx.tenant is not None
    return OpenAI(
        base_url=str(ctx.http.base_url).rstrip("/"),
        api_key=ctx.tenant.key,
        http_client=ctx.http,
        max_retries=0,
        timeout=120,
    )


STREAM_OPTIONS = {"include_usage": True, "continuous_usage_stats": True}


def _streamed_call(raw: Any, model: str, text_of: Any) -> tuple[Call, dict[str, int]]:
    """Read a streamed SDK response: the text, the last usage (the final one carries
    `cost_micros`) and how many chunks with choices carried usage."""
    text: list[str] = []
    usage = None
    stats = {"chunks": 0, "choice_chunks": 0, "choice_chunks_with_usage": 0}
    for chunk in raw.parse():
        stats["chunks"] += 1
        if chunk.choices:
            stats["choice_chunks"] += 1
            if chunk.usage is not None:
                stats["choice_chunks_with_usage"] += 1
            piece = text_of(chunk.choices[0])
            if piece:
                text.append(piece)
        if chunk.usage is not None:
            usage = chunk.usage
    check(usage is not None, "stream ended without a usage chunk")
    assert usage is not None
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (details.cached_tokens or 0) if details else 0
    cost = (usage.model_extra or {}).get("cost_micros")
    check(cost is not None, "the final usage chunk has no cost_micros")
    assert cost is not None
    call = Call(
        raw.headers["x-loom-request-id"],
        model,
        usage.prompt_tokens,
        usage.completion_tokens,
        cached,
        int(cost),
        "".join(text),
    )
    return call, stats


def chat_stream(client: Any, model: str, prompt: str, max_tokens: int = 24) -> tuple[Call, Any]:
    raw = client.chat.completions.with_raw_response.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        stream=True,
        stream_options=cast(Any, STREAM_OPTIONS),
    )
    return _streamed_call(raw, model, lambda c: c.delta.content)


def completion_stream(
    client: Any, model: str, prompt: str, max_tokens: int = 24
) -> tuple[Call, Any]:
    raw = client.completions.with_raw_response.create(
        model=model,
        prompt=prompt,
        max_tokens=max_tokens,
        stream=True,
        stream_options=cast(Any, STREAM_OPTIONS),
    )
    return _streamed_call(raw, model, lambda c: c.text)


def c1(ctx: SessionCtx, res: ItemResult) -> None:
    """C1: mTLS path through the real gateway. The driver has already sent the wake
    request (`ctx.shared["wake"]`) and waited for readiness; C4's counters are open around
    this call. Checks the wake's 503, the pool hash against the `serving_pods` row, the
    proxy's certificate from the poolmgr container, then the SDK's four calls through
    the public URL: completions and chat, each streamed and not; the chat pair sends one
    prompt of >= 64 tokens twice, the second non-streamed (C4's cached tokens). The calls
    go in `ctx.shared["c1_calls"]` for C4."""
    fails = Failures()
    wake = ctx.shared.get("wake")
    check(wake is not None, "no wake request was recorded (the driver sends it before C7)")
    assert wake is not None
    res.numbers["wake"] = {k: wake.get(k) for k in ("status", "code", "retry_after_s")}
    fails.check(
        wake.get("status") == 503 and wake.get("code") == "model_unavailable",
        f"wake: {wake.get('status')} {wake.get('code')}, not 503 model_unavailable",
    )
    retry = str(wake.get("retry_after_s") or "")
    fails.check(retry.isdigit() and int(retry) > 0, f"wake: Retry-After {retry!r}")

    row = ctx.ready_pod()
    rep = ctx.ready_replica()
    assert rep is not None
    url = f"https://{row.public_ip}:{row.proxy_port}"
    res.numbers.update(pod_id=row.pod_id, data_center=row.data_center, url=url)
    fails.check(rep.get("url") == url, f"the pool hash's URL is not the row's {url}")
    fails.check(
        rep.get("server_name") == row.pod_id and rep.get("id") == row.pod_id,
        f"the pool hash's server_name or id is not the pod id {row.pod_id}",
    )

    tls = ops(ctx, "tls-peer", proxy_target(row))
    res.numbers["tls"] = {
        k: tls.get(k)
        for k in ("san", "serial", "not_before", "not_after", "tls_version", "wrong_name_refused")
    }
    fails.check(tls.get("san") == [row.pod_id], f"the proxy's SAN {tls.get('san')}")
    fails.check(
        tls.get("wrong_name_refused") is True,
        f"a TLS connection expecting another name was not refused ({tls.get('wrong_name_error')})",
    )

    client = sdk_client(ctx)
    model = ctx.model
    calls: list[Call] = []
    usage_stats: dict[str, Any] = {}
    calls.append(sdk_completion(client, model, f"{ctx.canary()} Count from one to five:"))
    call, usage_stats["completions_stream"] = completion_stream(
        client, model, f"{ctx.canary()} Count from six to ten:"
    )
    calls.append(call)
    long = f"{ctx.canary()} {FILLER}"
    call, usage_stats["chat_stream"] = chat_stream(client, model, long)
    calls.append(call)
    calls.append(sdk_chat(client, model, long, stream=False))
    ctx.shared["c1_calls"] = calls
    ctx.shared["c1_stream_usage"] = usage_stats
    kinds = ("completions", "completions_stream", "chat_stream", "chat_repeat")
    res.numbers["calls"] = [
        {
            "kind": kind,
            "request_id": c.request_id,
            "prompt_tokens": c.prompt_tokens,
            "completion_tokens": c.completion_tokens,
            "cached_tokens": c.cached_tokens,
        }
        for kind, c in zip(kinds, calls, strict=True)
    ]
    res.numbers["stream_usage"] = usage_stats
    for kind, c in zip(kinds, calls, strict=True):
        fails.check(c.completion_tokens > 0, f"{kind}: no completion tokens")
    fails.check(
        calls[2].prompt_tokens >= C1_MIN_PROMPT_TOKENS,
        f"the repeated prompt has {calls[2].prompt_tokens} tokens, under {C1_MIN_PROMPT_TOKENS}",
    )
    fails.raise_any()


# ---------------------------------------------------------------------------- C2


def c2(ctx: SessionCtx, res: ItemResult) -> None:
    """C2: refused without our client certificate (three cases, from the poolmgr
    container, whose traffic leaves through the EIP): no client certificate and a
    throwaway CA's get no HTTP response, and the proxy logs `TLS handshake with <EIP>
    failed` (WARNING) for each; the manager's certificate without the pod token gets 403."""
    eip = str(getattr(ctx.args, "elastic_ip", None) or "")
    check(eip, "C2 needs --elastic-ip (the address the proxy sees)")
    row = ctx.ready_pod()
    failed = f"TLS handshake with {eip} failed"
    watch = LogWatch(ctx, row, {"handshake_failed": failed, "refused": refused_line(eip)})
    probes = ops(ctx, "tls-c2", proxy_target(row))
    res.numbers["pod_id"] = row.pod_id
    res.numbers["cases"] = {
        case: {k: probes.get(case, {}).get(k) for k in ("response_bytes", "http_status", "end")}
        for case in ("no_cert", "throwaway_ca", "no_token")
    }
    t0 = ctx.clock.monotonic()
    while True:  # the proxy logs each failure as it closes the connection
        watch.poll()
        if watch.counts["handshake_failed"] >= 2:
            break
        if ctx.clock.monotonic() - t0 >= LOG_SETTLE_S:
            break
        ctx.sleep(2)
    res.numbers["log"] = {
        "handshake_failed": watch.counts["handshake_failed"],
        "refused": watch.counts["refused"],
        "rotated": watch.rotated,
    }
    fails = Failures()
    for case in ("no_cert", "throwaway_ca"):
        got = probes.get(case) or {}
        fails.check(
            got.get("response_bytes") == 0 and got.get("http_status") is None,
            f"{case}: an HTTP response ({got.get('http_status')}, {got.get('response_bytes')} B)",
        )
    no_token = probes.get("no_token") or {}
    fails.check(no_token.get("http_status") == 403, f"no_token: {no_token.get('http_status')}")
    fails.check(
        watch.counts["handshake_failed"] == 2,
        f"{watch.counts['handshake_failed']} 'TLS handshake with <EIP> failed' lines, not 2",
    )
    fails.check(watch.counts["refused"] == 0, "the proxy refused the EIP by address")
    fails.raise_any()


# ---------------------------------------------------------------------------- C3 (box)


def _laptop_command(row: PodRow, signed: dict[str, Any]) -> str:
    return (
        "loom-m4-acceptance --external --c3-dir <dir> "
        f"--pod {row.public_ip}:{row.proxy_port} --server-name {row.pod_id} "
        f"--client-cert {signed['cert_b64']}"
    )


def _read_answer(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None  # half written: read it again next time
    return doc if isinstance(doc, dict) else None


def _within(value: str | None, start: dt.datetime, end: dt.datetime) -> bool:
    if not value:
        return False
    try:
        t = parse_time(value)
    except ValueError:
        return False
    return start <= t <= end


def check_laptop(
    doc: dict[str, Any], *, ip: str, serial: str, nb: dt.datetime, na: dt.datetime
) -> list[str]:
    """The other-IP host's report (`external_probe`'s JSON) against the box's facts: every
    check of §4 C3's pass row, read as `is True` / `== value` (a missing field fails)."""
    f = Failures()
    f.check(doc.get("serial") == serial, f"laptop: certificate serial {doc.get('serial')}")
    f.check(doc.get("tcp_connected") is True, "laptop: TCP did not connect")
    f.check(doc.get("bytes_received") == 0, f"laptop: {doc.get('bytes_received')} bytes back")
    f.check(doc.get("server_hello") is False, "laptop: a ServerHello came back")
    f.check(doc.get("handshake_completed") is False, "laptop: the TLS handshake completed")
    f.check(doc.get("key_matches") is True, "laptop: the certificate does not hold its key")
    f.check(doc.get("valid_at_probe") is True, "laptop: the certificate was not valid")
    f.check(_within(doc.get("probe_time"), nb, na), "laptop: probe time outside the validity")
    f.check(doc.get("key_deleted") is True, "laptop: the key file was not deleted")
    f.check(doc.get("cert_deleted") is True, "laptop: the certificate file was not deleted")
    f.check(doc.get("pass") is True, "laptop: its own probe did not pass")
    laptop_ip = doc.get("laptop_ip")
    f.check(laptop_ip == ip, f"laptop: its address {laptop_ip} is not --other-ip {ip}")
    return f.messages


def c3(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C3, box side, a companion of C10: sign `ctx.c3_csr` with the pod CA in the poolmgr
    container, print the certificate (base64), serial, validity, the pod's ip:port and pod
    id, then poll the proxy log (at most `ctx.manual_timeout_s`) for the laptop's probe.
    `ctx.other_ip` is the laptop's address.

    Pass (§4 C3, the whole pass row, §9 Q11): the certificate chains to the pod CA in the
    trust bundle; the proxy logged `refused connection from <other IP>: source address not
    allowed` within the certificate's validity, and no other line about that address (no
    `TLS handshake with`), the log neither rotated nor the proxy restarted meanwhile; and
    the other-IP host's report, handed to the box run (required), passes its checks (zero
    bytes, no ServerHello, key matched, valid at the probe, key and certificate deleted,
    its own pass, its address = --other-ip). No refused line or no report within the wait:
    NOT RUN (a MANUAL step's timeout), which never passes the session."""
    ip, csr = ctx.other_ip, ctx.c3_csr
    if not ip or not csr:
        raise NotRun("C3 needs --other-ip and --c3-csr")
    row = ctx.ready_pod()
    watch = LogWatch(
        ctx,
        row,
        {"refused": refused_line(ip), "handshake": f"TLS handshake with {ip} "},
        ip=ip,
    )
    signed = ops(ctx, "tls-sign-csr", {"csr": csr, "minutes": C3_MINUTES})
    nb, na = parse_time(signed["not_before"]), parse_time(signed["not_after"])
    res.numbers.update(
        laptop_ip=ip,
        pod_id=row.pod_id,
        serial=signed["serial"],
        not_before=signed["not_before"],
        not_after=signed["not_after"],
        signed_at=signed.get("signed_at"),
        spki_sha256=signed.get("spki_sha256"),
        ca_in_trust=signed.get("ca_in_trust"),
    )
    check(
        signed.get("chains") is True and signed.get("ca_in_trust") is True,
        "the certificate does not chain to a CA in the pods' trust bundle",
    )
    path = ctx.manual_path("c3")
    with contextlib.suppress(FileNotFoundError):
        path.unlink()  # a stale laptop report never counts
    prompt = (
        f"on the other-IP host ({ip}: loom-m4-operator, or a laptop), before"
        f" {signed['not_after']}: {_laptop_command(row, signed)}; then write its JSON report"
        f" to {ctx.manual_path('c3')} (required)"
    )
    entry: dict[str, Any] = {"name": "c3", "prompt": prompt, "answered": False}
    ctx.report.manual.append(entry)
    say(f"   MANUAL c3: the throwaway client certificate (public), serial {signed['serial']},")
    say(f"   valid {signed['not_before']} .. {signed['not_after']}; pod {row.pod_id}")
    say(f"   at {row.public_ip}:{row.proxy_port}. On the other-IP host ({ip}) run:")
    say(f"     {_laptop_command(row, signed)}")
    say(f"   then write its JSON report to {path} (required); waiting for its probe in the")
    say(f"   proxy log and its report up to {ctx.manual_timeout_s:.0f} s")
    pid0 = watch.pid

    t0 = ctx.clock.monotonic()
    laptop: dict[str, Any] | None = None
    while True:
        watch.poll()
        if laptop is None:
            laptop = _read_answer(path)
            if laptop is not None:
                entry.update(answered=True, after_s=round(ctx.clock.monotonic() - t0, 1))
        seen = watch.counts["refused"] > 0
        if seen and laptop is not None:
            break
        if ctx.clock.monotonic() - t0 >= ctx.manual_timeout_s:
            break
        ctx.sleep(POLL_S)

    in_window = [t for t in watch.times["refused"] if _within(t, nb, na)]
    res.numbers["log"] = {
        "refused": watch.counts["refused"],
        "refused_times": watch.times["refused"],
        "refused_in_validity": len(in_window),
        "handshake": watch.counts["handshake"],
        "other_lines": watch.ip_other,
        "rotated": watch.rotated,
        "pid_before": pid0,
        "pid_after": watch.pid,
    }
    res.numbers["laptop"] = laptop
    fails = Failures()
    # A rotated log or a restarted proxy may have lost a `TLS handshake with` line.
    fails.check(not watch.rotated, "the proxy log rotated during C3: a line may be lost")
    fails.check(
        watch.pid == pid0 and watch.alive,
        f"the pod proxy restarted or died during C3 (pid {pid0} -> {watch.pid})",
    )
    fails.check(
        watch.counts["handshake"] == 0 and watch.ip_other == 0,
        f"the probe from {ip} got past the address check: {watch.counts['handshake']}"
        f" 'TLS handshake with' line(s), {watch.ip_other} other line(s)",
    )
    if laptop is not None:
        fails.messages += check_laptop(laptop, ip=ip, serial=signed["serial"], nb=nb, na=na)
    if watch.counts["refused"] == 0:
        fails.raise_any()
        if laptop is not None:
            raise AcceptanceError(f"the laptop probed, but no refused line from {ip}")
        raise NotRun(
            f"MANUAL c3: no probe from {ip} in the proxy log within {ctx.manual_timeout_s:.0f} s"
        )
    fails.check(in_window, f"no refused line from {ip} within the certificate's validity")
    fails.raise_any()
    if laptop is None:
        raise NotRun(
            f"MANUAL c3: the other-IP host's report was not handed to the box run within"
            f" {ctx.manual_timeout_s:.0f} s: C3's pass row is not complete"
        )


# ---------------------------------------------------------------------------- C17


def manager_log_count(ctx: SessionCtx, since: dt.datetime, needle: str) -> int:
    """Lines of the poolmgr container's log since `since` holding `needle`. The log text
    stays in this process; only the count is kept. (No secret in this argv.)"""
    cid = ctx.poolmgr.container()
    stamp = (since - dt.timedelta(seconds=5)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    code, out, err = ctx.poolmgr.runner(["docker", "logs", "--since", stamp, cid], None, 60)
    check(code == 0, f"docker logs of the poolmgr container: exit {code}")
    return sum(1 for line in (out + err).splitlines() if needle in line)


def c17(ctx: SessionCtx, res: ItemResult) -> None:
    """C17: SIGHUP during a stream (README 6). Read the proxy's pid over SSH, start a
    stream of `min_tokens` = `max_tokens` = 2000 through the public URL, and after 5
    content chunks `loom-poolmgr rekey --model <m>`. Pass: the stream reaches `[DONE]`
    with no error and its row is `ok`; the pid is unchanged and alive; the proxy log's
    `reloaded certificate, key, client CA, token and allowlist` falls between the first
    chunk and `[DONE]`; the manager logged `admin rekey: new server certificate on pod
    <id>`; a fresh TLS connection sees a new serial and a later notBefore; a new request
    returns 200."""
    import httpx

    check(ctx.http is not None, "no public client")
    row = ctx.ready_pod()
    watch = LogWatch(ctx, row, {"reloaded": RELOADED})
    pid0, alive0 = watch.pid, watch.alive
    check(pid0 is not None and alive0, f"the proxy's pid file: pid {pid0}, alive {alive0}")
    before = ops(ctx, "tls-peer", proxy_target(row))
    since = ctx.clock.now()

    body = {
        "model": ctx.model,
        "messages": [
            {
                "role": "user",
                "content": f"{ctx.canary()} Write a very long story about a lighthouse.",
            }
        ],
        "max_tokens": C17_TOKENS,
        "min_tokens": C17_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    first_at: dt.datetime | None = None
    rekey_at: dt.datetime | None = None
    done_at: dt.datetime | None = None
    content = 0
    errors: list[str] = []
    usage: dict[str, Any] | None = None
    request_id = None
    timeout = httpx.Timeout(30, read=120)
    with ctx.http.stream("POST", "/chat/completions", json=body, timeout=timeout) as r:
        check(r.status_code == 200, f"the stream: HTTP {r.status_code}")
        request_id = r.headers.get("x-loom-request-id")
        for ev in sse_events(r.iter_lines()):
            if ev == "[DONE]":
                done_at = ctx.clock.now()
                break
            assert isinstance(ev, dict)
            if ev.get("error"):
                errors.append(str((ev["error"] or {}).get("code")))
            if ev.get("usage"):
                usage = ev["usage"]
            if any((ch.get("delta") or {}).get("content") for ch in ev.get("choices") or []):
                content += 1
                if content == 1:
                    first_at = ctx.clock.now()
                if content == C17_REKEY_AFTER and rekey_at is None:
                    ctx.poolmgr.cli("rekey", "--model", ctx.model)
                    rekey_at = ctx.clock.now()
            ctx.checkpoint()

    t0 = ctx.clock.monotonic()
    while True:  # by [DONE] the reload has happened, unless it came late (a failure)
        watch.poll()
        if watch.counts["reloaded"] or ctx.clock.monotonic() - t0 >= LOG_SETTLE_S:
            break
        ctx.sleep(2)
    after = ops(ctx, "tls-peer", proxy_target(row))
    rekey_lines = manager_log_count(ctx, since, ADMIN_REKEY.format(pod=row.pod_id))
    rows = ctx.db.usage([request_id]) if request_id else {}
    status = (rows.get(request_id) or {}).get("status") if request_id else None
    probe = ctx.http.post(
        "/chat/completions",
        json={
            "model": ctx.model,
            "messages": [{"role": "user", "content": f"{ctx.canary()} Reply with ok."}],
            "max_tokens": 4,
        },
    )

    def iso(t: dt.datetime | None) -> str | None:
        return None if t is None else t.isoformat()

    res.numbers.update(
        pod_id=row.pod_id,
        request_id=request_id,
        content_chunks=content,
        completion_tokens=(usage or {}).get("completion_tokens"),
        first_chunk_at=iso(first_at),
        rekey_at=iso(rekey_at),
        done_at=iso(done_at),
        reload_times=watch.times["reloaded"],
        reloads=watch.counts["reloaded"],
        pid_before=pid0,
        pid_after=watch.pid,
        alive_after=watch.alive,
        serial_before=before.get("serial"),
        serial_after=after.get("serial"),
        not_before_before=before.get("not_before"),
        not_before_after=after.get("not_before"),
        manager_rekey_lines=rekey_lines,
        usage_status=status,
        after_request_status=probe.status_code,
    )
    fails = Failures()
    fails.check(rekey_at is not None, f"the stream ended after {content} chunks, before the rekey")
    fails.check(done_at is not None, "the stream did not reach [DONE]")
    fails.check(not errors, f"error chunks: {errors}")
    fails.check(status == "ok", f"usage row {status}, not ok")
    fails.check(watch.pid == pid0 and watch.alive, f"proxy pid {pid0} -> {watch.pid}")
    skew = dt.timedelta(seconds=CLOCK_SKEW_S)
    during = (
        [t for t in watch.times["reloaded"] if _within(t, first_at - skew, done_at + skew)]
        if first_at is not None and done_at is not None
        else []
    )
    fails.check(
        during, f"no reload line between the first chunk and [DONE] ({res.numbers['reload_times']})"
    )
    fails.check(rekey_lines >= 1, "the manager did not log the admin rekey of the pod")
    fails.check(
        after.get("serial") != before.get("serial")
        and str(after.get("not_before")) > str(before.get("not_before")),
        "a fresh TLS connection sees the old certificate",
    )
    fails.check(probe.status_code == 200, f"a new request after the reload: {probe.status_code}")
    fails.raise_any()


# ---------------------------------------------------------------------------- C3 (laptop)


def public_ipv4() -> str:
    """This machine's public IPv4 address, as AWS sees it."""
    import httpx

    text = httpx.get(CHECKIP_URL, timeout=15).text.strip()
    ip = ipaddress.ip_address(text)
    if ip.version != 4 or not ip.is_global:
        raise ValueError(f"{text} is not a public IPv4 address")
    return text


def _write_private(path: Path, data: bytes) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def make_key_and_csr(directory: Path) -> str:
    """A fresh EC P-256 key in `directory` (0700) as `c3-probe.key` (0600), and its CSR as
    one base64 line (DER). An older key or certificate there is replaced."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        (directory / LAPTOP_CERT).unlink()
    key = ec.generate_private_key(ec.SECP256R1())
    _write_private(
        directory / LAPTOP_KEY,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loom-m4-c3-laptop")]))
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(csr.public_bytes(serialization.Encoding.DER)).decode()


def external_prepare(args: argparse.Namespace) -> int:
    """`--external --c3-prepare --c3-dir <dir>` on the laptop: print the public IPv4, make
    an EC P-256 key (0600 in `args.c3_dir`, never printed), print its CSR as one base64
    line. Returns the exit code."""
    try:
        ip = public_ipv4()
    except Exception as e:
        print(f"C3: cannot find this machine's public IPv4: {e}", file=sys.stderr)
        return 2
    directory = Path(args.c3_dir)
    csr = make_key_and_csr(directory)
    print(f"C3 laptop public IPv4: {ip}")
    print(f"C3 key: {directory / LAPTOP_KEY} (0600, never printed; the probe deletes it)")
    print("C3 CSR (public, one base64 line):")
    print(csr)
    print(f"Box run: loom-m4-acceptance run --phase <8b|70b> --other-ip {ip} --c3-csr {csr} ...")
    return 0


def _load_cert(b64: str) -> Any:
    from cryptography import x509

    raw = base64.b64decode(b64.strip(), validate=True)
    if raw.lstrip().startswith(b"-----BEGIN"):
        return x509.load_pem_x509_certificate(raw)
    return x509.load_der_x509_certificate(raw)


def check_cert(cert: Any, key_path: Path, now: dt.datetime) -> dict[str, Any]:
    """The laptop's checks of the certificate the box printed: it holds the laptop key's
    public key, is a client certificate (clientAuth, not a CA) and is valid now."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID

    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    der = serialization.Encoding.DER
    matches = cert.public_key().public_bytes(der, spki) == key.public_key().public_bytes(der, spki)
    try:
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        client_auth = ExtendedKeyUsageOID.CLIENT_AUTH in eku
    except x509.ExtensionNotFound:
        client_auth = False
    try:
        is_ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        is_ca = False
    nb, na = cert.not_valid_before_utc, cert.not_valid_after_utc
    return {
        "serial": format(cert.serial_number, "x"),
        "not_before": nb.isoformat(),
        "not_after": na.isoformat(),
        "key_matches": matches,
        "client_auth": client_auth,
        "is_ca": is_ca,
        "valid_at_probe": nb <= now <= na,
    }


def probe_tls(
    host: str,
    port: int,
    server_name: str,
    cert: Path,
    key: Path,
    timeout: float = PROBE_TIMEOUT_S,
) -> dict[str, Any]:
    """Open TCP to the pod's proxy and start TLS 1.3 with the certificate and key,
    counting every byte the server sends back (a memory BIO between the socket and the
    TLS engine, so nothing is hidden by the TLS layer). The proxy should close the
    connection before TLS: zero bytes, no ServerHello. If a handshake completes, one HTTP
    request follows (no token) and its response bytes are counted too."""
    out: dict[str, Any] = {
        "tcp_connected": False,
        "bytes_received": 0,
        "server_hello": False,
        "handshake_completed": False,
        "http_response_bytes": 0,
        "end": None,
    }
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        out["end"] = f"connect: {type(e).__name__}"
        return out
    out["tcp_connected"] = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False  # the laptop has no pod CA; only the refusal matters
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(str(cert), str(key))
    ctx.set_alpn_protocols(["http/1.1"])
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing, server_hostname=server_name)
    first = b""

    def receive() -> bool:
        nonlocal first
        data = sock.recv(65536)
        if not data:
            incoming.write_eof()
            out["end"] = "eof"
            return False
        if not first:
            first = data[:1]
        out["bytes_received"] += len(data)
        incoming.write(data)
        return True

    try:
        with sock:
            while True:
                try:
                    tls.do_handshake()
                    out["handshake_completed"] = True
                    break
                except ssl.SSLWantReadError:
                    pending = outgoing.read()
                    if pending:
                        sock.sendall(pending)
                    if not receive():
                        break
            if out["handshake_completed"]:
                tls.write(
                    f"GET /health HTTP/1.1\r\nHost: {server_name}\r\n"
                    "Connection: close\r\n\r\n".encode()
                )
                sock.sendall(outgoing.read())
                while True:
                    try:
                        piece = tls.read(65536)
                        if not piece:
                            break
                        out["http_response_bytes"] += len(piece)
                    except ssl.SSLWantReadError:
                        pending = outgoing.read()
                        if pending:
                            sock.sendall(pending)
                        if not receive():
                            break
    except ssl.SSLError as e:
        out["end"] = f"tls: {getattr(e, 'reason', None) or type(e).__name__}"
    except ConnectionResetError:
        out["end"] = "reset"
    except TimeoutError:
        out["end"] = "timeout"
    except OSError as e:
        out["end"] = type(e).__name__
    out["server_hello"] = first == b"\x16"  # a TLS handshake record came back
    return out


def _host_port(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"--pod {value!r} is not <ip>:<port>")
    ipaddress.ip_address(host)
    return host, int(port)


def external_probe(args: argparse.Namespace, *, now: dt.datetime | None = None) -> int:
    """`--external --c3-dir <dir> --pod <ip:port> --server-name <pod id> --client-cert
    <base64>` on the laptop: check the certificate, probe, delete the key and the
    certificate whatever the result. Prints a JSON report (one line). Returns 0 when the
    probe passed, 1 when it did not, 2 when it could not run."""
    directory = Path(args.c3_dir)
    key_path, cert_path = directory / LAPTOP_KEY, directory / LAPTOP_CERT
    report: dict[str, Any] = {
        "item": "c3",
        "pod": args.pod,
        "server_name": args.server_name,
        "probe_time": None,
    }
    code = 2
    try:
        host, port = _host_port(str(args.pod))
        try:
            cert = _load_cert(str(args.client_cert))
        except (binascii.Error, ValueError) as e:
            raise ValueError(f"--client-cert is not a base64 certificate: {e}") from None
        if not key_path.is_file():
            raise ValueError(f"no key at {key_path}: run --external --c3-prepare first")
        checked_at = now or dt.datetime.now(dt.UTC)
        report |= check_cert(cert, key_path, checked_at)
        try:
            report["laptop_ip"] = public_ipv4()
        except Exception as e:  # the box checks laptop_ip == --other-ip: no address fails
            report["laptop_ip"] = None
            report["ip_error"] = f"{type(e).__name__}"[:100]
        code = 1
        usable = report["key_matches"] and report["client_auth"] and not report["is_ca"]
        if usable and report["valid_at_probe"]:
            from cryptography.hazmat.primitives import serialization

            _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
            report["probe_time"] = (now or dt.datetime.now(dt.UTC)).isoformat()
            report |= probe_tls(host, port, str(args.server_name), cert_path, key_path)
    except (ValueError, OSError) as e:
        report["error"] = str(e)
    finally:
        for p in (key_path, cert_path):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
        report["key_deleted"] = not key_path.exists()
        report["cert_deleted"] = not cert_path.exists()
    report["pass"] = bool(
        code == 1
        and report.get("tcp_connected") is True
        and report.get("bytes_received") == 0
        and report.get("server_hello") is False
        and report.get("handshake_completed") is False
        and report.get("valid_at_probe") is True
        and report["key_deleted"]
        and report["cert_deleted"]
        and report.get("laptop_ip") is not None
    )
    if report["pass"]:
        code = 0
    say(
        f"C3 probe of {args.pod}: {'PASS' if report['pass'] else 'FAIL'}"
        f" (TCP {report.get('tcp_connected')}, {report.get('bytes_received')} bytes back,"
        f" handshake {report.get('handshake_completed')}, key deleted {report['key_deleted']})"
    )
    say("C3 report: write this line to /var/lib/loom/acceptance/manual/<phase>-c3.json on")
    say("the box while it waits (required: without it C3 is NOT RUN), and into the results:")
    print(json.dumps(report), flush=True)
    return code
