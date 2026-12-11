"""`loom-m4-acceptance`'s session runner (docs/phase1-m4-spec.md §3, §7) with a fake item
table: the order the items run in, C4's window around C1, C10's companions, the trickle
paused in counter windows, C5b's gate, the stop on every exit path (an item's stop, a
signal, the budget), C18 after the stop, the item table complete (no stub left), and the
JSON report.
"""

from __future__ import annotations

import inspect
import json
import signal
import threading
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_driver_kit import T0, Kit, make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import (
    MODEL_OF,
    M4Start,
    SessionCtx,
    SessionStop,
    StopRequested,
    Tenant,
    Trickle,
)

M8 = MODEL_OF["8b"]
COMPANIONS = ("c3", "c8", "c9", m4.RENEWAL)


class Recorder:
    """A fake item table: every item records its call (and whether the trickle was
    paused) and passes, unless `raises` says otherwise."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.paused: dict[str, bool] = {}
        self.raises: dict[str, BaseException | type[BaseException]] = {}
        self.hooks: dict[str, Any] = {}
        self.lock = threading.Lock()
        self.lead_done_seen: dict[str, bool] = {}

    def _item(self, name: str) -> Any:
        def fn(ctx: SessionCtx, res: ItemResult, *extra: Any) -> Any:
            with self.lock:
                self.calls.append(name)
                self.paused[name] = bool(ctx.trickle and ctx.trickle.is_paused)
            if name in self.hooks:
                self.hooks[name](ctx, res, *extra)
            if name in COMPANIONS:  # it ends with its lead
                lead = extra[0]
                self.lead_done_seen[name] = lead.done.wait(timeout=30)
            if name in self.raises:
                raise self.raises[name]
            res.numbers["ok"] = name
            return name

        return fn

    def table(self) -> m4.ItemTable:
        items = {i: self._item(i) for i in m4.ITEMS if i not in ("c3", "c8", "c9", "c4")}
        items["c0"] = self._c0
        return m4.ItemTable(
            items=items,
            companions={c: self._item(c) for c in ("c3", "c8", "c9", m4.RENEWAL)},
            c4_open=self._item("c4_open"),
            c4_close=self._item("c4_close"),
        )

    def _c0(self, ctx: SessionCtx, res: ItemResult) -> None:
        self.calls.append("c0")
        ctx.c5b_enabled = self.c5b
        ctx.c5b_gate = {"enabled": self.c5b, "why": "test gate"}
        if "c0" in self.raises:
            raise self.raises["c0"]

    c5b = True


def ready_box(ctx: SessionCtx, k: Kit) -> None:
    """A pod that becomes ready on the wake; the trickle on a fake clock."""
    k.platform.add_row("pod1", ready=True, created_at=T0)
    ctx.trickle = Trickle(lambda: None, k.clock)


def run(ctx: SessionCtx, rec: Recorder, only: str | None = None) -> None:
    m4.run_session(ctx, m4.select_items(ctx.phase, only), rec.table())


def test_the_8b_session_runs_the_items_in_the_specs_order(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    run(ctx, rec)
    comps = {"c3", "c8", "c9", m4.RENEWAL}
    main = [c for c in rec.calls if c not in comps]
    assert main == [
        "c0", "c7", "c13", "c14", "c4_open", "c1", "c4_close", "c2", "c5a", "c5b", "c16",
        "c17", "c11", "c10", "c19", "c12", "c6", "c15", "c18",
    ]  # fmt: skip
    assert set(rec.calls) >= comps and rec.lead_done_seen == dict.fromkeys(comps, True)
    # The report: C1 inside C4's window, C10's companions right after it, C18 last.
    items = [i.item for i in ctx.report.items]
    assert items[:5] == ["c0", "c7", "c13", "c14", "c1"] and items[5] == "c4"
    at = items.index("c10")
    assert items[at : at + 5] == ["c10", "c3", "c8", "c9", m4.RENEWAL]
    assert items[-1] == "c18"
    assert ctx.report.stop is None and ctx.report.passed
    # The budget was checked before every step, and the model stopped at the end.
    assert [b["step"] for b in ctx.report.budget][:3] == ["c7", "c13", "c14"]
    assert all(b["ok"] for b in ctx.report.budget)
    assert k.runner.cli_count("stop", M8) == 1 and ctx.report.stopping["still_live"] == []


def test_the_trickle_is_paused_in_counter_windows_only(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    run(ctx, rec)
    assert rec.paused["c4_open"] and rec.paused["c1"] and rec.paused["c4_close"]
    assert rec.paused["c5a"] and rec.paused["c5b"]
    assert not rec.paused["c2"] and not rec.paused["c10"] and not rec.paused["c13"]
    assert ctx.trickle is not None and ctx.trickle.stopped  # every exit path stops it


def test_a_paid_c5b_with_its_gate_off_fails(tmp_path: Path) -> None:
    """§9 Q11: C0 refuses a paid session with the gate off; reaching C5b with it off is a
    FAIL, never a C5b switched off. The old rule recorded NOT RUN and passed."""
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.c5b = False
    run(ctx, rec, "c1,c4,c5a,c5b")
    assert "c5b" not in rec.calls and "c5a" in rec.calls
    c5b = ctx.results["c5b"]
    assert c5b.status == "FAIL" and "test gate" in c5b.notes[0]
    assert not ctx.report.passed and ctx.report.exit_code == 1


def test_a_not_run_item_never_passes_the_session(tmp_path: Path) -> None:
    """The old `passed` counted NOT RUN as passing (exit 0); now the report is incomplete,
    exit 4, and names the item."""
    from loom_devstack.m4_session import NotRun

    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.raises["c3"] = NotRun("MANUAL c3: no probe within 300 s")
    run(ctx, rec)
    assert ctx.results["c3"].status == "NOT RUN"
    r = ctx.report
    assert r.stop is None and not r.failed
    assert not r.passed and not r.complete and r.not_run == ["c3"]
    assert r.exit_code == 4
    doc = r.to_json()
    assert doc["passed"] is False and doc["complete"] is False and doc["not_run"] == ["c3"]


def test_a_fail_and_a_not_run_exit_1(tmp_path: Path) -> None:
    from loom_devstack.m4_session import NotRun

    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.raises["c3"] = NotRun("MANUAL c3: no probe within 300 s")
    rec.raises["c2"] = AssertionError("a 200 without a client certificate")
    run(ctx, rec)
    assert ctx.report.exit_code == 1 and not ctx.report.passed


def test_an_only_session_is_incomplete(tmp_path: Path) -> None:
    """An `--only` run never passes as a session: its report misses items (exit 4)."""
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    run(ctx, Recorder(), "c2,c13")
    r = ctx.report
    assert all(i.status == "PASS" for i in r.items)
    assert not r.passed and "c19" in r.missing and r.exit_code == 4


def test_the_70b_records_c15_as_its_one_planned_na(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    k.platform.add_row("pod1", model=MODEL_OF["70b"], ready=True, created_at=T0)
    ctx.trickle = Trickle(lambda: None, k.clock)
    rec = Recorder()
    run(ctx, rec)
    got = {i.item: i for i in ctx.report.items}
    assert got["c15"].status == "N/A" and "8B only" in got["c15"].notes[0]
    assert "c15" not in rec.calls
    assert ctx.report.passed and ctx.report.complete and ctx.report.exit_code == 0


def test_an_unplanned_na_does_not_pass() -> None:
    from loom_devstack.m4_session import M4Report

    r = M4Report("8b", MODEL_OF["8b"])
    for item in sorted(m4.PAID_ITEMS["8b"] | {m4.RENEWAL}):
        r.items.append(ItemResult(item, item, status="N/A" if item == "c3" else "PASS"))
    assert not r.passed and r.not_run == ["c3"] and r.exit_code == 4
    r70 = M4Report("70b", MODEL_OF["70b"])
    for item in sorted(m4.PAID_ITEMS["70b"] | {m4.RENEWAL}):
        r70.items.append(ItemResult(item, item))
    r70.items.append(ItemResult("c15", "c15", status="N/A"))
    assert r70.passed and r70.exit_code == 0
    r70.items.append(ItemResult("c19", "c19", status="SKIPPED"))  # an unknown status
    assert not r70.passed and r70.exit_code == 1


def test_an_items_stop_ends_the_session_and_still_tears_down(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.raises["c13"] = SessionStop("time_box", "7201 s since the first create > 7200 s")
    run(ctx, rec)
    assert rec.calls[-2:] == ["c13", "c18"]  # nothing after c13 but the teardown
    assert ctx.report.stop is not None and ctx.report.stop["reason"] == "time_box"
    assert ctx.results["c13"].status == "FAIL"
    assert k.runner.cli_count("stop", M8) == 1
    assert not ctx.report.passed


def test_a_failing_item_does_not_stop_the_session(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.raises["c2"] = AssertionError("got a 200 without a client certificate")
    run(ctx, rec, "c2,c13")
    assert rec.calls == ["c0", "c7", "c13", "c2", "c18"]
    assert ctx.results["c2"].status == "FAIL" and ctx.report.stop is None
    assert not ctx.report.passed


def test_a_refused_preflight_creates_nothing(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path)
    k.platform.add_row("theirs", ready=True)  # e.g. the live row C0 refused on
    rec = Recorder()
    rec.raises["c0"] = AssertionError("preflight refused: 1 problem(s)")
    run(ctx, rec)
    assert rec.calls == ["c0"]  # no wake, no C18 (nothing was started)
    assert ctx.report.stop is not None and ctx.report.stop["reason"] == "preflight"
    assert k.runner.cli_count("warm", M8) == 0
    # Nothing this session woke: no stop of a model, no terminate of a pod not its own.
    assert k.runner.cli == [] and k.runner.script_calls == []
    assert ctx.report.stopping is not None and "skipped" in ctx.report.stopping
    assert k.platform.rows[0].live


def test_the_budget_refuses_before_the_wake(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    # $50.50 spent by a pod an hour ago, and the live pod's hour: the open cap (52.50 −
    # 51.66 − 2 x 1.25 for the smoke runs still allowed) is below zero, so the wake's step
    # is refused.
    k.platform.add_row("old", price=50_500_000, created_at=T0)
    k.platform.update("old", state="terminated", terminated_at=T0.replace(hour=13))
    k.clock.t = 3600
    ready_box(ctx, k)
    rec = Recorder()
    run(ctx, rec)
    assert rec.calls == ["c0", "c18"]
    assert ctx.report.stop is not None and ctx.report.stop["reason"] == "budget"
    assert ctx.report.budget[-1]["ok"] is False and ctx.report.budget[-1]["step"] == "c7"


def test_a_driver_error_still_stops_the_model(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()

    def boom(ctx: SessionCtx, *_: Any) -> None:
        raise KeyboardInterrupt  # not an Exception: escapes run_item

    rec.hooks["c13"] = boom
    with pytest.raises(KeyboardInterrupt):
        run(ctx, rec)
    assert k.runner.cli_count("stop", M8) == 1 and ctx.report.stopping is not None


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_a_signal_stops_the_model_and_waits(tmp_path: Path, name: str) -> None:
    sig = getattr(signal, name, None)
    if sig is None:
        pytest.skip(f"{name} does not exist on this platform")
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    restore = m4.install_signals(ctx)
    try:
        handler = signal.getsignal(sig)
        assert callable(handler)

        def deliver(ctx: SessionCtx, *_: Any) -> None:
            handler(sig, None)  # as the interpreter calls it, in the main thread

        rec.hooks["c2"] = deliver

        def second(argv: list[str]) -> None:  # a second signal during the stop
            if argv[:1] == ["stop"]:
                handler(sig, None)

        k.runner.cli_hooks.insert(0, second)
        saved: list[dict[str, Any]] = []
        m4.run_session(
            ctx,
            m4.select_items(ctx.phase, None),
            rec.table(),
            save=lambda c: saved.append(c.report.to_json()),
        )
    finally:
        restore()
    assert signal.getsignal(sig) is not handler
    assert rec.calls[-1] == "c2"  # C18 is left to `teardown` after a signal stop
    assert ctx.results["c18"].status == "NOT RUN"
    assert "teardown" in ctx.results["c18"].notes[0]
    assert ctx.report.stop is not None
    assert ctx.report.stop == {"reason": "signal", "detail": name, "at": ctx.report.stop["at"]}
    assert ctx.report.session["signals"] == [name, name]
    assert ctx.report.stopping is not None and ctx.report.stopping["still_live"] == []
    # The report is written right after the stop, before anything else in the exit path.
    first_with_stop = next(d for d in saved if d["stopping"] is not None)
    assert first_with_stop["stopping"]["still_live"] == []
    assert "c18" not in [i["item"] for i in first_with_stop["items"]]


def test_a_second_signal_does_not_interrupt_the_cleanup_of_the_first(tmp_path: Path) -> None:
    """A second SIGTERM while an item cleans up after the first (C15's `docker start` of
    the poolmgr container in its finally) is recorded, never raised."""
    sig = signal.SIGTERM
    ctx, _ = make_ctx(tmp_path)
    restore = m4.install_signals(ctx)
    try:
        handler = signal.getsignal(sig)
        assert callable(handler)
        with pytest.raises(StopRequested):
            handler(sig, None)
        assert not ctx.stopping  # still inside the item: its finally runs now
        handler(sig, None)  # must not raise
        handler(signal.SIGINT, None)
    finally:
        restore()
    assert ctx.stop_signal == "SIGTERM" and ctx.stop_event.is_set()
    assert ctx.report.session["signals"] == ["SIGTERM", "SIGTERM", "SIGINT"]


def test_a_failed_c7_without_a_ready_model_ends_the_session(tmp_path: Path) -> None:
    """§3: later items would wake the model outside wait_ready's stop rules."""
    import httpx

    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ctx.trickle = Trickle(lambda: None, k.clock)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    ctx.http = httpx.Client(
        base_url="https://api.example.test/v1", transport=httpx.MockTransport(down)
    )
    rec = Recorder()
    m4.run_session(ctx, m4.select_items("8b", None), rec.table())
    assert rec.calls == ["c0", "c18"]  # the wake failed before C7's own checks
    assert ctx.results["c7"].status == "FAIL"
    assert ctx.report.stop is not None and ctx.report.stop["reason"] == "error"
    assert "C7 FAIL" in ctx.report.stop["detail"]
    assert k.runner.cli_count("stop", M8) == 1  # it woke the model: stopped
    assert ctx.trickle.stopped and ctx.trickle.sent == 0


def test_a_failed_c7_with_a_ready_model_goes_on(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    rec = Recorder()
    rec.raises["c7"] = AssertionError("no Retry-After")
    run(ctx, rec, "c13")
    assert rec.calls == ["c0", "c7", "c13", "c18"] and ctx.report.stop is None


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="flock is POSIX")
def test_one_driver_at_a_time(tmp_path: Path) -> None:
    """A second `run` or `teardown` while a detached session goes on is refused before it
    reads the box (it would stop that session's model)."""
    acc = tmp_path / "acceptance"
    with m4.session_lock(acc):
        with (
            pytest.raises(m4.SessionLocked, match="another loom-m4-acceptance session"),
            m4.session_lock(acc),
        ):
            pass
        args = m4.parser().parse_args(["teardown", "--acceptance-dir", str(acc)])
        called: list[str] = []
        real = m4.box_ctx
        try:
            m4.box_ctx = lambda *a: called.append("box") or real(*a)  # type: ignore[assignment]
            assert m4.cmd_teardown(args) == 1
            run_args = m4.parser().parse_args(
                ["run", "--phase", "8b", "--acceptance-dir", str(acc), "--domain", "d"]
            )
            assert m4.cmd_session(run_args, "8b") == 1
        finally:
            m4.box_ctx = real  # type: ignore[assignment]
        assert called == []
    with m4.session_lock(acc):  # released
        pass


def is_stub(fn: Any) -> bool:
    """An item function not built (its body raises NotImplementedError)."""
    return "raise NotImplementedError(" in inspect.getsource(fn)


def test_the_item_table_is_complete_and_has_no_stub() -> None:
    from loom_devstack import m4_items_tls

    table = m4.default_table()
    companions = set(m4.C10_COMPANIONS)
    # Every item is either a plain item, a companion of C10, or C4 (its window).
    plain = set(m4.ITEMS) - companions - {"c4"}
    assert set(table.items) == plain
    assert set(table.companions) == companions
    fns = [
        *table.items.values(),
        *table.companions.values(),
        table.c4_open,
        table.c4_close,
        m4_items_tls.external_prepare,
        m4_items_tls.external_probe,
    ]
    assert [f.__qualname__ for f in fns if is_stub(f)] == []


def test_the_items_fail_on_a_box_that_answers_nothing(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    table = m4.default_table()
    table.items["c0"] = lambda ctx, res: None
    m4.run_session(ctx, m4.select_items("8b", "c13,c1,c4"), table)
    got = {i.item: i for i in ctx.report.items}
    for item in ("c7", "c13", "c1", "c4", "c18"):
        assert got[item].status == "FAIL", (item, got[item].notes)
        assert not any("NotImplementedError" in n for n in got[item].notes)
    assert ctx.report.stop is None and not ctx.report.passed


def test_the_report_is_json_without_the_tenants_key(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    ready_box(ctx, k)
    ctx.tenant = Tenant("org-1", "sk-loom-tenant-secret")
    rec = Recorder()
    rec.raises["c2"] = SessionStop("budget", "test")
    path = tmp_path / "m4-8b.json"
    m4.run_session(
        ctx, m4.select_items("8b", "c2"), rec.table(), save=lambda c: m4.write_report(c, path)
    )
    text = path.read_text()
    assert "sk-loom-tenant-secret" not in text
    doc = json.loads(text)
    assert doc["driver"] == "loom-m4-acceptance" and doc["phase"] == "8b"
    assert doc["cap_usd"] == "52.50" and "CLAUDE.md" in doc["cap_reason"]
    assert doc["stop"]["reason"] == "budget" and doc["passed"] is False
    assert [i["item"] for i in doc["items"]] == ["c0", "c7", "c2", "c18"]
    assert doc["budget"] and doc["stopping"]["reason"] == "budget"
    assert doc["items"][1]["numbers"]["ready_after_s"] == 0


def test_c5b_numbers_reach_the_report_for_the_next_gate(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="rehearse")
    k.platform.add_row("local-1", ready=True, price=None, created_at=T0)
    rec = Recorder()
    cut = {"cut_fired": True, "bytes_at_cut": 2_400_000, "bytes_source": "gateway_log"}
    rec.hooks["c5b"] = lambda c, r: c.shared.__setitem__("c5b", dict(cut))
    run(ctx, rec)
    assert ctx.report.session["c5b"] == cut
    doc = {"release": "r" * 40, "session": ctx.report.session}
    assert m4.c5b_gate("8b", "r" * 40, doc, None) == (True, "rehearsal cut at 2400000 bytes")
    assert m4.c5b_gate("70b", "r" * 40, doc, None)[0] is False  # the 8B's cut is needed too
    assert m4.c5b_gate("70b", "r" * 40, doc, {"session": ctx.report.session})[0] is True


def test_the_wake_request_is_recorded(tmp_path: Path) -> None:
    import httpx

    ctx, k = make_ctx(tmp_path)
    seen: list[dict[str, Any]] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            503, headers={"Retry-After": "240"}, json={"error": {"code": "model_unavailable"}}
        )

    ctx.http = httpx.Client(
        base_url="https://api.example.test/v1", transport=httpx.MockTransport(gateway)
    )
    k.clock.on_sleep.append(
        lambda t: (
            k.platform.add_row("pod1", ready=True) if t >= 30 and not k.platform.rows else None
        )
    )
    res = ItemResult("c7", "")
    m4.wake_and_wait(ctx, res)
    assert ctx.shared["wake"]["status"] == 503
    assert ctx.shared["wake"]["code"] == "model_unavailable"
    assert ctx.shared["wake"]["retry_after_s"] == "240"
    assert res.numbers["ready_after_s"] == 30
    prompt = seen[0]["messages"][0]["content"]
    assert prompt.split()[0] in ctx.report.canaries and seen[0]["model"] == M8
