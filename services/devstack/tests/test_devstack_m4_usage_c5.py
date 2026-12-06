"""C5a and C5b (docs/phase1-m4-spec.md §4, §9 Q4, P15): a client that hangs up, and a
slow reader the gateway cuts (`client_too_slow`), are billed what the gateway received;
the unbilled residual stays within R; C5b leaves the next session's gate in
`ctx.shared["c5b"]`. Offline, on `test_devstack_m4_usage_fakes`."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_devstack_m4_usage_fakes import (
    KEY,
    Env,
    assert_no_secret_in_docker,
    chunk,
    sse_response,
    usage_ctx,
)

from loom_devstack import m4_items_usage as usage
from loom_devstack.acceptance import AcceptanceError, ItemResult

PROMPT = 30


def route_abort(
    env: Env,
    *,
    chunks: int,
    billed: int,
    generated: int,
    status: str = "aborted",
    row_at: float | None = 0.5,
    reason: str = "client_gone",
    unforwarded: float = 0,
    pad: str = "",
) -> list[str]:
    """One stream of `chunks` content chunks; the engine made `generated` tokens; its row
    bills `billed` (visible at clock `row_at`, never when None); the gateway's `reason`
    counter goes up by one. Returns the request ids, filled as requests come."""
    ids: list[str] = []

    def route(body: dict[str, Any]) -> httpx.Response:
        rid = env.gw.rid()
        ids.append(rid)
        env.engine.serve(PROMPT, generated)
        if row_at is not None:
            env.db.add(
                rid,
                model=env.model,
                prompt=PROMPT,
                completion=billed,
                status=status,
                visible_at=row_at,
            )
        env.gw.bump(usage.ABORTS, model=env.model, reason=reason)
        if unforwarded:
            env.gw.bump(usage.UNFORWARDED, unforwarded, model=env.model)
        events: list[dict[str, Any] | str] = [
            chunk(f"{i}{pad}", prompt=PROMPT, completion=i + 1) for i in range(chunks)
        ]
        events.append("[DONE]")
        return sse_response(rid, events)

    env.gw.route = route
    return ids


# ---------------------------------------------------------------------------- C5a


def test_c5a_passes_within_the_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_abort(env, chunks=40, billed=12, generated=14)
    res = ItemResult("c5a", "C5a")
    usage.c5a(env.ctx, res)
    n = res.numbers
    assert n["client_completion_tokens"] == 10
    assert n["billed_completion_tokens"] == 12
    assert n["engine_generation_delta"] == 14
    assert n["engine_prompt_delta"] == n["billed_prompt_tokens"] == PROMPT
    assert n["residual_tokens"] == 2
    assert n["residual_bound_tokens"] == 501  # the fake clock: TPOT 0, floored at 1 ms
    assert n["client_gone"] == 1
    (body,) = env.gw.requests
    assert body["min_tokens"] == 100 and body["max_tokens"] == 400 and body["stream"]
    assert body["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
    assert body["messages"][0]["content"].split()[0] in env.ctx.report.canaries
    assert env.gw.auth == [f"Bearer {KEY}"]
    assert_no_secret_in_docker(env)


@pytest.mark.parametrize(
    ("billed", "generated", "match"),
    [
        (12, 12 + 502, "not billed, over R = 501"),
        (9, 14, "billed 9 < the client saw 10"),
        (20, 14, "billed 20 > the engine's generation delta 14"),
    ],
)
def test_c5a_fails_outside_the_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, billed: int, generated: int, match: str
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_abort(env, chunks=40, billed=billed, generated=generated)
    with pytest.raises(AcceptanceError, match=match):
        usage.c5a(env.ctx, ItemResult("c5a", "C5a"))


def test_c5a_fails_on_a_completed_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_abort(env, chunks=40, billed=40, generated=40, status="ok")
    with pytest.raises(AcceptanceError, match="status ok, not aborted"):
        usage.c5a(env.ctx, ItemResult("c5a", "C5a"))


def test_c5a_fails_on_a_stream_shorter_than_ten_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_abort(env, chunks=6, billed=6, generated=6)
    with pytest.raises(AcceptanceError, match="after 6 content chunks"):
        usage.c5a(env.ctx, ItemResult("c5a", "C5a"))


def test_c5a_waits_for_the_engine_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_abort(env, chunks=40, billed=12, generated=14)
    clock = env.kit.clock
    env.engine.running = 1

    def finish(t: float) -> None:
        if t >= 3:
            env.engine.running = 0

    clock.on_sleep.append(finish)
    res = ItemResult("c5a", "C5a")
    usage.c5a(env.ctx, res)
    assert res.numbers["engine_idle_after_s"] >= 2.5


# ---------------------------------------------------------------------------- C5b


def slow_setup(env: Env, monkeypatch: pytest.MonkeyPatch, logs: str | None) -> None:
    """The slow reader's client on the fake gateway; the gateway's log through docker."""
    clients: list[httpx.Client] = []

    def client(ctx: Any) -> httpx.Client:
        c = httpx.Client(
            base_url=str(env.ctx.http.base_url),
            headers={"Authorization": f"Bearer {KEY}"},
            transport=httpx.MockTransport(env.gw.handle),
        )
        clients.append(c)
        return c

    monkeypatch.setattr(usage, "slow_reader_client", client)
    inner = env.kit.runner

    def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        argv = list(argv)
        if argv[1] == "logs":
            inner.calls.append(argv)
            inner.stdins.append(stdin)
            if logs is None:
                return 1, "", "no such container"
            return 0, logs, ""
        return inner(argv, stdin, timeout)

    env.ctx.poolmgr.runner = runner


def cut_line(rid: str, received: int) -> str:
    return json.dumps(
        {
            "ts": "2026-12-07T12:00:05Z",
            "level": "WARNING",
            "msg": usage.CUT_LOG_MSG,
            "request_id": rid,
            "model": "qwen3-8b",
            "received_bytes": received,
            "backlog_bytes": 262_100,
            "completion_tokens_received": 300,
        }
    )


def test_c5b_passes_and_records_the_gate_from_the_gateway_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    rid = "00000000-0000-4000-8000-000000000001"
    slow_setup(env, monkeypatch, logs=f"other line\n{cut_line(rid, 470_000)}\n")
    route_abort(
        env,
        chunks=60,
        billed=300,
        generated=302,
        row_at=7.0,
        reason="client_too_slow",
        unforwarded=290,
        pad="x" * 1000,
    )
    res = ItemResult("c5b", "C5b")
    usage.c5b(env.ctx, res)
    gate = env.ctx.shared["c5b"]
    assert gate["cut_fired"] is True and gate["measured"] is True
    assert gate["bytes_at_cut"] == 470_000 and gate["bytes_source"] == "gateway_log"
    assert gate["billed_completion_tokens"] == 300
    assert abs(gate["estimate_bytes"] - 300 * gate["mean_chunk_bytes"]) <= 300
    assert gate["mean_chunk_bytes"] > 1000
    n = res.numbers
    assert n["client_too_slow"] == 1 and n["unforwarded_tokens"] == 290
    assert n["residual_tokens"] == 2 and n["billed_completion_tokens"] == 300
    assert n["cut_after_s"] >= 7.0  # the row came while the driver stayed connected
    assert n["gateway_backlog_bytes"] == 262_100
    (body,) = env.gw.requests
    assert body["min_tokens"] == body["max_tokens"] == 8000
    assert body["logprobs"] is True and body["top_logprobs"] == 20
    assert "n" not in body  # one choice
    logs_calls = [c for c in env.kit.runner.calls if c[1] == "logs"]
    assert len(logs_calls) == 1 and logs_calls[0][2] == "--since"
    assert_no_secret_in_docker(env)


@pytest.mark.parametrize("logs", [None, "other line\n"])
def test_c5b_fails_without_the_log_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logs: str | None
) -> None:
    """No `stream cut` line (the log unreadable, or the line absent) after the re-reads:
    the bytes at the cut were not measured, so C5b fails. The old rule passed on the
    estimate (billed x mean chunk bytes)."""
    env = usage_ctx(tmp_path, monkeypatch)
    slow_setup(env, monkeypatch, logs=logs)
    route_abort(
        env, chunks=60, billed=300, generated=302, reason="client_too_slow", unforwarded=290
    )
    res = ItemResult("c5b", "C5b")
    with pytest.raises(AcceptanceError, match="bytes at the cut were not measured"):
        usage.c5b(env.ctx, res)
    gate = env.ctx.shared["c5b"]
    assert gate["cut_fired"] is True and gate["bytes_source"] == "estimate"
    reads = [c for c in env.kit.runner.calls if c[1] == "logs"]
    assert len(reads) == usage.C5B_LOG_READS  # read again, never a re-run
    assert any("never the gate" in n for n in res.notes)


def test_c5b_fails_on_a_cut_at_6_mb_or_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rehearsal's own C5b fails on a late cut (the old item passed it and only the
    gate read the size)."""
    env = usage_ctx(tmp_path, monkeypatch)
    rid = "00000000-0000-4000-8000-000000000001"
    slow_setup(env, monkeypatch, logs=f"{cut_line(rid, 7_000_000)}\n")
    route_abort(
        env,
        chunks=60,
        billed=300,
        generated=302,
        row_at=7.0,
        reason="client_too_slow",
        unforwarded=290,
        pad="x" * 1000,
    )
    with pytest.raises(AcceptanceError, match="not under 6 MB"):
        usage.c5b(env.ctx, ItemResult("c5b", "C5b"))
    assert env.ctx.shared["c5b"]["bytes_at_cut"] == 7_000_000


def test_c5b_fails_and_says_so_in_the_gate_when_never_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    slow_setup(env, monkeypatch, logs="")
    route_abort(env, chunks=60, billed=0, generated=0, row_at=None, reason="client_gone")
    res = ItemResult("c5b", "C5b")
    with pytest.raises(AcceptanceError, match="never cut"):
        usage.c5b(env.ctx, res)
    # Measured, and failed: the paid sessions stay refused until C5b is re-planned (§9 Q11).
    assert env.ctx.shared["c5b"]["cut_fired"] is False
    assert env.ctx.shared["c5b"]["measured"] is True
    assert env.kit.clock.t >= usage.C5B_CUT_WAIT_MIN_S


def test_c5b_fails_when_the_gateway_hung_up_instead_of_cutting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    slow_setup(env, monkeypatch, logs="")
    route_abort(env, chunks=60, billed=300, generated=302, reason="client_gone", unforwarded=290)
    with pytest.raises(AcceptanceError, match="client_too_slow went up by 0"):
        usage.c5b(env.ctx, ItemResult("c5b", "C5b"))
    assert env.ctx.shared["c5b"]["cut_fired"] is False


def test_c5b_fails_when_the_stream_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    slow_setup(env, monkeypatch, logs="")
    route_abort(env, chunks=60, billed=8000, generated=8000, status="ok", reason="none")
    with pytest.raises(AcceptanceError, match="completed while the driver read nothing"):
        usage.c5b(env.ctx, ItemResult("c5b", "C5b"))
    assert env.ctx.shared["c5b"]["cut_fired"] is False
    assert env.ctx.shared["c5b"]["measured"] is True


def test_c5b_that_fails_before_its_outcome_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream shorter than 10 content chunks says nothing about the cut: the gate
    record stays unmeasured, so the rehearsal does not pass (`check_rehearsal`)."""
    env = usage_ctx(tmp_path, monkeypatch)
    slow_setup(env, monkeypatch, logs="")
    route_abort(env, chunks=5, billed=5, generated=5, status="ok", reason="none")
    with pytest.raises(AcceptanceError, match="ended after"):
        usage.c5b(env.ctx, ItemResult("c5b", "C5b"))
    assert not env.ctx.shared["c5b"].get("measured")
