"""C19, one pod CA rollover against a real pod (docs/phase1-m4-spec.md §4 C19, §9 Q11,
docs/runbook-pod-ca.md steps 1-3), on fakes: the three MANUAL steps answered by files,
each apply recreating the manager's container (a new id and StartedAt), the pool emptied
until the new manager adopts and re-keys the pod (a new token), a light canaried request
loop driven by the waits, and the logs: B20's trust markers in every manager's and the
gateway's log, the gateway's `upstream attempt failed` lines, and the pod proxy's log.

A failed request passes only as a 503 `model_unavailable` sent and answered inside its
step's measured restart window (the new container's start to the last pool read before
the pod showed up re-keyed, plus the gateway's 1 s pool cache): never before step 1, never
after the last adoption, never a 429 or an exception, never outside the window, and
never without a `Retry-After` of 1-240 integer seconds (user, 2026-12-06).
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_driver_kit import Kit, make_ctx

from loom_devstack import m4_items_load as load
from loom_devstack import m4_tls_ops as ops
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import NotRun, SessionCtx, with_data

OLD, NEW = "CN=Loom pod CA 2026-11-01", "CN=Loom pod CA 2026-12-07"
DONE = {"done": True, "apply_exit": 0, "gate": True, "poolmgr_started_at": "2026-12-07T12:01Z"}
EIP = "44.212.10.20"
IP, PORT, SSH = "198.51.100.7", 40001, 40022


def data_of(stdin: str) -> Any:
    """`M4_DATA` as `with_data` put it into the piped program."""
    line = next(ln for ln in stdin.splitlines() if ln.startswith("M4_DATA = "))
    return json.loads(ast.literal_eval(line.split(".loads(", 1)[1][:-1]))


class Resp:
    def __init__(
        self, status: int, code: str | None = None, retry_after: str | None = None
    ) -> None:
        self.status_code = status
        self._code = code
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}

    def json(self) -> dict[str, Any]:
        return {"error": {"code": self._code, "message": "x"}} if self._code else {}


class FakeHttp:
    """The public gateway: 503 `model_unavailable` with `Retry-After: retry_after` while
    the pool is empty (a manager restart; the 8B's cold-start estimate, 240), else 200,
    unless `force` says otherwise for the next requests. Keeps the prompts it was sent.
    Each answer takes `latency` s of the box's clock (`latency_503`
    for a 503; the hooks run at the loop's next sleep), as a real request does."""

    def __init__(self, box: Rollover) -> None:
        self.box = box
        self.prompts: list[str] = []
        self.force: list[Any] = []  # a Resp or an exception, for each next request
        self.latency = 0.0
        self.latency_503 = 0.0
        self.retry_after: str | None = "240"

    def post(self, path: str, json: dict[str, Any]) -> Resp:
        assert path == "/chat/completions" and json["max_tokens"] == 4
        self.prompts.append(json["messages"][0]["content"])
        out: Any = Resp(503, "model_unavailable", self.retry_after) if self.box.down else Resp(200)
        if self.force:
            out = self.force.pop(0)
        took = self.latency_503 if getattr(out, "status_code", 0) == 503 else self.latency
        self.box.k.clock.t += took
        if isinstance(out, Exception):
            raise out
        return out  # type: ignore[no-any-return]


class Rollover:
    """The box during C19. Each step: `restart_after` s after its prompt the apply
    recreates the manager's container (a new id, StartedAt then) and its first publish
    empties the pool; the operator answers at `answer_after`; the new manager adopts and
    re-keys the pod `adopt_after` s later (a new token in the pool). Also the pod's
    certificate, the docker logs, and the pod proxy's log."""

    def __init__(
        self,
        ctx: SessionCtx,
        k: Kit,
        *,
        restart_after: float = 5.0,
        answer_after: float = 10.0,
        adopt_after: float = 3.0,
    ) -> None:
        self.ctx, self.k = ctx, k
        self.answers: dict[int, dict[str, Any] | None] = {n: dict(DONE) for n in (1, 2, 3)}
        self.on_answer: dict[int, Callable[[], None]] = {}
        self.recreate: dict[int, bool] = {1: True, 2: True, 3: True}
        self.switched = False
        self.issuer_after_switch = NEW
        self.logs = {"gateway": "upstream attempt ok\n", "poolmgr": "adopting pod pod1\n"}
        self.down = False
        self.generation = 0
        self.cid = "cid-poolmgr-0"
        self.started_at = k.clock.now() - dt.timedelta(hours=1)
        self.ps = 0
        self.proxy_log = b""
        self.proxy_pid = 4242
        self.http = FakeHttp(self)
        ctx.http = self.http
        self.token(0)
        times: dict[int, float] = {}
        phase: dict[int, str] = {}

        def hook(t: float) -> None:
            for n, doc in self.answers.items():
                started = any(m["name"] == f"c19-step{n}" for m in ctx.report.manual)
                if not started or doc is None or phase.get(n) == "adopted":
                    continue
                times.setdefault(n, t)
                since = t - times[n]
                if since >= restart_after and n not in phase and self.recreate[n]:
                    phase[n] = "restarted"
                    self.restart(n)
                if since >= answer_after and phase.get(n) in ("restarted", None):
                    phase[n] = "answered"
                    if n == 2:
                        self.switched = True
                    if n in self.on_answer:
                        self.on_answer[n]()
                    path = ctx.manual_path(f"c19-step{n}")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(doc))
                if since >= answer_after + adopt_after and phase.get(n) == "answered":
                    phase[n] = "adopted"
                    if self.recreate[n]:
                        self.adopt(n)

        k.clock.on_sleep.append(hook)
        k.runner.scripts["pod-cert"] = self.cert
        k.runner.scripts["tls-proxy-state"] = self.proxy_state
        inner = k.runner

        def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
            argv = list(argv)
            if argv[:2] == ["docker", "logs"]:
                assert argv[2] == "--since" and argv[3].endswith("Z")
                service = "gateway" if argv[4] == "cid-gateway" else "poolmgr"
                return 0, self.logs[service], ""
            if argv[:2] == ["docker", "ps"]:
                self.ps += 1
                if "label=com.docker.compose.service=gateway" in argv:
                    return 0, "cid-gateway\n", ""
                return 0, f"{self.cid}\n", ""
            if argv[:2] == ["docker", "inspect"]:
                assert argv[-1] == self.cid
                stamp = self.started_at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"
                return 0, f"{self.cid}full {stamp}\n", ""
            return inner(argv, stdin, timeout)

        ctx.poolmgr.runner = runner

    def token(self, generation: int) -> None:
        self.k.platform.set_ready(self.ctx.model, "pod1")
        self.k.platform.pools[self.ctx.model]["replicas"][0]["token"] = f"tok-{generation}"

    def restart(self, n: int) -> None:
        self.generation += 1
        self.cid = f"cid-poolmgr-{self.generation}"
        self.started_at = self.k.clock.now()
        self.k.platform.pools[self.ctx.model] = {"state": "cold", "replicas": []}
        self.down = True

    def adopt(self, n: int) -> None:
        self.token(self.generation)
        self.down = False

    def cert(self, args: list[str], stdin: str) -> str:
        assert args == ["pod-cert"] and data_of(stdin) == {
            "host": IP, "port": PORT, "server_name": "pod1",
        }  # fmt: skip
        issuer = self.issuer_after_switch if self.switched else OLD
        signer = NEW if self.switched else OLD
        trusted = [OLD] if not self.switched else [NEW] if self.answers_done(3) else [OLD, NEW]
        doc = {"issuer": issuer, "serial": "1a", "not_before": "x", "signer": signer}
        return json.dumps({**doc, "trusted": trusted})

    def answers_done(self, n: int) -> bool:
        return not self.ctx.manual_path(f"c19-step{n}").exists() and any(
            m["name"] == f"c19-step{n}" and m["answered"] for m in self.ctx.report.manual
        )

    def proxy_line(self, message: str) -> None:
        t = self.k.clock.now()
        stamp = t.strftime("%Y-%m-%d %H:%M:%S") + f",{t.microsecond // 1000:03d}"
        self.proxy_log += f"{stamp} WARNING loom_podproxy {message}\n".encode()

    def proxy_state(self, args: list[str], stdin: str) -> str:
        d = data_of(stdin)
        off = d["offset"]
        head = f"pid={self.proxy_pid}\nalive=1\nsize={len(self.proxy_log)}\n---log---\n"
        raw = head.encode() + (b"" if off is None else self.proxy_log[off:])
        return json.dumps(ops.parse_proxy_state(raw, off, d["patterns"], d["ip"]))


def ready(tmp_path: Path) -> tuple[SessionCtx, Kit]:
    ctx, k = make_ctx(tmp_path, phase="8b")
    k.platform.add_row("pod1", ready=True, public_ip=IP, proxy_port=PORT, ssh_port=SSH)
    return ctx, k


def run(ctx: SessionCtx) -> ItemResult:
    res = ItemResult("c19", "")
    try:
        load.c19(ctx, res)
    except AcceptanceError as e:
        res.status = "FAIL"
        res.notes.append(str(e))
    except NotRun as e:
        res.status = "NOT RUN"
        res.notes.append(str(e))
    return res


def test_c19_rollover_with_the_request_loop(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    clock = ctx.clock
    res = run(ctx)
    assert res.status == "PASS", res.notes
    assert ctx.clock is clock
    n = res.numbers
    assert n["baseline_cert"]["issuer"] == OLD
    assert [s["name"] for s in n["steps"]] == ["add", "switch", "drop"]
    assert all(s["new_rows"] == 0 and s["poolmgr_recreated"] for s in n["steps"])
    assert all(s["adopted_after_s"] is not None for s in n["steps"])
    assert n["steps"][1]["cert"]["issuer"] == NEW == n["steps"][1]["cert"]["signer"]
    assert n["steps"][0]["answer"] == DONE
    reqs = n["requests"]
    assert set(reqs) == {"0", "1", "2", "3", "4"}
    # 30 s steady before step 1 and after the last adoption, every request answered 200.
    assert reqs["0"]["sent"] >= 15 and reqs["0"]["failed"] == 0
    assert reqs["4"]["sent"] >= 15 and reqs["4"]["failed"] == 0
    for step in ("1", "2", "3"):
        assert reqs[step]["failed"] >= 1
        assert reqs[step]["causes"] == {"HTTP 503 model_unavailable": reqs[step]["failed"]}
    # Each window starts at the new container's start.
    w = n["steps"][0]["window"]
    assert w["start"] == n["steps"][0]["poolmgr_started_at"]
    assert all(f["status"] == 503 and f["step"] in (1, 2, 3) for f in n["failures"])
    assert n["trust_failures"]["gateway"] == dict.fromkeys(load.TRUST_MARKERS, 0)
    assert n["trust_failures"]["gateway_upstream_failures"] == {"total": 0, "outside": 0}
    assert n["proxy_log"]["counts"] == {"handshake": 0, "reload_failed": 0}
    # Every loop prompt carries a fresh canary registered for C12.
    assert len(box.http.prompts) == sum(r["sent"] for r in reqs.values())
    assert all(p.split()[0] in ctx.report.canaries for p in box.http.prompts)
    assert len(set(box.http.prompts)) == len(box.http.prompts)
    # No token in the report: its hash stayed in memory.
    assert "tok-" not in json.dumps(n, default=str)


# Factories, not instances: the ConnectionError raised here would keep its traceback (and
# with it the session's frames and fakes) alive in the pytest mark for the rest of the
# process (issues #74, #86). A partial has no __name__, so the ids stay force0..force2.
@pytest.mark.parametrize(
    "force",
    [
        partial(Resp, 503, "model_unavailable"),
        partial(Resp, 429, "rate_limited"),
        partial(ConnectionError, "reset"),
    ],
)
def test_c19_fails_on_any_failure_before_the_rollover(
    tmp_path: Path, force: Callable[[], Any]
) -> None:
    """Before step 1 nothing changed: the old rule recorded such a failure and passed."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.force = [Resp(200), force()]
    res = run(ctx)
    assert res.status == "FAIL" and "step 0: a request failed outside" in res.notes[-1]


def test_c19_summary_tells_no_header_from_no_answer(tmp_path: Path) -> None:
    """The per-step Retry-After counts keep an HTTP answer without the header ("None")
    apart from a failure with no HTTP answer at all ("no answer")."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.force = [Resp(200), ConnectionError("reset"), Resp(503, "model_unavailable")]
    res = run(ctx)
    assert res.status == "FAIL"
    assert res.numbers["requests"]["0"]["retry_after"] == {"no answer": 1, "None": 1}


def test_c19_fails_on_a_503_after_the_last_adoption(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    armed = {"done": False}

    def after_step3(t: float) -> None:
        if not armed["done"] and box.generation == 3 and not box.down:
            armed["done"] = True
            box.http.force = [Resp(200)] * 4 + [Resp(503, "model_unavailable")]

    k.clock.on_sleep.append(after_step3)
    res = run(ctx)
    assert res.status == "FAIL" and "a request failed outside" in res.notes[-1]


def test_c19_fails_on_a_429_inside_the_window(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = box.restart

    def restart(n: int) -> None:
        real(n)
        if n == 2:
            box.http.force = [Resp(429, "rate_limited")]

    box.restart = restart  # type: ignore[method-assign]
    res = run(ctx)
    assert res.status == "FAIL" and "step 2: a request failed outside" in res.notes[-1]
    assert "HTTP 429 rate_limited" in res.notes[-1]


def test_c19_fails_when_an_apply_did_not_recreate_the_manager(tmp_path: Path) -> None:
    """No new container: no restart window, and the pod is never re-keyed."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.recreate[1] = False
    res = run(ctx)
    assert res.status == "FAIL"
    assert "step 1: the apply did not recreate the manager" in res.notes[-1]


def test_c19_fails_when_the_managers_start_is_not_read(tmp_path: Path) -> None:
    """StartedAt unreadable: the window is not measured, so the step's 503s fail too."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    inner = ctx.poolmgr.runner
    calls = {"n": 0}

    def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        if list(argv)[:2] == ["docker", "inspect"]:
            calls["n"] += 1
            if calls["n"] == 2:  # after step 1
                return 1, "", "no such container"
        return inner(argv, stdin, timeout)

    ctx.poolmgr.runner = runner
    res = run(ctx)
    assert res.status == "FAIL"
    assert "step 1: the manager's start not read" in res.notes[-1]
    assert "step 1: a request failed outside a measured restart window" in res.notes[-1]
    assert box.generation == 3


def test_c19_fails_on_a_handshake_failure_in_the_pod_proxys_log(tmp_path: Path) -> None:
    """B20's proxy side: the gateway's connections come from the Elastic IP."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.on_answer[2] = lambda: box.proxy_line(f"TLS handshake with {EIP} failed: UNKNOWN_CA")
    res = run(ctx)
    assert res.status == "FAIL" and "the pod proxy logged" in res.notes[-1]
    assert res.numbers["proxy_log"]["counts"]["handshake"] == 1


def test_c19_fails_on_a_failed_proxy_reload(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.on_answer[2] = lambda: box.proxy_line("reload failed, keeping the whole old configuration")
    res = run(ctx)
    assert res.status == "FAIL" and res.numbers["proxy_log"]["counts"]["reload_failed"] == 1


def test_c19_fails_on_an_upstream_failure_outside_a_window(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    line = {
        "ts": (k.clock.now() + dt.timedelta(seconds=1)).isoformat(),  # in step 0's steady
        "msg": "upstream attempt failed",
        "model": ctx.model,
        "request_id": "r1",
        "replica": "pod1",
        "error": "ReadError",
    }
    box.logs["gateway"] = json.dumps(line) + "\n"
    res = run(ctx)
    assert res.status == "FAIL" and "upstream attempt failed" in res.notes[-1]
    assert res.numbers["trust_failures"]["gateway_upstream_failures"] == {
        "total": 1,
        "outside": 1,
    }
    assert "ReadError" not in json.dumps(res.numbers, default=str)


def test_c19_fails_on_a_trust_marker_in_the_gateway_log(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.logs["gateway"] = "upstream attempt failed: [SSL: CERTIFICATE_VERIFY_FAILED] ...\n"
    res = run(ctx)
    assert res.status == "FAIL" and "trust failures in the gateway log" in res.notes[-1]
    assert res.numbers["trust_failures"]["gateway"]["CERTIFICATE_VERIFY_FAILED"] == 1
    assert "SSL" not in json.dumps(res.numbers)  # counts only, never the line


def test_c19_scans_each_managers_log_before_the_next_apply(tmp_path: Path) -> None:
    """Each apply recreates the manager: its log is read after its step's adoption, so a
    trust marker in step 1's manager is seen though its container is gone by step 2."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)

    def marker() -> None:
        box.logs["poolmgr"] = "x TLSV1_ALERT_UNKNOWN_CA y\n"

    def clean() -> None:
        box.logs["poolmgr"] = "adopting pod pod1\n"

    box.on_answer[1] = marker
    box.on_answer[2] = clean
    res = run(ctx)
    assert res.status == "FAIL" and "step 1: trust failures in the poolmgr log" in res.notes[-1]


def test_c19_timeout_mid_rollover_is_not_run(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.answers[2] = None  # the operator never answers step 2
    clock = ctx.clock
    res = run(ctx)
    assert res.status == "NOT RUN"
    assert "mid-rollover" in res.notes[-1] and "runbook-pod-ca.md" in res.notes[-1]
    assert [s["step"] for s in res.numbers["steps"]] == [1, 2]
    assert "answered_at" not in res.numbers["steps"][1]
    assert ctx.clock is clock and k.clock.t >= 300
    assert "trust_failures" in res.numbers and "requests" in res.numbers


def test_c19_fails_when_the_pod_keeps_the_old_ca(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.issuer_after_switch = OLD
    res = run(ctx)
    assert res.status == "FAIL" and "still serves a certificate from the old CA" in res.notes[-1]


def test_c19_fails_on_a_new_pod_instead_of_adoption(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.on_answer[1] = lambda: k.platform.add_row("pod2", state="bootstrapping")
    res = run(ctx)
    assert res.status == "FAIL" and "new serving_pods rows ['pod2']" in res.notes[-1]
    assert res.numbers["steps"][0]["new_rows"] == 1


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({"done": False, "apply_exit": 2, "gate": False}, "step 1 (add): not done (apply exit 2)"),
        # A missing apply_exit is not a pass (the old check let it through).
        ({"done": True, "gate": True}, "step 1 (add): not done (apply exit None)"),
    ],
)
def test_c19_stops_at_a_failed_apply(tmp_path: Path, answer: dict[str, Any], why: str) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.answers[1] = answer
    res = run(ctx)
    assert res.status == "FAIL" and why in res.notes[-1]
    assert [s["step"] for s in res.numbers["steps"]] == [1]
    assert not any(m["name"] == "c19-step2" for m in ctx.report.manual)


def test_c19_needs_the_operators_gate_true(tmp_path: Path) -> None:
    """A missing gate is not a pass (the old check failed only on `false`)."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.answers[2] = {key: v for key, v in DONE.items() if key != "gate"}
    res = run(ctx)
    assert res.status == "FAIL" and "step 2 (switch): the operator's gate is None" in res.notes[-1]


def test_c19_fails_when_the_pod_is_not_adopted(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.adopt = lambda n: None  # type: ignore[method-assign]
    res = run(ctx)
    assert res.status == "FAIL" and "step 1: the pod was not ready again" in res.notes[-1]
    assert res.numbers["steps"][0]["adopted_after_s"] is None


def test_c19_fails_when_the_managers_trust_after_the_drop_is_unread(tmp_path: Path) -> None:
    """The old check skipped the drop's CA count when the read had no `trusted`."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = box.cert

    def cert(args: list[str], stdin: str) -> str:
        doc = json.loads(real(args, stdin))
        if box.answers_done(3):
            doc.pop("trusted")
        return json.dumps(doc)

    k.runner.scripts["pod-cert"] = cert
    res = run(ctx)
    assert res.status == "FAIL" and "after the drop: the manager's trust unread" in res.notes[-1]


def test_piped_scripts_compile() -> None:
    for src in (load.POD_CERT_SRC, load.ENGINE_METRICS_SRC, load.TCP_CONNECT_SRC):
        compile(with_data(src, {}), "s", "exec")


def test_docker_times_parse_to_the_microsecond() -> None:
    t = load.parse_docker_time("2026-12-07T12:01:02.123456789Z")
    assert t == dt.datetime(2026, 12, 7, 12, 1, 2, 123456, tzinfo=dt.UTC)
    with pytest.raises(ValueError):
        load.parse_docker_time("yesterday")


def test_c19_runs_the_rollover_when_the_baseline_read_fails(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    reads = {"n": 0}

    def cert(args: list[str], stdin: str) -> str:
        reads["n"] += 1
        if reads["n"] == 1:
            raise OSError("handshake")
        return box.cert(args, stdin)

    k.runner.scripts["pod-cert"] = cert
    res = run(ctx)
    assert res.status == "FAIL" and "before step 1 unread" in res.notes[-1]
    assert [s["name"] for s in res.numbers["steps"]] == ["add", "switch", "drop"]
    assert res.numbers["steps"][1]["cert"]["issuer"] == NEW


# ---------------------------------------------------------------------------- real latencies


@pytest.mark.parametrize("latency", [0.0, 0.45, 0.72, 1.45])
def test_c19_passes_with_real_request_latencies(tmp_path: Path, latency: float) -> None:
    """A healthy rollover on a clock that moves while a request is answered: at 0.45 s,
    0.72 s or 1.45 s a send lands every 2.25 s, so 30 s alone would hold 14 requests; the
    steady stretches run until they hold their 15 (a 503 answers at once)."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.latency = latency
    box.http.latency_503 = 0.05
    res = run(ctx)
    assert res.status == "PASS", res.notes
    need = load.C19_STEADY_S / load.C19_LOOP_EVERY_S
    assert res.numbers["requests"]["0"]["sent"] >= need
    assert res.numbers["requests"]["4"]["sent"] >= need


def test_c19_fails_when_the_loop_sends_too_few_steady_requests(tmp_path: Path) -> None:
    """A request loop that cannot keep its pace (10 s answers): the steady stretch gives
    up after 90 s with too few requests, and C19 fails on the count."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.latency = 10.0
    res = run(ctx)
    assert res.status == "FAIL"
    assert "step 0:" in res.notes[-1] and "not the steady 30 s" in res.notes[-1]


# ---------------------------------------------------------------------------- the window's bounds


def test_c19_fails_on_503s_before_the_new_managers_start(tmp_path: Path) -> None:
    """The pool emptied 4 s before the new container's StartedAt (S_n): 503s sent then are
    outside [S_n, E_n], so they fail, though every one is a 503 `model_unavailable`."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = box.restart

    def restart(n: int) -> None:
        real(n)
        if n == 2:
            box.started_at = k.clock.now() + dt.timedelta(seconds=4)

    box.restart = restart  # type: ignore[method-assign]
    res = run(ctx)
    assert res.status == "FAIL"
    assert "step 2: a request failed outside a measured restart window" in res.notes[-1]
    assert "HTTP 503 model_unavailable" in res.notes[-1]


def test_c19_fails_on_a_503_answered_after_the_window(tmp_path: Path) -> None:
    """A 503 sent inside the window but answered 3 s later, after the pod showed up
    re-keyed (E_n is the last read without it plus the 1 s pool cache): it fails."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.latency_503 = 3.0
    res = run(ctx)
    assert res.status == "FAIL"
    assert "a request failed outside a measured restart window" in res.notes[-1]
    assert "HTTP 503 model_unavailable" in res.notes[-1]


def test_c19_fails_when_no_request_falls_inside_a_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop that sent nothing while the pool was empty measured no window: not a pass."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = load.RequestLoop.send

    def send(self: load.RequestLoop) -> None:
        if box.down:
            self.last = self.ctx.clock.monotonic()  # skipped, as a stalled loop would
            return
        real(self)

    monkeypatch.setattr(load.RequestLoop, "send", send)
    res = run(ctx)
    assert res.status == "FAIL"
    # A send in the 1 s pool cache after the adoption may still fall inside one window;
    # with the pool empty for 8 s and nothing sent then, at least one holds none.
    assert "no request inside the restart window: not measured" in " ".join(res.notes)


def test_c19_fails_when_the_pod_proxy_restarts(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)

    def restarted() -> None:
        box.proxy_pid = 4343

    box.on_answer[2] = restarted
    res = run(ctx)
    assert res.status == "FAIL"
    assert "the proxy restarted (pid 4242 -> 4343)" in res.notes[-1]


def test_c19_fails_when_the_pod_proxys_log_rotates(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.proxy_line("loom_podproxy started")  # the log has a size before step 1

    def rotated() -> None:
        box.proxy_log = b""

    box.on_answer[2] = rotated
    res = run(ctx)
    assert res.status == "FAIL"
    assert "the pod proxy's log rotated" in res.notes[-1]
    assert res.numbers["proxy_log"]["rotated"] is True


def test_c19_reads_the_last_managers_log_after_the_final_steady_stretch(tmp_path: Path) -> None:
    """A trust marker the step-3 manager logs 5 s after its adoption (during the final
    steady 30 s): its step's read is already done, the read after the stretch sees it."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    adopted: dict[str, float] = {}

    def later(t: float) -> None:
        if box.generation == 3 and not box.down:
            adopted.setdefault("t", t)
            if t - adopted["t"] >= 5.0:
                box.logs["poolmgr"] = "x TLSV1_ALERT_UNKNOWN_CA y\n"

    k.clock.on_sleep.append(later)
    res = run(ctx)
    assert res.status == "FAIL"
    assert "manager 3: trust failures in the poolmgr log" in res.notes[-1]
    steps = res.numbers["trust_failures"]["poolmgr_steps"]
    assert not any(steps[2].values())  # the read after step 3's adoption saw nothing


def test_c19_reads_each_managers_log_again_before_the_next_prompt(tmp_path: Path) -> None:
    """A marker the step-1 manager logs after its step's read, before step 2's prompt."""
    ctx, k = ready(tmp_path)
    Rollover(ctx, k)
    real = load.scan_logs
    reads = {"n": 0}

    def scan(ctx_: SessionCtx, service: str, since: dt.datetime) -> str:
        text = real(ctx_, service, since)
        if service == "poolmgr":
            reads["n"] += 1
            if reads["n"] == 3:  # manager 0 again, step 1's read, then manager 1 again
                return "x TLSV1_ALERT_UNKNOWN_CA y\n"
        return text

    load_scan = pytest.MonkeyPatch()
    load_scan.setattr(load, "scan_logs", scan)
    try:
        res = run(ctx)
    finally:
        load_scan.undo()
    assert res.status == "FAIL"
    assert "manager 1: trust failures in the poolmgr log" in res.notes[-1]
    assert not any(res.numbers["trust_failures"]["poolmgr_steps"][0].values())


# ---------------------------------------------------------------------------- Retry-After


@pytest.mark.parametrize("value", ["1", "240", "60"])
def test_c19_passes_a_retry_after_from_1_to_240(tmp_path: Path, value: str) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.retry_after = value
    res = run(ctx)
    assert res.status == "PASS", res.notes
    for step in ("1", "2", "3"):
        reqs = res.numbers["requests"][step]
        assert reqs["retry_after"] == {value: reqs["failed"]}
    assert all(f["retry_after"] == value for f in res.numbers["failures"])


@pytest.mark.parametrize(
    ("value", "why"),
    [
        (None, "no Retry-After"),
        ("0", "Retry-After '0' is outside 1-240 s"),
        ("241", "Retry-After '241' is outside 1-240 s"),
        ("450", "Retry-After '450' is outside 1-240 s"),  # the 70B's cold-start estimate
        ("300", "Retry-After '300' is outside 1-240 s"),  # the `unavailable` default
        ("2.5", "Retry-After '2.5' is not an integer of seconds"),
        ("-5", "Retry-After '-5' is not an integer of seconds"),
        ("", "Retry-After '' is not an integer of seconds"),
        ("Sun, 06 Dec 2026 20:00:00 GMT", "is not an integer of seconds"),
    ],
)
def test_c19_fails_a_bad_retry_after_inside_the_window(
    tmp_path: Path, value: str | None, why: str
) -> None:
    """Every 503 is a `model_unavailable` sent and answered inside its measured window, so
    the old rule passed; the Retry-After check fails it, naming the step and the value."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.http.retry_after = value
    res = run(ctx)
    assert res.status == "FAIL"
    note = res.notes[-1]
    assert "outside a measured restart window" not in note  # only the header fails it
    for step in (1, 2, 3):
        assert f"step {step}: a 503 model_unavailable inside the restart window had" in note
    assert why in note and "needs an integer 1-240 s" in note


def test_c19_fails_a_bad_retry_after_in_one_step_only(tmp_path: Path) -> None:
    """A good value in steps 1 and 3 does not cover step 2's missing header."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = box.restart

    def restart(n: int) -> None:
        real(n)
        box.http.retry_after = None if n == 2 else "30"

    box.restart = restart  # type: ignore[method-assign]
    res = run(ctx)
    assert res.status == "FAIL"
    note = res.notes[-1]
    assert "step 2: a 503 model_unavailable inside the restart window had no Retry-After" in note
    assert "step 1: a 503" not in note and "step 3: a 503" not in note


def test_c19_records_no_retry_after_when_headers_are_unreadable(tmp_path: Path) -> None:
    """An answer whose headers cannot be read counts as a missing Retry-After."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    real = box.http.post

    def post(path: str, json: dict[str, Any]) -> Any:
        out = real(path, json)
        if out.status_code == 503:
            del out.headers
        return out

    box.http.post = post  # type: ignore[method-assign]
    res = run(ctx)
    assert res.status == "FAIL" and "had no Retry-After" in res.notes[-1]


@pytest.mark.parametrize(
    ("value", "ok"),
    [("1", True), ("240", True), ("0240", True), ("0", False), ("241", False),
     (None, False), (" 5", False), ("5s", False), ("１", False), (5, False)],
)  # fmt: skip
def test_retry_after_problem(value: Any, ok: bool) -> None:
    assert (load.retry_after_problem(value) is None) is ok


def test_c19_records_the_managers_adoption_time_per_step(tmp_path: Path) -> None:
    """Each step records the new manager's own `adopted pod <id> (<model>) in <s> s` time
    (docs/phase1-contracts.md §10 "Restart gap"), so the 15 s Retry-After can be checked
    against a measured adoption. Information only: it never changes the verdict."""
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.logs["poolmgr"] = (
        "2026-12-06 10:00:00,000 INFO loom_poolmgr.manager adopted pod other (m) in 9.9 s\n"
        f"2026-12-06 10:00:01,000 INFO loom_poolmgr.manager adopted pod pod1 ({ctx.model})"
        " in 3.4 s\n"
    )
    res = run(ctx)
    assert res.status == "PASS", res.notes
    assert [s["adoption_s"] for s in res.numbers["steps"]] == [3.4, 3.4, 3.4]


def test_c19_adoption_time_is_none_without_the_line(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    Rollover(ctx, k)  # its manager log has no `adopted pod ... in <s> s` line
    res = run(ctx)
    assert res.status == "PASS", res.notes
    assert [s["adoption_s"] for s in res.numbers["steps"]] == [None, None, None]


def test_adoption_seconds_reads_the_last_line_of_the_pod() -> None:
    text = (
        "adopted pod pod1 (m) in 4.0 s\n"
        "adopted pod pod2 (m) in 1.0 s\n"
        "adopted pod pod1 (m) in 3.1 s\n"
        "adopted pod pod1 (m)\n"  # a release before the timing: ignored
    )
    assert load.adoption_seconds(text, "pod1") == 3.1
    assert load.adoption_seconds(text, "pod2") == 1.0
    assert load.adoption_seconds(text, "pod3") is None
    assert load.adoption_seconds("adopted pod pod1 (m)\n", "pod1") is None
