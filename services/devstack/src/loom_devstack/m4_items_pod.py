"""M4 acceptance items on the pod itself: C7, C9 (a companion of C10), C12, C13, C14 and
its renewal half (a companion of C10), C16, C18 (docs/phase1-m4-spec.md §4).

Stubs: each raises NotImplementedError with its item id until it is built. The contract
is `m4_session.py`'s; the driver registers these in `m4_acceptance.default_table()`.
"""

from __future__ import annotations

from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import Lead, SessionCtx


def c7(ctx: SessionCtx, res: ItemResult) -> None:
    """C7: cold start recorded. The driver has sent the wake and waited (`ctx.wait_ready`,
    with §3's stop rules) before this runs: record the row's stages, `ready_at`, the
    manager's histogram, the wake's `Retry-After` (`ctx.shared["wake"]`). Also used for
    C6's replacement on the 8B (a second sample)."""
    raise NotImplementedError("c7")


def c9(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C9, during C10: nvidia-smi over SSH every 5 s and the RunPod GraphQL runtime every
    15 s, until `lead.done` is set."""
    raise NotImplementedError("c9")


def c12(ctx: SessionCtx, res: ItemResult) -> None:
    """C12: no prompt text in any log: the canaries (`ctx.report.canaries`) and C10's
    substrings (`ctx.shared["c10_substrings"]`) on stdin to a grep over SSH; counts only."""
    raise NotImplementedError("c12")


def c13(ctx: SessionCtx, res: ItemResult) -> None:
    """C13: pod setup (README 1-3) over SSH."""
    raise NotImplementedError("c13")


def c14(ctx: SessionCtx, res: ItemResult) -> None:
    """C14: sshd and lease (README 4a-b), the part before C10."""
    raise NotImplementedError("c14")


def c14_renewal(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C14's renewal half, a companion of C10 (report item `c14-renewal`): read
    `/run/loom/lease` across one renewal, the renewal counter, the S3 record. Standalone
    (`lead.standalone`, C10 not selected) it waits for one renewal itself."""
    raise NotImplementedError("c14-renewal")


def c16(ctx: SessionCtx, res: ItemResult) -> None:
    """C16: metric names and GPU fields (README 5)."""
    raise NotImplementedError("c16")


def c18(ctx: SessionCtx, res: ItemResult) -> None:
    """C18: teardown verified. The driver has already run `ctx.stop_and_wait` (its result
    is `ctx.report.stopping`); `ctx.stopping` is True, so `checkpoint` never raises.
    Also the body of `loom-m4-acceptance teardown` (`ctx.phase == "teardown"`)."""
    raise NotImplementedError("c18")
