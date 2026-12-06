"""M4 acceptance items on usage and billing: C4 (a counter window around C1), C5a, C5b,
C6, C15 (docs/phase1-m4-spec.md §4).

The contract is `m4_session.py`'s; the driver registers these in
`m4_acceptance.default_table()` and pauses the trickle for C4's whole window and for C5a
and C5b.

Secrets (§7 "Secrets"). The engine's counters are read through the pod's proxy from the
poolmgr container, by `ENGINE_SCRIPT` piped to `python -` there: it reads the replica's
URL, server name and token from the pool hash and the manager's client certificate from
its files, all inside the container, and prints the replica id and the sums only. The
lease record is read the same way (`lease-record`). RunPod calls go through
`m4_pod_ops` (`terminate`, `list-pods`). The driver's side never holds a pod token, and
the tenant's key travels only in the `Authorization` header of its own requests.

Abort billing (§9 Q4, P15, PR #35): a stream that ends early is billed what the gateway
received from the engine. The unbilled residual (generation delta − billed) may be at most
`R = n × ceil(0.5 s / TPOT) + 1`, TPOT being the driver's mean time between the first 10
content chunks, floored at 1 ms. A slow reader is cut (`client_too_slow`,
`loom_gateway_stream_aborts_total{reason="client_too_slow"}`) and the gateway logs
`stream cut: client too slow` with `received_bytes` (contracts §9 "Stream reading"). The
arithmetic and the cut's log line are M1's (`acceptance.residual_bound`, `mean_interval`,
`engine_prompt_tokens`, `cut_log_fields`, `CUT_LOG_MSG`), used here as they are.

Two choices made here that the spec's text does not spell out:

- C6 on the 70B issues `loom-poolmgr stop` once the killed pod's row is terminated (or the
  detection window has passed), not the moment the stream ends. An admin stop drains a
  `ready` pod (`manager.py` `_admin_remove`), and a pod the manager then finds gone is
  terminated with no failure (`_lost`: `pod_lost` only for a `ready` pod), so a stop
  before the detection would fail C6's own pass rule. The wake key is deleted and the
  trickle stopped before the kill, so nothing asks for a replacement meanwhile, and the
  stop is issued on every exit path.
- C15 judges "gone at or after its lease epoch" in the pod's own time, conservatively
  (§9 Q11): the pod-versus-box clock offset is measured over SSH before the poolmgr
  container stops (`m4_pod_checks pod-clock`, its interval as the uncertainty), the probe
  turns dense (every second, both ports at once) from 30 s before the epoch, and the last
  answer plus the offset's low end must be at or after the epoch the pod holds. The old
  rule's 5 s inequality is kept as a necessary condition, never an allowance.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import re
import socket
import ssl
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx

from loom_devstack.acceptance import (
    CUT_LOG_MSG,
    AcceptanceError,
    Call,
    ItemResult,
    check,
    check_rows,
    cut_log_fields,
    engine_prompt_tokens,
    mean_interval,
    residual_bound,
    say,
)
from loom_devstack.m4_session import GATE_BYTES, NotRun, PodRow, PoolmgrExec, SessionCtx

# ---------------------------------------------------------------------------- constants

PROMPT_TOTAL = "vllm:prompt_tokens_total"
GENERATION_TOTAL = "vllm:generation_tokens_total"
RUNNING = "vllm:num_requests_running"
ENGINE_NAMES = (PROMPT_TOTAL, GENERATION_TOTAL, RUNNING)
ABORTS = "loom_gateway_stream_aborts_total"
UNFORWARDED = "loom_gateway_unforwarded_completion_tokens_total"

CONTENT_CHUNKS = 10  # C5a, C5b, C6: content chunks read before the abort, stall or kill
C5A_MIN_TOKENS, C5A_MAX_TOKENS = 100, 400  # M1 item a part 1a
C5B_TOKENS = 8000  # min_tokens = max_tokens: about 12 MB of stream at ~1.5 KB per token
C5B_TOP_LOGPROBS = 20
C5B_RCVBUF = 4096  # the driver's SO_RCVBUF (set before connect: no autotuning)
C5B_CUT_WAIT_MIN_S, C5B_CUT_WAIT_MAX_S = 90.0, 600.0
# The gateway's `stream cut` line is the only measure of the bytes at the cut (§3 step 1):
# its log is read again (the same evidence, not a re-run) when a read fails or the line is
# not there yet (a `docker logs` hiccup; the line is written as the cut settles).
C5B_LOG_READS = 3
C5B_LOG_EVERY_S = 5.0
C6_TOKENS = 4000  # min_tokens = max_tokens: outlasts RunPod's asynchronous stop
C6_STREAM_TIMEOUT_S = 660.0  # the gateway's upstream read timeout is 600 s
GATEWAY_READ_TIMEOUT_S = 600.0  # request_timeout_s (routing.py:312-317)
DETECT_SLACK_S = 60.0  # C6: how long past the 105 s window it still watches (to record)
C15_PROBE_EVERY_S = 10.0
# From this long before the lease epoch the probe rounds come every second, both ports at
# once with a 1 s timeout, so the last answer is within about a second of the pod's end.
C15_DENSE_FROM_S = 30.0
C15_DENSE_EVERY_S = 1.0
C15_DENSE_TIMEOUT_S = 1.0
C15_GONE_STREAK = 3  # three rounds in a row refused or timed out
C15_GRACE_S = 120.0  # still answering at lease epoch + 120 s: the failure path
C15_PROBE_TIMEOUT_S = 5.0
# The old rule's inequality (gone at or after the epoch - 5 s, box time), kept as a
# necessary condition (§9 Q11): a pod clock more than 5 s fast still fails. Never an
# allowance: the epoch is judged in the pod's time with the measured offset.
OLD_RULE_SKEW_S = 5.0
ROW_WAIT_S = 60.0  # a usage row from the billing worker
IDLE_WAIT_S = 30.0  # the engine's num_requests_running back to 0
POSTED_WAIT_S = 140.0  # the per-minute batch posts to the ledger (`wait_posted`)
METRIC_WAIT_S = 5.0  # a gateway counter to move after the row
ADOPT_WAIT_S = 180.0  # C15: adoption after `docker start` (startup + a reconcile)

# C4's repeated prompt: well over 64 tokens (vLLM caches whole 16-token blocks), the
# canary first so the first send cannot hit an older cache entry.
CACHE_TEXT = (
    "Read the following notes about a small bakery and answer in one short sentence. "
    "The bakery opens at seven in the morning and closes at three in the afternoon. "
    "It sells sourdough loaves, rye bread, cinnamon rolls, butter croissants and a "
    "seasonal fruit tart that changes every month. On weekends there is a queue before "
    "the doors open, and the croissants usually sell out by ten. The owner bakes the "
    "first batch at four, and two assistants arrive at six to shape the rolls. "
    "Question: what sells out first on weekends?"
)

# ---------------------------------------------------------------------------- poolmgr side

# Piped into the poolmgr container (`PoolmgrExec.script`), never run on the driver's side.
# Commands:
#   engine-metrics <model>   M4_DATA {"names": [...], "replica": <id or null>}: GET /metrics
#                            through the pod's proxy as the manager does (mTLS with its
#                            client certificate, SNI = pod id, X-Loom-Pod-Token), prints
#                            {"replica": id, "values": {name: sum}, "missing": [...]}
#   lease-record <pod id>    the S3 lease record: {"bucket": bool, "exists": bool|null,
#                            "lease_until": str|null}
# Prints ids, sums and times only: never the token, the pool hash or a key.
ENGINE_SCRIPT = r"""
from __future__ import annotations

import json
import ssl
import sys
from typing import Any

M4_DATA: Any


def _settings() -> Any:
    from loom_poolmgr.settings import PoolmgrSettings

    return PoolmgrSettings()


def _replica(s: Any, model: str, want: str | None) -> dict:
    import redis

    r = redis.Redis.from_url(s.redis_url)
    try:
        raw = r.hgetall("loom:pool:" + model)
    finally:
        r.close()
    h = {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }
    for rep in json.loads(h.get("replicas") or "[]"):
        if want is None or rep.get("id") == want:
            return rep
    raise SystemExit(f"no replica {want or ''} of {model} in its pool (state {h.get('state')})")


def _client_ssl(s: Any) -> ssl.SSLContext:
    trust = s.poolmgr_ca_bundle or s.poolmgr_ca_cert
    if not (trust and s.poolmgr_client_cert and s.poolmgr_client_key):
        raise SystemExit("the poolmgr container has no pod CA or client certificate")
    ctx = ssl.create_default_context(cafile=str(trust))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(s.poolmgr_client_cert), str(s.poolmgr_client_key))
    return ctx


def engine_metrics(model: str) -> None:
    import httpx

    names = list(M4_DATA["names"])
    s = _settings()
    rep = _replica(s, model, M4_DATA.get("replica"))
    with httpx.Client(verify=_client_ssl(s), timeout=10, trust_env=False) as c:
        r = c.get(
            str(rep["url"]).rstrip("/") + "/metrics",
            headers={"X-Loom-Pod-Token": str(rep["token"])},
            extensions={"sni_hostname": str(rep["server_name"])},
        )
    if r.status_code != 200:
        raise SystemExit(f"GET /metrics through the proxy: {r.status_code}")
    values = {n: 0.0 for n in names}
    seen = set()
    for line in r.text.splitlines():
        for n in names:
            if line.startswith(n + " ") or line.startswith(n + "{"):
                values[n] += float(line.rsplit(" ", 1)[1])
                seen.add(n)
    print(json.dumps({
        "replica": rep["id"],
        "values": values,
        "missing": [n for n in names if n not in seen],
    }))


def lease_record(pod_id: str) -> None:
    if not pod_id or "/" in pod_id:
        raise SystemExit(f"bad pod id {pod_id!r}")
    s = _settings()
    if not s.poolmgr_lease_bucket:
        print(json.dumps({"bucket": False, "exists": None, "lease_until": None}))
        return
    import boto3

    # Whether the record exists comes from a list of its exact key: the writer's
    # ListBucket is granted on the lease prefix only, so a get of a missing key may answer
    # 403 rather than 404. A failure reports its code or type only, never the message
    # (it names the bucket and the caller's ARN, both with the account id).
    key = "serving/leases/" + pod_id
    gone = {"bucket": True, "exists": False, "lease_until": None}
    try:
        client = boto3.client("s3")
        page = client.list_objects_v2(Bucket=s.poolmgr_lease_bucket, Prefix=key)
        if not any(o.get("Key") == key for o in page.get("Contents") or []):
            print(json.dumps(gone))
            return
        obj = client.get_object(Bucket=s.poolmgr_lease_bucket, Key=key)
    except Exception as e:
        resp = getattr(e, "response", None)
        code = (resp.get("Error") or {}).get("Code") if isinstance(resp, dict) else None
        if code in ("NoSuchKey", "404"):  # deleted between the list and the get
            print(json.dumps(gone))
            return
        raise SystemExit(f"lease record of {pod_id}: {code or type(e).__name__}") from None
    doc = json.loads(obj["Body"].read())
    print(json.dumps({"bucket": True, "exists": True, "lease_until": doc.get("lease_until")}))


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    if cmd == "engine-metrics" and len(argv) == 2:
        engine_metrics(argv[1])
    elif cmd == "lease-record" and len(argv) == 2:
        lease_record(argv[1])
    else:
        raise SystemExit(f"m4_items_usage script: unknown command {argv!r}")


main(sys.argv[1:])
"""


def _last_json(out: str) -> Any:
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    if not lines:
        raise AcceptanceError("the poolmgr script printed nothing")
    return json.loads(lines[-1])


def engine_metrics(ctx: SessionCtx, replica: str | None = None) -> tuple[str, dict[str, float]]:
    """The engine's prompt and generation counters and running requests, summed over
    label sets, through the replica's proxy from the poolmgr container. Returns (the
    replica id the script read, the values); the counters must exist."""
    doc = _last_json(
        ctx.poolmgr.script(
            ENGINE_SCRIPT,
            "engine-metrics",
            ctx.model,
            data={"names": list(ENGINE_NAMES), "replica": replica},
        )
    )
    missing = [n for n in doc.get("missing") or [] if n in (PROMPT_TOTAL, GENERATION_TOTAL)]
    check(not missing, f"the engine exposes no {missing}")
    rid = str(doc["replica"])
    check(replica is None or rid == replica, f"metrics of {rid}, not of {replica}")
    return rid, {k: float(v) for k, v in dict(doc["values"]).items()}


def counters(ctx: SessionCtx, replica: str) -> tuple[int, int]:
    """(prompt tokens total, generation tokens total) of the replica's engine."""
    _, v = engine_metrics(ctx, replica)
    return int(v[PROMPT_TOTAL]), int(v[GENERATION_TOTAL])


def wait_engine_idle(ctx: SessionCtx, replica: str, timeout_s: float = IDLE_WAIT_S) -> float:
    """Wait until the engine runs no request, so its counters hold every token of an
    aborted request; returns the seconds it took."""
    t0 = ctx.clock.monotonic()
    while True:
        _, v = engine_metrics(ctx, replica)
        if v.get(RUNNING, 0.0) == 0:
            return ctx.clock.monotonic() - t0
        if ctx.clock.monotonic() - t0 > timeout_s:
            raise AcceptanceError(
                f"the engine still runs {v.get(RUNNING):g} request(s) after {timeout_s:.0f} s"
            )
        ctx.sleep(0.5)


def lease_record(ctx: SessionCtx, pod_id: str) -> dict[str, Any]:
    out: dict[str, Any] = _last_json(ctx.poolmgr.script(ENGINE_SCRIPT, "lease-record", pod_id))
    return out


def list_pods(ctx: SessionCtx) -> list[dict[str, Any]]:
    pods: list[dict[str, Any]] = json.loads(ctx.poolmgr.module("m4_pod_ops", "list-pods"))
    return pods


def replica_id(ctx: SessionCtx) -> str:
    rep = ctx.ready_replica()
    check(rep is not None, f"{ctx.model} has no ready replica")
    assert rep is not None
    return str(rep["id"])


# ---------------------------------------------------------------------------- usage_events

USAGE_COLUMNS = (
    "id::text, org_id::text, model_id, prompt_tokens, completion_tokens,"
    " cached_prompt_tokens, cost_micros, status, ledger_transaction_id::text, price_version,"
    " created_at"
)
USAGE_NAMES = tuple(c.strip().split("::")[0] for c in USAGE_COLUMNS.split(","))


def _usage(values: Any) -> dict[str, Any]:
    return dict(zip(USAGE_NAMES, values, strict=True))


def usage_rows(ctx: SessionCtx, ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = ctx.db.rows(
        f"SELECT {USAGE_COLUMNS} FROM usage_events WHERE id = ANY(%s::uuid[])", list(ids)
    )
    return {str(r[0]): _usage(r) for r in rows}


def wait_usage(
    ctx: SessionCtx, ids: list[str], timeout_s: float = ROW_WAIT_S
) -> dict[str, dict[str, Any]]:
    """`usage_events` rows of these request ids, waiting up to `timeout_s` for the billing
    worker; returns what is there (maybe not all)."""
    t0 = ctx.clock.monotonic()
    while True:
        rows = usage_rows(ctx, ids)
        if len(rows) >= len(set(ids)) or ctx.clock.monotonic() - t0 >= timeout_s:
            return rows
        ctx.sleep(0.5)


def require_usage(
    ctx: SessionCtx, ids: list[str], timeout_s: float = ROW_WAIT_S
) -> dict[str, dict[str, Any]]:
    rows = wait_usage(ctx, ids, timeout_s)
    missing = sorted(set(ids) - set(rows))
    check(not missing, f"usage events never reached Postgres: {missing}")
    return rows


def window_usage(ctx: SessionCtx, start: dt.datetime, end: dt.datetime) -> list[dict[str, Any]]:
    """Every org's `usage_events` rows for the model received in [start, end]."""
    rows = ctx.db.rows(
        f"SELECT {USAGE_COLUMNS} FROM usage_events"
        " WHERE model_id = %s AND created_at >= %s AND created_at <= %s ORDER BY created_at",
        ctx.model,
        start,
        end,
    )
    return [_usage(r) for r in rows]


def wait_posted(ctx: SessionCtx, ids: list[str], timeout_s: float = POSTED_WAIT_S) -> float:
    """`acceptance.wait_posted` on the session's clock: the per-minute batch posts the
    events to the ledger (zero-cost events need no posting)."""
    t0 = ctx.clock.monotonic()
    while True:
        n = ctx.db.one(
            "SELECT count(*) FROM usage_events WHERE id = ANY(%s::uuid[])"
            " AND (ledger_transaction_id IS NOT NULL OR cost_micros = 0)",
            list(ids),
        )
        if int(n or 0) == len(set(ids)):
            return ctx.clock.monotonic() - t0
        if ctx.clock.monotonic() - t0 >= timeout_s:
            raise AcceptanceError(f"usage not posted to the ledger within {timeout_s:.0f} s")
        ctx.sleep(1)


def expected_cost(row: dict[str, Any]) -> int:
    """The row's cost from its own price version (plan §9: the cached part at the cached
    input price)."""
    from loom_platform.pricing import Price, cost_micros

    return cost_micros(
        Price.from_version(str(row["price_version"])),
        int(row["prompt_tokens"]),
        int(row["completion_tokens"]),
        int(row["cached_prompt_tokens"]),
    )


# ---------------------------------------------------------------------------- the gateway


def http_get_text(url: str) -> str:
    """GET a Prometheus page (tests replace this)."""
    return httpx.get(url, timeout=10, trust_env=False).text


def metric_sample(text: str, name: str, labels: dict[str, str]) -> float:
    """The sample `name` with exactly these labels; 0 when absent."""
    for line in text.splitlines():
        if not line.startswith(name + "{"):
            continue
        head, value = line.rsplit(" ", 1)
        if dict(re.findall(r'(\w+)="([^"]*)"', head[len(name) :])) == labels:
            return float(value)
    return 0.0


def gateway_samples(ctx: SessionCtx) -> dict[str, float]:
    """The gateway's abort counters and unforwarded tokens for the model."""
    text = http_get_text(ctx.args.gateway_metrics)
    m = ctx.model
    return {
        "client_too_slow": metric_sample(text, ABORTS, {"model": m, "reason": "client_too_slow"}),
        "client_gone": metric_sample(text, ABORTS, {"model": m, "reason": "client_gone"}),
        "unforwarded": metric_sample(text, UNFORWARDED, {"model": m}),
    }


def wait_metric(
    ctx: SessionCtx, before: dict[str, float], key: str, timeout_s: float = METRIC_WAIT_S
) -> dict[str, float]:
    """The gateway's samples once `key` has moved past `before` (or after `timeout_s`)."""
    t0 = ctx.clock.monotonic()
    while True:
        now = gateway_samples(ctx)
        if now[key] > before[key] or ctx.clock.monotonic() - t0 >= timeout_s:
            return now
        ctx.sleep(0.5)


def gateway_logs(ctx: SessionCtx, since: dt.datetime) -> str:
    """The gateway container's log since `since` (it holds request ids and sizes, never
    prompt text: C12 checks that). Read here, never printed."""
    gw = PoolmgrExec(ctx.poolmgr.project, runner=ctx.poolmgr.runner, service="gateway")
    stamp = (since - dt.timedelta(seconds=5)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    code, out, err = ctx.poolmgr.runner(
        ["docker", "logs", "--since", stamp, gw.container()], None, 60
    )
    if code != 0:
        raise AcceptanceError(f"docker logs of the gateway: exit {code}")
    return out + "\n" + err


# ---------------------------------------------------------------------------- requests


def _http(ctx: SessionCtx) -> httpx.Client:
    check(ctx.http is not None, "no tenant client (the session's setup did not run)")
    client: httpx.Client = ctx.http
    return client


def _org(ctx: SessionCtx) -> str:
    check(ctx.tenant is not None, "no test tenant (the session's setup did not run)")
    assert ctx.tenant is not None
    return ctx.tenant.org_id


def _stream_options() -> dict[str, Any]:
    return {"include_usage": True, "continuous_usage_stats": True}


def _content(ev: dict[str, Any], index: int = 0) -> bool:
    for ch in ev.get("choices") or []:
        if int(ch.get("index", 0)) == index and (ch.get("delta") or {}).get("content"):
            return True
    return False


def sse(lines: Iterator[str], sizes: list[int] | None = None) -> Iterator[dict[str, Any] | str]:
    """The stream's data events (JSON objects, then "[DONE]"); `sizes` gets each data
    event's bytes on the wire (its line plus the blank line after it)."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if sizes is not None:
            sizes.append(len(line.encode()) + 2)
        if data == "[DONE]":
            yield "[DONE]"
            return
        yield json.loads(data)


@dataclass
class StreamRead:
    """What the driver saw of one stream."""

    request_id: str = ""
    events: list[dict[str, Any] | str] = field(default_factory=list)
    content_times: list[float] = field(default_factory=list)
    chunk_bytes: list[int] = field(default_factory=list)  # choice 0's content chunks
    last_usage: dict[str, Any] | None = None
    without_usage: int = 0  # chunks with choices but no usage

    @property
    def content(self) -> int:
        return len(self.content_times)

    @property
    def done(self) -> bool:
        return bool(self.events) and self.events[-1] == "[DONE]"

    @property
    def errors(self) -> list[dict[str, Any]]:
        return [e for e in self.events if isinstance(e, dict) and "error" in e]

    def take(self, ev: dict[str, Any] | str, now: float, size: int | None = None) -> None:
        self.events.append(ev)
        if not isinstance(ev, dict) or not ev.get("choices"):
            return
        if ev.get("usage"):
            self.last_usage = ev["usage"]
        else:
            self.without_usage += 1
        if _content(ev):
            self.content_times.append(now)
            if size is not None:
                self.chunk_bytes.append(size)


def chat_body(ctx: SessionCtx, prompt: str, **extra: Any) -> dict[str, Any]:
    return {"model": ctx.model, "messages": [{"role": "user", "content": prompt}], **extra}


def stream_all(ctx: SessionCtx, body: dict[str, Any]) -> StreamRead:
    """A whole stream through the tenant's client."""
    out = StreamRead()
    with _http(ctx).stream("POST", "/chat/completions", json=body) as r:
        check(r.status_code == 200, f"stream: {r.status_code}")
        out.request_id = r.headers["x-loom-request-id"]
        for ev in sse(r.iter_lines()):
            ctx.checkpoint()
            out.take(ev, ctx.clock.monotonic())
    return out


# ---------------------------------------------------------------------------- C4


def c4_open(ctx: SessionCtx, res: ItemResult) -> Any:
    """C4, before C1: the engine's counters through the proxy (poolmgr container).
    Returns the state `c4_close` gets."""
    rep = replica_id(ctx)
    p0, g0 = counters(ctx, rep)
    res.numbers["replica"] = rep
    return {"replica": rep, "prompt": p0, "generation": g0, "opened_at": ctx.clock.now()}


def c4_close(ctx: SessionCtx, res: ItemResult, state: Any) -> None:
    """C4, after C1: the repeated prompt (streamed, then not), the counters again, and the
    sums of `usage_events` against their deltas; `wait_posted`; the cached-prompt check;
    per-chunk usage on C1's two streams (`/v1/completions` and chat, `c1_stream_usage`)
    and on C4's own (§4 C4: every streamed chunk carries usage)."""
    org = _org(ctx)
    rep = str(state["replica"])
    calls: list[Call] = list(ctx.shared.get("c1_calls") or [])
    res.numbers["c1_calls"] = len(calls)
    if not calls:
        res.notes.append("C1 recorded no calls: the window holds C4's own requests only")
    c1_streams: dict[str, Any] = dict(ctx.shared.get("c1_stream_usage") or {})
    res.numbers["c1_stream_usage"] = c1_streams
    c1_missing = {
        kind: int(st.get("choice_chunks", 0)) - int(st.get("choice_chunks_with_usage", 0))
        for kind, st in sorted(c1_streams.items())
    }

    # One prompt of at least 64 tokens twice, the second not streamed: its prefix is
    # cached by then (vLLM caches whole 16-token blocks).
    prompt = f"{ctx.canary()} {CACHE_TEXT}"
    first = stream_all(
        ctx, chat_body(ctx, prompt, max_tokens=16, stream=True, stream_options=_stream_options())
    )
    r2 = _http(ctx).post("/chat/completions", json=chat_body(ctx, prompt, max_tokens=16))
    check(r2.status_code == 200, f"repeated prompt: {r2.status_code}")
    second_id = r2.headers["x-loom-request-id"]
    usage2 = r2.json().get("usage") or {}
    cached = int((usage2.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)

    wait_engine_idle(ctx, rep)
    p1, g1 = counters(ctx, rep)
    closed_at = ctx.clock.now()
    dp, dg = p1 - int(state["prompt"]), g1 - int(state["generation"])

    ids = [c.request_id for c in calls] + [first.request_id, second_id]
    rows = require_usage(ctx, ids)
    window = window_usage(ctx, state["opened_at"], closed_at)
    mine = {r["id"]: r for r in window if r["org_id"] == org}
    others = [r for r in window if r["org_id"] != org]
    counted = {**mine, **rows}
    unknown = sorted(set(mine) - set(ids))
    sum_p = sum(int(r["prompt_tokens"]) for r in counted.values())
    sum_c = sum(int(r["completion_tokens"]) for r in counted.values())
    row2 = rows[second_id]
    res.numbers.update(
        prompt_delta=dp,
        generation_delta=dg,
        usage_prompt_tokens=sum_p,
        usage_completion_tokens=sum_c,
        requests=len(counted),
        other_orgs_rows=len(others),
        streamed_chunks_without_usage=first.without_usage,
        cached_tokens=cached,
        cached_prompt_tokens_billed=int(row2["cached_prompt_tokens"]),
        repeated_prompt_tokens=int(row2["prompt_tokens"]),
        repeated_cost_micros=int(row2["cost_micros"]),
    )
    if unknown:
        res.notes.append(f"{len(unknown)} request(s) of the tenant in the window not sent by C1/C4")

    check(not others, f"{len(others)} usage row(s) of another org in C4's window")
    check(sum_p == dp, f"usage prompt tokens {sum_p} != the engine's prompt delta {dp}")
    check(sum_c == dg, f"usage completion tokens {sum_c} != the engine's generation delta {dg}")
    if calls:
        check_rows(calls, rows, org)
    check(first.content > 0 and first.last_usage is not None, "the streamed call had no usage")
    check(
        first.without_usage == 0,
        f"{first.without_usage} streamed chunk(s) without usage (continuous_usage_stats)",
    )
    if calls:
        check(c1_streams, "C1 recorded no per-chunk usage for its streamed calls")
    bad = {k: n for k, n in c1_missing.items() if n}
    check(
        not bad,
        f"C1's streamed chunks without usage (continuous_usage_stats): {bad}",
    )
    check(cached > 0, "the repeated prompt's cached_tokens is 0: no prefix-cache hit")
    check(
        int(row2["cached_prompt_tokens"]) == cached,
        f"usage_events.cached_prompt_tokens {row2['cached_prompt_tokens']} != cached_tokens"
        f" {cached}",
    )
    want = expected_cost(row2)
    check(
        int(row2["cost_micros"]) == want,
        f"the repeated prompt's cost {row2['cost_micros']} != {want} at the cached price",
    )
    reply_cost = usage2.get("cost_micros")
    if reply_cost is not None:
        check(int(reply_cost) == want, f"usage.cost_micros {reply_cost} != {want}")
    uncached = expected_cost({**row2, "cached_prompt_tokens": 0})
    res.numbers["repeated_cost_uncached_micros"] = uncached
    if uncached == want:
        res.notes.append("the cached input price equals the input price for this model")
    res.numbers["posted_after_s"] = round(wait_posted(ctx, ids), 1)


# ---------------------------------------------------------------------------- C5a, C5b


def _abort_checks(
    res: ItemResult,
    name: str,
    row: dict[str, Any],
    *,
    dp: int,
    dg: int,
    client_saw: int,
    tpot: float,
    upper: bool,
) -> dict[str, Any]:
    """§4 C5's pass rule on one aborted stream: row `aborted`, prompt = prompt delta,
    client saw <= billed (<= generation delta when `upper`), residual <= R."""
    billed = int(row["completion_tokens"])
    bound = residual_bound(tpot)
    residual = dg - billed
    nums = {
        "client_completion_tokens": client_saw,
        "billed_completion_tokens": billed,
        "engine_generation_delta": dg,
        "residual_tokens": residual,
        "residual_bound_tokens": bound,
        "billed_prompt_tokens": int(row["prompt_tokens"]),
        "engine_prompt_delta": dp,
        "tpot_ms": round(tpot * 1000, 2),
        "status": row["status"],
        "cost_micros": int(row["cost_micros"]),
    }
    res.numbers.update(nums)
    check(row["status"] == "aborted", f"{name}: status {row['status']}, not aborted")
    want_dp = engine_prompt_tokens(int(row["prompt_tokens"]))  # one choice (§4 C5)
    check(
        dp == want_dp,
        f"{name}: engine prompt delta {dp} != {want_dp} for billed prompt {row['prompt_tokens']}",
    )
    check(billed >= client_saw, f"{name}: billed {billed} < the client saw {client_saw}")
    if upper:
        check(billed <= dg, f"{name}: billed {billed} > the engine's generation delta {dg}")
    check(
        residual <= bound,
        f"{name}: {residual} token(s) generated and not billed, over R = {bound}"
        f" (0.5 s at {tpot * 1000:.1f} ms per token)",
    )
    return nums


def c5a(ctx: SessionCtx, res: ItemResult) -> None:
    """C5a: prompt hang-up after 10 content chunks (M1 item a part 1a's request)."""
    http = _http(ctx)
    rep = replica_id(ctx)
    before = gateway_samples(ctx)
    p0, g0 = counters(ctx, rep)
    body = chat_body(
        ctx,
        f"{ctx.canary()} Count from one upward, one number per line.",
        max_tokens=C5A_MAX_TOKENS,
        min_tokens=C5A_MIN_TOKENS,
        stream=True,
        stream_options=_stream_options(),
    )
    seen = StreamRead()
    with http.stream("POST", "/chat/completions", json=body) as r:
        check(r.status_code == 200, f"C5a stream: {r.status_code}")
        seen.request_id = r.headers["x-loom-request-id"]
        for ev in sse(r.iter_lines()):
            ctx.checkpoint()
            seen.take(ev, ctx.clock.monotonic())
            if seen.content >= CONTENT_CHUNKS:
                break  # the `with` closes the response: a hang-up
    rid = seen.request_id
    res.numbers["request_id"] = rid
    check(
        seen.content >= CONTENT_CHUNKS,
        f"C5a: the stream ended after {seen.content} content chunks, before the hang-up",
    )
    check(seen.last_usage is not None, "C5a: no per-chunk usage")
    assert seen.last_usage is not None
    row = require_usage(ctx, [rid])[rid]
    res.numbers["engine_idle_after_s"] = round(wait_engine_idle(ctx, rep), 1)
    p1, g1 = counters(ctx, rep)
    after = wait_metric(ctx, before, "client_gone")
    res.numbers.update(
        client_gone=after["client_gone"] - before["client_gone"],
        unforwarded_tokens=after["unforwarded"] - before["unforwarded"],
    )
    _abort_checks(
        res,
        "C5a",
        row,
        dp=p1 - p0,
        dg=g1 - g0,
        client_saw=int(seen.last_usage["completion_tokens"]),
        tpot=mean_interval(seen.content_times[:CONTENT_CHUNKS]),
        upper=True,
    )


def _tls_verify() -> ssl.SSLContext | bool:
    """As `m3_acceptance.tls_verify`: `SSL_CERT_FILE` when set, else httpx's default."""
    cafile = os.environ.get("SSL_CERT_FILE")
    return ssl.create_default_context(cafile=cafile) if cafile else True


def slow_reader_client(ctx: SessionCtx) -> httpx.Client:
    """The tenant's client on a socket with `SO_RCVBUF` 4096, set before the connect so
    the kernel does not autotune it (tests replace this)."""
    assert ctx.tenant is not None
    transport = httpx.HTTPTransport(
        verify=_tls_verify(),
        socket_options=[(socket.SOL_SOCKET, socket.SO_RCVBUF, C5B_RCVBUF)],
    )
    return httpx.Client(
        base_url=ctx.stack.gateway,
        headers={"Authorization": f"Bearer {ctx.tenant.key}"},
        transport=transport,
        timeout=httpx.Timeout(60, read=C5B_CUT_WAIT_MAX_S + 60),
        trust_env=False,
    )


def c5b(ctx: SessionCtx, res: ItemResult) -> None:
    """C5b: slow reader (SO_RCVBUF 4096): read 10 content chunks, then stop reading and
    stay connected until the gateway cuts the stream (`client_too_slow`). Sets
    `ctx.shared["c5b"] = {"cut_fired", "bytes_at_cut", "measured", ...}` whatever the
    outcome: the driver copies it into the report's `session.c5b`, the next session's
    gate. `measured` is true once the outcome is known (no row while the driver stayed
    connected: not cut; else the cut's counters and bytes), so a C5b that failed before
    that never reads as "not cut" (`m4_acceptance.check_rehearsal`)."""
    _org(ctx)
    rep = replica_id(ctx)
    gate: dict[str, Any] = {"cut_fired": False, "bytes_at_cut": 0, "bytes_source": None}
    ctx.shared["c5b"] = gate
    before = gateway_samples(ctx)
    p0, g0 = counters(ctx, rep)
    body = chat_body(
        ctx,
        f"{ctx.canary()} Count from one upward, one number per line.",
        max_tokens=C5B_TOKENS,
        min_tokens=C5B_TOKENS,
        logprobs=True,
        top_logprobs=C5B_TOP_LOGPROBS,
        stream=True,
        stream_options=_stream_options(),
    )
    seen = StreamRead()
    sizes: list[int] = []
    started = ctx.clock.now()
    row: dict[str, Any] | None = None
    cut_after = None
    client = slow_reader_client(ctx)
    try:
        with client.stream("POST", "/chat/completions", json=body) as r:
            check(r.status_code == 200, f"C5b stream: {r.status_code}")
            rid = r.headers["x-loom-request-id"]
            seen.request_id = rid
            # Held in a name: a dropped generator is closed, which closes the response
            # (a hang-up, `client_gone`), not a stalled reader.
            events = sse(r.iter_lines(), sizes)
            for ev in events:
                ctx.checkpoint()
                seen.take(ev, ctx.clock.monotonic(), sizes[-1] if sizes else None)
                if seen.content >= CONTENT_CHUNKS:
                    break
            check(
                seen.content >= CONTENT_CHUNKS,
                f"C5b: the stream ended after {seen.content} content chunks",
            )
            tpot = mean_interval(seen.content_times[:CONTENT_CHUNKS])
            wait_s = min(max(C5B_CUT_WAIT_MIN_S, 1.5 * C5B_TOKENS * tpot + 60), C5B_CUT_WAIT_MAX_S)
            # Stop reading, stay connected: only the cut can write the row now.
            t_stop = ctx.clock.monotonic()
            row = wait_usage(ctx, [rid], wait_s).get(rid)
            cut_after = ctx.clock.monotonic() - t_stop
            res.numbers.update(request_id=rid, cut_wait_s=round(wait_s, 1))
            if row is None:  # measured: the gateway did not cut within the wait
                gate.update(measured=True, request_id=rid)
            check(
                row is not None,
                f"C5b: no usage row within {wait_s:.0f} s while the driver stayed connected"
                " and read nothing: the gateway never cut the stream",
            )
            assert row is not None
            after = wait_metric(ctx, before, "client_too_slow")
            del events  # the response closes with the `with`
    finally:
        client.close()
    assert row is not None
    res.numbers["engine_idle_after_s"] = round(wait_engine_idle(ctx, rep), 1)
    p1, g1 = counters(ctx, rep)
    cuts = after["client_too_slow"] - before["client_too_slow"]
    unforwarded = after["unforwarded"] - before["unforwarded"]
    billed = int(row["completion_tokens"])
    chunks = seen.chunk_bytes[:CONTENT_CHUNKS]
    mean_bytes = sum(chunks) / len(chunks) if chunks else 0.0
    estimate = round(billed * mean_bytes)
    cut_line = None
    for n in range(C5B_LOG_READS):
        if n:
            ctx.sleep(C5B_LOG_EVERY_S)
        try:
            cut_line = cut_log_fields(gateway_logs(ctx, started), seen.request_id)
        except AcceptanceError as e:
            res.notes.append(f"read {n + 1}: the gateway's log could not be read: {e}")
            continue
        if cut_line is not None:
            break
    received = int(cut_line["received_bytes"]) if cut_line else None
    gate.update(
        measured=True,
        cut_fired=bool(cuts >= 1 and row["status"] == "aborted"),
        bytes_at_cut=received if received is not None else estimate,
        bytes_source="gateway_log" if received is not None else "estimate",
        billed_completion_tokens=billed,
        mean_chunk_bytes=round(mean_bytes),
        estimate_bytes=estimate,
        request_id=seen.request_id,
    )
    if cut_line is None:
        res.notes.append(
            f"no `{CUT_LOG_MSG}` line for {seen.request_id} in {C5B_LOG_READS} reads: the"
            " estimate (billed x mean chunk bytes) is recorded only, never the gate"
        )
    res.numbers.update(
        cut_after_s=round(cut_after or 0.0, 1),
        client_too_slow=cuts,
        unforwarded_tokens=unforwarded,
        bytes_at_cut=gate["bytes_at_cut"],
        bytes_source=gate["bytes_source"],
        estimate_bytes=estimate,
        mean_chunk_bytes=round(mean_bytes),
        gateway_backlog_bytes=int(cut_line["backlog_bytes"]) if cut_line else None,
        gateway_completion_tokens_at_cut=(
            int(cut_line["completion_tokens_received"]) if cut_line else None
        ),
    )
    if ctx.c5b_gate.get("why"):
        res.numbers["gate"] = ctx.c5b_gate.get("why")
    check(
        row["status"] != "ok",
        "C5b: the stream completed while the driver read nothing: all of it fit in the"
        " buffers between the gateway and the driver",
    )
    check(cuts == 1, f"C5b: client_too_slow went up by {cuts:g}, not 1")
    assert seen.last_usage is not None
    _abort_checks(
        res,
        "C5b",
        row,
        dp=p1 - p0,
        dg=g1 - g0,
        client_saw=int(seen.last_usage["completion_tokens"]),
        tpot=tpot,
        upper=False,
    )
    check(unforwarded > 0, f"C5b: unforwarded completion tokens went up by {unforwarded:g}")
    # §3 step 1, §9 Q11: the cut under 6 MB, measured from the gateway's own line. Missing
    # data never passes: no line means the bytes at the cut were not measured.
    check(
        received is not None,
        f"C5b: no `{CUT_LOG_MSG}` line for {seen.request_id}: the bytes at the cut were not"
        " measured",
    )
    assert received is not None
    check(
        received < GATE_BYTES,
        f"C5b: the cut came at {received} bytes, not under 6 MB: re-plan C5b (a longer"
        " stream or a smaller buffer)",
    )


# ---------------------------------------------------------------------------- C6


def _row(ctx: SessionCtx, row_id: str) -> PodRow | None:
    for r in ctx.rows(ctx.model):
        if r.id == row_id:
            return r
    return None


def c6(ctx: SessionCtx, res: ItemResult) -> None:
    """C6: the pod terminated mid-stream (`m4_pod_ops terminate` in the poolmgr container
    after 10 content chunks of a 4000-token stream). 8B: one request gets 503, the
    replacement becomes ready (`ctx.wait_ready(not_pod=...)`), `loom-poolmgr reset`, its
    row goes to `ctx.shared["c6_replacement"]`. 70B: the trickle stops and the wake key
    goes before the kill; `loom-poolmgr stop` after the detection (module docstring)."""
    if ctx.rehearsal:
        raise NotRun("C6 terminates a RunPod pod: not on the mock backend")
    http = _http(ctx)
    old = ctx.ready_pod()
    pod = old.pod_id
    check(pod, f"the ready replica's row {old.id} has no pod id")
    assert pod is not None
    last_model = ctx.phase == "70b"
    res.numbers["killed_pod"] = pod
    if last_model:
        if ctx.trickle is not None:
            ctx.trickle.stop()
        ctx.platform.delete_wake(ctx.model)
    pause = (
        ctx.trickle.paused()
        if ctx.trickle is not None and not ctx.trickle.stopped
        else contextlib.nullcontext()
    )
    stopped = False
    try:
        with pause:
            kill_at = _c6(ctx, res, http, old, pod)
            if last_model:
                ctx.poolmgr.cli("stop", ctx.model)
                stopped = True
                new = [r for r in ctx.rows(ctx.model) if r.created_at > kill_at]
                res.numbers["rows_after_kill"] = len(new)
                check(not new, f"new serving_pods row(s) after the kill: {[r.id for r in new]}")
            else:
                _c6_replacement(ctx, res, http, pod)
    finally:
        if last_model and not stopped:
            with contextlib.suppress(Exception):
                ctx.poolmgr.cli("stop", ctx.model)


def _c6(ctx: SessionCtx, res: ItemResult, http: httpx.Client, old: PodRow, pod: str) -> dt.datetime:
    """The stream, the kill after 10 content chunks, the billing and the manager's
    detection. Returns when the kill was sent."""
    body = chat_body(
        ctx,
        f"{ctx.canary()} Count slowly from one upward, one number per line.",
        max_tokens=C6_TOKENS,
        min_tokens=C6_TOKENS,
        stream=True,
        stream_options=_stream_options(),
    )
    seen = StreamRead()
    killed_m: float | None = None
    kill_at = ctx.clock.now()
    error_m: float | None = None
    timeout = httpx.Timeout(C6_STREAM_TIMEOUT_S, connect=30)
    with http.stream("POST", "/chat/completions", json=body, timeout=timeout) as r:
        check(r.status_code == 200, f"C6 stream: {r.status_code}")
        seen.request_id = r.headers["x-loom-request-id"]
        for ev in sse(r.iter_lines()):
            ctx.checkpoint()
            seen.take(ev, ctx.clock.monotonic())
            if isinstance(ev, dict) and "error" in ev and error_m is None:
                error_m = ctx.clock.monotonic()
            if seen.content >= CONTENT_CHUNKS and killed_m is None:
                kill_at = ctx.clock.now()
                killed_m = ctx.clock.monotonic()
                ctx.poolmgr.module("m4_pod_ops", "terminate", pod)
                say(f"   C6: terminated {pod} after {seen.content} content chunks")
    rid = seen.request_id
    res.numbers["request_id"] = rid
    check(killed_m is not None, f"the stream ended after {seen.content} chunks, before the kill")
    assert killed_m is not None
    to_error = None if error_m is None else error_m - killed_m
    res.numbers.update(
        terminate_to_error_chunk_s=None if to_error is None else round(to_error, 1),
        stream_end=(
            None
            if to_error is None
            else ("read_timeout" if to_error >= GATEWAY_READ_TIMEOUT_S - 10 else "reset")
        ),
    )
    check(seen.done, "C6: the stream did not end with [DONE]")
    errs = seen.errors
    code = (errs[-1].get("error") or {}).get("code") if errs else None
    res.numbers["client_saw_error"] = code
    check(code == "upstream_lost", f"C6: no upstream_lost error chunk: {errs}")
    check(seen.last_usage is not None, "C6: no per-chunk usage")
    assert seen.last_usage is not None
    last_usage = seen.last_usage
    row = require_usage(ctx, [rid])[rid]
    got = (int(row["prompt_tokens"]), int(row["completion_tokens"]))
    want = (int(last_usage["prompt_tokens"]), int(last_usage["completion_tokens"]))
    res.numbers.update(
        billed_prompt_tokens=got[0],
        billed_completion_tokens=got[1],
        client_last_usage=list(want),
        cost_micros=int(row["cost_micros"]),
    )
    check(row["status"] == "aborted", f"C6: status {row['status']}, not aborted")
    check(got == want, f"C6: billed {got} != the last usage the client saw {want}")
    check(want[1] < C6_TOKENS, f"C6: not cut mid-way: {want[1]} completion tokens")

    # The manager's detection: a first miss triggers a GET (manager.py:775-791).
    window = 2 * ctx.timing.pod_state_every_s + ctx.timing.reconcile_every_s + 30
    gone = _row(ctx, old.id)
    while gone is not None and gone.state != "terminated":
        if (ctx.clock.now() - kill_at).total_seconds() > window + DETECT_SLACK_S:
            break
        ctx.sleep(1)
        gone = _row(ctx, old.id)
    check(gone is not None, f"the killed pod's row {old.id} is gone from serving_pods")
    assert gone is not None
    seen_at = ctx.clock.now()
    detected = None
    if gone.state == "terminated":
        detected = ((gone.terminated_at or seen_at) - kill_at).total_seconds()
    pool = ctx.platform.pool(ctx.model)
    res.numbers.update(
        detection_s=None if detected is None else round(detected, 1),
        detection_window_s=window,
        killed_row={
            "state": gone.state,
            "terminated_by": gone.terminated_by,
            "failure": gone.failure,
        },
        pool_state=pool.get("state"),
    )
    check(
        gone.state == "terminated",
        f"C6: the killed pod's row is {gone.state} {window + DETECT_SLACK_S:.0f} s after the kill",
    )
    assert detected is not None
    check(detected <= window, f"C6: detected after {detected:.0f} s, over {window:.0f} s")
    check(gone.terminated_by == "runpod", f"C6: terminated_by {gone.terminated_by}, not runpod")
    check(gone.failure == "pod_lost", f"C6: failure {gone.failure}, not pod_lost")
    routed = [r.get("id") for r in pool.get("replicas") or []]
    check(
        not (pool.get("state") == "ready" and pod in routed),
        f"C6: the pool still routes to {pod}",
    )
    return kill_at


def _c6_replacement(ctx: SessionCtx, res: ItemResult, http: httpx.Client, pod: str) -> None:
    """8B: one request gets 503 (it wakes the model), a replacement becomes ready, then
    `loom-poolmgr reset` (the kill is deliberate: out of the crash-loop count). The rows
    are read before the request that wakes the model (`wait_ready(before=...)`)."""
    before = ctx.pod_ids()
    r = http.post(
        "/chat/completions",
        json=chat_body(ctx, f"{ctx.canary()} Reply with ok.", max_tokens=4),
    )
    code = None
    with contextlib.suppress(ValueError, AttributeError, TypeError):
        code = (r.json().get("error") or {}).get("code")
    res.numbers["after_kill"] = {"status": r.status_code, "code": code}
    check(r.status_code == 503, f"C6: the request after the kill got {r.status_code}, not 503")
    check(code == "model_unavailable", f"C6: 503 code {code}, not model_unavailable")
    waited = ctx.wait_ready(not_pod=pod, before=before)
    ctx.poolmgr.cli("reset", ctx.model)
    new = ctx.ready_pod()
    ctx.shared["c6_replacement"] = new
    live = ctx.live_rows(ctx.model)
    created_to_ready = (
        None if new.ready_at is None else round((new.ready_at - new.created_at).total_seconds(), 1)
    )
    res.numbers["replacement"] = {
        "pod": new.pod_id,
        "ready_after_s": round(waited, 1),
        "created_to_ready_s": created_to_ready,
        "first_token_s": new.stages.get("first_token"),
        "stages_s": {k: round(v, 1) for k, v in new.stages.items()},
        "data_center": new.data_center,
    }
    check(new.pod_id != pod, "C6: the replacement is the killed pod")
    check(len(live) == 1, f"C6: {len(live)} live pods after the replacement")


# ---------------------------------------------------------------------------- C15


def tcp_open(host: str, port: int, timeout_s: float = C15_PROBE_TIMEOUT_S) -> bool:
    """Whether a TCP connect to host:port completes (tests replace this)."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


@dataclass
class _Probe:
    outcome: str = ""  # "gone" or "still_answering"
    rounds: int = 0
    dense_rounds: int = 0
    last_answer_at: dt.datetime | None = None
    gone_at: dt.datetime | None = None


def _round(host: str, ports: list[int], timeout_s: float) -> bool:
    """Whether either port answers, both tried at once."""
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        return any(pool.map(lambda port: tcp_open(host, port, timeout_s), ports))


def _probe_until_gone(
    ctx: SessionCtx, row: PodRow, deadline: dt.datetime, epoch: dt.datetime
) -> _Probe:
    """TCP connects to the pod's public SSH and proxy ports until three rounds in a row get
    neither (gone), or a round still gets one at `deadline`: every 10 s, then every second
    from `C15_DENSE_FROM_S` before `epoch` (both ports at once, 1 s timeout)."""
    assert row.public_ip is not None
    ports = [p for p in (row.ssh_port, row.proxy_port) if p]
    dense_from = epoch - dt.timedelta(seconds=C15_DENSE_FROM_S)
    p = _Probe()
    streak = 0
    while True:
        now = ctx.clock.now()
        dense = now >= dense_from
        if dense:
            answered = _round(row.public_ip, ports, C15_DENSE_TIMEOUT_S)
            p.dense_rounds += 1
        else:
            answered = any(tcp_open(row.public_ip, port) for port in ports)
        p.rounds += 1
        if answered:
            streak = 0
            p.gone_at = None
            p.last_answer_at = now
            if now >= deadline:
                p.outcome = "still_answering"
                return p
        else:
            streak += 1
            if streak == 1:
                p.gone_at = now
            if streak >= C15_GONE_STREAK:
                p.outcome = "gone"
                return p
        if dense:
            ctx.sleep(C15_DENSE_EVERY_S)
        else:
            # Never sleep past the dense start.
            left = (dense_from - ctx.clock.now()).total_seconds()
            ctx.sleep(max(min(C15_PROBE_EVERY_S, left), 0.0) or C15_DENSE_EVERY_S)


def pod_clock(ctx: SessionCtx, row: PodRow) -> dict[str, Any]:
    """The pod's clock against the box's (`m4_pod_checks pod-clock` over the manager's
    pinned SSH, from the poolmgr container): {measured, theta_lo, theta_hi, rtt_ms}."""
    out = ctx.poolmgr.module(
        "m4_pod_checks",
        "pod-clock",
        data={"pod_id": row.pod_id, "host": row.public_ip, "port": row.ssh_port},
        timeout=120,
    )
    doc: dict[str, Any] = _last_json(out)
    return doc


def c15_problems(
    *,
    epoch: dt.datetime,
    deadline: dt.datetime,
    clock: dict[str, Any],
    last_answer_at: dt.datetime | None,
    gone_at: dt.datetime | None,
    pod: str,
) -> list[str]:
    """§4 C15, §9 Q11: gone at or after the lease epoch, judged in the pod's time and
    conservatively. The pod holds the epoch as whole seconds (`serve_lease`: LEASE_EPOCH =
    int), and decides on `date +%s`. With theta = pod clock - box clock in [lo, hi]:

    - not early: the last answer (box time) + lo >= the pod's epoch: the pod was still
      there at or after its epoch by its own clock, whatever the uncertainty;
    - the old rule kept: gone (box time) >= epoch - 5 s;
    - not late: gone (box time) < epoch + 120 s, and gone + hi < the pod's epoch + 120 s.

    An unmeasured offset or no answer at all fails."""
    out = []
    if not clock.get("measured"):
        return [f"C15: the pod's clock offset was not measured ({clock.get('error')})"]
    if last_answer_at is None or gone_at is None:
        return [f"C15: {pod} never answered a probe, or was never gone"]
    lo, hi = float(clock["theta_lo"]), float(clock["theta_hi"])
    pod_epoch = math.floor(epoch.timestamp())
    if last_answer_at.timestamp() + lo < pod_epoch:
        out.append(
            f"C15: {pod} last answered at {last_answer_at.isoformat()}, {lo:+.3f} s on the"
            f" pod's clock: before its lease epoch {pod_epoch} (it ended early)"
        )
    if gone_at < epoch - dt.timedelta(seconds=OLD_RULE_SKEW_S):
        out.append(
            f"C15: {pod} was gone at {gone_at.isoformat()}, before its lease epoch"
            f" {epoch.isoformat()}"
        )
    if gone_at >= deadline or gone_at.timestamp() + hi >= pod_epoch + C15_GRACE_S:
        out.append(
            f"C15: {pod} was gone only at {gone_at.isoformat()} ({hi:+.3f} s on the pod's"
            " clock), not before epoch + 120 s"
        )
    return out


def c15(ctx: SessionCtx, res: ItemResult) -> None:
    """C15 (8B only): C6's replacement terminates itself at its lease while the poolmgr
    container is stopped. The trickle stops and the wake key goes first; the container is
    started again on every exit path."""
    if ctx.phase != "8b":
        raise NotRun("C15 runs on the 8B only")
    rep: PodRow | None = ctx.shared.get("c6_replacement")
    if rep is None:
        raise NotRun("C6 left no replacement pod")
    row = _row(ctx, rep.id)
    check(row is not None and row.live, f"C6's replacement {rep.pod_id} is not live")
    assert row is not None
    check(
        bool(row.pod_id and row.public_ip and row.ssh_port and row.proxy_port),
        f"the replacement's row has no public address: {row.public_ip} {row.ssh_port}"
        f" {row.proxy_port}",
    )
    pod = str(row.pod_id)
    res.numbers["pod"] = pod
    # The clock offset, before the poolmgr container stops (its SSH key and the pinned
    # host key live there). Not measured: C15 fails (never a fixed allowance).
    try:
        clock = pod_clock(ctx, row)
    except Exception as e:
        clock = {"measured": False, "error": f"{type(e).__name__}: {e}"[:200]}
    res.numbers["clock"] = clock
    check(clock.get("measured") is True, f"C15: the pod's clock was not read ({clock})")
    if ctx.trickle is not None:
        ctx.trickle.stop()
    ctx.platform.delete_wake(ctx.model)
    began = ctx.clock.now()
    stopped_m = ctx.clock.monotonic()
    running = False
    try:
        # Inside the try: a signal during `docker stop` (StopRequested) still starts it.
        ctx.poolmgr.stop()
        stopped_m = ctx.clock.monotonic()
        res.notes.append("H1 fires while the poolmgr container is stopped: expected (§4 C15)")
        # Read after the stop: the manager can no longer renew it.
        last = _row(ctx, row.id)
        epoch = last.lease_until if last is not None else None
        check(epoch is not None, f"the replacement {pod} has no lease_until")
        assert epoch is not None
        deadline = epoch + dt.timedelta(seconds=C15_GRACE_S)
        res.numbers["lease_epoch"] = epoch.isoformat()
        probe = _probe_until_gone(ctx, row, deadline, epoch)
        ctx.poolmgr.start()
        running = True
    finally:
        if not running:
            ctx.poolmgr.start()
    res.numbers.update(
        poolmgr_down_s=round(ctx.clock.monotonic() - stopped_m, 1),
        probe_rounds=probe.rounds,
        dense_rounds=probe.dense_rounds,
        pod_epoch=math.floor(epoch.timestamp()),
        last_answer_at=None if probe.last_answer_at is None else probe.last_answer_at.isoformat(),
        gone_at=None if probe.gone_at is None else probe.gone_at.isoformat(),
        gone_after_epoch_s=(
            None if probe.gone_at is None else round((probe.gone_at - epoch).total_seconds(), 1)
        ),
    )
    if probe.outcome == "still_answering":
        ctx.poolmgr.cli("stop", ctx.model)
        ctx.poolmgr.module("m4_pod_ops", "terminate", pod)
        res.numbers["terminated_by_driver"] = pod
        raise AcceptanceError(
            f"C15: {pod} still answers {C15_GRACE_S:.0f} s after its lease epoch: stopped"
            " and terminated by the driver"
        )
    pods = list_pods(ctx)
    listed = [p for p in pods if p.get("id") == pod]
    res.numbers["runpod_pods"] = len(pods)
    problems = c15_problems(
        epoch=epoch,
        deadline=deadline,
        clock=clock,
        last_answer_at=probe.last_answer_at,
        gone_at=probe.gone_at,
        pod=pod,
    )
    check(not problems, "; ".join(problems))
    check(
        all(p.get("desiredStatus") == "TERMINATED" for p in listed),
        f"C15: RunPod still lists {pod}: {listed}",
    )

    # Adoption: the row terminated by runpod, the lease record deleted, no new pod.
    t0 = ctx.clock.monotonic()
    after = _row(ctx, row.id)
    while (after is None or after.state != "terminated") and (
        ctx.clock.monotonic() - t0 < ADOPT_WAIT_S
    ):
        ctx.sleep(2)
        after = _row(ctx, row.id)
    check(after is not None and after.state == "terminated", f"C15: {pod}'s row is not terminated")
    assert after is not None
    res.numbers["row"] = {"terminated_by": after.terminated_by, "failure": after.failure}
    check(after.terminated_by == "runpod", f"C15: terminated_by {after.terminated_by}, not runpod")
    record = lease_record(ctx, pod)
    while record.get("exists") and ctx.clock.monotonic() - t0 < ADOPT_WAIT_S:
        ctx.sleep(2)
        record = lease_record(ctx, pod)
    res.numbers["lease_record"] = record.get("exists")
    check(not record.get("exists"), f"C15: the lease record of {pod} is still there")
    new = [r for r in ctx.rows(ctx.model) if r.created_at > began]
    res.numbers["rows_after"] = len(new)
    check(not new, f"C15: new serving_pods row(s): {[r.pod_id or r.id for r in new]}")
