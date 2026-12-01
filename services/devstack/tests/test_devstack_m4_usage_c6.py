"""C6 (docs/phase1-m4-spec.md §4): the pod terminated mid-stream through
`m4_pod_ops terminate` in the poolmgr container; billed the last usage the client saw;
the manager's detection within 105 s (`terminated_by` runpod, `pod_lost`); on the 8B a
503 and a replacement (`ctx.shared["c6_replacement"]`, `loom-poolmgr reset`), on the 70B
no new pod and `loom-poolmgr stop`. Offline, on `test_devstack_m4_usage_fakes`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from devstack_m4_driver_kit import PRICE_8B
from test_devstack_m4_usage_fakes import (
    Env,
    assert_no_secret_in_docker,
    chunk,
    sse_response,
    usage_ctx,
)

from loom_devstack import m4_items_usage as usage
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import NotRun, Trickle

PROMPT = 40
SENT = 14  # content chunks the client gets before the upstream_lost chunk


class Box:
    """The pod's end as the fakes see it: the kill, the manager's detection `detect_s`
    later (as `terminated_by`, `failure`), and on the 8B the replacement."""

    def __init__(
        self,
        env: Env,
        *,
        detect_s: float = 40,
        by: str = "runpod",
        failure: str | None = "pod_lost",
    ) -> None:
        self.env = env
        self.detect_s = detect_s
        self.by = by
        self.failure = failure
        self.killed_at: float | None = None
        self.woken_at: float | None = None
        self.order: list[str] = []
        env.kit.runner.scripts["terminate"] = self.terminate
        env.kit.clock.on_sleep.append(self.tick)
        env.kit.runner.cli_hooks.insert(0, self.cli)

    def terminate(self, args: list[str], stdin: str) -> str:
        assert args == ["terminate", "pod1"]
        self.order.append("terminate")
        self.killed_at = self.env.kit.clock.t
        return '{"terminated": "pod1"}\n'

    def cli(self, argv: list[str]) -> None:
        self.order.append(argv[0])

    def tick(self, t: float) -> None:
        p, clock, model = self.env.kit.platform, self.env.kit.clock, self.env.model
        if self.killed_at is not None and t >= self.killed_at + self.detect_s:
            row = next(r for r in p.rows if r.pod_id == "pod1")
            if row.state != "terminated":
                p.update(
                    "pod1",
                    state="terminated",
                    terminated_at=clock.now(),
                    terminated_by=self.by,
                    failure=self.failure,
                )
                p.pools[model] = {"state": "cold", "replicas": []}
        if self.woken_at is not None:
            if t >= self.woken_at + 5 and not any(r.pod_id == "pod2" for r in p.rows):
                p.add_row("pod2", model=model, price=PRICE_8B)
            if t >= self.woken_at + 200 and p.pools.get(model, {}).get("state") != "ready":
                created = next(r.created_at for r in p.rows if r.pod_id == "pod2")
                p.update(
                    "pod2",
                    state="ready",
                    ready_at=clock.now(),
                    stages={"pod_running": 40.0, "first_token": 180.0},
                    data_center="EU-RO-1",
                )
                assert created < clock.now()
                p.set_ready(model, "pod2")


def route_kill(env: Env, box: Box, *, billed: int | None = None) -> None:
    """The 4000-token stream: SENT chunks, then upstream_lost and [DONE]; its row bills
    the last usage the client saw (or `billed`). Then the 503 that wakes the 8B."""

    def route(body: dict[str, Any]) -> httpx.Response:
        rid = env.gw.rid()
        if body.get("stream"):
            env.db.add(
                rid,
                model=env.model,
                prompt=PROMPT,
                completion=SENT if billed is None else billed,
                status="aborted",
            )
            events: list[dict[str, Any] | str] = [
                chunk(f"{i} ", prompt=PROMPT, completion=i + 1) for i in range(SENT)
            ]
            events.append(
                {"error": {"code": "upstream_lost", "message": "The model server stopped."}}
            )
            events.append("[DONE]")
            return sse_response(rid, events)
        box.order.append("request")
        box.woken_at = env.kit.clock.t
        return httpx.Response(
            503,
            headers={"retry-after": "240"},
            json={"error": {"code": "model_unavailable", "message": "warming"}},
        )

    env.gw.route = route


def test_c6_8b_kills_detects_and_waits_for_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    box = Box(env)
    route_kill(env, box)
    sent: list[int] = []
    env.ctx.trickle = Trickle(lambda: sent.append(1), env.kit.clock)
    res = ItemResult("c6", "C6")
    usage.c6(env.ctx, res)
    n = res.numbers
    assert n["killed_pod"] == "pod1"
    assert n["client_saw_error"] == "upstream_lost" and n["stream_end"] == "reset"
    assert n["billed_completion_tokens"] == SENT and n["client_last_usage"] == [PROMPT, SENT]
    assert n["detection_s"] == pytest.approx(40, abs=1) and n["detection_window_s"] == 105
    assert n["killed_row"] == {
        "state": "terminated",
        "terminated_by": "runpod",
        "failure": "pod_lost",
    }
    assert n["after_kill"] == {"status": 503, "code": "model_unavailable"}
    rep = n["replacement"]
    assert rep["pod"] == "pod2" and rep["first_token_s"] == 180.0
    assert rep["created_to_ready_s"] == pytest.approx(195, abs=2)
    assert env.ctx.shared["c6_replacement"].pod_id == "pod2"
    # The kill came after 10 content chunks; the 503 only after the detection; then reset.
    assert box.order.index("terminate") < box.order.index("request")
    assert env.kit.runner.cli_count("reset", env.model) == 1
    assert env.kit.runner.cli_count("stop") == 0
    assert box.order[-1] == "reset"
    stream = env.gw.requests[0]
    assert stream["min_tokens"] == stream["max_tokens"] == 4000
    assert not env.ctx.trickle.stopped and not env.ctx.trickle.is_paused and sent == []
    assert_no_secret_in_docker(env)


def test_c6_70b_stops_the_wake_first_and_the_model_after_the_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch, phase="70b")
    box = Box(env, detect_s=70)
    route_kill(env, box)
    env.ctx.trickle = Trickle(lambda: None, env.kit.clock)
    seen: dict[str, Any] = {}

    def terminate(args: list[str], stdin: str) -> str:
        seen["trickle_stopped"] = env.ctx.trickle is not None and env.ctx.trickle.stopped
        seen["wakes_deleted"] = list(env.kit.platform.wakes_deleted)
        return box.terminate(args, stdin)

    env.kit.runner.scripts["terminate"] = terminate
    stop_at: list[float] = []
    env.kit.runner.cli_hooks.insert(
        0, lambda argv: stop_at.append(env.kit.clock.t) if argv[0] == "stop" else None
    )
    res = ItemResult("c6", "C6")
    usage.c6(env.ctx, res)
    assert seen == {"trickle_stopped": True, "wakes_deleted": [env.model]}
    assert box.killed_at is not None and stop_at and stop_at[0] >= box.killed_at + 70
    assert env.kit.runner.cli_count("stop", env.model) == 1
    assert res.numbers["rows_after_kill"] == 0
    assert "request" not in box.order and "c6_replacement" not in env.ctx.shared
    assert env.kit.runner.cli_count("reset") == 0


def test_c6_70b_fails_on_a_new_pod_after_the_kill_and_still_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch, phase="70b")
    box = Box(env)
    route_kill(env, box)

    def replace(t: float) -> None:
        if (
            box.killed_at is not None
            and t >= box.killed_at + 10
            and len(env.kit.platform.rows) == 1
        ):
            env.kit.platform.add_row("pod9", model=env.model)

    env.kit.clock.on_sleep.append(replace)
    with pytest.raises(AcceptanceError, match="new serving_pods row"):
        usage.c6(env.ctx, ItemResult("c6", "C6"))
    assert env.kit.runner.cli_count("stop", env.model) == 1


@pytest.mark.parametrize("fails", ["stream", "terminate"])
def test_c6_70b_stops_the_model_when_the_stream_or_the_kill_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The 70B's C6 ends the pod: on every exit path the trickle is stopped, the wake key
    deleted and `loom-poolmgr stop` sent, even when the stream breaks before the kill or
    the terminate script errors."""
    env = usage_ctx(tmp_path, monkeypatch, phase="70b")
    box = Box(env)
    route_kill(env, box)
    env.ctx.trickle = Trickle(lambda: None, env.kit.clock)
    if fails == "stream":
        env.gw.route = lambda body: httpx.Response(502, json={"error": {"code": "bad_gateway"}})
    else:

        def broken(args: list[str], stdin: str) -> str:
            raise RuntimeError("RunPod 500")

        env.kit.runner.scripts["terminate"] = broken
    with pytest.raises((AcceptanceError, RuntimeError)):
        usage.c6(env.ctx, ItemResult("c6", "C6"))
    assert env.kit.runner.cli == [["stop", env.model]]
    assert env.ctx.trickle.stopped
    assert env.kit.platform.wakes_deleted == [env.model]


@pytest.mark.parametrize(
    ("box_kw", "billed", "match"),
    [
        ({"by": "manager"}, None, "terminated_by manager, not runpod"),
        ({"failure": None}, None, "failure None, not pod_lost"),
        ({"detect_s": 130}, None, "detected after 130 s, over 105 s"),
        ({"detect_s": 400}, None, "is ready 165 s after the kill"),
        ({}, SENT + 3, r"billed \(40, 17\) != the last usage the client saw \(40, 14\)"),
    ],
)
def test_c6_fails_outside_the_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    box_kw: dict[str, Any],
    billed: int | None,
    match: str,
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    box = Box(env, **box_kw)
    route_kill(env, box, billed=billed)
    with pytest.raises(AcceptanceError, match=match):
        usage.c6(env.ctx, ItemResult("c6", "C6"))
    assert "request" not in box.order  # no wake before the detection passed


def test_c6_fails_when_the_stream_ends_before_the_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    box = Box(env)

    def route(body: dict[str, Any]) -> httpx.Response:
        rid = env.gw.rid()
        events: list[dict[str, Any] | str] = [
            chunk(f"{i}", prompt=PROMPT, completion=i + 1) for i in range(5)
        ]
        return sse_response(rid, [*events, "[DONE]"])

    env.gw.route = route
    with pytest.raises(AcceptanceError, match="before the kill"):
        usage.c6(env.ctx, ItemResult("c6", "C6"))
    assert box.killed_at is None


def test_c6_is_not_run_in_the_rehearsal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = usage_ctx(tmp_path, monkeypatch, phase="rehearse")
    with pytest.raises(NotRun, match="mock backend"):
        usage.c6(env.ctx, ItemResult("c6", "C6"))
    assert env.kit.runner.script_calls == []
