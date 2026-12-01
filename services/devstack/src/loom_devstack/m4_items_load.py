"""M4 acceptance items on load and the CA rollover: C8 (a companion of C10), C10, C11,
C19 (docs/phase1-m4-spec.md §4, §5).

Stubs: each raises NotImplementedError with its item id until it is built. The contract
is `m4_session.py`'s; the driver registers these in `m4_acceptance.default_table()`.
"""

from __future__ import annotations

from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import Lead, SessionCtx


def c8(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C8: gateway-to-pod RTT over C1's and C10's windows (`ctx.windows["c1"]`,
    `ctx.shared["c10_windows"]`), plus 20 TCP connects from the poolmgr container; it may
    wait for `lead.done` to read C10's windows."""
    raise NotImplementedError("c8")


def c10(ctx: SessionCtx, res: ItemResult) -> None:
    """C10: the load test against the Lab (§5). Call `ctx.require_budget("c10 re-run",
    <planned s>)` before a re-run. Put 20 sampled prompt substrings in
    `ctx.shared["c10_substrings"]` (C12) and the measured windows in
    `ctx.shared["c10_windows"]` (C8, C9). In the rehearsal (`ctx.rehearsal`) a low rate."""
    raise NotImplementedError("c10")


def c11(ctx: SessionCtx, res: ItemResult) -> None:
    """C11: gateway p50 added overhead against the real pod (overhead_probe.py in the
    poolmgr container)."""
    raise NotImplementedError("c11")


def c19(ctx: SessionCtx, res: ItemResult) -> None:
    """C19: one pod CA rollover (MANUAL runbook steps 1-3 via `ctx.manual`) with a light
    canaried request loop (`ctx.canary()`)."""
    raise NotImplementedError("c19")
