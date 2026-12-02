"""Fakes for the usage items' tests (`loom_devstack.m4_items_usage`, docs/phase1-m4-spec.md
§4 C4-C6, C15), on top of `devstack_m4_driver_kit`, plus their own checks and the piped
poolmgr script's: offline, deterministic, no RunPod.

- `FakeEngine`: the replica's vLLM counters, answered for `engine-metrics`;
- `FakeDb`: `usage_events` rows that become visible at a clock time;
- `FakeGateway`: the public gateway as an `httpx.MockTransport` (SSE streams, 503s) and
  its Prometheus counters;
- `usage_ctx`: a `SessionCtx` with all of them and one ready 8B (or 70B) pod.

The other usage test files import these (`from test_devstack_m4_usage_fakes import ...`).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from devstack_m4_driver_kit import PRICE_8B, PRICE_70B, Kit, make_ctx

from loom_devstack import m4_items_usage as usage
from loom_devstack.m4_session import MODEL_OF, SessionCtx, Tenant, with_data
from loom_platform.pricing import Price, cost_micros

KEY = "loom_sk_test_tenant_key_never_in_argv"
ORG = "11111111-1111-4111-8111-111111111111"
OTHER_ORG = "22222222-2222-4222-8222-222222222222"
PRICE_VERSION = "77000:7700:308000"
GATEWAY = "https://api.example.test/v1"
POD_TOKEN = "pod-token-secret-0123456789"


class FakeEngine:
    """The replica's vLLM counters (`engine-metrics`)."""

    def __init__(self, replica: str = "pod1") -> None:
        self.replica = replica
        self.prompt = 10_000
        self.generation = 50_000
        self.running = 0
        self.reads = 0

    def script(self, args: list[str], stdin: str) -> str:
        assert args[0] == "engine-metrics"
        self.reads += 1
        values = {
            usage.PROMPT_TOTAL: float(self.prompt),
            usage.GENERATION_TOTAL: float(self.generation),
            usage.RUNNING: float(self.running),
        }
        return json.dumps({"replica": self.replica, "values": values, "missing": []}) + "\n"

    def serve(self, prompt: int, generated: int) -> None:
        self.prompt += prompt
        self.generation += generated


class FakeDb:
    """`usage_events` as the items query it; each row visible from a clock time."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.events: dict[str, dict[str, Any]] = {}
        self.visible_at: dict[str, float] = {}

    def add(
        self,
        rid: str,
        *,
        model: str,
        prompt: int,
        completion: int,
        cached: int = 0,
        status: str = "ok",
        org: str = ORG,
        visible_at: float = 0.0,
        posted: bool = True,
    ) -> dict[str, Any]:
        cost = cost_micros(Price.from_version(PRICE_VERSION), prompt, completion, cached)
        row = {
            "id": rid,
            "org_id": org,
            "model_id": model,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cached_prompt_tokens": cached,
            "cost_micros": cost,
            "status": status,
            "ledger_transaction_id": "tx-1" if posted else None,
            "price_version": PRICE_VERSION,
            "created_at": self.clock.now(),
        }
        self.events[rid] = row
        self.visible_at[rid] = visible_at
        return row

    def _visible(self) -> list[dict[str, Any]]:
        return [e for e in self.events.values() if self.visible_at[e["id"]] <= self.clock.t]

    def rows(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        if "id = ANY" in sql:
            ids = set(params[0])
            sel = [e for e in self._visible() if e["id"] in ids]
        elif "created_at >=" in sql:
            model, start, end = params
            sel = [
                e
                for e in self._visible()
                if e["model_id"] == model and start <= e["created_at"] <= end
            ]
        else:
            raise AssertionError(f"unexpected query {sql}")
        return [tuple(e[n] for n in usage.USAGE_NAMES) for e in sel]

    def one(self, sql: str, *params: Any) -> Any:
        assert "ledger_transaction_id IS NOT NULL" in sql, sql
        ids = set(params[0])
        return sum(
            1
            for e in self._visible()
            if e["id"] in ids and (e["ledger_transaction_id"] or e["cost_micros"] == 0)
        )


def chunk(
    text: str, *, prompt: int, completion: int, index: int = 0, usage_: bool = True
) -> dict[str, Any]:
    ev: dict[str, Any] = {"choices": [{"index": index, "delta": {"content": text}}]}
    if usage_:
        ev["usage"] = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }
    return ev


def sse_bytes(events: list[dict[str, Any] | str]) -> bytes:
    out = []
    for ev in events:
        data = ev if isinstance(ev, str) else json.dumps(ev)
        out.append(f"data: {data}\n\n")
    return "".join(out).encode()


def sse_response(rid: str, events: list[dict[str, Any] | str]) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream", "x-loom-request-id": rid},
        content=sse_bytes(events),
    )


@dataclass
class FakeGateway:
    """The public gateway: `route(body) -> Response` decides each request (tests set it);
    its Prometheus counters are `metrics`, keyed (name, labels as a sorted tuple)."""

    model: str
    route: Callable[[dict[str, Any]], httpx.Response] | None = None
    requests: list[dict[str, Any]] = field(default_factory=list)
    auth: list[str] = field(default_factory=list)
    counts: dict[tuple[str, tuple[tuple[str, str], ...]], float] = field(default_factory=dict)
    n: int = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(GATEWAY + "/"), request.url
        self.auth.append(request.headers.get("authorization", ""))
        body = json.loads(request.content)
        self.requests.append(body)
        assert self.route is not None, "no route set"
        return self.route(body)

    def rid(self) -> str:
        self.n += 1
        return f"00000000-0000-4000-8000-{self.n:012d}"

    def bump(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        self.counts[key] = self.counts.get(key, 0.0) + value

    def text(self) -> str:
        lines = ["# TYPE loom_gateway_stream_aborts_total counter"]
        for (name, labels), value in sorted(self.counts.items()):
            body = ",".join(f'{k}="{v}"' for k, v in labels)
            lines.append(f"{name}{{{body}}} {value}")
        return "\n".join(lines) + "\n"


@dataclass
class Env:
    ctx: SessionCtx
    kit: Kit
    engine: FakeEngine
    db: FakeDb
    gw: FakeGateway

    @property
    def model(self) -> str:
        return self.ctx.model

    def complete(self, prompt: int, completion: int, cached: int = 0) -> dict[str, Any]:
        """A completed request (as C1's): counters and its usage row."""
        rid = self.gw.rid()
        self.engine.serve(prompt, completion)
        return self.db.add(
            rid, model=self.model, prompt=prompt, completion=completion, cached=cached
        )


def usage_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, phase: str = "8b", **row: Any
) -> Env:
    """A session on the fakes with one ready pod `pod1` of the phase's model."""
    ctx, k = make_ctx(tmp_path, phase=phase)
    model = MODEL_OF[phase]
    price = PRICE_70B if phase == "70b" else PRICE_8B
    k.platform.add_row("pod1", model=model, price=price, ready=True, **row)
    engine = FakeEngine("pod1")
    db = FakeDb(k.clock)
    gw = FakeGateway(model)
    k.runner.scripts["engine-metrics"] = engine.script
    ctx.db = db
    ctx.tenant = Tenant(ORG, KEY)
    ctx.poolmgr.forbidden.add(KEY)
    ctx.http = httpx.Client(
        base_url=GATEWAY,
        headers={"Authorization": f"Bearer {KEY}"},
        transport=httpx.MockTransport(gw.handle),
    )
    monkeypatch.setattr(usage, "http_get_text", lambda url: gw.text())
    return Env(ctx, k, engine, db, gw)


def assert_no_secret_in_docker(env: Env) -> None:
    """The tenant's key never reaches the poolmgr container: not in argv, not on stdin."""
    for argv in env.kit.runner.calls:
        assert not any(KEY in a for a in argv), argv
    for stdin in env.kit.runner.stdins:
        assert stdin is None or KEY not in stdin


# ---------------------------------------------------------------------------- the helpers


def test_the_abort_arithmetic_is_m1s() -> None:
    """C5's arithmetic and the cut's log line are M1's helpers (PR #35, tested in
    test_devstack_m4_abort_helpers.py), not copies: the same objects."""
    from loom_devstack import acceptance as acc

    for name in (
        "residual_bound",
        "mean_interval",
        "engine_prompt_tokens",
        "cut_log_fields",
        "CUT_LOG_MSG",
    ):
        assert getattr(usage, name) is getattr(acc, name), name
    assert usage.residual_bound(0.033) == 17  # a 70B at about 30 tokens/s


def test_metric_sample_matches_the_exact_label_set() -> None:
    text = (
        'loom_gateway_stream_aborts_total{model="qwen3-8b",reason="client_gone"} 2.0\n'
        'loom_gateway_stream_aborts_total{model="qwen3-8b",reason="client_too_slow"} 1.0\n'
        'loom_gateway_stream_aborts_total{model="other",reason="client_too_slow"} 7.0\n'
        'loom_gateway_unforwarded_completion_tokens_total{model="qwen3-8b"} 4321.0\n'
    )
    name = usage.ABORTS
    assert usage.metric_sample(text, name, {"model": "qwen3-8b", "reason": "client_too_slow"}) == 1
    assert usage.metric_sample(text, name, {"model": "qwen3-8b", "reason": "client_gone"}) == 2
    assert usage.metric_sample(text, name, {"model": "qwen3-8b"}) == 0
    assert usage.metric_sample(text, usage.UNFORWARDED, {"model": "qwen3-8b"}) == 4321


def test_cut_log_message_matches_the_gateway_s() -> None:
    """The gateway logs this message, with these fields, at each cut (PR #35). Read as
    text: importing loom_gateway.proxy needs fcntl."""
    import importlib.util

    spec = importlib.util.find_spec("loom_gateway")
    assert spec is not None and spec.submodule_search_locations
    source = (Path(next(iter(spec.submodule_search_locations))) / "proxy.py").read_text(
        encoding="utf-8"
    )
    assert "client_too_slow" in source
    assert f'"{usage.CUT_LOG_MSG}"' in source
    for name in ("received_bytes", "backlog_bytes", "completion_tokens_received"):
        assert f'"{name}"' in source


# ---------------------------------------------------------------------------- the piped script


def _self_signed(tmp_path: Path) -> tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "m4-usage-test")])
    now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    crt, pem = tmp_path / "c.crt", tmp_path / "c.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return crt, pem


def _run_script(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settings: Any,
    argv: list[str],
    data: Any,
) -> str:
    pkg = types.ModuleType("loom_poolmgr")
    mod = types.ModuleType("loom_poolmgr.settings")
    mod.PoolmgrSettings = lambda: settings  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "loom_poolmgr", pkg)
    monkeypatch.setitem(sys.modules, "loom_poolmgr.settings", mod)
    monkeypatch.setattr(sys, "argv", ["-", *argv])
    program = with_data(usage.ENGINE_SCRIPT, data)
    capsys.readouterr()
    exec(compile(program, "<m4_items_usage script>", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out


def test_engine_script_reads_metrics_through_the_proxy_and_prints_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    crt, pem = _self_signed(tmp_path)
    replicas = [
        {"id": "pod0", "url": "https://198.51.100.6:40000", "server_name": "pod0", "token": "t0"},
        {
            "id": "pod1",
            "url": "https://198.51.100.7:40001",
            "server_name": "pod1",
            "token": POD_TOKEN,
        },
    ]

    class FakeRedis:
        @classmethod
        def from_url(cls, url: str) -> FakeRedis:
            assert url == "rediss://redis:6380/0"
            return cls()

        def hgetall(self, key: str) -> dict[bytes, bytes]:
            assert key == "loom:pool:qwen3-8b"
            return {b"state": b"ready", b"replicas": json.dumps(replicas).encode()}

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=FakeRedis))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            text=(
                "# HELP vllm:prompt_tokens_total x\n"
                'vllm:prompt_tokens_total{model_name="m"} 120.0\n'
                'vllm:prompt_tokens_total{model_name="n"} 3.0\n'
                'vllm:generation_tokens_total{model_name="m"} 456.0\n'
                "vllm:num_requests_running 1.0\n"
                'vllm:prompt_tokens_total_created{model_name="m"} 1.7e9\n'
            ),
        )

    real = httpx.Client

    def client(**kw: Any) -> httpx.Client:
        assert kw.pop("verify") is not None
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "Client", client)
    settings = types.SimpleNamespace(
        redis_url="rediss://redis:6380/0",
        poolmgr_ca_bundle=None,
        poolmgr_ca_cert=crt,
        poolmgr_client_cert=crt,
        poolmgr_client_key=pem,
        poolmgr_lease_bucket=None,
    )
    out = _run_script(
        monkeypatch,
        capsys,
        settings,
        ["engine-metrics", "qwen3-8b"],
        {"names": list(usage.ENGINE_NAMES), "replica": "pod1"},
    )
    assert POD_TOKEN not in out and "198.51.100.7" not in out
    doc = json.loads(out)
    assert doc == {
        "replica": "pod1",
        "values": {
            usage.PROMPT_TOTAL: 123.0,
            usage.GENERATION_TOTAL: 456.0,
            usage.RUNNING: 1.0,
        },
        "missing": [],
    }
    (req,) = seen
    assert str(req.url) == "https://198.51.100.7:40001/metrics"
    assert req.headers["x-loom-pod-token"] == POD_TOKEN
    assert req.extensions["sni_hostname"] == "pod1"


def test_lease_record_script(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from botocore.exceptions import ClientError

    base = {"redis_url": "redis://x"}
    out = _run_script(
        monkeypatch,
        capsys,
        types.SimpleNamespace(**base, poolmgr_lease_bucket=None),
        ["lease-record", "pod1"],
        None,
    )
    assert json.loads(out) == {"bucket": False, "exists": None, "lease_until": None}

    keys: list[str] = []
    stored: dict[str, bytes] = {
        "serving/leases/pod1": json.dumps({"lease_until": "2026-12-07T12:20:00+00:00"}).encode()
    }

    class S3:
        def list_objects_v2(self, Bucket: str, Prefix: str) -> dict[str, Any]:
            assert Bucket == "leases-bucket"
            return {"Contents": [{"Key": k} for k in stored if k.startswith(Prefix)]}

        def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
            assert Bucket == "leases-bucket"
            keys.append(Key)
            if Key not in stored:  # the writer's conditional ListBucket: 403, not 404
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
            body = stored[Key]
            return {"Body": types.SimpleNamespace(read=lambda: body)}

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: S3()))
    settings = types.SimpleNamespace(**base, poolmgr_lease_bucket="leases-bucket")
    out = _run_script(monkeypatch, capsys, settings, ["lease-record", "pod1"], None)
    assert json.loads(out) == {
        "bucket": True,
        "exists": True,
        "lease_until": "2026-12-07T12:20:00+00:00",
    }
    out = _run_script(monkeypatch, capsys, settings, ["lease-record", "pod2"], None)
    assert json.loads(out) == {"bucket": True, "exists": False, "lease_until": None}
    assert keys == ["serving/leases/pod1"]  # a missing record is listed, never got
    with pytest.raises(SystemExit, match="bad pod id"):
        _run_script(monkeypatch, capsys, settings, ["lease-record", "a/b"], None)

    # A refused call: its code only, never botocore's message (the ARN, the bucket).
    account = "123456789012"
    message = (
        f"User: arn:aws:iam::{account}:user/loom-poolmgr-lease-writer is not authorized"
        f" on resource: arn:aws:s3:::loom-platform-leases-{account}"
    )

    class Refused:
        def list_objects_v2(self, Bucket: str, Prefix: str) -> dict[str, Any]:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": message}}, "List")

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda n: Refused()))
    with pytest.raises(SystemExit) as e:
        _run_script(monkeypatch, capsys, settings, ["lease-record", "pod1"], None)
    assert str(e.value) == "lease record of pod1: AccessDenied"
