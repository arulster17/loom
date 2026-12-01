"""Helpers of M1 acceptance item a's abort checks (`loom_devstack.acceptance`), after the
user's M4 decision Q4 (streams billed what the gateway received, docs/phase1-contracts.md
§9 "Stream reading"): the client's time per token, the unbilled-residual bound, and the
labelled gateway metric read. No stack needed."""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from loom_devstack import acceptance as acc
from loom_gateway.logs import JsonFormatter

METRICS = """\
# HELP loom_gateway_stream_aborts_total Streams that ended early
# TYPE loom_gateway_stream_aborts_total counter
loom_gateway_stream_aborts_total{model="qwen3-8b",reason="client_gone"} 2.0
loom_gateway_stream_aborts_total{model="qwen3-8b",reason="client_too_slow"} 1.0
loom_gateway_stream_aborts_total{model="qwen3-8b-fp8",reason="client_too_slow"} 7.0
loom_gateway_unforwarded_completion_tokens_total{model="qwen3-8b"} 4321.0
loom_gateway_stream_backlog_bytes 0.0
"""


def test_mean_interval() -> None:
    assert acc.mean_interval([]) == 0.0
    assert acc.mean_interval([5.0]) == 0.0
    assert acc.mean_interval([1.0, 1.01, 1.02, 1.03]) == pytest.approx(0.01)


@pytest.mark.parametrize(
    ("tpot", "n", "bound"),
    [
        (0.006, 1, 85),  # the local mock: ceil(0.5 / 0.006) + 1
        (0.033, 1, 17),  # a 70B at about 30 tokens/s
        (0.5, 1, 2),
        (0.006, 4, 4 * 84 + 1),
        (0.0, 1, 501),  # chunks that arrived together: tpot floored at 1 ms
    ],
)
def test_residual_bound(tpot: float, n: int, bound: int) -> None:
    assert acc.residual_bound(tpot, n) == bound


def test_engine_prompt_tokens_counts_the_prompt_once_per_choice() -> None:
    """Part 1b's 8-choice stream: billed the prompt once (31 tokens), the engine counted
    it per sequence (248), CI run 46742437097's `prompt 31 != engine 248`."""
    assert acc.engine_prompt_tokens(31) == 31
    assert acc.engine_prompt_tokens(31, acc.SLOW_READER_CHOICES) == 248


def test_sample_matches_the_exact_label_set(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kw: Any) -> httpx.Response:
        assert url == "http://gw:9100/metrics"
        return httpx.Response(200, text=METRICS)

    monkeypatch.setattr(acc.httpx, "get", fake_get)
    run = SimpleNamespace(stack=SimpleNamespace(gateway_metrics="http://gw:9100/metrics"))
    sample = acc.Acceptance.sample
    name = "loom_gateway_stream_aborts_total"
    assert sample(run, name, {"model": "qwen3-8b", "reason": "client_too_slow"}) == 1.0  # type: ignore[arg-type]
    assert sample(run, name, {"model": "qwen3-8b", "reason": "client_gone"}) == 2.0  # type: ignore[arg-type]
    assert sample(run, name, {"model": "qwen3-8b", "reason": "shutdown"}) == 0.0  # type: ignore[arg-type]
    assert sample(run, name, {"model": "qwen3-8b"}) == 0.0  # type: ignore[arg-type]
    unforwarded = "loom_gateway_unforwarded_completion_tokens_total"
    assert sample(run, unforwarded, {"model": "qwen3-8b"}) == 4321.0  # type: ignore[arg-type]


def _cut_line(request_id: str, **fields: Any) -> str:
    """A cut line as the gateway writes it (its JSON formatter, `_log_cut`'s fields). The
    record's time is fixed: the formatter writes it as `ts`, so two calls a millisecond
    apart would otherwise give two different lines."""
    record = logging.LogRecord(
        "loom_gateway.request", logging.WARNING, "proxy.py", 1, acc.CUT_LOG_MSG, None, None
    )
    record.created = 1_764_615_600.0  # 2025-12-01T19:00:00Z
    record.fields = {  # type: ignore[attr-defined]
        "request_id": request_id,
        "model": "qwen3-8b",
        "received_bytes": 270_000,
        "backlog_bytes": 263_000,
        "completion_tokens_received": 150,
        **fields,
    }
    return JsonFormatter().format(record)


def test_cut_log_fields_finds_this_request_s_cut() -> None:
    rid = "5b0c8f7e-0000-4000-8000-000000000001"
    other = "5b0c8f7e-0000-4000-8000-000000000002"
    mine = _cut_line(rid)
    logs = "\n".join(
        [
            "not json, " + acc.CUT_LOG_MSG + " " + rid,
            _cut_line(other, received_bytes=1),
            json.dumps({"msg": "request done", "request_id": rid}),
            mine,
            "",
        ]
    )
    fields = acc.cut_log_fields(logs, rid)
    assert fields is not None
    assert fields["received_bytes"] == 270_000
    assert fields["backlog_bytes"] == 263_000
    assert fields["completion_tokens_received"] == 150
    without = logs.replace(mine, "")
    assert without != logs
    assert acc.cut_log_fields(without, rid) is None


def test_cut_log_message_and_fields_match_the_gateway() -> None:
    """The gateway's `_log_cut` logs the message and fields the driver reads (read as
    text: importing loom_gateway.proxy needs fcntl)."""
    spec = importlib.util.find_spec("loom_gateway")
    assert spec is not None and spec.submodule_search_locations
    source = (Path(next(iter(spec.submodule_search_locations))) / "proxy.py").read_text(
        encoding="utf-8"
    )
    assert f'"{acc.CUT_LOG_MSG}"' in source
    for name in ("received_bytes", "backlog_bytes", "completion_tokens_received"):
        assert f'"{name}"' in source
