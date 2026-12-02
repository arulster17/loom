"""C4 (docs/phase1-m4-spec.md §4): usage equals the engine's tokens over a counter window
around C1, the repeated prompt's cached tokens and price, and no other org in the window.
Offline, on `test_devstack_m4_usage_fakes`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from test_devstack_m4_usage_fakes import (
    OTHER_ORG,
    PRICE_VERSION,
    Env,
    assert_no_secret_in_docker,
    chunk,
    sse_response,
    usage_ctx,
)

from loom_devstack import m4_items_usage as usage
from loom_devstack.acceptance import AcceptanceError, Call, ItemResult
from loom_platform.pricing import Price, cost_micros

PROMPT = 120  # the repeated prompt's tokens
CACHED = 112  # whole 16-token blocks of it
COMPLETION = 16


def route_c4(env: Env, *, cached: int = CACHED, missing_usage: int = 0) -> None:
    """C4's own two requests: the repeated prompt streamed (every chunk with usage unless
    `missing_usage`), then not streamed with `cached` tokens from the prefix cache."""

    def route(body: dict[str, Any]) -> httpx.Response:
        rid = env.gw.rid()
        env.engine.serve(PROMPT, COMPLETION)
        if body.get("stream"):
            events: list[dict[str, Any] | str] = [
                chunk(
                    f"w{i}",
                    prompt=PROMPT,
                    completion=i + 1,
                    usage_=i >= missing_usage,
                )
                for i in range(COMPLETION)
            ]
            events.append(
                {"choices": [], "usage": {"prompt_tokens": PROMPT, "completion_tokens": 16}}
            )
            events.append("[DONE]")
            env.db.add(rid, model=env.model, prompt=PROMPT, completion=COMPLETION)
            return sse_response(rid, events)
        row = env.db.add(rid, model=env.model, prompt=PROMPT, completion=COMPLETION, cached=cached)
        return httpx.Response(
            200,
            headers={"x-loom-request-id": rid, "x-loom-cost-micros": str(row["cost_micros"])},
            json={
                "choices": [{"index": 0, "message": {"content": "croissants"}}],
                "usage": {
                    "prompt_tokens": PROMPT,
                    "completion_tokens": COMPLETION,
                    "prompt_tokens_details": {"cached_tokens": cached},
                    "cost_micros": row["cost_micros"],
                },
            },
        )

    env.gw.route = route


def c1_calls(env: Env, *, completions_with_usage: int = 24) -> list[Call]:
    """C1's four calls, served between c4_open and c4_close, and the per-chunk usage it
    saw on its two streams (`ctx.shared["c1_stream_usage"]`, as `m4_items_tls.c1` writes
    it): every one of the 24 content chunks of each carries usage unless
    `completions_with_usage` says fewer on the `/v1/completions` stream."""
    calls = []
    for p, c in ((30, 24), (31, 24), (25, 16), (29, 20)):
        row = env.complete(p, c)
        calls.append(Call(row["id"], env.model, p, c, 0, row["cost_micros"], "text"))
    env.ctx.shared["c1_stream_usage"] = {
        "completions_stream": {
            "chunks": 25,
            "choice_chunks": 24,
            "choice_chunks_with_usage": completions_with_usage,
        },
        "chat_stream": {"chunks": 17, "choice_chunks": 16, "choice_chunks_with_usage": 16},
    }
    return calls


def window(env: Env, *, calls: bool = True) -> ItemResult:
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    if calls:
        env.ctx.shared["c1_calls"] = c1_calls(env)
    usage.c4_close(env.ctx, res, state)
    return res


def test_c4_passes_when_usage_equals_the_counter_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = window(env)
    n = res.numbers
    assert n["replica"] == "pod1"
    assert n["c1_calls"] == 4
    assert n["prompt_delta"] == 30 + 31 + 25 + 29 + 2 * PROMPT == n["usage_prompt_tokens"]
    assert n["generation_delta"] == 24 + 24 + 16 + 20 + 2 * COMPLETION
    assert n["usage_completion_tokens"] == n["generation_delta"]
    assert n["requests"] == 6 and n["other_orgs_rows"] == 0
    assert n["cached_tokens"] == CACHED == n["cached_prompt_tokens_billed"]
    price = Price.from_version(PRICE_VERSION)
    assert n["repeated_cost_micros"] == cost_micros(price, PROMPT, COMPLETION, CACHED)
    assert n["repeated_cost_uncached_micros"] == cost_micros(price, PROMPT, COMPLETION, 0)
    assert n["repeated_cost_micros"] < n["repeated_cost_uncached_micros"]
    assert n["streamed_chunks_without_usage"] == 0
    assert res.notes == []
    # The repeated prompt: the same text twice, a canary first, the second not streamed.
    first, second = env.gw.requests
    assert first["messages"] == second["messages"] and first["stream"] and "stream" not in second
    text = first["messages"][0]["content"]
    assert text.startswith("m4canary") and text.split()[0] in env.ctx.report.canaries
    assert len(text) > 4 * 64
    assert_no_secret_in_docker(env)


def test_c4_fails_on_an_unbilled_engine_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    env.ctx.shared["c1_calls"] = c1_calls(env)
    env.engine.generation += 1  # one token the engine made that no row bills
    with pytest.raises(AcceptanceError, match=r"completion tokens .* != the engine's generation"):
        usage.c4_close(env.ctx, res, state)
    assert res.numbers["generation_delta"] == res.numbers["usage_completion_tokens"] + 1


def test_c4_fails_on_another_org_s_usage_in_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    env.ctx.shared["c1_calls"] = c1_calls(env)
    env.db.add("other-1", model=env.model, prompt=5, completion=5, org=OTHER_ORG)
    env.engine.serve(5, 5)
    with pytest.raises(AcceptanceError, match="another org"):
        usage.c4_close(env.ctx, res, state)
    assert res.numbers["other_orgs_rows"] == 1


def test_c4_counts_a_tenant_request_it_did_not_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    env.ctx.shared["c1_calls"] = c1_calls(env)
    env.complete(7, 3)  # e.g. a trickle request: counted, and noted
    usage.c4_close(env.ctx, res, state)
    assert res.numbers["requests"] == 7
    assert any("not sent by C1/C4" in n for n in res.notes)


@pytest.mark.parametrize(
    ("cached", "missing", "match"),
    [
        (0, 0, "cached_tokens is 0"),
        (CACHED, 2, "2 streamed chunk"),
    ],
)
def test_c4_fails_without_a_cache_hit_or_per_chunk_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: int, missing: int, match: str
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env, cached=cached, missing_usage=missing)
    with pytest.raises(AcceptanceError, match=match):
        window(env)


def test_c4_fails_without_per_chunk_usage_on_c1s_completions_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§4 C4: every streamed chunk carries usage, on `/v1/completions` as on chat; C4's
    own stream is chat only, so C1's completions stream is the one check of that path."""
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    env.ctx.shared["c1_calls"] = c1_calls(env, completions_with_usage=0)
    with pytest.raises(AcceptanceError, match=r"C1's streamed chunks without usage.*completions"):
        usage.c4_close(env.ctx, res, state)
    assert res.numbers["c1_stream_usage"]["completions_stream"]["choice_chunks_with_usage"] == 0


def test_c4_fails_when_c1_recorded_no_stream_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    env.ctx.shared["c1_calls"] = c1_calls(env)
    del env.ctx.shared["c1_stream_usage"]
    with pytest.raises(AcceptanceError, match="no per-chunk usage"):
        usage.c4_close(env.ctx, res, state)


def test_c4_fails_when_a_row_differs_from_what_c1_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    calls = c1_calls(env)
    calls[0].completion_tokens += 1  # the client saw one more than the row bills
    env.ctx.shared["c1_calls"] = calls
    with pytest.raises(AcceptanceError, match="usage_events"):
        usage.c4_close(env.ctx, res, state)


def test_c4_waits_for_rows_and_the_ledger_on_the_session_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    res = ItemResult("c4", "C4")
    state = usage.c4_open(env.ctx, res)
    calls = c1_calls(env)
    env.ctx.shared["c1_calls"] = calls
    late = calls[1].request_id
    env.db.visible_at[late] = 20.0  # the billing worker writes it 20 s later
    env.db.events[calls[2].request_id]["ledger_transaction_id"] = None
    clock = env.kit.clock

    def post(t: float) -> None:  # the per-minute batch
        if t >= 60:
            env.db.events[calls[2].request_id]["ledger_transaction_id"] = "tx-2"

    clock.on_sleep.append(post)
    usage.c4_close(env.ctx, res, state)
    assert clock.t >= 60
    assert res.numbers["posted_after_s"] >= 40


def test_c4_open_needs_a_ready_replica(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    env.kit.platform.pools.clear()
    with pytest.raises(AcceptanceError, match="no ready replica"):
        usage.c4_open(env.ctx, ItemResult("c4", "C4"))
    assert env.engine.reads == 0


def test_c4_runs_as_the_driver_s_window_around_c1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through `m4_acceptance.run_window`: c4_open before C1, c4_close after it with what
    c4_open returned; C1's calls reach C4 through `ctx.shared["c1_calls"]`."""
    from loom_devstack import m4_acceptance as m4

    env = usage_ctx(tmp_path, monkeypatch)
    route_c4(env)
    order: list[str] = []

    def c1(ctx: Any, res: ItemResult) -> None:
        order.append("c1")
        ctx.shared["c1_calls"] = c1_calls(env)

    def opened(ctx: Any, res: ItemResult) -> Any:
        order.append("open")
        return usage.c4_open(ctx, res)

    def closed(ctx: Any, res: ItemResult, state: Any) -> None:
        order.append("close")
        usage.c4_close(ctx, res, state)

    table = m4.default_table()
    table.items["c1"] = c1
    table.c4_open, table.c4_close = opened, closed
    env.ctx.args.selected = ("c0", "c7", "c1", "c4", "c18")
    step = next(s for s in m4.STEPS["8b"] if s.key == "c4")
    m4.run_window(env.ctx, step, table)
    assert order == ["open", "c1", "close"]
    got = {i.item: i for i in env.ctx.report.items}
    assert got["c1"].status == "PASS"
    assert got["c4"].status == "PASS", got["c4"].notes
    assert got["c4"].numbers["requests"] == 6
