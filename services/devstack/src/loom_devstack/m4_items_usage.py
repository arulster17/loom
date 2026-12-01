"""M4 acceptance items on usage and billing: C4 (a counter window around C1), C5a, C5b,
C6, C15 (docs/phase1-m4-spec.md §4).

Stubs: each raises NotImplementedError with its item id until it is built. The contract
is `m4_session.py`'s; the driver registers these in `m4_acceptance.default_table()`.
The driver pauses the trickle for C4's whole window and for C5a and C5b.
"""

from __future__ import annotations

from typing import Any

from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import SessionCtx


def c4_open(ctx: SessionCtx, res: ItemResult) -> Any:
    """C4, before C1: read the engine's counters through the proxy (poolmgr container).
    Returns the state `c4_close` gets."""
    raise NotImplementedError("c4")


def c4_close(ctx: SessionCtx, res: ItemResult, state: Any) -> None:
    """C4, after C1: read the counters again, `wait_posted`, compare with usage_events
    (`ctx.shared["c1_calls"]`), the cached-prompt check."""
    raise NotImplementedError("c4")


def c5a(ctx: SessionCtx, res: ItemResult) -> None:
    """C5a: prompt hang-up after 10 content chunks."""
    raise NotImplementedError("c5a")


def c5b(ctx: SessionCtx, res: ItemResult) -> None:
    """C5b: slow reader (SO_RCVBUF 4096). Runs only when `ctx.c5b_enabled` (the driver
    records NOT RUN otherwise). Must set `ctx.shared["c5b"] = {"cut_fired": bool,
    "bytes_at_cut": int, ...}`: the driver copies it into the report's `session.c5b`,
    which C0 of the next session reads as the gate (§3 step 1)."""
    raise NotImplementedError("c5b")


def c6(ctx: SessionCtx, res: ItemResult) -> None:
    """C6: pod terminated mid-stream (`m4_pod_ops terminate` in the poolmgr container).
    8B: wait for the replacement with `ctx.wait_ready(not_pod=<killed pod id>)` (the stop
    rules apply) and put its row in `ctx.shared["c6_replacement"]`. 70B: stop the trickle
    (`ctx.trickle.stop()`) and delete the wake key before the kill."""
    raise NotImplementedError("c6")


def c15(ctx: SessionCtx, res: ItemResult) -> None:
    """C15 (8B only): the pod terminates itself at its lease, the poolmgr container
    stopped (`ctx.poolmgr.stop()` / `start()`)."""
    raise NotImplementedError("c15")
