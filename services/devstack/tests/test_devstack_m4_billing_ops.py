"""`m4_billing_ops`, the script `loom-m4-acceptance` pipes into the poolmgr container for
C0's and C18's settled balance (docs/phase1-m4-spec.md §4, §9 Q14), run here as the
container runs it (`python -` with `M4_DATA` in the program text) through the real
`RunpodApi` behind `httpx.MockTransport`. No network, no RunPod; the key never reaches
stdout, and RunPod's numbers keep their exact text.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from loom_bench.providers import runpod_api
from loom_devstack.m4_session import with_data

SOURCE = (Path(__file__).parents[1] / "src/loom_devstack/m4_billing_ops.py").read_text(
    encoding="utf-8"
)
KEY = "rpa_TESTKEY0123456789abcdefghijklmnopqrstuvwxyzABCD"
# Answers as RunPod gave them on 2026-12-09 (evidence/8b-1/balance-c0.txt), cut short.
GRAPHQL_TEXT = '{"data":{"myself":{"clientBalance":48.7943445666,"currentSpendPerHr":0}}}'
PODS_TEXT = (
    '{"metadata":{"query":{"bucketSize":"hour","endTime":"2026-12-09T01:00:00Z",'
    '"startTime":"2026-11-09T00:00:00Z"},"recordCount":1,"totals":{"cpuAmount":0,'
    '"diskAmount":0.007407407276332378,"gpuAmount":0.8145588114857674,'
    '"totalAmount":0.8219662187620997},"uniquePodCount":1},"records":[{"cpuAmount":0,'
    '"diskAmount":0.007407407276332378,"diskSpaceBilledGb":80,"endTime":"2026-12-05T14:00:00Z",'
    '"gpuAmount":0.8145588114857674,"podId":"m9lsjoj0aik954","startTime":"2026-12-05T13:00:00Z",'
    '"timeBilledMs":2690286,"totalAmount":0.8219662187620997}]}'
)


def run_ops(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> str:
    monkeypatch.setattr(sys, "argv", ["-", *argv])
    program = with_data(SOURCE, None)
    capsys.readouterr()
    exec(compile(program, "<m4_billing_ops>", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out


def wire(monkeypatch: pytest.MonkeyPatch, graphql: str = GRAPHQL_TEXT) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/graphql":
            return httpx.Response(200, text=graphql)
        if request.url.path == "/v2/billing/pods":
            return httpx.Response(200, text=PODS_TEXT)
        return httpx.Response(404, json={"detail": "The requested path was not found."})

    real = runpod_api.RunpodApi

    def build(*a: Any, **kw: Any) -> Any:
        return real(*a, transport=httpx.MockTransport(handler), sleep=lambda s: None, **kw)

    monkeypatch.setattr(runpod_api, "RunpodApi", build)
    monkeypatch.setenv("RUNPOD_API_KEY", KEY)
    return seen


def test_billing_read_prints_the_balance_and_the_bill_exactly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire(monkeypatch)
    out = run_ops(monkeypatch, capsys, ["billing-read"])
    assert KEY not in out
    got = json.loads(out.strip().splitlines()[-1])
    assert got["balance"] == "48.7943445666"  # the digits RunPod sent, never a float
    rec = got["billing_pods"]["records"][0]
    assert rec["gpuAmount"] == "0.8145588114857674" and rec["cpuAmount"] == 0
    assert got["billing_pods"]["metadata"]["recordCount"] == 1
    assert [r.url.path for r in seen] == ["/graphql", "/v2/billing/pods"]
    assert seen[1].url.params["bucketSize"] == "hour"
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in seen)


def test_billing_read_fails_on_graphql_errors_and_without_the_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wire(monkeypatch, graphql='{"errors":[{"message":"bad"}]}')
    with pytest.raises(SystemExit, match="graphql"):
        run_ops(monkeypatch, capsys, ["billing-read"])
    monkeypatch.delenv("RUNPOD_API_KEY")
    with pytest.raises(SystemExit, match="RUNPOD_API_KEY is not set"):
        run_ops(monkeypatch, capsys, ["billing-read"])
    with pytest.raises(SystemExit, match="unknown command"):
        run_ops(monkeypatch, capsys, ["balance"])
