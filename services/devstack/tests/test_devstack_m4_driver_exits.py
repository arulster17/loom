"""`loom-m4-acceptance`'s exit and cap rules that a mutation run found untested
(docs/phase1-m4-spec.md §3 "Stop rules", §6, §7 "Stop grace"): a signal during the
driver's own stop never raises, the wake's create is priced in the budget, a signal stop
settles within the container's stop grace, the stop covers every model with a live row,
and a local rehearsal still needs mock pods (the lease check's STS case is in
test_devstack_m4_pod_ops). Offline, on the driver kit's fakes.
"""

from __future__ import annotations

import signal
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml
from devstack_m4_driver_kit import PRICE_70B, T0, make_ctx

from loom_devstack import deploy
from loom_devstack import m4_acceptance as m4
from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import (
    FALLBACK_SETTLE_S,
    MODEL_OF,
    SIGNAL_SETTLE_S,
    M4Start,
    SessionCtx,
    SessionStop,
    StopRequested,
    Timing,
)
from loom_platform.serving import ServingConfig

REPO = Path(__file__).resolve().parents[3]
M8, M70 = MODEL_OF["8b"], MODEL_OF["70b"]


def test_a_signal_during_the_drivers_own_stop_is_recorded_not_raised(tmp_path: Path) -> None:
    """A `docker stop` while the session is already stopping (its end-of-session
    stop_and_wait): raising there would skip the 630 s wait's fallback terminate."""
    ctx, _ = make_ctx(tmp_path)
    restore = m4.install_signals(ctx)
    try:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        ctx.stopping = True
        handler(signal.SIGTERM, None)  # the first signal: must not raise
    finally:
        restore()
    assert ctx.stop_event.is_set() and ctx.stop_signal == "SIGTERM"
    assert ctx.report.session["signals"] == ["SIGTERM"]


def test_the_wake_is_priced_before_it_creates_a_pod(tmp_path: Path) -> None:
    """§3 "Before each step": with no live row, only the create's price stands between
    the wake and the cap. A 70B wake counts at $9.24/h for at least the reaper's tail
    (2.5 h, §6 "Lost manager"), $23.10, though its step is only 810 + 1200 s."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    # $29 already spent: the open cap is 52.50 - 29 - 2 x 1.25 = $21.00, under the wake's
    # $23.10.
    k.platform.add_row("old", model=M70, price=29_000_000, created_at=T0)
    k.platform.update("old", state="terminated", terminated_at=T0.replace(hour=13))
    k.clock.t = 3600
    assert not ctx.live_rows()
    ctx.require_budget("c13", 120)  # creates nothing, no pod live: $0 fits
    with pytest.raises(SessionStop) as e:
        ctx.require_budget("c7", 810, creates=True)
    assert e.value.reason == "budget"
    need = ctx.report.budget[-1]["need_usd"]
    assert need == f"{PRICE_70B * 9000 / 3600 / 1e6:.4f}"


def m4_serving(phase: str) -> ServingConfig:
    text = (REPO / "deploy" / f"serving.m4-{phase}.yaml").read_text()
    return ServingConfig.model_validate(
        yaml.safe_load(text.replace("__LOOM_ELASTIC_IP__", "1.1.1.1"))
    )


@pytest.mark.parametrize("phase", ["8b", "70b"])
def test_a_signal_stop_fits_the_containers_stop_grace(phase: str) -> None:
    """§7: deploy's `docker stop -t 720` kills the driver after 720 s. A signal stop waits
    the fallback's 630 s, then `SIGNAL_SETTLE_S`, then saves the report and revokes the
    tenant: that must fit, with room to spare."""
    timing = Timing.from_serving(m4_serving(phase))
    assert timing.stop_fallback_s == 630
    assert timing.stop_fallback_s + SIGNAL_SETTLE_S + 30 <= deploy.M4_STOP_TIMEOUT_S
    assert timing.stop_fallback_s + FALLBACK_SETTLE_S > deploy.M4_STOP_TIMEOUT_S  # why it differs


# A factory, not an instance: an instance raised here would keep its traceback (and with
# it the session's frames and fakes) alive in the pytest mark for the rest of the process
# (issues #74, #86). A partial has no __name__, so the ids stay raised0-45.0 and None-120.0.
@pytest.mark.parametrize(
    ("raised", "settle"),
    [(partial(StopRequested, "SIGTERM"), SIGNAL_SETTLE_S), (None, FALLBACK_SETTLE_S)],
)
def test_run_session_settles_shorter_after_a_signal(
    tmp_path: Path, raised: Callable[[], BaseException] | None, settle: float
) -> None:
    ctx, k = make_ctx(tmp_path, start=M4Start(started_at=T0))
    k.platform.add_row("pod1", ready=True, created_at=T0)
    seen: list[tuple[str, float]] = []
    real = ctx.stop_and_wait

    def stop_and_wait(reason: str, *, settle_s: float = FALLBACK_SETTLE_S) -> dict[str, Any]:
        seen.append((reason, settle_s))
        return real(reason, settle_s=settle_s)

    ctx.stop_and_wait = stop_and_wait  # type: ignore[method-assign]

    def ok(c: SessionCtx, r: ItemResult) -> None:
        pass

    def c7(c: SessionCtx, r: ItemResult) -> None:
        if raised is not None:
            raise raised()

    table = m4.ItemTable(
        items={"c0": ok, "c7": c7, "c18": ok}, companions={}, c4_open=ok, c4_close=ok
    )
    m4.run_session(ctx, ["c0", "c7", "c18"], table)
    assert seen == [("signal" if raised is not None else "end", settle)]


def test_the_stop_covers_every_model_with_a_live_row(tmp_path: Path) -> None:
    """`teardown` runs with the first model of the serving file, and a session's stop
    may find another model's pod (a wake from elsewhere): both are stopped."""
    ctx, k = make_ctx(tmp_path)
    k.platform.add_row("pod8", ready=True)
    k.platform.add_row("pod70", model=M70, price=PRICE_70B, ready=True)
    out = ctx.stop_and_wait("end")
    assert k.runner.cli_count("stop", M8) == 1 and k.runner.cli_count("stop", M70) == 1
    assert sorted(k.platform.wakes_deleted) == sorted([M8, M70])
    assert out["still_live"] == []


@pytest.mark.parametrize(
    ("flags", "local", "ok"),
    [
        ({"mock_backend": True}, False, True),
        ({"mock_backend": True}, True, True),
        ({"dev_env": True}, True, True),
        ({"dev_env": True}, False, False),  # LOOM_ENV=dev only counts with --local
        ({"mock_backend": False, "dev_env": False}, True, False),
        ({}, True, False),
    ],
)
def test_a_rehearsal_needs_mock_pods_even_locally(
    flags: dict[str, Any], local: bool, ok: bool
) -> None:
    got = m4.check_poolmgr_env(flags, "rehearse", local=local)
    assert (got == []) is ok, got
