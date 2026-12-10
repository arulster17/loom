"""M1 acceptance on the running compose stack (docs/phase1-m1-acceptance.md).

Drives the real stack from the outside, as a user would: the web app over HTTP exactly
as a browser without JavaScript does (React's progressive-enhancement form posts, so the
same server actions run), the magic link read from Mailpit's API, the gateway with the
unmodified OpenAI Python SDK, the Stripe stub's pay page. Checks every number against
Postgres, Redis and the mock engines' own counters, and records it.

    docker compose up -d --build --wait              # with LOOM_ADMIN_EMAILS set, below
    uv run loom-m1-acceptance --json /tmp/m1.json    # ~8 minutes; exit 0 = every item passed

The pods are the pool manager's (M2, `poolmgr` on its local backend: the bench mock
engine behind loom-podproxy, inside the poolmgr container). Models start cold, so the
flow first warms both with `loom-poolmgr warm`; where M1 drove poolsim, this drives the
manager's CLI (`stop` for the cold model of item f, `warm` to bring a model back) and
reads the engines' own counters on the pod (`pod_tool.py`, piped into that container).

The admin is bootstrapped through `LOOM_ADMIN_EMAILS`, which must contain `--admin-email`
(default `admin@m1.test`). Ports default to the compose defaults; a second stack on moved
ports (`-p loom-m1accept`, `LOOM_*_PORT`) is reached with the flags or `LOOM_ACCEPT_*`.
It creates its own users and orgs (random emails), so it can run repeatedly against one
stack; `--only a,b` runs a subset (the flow `0` always runs first, it creates the tenants).

Items (the M1 row of docs/phase1-runpod-plan.md §13 and the brief §8.4):

0  sign up -> pending -> admin approves -> $5 -> key -> SDK (both models, stream and not,
   chat and completions) and the playground -> usage rows and balance drop match
a  usage in Postgres = engine-reported tokens, incl. a client abort, a client that
   stops reading (cut, billed what the gateway received) and a killed pod (its engine
   killed; the manager fails the pod and starts a replacement)
b  a revoked key (and a suspended org) is refused within 5 s
c  concurrent load against a small balance cannot overshoot it
d  gateway p50 added overhead < 10 ms (gateway vs direct to the pod, same mTLS path)
e  loom-loadtest: TTFT and tokens/s through the gateway
f  cold model: 503 model_unavailable + Retry-After, then ready
g  Stripe stub checkout credits exactly once (and a replayed event does not)
h  cross-tenant spot checks, web and API
i  no prompt or completion text (or API key) in any container's logs

Checks added with the second review's fixes (docs/phase1-m1-acceptance.md):

j  a 20k-token prompt without max_tokens succeeds; chat_template refused; an unknown key
   refused before its body; last_used_at written; web security headers; a Stripe refund
   delivered before its purchase is applied with it
k  gateway SIGTERM mid-stream: server_shutdown chunk + [DONE], streamed tokens billed,
   reservation released, container back healthy
l  Redis stopped mid-stream: new requests get a fast 503, the settle is spooled and lands
   exactly once when Redis is back
m  Redis FLUSHALL: the stack heals by itself (pool woken, balance reloaded, billing's
   consumer group recreated, Redis usage = Postgres)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import html
import io
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import psycopg
import redis

from loom_platform.ledger import STRIPE_CLEARING
from loom_platform.limiter import org_key

ITEMS = "0abcdefghijklm"
MODELS = ("qwen3-8b", "llama-3.3-70b-instruct-fp8")
POOLMGR = "poolmgr"  # the compose service: the manager and its local pods
RAISED_LIMITS = {"rpm_limit": 100_000, "tpm_limit": 1_000_000_000, "concurrency_limit": 256}


class AcceptanceError(AssertionError):
    pass


def check(cond: object, message: str) -> None:
    if not cond:
        raise AcceptanceError(message)


# ---------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class Stack:
    web: str
    gateway: str  # base URL with /v1
    mailpit: str
    database_url: str
    redis_url: str
    project: str
    admin_email: str
    gateway_metrics: str
    billing: str = "http://localhost:8090"
    stub_secret_file: str = ".dev/certs/stripe-stub-webhook.secret"

    @property
    def gateway_root(self) -> str:
        return self.gateway.removesuffix("/v1")


def stack_from_env(args: argparse.Namespace | None = None) -> Stack:
    env = os.environ.get

    def port(var: str, default: int) -> int:
        return int(env(var) or default)

    pg, rds = port("LOOM_PG_PORT", 5432), port("LOOM_REDIS_PORT", 6379)
    defaults = {
        "web": env("LOOM_ACCEPT_WEB_URL") or f"http://localhost:{port('LOOM_WEB_PORT', 3000)}",
        "gateway": env("LOOM_ACCEPT_GATEWAY_URL")
        or f"http://localhost:{port('LOOM_GATEWAY_PORT', 8080)}/v1",
        "mailpit": env("LOOM_ACCEPT_MAILPIT_URL")
        or f"http://localhost:{port('LOOM_MAILPIT_UI_PORT', 8025)}",
        "database_url": env("LOOM_ACCEPT_DATABASE_URL")
        or f"postgresql://loom:loom@localhost:{pg}/loom_platform",
        "redis_url": env("LOOM_ACCEPT_REDIS_URL") or f"redis://localhost:{rds}/0",
        "project": env("COMPOSE_PROJECT_NAME") or "loom",
        "admin_email": "admin@m1.test",
        "gateway_metrics": env("LOOM_ACCEPT_GATEWAY_METRICS_URL")
        or f"http://localhost:{port('LOOM_GATEWAY_METRICS_PORT', 9100)}/metrics",
        "billing": env("LOOM_ACCEPT_BILLING_URL")
        or f"http://localhost:{port('LOOM_BILLING_PORT', 8090)}",
        "stub_secret_file": env("LOOM_ACCEPT_STUB_SECRET_FILE")
        or ".dev/certs/stripe-stub-webhook.secret",
    }
    if args is not None:
        for k in defaults:
            v = getattr(args, k, None)
            if v:
                defaults[k] = v
    return Stack(**defaults)


# ---------------------------------------------------------------------------- results


@dataclass
class ItemResult:
    item: str
    title: str
    status: str = "PASS"
    numbers: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0


class Report:
    def __init__(self) -> None:
        self.items: list[ItemResult] = []
        self.canaries: set[str] = set()  # prompt markers, completions, keys: never in logs
        self.started = time.time()

    def to_json(self) -> dict[str, Any]:
        return {
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started)),
            "items": [vars(i) for i in self.items],
        }

    @property
    def passed(self) -> bool:
        return all(i.status == "PASS" for i in self.items)


def say(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------- web (no JS)


@dataclass
class Form:
    attrs: dict[str, str]
    fields: list[tuple[str, str, str]]  # name, value, type
    buttons: list[tuple[str, str]]  # name, value

    def value(self, name: str) -> str | None:
        for n, v, _ in self.fields:
            if n == name:
                return v
        return None

    def has(self, *names: str) -> bool:
        return all(self.value(n) is not None for n in names)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._cur: Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self._cur = Form(a, [], [])
            self.forms.append(self._cur)
        elif self._cur is None:
            return
        elif tag == "input" and a.get("name"):
            kind = a.get("type", "text")
            if kind == "checkbox" and "checked" not in a:
                return
            self._cur.fields.append((a["name"], a.get("value", ""), kind))
        elif tag == "button" and a.get("name"):
            self._cur.buttons.append((a["name"], a.get("value", "")))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._cur = None


def parse_forms(page: str) -> list[Form]:
    p = _FormParser()
    p.feed(page)
    return p.forms


def visible(page: str) -> str:
    """Page text without React's `<!-- -->` separators between text segments."""
    return html.unescape(page.replace("<!-- -->", ""))


def page_errors(page: str) -> list[str]:
    return [
        html.unescape(re.sub(r"<[^>]+>", "", m))
        for m in re.findall(r'<p class="[^"]*text-red-700[^"]*">(.*?)</p>', page)
    ]


class Browser:
    """A cookie-keeping HTTP client that uses the web app as a no-JS browser would:
    GET pages, submit their server-action forms as multipart posts."""

    def __init__(self, web: str, email: str) -> None:
        self.web = web.rstrip("/")
        self.email = email
        self.http = httpx.Client(
            base_url=self.web, follow_redirects=False, timeout=60, trust_env=False
        )

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, *, follow: bool = True) -> httpx.Response:
        r = self.http.get(path)
        hops = 0
        while follow and r.is_redirect and hops < 8:
            loc = r.headers["location"]
            if loc.startswith("http") and not loc.startswith(self.web):
                return r  # leaving the app (Stripe stub): the caller follows
            r = self.http.get(loc)
            hops += 1
        return r

    def submit(
        self,
        path: str,
        match: Callable[[Form], bool],
        values: dict[str, str] | None = None,
        button: tuple[str, str] | None = None,
        origin: str | None = None,
    ) -> httpx.Response:
        page = self.get(path)
        check(page.status_code == 200, f"GET {path}: {page.status_code}")
        forms = [f for f in parse_forms(page.text) if match(f)]
        check(len(forms) == 1, f"{path}: expected one matching form, found {len(forms)}")
        form = forms[0]
        data: list[tuple[str, str]] = []
        values = dict(values or {})
        for name, value, _ in form.fields:
            data.append((name, values.pop(name, value)))
        data += list(values.items())
        if button is not None:
            check(button in form.buttons, f"{path}: no button {button}")
            data.append(button)
        files = [(k, (None, v)) for k, v in data]
        return self.http.post(
            path,
            files=files,  # type: ignore[arg-type]
            headers={"Origin": origin or self.web, "Accept": "text/html"},
        )


def mailpit_link(stack: Stack, email: str, timeout_s: float = 30) -> str:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(base_url=stack.mailpit, timeout=10, trust_env=False) as mp:
        while time.monotonic() < deadline:
            found = mp.get("/api/v1/search", params={"query": f'to:"{email}"'}).json()
            if found.get("messages"):
                msg = mp.get(f"/api/v1/message/{found['messages'][0]['ID']}").json()
                m = re.search(r"https?://\S+/api/auth/callback/nodemailer\?\S+", msg["Text"])
                check(m, f"no magic link in the email to {email}")
                assert m is not None
                return m.group(0)
            time.sleep(0.25)
    raise AcceptanceError(f"no email to {email} in Mailpit within {timeout_s} s")


def sign_in(stack: Stack, email: str) -> Browser:
    b = Browser(stack.web, email)
    r = b.submit("/signin", lambda f: f.has("email"), {"email": email})
    check(r.status_code in (303, 302), f"sign-in form: {r.status_code} {page_errors(r.text)}")
    check("verify-request" in r.headers.get("location", ""), "sign-in did not ask to check email")
    link = mailpit_link(stack, email)
    check(link.startswith(stack.web), f"magic link {link!r} is not on {stack.web}")
    r = b.http.get(link)
    check(r.is_redirect, f"magic link: {r.status_code}")
    check("authjs.session-token" in b.http.cookies, "no session cookie after the magic link")
    return b


def create_key(b: Browser, name: str) -> str:
    r = b.submit("/dashboard/keys", lambda f: f.has("name", "spend_limit"), {"name": name})
    check(r.status_code == 200, f"create key: {r.status_code}")
    m = re.search(r'data-testid="new-key"[^>]*>(loom_sk_[A-Za-z0-9_]+)<', r.text)
    check(m, f"create key: no key shown; errors {page_errors(r.text)}")
    assert m is not None
    return m.group(1)


# ---------------------------------------------------------------------------- database


class Db:
    def __init__(self, url: str) -> None:
        self.conn = psycopg.connect(url, autocommit=True)

    def one(self, sql: str, *params: Any) -> Any:
        row = self.conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        return None if row is None else row[0]

    def rows(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        return list(self.conn.execute(sql, params).fetchall())  # type: ignore[arg-type]

    def org_of(self, email: str) -> str:
        org = self.one(
            "SELECT m.org_id::text FROM org_members m JOIN users u ON u.id = m.user_id"
            " WHERE u.email = %s",
            email,
        )
        check(org, f"no org for {email}")
        return str(org)

    def key_id(self, plaintext: str) -> str:
        import hashlib

        kid = self.one(
            "SELECT id::text FROM api_keys WHERE key_hash = %s",
            hashlib.sha256(plaintext.encode()).digest(),
        )
        check(kid, "API key not in api_keys")
        return str(kid)

    def balance(self, org: str) -> tuple[int, int, int]:
        """(credit_total, usage_total, posted ledger balance)"""
        row = self.rows(
            "SELECT loom_org_credit_total(%s), loom_org_usage_total(%s), loom_org_balance(%s)",
            org,
            org,
            org,
        )[0]
        return int(row[0]), int(row[1]), int(row[2])

    def usage(self, ids: list[str], timeout_s: float = 30) -> dict[str, dict[str, Any]]:
        """usage_events rows for these request ids, waiting for billing to consume them."""
        deadline = time.monotonic() + timeout_s
        while True:
            rows = self.rows(
                "SELECT id::text, org_id::text, api_key_id::text, model_id, prompt_tokens,"
                " completion_tokens, cached_prompt_tokens, cost_micros, status,"
                " ledger_transaction_id::text, price_version"
                " FROM usage_events WHERE id = ANY(%s::uuid[])",
                ids,
            )
            if len(rows) == len(set(ids)) or time.monotonic() > deadline:
                break
            time.sleep(0.25)
        names = (
            "id org_id api_key_id model_id prompt_tokens completion_tokens cached_prompt_tokens"
            " cost_micros status ledger_transaction_id price_version"
        ).split()
        out = {r[0]: dict(zip(names, r, strict=True)) for r in rows}
        missing = set(ids) - set(out)
        check(not missing, f"usage events never reached Postgres: {sorted(missing)}")
        return out

    def raise_limits(self, org: str) -> None:
        self.conn.execute(
            "UPDATE orgs SET rpm_limit = %(rpm_limit)s, tpm_limit = %(tpm_limit)s,"
            " concurrency_limit = %(concurrency_limit)s WHERE id = %(org)s",
            {**RAISED_LIMITS, "org": org},
        )
        self.conn.execute(
            "UPDATE api_keys SET rpm_limit = %(rpm_limit)s, tpm_limit = %(tpm_limit)s,"
            " concurrency_limit = %(concurrency_limit)s WHERE org_id = %(org)s",
            {**RAISED_LIMITS, "org": org},
        )


# ---------------------------------------------------------------------------- docker


def container(stack: Stack, service: str) -> str:
    out = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={stack.project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    check(len(out) == 1, f"compose service {service} of project {stack.project}: {out}")
    return out[0]


def docker(*args: str, input_text: str | None = None, timeout: float = 600) -> str:
    r = subprocess.run(
        ["docker", *args], input=input_text, capture_output=True, text=True, timeout=timeout
    )
    if r.returncode != 0:
        raise AcceptanceError(f"docker {' '.join(args[:3])}: {r.returncode} {r.stderr[-500:]}")
    return r.stdout


def wait_healthy(cid: str, timeout_s: float = 90) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        state = docker("inspect", "-f", "{{.State.Health.Status}}", cid).strip()
        if state == "healthy":
            return time.monotonic() - t0
        time.sleep(0.5)
    raise AcceptanceError(f"container {cid} not healthy within {timeout_s} s")


# ---------------------------------------------------------------------------- the pool manager


def poolmgr(stack: Stack, *args: str) -> str:
    """`loom-poolmgr <args>` in the manager's container (its admin CLI). For a queued
    command this returns once the command is queued, not applied: `poolmgr_applied`."""
    return docker("exec", container(stack, POOLMGR), "loom-poolmgr", *args)


# The manager's admin queue (contracts §10, `loom:poolmgr:admin`): these CLI commands push
# onto it and exit; the manager pops it at the start of its next tick. `warm` is not queued
# (it sets the wake key itself).
ADMIN_QUEUE = "loom:poolmgr:admin"  # loom_poolmgr.manager.ADMIN_QUEUE
QUEUED_COMMANDS = frozenset({"drain", "stop", "reset", "rekey", "local-capacity"})
# Completed ticks: the count of the manager's tick histogram, observed when a tick ends,
# after that tick's admin commands (loom_poolmgr.manager.reconcile_once).
TICKS_METRIC = "loom_poolmgr_reconcile_seconds_count"
ADMIN_APPLY_TIMEOUT_S = 60.0  # the manager ticks every 15 s (config/serving.yaml)
# The gateway serves a pool hash from its cache for up to `pool_cache_ttl_s`, which its
# settings bound to at most 1 s (loom_gateway.settings; loom_poolmgr.manager.POOL_CACHE_TTL_S).
GATEWAY_POOL_CACHE_MAX_S = 1.0
# Run in the manager's container: its own metrics, from its own port (0 means none: fail).
_METRICS_SCRIPT = """\
import os, sys, urllib.request
port = os.environ.get("LOOM_POOLMGR_METRICS_PORT") or "9102"
if port == "0":
    sys.exit("LOOM_POOLMGR_METRICS_PORT is 0: the manager serves no metrics")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
sys.stdout.write(opener.open(f"http://127.0.0.1:{port}/metrics", timeout=10).read().decode())
"""


def reconcile_ticks(metrics_text: str) -> int:
    """The manager's completed ticks from its Prometheus text (`TICKS_METRIC`)."""
    for line in metrics_text.splitlines():
        if line.startswith(TICKS_METRIC + " "):
            return int(float(line.split()[1]))
    raise AcceptanceError(f"the manager's metrics carry no {TICKS_METRIC}")


def poolmgr_ticks(stack: Stack) -> int:
    """The running manager's completed ticks, read in its container."""
    text = docker("exec", container(stack, POOLMGR), "python", "-c", _METRICS_SCRIPT, timeout=30)
    return reconcile_ticks(text)


def poolmgr_started(stack: Stack) -> str:
    """The manager container's id and start time: both change when the manager restarts
    (`loom-poolmgr run` is the container's process; when it exits, the container stops)."""
    cid = container(stack, POOLMGR)
    return docker("inspect", "-f", "{{.Id}} {{.State.StartedAt}}", cid, timeout=30).strip()


def poolmgr_applied(stack: Stack, r: redis.Redis, *args: str, deadline: float | None = None) -> str:
    """`loom-poolmgr <args>` for a queued command (`QUEUED_COMMANDS`), returning only once
    the manager has applied it; returns the CLI's output.

    The CLI pushes the command and exits; the manager applies it on its next tick, so a
    check that acts right after the CLI raced that tick (CI run 48422084338: a `stop`
    queued on an already-cold model was applied only by the tick the check's own 503 woke,
    and deleted that 503's wake key). The manager's signals: a tick pops every queued
    command at its start and applies each before popping the next, so the queue empties
    only once a tick has popped this one; and its tick count rises when a tick ends, after
    its admin commands. Ticks never overlap. So once the queue was seen empty, the first
    tick to end after a count read then is the one that popped the command, or a later
    one: when the count has risen past that read, the command was applied. That read
    usually comes after the popping tick has ended, so the wait is up to two ticks.

    A restarted manager counts from 0 and has lost a command its predecessor popped but
    had not applied, so a restart fails this: a count below the read at once, and a
    change of the manager container's id or start time (`poolmgr_started`, read before
    the push and again at the end) when the new count has already passed the read.

    Not caught: a tick that raises while applying the command (a Redis error in a `stop`,
    say) still ends and raises the count, and the manager logs the failure ("reconcile
    tick failed") but exports no metric of it, so this returns as if it was applied.

    Raises AcceptanceError when the command is still queued, or no tick has ended, by
    `deadline` (monotonic; default `ADMIN_APPLY_TIMEOUT_S` from now): never a pass."""
    if not args or args[0] not in QUEUED_COMMANDS:
        raise ValueError(f"not a queued admin command: {args!r}")
    end = time.monotonic() + ADMIN_APPLY_TIMEOUT_S if deadline is None else deadline
    what = "loom-poolmgr " + " ".join(args)
    started = poolmgr_started(stack)
    out = poolmgr(stack, *args)
    while True:
        queued: int = r.llen(ADMIN_QUEUE)  # type: ignore[assignment]
        if not queued:
            break
        if time.monotonic() >= end:
            raise AcceptanceError(f"{what}: {queued} command(s) still queued (no manager tick)")
        time.sleep(0.2)
    seen = poolmgr_ticks(stack)
    while True:
        ticks = poolmgr_ticks(stack)
        if ticks < seen:
            raise AcceptanceError(
                f"{what}: the manager restarted while the command was being applied"
                f" (tick count {ticks} after {seen})"
            )
        if ticks > seen:
            break
        if time.monotonic() >= end:
            raise AcceptanceError(f"{what}: popped, but no manager tick ended after it")
        time.sleep(0.2)
    now_started = poolmgr_started(stack)
    if now_started != started:
        raise AcceptanceError(
            f"{what}: the manager restarted while the command was being applied"
            f" (container {started!r}, now {now_started!r})"
        )
    return out


def wait_gateway_pool_cache(seen_at: float) -> None:
    """Return once the gateway can no longer answer from a pool hash read before
    `seen_at` (monotonic), the time the caller saw the hash's current state in Redis: a
    cached entry lives `pool_cache_ttl_s` from its read, at most
    `GATEWAY_POOL_CACHE_MAX_S`. The gateway gives no signal of its own; this is its
    documented bound, the one the manager's drain waits on too (`2 x POOL_CACHE_TTL_S`).
    In CI run 48422084338 the second request of `no_capacity` came 0.5 s after the first
    and was answered from the first one's cached `cold`."""
    left = seen_at + GATEWAY_POOL_CACHE_MAX_S - time.monotonic()
    if left > 0:
        time.sleep(left)


def pod_tool(stack: Stack, *args: str) -> str:
    """`pod_tool.py <args>` in the manager's container, where the local pods run."""
    source = (Path(__file__).parent / "pod_tool.py").read_text()
    return docker("exec", "-i", container(stack, POOLMGR), "python", "-", *args, input_text=source)


def pool_of(r: redis.Redis, model: str) -> dict[str, Any]:
    """`loom:pool:<model>` as the gateway reads it (contracts §10); `{}` when absent."""
    raw: dict[Any, Any] = r.hgetall(f"loom:pool:{model}")  # type: ignore[assignment]
    h = {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }
    if h:
        h["replicas"] = json.loads(h.get("replicas") or "[]")
    return h


def ready_replica(r: redis.Redis, model: str) -> dict[str, Any] | None:
    pool = pool_of(r, model)
    if pool.get("state") == "ready" and pool["replicas"]:
        replica: dict[str, Any] = pool["replicas"][0]
        return replica
    return None


def ensure_ready(stack: Stack, r: redis.Redis, model: str, timeout_s: float = 240) -> float:
    """Wake `model` through the manager (`loom-poolmgr warm`) until its pool is ready;
    returns the seconds it took (0 when it already was)."""
    t0 = time.monotonic()
    if ready_replica(r, model):
        return 0.0
    last_warm = -math.inf
    while time.monotonic() - t0 < timeout_s:
        if ready_replica(r, model):
            return time.monotonic() - t0
        if time.monotonic() - last_warm > 15:  # a wake lives 600 s; this is cheap anyway
            poolmgr(stack, "warm", model)
            last_warm = time.monotonic()
        time.sleep(1)
    raise AcceptanceError(f"{model}: not ready within {timeout_s} s: {pool_of(r, model)}")


def live_pods(db: Db, model: str) -> int:
    """The model's `serving_pods` rows not terminated (they count against max_replicas)."""
    return int(
        db.one(
            "SELECT count(*) FROM serving_pods WHERE model_id = %s AND state <> 'terminated'",
            model,
        )
    )


def stop_model(stack: Stack, r: redis.Redis, db: Db, model: str, timeout_s: float = 120) -> float:
    """`loom-poolmgr stop <model>`, applied by the manager (`poolmgr_applied`), then wait
    until its pods are terminated and its pool is cold, as the gateway sees it too
    (`wait_gateway_pool_cache`); returns the seconds it took. Without the first wait a
    model already cold passed at once while the stop was still queued, and the stop then
    deleted the wake key of the caller's next 503."""
    t0 = time.monotonic()
    poolmgr_applied(stack, r, "stop", model, deadline=t0 + timeout_s)
    while time.monotonic() - t0 < timeout_s:
        if live_pods(db, model) == 0 and pool_of(r, model).get("state") == "cold":
            wait_gateway_pool_cache(time.monotonic())
            return time.monotonic() - t0
        time.sleep(1)
    raise AcceptanceError(f"{model}: not stopped within {timeout_s} s: {pool_of(r, model)}")


def wait_replaced(
    stack: Stack, r: redis.Redis, model: str, old_pod: str, timeout_s: float = 420
) -> float:
    """After `old_pod` was killed: wait until the manager has failed it and published a
    new ready replica (the replacement starts on demand, so keep a wake alive, as the
    gateway's 503s would); returns the seconds it took."""
    t0 = time.monotonic()
    last_warm = -math.inf
    while time.monotonic() - t0 < timeout_s:
        rep = ready_replica(r, model)
        if rep is not None and rep["id"] != old_pod:
            return time.monotonic() - t0
        if rep is None and time.monotonic() - last_warm > 15:
            poolmgr(stack, "warm", model)
            last_warm = time.monotonic()
        time.sleep(2)
    raise AcceptanceError(f"{model}: {old_pod} not replaced within {timeout_s} s")


def engine_metrics(stack: Stack, model: str, *names: str) -> dict[str, float]:
    """The named samples (summed over labels) of the mock engine of `model`'s ready
    replica, read on the pod itself from the engine's own Prometheus endpoint."""
    r = redis.Redis.from_url(stack.redis_url)
    try:
        rep = ready_replica(r, model)
    finally:
        r.close()
    check(rep is not None, f"{model} has no ready replica")
    assert rep is not None
    text = pod_tool(stack, "metrics", rep["id"])
    vals = {}
    for name in names:
        total = 0.0
        for line in text.splitlines():
            if line.startswith(name + " ") or line.startswith(name + "{"):
                total += float(line.rsplit(" ", 1)[1])
        vals[name] = total
    return vals


def engine_counters(stack: Stack, model: str) -> tuple[int, int]:
    """(prompt_tokens_total, generation_tokens_total) of `model`'s engine."""
    prompt, generation = "vllm:prompt_tokens_total", "vllm:generation_tokens_total"
    vals = engine_metrics(stack, model, prompt, generation)
    return int(vals[prompt]), int(vals[generation])


def wait_engine_idle(stack: Stack, model: str, timeout_s: float = 20) -> float:
    """Wait until `model`'s engine runs no request (`vllm:num_requests_running` 0), so
    its counters hold every token of an aborted request; returns the seconds it took."""
    t0 = time.monotonic()
    while True:
        running = engine_metrics(stack, model, "vllm:num_requests_running")
        if running["vllm:num_requests_running"] == 0:
            return time.monotonic() - t0
        if time.monotonic() - t0 > timeout_s:
            raise AcceptanceError(f"{model}: engine still running a request after {timeout_s} s")
        time.sleep(0.2)


# Item a part 1b: the slow reader's stream, and how long the cut may take to show. The
# cut comes only once every buffer between the gateway and the stalled client is full,
# so the stream must outgrow all of them together. On the compose path (client ->
# 127.0.0.1 -> docker-proxy -> the gateway container), each at its Linux maximum:
#   client socket receive, SO_RCVBUF 4096 set before connect (doubled, no autotuning)  8 KiB
#   docker-proxy's socket to the client, send (tcp_wmem max)                            4 MiB
#   docker-proxy's copy (Go io.Copy: splice through a pipe of at most 1 MiB)            1 MiB
#   docker-proxy's socket to the gateway, receive (tcp_rmem max)                        6 MiB
#   the gateway's socket, send (tcp_wmem max)                                           4 MiB
#   uvicorn's transport (asyncio's 64 KiB high-water mark)                             64 KiB
#   the gateway's backlog, LOOM_STREAM_BACKLOG_BYTES                                  256 KiB
# at most about 15.3 MiB (16.1 MB) in all. Measured with this client against a uvicorn
# server in a container (2026-12-01): its sends block after 2.5 MiB on the container's
# loopback and after 5.1 to 7.6 MiB through Docker Desktop's port forwarding. The stream:
# 8 choices x 8000 tokens of top-20 logprob chunks (1.8 kB per token, measured on the
# mock), about 115 MB, 7 times that sum. The choices share the engine's steps (the mock's
# default: 6 ms + 0.15 ms per sequence), so the stream runs at about 2 MB/s: 16.1 MB in
# about 8 s, the whole stream in about a minute. Within the gateway's caps (n x prompts
# at most 16, max_tokens at most 16384).
SLOW_READER_CHOICES = 8
SLOW_READER_TOKENS = 8000
SLOW_READER_CUT_S = 90.0
# The unbilled residual's time budget: the gateway-to-pod round trip plus the engine's
# abort (contracts §9 "Stream reading"; M4's C5 uses the same).
RESIDUAL_BUDGET_S = 0.5


def mean_interval(times: list[float]) -> float:
    """Mean time between consecutive entries (the client's time per token); 0 if fewer
    than two."""
    if len(times) < 2:
        return 0.0
    return (times[-1] - times[0]) / (len(times) - 1)


CUT_LOG_MSG = "stream cut: client too slow"  # the gateway's warning at each cut


def cut_log_fields(logs: str, request_id: str) -> dict[str, Any] | None:
    """The fields of the gateway's `stream cut: client too slow` line for this request
    (contracts §9 "Stream reading", Metrics: `received_bytes`, `backlog_bytes`,
    `completion_tokens_received`), from its JSON log lines; None if there is none."""
    for line in logs.splitlines():
        if CUT_LOG_MSG not in line or request_id not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(obj, dict)
            and obj.get("msg") == CUT_LOG_MSG
            and obj.get("request_id") == request_id
        ):
            return obj
    return None


def gateway_cut_log(stack: Stack, request_id: str, timeout_s: float = 10) -> dict[str, Any]:
    """`cut_log_fields` from the gateway container's log, polled until the line shows."""
    gw = container(stack, "gateway")
    t0 = time.monotonic()
    while True:
        r = subprocess.run(
            ["docker", "logs", gw], capture_output=True, text=True, errors="replace", timeout=60
        )
        fields = cut_log_fields(r.stdout + r.stderr, request_id)
        if fields is not None:
            return fields
        check(
            time.monotonic() - t0 < timeout_s,
            f"no `{CUT_LOG_MSG}` line for {request_id} in the gateway's log",
        )
        time.sleep(0.5)


def residual_bound(tpot: float, n: int = 1) -> int:
    """The most tokens the engine may generate after the gateway's last read and still
    pass: n x ceil(RESIDUAL_BUDGET_S / tpot) + 1 (tpot floored at 1 ms: chunks that
    arrived together say nothing about the engine's pace)."""
    return n * math.ceil(RESIDUAL_BUDGET_S / max(tpot, 0.001)) + 1


def engine_prompt_tokens(billed_prompt_tokens: int, n: int = 1) -> int:
    """The engine's `vllm:prompt_tokens_total` delta for one request of `n` choices
    billed `billed_prompt_tokens`. The engine counts the prompt once per sequence (the
    mock adds it at each sequence's first token, bench/src/loom_bench/mock/sim.py:367, as
    vLLM v1 does for the child requests it fans `n` out into); billing counts it once
    (contracts §9: "the prompt counts once"). Generation needs no such rule: the engine
    counts each sequence's tokens and the billed completion tokens sum the choices."""
    return n * billed_prompt_tokens


# ---------------------------------------------------------------------------- API helpers


def openai_client(stack: Stack, key: str) -> Any:
    from openai import OpenAI

    return OpenAI(base_url=stack.gateway, api_key=key, max_retries=0, timeout=60)


def canary() -> str:
    return f"m1canary{secrets.token_hex(8)}"


@dataclass
class Call:
    request_id: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_micros: int
    text: str
    status: str = "ok"


def sdk_chat(client: Any, model: str, prompt: str, *, stream: bool, max_tokens: int = 24) -> Call:
    msgs = [{"role": "user", "content": prompt}]
    if not stream:
        raw = client.chat.completions.with_raw_response.create(
            model=model, messages=msgs, max_tokens=max_tokens
        )
        resp = raw.parse()
        u = resp.usage
        cost = int(raw.headers["x-loom-cost-micros"])
        check(cost == u.model_extra.get("cost_micros"), "cost header != usage.cost_micros")
        cached = (u.prompt_tokens_details.cached_tokens or 0) if u.prompt_tokens_details else 0
        return Call(
            raw.headers["x-loom-request-id"],
            model,
            u.prompt_tokens,
            u.completion_tokens,
            cached,
            cost,
            resp.choices[0].message.content or "",
        )
    raw = client.chat.completions.with_raw_response.create(
        model=model,
        messages=msgs,
        max_tokens=max_tokens,
        stream=True,
        stream_options={"include_usage": True},
    )
    text, usage = [], None
    for chunk in raw.parse():
        if chunk.choices and chunk.choices[0].delta.content:
            text.append(chunk.choices[0].delta.content)
        if chunk.usage is not None:
            usage = chunk.usage
    check(usage is not None, "stream ended without a usage chunk")
    assert usage is not None
    cached = (usage.prompt_tokens_details.cached_tokens or 0) if usage.prompt_tokens_details else 0
    return Call(
        raw.headers["x-loom-request-id"],
        model,
        usage.prompt_tokens,
        usage.completion_tokens,
        cached,
        int(usage.model_extra["cost_micros"]),
        "".join(text),
    )


def sdk_completion(client: Any, model: str, prompt: str) -> Call:
    raw = client.completions.with_raw_response.create(model=model, prompt=prompt)
    resp = raw.parse()
    u = resp.usage
    return Call(
        raw.headers["x-loom-request-id"],
        model,
        u.prompt_tokens,
        u.completion_tokens,
        0,
        int(raw.headers["x-loom-cost-micros"]),
        resp.choices[0].text,
    )


def sse_events(lines: Iterator[str]) -> Iterator[dict[str, Any] | str]:
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            yield "[DONE]"
            return
        yield json.loads(data)


def check_rows(calls: list[Call], rows: dict[str, dict[str, Any]], org: str) -> None:
    for c in calls:
        r = rows[c.request_id]
        got = (r["prompt_tokens"], r["completion_tokens"], r["cached_prompt_tokens"])
        want = (c.prompt_tokens, c.completion_tokens, c.cached_tokens)
        check(got == want, f"{c.request_id}: usage_events {got} != engine usage {want}")
        check(r["cost_micros"] == c.cost_micros, f"{c.request_id}: cost {r['cost_micros']}")
        check(r["org_id"] == org, f"{c.request_id}: billed to {r['org_id']}, not {org}")
        check(r["status"] == c.status, f"{c.request_id}: status {r['status']} != {c.status}")


def wait_posted(db: Db, ids: list[str], timeout_s: float = 140) -> float:
    """Wait for the per-minute batch to post these events to the ledger."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        n = db.one(
            "SELECT count(*) FROM usage_events WHERE id = ANY(%s::uuid[])"
            " AND (ledger_transaction_id IS NOT NULL OR cost_micros = 0)",
            ids,
        )
        if n == len(set(ids)):
            return time.monotonic() - t0
        time.sleep(1)
    raise AcceptanceError(f"usage not posted to the ledger within {timeout_s} s")


def usd_exact(micros: int) -> str:
    """The web app's formatUsdExact."""
    whole, frac = divmod(abs(micros), 1_000_000)
    f = f"{frac:06d}".rstrip("0")
    f = f.ljust(2, "0")
    return f"{'-' if micros < 0 else ''}${whole:,}.{f}"


def usd_cents(micros: int) -> str:
    units = (abs(micros) + 5_000) // 10_000
    return f"{'-' if micros < 0 and units else ''}${units // 100:,}.{units % 100:02d}"


# ---------------------------------------------------------------------------- the run


class Acceptance:
    def __init__(self, stack: Stack, report: Report) -> None:
        self.stack = stack
        self.report = report
        self.db = Db(stack.database_url)
        self.redis = redis.Redis.from_url(stack.redis_url)
        self.run_id = secrets.token_hex(3)
        self.browsers: dict[str, Browser] = {}
        self.admin: Browser | None = None

    def email(self, who: str) -> str:
        return f"{who}-{self.run_id}@m1.test"

    def close(self) -> None:
        for b in self.browsers.values():
            b.close()
        if self.admin:
            self.admin.close()
        self.db.conn.close()
        self.redis.close()

    def prompt(self, extra: str = "") -> str:
        c = canary()
        self.report.canaries.add(c)
        return f"Say something about {c}. {extra}".strip()

    def remember(self, call: Call) -> Call:
        # Completions as log canaries: long enough not to occur by chance.
        if len(call.text) >= 24:
            self.report.canaries.add(call.text[:48])
        return call

    # -- tenants

    def signup_and_approve(self, who: str) -> tuple[Browser, str]:
        email = self.email(who)
        b = sign_in(self.stack, email)
        self.browsers[who] = b
        org = self.db.org_of(email)
        r = b.get("/dashboard")
        check(
            r.status_code == 200 and "awaiting approval" in r.text,
            f"{who}: a new signup should see the pending page",
        )
        check(
            self.db.one("SELECT status FROM orgs WHERE id = %s", org) == "pending_approval",
            "new org is not pending_approval",
        )
        # A pending org cannot create keys.
        rk = b.get("/dashboard/keys")
        check("awaiting approval" in rk.text, "a pending org reached the keys page")
        self.approve(org)
        return b, org

    def admin_browser(self) -> Browser:
        if self.admin is None:
            self.admin = sign_in(self.stack, self.stack.admin_email)
            r = self.admin.get("/admin")
            check(
                r.status_code == 200 and "Approve signups" in r.text,
                f"{self.stack.admin_email} is not an admin: is it in LOOM_ADMIN_EMAILS?",
            )
        return self.admin

    def approve(self, org: str) -> None:
        a = self.admin_browser()
        r = a.submit(
            "/admin",
            lambda f: f.value("org_id") == org and ("op", "approve") in f.buttons,
            button=("op", "approve"),
        )
        check(r.status_code == 200, f"approve: {r.status_code}")
        check("credit added" in r.text, f"approve: {page_errors(r.text)}")

    # -- item 0: the flow

    def flow(self, res: ItemResult) -> None:
        # The manager starts models on demand: warm both before the first call.
        res.numbers["warm_up_s"] = {
            m: round(ensure_ready(self.stack, self.redis, m), 1) for m in MODELS
        }
        b, org = self.signup_and_approve("alice")
        self.alice, self.alice_org = b, org
        credit, usage, posted = self.db.balance(org)
        check((credit, usage, posted) == (5_000_000, 0, 5_000_000), f"after approval {credit}")
        page = visible(b.get("/dashboard").text)
        check(">$5.00<" in page, "dashboard does not show $5.00")
        promo = self.db.rows(
            "SELECT kind, idempotency_key FROM ledger_transactions WHERE org_id = %s", org
        )
        check(promo == [("promo", f"promo:signup:{org}")], f"ledger after approval: {promo}")
        res.numbers["signup_credit_micros"] = credit

        key = create_key(b, "acceptance")
        self.alice_key = key
        self.report.canaries.add(key)
        check("acceptance" in b.get("/dashboard/keys").text, "key not listed")

        client = openai_client(self.stack, key)
        models = [m.id for m in client.models.list().data]
        check(set(MODELS) <= set(models), f"/v1/models: {models}")
        before = {m: engine_counters(self.stack, m) for m in MODELS}
        calls: list[Call] = []
        for model in MODELS:
            calls.append(self.remember(sdk_chat(client, model, self.prompt(), stream=False)))
            calls.append(self.remember(sdk_chat(client, model, self.prompt(), stream=True)))
        calls.append(self.remember(sdk_completion(client, MODELS[0], self.prompt())))
        check(calls[-1].completion_tokens <= 16, "/v1/completions: more than the default 16 tokens")
        after = {m: engine_counters(self.stack, m) for m in MODELS}

        # The playground: the browser's session, the server's playground key.
        pg_call = self.playground(b, MODELS[0])
        calls.append(pg_call)
        rows = self.db.usage([c.request_id for c in calls])
        check_rows(calls, rows, org)
        pg_key = rows[pg_call.request_id]["api_key_id"]
        scopes = self.db.one("SELECT scopes FROM api_keys WHERE id = %s", pg_key)
        check(scopes == ["playground"], f"playground request used key with scopes {scopes}")

        # Engine counters: every token the engines report is in usage_events, and no more.
        for m in MODELS:
            dp = after[m][0] - before[m][0]
            dg = after[m][1] - before[m][1]
            mine = [c for c in calls[:-1] if c.model == m]
            sp = sum(c.prompt_tokens for c in mine)
            sg = sum(c.completion_tokens for c in mine)
            check((dp, dg) == (sp, sg), f"{m}: engine counted {(dp, dg)}, billed {(sp, sg)}")
            res.numbers[f"{m}_engine_vs_db_tokens"] = f"prompt {dp}={sp}, completion {dg}={sg}"

        total = sum(c.cost_micros for c in calls)
        credit, usage, _ = self.db.balance(org)
        check(usage == total, f"usage total {usage} != sum of request costs {total}")
        bill = visible(b.get("/dashboard/billing").text)
        check(
            usd_exact(total) + " used" in bill,
            f"billing page does not show {usd_exact(total)} used",
        )
        check(usd_cents(credit - usage) in bill, "billing page balance")
        # Redis agrees with Postgres.
        check(
            int(self.redis.get(org_key(org, "usage")) or -1) == usage,
            "Redis usage != Postgres usage",
        )
        # The usage CSV adds up to the same.
        csv_rows = list(csv.DictReader(io.StringIO(b.get("/api/usage.csv").text)))
        check(sum(int(r["requests"]) for r in csv_rows) == len(calls), "CSV request count")
        check(
            sum(int(r["completion_tokens"]) for r in csv_rows)
            == sum(c.completion_tokens for c in calls),
            "CSV completion tokens",
        )
        check({r["key_name"] for r in csv_rows} == {"acceptance", "Playground"}, "CSV key names")
        # The per-minute batch posts it to the ledger; the posted balance drops exactly.
        waited = wait_posted(self.db, [c.request_id for c in calls])
        _, _, posted = self.db.balance(org)
        check(posted == 5_000_000 - total, f"ledger balance {posted} != {5_000_000 - total}")
        res.numbers.update(
            requests=len(calls),
            cost_micros=total,
            balance_after_micros=posted,
            ledger_posted_after_s=round(waited, 1),
            web_shows=f"{usd_exact(total)} used, balance {usd_cents(credit - usage)}",
        )
        self.flow_calls = calls

    def playground(self, b: Browser, model: str) -> Call:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": self.prompt()}],
            "temperature": 0.7,
            "top_p": 1,
            "max_tokens": 24,
        }
        evil = b.http.post(
            "/api/playground/chat", json=body, headers={"Origin": "http://evil.example"}
        )
        check(evil.status_code == 403, f"cross-site playground post: {evil.status_code}")
        usage, text = None, []
        with b.http.stream(
            "POST", "/api/playground/chat", json=body, headers={"Origin": b.web}
        ) as r:
            check(r.status_code == 200, f"playground: {r.status_code}")
            rid = r.headers["x-loom-request-id"]
            for ev in sse_events(r.iter_lines()):
                if isinstance(ev, dict):
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        text.append(ch.get("delta", {}).get("content") or "")
        check(usage is not None, "playground stream had no usage chunk")
        assert usage is not None
        return self.remember(
            Call(
                rid,
                model,
                usage["prompt_tokens"],
                usage["completion_tokens"],
                0,
                usage["cost_micros"],
                "".join(text),
            )
        )

    # -- item a: aborted streams

    def item_a(self, res: ItemResult) -> None:
        key, org = self.alice_key, self.alice_org
        body = {
            "model": MODELS[0],
            "messages": [{"role": "user", "content": self.prompt()}],
            "max_tokens": 400,
            # Both cases cut the stream after 10 content chunks; the mock's reply length
            # depends on the (random) prompt and can be shorter than that.
            "min_tokens": 100,
            "stream": True,
            "stream_options": {"include_usage": True, "continuous_usage_stats": True},
        }
        hdr = {"Authorization": f"Bearer {key}"}
        # 1a. Client abort: read 10 content chunks, then hang up. Billed what the gateway
        # received from the engine (contracts §9 "Stream reading"), at least what the
        # client saw; unbilled at most what the engine made after the gateway's last
        # read (`residual_bound`).
        p0, g0 = engine_counters(self.stack, MODELS[0])
        seen = 0
        last_seen: dict[str, Any] | None = None
        times: list[float] = []
        with (
            httpx.Client(timeout=60, trust_env=False) as http,
            http.stream(
                "POST", f"{self.stack.gateway}/chat/completions", json=body, headers=hdr
            ) as r,
        ):
            check(r.status_code == 200, f"abort stream: {r.status_code}")
            rid = r.headers["x-loom-request-id"]
            for ev in sse_events(r.iter_lines()):
                if isinstance(ev, dict) and ev.get("choices"):
                    last_seen = ev.get("usage")
                    if ev["choices"][0].get("delta", {}).get("content"):
                        seen += 1
                        times.append(time.monotonic())
                if seen >= 10:
                    break
        row = self.db.usage([rid])[rid]
        wait_engine_idle(self.stack, MODELS[0])
        p1, g1 = engine_counters(self.stack, MODELS[0])
        check(row["status"] == "aborted", f"client abort: status {row['status']}")
        check(last_seen is not None, "no per-chunk usage")
        assert last_seen is not None
        check(
            engine_prompt_tokens(row["prompt_tokens"]) == p1 - p0,
            f"client abort: prompt {row['prompt_tokens']} != engine {p1 - p0}",
        )
        check(
            last_seen["completion_tokens"] <= row["completion_tokens"] <= g1 - g0,
            f"client abort: billed {row['completion_tokens']} outside "
            f"[client saw {last_seen['completion_tokens']}, engine generated {g1 - g0}]",
        )
        tpot = mean_interval(times)
        bound = residual_bound(tpot)
        residual = g1 - g0 - row["completion_tokens"]
        check(
            residual <= bound,
            f"client abort: the engine generated {residual} token(s) not billed, over the "
            f"bound {bound} (0.5 s at the client's {tpot * 1000:.1f} ms per token)",
        )
        res.numbers["client_abort"] = {
            "client_received_completion_tokens": last_seen["completion_tokens"],
            "billed_completion_tokens": row["completion_tokens"],
            "engine_generated_completion_tokens": g1 - g0,
            "unbilled_residual_tokens": residual,
            "residual_bound_tokens": bound,
            "client_tpot_ms": round(tpot * 1000, 2),
            "billed_prompt_tokens": row["prompt_tokens"],
            "engine_prompt_tokens": p1 - p0,
            "cost_micros": row["cost_micros"],
        }
        res.notes.append(
            f"client abort: billed {row['completion_tokens']} completion tokens, the client "
            f"saw {last_seen['completion_tokens']}, the engine generated {g1 - g0}; "
            f"{residual} unbilled (made after the gateway's last read; bound {bound})"
        )

        # 1b. Slow reader: read 10 content chunks, then stop reading but stay connected.
        # A stream far larger than every buffer on the way (SLOW_READER_CHOICES choices of
        # top-20 logprob chunks) and a tiny receive buffer: the gateway's backlog for it
        # passes LOOM_STREAM_BACKLOG_BYTES and it cuts the stream (`client_too_slow`)
        # while the client is still there.
        self.slow_reader(res, hdr)

        # 2. Pod killed mid-stream (its engine, as a GPU process dying): the client reads
        # to the end and sees upstream_lost.
        model = MODELS[1]
        rep = ready_replica(self.redis, model)
        check(rep is not None, f"{model} has no ready replica")
        assert rep is not None
        pod = str(rep["id"])
        body2 = {**body, "model": model, "messages": [{"role": "user", "content": self.prompt()}]}
        events: list[dict[str, Any] | str] = []
        killed_at: float | None = None
        with (
            httpx.Client(timeout=60, trust_env=False) as http,
            http.stream(
                "POST", f"{self.stack.gateway}/chat/completions", json=body2, headers=hdr
            ) as r,
        ):
            check(r.status_code == 200, f"kill stream: {r.status_code}")
            rid2 = r.headers["x-loom-request-id"]
            content = 0
            for ev in sse_events(r.iter_lines()):
                events.append(ev)
                if isinstance(ev, dict) and ev.get("choices"):
                    if ev["choices"][0].get("delta", {}).get("content"):
                        content += 1
                    if content == 10 and killed_at is None:
                        killed_at = time.monotonic()
                        pod_tool(self.stack, "kill", pod)
        check(events and events[-1] == "[DONE]", "kill: stream did not end with [DONE]")
        errs = [e for e in events if isinstance(e, dict) and "error" in e]
        check(
            errs and errs[-1]["error"]["code"] == "upstream_lost",
            f"kill: no upstream_lost error chunk: {errs}",
        )
        usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
        last = usages[-1]
        row2 = self.db.usage([rid2])[rid2]
        check(row2["status"] == "aborted", f"pod kill: status {row2['status']}")
        got = (row2["prompt_tokens"], row2["completion_tokens"])
        want = (last["prompt_tokens"], last["completion_tokens"])
        check(got == want, f"pod kill: billed {got} != last engine usage the client saw {want}")
        # The manager fails the pod on its health checks and starts a replacement.
        back = wait_replaced(self.stack, self.redis, model, pod)
        # The kill is deliberate: clear it from the crash-loop count, so repeated runs on
        # one stack within the hour never trip `crash_loop`.
        poolmgr_applied(self.stack, self.redis, "reset", model)
        call = sdk_chat(openai_client(self.stack, key), model, self.prompt(), stream=False)
        self.remember(call)
        res.numbers["pod_kill"] = {
            "engine_completion_tokens_last_chunk": last["completion_tokens"],
            "billed_completion_tokens": row2["completion_tokens"],
            "billed_prompt_tokens": row2["prompt_tokens"],
            "client_saw_error": errs[-1]["error"]["code"],
            "killed_pod": pod,
            "replaced_after_s": round(back, 1),
        }
        rows = self.db.usage([call.request_id])
        check_rows([call], rows, org)

    def slow_reader(self, res: ItemResult, hdr: dict[str, str]) -> None:
        """Item a part 1b: a client that stops reading is cut, billed what the gateway
        received, and the engine stops (contracts §9 "Stream reading")."""
        model = MODELS[0]
        n = SLOW_READER_CHOICES
        body = {
            "model": model,
            "messages": [{"role": "user", "content": self.prompt()}],
            "n": n,
            "max_tokens": SLOW_READER_TOKENS,
            "min_tokens": SLOW_READER_TOKENS,
            "logprobs": True,
            "top_logprobs": 20,
            "stream": True,
            "stream_options": {"include_usage": True, "continuous_usage_stats": True},
        }
        aborts = "loom_gateway_stream_aborts_total"
        cut = {"model": model, "reason": "client_too_slow"}
        gone = {"model": model, "reason": "client_gone"}
        unforwarded = {"model": model}
        c0 = self.sample(aborts, cut)
        h0 = self.sample(aborts, gone)
        u0 = self.sample("loom_gateway_unforwarded_completion_tokens_total", unforwarded)
        p0, g0 = engine_counters(self.stack, model)
        seen = 0  # choice 0's content chunks
        times: list[float] = []  # when each of them came: the engine's time per token
        # Per choice, its running completion tokens in the last chunk the client read
        # (continuous usage: each chunk carries its own choice's count, as vLLM's).
        saw: dict[int, int] = {}
        event_bytes: list[int] = []  # the size of each data event the client read

        def lines(it: Iterator[str]) -> Iterator[str]:
            for line in it:
                if line.startswith("data:") and line != "data: [DONE]":
                    event_bytes.append(len(line.encode()) + 2)  # the event's "\n\n"
                yield line

        transport = httpx.HTTPTransport(
            socket_options=[(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)]
        )
        with (
            httpx.Client(timeout=60, trust_env=False, transport=transport) as http,
            http.stream(
                "POST", f"{self.stack.gateway}/chat/completions", json=body, headers=hdr
            ) as r,
        ):
            check(r.status_code == 200, f"slow reader: {r.status_code}")
            rid = r.headers["x-loom-request-id"]
            # Held in a name, not iterated as a temporary: `break` drops a temporary
            # generator, closing it closes the generators under it down to httpcore's,
            # and httpcore then closes the connection: a client that hung up
            # (`client_gone`, as in part 1a), not one that stopped reading.
            events = sse_events(lines(r.iter_lines()))
            for ev in events:
                if isinstance(ev, dict) and ev.get("choices"):
                    choice = ev["choices"][0]
                    index = int(choice.get("index", 0))
                    if ev.get("usage"):
                        saw[index] = int(ev["usage"]["completion_tokens"])
                    if index == 0 and choice.get("delta", {}).get("content"):
                        seen += 1
                        times.append(time.monotonic())
                if seen >= 10:
                    break
            # Stop reading and stay connected: only the cut can write the row now.
            t_stop = time.monotonic()
            try:
                rows = self.db.usage([rid], timeout_s=SLOW_READER_CUT_S)
            except AcceptanceError:
                rows = {}  # no row yet: reported below
            cut_after = time.monotonic() - t_stop
            check(
                rid in rows,
                f"slow reader: no usage row within {SLOW_READER_CUT_S} s while the client "
                "held the stream open and read nothing: the gateway never cut it",
            )
            row = rows[rid]
            check(
                row["status"] != "ok",
                "slow reader: the stream completed while the client read nothing: all of "
                "it fit in the buffers between the gateway and the client; raise "
                "SLOW_READER_CHOICES or SLOW_READER_TOKENS",
            )
            deadline = time.monotonic() + 5
            while self.sample(aborts, cut) == c0 and time.monotonic() < deadline:
                time.sleep(0.2)
            cuts = self.sample(aborts, cut) - c0
            hung_up = self.sample(aborts, gone) - h0
            check(
                cuts == 1,
                f"slow reader: {cuts:g} client_too_slow cut(s), expected 1 (client_gone "
                f"went up by {hung_up:g}; status {row['status']})",
            )
            del events  # the response closes with the `with`
        wait_engine_idle(self.stack, model)
        p1, g1 = engine_counters(self.stack, model)
        check(bool(saw), "slow reader: no per-chunk usage")
        client_saw = sum(saw.values())
        check(row["status"] == "aborted", f"slow reader: status {row['status']}")
        # Per sequence: the engine counted the prompt once per choice, billing once.
        check(
            engine_prompt_tokens(row["prompt_tokens"], n) == p1 - p0,
            f"slow reader: prompt {row['prompt_tokens']} x {n} choices != engine {p1 - p0}",
        )
        check(
            row["completion_tokens"] >= client_saw,
            f"slow reader: billed {row['completion_tokens']} < client saw {client_saw}",
        )
        tpot = mean_interval(times)
        bound = residual_bound(tpot, n)
        residual = g1 - g0 - row["completion_tokens"]
        check(
            residual <= bound,
            f"slow reader: the engine generated {residual} token(s) not billed, over the "
            f"bound {bound} ({n} choices, 0.5 s at {tpot * 1000:.1f} ms per token)",
        )
        unsent = self.sample("loom_gateway_unforwarded_completion_tokens_total", unforwarded) - u0
        check(unsent >= 1, f"slow reader: unforwarded completion tokens went up by {unsent}")
        # How far into the stream the cut fell: the bytes the gateway had read when it
        # cut (its log line), against the whole stream as the client's chunks size it.
        # The margin is what keeps 1b meaningful: the stream must outgrow every buffer
        # between the gateway and the client, or the cut never comes.
        cut_line = gateway_cut_log(self.stack, rid)
        received_bytes = int(cut_line["received_bytes"])
        per_token = sum(event_bytes) / client_saw if client_saw else 0.0
        stream_bytes = round(per_token * n * SLOW_READER_TOKENS)
        fraction = received_bytes / stream_bytes if stream_bytes else None
        if fraction is not None and fraction > 0.5:
            res.notes.append(
                f"slow reader: the cut came {fraction:.0%} into the stream: the buffers "
                "between the gateway and the client hold most of it; raise "
                "SLOW_READER_CHOICES or SLOW_READER_TOKENS before it stops being cut"
            )
        res.numbers["slow_reader"] = {
            "choices": n,
            "gateway_received_bytes_at_cut": received_bytes,
            "gateway_backlog_bytes_at_cut": int(cut_line["backlog_bytes"]),
            "gateway_completion_tokens_at_cut": int(cut_line["completion_tokens_received"]),
            "client_bytes_per_token": round(per_token),
            "stream_bytes_estimate": stream_bytes,
            "cut_at_fraction_of_stream": round(fraction, 3) if fraction is not None else None,
            "billed_bytes_estimate": round(per_token * row["completion_tokens"]),
            "client_received_completion_tokens": client_saw,
            "billed_completion_tokens": row["completion_tokens"],
            "engine_generated_completion_tokens": g1 - g0,
            "unbilled_residual_tokens": residual,
            "residual_bound_tokens": bound,
            "unforwarded_completion_tokens": int(unsent),
            "client_tpot_ms": round(tpot * 1000, 2),
            "cut_after_s": round(cut_after, 2),
            "billed_prompt_tokens": row["prompt_tokens"],
            "engine_prompt_tokens": p1 - p0,
            "cost_micros": row["cost_micros"],
        }

    # -- item b: revocation

    def item_b(self, res: ItemResult) -> None:
        b = self.alice
        key = create_key(b, "to-revoke")
        self.report.canaries.add(key)
        kid = self.db.key_id(key)
        url = f"{self.stack.gateway}/chat/completions"
        hdr = {"Authorization": f"Bearer {key}"}
        with httpx.Client(timeout=10, trust_env=False) as http:
            # `{}` passes auth and fails validation (400): free, and fast.
            for _ in range(5):
                r = http.post(url, json={}, headers=hdr)
                check(r.status_code == 400, f"warm-up with a live key: {r.status_code}")
            ok = http.post(
                url, json={"model": MODELS[0], "messages": [], "max_tokens": 1}, headers=hdr
            )
            check(ok.status_code in (200, 400), f"live key: {ok.status_code}")
            t_click = time.monotonic()
            rr = b.submit("/dashboard/keys", lambda f: f.value("key_id") == kid)
            t_done = time.monotonic()
            check(rr.status_code == 200 and not page_errors(rr.text), "revoke failed")
            first_401 = None
            statuses: Counter[int] = Counter()
            while time.monotonic() - t_done < 6:
                s = http.post(url, json={}, headers=hdr).status_code
                statuses[s] += 1
                if s == 401 and first_401 is None:
                    first_401 = time.monotonic()
                if first_401 is not None and s != 401:
                    raise AcceptanceError("revoked key accepted again after a 401")
                if first_401 is not None and time.monotonic() - first_401 > 1:
                    break
                time.sleep(0.01)
        check(first_401 is not None, "revoked key still accepted after 6 s")
        assert first_401 is not None
        since_commit = first_401 - t_done
        since_click = first_401 - t_click
        check(since_click < 5, f"revocation took {since_click:.3f} s")
        res.numbers["revoked_key_refused_after_s"] = {
            "from_revoke_response": round(max(since_commit, 0.0), 3),
            "from_revoke_click": round(since_click, 3),
            "revoke_request_s": round(t_done - t_click, 3),
        }
        res.numbers["polls"] = dict(statuses)

        # Suspension: the whole org's keys stop within 5 s too (then reactivate).
        b2, org2 = self.signup_and_approve("sus")
        key2 = create_key(b2, "k")
        self.report.canaries.add(key2)
        hdr2 = {"Authorization": f"Bearer {key2}"}
        a = self.admin_browser()
        with httpx.Client(timeout=10, trust_env=False) as http:
            check(http.post(url, json={}, headers=hdr2).status_code == 400, "live key")
            t0 = time.monotonic()
            r = a.submit(
                f"/admin/orgs/{org2}",
                lambda f: f.value("org_id") == org2 and ("op", "suspend") in f.buttons,
                {"reason": "M1 acceptance"},
                button=("op", "suspend"),
            )
            check("Suspended" in r.text, f"suspend: {page_errors(r.text)}")
            t1 = None
            while time.monotonic() - t0 < 6:
                resp = http.post(url, json={}, headers=hdr2)
                if resp.status_code == 403:
                    check(resp.json()["error"]["code"] == "org_suspended", "suspended code")
                    t1 = time.monotonic()
                    break
                time.sleep(0.01)
        check(t1 is not None and t1 - t0 < 5, "suspended org's key not refused within 5 s")
        assert t1 is not None
        res.numbers["suspended_org_refused_after_s"] = round(t1 - t0, 3)

    # -- item c: overshoot

    def item_c(self, res: ItemResult) -> None:
        b, org = self.signup_and_approve("broke")
        key = create_key(b, "load")
        self.report.canaries.add(key)
        # Leave $0.002 of the $5: an admin correction through the admin page.
        a = self.admin_browser()
        r = a.submit(
            f"/admin/orgs/{org}",
            lambda f: f.has("amount", "memo"),
            {"amount": "-4.998", "memo": "M1 acceptance: small balance"},
        )
        check("Removed $5.00" in r.text or "Removed" in r.text, f"adjust: {page_errors(r.text)}")
        credit, usage, _ = self.db.balance(org)
        check(credit - usage == 2_000, f"balance {credit - usage}, wanted 2000 micros")
        # Raise the org's and key's limits so money is the only thing that stops requests.
        self.db.raise_limits(org)
        time.sleep(0.5)

        prompt = self.prompt()
        url = f"{self.stack.gateway}/chat/completions"
        hdr = {"Authorization": f"Bearer {key}"}
        statuses: Counter[str] = Counter()
        ids: list[str] = []
        max_costs: list[int] = []
        min_available = [credit - usage]
        stop = asyncio.Event()

        async def worker(http: httpx.AsyncClient, i: int) -> None:
            n = 0
            while not stop.is_set() and n < 40:
                n += 1
                model = MODELS[(i + n) % 2]
                stream = (i + n) % 3 == 0
                body: dict[str, Any] = {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 48,
                    "stream": stream,
                }
                if stream:
                    body["stream_options"] = {"include_usage": True}
                async with http.stream("POST", url, json=body, headers=hdr) as resp:
                    statuses[str(resp.status_code)] += 1
                    if resp.status_code == 200:
                        ids.append(resp.headers["x-loom-request-id"])
                        max_costs.append(int(resp.headers["x-loom-max-cost-micros"]))
                        # A third of the streams hang up early (aborted, billed partially).
                        if stream and n % 2 == 0:
                            async for _ in resp.aiter_lines():
                                break
                            continue
                    await resp.aread()

        async def sampler() -> None:
            names = [org_key(org, n) for n in ("credit", "usage", "rsum")]
            while not stop.is_set():
                c, u, rs = self.redis.mget(names)
                if c is not None and u is not None:
                    min_available.append(int(c) - int(u) - int(rs or 0))
                await asyncio.sleep(0.005)

        async def run() -> float:
            limits = httpx.Limits(max_connections=96, max_keepalive_connections=96)
            async with httpx.AsyncClient(timeout=60, limits=limits, trust_env=False) as http:
                t0 = time.monotonic()
                s = asyncio.create_task(sampler())
                await asyncio.gather(*(worker(http, i) for i in range(64)))
                stop.set()
                await s
                return time.monotonic() - t0

        elapsed = asyncio.run(run())
        rows = self.db.usage(ids, timeout_s=60)
        spent = sum(r["cost_micros"] for r in rows.values())
        credit, usage, _ = self.db.balance(org)
        overshoot = max(0, usage - credit)
        check(usage == spent, "usage_total != the sum of the admitted requests' costs")
        check(statuses.get("402", 0) > 0, "the balance never ran out: test too small")
        check(overshoot == 0, f"overshoot {overshoot} micros")
        check(min(min_available) >= 0, f"Redis available went to {min(min_available)}")
        waited = wait_posted(self.db, ids)
        _, _, posted = self.db.balance(org)
        check(posted >= 0, f"posted ledger balance {posted} < 0")
        res.numbers.update(
            start_balance_micros=2_000,
            concurrency=64,
            attempts=sum(statuses.values()),
            http_status=dict(statuses),
            admitted=len(ids),
            aborted=sum(1 for r in rows.values() if r["status"] == "aborted"),
            spent_micros=spent,
            final_balance_micros=credit - usage,
            posted_ledger_balance_micros=posted,
            min_redis_available_micros=min(min_available),
            worst_case_overshoot_micros=overshoot,
            documented_bound_micros=0,
            reservation_micros_range=[min(max_costs), max(max_costs)],
            seconds=round(elapsed, 1),
            ledger_posted_after_s=round(waited, 1),
        )

    # -- item d: overhead

    def item_d(self, res: ItemResult) -> None:
        key = self.load_keys()[0]
        probe = (Path(__file__).parent / "overhead_probe.py").read_text()
        rep = ready_replica(self.redis, MODELS[0])
        check(rep is not None, f"{MODELS[0]} has no ready replica")
        assert rep is not None
        # From the manager's container, on the compose network like the gateway: the
        # pod's proxy at its pool URL, with the gateway's client certificate. The pod
        # token goes into a 0600 file in the container over stdin, never on a command
        # line (`docker exec -e` would show it in the exec's inspect and process list).
        cid = container(self.stack, POOLMGR)
        token_file = f"/tmp/loom-probe-token-{secrets.token_hex(4)}"
        docker(
            "exec",
            "-i",
            cid,
            "sh",
            "-c",
            f'umask 077 && cat > "{token_file}"',
            input_text=str(rep["token"]),
        )
        try:
            out = docker(
                "exec",
                "-i",
                cid,
                "python",
                "-",
                "--api-key",
                key,
                "--pairs",
                "400",
                "--pod-url",
                str(rep["url"]),
                "--server-name",
                str(rep["server_name"]),
                "--token-file",
                token_file,
                input_text=probe,
            )
        finally:
            docker("exec", cid, "rm", "-f", token_file)
        result = json.loads(out.strip().splitlines()[-1])
        # The gateway's own view: time from receipt to dispatch and the settle call.
        metrics = httpx.get(self.stack.gateway_metrics, timeout=10).text

        def mean(phase: str) -> float | None:
            s = re.search(rf'loom_gateway_overhead_seconds_sum\{{phase="{phase}"\}} (\S+)', metrics)
            n = re.search(
                rf'loom_gateway_overhead_seconds_count\{{phase="{phase}"\}} (\S+)', metrics
            )
            if not s or not n or float(n.group(1)) == 0:
                return None
            return round(float(s.group(1)) / float(n.group(1)) * 1000, 3)

        result = {k: round(v, 3) if isinstance(v, float) else v for k, v in result.items()}
        result["in_gateway_pre_dispatch_mean_ms"] = mean("pre_dispatch")
        result["in_gateway_settle_mean_ms"] = mean("settle")
        res.numbers.update(result)
        check(result["overhead_p50_ms"] < 10, f"p50 overhead {result['overhead_p50_ms']} ms")

    # -- item e: load test

    def load_keys(self) -> list[str]:
        if getattr(self, "_load_keys", None) is None:
            b, org = self.signup_and_approve("load")
            keys = [create_key(b, f"load-{i}") for i in range(4)]
            self.report.canaries.update(keys)
            self.db.raise_limits(org)
            self._load_keys, self.load_org = keys, org
        return self._load_keys

    def item_e(self, res: ItemResult) -> None:
        from loom_devstack.loadtest import LoadTestConfig, render, run_load
        from loom_devstack.loadtest import report as lt_report

        keys = self.load_keys()
        for model, conc, n in ((MODELS[0], 32, 400), (MODELS[1], 16, 200)):
            cfg = LoadTestConfig(
                base_url=self.stack.gateway,
                api_keys=tuple(keys),
                model=model,
                concurrency=conc,
                requests=n,
                warmup=8,
            )
            rep = lt_report(asyncio.run(run_load(cfg)))
            say(render(rep, cfg))
            s = rep.summary
            res.numbers[model] = {
                "concurrency": conc,
                "requests": s.n_total,
                "http_status": rep.http_status,
                "error_rate": s.error_rate,
                "ttft_ms_p50": round(s.ttft_ms.p50 or 0, 1),
                "ttft_ms_p95": round(s.ttft_ms.p95 or 0, 1),
                "tpot_ms_p50": round(s.tpot_ms.p50 or 0, 2),
                "per_request_output_tok_s_p50": round(s.per_request_output_tok_s.p50 or 0, 1),
                "aggregate_output_tok_s": round(s.throughput.output_tok_s, 1),
                "request_rate_per_s": round(s.throughput.request_rate, 2),
            }
            check(s.error_rate == 0, f"{model}: load test error rate {s.error_rate}")
            check(rep.http_status == {"200": n}, f"{model}: statuses {rep.http_status}")

    # -- item f: cold model

    def item_f(self, res: ItemResult) -> None:
        client_key = self.alice_key
        model = MODELS[0]
        hdr = {"Authorization": f"Bearer {client_key}"}
        url = f"{self.stack.gateway}/chat/completions"
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4}
        stopped_in = stop_model(self.stack, self.redis, self.db, model)
        try:
            t0 = time.monotonic()
            with httpx.Client(timeout=30, trust_env=False) as http:
                r = http.post(url, json=body, headers=hdr)
                check(r.status_code == 503, f"cold: {r.status_code}")
                err = r.json()["error"]
                check(err["code"] == "model_unavailable", f"cold: code {err['code']}")
                check("temporarily unavailable" in err["message"], f"message {err['message']!r}")
                retry_after = int(r.headers["retry-after"])
                rid = r.headers["x-loom-request-id"]
                states = []
                seen = None
                while time.monotonic() - t0 < 90:
                    r2 = http.post(url, json=body, headers=hdr)
                    if r2.status_code == 200:
                        break
                    if r2.status_code == 429:
                        # Each 503 spends an rpm token (contracts §8): polling is limited.
                        time.sleep(int(r2.headers.get("retry-after", "1")))
                        continue
                    check(r2.status_code == 503, f"warming: {r2.status_code}")
                    ra = int(r2.headers["retry-after"])
                    if seen != ra:
                        states.append(ra)
                        seen = ra
                    time.sleep(1)
                check(r2.status_code == 200, "model never became ready")
                ready_after = time.monotonic() - t0
            check(
                self.db.one("SELECT count(*) FROM usage_events WHERE id = %s", rid) == 0,
                "a 503 model_unavailable must not emit a usage event",
            )
        finally:
            ensure_ready(self.stack, self.redis, model)
        res.numbers.update(
            stopped_after_s=round(stopped_in, 1),
            first_status=503,
            message=err["message"],
            retry_after_s=retry_after,
            retry_after_while_warming=states[:8],
            ready_after_s=round(ready_after, 1),
        )

    # -- item g: Stripe stub

    def item_g(self, res: ItemResult) -> None:
        b, org = self.alice, self.alice_org
        credit0, _, _ = self.db.balance(org)
        r = b.submit(
            "/dashboard/billing",
            lambda f: f.has("amount") and not f.has("threshold"),
            {"amount": "10"},
        )
        check(r.status_code in (303, 302), f"add credit: {r.status_code} {page_errors(r.text)}")
        pay = r.headers["location"]
        check("/checkout/cs_" in pay, f"checkout redirect {pay!r}")
        sid = pay.rsplit("/", 1)[1]
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as stub:
            page = stub.get(pay)
            check(page.status_code == 200 and "Pay" in page.text, "stub pay page")
            done = stub.post(f"{pay}/complete")
            check(done.is_redirect, f"pay: {done.status_code}")
            check("checkout=success" in done.headers["location"], "pay did not return to the app")

            def purchases() -> list[tuple[Any, ...]]:
                return self.db.rows(
                    "SELECT id, idempotency_key, external_ref FROM ledger_transactions"
                    " WHERE org_id = %s AND kind = 'purchase'",
                    org,
                )

            deadline = time.monotonic() + 15
            while not purchases() and time.monotonic() < deadline:
                time.sleep(0.2)
            first = purchases()
            check(len(first) == 1, f"purchases after paying: {first}")
            # Pay again: the stub re-sends the same event id (a replay).
            stub.post(f"{pay}/complete")
            time.sleep(2)
        after = purchases()
        credit1, _, _ = self.db.balance(org)
        check(after == first, f"a replayed webhook credited again: {after}")
        check(credit1 - credit0 == 10_000_000, f"credit rose by {credit1 - credit0}")
        events = self.db.one(
            "SELECT count(*) FROM stripe_events WHERE payload::text LIKE %s", f"%{sid}%"
        )
        bill = visible(b.get("/dashboard/billing?checkout=success").text)
        check("$10.00" in bill, "billing page does not list the $10 purchase")
        res.numbers.update(
            amount_micros=credit1 - credit0,
            purchase_transactions=len(after),
            idempotency_key=after[0][1],
            stripe_events_stored=events,
        )

    # -- item h: cross-tenant

    def item_h(self, res: ItemResult) -> None:
        a_org, a_key = self.alice_org, self.alice_key
        bob, b_org = self.signup_and_approve("bob")
        b_key = create_key(bob, "bobs")
        self.report.canaries.add(b_key)
        a_kid = self.db.key_id(a_key)
        checks = res.numbers  # filled as the checks pass

        # Web: Bob cannot revoke Alice's key by posting her key id with his session.
        page = bob.get("/dashboard/keys")
        forms = [f for f in parse_forms(page.text) if f.has("key_id")]
        check(forms, "Bob has no revoke form to borrow")
        form = forms[0]
        data = [(n, a_kid if n == "key_id" else v) for n, v, _ in form.fields]
        r = bob.http.post(
            "/dashboard/keys",
            files=[(k, (None, v)) for k, v in data],  # type: ignore[arg-type]
            headers={"Origin": bob.web},
        )
        errs = page_errors(r.text)
        check(errs, "revoking another org's key showed no error")
        check(
            self.db.one("SELECT revoked_at FROM api_keys WHERE id = %s", a_kid) is None,
            "Bob revoked Alice's key",
        )
        checks["revoke other org's key"] = f"refused: {errs[0]!r}"
        # Admin pages are a plain 404 for non-admins.
        for path in ("/admin", f"/admin/orgs/{a_org}"):
            s = bob.get(path).status_code
            check(s == 404, f"Bob GET {path}: {s}")
            checks[f"GET {path}"] = str(s)
        # Bob's pages and CSV show nothing of Alice's.
        a_prefix = a_key[:20]
        for path in ("/dashboard/keys", "/dashboard/usage", "/api/usage.csv", "/dashboard"):
            text = bob.get(path).text
            check(a_prefix not in text and "acceptance" not in text, f"{path} leaks Alice's key")
        checks["Bob's dashboard/keys/usage/CSV"] = "no trace of Alice's keys"
        # API: Bob's key bills Bob, not Alice; Alice's totals do not move.
        _, a_usage0, _ = self.db.balance(a_org)
        call = self.remember(
            sdk_chat(openai_client(self.stack, b_key), MODELS[0], self.prompt(), stream=False)
        )
        row = self.db.usage([call.request_id])[call.request_id]
        check(row["org_id"] == b_org, "Bob's request billed to another org")
        _, a_usage1, _ = self.db.balance(a_org)
        check(a_usage0 == a_usage1, "Alice's usage moved on Bob's request")
        checks["Bob's API request"] = "billed to Bob's org; Alice's usage unchanged"
        # A tampered key is refused; a pending org cannot reach its keys page.
        pend = sign_in(self.stack, self.email("pending"))
        self.browsers["pending"] = pend
        p_org = self.db.org_of(self.email("pending"))
        tampered = a_key[:-1] + ("y" if a_key[-1] == "x" else "x")
        r2 = httpx.post(
            f"{self.stack.gateway}/chat/completions",
            json={},
            headers={"Authorization": f"Bearer {tampered}"},
            timeout=10,
        )
        check(r2.status_code == 401, f"tampered key: {r2.status_code}")
        checks["tampered key"] = "401"
        check(
            "awaiting approval" in pend.get("/dashboard/keys").text,
            "pending user reached the keys page",
        )
        checks["pending org keys page"] = "redirected to the approval page"
        res.numbers["orgs"] = {"alice": a_org, "bob": b_org, "pending": p_org}

    # -- item i: logs

    def item_i(self, res: ItemResult) -> None:
        ids = docker(
            "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.stack.project}"
        ).split()
        hits: dict[str, list[str]] = {}
        lines = 0
        for cid in ids:
            r = subprocess.run(["docker", "logs", cid], capture_output=True, text=True)
            text = r.stdout + r.stderr
            lines += text.count("\n")
            name = docker("inspect", "-f", "{{.Name}}", cid).strip().lstrip("/")
            for c in self.report.canaries:
                if c in text:
                    hits.setdefault(name, []).append(c[:24])
        res.numbers.update(
            containers=len(ids),
            log_lines=lines,
            strings_searched=len(self.report.canaries),
            hits=hits,
        )
        check(not hits, f"prompt/completion/key text found in logs: {hits}")

    # -- item j: review fixes on the stack (compatibility and hardening)

    def item_j(self, res: ItemResult) -> None:
        key, org = self.alice_key, self.alice_org
        hdr = {"Authorization": f"Bearer {key}"}
        url = f"{self.stack.gateway}/chat/completions"
        with httpx.Client(timeout=120, trust_env=False) as http:
            # 1. A long prompt without max_tokens, as OpenAI clients send it: on a 32k
            # model the old explicit 16,384 made any prompt over ~16k tokens a 400.
            words = 20_000
            body = {
                "model": MODELS[0],
                "messages": [{"role": "user", "content": " ".join(["word"] * words)}],
            }
            r = http.post(url, json=body, headers=hdr)
            check(r.status_code == 200, f"long prompt: {r.status_code} {r.text[:200]}")
            usage = r.json()["usage"]
            check(usage["prompt_tokens"] > 16_384, f"long prompt: {usage['prompt_tokens']}")
            row = self.db.usage([r.headers["x-loom-request-id"]])[r.headers["x-loom-request-id"]]
            check(row["status"] == "ok", f"long prompt: status {row['status']}")
            check(
                int(r.headers["x-loom-max-cost-micros"]) >= row["cost_micros"],
                "long prompt: cost above its reservation",
            )
            res.numbers["long_prompt"] = {
                "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": usage["completion_tokens"],
                "reserved_micros": int(r.headers["x-loom-max-cost-micros"]),
                "cost_micros": row["cost_micros"],
            }

            # 2. vLLM extras outside the allowlist never reach the engine.
            bad = {**body, "messages": [{"role": "user", "content": "hi"}], "chat_template": "x"}
            r = http.post(url, json=bad, headers=hdr)
            err = r.json().get("error", {})
            check(
                r.status_code == 400 and err.get("param") == "chat_template",
                f"chat_template: {r.status_code} {err}",
            )
            res.numbers["chat_template_refused"] = err.get("code")

        # 3. An unknown key is refused before its (never sent) 1 MB body.
        root = httpx.URL(self.stack.gateway_root)
        unknown = "loom_sk_" + "A" * 12 + "_" + "B" * 40
        with socket.create_connection((root.host, root.port or 80), timeout=10) as s:
            s.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer " + unknown.encode() + b"\r\n"
                b"Content-Type: application/json\r\nContent-Length: 1000000\r\n\r\n{"
            )
            t0 = time.monotonic()
            head = s.recv(64)
            took = time.monotonic() - t0
        check(head.startswith(b"HTTP/1.1 401"), f"unknown key before body: {head[:30]!r}")
        res.numbers["unknown_key_refused_before_body_ms"] = round(took * 1000, 1)

        # 4. api_keys.last_used_at is written (at most once a minute).
        used = self.db.one("SELECT last_used_at FROM api_keys WHERE id = %s", self.db.key_id(key))
        check(used is not None, "api_keys.last_used_at never written")

        # 5. Security headers on the web app.
        with httpx.Client(timeout=30, trust_env=False) as http:
            h = http.get(f"{self.stack.web}/signin").headers
        csp = h.get("content-security-policy", "")
        check("frame-ancestors 'none'" in csp, f"CSP: {csp!r}")
        check("'nonce-" in csp and "default-src 'self'" in csp, f"CSP: {csp!r}")
        check(h.get("x-frame-options") == "DENY", "X-Frame-Options")
        check(h.get("x-content-type-options") == "nosniff", "X-Content-Type-Options")
        check(bool(h.get("referrer-policy")), "Referrer-Policy")
        res.numbers["web_headers"] = {
            "x-frame-options": h.get("x-frame-options"),
            "referrer-policy": h.get("referrer-policy"),
        }

        # 6. Stripe: a refund delivered before its purchase is applied with the purchase.
        pi = f"pi_accept_{secrets.token_hex(6)}"
        refund = {
            "id": f"evt_accept_{secrets.token_hex(6)}",
            "object": "event",
            "type": "charge.refunded",
            "livemode": False,
            "data": {
                "object": {
                    "id": f"ch_accept_{secrets.token_hex(4)}",
                    "object": "charge",
                    "amount": 500,
                    "amount_refunded": 100,
                    "currency": "usd",
                    "payment_intent": pi,
                }
            },
        }
        check(self.stripe_event(refund) == "unapplied", "early refund should wait")
        session = {
            "id": f"cs_accept_{secrets.token_hex(6)}",
            "object": "checkout.session",
            "amount_total": 500,
            "currency": "usd",
            "client_reference_id": org,
            "metadata": {"org_id": org, "purpose": "loom_credits"},
            "payment_status": "paid",
            "payment_intent": pi,
        }
        checkout = {
            "id": f"evt_accept_{secrets.token_hex(6)}",
            "object": "event",
            "type": "checkout.session.completed",
            "livemode": False,
            "data": {"object": session},
        }
        check(self.stripe_event(checkout) == "credited", "out-of-order purchase not credited")
        clawed = self.db.one(
            "SELECT -e.amount_micros FROM ledger_transactions t JOIN ledger_entries e"
            " ON e.transaction_id = t.id WHERE t.kind = 'refund' AND t.external_ref = %s"
            " AND e.account_id <> %s",
            pi,
            STRIPE_CLEARING,
        )
        check(clawed == 1_000_000, f"early refund not applied with the purchase: {clawed}")
        processed = self.db.one(
            "SELECT processed_at IS NOT NULL FROM stripe_events WHERE id = %s", refund["id"]
        )
        check(processed, "early refund still unapplied")
        res.numbers["stripe_refund_before_purchase"] = {"purchase": 5_000_000, "clawed": clawed}

    def stripe_event(self, event: dict[str, Any]) -> str:
        """Deliver a webhook signed with the stub's secret, as Stripe signs."""
        import hashlib
        import hmac

        secret = Path(self.stack.stub_secret_file).read_text().strip()
        body = json.dumps(event).encode()
        ts = int(time.time())
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        with httpx.Client(timeout=30, trust_env=False) as http:
            r = http.post(
                f"{self.stack.billing}/stripe/webhook",
                content=body,
                headers={
                    "Stripe-Signature": f"t={ts},v1={sig}",
                    "Content-Type": "application/json",
                },
            )
        check(r.status_code == 200, f"webhook: {r.status_code} {r.text[:200]}")
        return str(r.json()["result"])

    # -- items k-m: failures (stream helpers)

    def long_stream(self, max_tokens: int) -> dict[str, Any]:
        return {
            "model": MODELS[0],
            "messages": [{"role": "user", "content": self.prompt()}],
            "max_tokens": max_tokens,
            "ignore_eos": True,
            "stream": True,
            "stream_options": {"include_usage": True, "continuous_usage_stats": True},
        }

    def reservations(self, org: str) -> tuple[int, int]:
        rsum = int(self.redis.get(org_key(org, "rsum")) or 0)
        return rsum, int(self.redis.zcard(org_key(org, "rsv:exp")))

    def metric(self, name: str) -> float | None:
        try:
            text = httpx.get(self.stack.gateway_metrics, timeout=5, trust_env=False).text
        except httpx.HTTPError:
            return None
        for line in text.splitlines():
            if line.startswith(name + " ") or line.startswith(name + "{"):
                return float(line.rsplit(" ", 1)[1])
        return None

    def sample(self, name: str, labels: dict[str, str]) -> float:
        """The gateway's sample `name` with exactly these labels; 0 when absent."""
        text = httpx.get(self.stack.gateway_metrics, timeout=5, trust_env=False).text
        for line in text.splitlines():
            if not line.startswith(name + "{"):
                continue
            head, value = line.rsplit(" ", 1)
            if dict(re.findall(r'(\w+)="([^"]*)"', head[len(name) :])) == labels:
                return float(value)
        return 0.0

    # -- item k: gateway SIGTERM mid-stream

    def item_k(self, res: ItemResult) -> None:
        key, org = self.alice_key, self.alice_org
        gw = container(self.stack, "gateway")
        events: list[dict[str, Any] | str] = []
        stopper: threading.Thread | None = None
        stopped_at = 0.0
        with (
            httpx.Client(timeout=120, trust_env=False) as http,
            http.stream(
                "POST",
                f"{self.stack.gateway}/chat/completions",
                json=self.long_stream(8000),
                headers={"Authorization": f"Bearer {key}"},
            ) as r,
        ):
            check(r.status_code == 200, f"stream: {r.status_code}")
            rid = r.headers["x-loom-request-id"]
            content = 0
            for ev in sse_events(r.iter_lines()):
                events.append(ev)
                if isinstance(ev, dict) and ev.get("choices"):
                    if ev["choices"][0].get("delta", {}).get("content"):
                        content += 1
                    if content == 10 and stopper is None:
                        stopped_at = time.monotonic()
                        stopper = threading.Thread(target=docker, args=("stop", "-t", "30", gw))
                        stopper.start()
            ended = time.monotonic() - stopped_at
        assert stopper is not None
        stopper.join(60)
        stop_took = time.monotonic() - stopped_at
        try:
            check(events and events[-1] == "[DONE]", "SIGTERM: stream did not end with [DONE]")
            errs = [e for e in events if isinstance(e, dict) and "error" in e]
            check(
                errs and errs[-1]["error"]["code"] == "server_shutdown",
                f"SIGTERM: no server_shutdown chunk: {errs}",
            )
            usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
            row = self.db.usage([rid], timeout_s=60)[rid]
            check(row["status"] == "aborted", f"SIGTERM: status {row['status']}")
            got = (row["prompt_tokens"], row["completion_tokens"])
            want = (usages[-1]["prompt_tokens"], usages[-1]["completion_tokens"])
            check(got == want, f"SIGTERM: billed {got} != streamed {want}")
            check(self.reservations(org) == (0, 0), "SIGTERM: reservation still held")
            exit_code = int(docker("inspect", "-f", "{{.State.ExitCode}}", gw).strip())
        finally:
            docker("start", gw)
            back = wait_healthy(gw)
        res.numbers.update(
            streamed_completion_tokens=row["completion_tokens"],
            billed_cost_micros=row["cost_micros"],
            stream_cut_after_s=round(ended, 1),
            container_stopped_after_s=round(stop_took, 1),
            exit_code=exit_code,
            healthy_again_after_s=round(back, 1),
        )

    # -- item l: Redis outage mid-stream

    def item_l(self, res: ItemResult) -> None:
        key, org = self.alice_key, self.alice_org
        hdr = {"Authorization": f"Bearer {key}"}
        rds = container(self.stack, "redis")
        before_usage = int(self.redis.get(org_key(org, "usage")) or 0)
        events: list[dict[str, Any] | str] = []
        outage: dict[str, Any] = {}
        try:
            with (
                httpx.Client(timeout=120, trust_env=False) as http,
                http.stream(
                    "POST",
                    f"{self.stack.gateway}/chat/completions",
                    json=self.long_stream(4000),
                    headers=hdr,
                ) as r,
            ):
                check(r.status_code == 200, f"stream: {r.status_code}")
                rid = r.headers["x-loom-request-id"]
                content = 0
                for ev in sse_events(r.iter_lines()):
                    events.append(ev)
                    if isinstance(ev, dict) and ev.get("choices"):
                        if ev["choices"][0].get("delta", {}).get("content"):
                            content += 1
                        if content == 10 and not outage:
                            docker("stop", "-t", "10", rds)
                            outage["stopped"] = True
                            # A new request while Redis is down: a fast 503.
                            with httpx.Client(timeout=30, trust_env=False) as h2:
                                t0 = time.monotonic()
                                r2 = h2.post(
                                    f"{self.stack.gateway}/chat/completions",
                                    json={
                                        "model": MODELS[0],
                                        "messages": [{"role": "user", "content": "hi"}],
                                        "max_tokens": 4,
                                    },
                                    headers=hdr,
                                )
                                outage["new_request_status"] = r2.status_code
                                outage["new_request_code"] = r2.json()["error"]["code"]
                                outage["new_request_ms"] = round((time.monotonic() - t0) * 1000)
            check(events and events[-1] == "[DONE]", "outage: stream did not end with [DONE]")
            depth = self.metric("loom_gateway_settle_spool_depth")
            outage["spool_depth_while_down"] = depth
        finally:
            docker("start", rds)
            wait_healthy(rds)
            # This driver's own Redis connections died with the server: drop them (on
            # Windows the first use of a dead pooled socket raises instead of retrying).
            self.redis.connection_pool.disconnect()
        check(outage.get("new_request_status") == 503, f"outage: {outage}")
        check(outage.get("new_request_code") == "service_unavailable", f"outage: {outage}")
        check(outage.get("spool_depth_while_down") == 1, f"settle not spooled: {outage}")
        usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
        row = self.db.usage([rid], timeout_s=120)[rid]
        check(row["status"] == "ok", f"outage: status {row['status']}")
        check(
            row["completion_tokens"] == usages[-1]["completion_tokens"],
            f"outage: billed {row['completion_tokens']} != {usages[-1]['completion_tokens']}",
        )
        deadline = time.monotonic() + 30
        while self.metric("loom_gateway_settle_spool_depth") != 0 and time.monotonic() < deadline:
            time.sleep(0.5)
        check(self.metric("loom_gateway_settle_spool_depth") == 0, "spool not drained")
        after_usage = int(self.redis.get(org_key(org, "usage")) or 0)
        check(after_usage - before_usage == row["cost_micros"], "outage: usage counted != once")
        check(
            self.db.one("SELECT count(*) FROM usage_events WHERE id = %s", rid) == 1,
            "outage: event stored more than once",
        )
        check(self.reservations(org) == (0, 0), "outage: reservation still held")
        outage.update(billed_cost_micros=row["cost_micros"])
        res.numbers.update(outage)

    # -- item m: Redis loses everything (FLUSHALL)

    def item_m(self, res: ItemResult) -> None:
        key, org = self.alice_key, self.alice_org
        hdr = {"Authorization": f"Bearer {key}"}
        body = {
            "model": MODELS[0],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4,
        }
        # Let billing consume what is in the stream first: the flush would lose it.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            g = [
                x
                for x in self.redis.xinfo_groups("loom:usage")
                if x["name"] in (b"billing", "billing")
            ]
            if g and not g[0]["pending"] and not g[0].get("lag"):
                break
            time.sleep(0.5)
        self.redis.flushall()
        t0 = time.monotonic()
        statuses: list[int] = []
        try:
            with httpx.Client(timeout=30, trust_env=False) as http:
                while time.monotonic() - t0 < 120:
                    r = http.post(f"{self.stack.gateway}/chat/completions", json=body, headers=hdr)
                    statuses.append(r.status_code)
                    if r.status_code == 200:
                        break
                    # Pool state is gone: the model looks cold, a wake brings it back.
                    time.sleep(min(int(r.headers.get("retry-after", "1")), 2))
            check(r.status_code == 200, f"after FLUSHALL: never served ({statuses[-5:]})")
            served_after = time.monotonic() - t0
            rid = r.headers["x-loom-request-id"]
            row = self.db.usage([rid], timeout_s=60)[rid]  # billing recreated its group
            check(row["status"] == "ok", f"after FLUSHALL: status {row['status']}")
            _, pg_usage, _ = self.db.balance(org)
            redis_usage = int(self.redis.get(org_key(org, "usage")) or -1)
            check(redis_usage == pg_usage, f"after FLUSHALL: Redis {redis_usage} != PG {pg_usage}")
            groups = [g["name"] for g in self.redis.xinfo_groups("loom:usage")]
            check(b"billing" in groups or "billing" in groups, f"group not recreated: {groups}")
        finally:
            for m in MODELS:
                ensure_ready(self.stack, self.redis, m)
        res.numbers.update(
            served_again_after_s=round(served_after, 1),
            statuses_until_served=sorted(set(statuses)),
            redis_usage_equals_postgres=redis_usage,
        )


def run(stack: Stack, only: str, report: Report) -> None:
    acc = Acceptance(stack, report)
    titles = {
        "0": "Sign up, approve, $5, key, SDK + playground, usage and balance",
        "a": "Usage = engine-reported tokens, incl. client abort, slow reader and killed pod",
        "b": "Revoked key (and suspended org) refused within 5 s",
        "c": "Concurrent load cannot overshoot a small balance",
        "d": "Gateway p50 added overhead < 10 ms",
        "e": "Load test: TTFT and tokens/s through the gateway",
        "f": "Cold model: 503 model_unavailable + Retry-After, then ready",
        "g": "Stripe stub checkout credits once",
        "h": "Cross-tenant spot checks (web + API)",
        "i": "No prompt/completion/key text in container logs",
        "j": "Long prompt, param allowlist, key before body, web headers, Stripe order",
        "k": "Gateway SIGTERM mid-stream: cut, billed, released",
        "l": "Redis outage mid-stream: fast 503, settle spooled, lands once",
        "m": "Redis FLUSHALL: the stack heals by itself",
    }
    order = "0ahgbfcedjklmi"
    wanted = set(only) | {"0"}
    try:
        for item in order:
            if item not in wanted:
                continue
            res = ItemResult(item, titles[item])
            say(f"\n== {item}: {res.title}")
            t0 = time.monotonic()
            try:
                getattr(acc, "flow" if item == "0" else f"item_{item}")(res)
            except Exception as e:  # recorded, and the run goes on
                res.status = "FAIL"
                res.notes.append(f"{type(e).__name__}: {e}")
            res.seconds = round(time.monotonic() - t0, 1)
            report.items.append(res)
            say(f"   {res.status} ({res.seconds} s) {json.dumps(res.numbers, default=str)}")
            for n in res.notes:
                say(f"   note: {n}")
            if item == "0" and res.status == "FAIL":
                raise AcceptanceError("the flow failed; the other items need its tenants")
    finally:
        acc.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="loom-m1-acceptance", description=__doc__.splitlines()[0])
    p.add_argument("--web")
    p.add_argument("--gateway", help="gateway base URL including /v1")
    p.add_argument("--mailpit")
    p.add_argument("--database-url", dest="database_url")
    p.add_argument("--redis-url", dest="redis_url")
    p.add_argument("--project", help="compose project name (default $COMPOSE_PROJECT_NAME or loom)")
    p.add_argument("--admin-email", dest="admin_email", default="admin@m1.test")
    p.add_argument("--only", default=ITEMS, help="items to run, e.g. 0abc (default all)")
    p.add_argument("--json", type=Path, help="write the results here")
    args = p.parse_args(argv)
    stack = stack_from_env(args)
    report = Report()
    say(f"M1 acceptance against {stack.web} / {stack.gateway} (project {stack.project})")
    with contextlib.suppress(AcceptanceError):
        run(stack, args.only.replace(",", ""), report)
    say("\n== summary")
    for i in report.items:
        say(f"{i.item}  {i.status:4}  {i.title}")
    if args.json:
        args.json.write_text(json.dumps(report.to_json(), indent=2, default=str))
    sys.exit(0 if report.passed and report.items else 1)


if __name__ == "__main__":
    main()
