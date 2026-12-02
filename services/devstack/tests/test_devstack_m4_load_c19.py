"""C19, one pod CA rollover against a real pod (docs/phase1-m4-spec.md §4 C19,
docs/runbook-pod-ca.md steps 1-3), on fakes: the three MANUAL steps answered by files,
a light canaried request loop driven by the waits (failures recorded per step with their
cause), the manager's adoption after each restart (no new `serving_pods` row), the pod's
certificate issuer before and after the switch, and B20's trust markers in the gateway's
and the manager's logs, counted, never printed.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from devstack_m4_driver_kit import Kit, make_ctx

from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import NotRun, SessionCtx, with_data

OLD, NEW = "CN=Loom pod CA 2026-11-01", "CN=Loom pod CA 2026-12-07"
DONE = {"done": True, "apply_exit": 0, "gate": True, "poolmgr_started_at": "2026-12-07T12:01Z"}


def data_of(stdin: str) -> Any:
    """`M4_DATA` as `with_data` put it into the piped program."""
    line = next(ln for ln in stdin.splitlines() if ln.startswith("M4_DATA = "))
    return json.loads(ast.literal_eval(line.split(".loads(", 1)[1][:-1]))


class Resp:
    def __init__(self, status: int, code: str | None = None) -> None:
        self.status_code = status
        self._code = code

    def json(self) -> dict[str, Any]:
        return {"error": {"code": self._code, "message": "x"}} if self._code else {}


class FakeHttp:
    """The public gateway: 200, or 503 `model_unavailable` while `gap` > 0 (a manager
    restart). Keeps the prompts it was sent."""

    def __init__(self) -> None:
        self.gap = 0
        self.prompts: list[str] = []

    def post(self, path: str, json: dict[str, Any]) -> Resp:
        assert path == "/chat/completions" and json["max_tokens"] == 4
        self.prompts.append(json["messages"][0]["content"])
        if self.gap > 0:
            self.gap -= 1
            return Resp(503, "model_unavailable")
        return Resp(200)


class Rollover:
    """The box during C19: answers each MANUAL step `answer_after` s after it starts (and
    opens a restart gap of 2 requests at half that), serves the pod's certificate from the
    signing CA, and the docker logs."""

    def __init__(self, ctx: SessionCtx, k: Kit, *, answer_after: float = 10.0) -> None:
        self.ctx, self.k = ctx, k
        self.answers: dict[int, dict[str, Any] | None] = {n: dict(DONE) for n in (1, 2, 3)}
        self.on_answer: dict[int, Callable[[], None]] = {}
        self.switched = False
        self.issuer_after_switch = NEW
        self.logs = {"gateway": "upstream attempt ok\n", "poolmgr": "adopting pod pod1\n"}
        self.ps = 0
        self.http = FakeHttp()
        ctx.http = self.http
        seen: dict[int, float] = {}
        gapped: set[int] = set()

        def hook(t: float) -> None:
            for n, doc in self.answers.items():
                started = any(m["name"] == f"c19-step{n}" for m in ctx.report.manual)
                if not started or doc is None or (n in seen and seen[n] < 0):
                    continue
                seen.setdefault(n, t)
                if t - seen[n] >= answer_after / 2 and n not in gapped:
                    gapped.add(n)
                    self.http.gap = 2
                if t - seen[n] >= answer_after:
                    if n == 2:
                        self.switched = True
                    if n in self.on_answer:
                        self.on_answer[n]()
                    path = ctx.manual_path(f"c19-step{n}")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(doc))
                    seen[n] = -1.0

        k.clock.on_sleep.append(hook)
        k.runner.scripts["pod-cert"] = self.cert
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
            return inner(argv, stdin, timeout)

        ctx.poolmgr.runner = runner

    def cert(self, args: list[str], stdin: str) -> str:
        assert args == ["pod-cert"] and data_of(stdin) == {
            "host": "198.51.100.7", "port": 40001, "server_name": "pod1",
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


def ready(tmp_path: Path) -> tuple[SessionCtx, Kit]:
    ctx, k = make_ctx(tmp_path, phase="8b")
    k.platform.add_row("pod1", ready=True, public_ip="198.51.100.7", proxy_port=40001)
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
    assert all(s["new_rows"] == 0 and s["adopted_after_s"] == 0 for s in n["steps"])
    assert n["steps"][1]["cert"]["issuer"] == NEW == n["steps"][1]["cert"]["signer"]
    assert n["steps"][0]["answer"] == DONE
    reqs = n["requests"]
    assert set(reqs) == {"0", "1", "2", "3", "4"}
    assert reqs["0"] == {"sent": 1, "ok": 1, "failed": 0, "causes": {}}
    for step in ("1", "2", "3"):
        assert reqs[step]["failed"] == 2 and reqs[step]["sent"] >= 4
        assert reqs[step]["causes"] == {"manager restart gap (503 model_unavailable)": 2}
    assert all(f["status"] == 503 and f["step"] in (1, 2, 3) for f in n["failures"])
    assert n["trust_failures"]["gateway"] == dict.fromkeys(load.TRUST_MARKERS, 0)
    # Every loop prompt carries a fresh canary registered for C12.
    assert len(box.http.prompts) == sum(r["sent"] for r in reqs.values())
    assert all(p.split()[0] in ctx.report.canaries for p in box.http.prompts)
    assert len(set(box.http.prompts)) == len(box.http.prompts)
    # The manager's container was looked up again after each recreating apply.
    assert box.ps >= 3 + 2


def test_c19_fails_on_a_trust_marker_in_the_gateway_log(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.logs["gateway"] = "upstream attempt failed: [SSL: CERTIFICATE_VERIFY_FAILED] ...\n"
    res = run(ctx)
    assert res.status == "FAIL" and "trust failures in the gateway log" in res.notes[-1]
    assert res.numbers["trust_failures"]["gateway"]["CERTIFICATE_VERIFY_FAILED"] == 1
    assert "SSL" not in json.dumps(res.numbers)  # counts only, never the line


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


def test_c19_stops_at_a_failed_apply(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.answers[1] = {"done": False, "apply_exit": 2, "gate": False}
    res = run(ctx)
    assert res.status == "FAIL" and "step 1 (add): not done (apply exit 2)" in res.notes[-1]
    assert [s["step"] for s in res.numbers["steps"]] == [1]
    assert not any(m["name"] == "c19-step2" for m in ctx.report.manual)


def test_c19_fails_when_the_pod_is_not_adopted(tmp_path: Path) -> None:
    ctx, k = ready(tmp_path)
    box = Rollover(ctx, k)
    box.on_answer[1] = lambda: k.platform.pools.update({ctx.model: {"state": "cold"}})
    box.on_answer[2] = lambda: k.platform.set_ready(ctx.model, "pod1")
    res = run(ctx)
    assert res.status == "FAIL" and "step 1: the pod was not ready again" in res.notes[-1]
    assert res.numbers["steps"][0]["adopted_after_s"] is None


def test_piped_scripts_compile() -> None:
    for src in (load.POD_CERT_SRC, load.ENGINE_METRICS_SRC, load.TCP_CONNECT_SRC):
        compile(with_data(src, {}), "s", "exec")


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
