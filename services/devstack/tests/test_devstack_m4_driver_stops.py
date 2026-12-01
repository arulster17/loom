"""`loom-m4-acceptance`'s stop rules (docs/phase1-m4-spec.md §3) on fakes: the wait for a
ready pod (warming every 15 s; a failed or terminated row, a hold, the bootstrap timeout,
30 min with no pod), the time boxes from the first create, a signal's stop flag, the stop
on every exit path with the 630 s fallback terminate from the poolmgr container, MANUAL
steps' 300 s, the one-a-minute trickle, and the poolmgr exec's secrets rule. The clock
moves only when slept on, so nothing here waits.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest
from devstack_m4_driver_kit import T0, answer_manual, make_ctx

from loom_devstack.acceptance import AcceptanceError
from loom_devstack.m4_session import (
    MODEL_OF,
    NotRun,
    PoolmgrExec,
    SessionStop,
    StopRequested,
    Trickle,
    with_data,
)

M8 = MODEL_OF["8b"]


# -- waiting for a ready pod


def test_wait_ready_warms_every_15_s_until_ready(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)

    def box(t: float) -> None:
        if t >= 20 and not k.platform.rows:
            k.platform.add_row("pod1")
        if t >= 200 and k.platform.rows[0].state != "ready":
            k.platform.update("pod1", state="ready")
            k.platform.set_ready(M8, "pod1")

    k.clock.on_sleep.append(box)
    assert ctx.wait_ready() == 200
    assert k.runner.cli_count("warm", M8) == 14  # t = 0, 15, ..., 195
    assert ctx.first_create_at == T0 + dt.timedelta(seconds=20)
    assert ctx.report.session["first_create_at"] == ctx.first_create_at.isoformat()


@pytest.mark.parametrize(
    ("state", "failure"),
    [("failed", "bootstrap_stall"), ("terminated", "create_failed: 500"), ("terminated", None)],
)
def test_a_failed_row_stops_the_wake(tmp_path: Path, state: str, failure: str | None) -> None:
    ctx, k = make_ctx(tmp_path)
    k.clock.on_sleep.append(
        lambda t: (
            k.platform.add_row("bad", state=state, failure=failure)
            if t >= 30 and not k.platform.rows
            else None
        )
    )
    with pytest.raises(SessionStop) as e:
        ctx.wait_ready()
    assert e.value.reason == "bootstrap_failed"
    assert k.platform.wakes_deleted == [M8]
    assert k.runner.cli[-1] == ["stop", M8]
    assert k.clock.t == 30  # polled every second: caught on the first poll after the row


def test_no_capacity_waits_30_min_then_stops(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    n = 0

    def refused(t: float) -> None:  # the manager's creates, each refused for capacity
        nonlocal n
        if t >= 30 * (n + 1):
            n += 1
            k.platform.add_row(f"none{n}", state="terminated", failure="no_capacity", price=None)
            k.platform.pools[M8] = {"state": "unavailable", "reason": "no_capacity"}

    k.clock.on_sleep.append(refused)
    with pytest.raises(SessionStop) as e:
        ctx.wait_ready()
    assert e.value.reason == "no_capacity"
    assert k.clock.t == 1800
    assert k.platform.wakes_deleted == [M8]


def test_a_pod_not_ready_within_bootstrap_timeout_stops(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.clock.on_sleep.append(
        lambda t: k.platform.add_row("slow") if t >= 5 and not k.platform.rows else None
    )
    with pytest.raises(SessionStop) as e:
        ctx.wait_ready()
    assert e.value.reason == "bootstrap_timeout"
    assert k.clock.t == 1206  # first poll more than 1200 s after the create at 5 s


def test_a_hold_stops_the_wait(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b")
    model = MODEL_OF["70b"]
    k.clock.on_sleep.append(
        lambda t: k.platform.pools.__setitem__(
            model, {"state": "unavailable", "reason": "price_too_high"}
        )
    )
    with pytest.raises(SessionStop) as e:
        ctx.wait_ready()
    assert e.value.reason == "hold"
    assert k.runner.cli[-1] == ["stop", model]


def test_wait_ready_for_a_replacement_skips_the_old_pod(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.platform.add_row("old", ready=True)
    k.platform.update("old", state="failed", failure="pod_lost")  # in the rows before the wait

    def replaced(t: float) -> None:
        if t >= 10 and len(k.platform.rows) == 1:
            k.platform.add_row("new")
        if t >= 100:
            k.platform.update("new", state="ready")
            k.platform.set_ready(M8, "new")

    k.clock.on_sleep.append(replaced)
    assert ctx.wait_ready(not_pod="old") == 100


# -- time boxes and signals


@pytest.mark.parametrize(("phase", "box"), [("8b", 7200), ("70b", 6000)])
def test_the_time_box_from_the_first_create(tmp_path: Path, phase: str, box: int) -> None:
    ctx, k = make_ctx(tmp_path, phase=phase)
    ctx.first_create_at = T0
    k.clock.t = box
    ctx.checkpoint()
    k.clock.t = box + 1
    with pytest.raises(SessionStop) as e:
        ctx.sleep(0)
    assert e.value.reason == "time_box"
    ctx.stopping = True
    ctx.checkpoint()  # never raises once the driver is stopping


def test_a_signal_flag_stops_at_the_next_checkpoint(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path)
    ctx.checkpoint()
    ctx.stop_signal = "SIGHUP"
    ctx.stop_event.set()
    with pytest.raises(StopRequested) as e:
        ctx.checkpoint()
    assert e.value.reason == "signal" and e.value.signal_name == "SIGHUP"


# -- stopping


def test_stop_and_wait_without_fallback(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.platform.add_row("pod1", ready=True)
    out = ctx.stop_and_wait("end")
    assert out["fallback_terminated"] == [] and out["still_live"] == []
    assert k.runner.cli == [["stop", M8]]
    assert k.platform.wakes_deleted == [M8]
    assert not k.runner.script_calls


def test_stop_and_wait_terminates_from_the_poolmgr_container_after_630_s(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.runner.cli_hooks.clear()  # the manager does not stop the pod
    k.platform.add_row("pod1", ready=True)

    def terminate(args: list[str], stdin: str) -> str:
        assert "RunpodApi" in stdin and "M4_DATA" in stdin  # m4_pod_ops, piped
        k.platform.terminate_all("runpod")
        return json.dumps({"terminated": args[1]})

    k.runner.scripts["terminate"] = terminate
    out = ctx.stop_and_wait("signal")
    assert out["fallback_terminated"] == ["pod1"] and out["still_live"] == []
    assert k.runner.script_calls == [["terminate", "pod1"]]
    assert 630 <= out["stopped_after_s"] <= 632
    # The exec carries no secret: the pod id only (RUNPOD_API_KEY is read in the container).
    exec_argv = next(c for c in k.runner.calls if c[1:3] == ["exec", "-i"])
    assert exec_argv == ["docker", "exec", "-i", "cid-poolmgr", "python", "-", "terminate", "pod1"]


def test_stop_and_wait_reports_a_pod_that_stays(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.runner.cli_hooks.clear()
    k.platform.add_row("pod1", ready=True)
    k.runner.scripts["terminate"] = lambda args, stdin: "{}"
    out = ctx.stop_and_wait("error")
    assert out["still_live"] == ["pod1"] and out["fallback_terminated"] == ["pod1"]
    assert out["stopped_after_s"] == pytest.approx(750, abs=2)


def test_the_rehearsal_has_no_runpod_fallback(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="rehearse")
    k.runner.cli_hooks.clear()
    k.platform.add_row("local-1", ready=True, price=None)
    out = ctx.stop_and_wait("end")
    assert out["fallback_terminated"] == [] and not k.runner.script_calls
    assert any("mock backend" in e for e in out["errors"])


def test_stop_and_wait_never_raises(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    ctx.stop_event.set()  # a signal arrived: stopping must still finish

    def broken(argv: list[str]) -> None:
        raise RuntimeError("redis down")

    k.runner.cli_hooks[:] = [broken]
    out = ctx.stop_and_wait("signal")
    assert out["errors"] and "redis down" in out["errors"][0]


# -- MANUAL steps


def test_manual_returns_the_operators_answer(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    stale = ctx.manual_path("c19-step1")
    stale.parent.mkdir(parents=True)
    stale.write_text('{"done": "stale"}')  # an earlier run's answer never counts
    answer_manual(ctx, k.clock, "c19-step1", {"done": True}, at=40)
    assert ctx.manual("c19-step1", "run step 1") == {"done": True}
    assert k.clock.t == 40
    assert not stale.exists()
    assert ctx.report.manual[-1] == {
        "name": "c19-step1",
        "prompt": "run step 1",
        "answered": True,
        "after_s": 40.0,
    }


def test_manual_times_out_at_300_s_as_not_run(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    with pytest.raises(NotRun, match="within 300 s"):
        ctx.manual("c3", "probe from the laptop")
    assert k.clock.t == 300
    assert ctx.report.manual[-1]["answered"] is False


# -- the trickle


def test_the_trickle_sends_once_a_minute_and_pauses(tmp_path: Path) -> None:
    _, k = make_ctx(tmp_path)
    sent: list[float] = []
    t = Trickle(lambda: sent.append(k.clock.t), k.clock)
    assert t.tick()  # the first one at once
    k.clock.t = 59
    assert not t.tick()
    k.clock.t = 60
    assert t.tick()
    with t.paused():
        k.clock.t = 200
        assert t.is_paused and not t.tick()
    assert not t.tick()  # the minute restarts after a window
    k.clock.t = 260
    assert t.tick()
    t.stop()
    k.clock.t = 1000
    assert not t.tick()
    assert sent == [0, 60, 260]


def test_a_trickle_failure_is_recorded_not_raised(tmp_path: Path) -> None:
    _, k = make_ctx(tmp_path)

    def fail() -> None:
        raise AcceptanceError("trickle: 503")

    t = Trickle(fail, k.clock)
    assert t.tick()
    assert t.errors == ["AcceptanceError: trickle: 503"] and t.sent == 0


# -- the poolmgr exec


def test_script_data_goes_on_stdin_after_the_future_import(tmp_path: Path) -> None:
    _, k = make_ctx(tmp_path)
    k.runner.scripts["go"] = lambda args, stdin: stdin
    ex = PoolmgrExec("loom", runner=k.runner)
    source = '"""doc"""\nfrom __future__ import annotations\nprint(M4_DATA)\n'
    program = ex.script(source, "go", data={"canary": "m4canaryabc"})
    assert program.splitlines()[1] == "from __future__ import annotations"
    assert program.splitlines()[2].startswith("M4_DATA = ")
    assert all("m4canaryabc" not in a for a in k.runner.calls[-1])


def test_a_secret_never_reaches_argv(tmp_path: Path) -> None:
    _, k = make_ctx(tmp_path)
    ex = PoolmgrExec("loom", runner=k.runner)
    ex.forbidden.add("sk-loom-secret")
    with pytest.raises(AcceptanceError, match="refused"):
        ex.cli("warm", "x-sk-loom-secret")
    assert not any("sk-loom-secret" in " ".join(c) for c in k.runner.calls)


def test_a_recreated_container_is_looked_up_again() -> None:
    """`loom-deploy apply` recreates the manager (C19): an exec on the cached id that says
    the container is gone looks it up once more and retries; `forget()` drops the id."""
    ids = iter(["old\n", "new\n", "newer\n"])
    calls: list[list[str]] = []

    def runner(argv: object, stdin: str | None, timeout: float) -> tuple[int, str, str]:
        a = list(argv)  # type: ignore[call-overload]
        calls.append(a)
        if a[1] == "ps":
            return 0, next(ids), ""
        if a[2] == "old":
            return 1, "", "Error response from daemon: No such container: old"
        return 0, "ok\n", ""

    ex = PoolmgrExec("loom", runner=runner)
    assert ex.container() == "old"  # cached; then recreated behind the driver's back
    assert ex.cli("status") == "ok\n" and ex.container() == "new"
    assert [c[1:3] for c in calls] == [
        ["ps", "-aq"],
        ["exec", "old"],
        ["ps", "-aq"],
        ["exec", "new"],
    ]
    ex.forget()
    assert ex.cat("/x") == "ok\n" and ex.container() == "newer"


def test_a_failed_exec_on_a_fresh_lookup_is_not_retried() -> None:
    calls: list[list[str]] = []

    def runner(argv: object, stdin: str | None, timeout: float) -> tuple[int, str, str]:
        a = list(argv)  # type: ignore[call-overload]
        calls.append(a)
        if a[1] == "ps":
            return 0, "cid\n", ""
        return 1, "", "No such container: cid"

    with pytest.raises(AcceptanceError, match="No such container"):
        PoolmgrExec("loom", runner=runner).cli("status")
    assert len(calls) == 2


def test_a_failed_exec_raises_without_its_stdin(tmp_path: Path) -> None:
    _, k = make_ctx(tmp_path)
    ex = PoolmgrExec("loom", runner=k.runner)
    with pytest.raises(AcceptanceError) as e:
        ex.script("print(1)", "unknown", data="m4canarysecretish")
    assert "m4canarysecretish" not in str(e.value)


def test_the_piped_pod_ops_program_runs_as_python_minus() -> None:
    """The program `PoolmgrExec.module` pipes is valid Python with its data (run here
    with this interpreter: env-set needs no RunPod)."""
    source = (Path(__file__).parents[1] / "src/loom_devstack/m4_pod_ops.py").read_text()
    program = with_data(source, ["PATH", "LOOM_M4_TEST_SURELY_UNSET"])
    out = subprocess.run(
        [sys.executable, "-", "env-set"], input=program, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"PATH": True, "LOOM_M4_TEST_SURELY_UNSET": False}
