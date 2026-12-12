"""M4 acceptance: serving smoke on RunPod through the real gateway.

docs/phase1-m4-spec.md §3, §4, §7.

Runs on the box in the one-shot compose service `acceptance` (`loom-deploy acceptance
--driver m4 -- run --phase 8b ...`, started detached; a dropped SSM session ends only the
log follow), and on the operator's laptop for C3's other-IP probe (`--external`):

    loom-m4-acceptance plan --phase 8b|70b       # estimate vs M4's open cap; exit 3 = refused
    loom-m4-acceptance plan --phase 70b --before-fp8-smoke [--fp8-smoke-record <path> ...] \\
        [--fp8-smoke-refused <path> ...]
        # before each FP8 smoke run: at most 2 counted runs, after a pass only for a new
        # release (§9 answer 21); M4-to-date + $1.25 x counted runs left <= the cap ($52.50)
    loom-m4-acceptance rehearse                 # mode m3, mock backend, free (§3 step 1)
    loom-m4-acceptance run --phase 8b --other-ip <ip> --c3-csr <base64> \\
        [--only c1,c4] [--json <path>]
    loom-m4-acceptance run --phase 70b --other-ip <ip> --c3-csr <base64> \\
        --fp8-smoke-record <run-record.json> [--fp8-smoke-refused <path>] \\
        [--only ...] [--json <path>]
        # the bench's run-record.json of each counted smoke run that got a pod, the
        # failed one too (at most 2), one of them passed on this release's commit (§3
        # step 3, §9 answer 21); a run with no bench record is given as --fp8-smoke <run
        # id> --fp8-smoke-usd <usd> (it counts, its result is not recorded); a run that
        # only waited for stock is not given; a run whose pods were all refused before
        # any engine started is given as --fp8-smoke-refused <its
        # refused-before-engine.json> (counted in M4-to-date, not one of the 2; §9
        # answer 20)
    loom-m4-acceptance teardown-money            # C18's money step, in the M4 mode (§9 Q17)
    loom-m4-acceptance teardown                  # C18 in mode m3, after the switch
    loom-m4-acceptance c18-look --phase 8b|70b|teardown [--kind look|late]
        # C18's later console look; `--kind late`: the teardown's late re-read (§9 Q17)
    loom-m4-acceptance verdict                   # M4's verdict from the reports (no spend)
    loom-m4-acceptance probe [--cap-usd 2.50] [--time-box-min 90] [--rep 2] [--skip-...]
        # one 8B pod, a diagnostic run with no verdict (m4_probe; mode m4-8b only)
    loom-m4-acceptance --external --c3-prepare --c3-dir <dir>
    loom-m4-acceptance --external --c3-dir <dir> --pod <ip>:<port> --server-name <pod id> \\
        --client-cert <base64>

Exit codes: 0 every item of the phase passed (C15 on the 70B is the one planned N/A) and
no stop rule fired; 1 an item failed or a stop rule fired; 2 a usage error (an `--only`
that leaves out a dependency, a missing argument); 3 `plan` refused (§6, "Bounds": never a
higher cap; the reaper's tail sets the estimate on both models, so fewer steps cannot lower
it: stop and go to the user); 4 incomplete: nothing failed, but an item was NOT RUN (a
MANUAL step's timeout, C19 left mid-rollover, C3 without the other-IP host's report) or is
missing (an `--only` run): that never passes (§9 Q11, the user's rule of 2026-12-05).
The teardown is two runs (§9 Q17, D9): `teardown-money` while the box is still in an M4
mode (the money step; refused by `loom-deploy` in mode m3), then `teardown` after the switch
(`teardown` in mode m4 exits 1 by design: C18 checks the mode m3). M4 passes only when
`verdict` exits 0 (§3, §7).

`run` also needs `--elastic-ip` (`loom-deploy acceptance --driver m4` passes it) and waits
at most 300 s for a MANUAL step. One driver at a time (`<acceptance dir>/m4.lock`).

The driver's cap is $52.50 (`m4_session.M4_CAP_USD`; the user's answer of 2026-12-11, spec
§9 Q23: one number for the driver's cap and the user's M4 total; it was $35 from 2026-12-01
and the M4 total $48 from 2026-12-05; raising the driver's cap is a code change for the
user to merge); M4's open cap is $52.50 − M4-to-date − $1.25 x the FP8 smoke runs still
allowed (PR #37). The serving files' guard must be exactly `m4_session.SERVING_GUARD_USD`,
$29.50 (spec §9 Q24). Stop rules (§3), all enforced here or in `m4_session.SessionCtx`:
the budget before each step (live pods x (planned length + `lease_ttl_s`) within M4's open
cap, a step that creates a pod counting it for at least `REAPER_TAIL_S`, 2.5 h), every
exit path (an error, SIGINT, SIGTERM, SIGHUP) stops the model and waits for no live pod
with a 630 s fallback terminate from the poolmgr container, a failed or terminated row
while waiting for readiness stops the wake, a 30 min no-capacity wait, the
time boxes from the first create (8B 157 min, 70B 135 min), MANUAL steps at most 300 s,
and the one-a-minute canaried trickle between steps, paused in counter windows.

Items live in five modules (`m4_items_tls`, `m4_items_usage`, `m4_items_pod`,
`m4_items_load`, `m4_c18`) behind the contract in `m4_session`; this module owns C0, the order, the
selection, the plan, the report and the CLI.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import datetime as dt
import ipaddress
import json
import math
import os
import re
import secrets
import signal
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from loom_devstack import (
    m4_c18,
    m4_items_load,
    m4_items_pod,
    m4_items_tls,
    m4_items_usage,
    m4_lab,
    m4_local,
    m4_requests,
)
from loom_devstack.acceptance import AcceptanceError, ItemResult, say
from loom_devstack.m4_session import (
    ACCEPTANCE_DIR,
    FALLBACK_SETTLE_S,
    FP8_SMOKE_CAP_USD,
    ITEMS,
    M4_CAP_REASON,
    M4_CAP_USD,
    MANUAL_TIMEOUT_S,
    MAX_SMOKE_RUNS,
    MODEL_OF,
    PAID_ITEMS,
    PENDING,
    PLANNED_NA,
    POLL_S,
    PRICE_CEILING_USD_PER_H,
    REAPER_TAIL_S,
    REHEARSE_ITEMS,
    RENEWAL,
    SERVING_BALANCE_MAX_USD,
    SERVING_GUARD_USD,
    SERVING_MODE,
    SIGNAL_SETTLE_S,
    START_FILE,
    TIME_BOX_S,
    Lead,
    M4Report,
    M4Start,
    NotRun,
    Pending,
    PodRow,
    SessionCtx,
    SessionStop,
    SmokeRun,
    SmokeStart,
    StopRequested,
    Timing,
    billed_micros,
    c5b_problems,
    companion_join_s,
    expected_items,
    m4_to_date_micros,
    open_cap_micros,
    redact,
    smoke_run_json,
    usd,
    usd_micros,
)

# ---------------------------------------------------------------------------- items

TITLES = {
    "c0": "Preflight: release, serving file, prerequisites, budget, CSR, MANUAL confirmations",
    "c1": "mTLS path through the real gateway (wake 503, the SDK's four calls)",
    "c2": "Refused without our client certificate (no cert, throwaway CA, no token)",
    "c3": "Refused from another IP with a valid client certificate (laptop, MANUAL)",
    "c4": "Usage equals the engine's tokens, completed requests, cached prompt",
    "c5a": "Usage on a client abort: prompt hang-up",
    "c5b": "Usage on a client abort: slow reader cut (client_too_slow)",
    "c6": "Exact usage when the pod is terminated mid-stream",
    "c7": "Cold start recorded (wake, stages, ready before bootstrap_timeout_s)",
    "c8": "Gateway-to-pod RTT recorded",
    "c9": "GPU metrics recorded (nvidia-smi and the RunPod API)",
    "c10": "Load test against the Lab (TTFT, TPOT, tokens/s, errors)",
    "c11": "Gateway p50 added overhead < 10 ms against the real pod",
    "c12": "No prompt text in any log (pod and containers)",
    "c13": "Pod setup (README 1-3)",
    "c14": "sshd and lease (README 4a-b)",
    RENEWAL: "Lease renewal across C10 (README 4b, C14's second half)",
    "c15": "The pod terminates itself at its lease (README 4c)",
    "c16": "Metric names and GPU fields (README 5)",
    "c17": "SIGHUP during a stream (README 6)",
    "c18": "Teardown verified",
    "c19": "One pod CA rollover against a real pod (MANUAL runbook steps 1-3)",
}
ALWAYS = ("c0", "c7", "c18")  # the preflight, the wake, the teardown
TENANT_PREFIX = "m4 acceptance "  # the driver's own test tenants (§5); C0 ignores their keys
# Holds `loom-poolmgr reset` clears; C0 refuses a session while the model has one.
ADMIN_HOLDS = ("crash_loop", "spend_cap", "price_too_high")
# §3: "`--only` refuses a selection that leaves out an item it depends on". All of:
DEPENDS = {
    "c4": ("c1",),  # C4's counters bracket C1's calls
    "c15": ("c6",),  # C15 runs on C6's replacement
    "c3": ("c10",),  # overlapped with C10 so it costs no pod time
    "c8": ("c10",),  # C10's windows
    "c9": ("c10",),  # during C10
    "c12": ("c13",),  # engine.log's size before the run (§4 C12: it grew during the run)
}
# C12 looks for the prompts of these items: a selection without any of them would pass
# C12 on nothing, so it needs at least one (the trickle's alone are not enough).
C12_SOURCES = ("c1", "c4", "c5a", "c5b", "c10", "c17", "c19")


@dataclass(frozen=True)
class Step:
    """One step of a session (§3 "Steps within a session"). `planned_s` is the planned
    length, MANUAL waits included, for the budget rule (§6's table at one attempt; C10's
    re-runs check the budget again through `ctx.require_budget`). C10's is
    `m4_items_load.attempt_planned_s` of the phase's set plus its preflights (both paths,
    3 repetitions each: 8B 6 x (255 + 60 + 30) + 3 x 20 + 30 = 2160 s; 70B 6 x (180 + 90 +
    30) + 3 x 20 + 30 = 1890 s); C11's holds its 400 pairs in 20 epochs, each with a
    rotation and 2 warm pairs (§6)."""

    key: str
    planned_s: float
    inner: tuple[str, ...] = ()  # run inside the window (C4 around C1)
    companions: tuple[str, ...] = ()  # overlapped with the lead item (C10's)
    quiet: bool = False  # a counter window: the trickle is paused
    creates: bool = False  # the step creates a pod (the wake, C6's 8B replacement)


C10_COMPANIONS = ("c3", "c8", "c9", RENEWAL)

STEPS: dict[str, tuple[Step, ...]] = {
    # 8B: C7; C13, C14; C4 opens, C1, C4 closes; C2; C5; C16; C17; C11; C10 with C3, C8,
    # C9 and C14's renewal; C19; C12; C6; C15 last; C18 (in the exit path).
    "8b": (
        Step("c7", 420, creates=True),
        Step("c13", 120),
        Step("c14", 120),
        Step("c4", 300, inner=("c1",), quiet=True),
        Step("c2", 120),
        Step("c5a", 180, quiet=True),
        Step("c5b", 240, quiet=True),
        Step("c16", 60),
        Step("c17", 120),
        Step("c11", 180, quiet=True),
        Step("c10", 2160, companions=C10_COMPANIONS),
        Step("c19", 1200),
        Step("c12", 180),
        Step("c6", 420, creates=True),
        Step("c15", 1320),
    ),
    # 70B: the same up to C12; C6 last (it ends the pod); no C15.
    "70b": (
        Step("c7", 810, creates=True),
        Step("c13", 120),
        Step("c14", 120),
        Step("c4", 300, inner=("c1",), quiet=True),
        Step("c2", 120),
        Step("c5a", 240, quiet=True),
        Step("c5b", 300, quiet=True),
        Step("c16", 60),
        Step("c17", 120),
        Step("c11", 240, quiet=True),
        Step("c10", 1890, companions=C10_COMPANIONS),
        Step("c19", 1200),
        Step("c12", 180),
        Step("c6", 60),
    ),
    "rehearse": (
        Step("c7", 120, creates=True),
        Step("c4", 300, inner=("c1",), quiet=True),
        Step("c5a", 180, quiet=True),
        Step("c5b", 240, quiet=True),
        Step("c11", 180, quiet=True),
        # One pair of the 8B set's rep 2 at its own window (m4_items_load.REHEARSAL_REP):
        # 2 x (255 + 60 + 30) + 20 + 30 s of preflights (§3 step 1, §5).
        Step("c10", 740),
    ),
}
# §6: the plan and the time boxes keep two C10 re-runs (the box caps the plan's length),
# so §9 Q11's change ("A miss is a fail": at most one re-run, after an invalid attempt)
# lowers no money check: it only makes the plan more conservative.
C10_PLAN_RERUNS = 2


class UsageError(ValueError):
    pass


def phase_items(phase: str) -> frozenset[str]:
    return REHEARSE_ITEMS if phase == "rehearse" else PAID_ITEMS[phase]


def select_items(phase: str, only: str | None) -> list[str]:
    """The items a session runs, in run order. `--only` is a comma-separated list
    (spaces around an item ignored); C0, C7 and C18 always run. Refused (UsageError): an
    empty or unknown item, an item not of this phase (C15 on the 70B), a selection that
    leaves out a dependency (`DEPENDS`; C12 needs one of `C12_SOURCES`)."""
    allowed = phase_items(phase)
    if only is None:
        chosen = set(allowed)
    else:
        picked = [i.strip().lower() for i in only.split(",")]
        if "" in picked:
            raise UsageError(f"--only {only!r}: an empty item")
        unknown = [i for i in picked if i not in ITEMS]
        if unknown:
            raise UsageError(f"--only: not items: {unknown} (items: {', '.join(ITEMS)})")
        other = [i for i in picked if i not in allowed]
        if other:
            raise UsageError(f"--only: not items of the {phase} session: {other}")
        chosen = set(picked) | set(ALWAYS)
    missing = {
        item: [d for d in deps if d not in chosen]
        for item, deps in DEPENDS.items()
        if item in chosen and any(d not in chosen for d in deps)
    }
    if missing:
        detail = "; ".join(f"{i} needs {', '.join(d)}" for i, d in sorted(missing.items()))
        raise UsageError(f"--only leaves out a dependency: {detail}")
    if "c12" in chosen and not any(s in chosen for s in C12_SOURCES):
        raise UsageError(
            "--only leaves out a dependency: c12 needs at least one of "
            f"{', '.join(C12_SOURCES)} (the prompts it looks for)"
        )
    return [i for i in run_order(phase) if i in chosen]


def run_order(phase: str) -> list[str]:
    """Every item of the phase in the order the session runs them (C0 first, C18 last;
    companions right after their lead)."""
    order = ["c0"]
    for step in STEPS[phase]:
        for i in (step.key, *step.inner, *step.companions):
            if i == RENEWAL:
                continue
            if i in phase_items(phase) and i not in order:
                order.append(i)
    order.append("c18")
    return order


def session_steps(phase: str, selected: Iterable[str]) -> list[Step]:
    """The steps a selection runs. C14's renewal half goes with C10 when both are
    selected, and stands alone in C10's place when C14 is selected without C10."""
    chosen = set(selected)
    out: list[Step] = []
    for step in STEPS[phase]:
        if step.key == "c10" and "c10" not in chosen:
            if "c14" in chosen and RENEWAL in step.companions:
                out.append(Step(RENEWAL, step.planned_s // 2))
            continue
        if step.key in chosen or any(i in chosen for i in step.inner):
            comps = tuple(
                c for c in step.companions if (c in chosen) or (c == RENEWAL and "c14" in chosen)
            )
            out.append(Step(step.key, step.planned_s, step.inner, comps, step.quiet, step.creates))
    return out


# ---------------------------------------------------------------------------- the item table

ItemFn = Callable[[SessionCtx, ItemResult], None]
CompanionFn = Callable[[SessionCtx, ItemResult, Lead], None]


@dataclass
class ItemTable:
    """Where each item's code lives. `default_table()` maps them to the four item
    modules; tests pass fakes."""

    items: dict[str, ItemFn]
    companions: dict[str, CompanionFn]
    c4_open: Callable[[SessionCtx, ItemResult], Any]
    c4_close: Callable[[SessionCtx, ItemResult, Any], None]


def default_table() -> ItemTable:
    return ItemTable(
        items={
            "c0": c0,
            "c1": m4_items_tls.c1,
            "c2": m4_items_tls.c2,
            "c17": m4_items_tls.c17,
            "c5a": m4_items_usage.c5a,
            "c5b": m4_items_usage.c5b,
            "c6": m4_items_usage.c6,
            "c15": m4_items_usage.c15,
            "c7": m4_items_pod.c7,
            "c12": m4_items_pod.c12,
            "c13": m4_items_pod.c13,
            "c14": m4_items_pod.c14,
            "c16": m4_items_pod.c16,
            "c18": m4_c18.c18,
            "c10": m4_items_load.c10,
            "c11": m4_items_load.c11,
            "c19": m4_items_load.c19,
        },
        companions={
            "c3": m4_items_tls.c3,
            "c8": m4_items_load.c8,
            "c9": m4_items_pod.c9,
            RENEWAL: m4_items_pod.c14_renewal,
        },
        c4_open=m4_items_usage.c4_open,
        c4_close=m4_items_usage.c4_close,
    )


# ---------------------------------------------------------------------------- the plan (§3, §6)


@dataclass(frozen=True)
class PlanVerdict:
    phase: str
    session_s: float  # planned, re-runs included, at most the time box
    estimate_micros: int  # max(session_s + lease_ttl_s, reaper tail) at the price ceiling
    to_date_micros: int
    open_cap_micros: int
    smoke_runs_left: int

    @property
    def ok(self) -> bool:
        return self.estimate_micros <= self.open_cap_micros

    def to_json(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "ok": self.ok,
            "session_s": self.session_s,
            "estimate_usd": usd(self.estimate_micros),
            "m4_to_date_usd": usd(self.to_date_micros),
            "open_cap_usd": usd(self.open_cap_micros),
            "cap_usd": str(M4_CAP_USD),
            "cap_reason": M4_CAP_REASON,
            "fp8_smoke_held_out": self.smoke_runs_left > 0,
            "fp8_smoke_runs_left": self.smoke_runs_left,
        }


def plan_verdict(
    phase: str,
    selected: Iterable[str],
    rows: Iterable[PodRow],
    start: M4Start,
    now: dt.datetime,
    *,
    lease_ttl_s: float,
    smoke_runs: Sequence[SmokeRun] = (),
) -> PlanVerdict:
    """§3, §6: the session's planned length (its steps, C10's re-runs, at most the time
    box) plus `lease_ttl_s`, but at least the reaper's tail (`REAPER_TAIL_S`, 2.5 h: a
    wake whose manager is lost before the container starts, §6 "Lost manager"), at the
    phase's price ceiling, must fit in M4's open cap ($52.50 − M4-to-date − $1.25 x the FP8
    smoke runs still allowed). `smoke_runs` are the
    runs given on the command line (the 70B's): added to the ones `start` records. A
    counted run not yet used is still held out after a pass, since §9 answer 21 lets one
    more start for a new 70B release."""
    steps = session_steps(phase, selected)
    planned = sum(s.planned_s for s in steps)
    planned += C10_PLAN_RERUNS * sum(s.planned_s for s in steps if s.key == "c10")
    session_s = min(planned, TIME_BOX_S[phase])
    price = usd_micros(PRICE_CEILING_USD_PER_H[phase])
    estimate = int(
        (
            Decimal(price) * Decimal(str(max(session_s + lease_ttl_s, REAPER_TAIL_S))) / 3600
        ).to_integral_value(rounding=ROUND_CEILING)
    )
    if smoke_runs:
        start = start.with_runs(smoke_runs)
    to_date = m4_to_date_micros(
        list(rows),
        started_at=start.started_at,
        smoke_micros=start.smoke_micros,
        now=now,
    )
    left = start.smoke_runs_left
    return PlanVerdict(
        phase,
        session_s,
        estimate,
        to_date,
        open_cap_micros(to_date, smoke_runs_left=left),
        left,
    )


@dataclass(frozen=True)
class SmokeRoomVerdict:
    """§3's stop rules before an FP8 smoke run (§9 answers 20 and 21): may one more start?"""

    to_date_micros: int  # M4-to-date: serving pods + every smoke run so far, refused too
    smoke_runs_left: int  # counted runs not yet used (refused runs are not counted)
    # Why no counted run may start on this release (`M4Start.next_smoke_refusal`: two
    # counted runs, a pass on this release, a result or commit not recorded); None: one may.
    run_refused: str | None = None
    release: str | None = None  # the release on the box

    @property
    def held_micros(self) -> int:
        return self.smoke_runs_left * usd_micros(FP8_SMOKE_CAP_USD)

    @property
    def ok(self) -> bool:
        return (
            self.run_refused is None
            and self.smoke_runs_left >= 1
            and open_cap_micros(self.to_date_micros, smoke_runs_left=self.smoke_runs_left) >= 0
        )

    def to_json(self) -> dict[str, Any]:
        if self.run_refused is not None:
            why: str | None = self.run_refused
        elif self.smoke_runs_left < 1:
            why = f"{MAX_SMOKE_RUNS} counted FP8 smoke runs have run: stop and go to the owner"
        elif not self.ok:
            total = usd(self.to_date_micros + self.held_micros)
            why = (
                f"M4-to-date {usd(self.to_date_micros)} + ${FP8_SMOKE_CAP_USD} x"
                f" {self.smoke_runs_left} run(s) still allowed = {total}"
                f" > ${M4_CAP_USD}: stop and report to the owner (§3, §9 answer 20)"
            )
        else:
            why = None
        return {
            "check": "before-fp8-smoke",
            "ok": self.ok,
            "release": self.release,
            "m4_to_date_usd": usd(self.to_date_micros),
            "fp8_smoke_runs_left": self.smoke_runs_left,
            "held_out_usd": usd(self.held_micros),
            "cap_usd": str(M4_CAP_USD),
            "refused": why,
        }


def smoke_room_verdict(
    rows: Iterable[PodRow],
    start: M4Start,
    now: dt.datetime,
    *,
    smoke_runs: Sequence[SmokeRun] = (),
    release: str | None = None,
) -> SmokeRoomVerdict:
    """§3's stop rules before any FP8 smoke run (`plan --before-fp8-smoke`).

    First, may a counted run start at all on `release`, the release on the box
    (`M4Start.next_smoke_refusal`, §9 answer 21, the owner's "One more after a pass"):
    at most two counted runs in all, and after a pass only for a new release (the box's
    release differs from the commit the passed run was made on), read from the bench's
    records only. Then the money: M4-to-date
    (the serving pods since M4's start, and every smoke run so far as given, a run refused
    before its engine started too) + $1.25 x the counted runs still allowed must be at
    most the cap (`M4_CAP_USD`, $52.50 since 2026-12-11; $35 before). A refused run is
    not one of the two (§9 answer 20), so its cost is not held out ahead: without this
    check, refused runs could take M4 past the cap before the 70B's C0. Who needs it: the
    owner, whose cap for M4 must hold by plan. The $1.25 is the smoke's cap
    (`FP8_SMOKE_CAP_USD`, `runbook-runpod.md`), the cap the driver's (`M4_CAP_USD`); both
    are §3's own numbers, not new ones. After a pass on an older
    release one counted run may still start, so its $1.25 is still held out (r = 1)."""
    given = start.with_runs(smoke_runs)
    to_date = m4_to_date_micros(
        list(rows), started_at=given.started_at, smoke_micros=given.smoke_micros, now=now
    )
    return SmokeRoomVerdict(
        to_date, given.smoke_runs_left, given.next_smoke_refusal(release), release
    )


# The bench's record of a run whose pods were all refused before any engine started
# (bench/src/loom_bench/refused_pods.py, `RECORD_KIND`), and the smoke spec it must be of.
REFUSED_RECORD_KIND = "loom-bench/refused-before-engine/1"
FP8_SMOKE_EXPERIMENT = "runpod-smoke-fp8"
# The bench's own record of every run (bench/src/loom_bench/run_record.py,
# `RUN_RECORD_KIND`): a counted smoke run's id, cost, commit and pass rule facts.
RUN_RECORD_KIND = "loom-bench/run-record/1"
# §3 step 3's pass rule (docs/runbook-runpod.md, "Before the 70B FP8 run"): both cells'
# `engine_started`, `quality` events for both, a `gate` event for the FP8 cell with a
# measured divergence, and no `quality_failed` or `divergence_failed`. The cells are
# runpod-smoke-fp8.yaml's variants (no knobs, so the cell keys are the variant names).
FP8_SMOKE_CELLS = ("vllm", "vllm-fp8")
FP8_SMOKE_CANDIDATE = "vllm-fp8"
# The bench's pod_create_unknown reason (loom_bench.refused_pods.UNKNOWN_REASON).
UNKNOWN_CREATE_REASON = "create_unknown"


def _record_doc(path: str | Path, where: str, kind: str) -> dict[str, Any]:
    """A bench record of `kind` and of `runpod-smoke-fp8`; UsageError otherwise."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise UsageError(f"{where}: cannot read it ({e})") from None
    if not isinstance(doc, dict) or doc.get("kind") != kind:
        raise UsageError(f"{where}: not a bench {kind} record")
    if doc.get("experiment") != FP8_SMOKE_EXPERIMENT:
        raise UsageError(f"{where}: a run of {doc.get('experiment')!r}, not {FP8_SMOKE_EXPERIMENT}")
    run_id = doc.get("experiment_id")
    if not isinstance(run_id, str) or not run_id:
        raise UsageError(f"{where}: no experiment_id")
    return doc


def _record_cost(doc: Mapping[str, Any], where: str) -> Decimal:
    try:
        cost = Decimal(str(doc.get("spent_usd")))
    except InvalidOperation:
        raise UsageError(f"{where}: spent_usd {doc.get('spent_usd')!r} is not a number") from None
    if not cost.is_finite() or cost < 0:
        raise UsageError(f"{where}: spent_usd {cost} is not a cost")
    return cost


def check_cost_complete(
    where: str, cost: Decimal, pods: Sequence[Mapping[str, Any]], excludes: Iterable[Any]
) -> None:
    """Refuse (UsageError, for the owner) a smoke run whose recorded cost is known to be
    too low, or not known to be complete, so that M4-to-date would be too low and the
    cap (`M4_CAP_USD`) would no longer hold by plan:
    - a cost that leaves something out (`excludes`: a persistent volume's charge);
    - a pod refused at create whose terminate did not go through (`terminated` not True;
      a missing field counts as not terminated): it never became a host, so the run's
      teardown does not know it, and it can bill until its TTL watchdog or the reaper
      stops it; the bench accrued it only up to the failed terminate;
    - a create whose pod is not known (`create_unknown`): the create got no usable
      answer and the search by name failed or found no pod; a billed pod may exist that
      the bench recorded at $0 (the same as `terminated: false`).
    (A pod refused at `start` is a host: the runner's teardown terminates it, and its own
    spend rows count it until then.)"""
    unknown = sorted(str(p.get("pod")) for p in pods if p.get("reason") == UNKNOWN_CREATE_REASON)
    if unknown:
        raise UsageError(
            f"{where}: create(s) of pod name(s) {', '.join(unknown)} got no usable answer and"
            " the search by name failed or found no pod, so whether RunPod made a pod is not"
            " known and the bench recorded $0 for it: M4-to-date could be too low. Check"
            " RunPod's pod list for a pod of that name and RunPod's billing for its charge,"
            " and take both to the owner, who decides how the run counts (§9 answer 20)"
        )
    excluded = sorted(
        {str(x) for x in excludes} | {str(p["excludes"]) for p in pods if p.get("excludes")}
    )
    if excluded:
        raise UsageError(
            f"{where}: its cost {cost} leaves out the {', '.join(excluded)}, so M4-to-date"
            " would be too low; take the charge from RunPod's billing to the owner, who"
            " decides how it counts (§9 answer 20)"
        )
    loose = sorted(
        str(p.get("pod"))
        for p in pods
        if p.get("stage") == "create" and p.get("terminated") is not True
    )
    if loose:
        raise UsageError(
            f"{where}: pod(s) {', '.join(loose)} refused at create were not terminated (the"
            " terminate failed), so its cost counts only up to that failed terminate and"
            " M4-to-date would be too low; check in RunPod that each is gone, read its charge"
            " in RunPod's billing, and take it to the owner, who decides how it counts"
            " (§9 answer 20)"
        )


def _divergence_measured(reasons: Iterable[Any]) -> bool:
    """A gate's reasons say its divergence was measured: a `divergence: ...` reason that
    is not `not measured...` nor `not in this suite` (loom_bench.quality.gate)."""
    for r in reasons:
        text = str(r)
        if text.startswith("divergence: "):
            verdict = text.removeprefix("divergence: ")
            return not (verdict.startswith("not measured") or verdict == "not in this suite")
    return False


def smoke_checks(doc: Mapping[str, Any]) -> list[str]:
    """§3 step 3's pass rule applied to a bench run record: the checks it fails (none:
    the run passed). Also the run's status must be `completed` (the bench reached the
    run's end): my reading, at least as strict as the runbook's list."""
    failed: list[str] = []
    if doc.get("status") != "completed":
        failed.append(f"the run's status is {doc.get('status')!r}, not completed")
    started = set(doc.get("engine_started_cells") or ())
    quality = set(doc.get("quality_cells") or ())
    for cell in FP8_SMOKE_CELLS:
        if cell not in started:
            failed.append(f"no engine_started event for {cell}")
        if cell not in quality:
            failed.append(f"no quality event for {cell}")
    gates = [
        g
        for g in doc.get("gates") or ()
        if isinstance(g, Mapping) and g.get("cell") == FP8_SMOKE_CANDIDATE
    ]
    if not gates:
        failed.append(f"no gate event for {FP8_SMOKE_CANDIDATE}")
    elif not any(_divergence_measured(g.get("reasons") or ()) for g in gates):
        failed.append(f"the gate event for {FP8_SMOKE_CANDIDATE} has no measured divergence")
    for key, what in (
        ("quality_failed_cells", "quality_failed"),
        ("divergence_failed_cells", "divergence_failed"),
    ):
        cells = list(doc.get(key) or ())
        if cells:
            failed.append(f"{what} for {', '.join(map(str, cells))}")
    return failed


def smoke_record_run(path: str | Path) -> SmokeRun:
    """A counted FP8 smoke run from the bench's own `run-record.json`
    (`--fp8-smoke-record`): its id, its cost (the bench's recorded spend, an estimate),
    the commit it ran on and whether it passed §3 step 3's pass rule (`smoke_checks`).
    The commit is taken only when the bench recorded a 40-hex sha and a clean tree
    (`git_dirty` false); otherwise it is None, and a pass without a commit cannot count
    as this release's smoke nor let a second counted run start (§9 answer 21). Raises
    UsageError when the file is not such a record of `runpod-smoke-fp8`, when its cost
    is known to be too low or not known to be complete (`check_cost_complete`), or when
    it is the record of a run whose pods were all refused before any engine started
    (that run is given only by its `refused-before-engine.json`, `refused_smoke_run`)."""
    where = f"--fp8-smoke-record {path}"
    doc = _record_doc(path, where, RUN_RECORD_KIND)
    cost = _record_cost(doc, where)
    pods = [p for p in doc.get("refused_pods") or () if isinstance(p, Mapping)]
    unknown = [
        {"pod": n, "reason": UNKNOWN_CREATE_REASON} for n in doc.get("unknown_creates") or ()
    ]
    check_cost_complete(where, cost, [*pods, *unknown], ())
    if (doc.get("refused_pods") or doc.get("unknown_creates")) and not doc.get(
        "engine_started_cells"
    ):
        # The bench wrote this run's `refused-before-engine.json` too (runner.py
        # `_write_run_records`: a `pod_refused` or `pod_create_unknown` event and no
        # `engine_started`), and such a run is not one of the two (§9 answer 20). Taken
        # here it would count, so which of its two records came first would decide
        # whether it uses a run: only the refused record is taken for it.
        raise UsageError(
            f"{where}: the run's pods were all refused before any engine started, so it is"
            " not one of the two FP8 smoke runs (§9 answer 20); give that run's"
            " refused-before-engine.json (in the same run directory) with"
            " --fp8-smoke-refused instead"
        )
    sha = doc.get("git_sha")
    clean = doc.get("git_dirty") is False
    commit = sha if isinstance(sha, str) and SHA.fullmatch(sha) and clean else None
    failed = smoke_checks(doc)
    # A run that got no pod and spent nothing (it only waited for stock, or the bench's
    # planner refused it) is not one of the two (§3 step 3). Read from the record only:
    # `pods_seen` empty (a record without the field counts as having had a pod) and no
    # engine, refused pod or unknown create.
    no_pod = (
        doc.get("pods_seen") == []
        and cost == 0
        and not doc.get("engine_started_cells")
        and not pods
        and not unknown
    )
    return SmokeRun(
        str(doc["experiment_id"]),
        cost,
        commit=commit,
        passed=not failed,
        failed_checks=tuple(failed),
        started_at=record_time(doc, "started_at", where),
        ended_at=record_time(doc, "ended_at", where),
        no_pod=no_pod,
    )


def record_time(doc: Mapping[str, Any], key: str, where: str) -> dt.datetime | None:
    """A bench record's `started_at` or `ended_at` (ISO, with its zone); None when the
    record has none (written before the bench kept them); UsageError when it is there
    but not such a time."""
    value = doc.get(key)
    if value is None:
        return None
    try:
        at = dt.datetime.fromisoformat(str(value))
    except ValueError:
        raise UsageError(f"{where}: {key} {value!r} is not a time") from None
    if at.tzinfo is None:
        raise UsageError(f"{where}: {key} {value!r} has no time zone")
    return at


def refused_smoke_run(path: str | Path) -> SmokeRun:
    """The FP8 smoke run a bench `refused-before-engine.json` records: §9 answer 20 (the
    owner, 2026-12-11), "A pod refused before the engine starts is not one of the two
    FP8 smoke runs; record it with its cost". The bench writes that file only when the
    run's own events show a `pod_refused` and no `engine_started`; a run without it is
    given as `--fp8-smoke` and counts (the stricter reading). Raises UsageError when the
    file is not such a record of `runpod-smoke-fp8`: it never turns into a pass."""
    where = f"--fp8-smoke-refused {path}"
    doc = _record_doc(path, where, REFUSED_RECORD_KIND)
    if doc.get("engine_started") is not False:
        raise UsageError(f"{where}: does not say that no engine started")
    run_id = str(doc["experiment_id"])
    cost = _record_cost(doc, where)
    pods = doc.get("pods")
    if not isinstance(pods, list) or not pods:
        raise UsageError(f"{where}: names no refused pod")
    kept: list[dict[str, Any]] = []
    for pod in pods:
        if not (
            isinstance(pod, dict)
            and isinstance(pod.get("pod"), str)
            and pod["pod"]
            and isinstance(pod.get("reason"), str)
            and pod.get("stage") in ("create", "start")
        ):
            raise UsageError(f"{where}: a refused pod without its id, reason and stage: {pod!r}")
        kept.append(
            {
                k: pod.get(k)
                for k in ("pod", "reason", "stage", "error", "accrued_micros", "terminated")
            }
        )
    # A cost known to be too low, or not known to be complete, would make M4-to-date too
    # low, so the cap (`M4_CAP_USD`) would no longer hold by plan: refused, for the owner.
    unknown = [
        {"pod": n, "reason": UNKNOWN_CREATE_REASON} for n in doc.get("unknown_creates") or ()
    ]
    check_cost_complete(where, cost, [*pods, *unknown], doc.get("spent_excludes") or ())
    return SmokeRun(
        run_id,
        cost,
        tuple(kept),
        started_at=record_time(doc, "started_at", where),
        ended_at=record_time(doc, "ended_at", where),
    )


REFUSED_HELP = (
    "70B: the bench's refused-before-engine.json of an FP8 smoke run whose pods were all"
    " refused before any engine started (its cost counts in M4-to-date; it is not one of"
    " the two runs, §9 answer 20); once per such run"
)
RECORD_HELP = (
    "the bench's run-record.json of an FP8 smoke run (its id, cost, commit and whether it"
    " passed are read from it; §3 step 3, §9 answer 21); once per such run; not for a run"
    " whose pods were all refused before any engine started (give its"
    " refused-before-engine.json with --fp8-smoke-refused)"
)


def smoke_runs_of(args: Any) -> list[SmokeRun]:
    """The `--fp8-smoke <run id> --fp8-smoke-usd <usd>` pairs, one per smoke run (`plan`
    takes the costs alone; such a run's result and commit are not recorded), then each
    `--fp8-smoke-record <path>` run (counted unless its record shows it got no pod; its
    id, cost, commit, times and pass from the bench's own record), then each
    `--fp8-smoke-refused <path>` run (refused before any engine started: counted in
    M4-to-date, not one of the two). Raises UsageError on
    unpaired or more than two counted runs, a bad record, or a run id given twice."""
    ids = list(getattr(args, "fp8_smoke", None) or [])
    costs = [Decimal(str(c)) for c in (getattr(args, "fp8_smoke_usd", None) or [])]
    if ids and len(ids) != len(costs):
        raise UsageError(
            f"--fp8-smoke and --fp8-smoke-usd come in pairs, one per smoke run: {len(ids)}"
            f" run id(s), {len(costs)} cost(s)"
        )
    records = list(getattr(args, "fp8_smoke_record", None) or [])
    if len(costs) > MAX_SMOKE_RUNS:
        raise UsageError(f"at most {MAX_SMOKE_RUNS} counted FP8 smoke runs (§3), got {len(costs)}")
    if not ids:
        ids = [f"run-{i + 1}" for i in range(len(costs))]
    runs = [SmokeRun(i, c) for i, c in zip(ids, costs, strict=True)]
    runs += [smoke_record_run(p) for p in records]
    counted = sum(r.counted for r in runs)
    if counted > MAX_SMOKE_RUNS:  # a record of a run that got no pod is not counted
        raise UsageError(f"at most {MAX_SMOKE_RUNS} counted FP8 smoke runs (§3), got {counted}")
    runs += [refused_smoke_run(p) for p in getattr(args, "fp8_smoke_refused", None) or []]
    seen = [r.run_id for r in runs]
    twice = sorted({i for i in seen if seen.count(i) > 1})
    if twice:
        raise UsageError(f"FP8 smoke run(s) given twice: {', '.join(twice)}")
    return runs


# ---------------------------------------------------------------------------- C0's checks


def check_csr(b64: str | None) -> dict[str, Any]:
    """§4 C0: C3's CSR parses (base64 of DER, or of PEM), its self-signature verifies and
    its key is EC P-256. Returns public facts for the report; raises AcceptanceError."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    if not b64:
        raise AcceptanceError("--c3-csr is missing")
    try:
        raw = base64.b64decode(b64.strip(), validate=True)
    except (binascii.Error, ValueError) as e:
        raise AcceptanceError(f"--c3-csr is not base64: {e}") from None
    try:
        csr = (
            x509.load_pem_x509_csr(raw)
            if raw.lstrip().startswith(b"-----BEGIN")
            else x509.load_der_x509_csr(raw)
        )
    except ValueError as e:
        raise AcceptanceError(f"--c3-csr does not parse as a CSR: {e}") from None
    if not csr.is_signature_valid:
        raise AcceptanceError("--c3-csr: its self-signature does not verify")
    key = csr.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise AcceptanceError("--c3-csr: the key is not EC P-256")
    spki = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    digest = hashes.Hash(hashes.SHA256())
    digest.update(spki)
    return {"key": "EC P-256", "spki_sha256": digest.finalize().hex()}


SHA = re.compile(r"[0-9a-f]{40}")


def check_release(doc: dict[str, Any] | None, release: str | None, phase: str) -> list[str]:
    """§4 C0, P8, P10: `release.json` as `loom-deploy acceptance --driver m4` copies it into
    the acceptance directory. The release is the one given, a 40-hex sha built by the
    `images` workflow (main only, so a clean commit of main), and the serving mode is the
    phase's."""
    if doc is None:
        return ["release.json is missing from the acceptance directory (loom-deploy, P12)"]
    out = []
    rel = str(doc.get("release") or "")
    if not SHA.fullmatch(rel):
        out.append(f"release.json's release {rel!r} is not a 40-hex sha")
    if release and rel != release:
        out.append(f"release.json's release {rel[:12]} is not --release {release[:12]}")
    mode = doc.get("serving") or "m3"
    if mode != SERVING_MODE[phase]:
        out.append(
            f"the box runs serving mode {mode}, the {phase} session needs {SERVING_MODE[phase]}"
        )
    if phase in ("8b", "70b") and not (doc.get("manifest") or {}).get("podproxy_bundle"):
        out.append("the release's manifest names no podproxy_bundle (P8)")
    return out


def check_serving(
    cfg: Any, phase: str, *, elastic_ip: str | None, earlier_months_micros: int
) -> list[str]:
    """§3 "Serving files", §4 C0: the serving file the manager runs is the phase's."""
    out: list[str] = []
    if phase == "rehearse":
        if cfg.provider == "runpod":
            out.append("the rehearsal runs on the mock backend, the serving file says runpod")
        return out
    model = MODEL_OF[phase]
    if cfg.provider != "runpod":
        out.append(f"provider {cfg.provider}, not runpod")
    if set(cfg.models) != {model}:
        out.append(f"models {sorted(cfg.models)}, not exactly {model}")
    cidrs = list(cfg.network.gateway_egress_cidrs)
    if elastic_ip is not None:
        if cidrs != [f"{elastic_ip}/32"]:
            out.append(f"gateway_egress_cidrs {cidrs} is not [<Elastic IP>/32]")
    elif len(cidrs) != 1 or not cidrs[0].endswith("/32"):
        out.append(f"gateway_egress_cidrs {cidrs} is not one /32")
    want = {
        "spend.max_price_ratio": (cfg.spend.max_price_ratio, 1.05),
        "lifecycle.max_replacements_per_hour": (cfg.lifecycle.max_replacements_per_hour, 1),
        "lifecycle.lease_ttl_s": (cfg.lifecycle.lease_ttl_s, 1200),
        "health.bootstrap_timeout_s": (cfg.health.bootstrap_timeout_s, 1200),
    }
    m = cfg.models.get(model)
    if m is not None:
        want[f"models.{model}.idle_stop_s"] = (m.idle_stop_s, 600)
        want[f"models.{model}.max_replicas"] = (m.max_replicas, 1)
    for name, (got, exp) in want.items():
        if got != exp:
            out.append(f"{name} is {got}, not {exp}")
    # §3 "Serving files", §9 Q24: the guard is exactly SERVING_GUARD_USD ($29.50), and it
    # is also at most $29.50 less M4's spend in earlier UTC months, which the guard cannot
    # see. Both checks apply. In M4's first month (no earlier spend) they are the same
    # check. In a later month, after M4 spend in an earlier month, they cannot both hold,
    # so C0 and the probe refuse until a code change (the owner's yes) sets a new guard.
    guard = usd_micros(cfg.spend.monthly_cap_usd)
    if guard != usd_micros(SERVING_GUARD_USD):
        out.append(
            f"spend.monthly_cap_usd {cfg.spend.monthly_cap_usd} is not the M4 guard"
            f" ${SERVING_GUARD_USD} (m4_session.SERVING_GUARD_USD, the user's answer of"
            " 2026-12-11)"
        )
    ceiling = usd_micros(SERVING_GUARD_USD) - earlier_months_micros
    if guard > ceiling:
        out.append(
            f"spend.monthly_cap_usd {cfg.spend.monthly_cap_usd} > ${usd(ceiling)} (the guard"
            f" ${SERVING_GUARD_USD} less M4's spend in earlier UTC months, which the guard"
            " cannot see)"
        )
    return out


def check_poolmgr_env(flags: dict[str, Any], phase: str, *, local: bool = False) -> list[str]:
    """§2 P3, P6-P10 as `m4_pod_ops preflight` reports them (booleans and file modes). A
    local rehearsal (`--local`) also accepts the dev stack's local provider (`LOOM_ENV=dev`)."""
    if phase == "rehearse":
        if flags.get("mock_backend") or (local and flags.get("dev_env")):
            return []
        return ["the rehearsal needs the mock backend"]
    out = []
    if flags.get("mock_backend"):
        out.append("LOOM_POOLMGR_MOCK_BACKEND is set (P10)")
    if not flags.get("p3_ssh_client"):
        out.append("no ssh client in the poolmgr container (P3)")
    if not flags.get("p6_runpod_key"):
        out.append("RUNPOD_API_KEY is not set in the poolmgr container (P6)")
    if flags.get("p7_ssh_key_mode") != "0o400":
        out.append(f"the manager's SSH key is {flags.get('p7_ssh_key_mode')}, not mode 0400 (P7)")
    if not flags.get("p8_proxy_bundle"):
        out.append("LOOM_POOLMGR_PROXY_BUNDLE is not a file (P8)")
    if flags.get("p9_lease_credentials_mode") != "0o400":
        out.append(
            f"the lease writer's credentials are {flags.get('p9_lease_credentials_mode')},"
            " not mode 0400 (P9)"
        )
    if not flags.get("p10_lease_bucket"):
        out.append("LOOM_POOLMGR_LEASE_BUCKET is not set (P10)")
    return out


GATEWAY_METRICS = (
    "loom_gateway_upstream_rtt_seconds",  # P4
    "loom_gateway_stream_aborts_total",  # P15
    "loom_gateway_unforwarded_completion_tokens_total",  # P15
)


def check_gateway_metrics(text: str) -> list[str]:
    """P4, P15: the gateway exposes the RTT and the abort-billing metric families."""
    return [f"the gateway has no {name} (P4/P15)" for name in GATEWAY_METRICS if name not in text]


def check_lab_files(root: Path) -> list[str]:
    """P12: the Lab CSVs (`m4_lab.LAB_FILES`), in the image at their repository paths."""
    return [
        f"the Lab file {p} is not in the image (P12)"
        for p in m4_lab.LAB_FILES
        if not (root / p).is_file()
    ]


def check_request_sets(requests_dir: Path, phase: str, release: str | None) -> list[str]:
    """P13 (§4 C0, "the request sets match their sha256"): `m4_requests.verify` checks
    every file `manifest.json` names against its sha256 and each set against `sets.json`;
    the phase's set must be there (the rehearsal sends the 8B's, `m4_items_load
    .REHEARSAL_SET`), and the sets must be built from the release itself (`sets.json`'s
    `source_commit`: the `images` workflow passes `--source-commit $GITHUB_SHA`). With no
    release (a local rehearsal on the dev stack) the commit is not compared."""
    set_phase = m4_items_load.REHEARSAL_SET if phase == "rehearse" else phase
    try:
        doc = m4_requests.verify(requests_dir)
    except m4_requests.RequestSetError as e:
        return [f"request sets (P13): {e}"]
    out = []
    if set_phase not in doc["sets"]:
        out.append(f"no {m4_requests.set_file(set_phase)} request set (P13)")
    commit = doc.get("source_commit")
    if release and commit != release:
        out.append(
            f"the request sets were built from {str(commit)[:12]}, not the release"
            f" {release[:12]} (P13)"
        )
    return out


def c5b_gate(
    phase: str,
    release: str | None,
    rehearsal: dict[str, Any] | None,
    eight_b: dict[str, Any] | None,
) -> tuple[bool, str]:
    """§3 step 1, §4 C0: a paid session runs only if the rehearsal of this release cut the
    slow reader (`client_too_slow`) under 6 MB, measured from the gateway's log; before the
    70B the 8B's cut too. Returns (enabled, why). A gate that is off refuses the paid
    session at C0 (never a C5b switched off): re-plan C5b (a longer stream or a smaller
    buffer) on a new release and rehearse again (§9 Q11)."""
    if phase == "rehearse":
        return True, "the rehearsal measures the gate"
    if rehearsal is None:
        return False, "no rehearsal report (m4-rehearse.json)"
    if release and rehearsal.get("release") != release:
        return False, f"the rehearsal report is for release {str(rehearsal.get('release'))[:12]}"
    r = (rehearsal.get("session") or {}).get("c5b")
    problems = c5b_problems(r, "the rehearsal's C5b")
    if phase == "70b":
        problems += c5b_problems(((eight_b or {}).get("session") or {}).get("c5b"), "the 8B's C5b")
    if problems:
        return False, "; ".join(problems)
    return True, f"rehearsal cut at {(r or {}).get('bytes_at_cut')} bytes"


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def fetch_text(url: str) -> str:
    import httpx

    return httpx.get(url, timeout=10, trust_env=False).text


def earlier_months_micros(rows: Iterable[PodRow], start: M4Start, now: dt.datetime) -> int:
    """M4's `serving_pods` spend before this UTC month (the guard cannot see it, §6)."""
    if start.started_at is None:
        return 0
    month = now.astimezone(dt.UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return sum(billed_micros(r, since=start.started_at, now=month) for r in rows)


def memory_numbers() -> dict[str, Any]:
    """The `acceptance` container's peak memory (cgroup v2), the driver process's peak RSS
    and the box's available memory (§3 step 1, §4 C0). Missing files give None."""
    out: dict[str, Any] = {
        "container_peak_bytes": None,
        "box_available_bytes": None,
        "driver_peak_rss_bytes": m4_local.peak_rss_bytes(),
    }
    with contextlib.suppress(OSError, ValueError):
        out["container_peak_bytes"] = int(Path("/sys/fs/cgroup/memory.peak").read_text())
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                out["box_available_bytes"] = int(line.split()[1]) * 1024
    return out


def public_gateway(domain: str | None) -> str:
    """The gateway's public URL, the path the paid runs use (§3 step 1, §4 C5)."""
    return f"https://api.{domain}/v1"


def report_items_problems(doc: dict[str, Any], phase: str) -> tuple[list[str], list[str]]:
    """A report's items recomputed from its `items` (never its stored `passed`): (failures,
    incomplete). Failures: an item FAIL or of an unknown status, a stop. Incomplete: an item
    of the phase missing, NOT RUN, or N/A where the plan does not skip it (`PLANNED_NA`)."""
    fails: list[str] = []
    incomplete: list[str] = []
    items = [i for i in doc.get("items") or [] if isinstance(i, dict)]
    status = {str(i.get("item")): i.get("status") for i in items}
    for i in items:
        name, st = str(i.get("item")), i.get("status")
        if st == "PASS" or (st == "N/A" and name in PLANNED_NA.get(phase, {})):
            continue
        if st in ("NOT RUN", "N/A"):
            incomplete.append(f"{name} {st}")
        elif st == PENDING:
            late = " and `--kind late`, M4's late re-read" if phase == "teardown" else ""
            incomplete.append(
                f"{name} {st} (its verdict waits for the console look: `loom-m4-acceptance"
                f" c18-look --phase {phase}`{late})"
            )
        else:
            fails.append(f"{name} {st}")
    missing = sorted(expected_items(phase) - set(status))
    if missing:
        incomplete.append(f"not run at all: {', '.join(missing)}")
    if doc.get("stop"):
        fails.append(f"stopped ({(doc.get('stop') or {}).get('reason')})")
    return fails, incomplete


def check_session_report(
    doc: dict[str, Any] | None, phase: str, release: str | None, *, name: str | None = None
) -> list[str]:
    """§3 step 4, §7 `verdict`: a session's report (`m4-<phase>.json`) passes only if it is
    the driver's report of that phase and model, for `release` (when given), not stopped,
    every item of the phase PASS (C15 on the 70B the one planned N/A; NOT RUN, a missing
    item or an `--only` report never pass), recomputed from its items, and its C5b cut under
    6 MB from the gateway's log."""
    label = name or f"m4-{phase}.json"
    if doc is None:
        return [f"no {label}: the {phase} session has no report"]
    out = []
    if doc.get("driver") != "loom-m4-acceptance":
        out.append(f"{label} is not loom-m4-acceptance's report")
    if doc.get("phase") != phase or doc.get("model") != MODEL_OF.get(phase, doc.get("model")):
        out.append(f"{label} is a report of {doc.get('phase')} / {doc.get('model')}, not {phase}")
    if release is not None and doc.get("release") != release:
        out.append(
            f"{label} is for release {str(doc.get('release'))[:12]}, not {str(release)[:12]}"
        )
    fails, incomplete = report_items_problems(doc, phase)
    if doc.get("passed") is not True and not fails and not incomplete:
        fails.append("the report does not record a pass")
    if fails:
        out.append(f"{label}: the session did not pass: {'; '.join(fails)}")
    if incomplete:
        rerun = any(PENDING not in i for i in incomplete)
        out.append(
            f"{label}: the session is incomplete: {'; '.join(incomplete)}"
            + (": rerun the session" if rerun else "")
        )
    out += c5b_problems((doc.get("session") or {}).get("c5b"), f"{label}'s C5b")
    return out


def check_rehearsal(
    rehearsal: dict[str, Any] | None, release: str | None, domain: str | None
) -> list[str]:
    """§4 C0, §3 step 1: a paid session needs the free rehearsal's report for this
    release, run on the box (not `--local`) through the public URL (its C5a and C5b
    measure Caddy, Docker's NAT and both TCP legs: the C5b gate rests on it), not stopped,
    every item of `REHEARSE_ITEMS` PASS (it covers the driver and the control-plane paths on
    the same commit), and its C5b cut under 6 MB from the gateway's log. No exception: a
    rehearsal C5b that failed blocks the paid sessions until C5b is re-planned (a longer
    stream or a smaller buffer) on a new release and that rehearsal passes (§9 Q11)."""
    if rehearsal is None:
        return ["no rehearsal report (m4-rehearse.json): run `loom-m4-acceptance rehearse`"]
    got = str(rehearsal.get("release") or "")
    if not release or got != release:
        return [f"the rehearsal report is for release {got[:12] or None}, not {str(release)[:12]}"]
    out = []
    session = rehearsal.get("session") or {}
    if session.get("local"):
        out.append("the rehearsal report is a local one (--local, the dev stack), not the box's")
    if session.get("gateway_url") != public_gateway(domain):
        out.append(
            f"the rehearsal went through {session.get('gateway_url')}, not the public URL"
            f" {public_gateway(domain)} (§3 step 1)"
        )
    out += check_session_report(rehearsal, "rehearse", release, name="m4-rehearse.json")
    if any("C5b" in p for p in out):
        out.append(
            "re-plan C5b (a longer stream or a smaller buffer) on a new release and rehearse"
            " again (§3 step 1)"
        )
    return out


def check_before_70b(
    eight_b: dict[str, Any] | None, release: str | None, start: M4Start
) -> list[str]:
    """§3 step 4: the 70B only after every 8B gate passed, on the same release
    (`check_session_report`: every 8B item PASS, recomputed from its items, its C5b cut
    under 6 MB); and M4's start recorded, or the 8B's spend would drop out of
    M4-to-date."""
    out = []
    if eight_b is None:
        out.append("no 8B report (m4-8b.json): the 70B runs only after the 8B passed")
    else:
        if not release:
            out.append("no release to check the 8B report against")
        out += [
            p + " (§3 step 4: the 70B needs every 8B gate passed)"
            for p in check_session_report(eight_b, "8b", release)
        ]
    if start.started_at is None:
        out.append(f"{START_FILE} has no started_at: M4-to-date would leave out the 8B's spend")
    return out


def check_lease_writer(doc: dict[str, Any]) -> list[str]:
    """§4 C0: `m4_pod_ops lease-check`'s problems."""
    return [f"lease writer (P9): {p}" for p in doc.get("problems") or []]


def c0(ctx: SessionCtx, res: ItemResult) -> None:
    """C0 (§4): every automated check runs and is reported; then, for a paid session, the
    operator's MANUAL confirmation; then M4's start is recorded. Any problem fails C0, and
    a failed C0 ends the session before any create."""
    args = ctx.args
    now = ctx.clock.now()
    problems: list[str] = []
    phase = ctx.phase
    paid = phase in ("8b", "70b")
    local = bool(getattr(args, "local", False)) and phase == "rehearse"

    if local:  # the dev stack: no loom-deploy, no release.json (m4_local)
        ctx.report.release = args.release
        res.numbers["local"] = True
    else:
        release_doc = read_json(Path(args.release_json or ctx.acceptance_dir / "release.json"))
        problems += check_release(release_doc, args.release, phase)
        ctx.report.release = (release_doc or {}).get("release") or args.release

    flags = json.loads(ctx.poolmgr.module("m4_pod_ops", "preflight"))
    problems += check_poolmgr_env(flags, phase, local=local)
    rows = ctx.rows()
    if ctx.serving is not None:
        problems += check_serving(
            ctx.serving,
            phase,
            elastic_ip=args.elastic_ip,
            earlier_months_micros=earlier_months_micros(rows, ctx.start, now),
        )
    else:
        problems.append("the serving file could not be read from the poolmgr container")
    try:
        problems += check_gateway_metrics(fetch_text(args.gateway_metrics))
    except Exception as e:
        problems.append(f"gateway metrics: {type(e).__name__}: {e}"[:300])
    problems += check_lab_files(Path(args.lab_root))
    problems += check_request_sets(
        Path(args.requests_dir), phase, None if local else ctx.report.release
    )
    if paid:
        problems += m4_items_load.check_load_inputs(
            Path(args.requests_dir), phase, m4_items_load.lab_roots(args)
        )
        if not args.elastic_ip:
            problems.append("--elastic-ip (or LOOM_ELASTIC_IP) is required in a paid session")
        try:
            lease = json.loads(ctx.poolmgr.module("m4_pod_ops", "lease-check", timeout=120))
            res.numbers["lease_writer"] = {
                # `user/loom-poolmgr-lease-writer`: never the ARN (its account id)
                "caller": lease.get("caller"),
                "credentials_method": lease.get("credentials_method"),
                "steps": lease.get("steps"),
            }
            problems += check_lease_writer(lease)
        except Exception as e:
            problems.append(f"lease writer check: {type(e).__name__}: {e}"[:300])

    live = [r for r in rows if r.live]
    if live:
        problems.append(
            f"{len(live)} live serving_pods row(s): {[r.pod_id or r.pod_name for r in live]}"
        )
    pool = ctx.platform.pool(ctx.model)
    if pool.get("state") == "unavailable" and pool.get("reason") in ADMIN_HOLDS:
        problems.append(f"{ctx.model} is held ({pool.get('reason')}): loom-poolmgr reset first")
    others = [n for _, n in ctx.platform.orgs_with_live_keys() if not n.startswith(TENANT_PREFIX)]
    if others and local:
        res.notes.append(
            f"local: {len(others)} other org(s) hold an unrevoked API key (earlier acceptance"
            " runs on the dev stack); noted, not refused"
        )
    elif others:
        problems.append(f"{len(others)} other org(s) hold an unrevoked API key: revoke them first")
    if paid:
        pods = json.loads(ctx.poolmgr.module("m4_pod_ops", "list-pods"))
        if pods:
            problems.append(f"RunPod lists {len(pods)} pod(s): {[p.get('id') for p in pods]}")
        res.numbers["runpod_pods"] = len(pods)

    # The rehearsal of this release (§3 step 1, §4 C0), the 8B before the 70B (step 4),
    # and the C5b gate.
    rehearsal = read_json(ctx.acceptance_dir / "m4-rehearse.json")
    eight_b = read_json(ctx.acceptance_dir / "m4-8b.json")
    if paid:
        problems += check_rehearsal(rehearsal, ctx.report.release, args.domain)
    if phase == "70b":
        problems += check_before_70b(eight_b, ctx.report.release, ctx.start)
    ctx.c5b_enabled, why = c5b_gate(phase, ctx.report.release, rehearsal, eight_b)
    ctx.c5b_gate = {"enabled": ctx.c5b_enabled, "why": why}
    ctx.report.session["c5b_gate"] = ctx.c5b_gate
    if paid and not ctx.c5b_enabled:
        problems.append(f"the C5b gate is off ({why}): no paid session runs without C5b")

    # C3's CSR, when C3 runs.
    if paid and "c3" in getattr(args, "selected", ()):
        try:
            res.numbers["c3_csr"] = check_csr(args.c3_csr)
        except AcceptanceError as e:
            problems.append(str(e))

    # The FP8 smoke runs (70B): one pair per run that got a pod, the failed one too, at
    # most two (a run that only waited for stock is not one, M4 spec §3 step 3);
    # recorded in m4-start.json and added to M4-to-date. A run whose pods were all
    # refused before any engine started (its bench record, --fp8-smoke-refused) is
    # recorded and added to M4-to-date too, but is not one of the two (§9 answer 20).
    smoke: list[SmokeRun] = []
    if phase == "70b":
        try:
            smoke = smoke_runs_of(args)
        except UsageError as e:
            problems.append(str(e))
        if not any(r.counted for r in smoke):
            problems.append(
                "--fp8-smoke-record <run-record.json> (or --fp8-smoke <run id> --fp8-smoke-usd"
                " <usd>) is required before the 70B, once per counted smoke run"
            )
        res.numbers["fp8_smoke_runs"] = [smoke_run_json(r) for r in smoke]
    start = ctx.start
    if smoke:
        # A run whose id is already kept is not replaced by a typed entry, a different
        # record or a lower cost (`M4Start.with_runs`): refused, the kept run stays.
        problems += ctx.start.run_conflicts(smoke)
        start = start.with_runs(smoke)
    if phase == "70b":
        # §9 answer 21: the driver keeps its own list of smoke runs and of the starts the
        # check allowed. Every start must be answered by a run record, every counted run
        # must match its own start and that start's release, no counted run may have
        # begun on a passed run's commit after it (`start_problems`, `order_problems`:
        # the same whatever order the records come in), and the runs given are saved now,
        # so a C0 that fails below still keeps them.
        problems += start.start_problems()
        problems += start.order_problems()
        if start != ctx.start:
            start.save(ctx.acceptance_dir / START_FILE)
            ctx.start = start
    if len(start.counted_smoke_runs) > MAX_SMOKE_RUNS:
        problems.append(
            f"{len(start.counted_smoke_runs)} FP8 smoke runs recorded and given: at most"
            f" {MAX_SMOKE_RUNS} (§3)"
        )
    if phase == "70b":
        # §3 step 3: the smoke passed on the M4 release's commit, read from the bench's
        # record (§9 answer 21: a pass on another release is not this release's smoke).
        # The operator's MANUAL `fp8_smoke_passed` is still asked, in addition.
        release = ctx.report.release
        passed = start.release_pass(release)
        res.numbers["fp8_smoke_passed_on_release"] = None if passed is None else passed.run_id
        if passed is None:
            others = [f"{r.run_id} on {str(r.commit)[:12]}" for r in start.passed_runs]
            problems.append(
                f"no counted FP8 smoke run is recorded as passed on this release"
                f" {str(release)[:12]} (§3 step 3, §9 answer 21): give the bench's"
                " run-record.json of a run on this release's commit with --fp8-smoke-record"
                + (f"; passed on other commits: {', '.join(others)}" if others else "")
            )

    plan = plan_verdict(
        phase,
        getattr(args, "selected", ()) or run_order(phase),
        rows,
        start,
        now,
        lease_ttl_s=ctx.timing.lease_ttl_s,
    )
    res.numbers["plan"] = plan.to_json()
    if not plan.ok:
        problems.append(
            f"the plan does not fit: ${usd(plan.estimate_micros)}"
            f" > open cap ${usd(plan.open_cap_micros)}"
        )
    res.numbers.update(
        release=ctx.report.release,
        m4_to_date_usd=usd(plan.to_date_micros),
        open_cap_usd=usd(plan.open_cap_micros),
        memory=memory_numbers(),
    )
    if problems:
        res.notes.extend(problems)
        raise AcceptanceError(f"preflight refused: {len(problems)} problem(s)")

    # M4 started before this branch's C0 recorded a balance (the box's 8B of 2026-12-04):
    # the teardown's window must still start at M4's start, so its balance then comes from
    # the C0 report of the session that set `started_at`, else from the operator.
    earlier_base: tuple[Decimal, str] | None = None
    ask_start_balance = False
    if paid and start.started_at is not None and start.balance_baseline_usd is None:
        earlier_base = start_balance_from_reports(ctx.acceptance_dir, start.started_at)
        ask_start_balance = earlier_base is None
    balance: Decimal | None = None
    if paid:
        answer = manual_confirmation(ctx, plan, ask_start_balance=ask_start_balance)
        if ask_start_balance:
            earlier_base = (
                Decimal(str(answer["m4_start_balance_usd"])),
                "the operator (RunPod's billing history at M4's start)",
            )
        # §4 C0, §9 Q16 (rule 6): the driver reads the serving balance itself, settled
        # against M4's baseline (the operator no longer types it).
        baseline: tuple[Decimal, dt.datetime] | None = None
        if start.balance_baseline_usd is not None and start.balance_baseline_at is not None:
            baseline = (start.balance_baseline_usd, start.balance_baseline_at)
        elif earlier_base is not None and start.started_at is not None:
            baseline = (earlier_base[0], start.started_at)
        try:
            balance = m4_c18.c0_balance(ctx, res, baseline)
        except AcceptanceError:
            raise
        except Exception as e:
            raise AcceptanceError(
                f"preflight refused: the serving balance could not be read: {type(e).__name__}:"
                f" {e}"[:500]
            ) from None
        res.numbers["balance_usd"] = str(balance)
        check_balance(
            balance, plan, at_start=earlier_base[0] if ask_start_balance and earlier_base else None
        )

    if phase != "rehearse":
        changed = start != ctx.start
        if start.started_at is None:
            start.started_at = now  # before the first create: every M4 row counts
            changed = True
        if paid and start.balance_baseline_usd is None:
            # §4 C18: the teardown reconciles M4's spend since M4's start against the
            # balance's drop from this value (never an assumed $50).
            if earlier_base is not None:
                start.balance_baseline_usd, source = earlier_base
                start.balance_baseline_at = start.started_at
            else:
                assert balance is not None
                start.balance_baseline_usd = balance
                start.balance_baseline_at = now
                source = "this C0"
            res.numbers["balance_baseline"] = {
                "usd": str(start.balance_baseline_usd),
                "at": start.balance_baseline_at.isoformat(),
                "from": source,
            }
            changed = True
        ctx.start = start
        if changed:
            ctx.start.save(ctx.acceptance_dir / START_FILE)
        assert ctx.start.started_at is not None
        res.numbers["m4_started_at"] = ctx.start.started_at.isoformat()


def start_balance_from_reports(
    acceptance_dir: Path, started_at: dt.datetime
) -> tuple[Decimal, str] | None:
    """The RunPod serving balance at M4's start, from the C0 of the session that set
    `started_at`: a session report (moved-aside ones included) that began no later than
    `started_at`, whose C0 recorded `m4_started_at` equal to it and a numeric `balance_usd`
    (the latest such report: the sessions run one at a time). None when no report holds
    it. Returns (the balance, the report's file name)."""
    best: tuple[dt.datetime, Decimal, str] | None = None
    for path in sorted(acceptance_dir.glob("m4-*.json")):
        doc = read_json(path)
        if (
            not doc
            or doc.get("driver") != "loom-m4-acceptance"
            or doc.get("phase")
            not in (
                "8b",
                "70b",
            )
        ):
            continue
        try:
            began = dt.datetime.fromisoformat(str(doc.get("started_at")))
        except ValueError:
            continue
        began = began if began.tzinfo else began.replace(tzinfo=dt.UTC)
        c0n = next(
            (i.get("numbers") or {} for i in doc.get("items") or [] if i.get("item") == "c0"), {}
        )
        if c0n.get("m4_started_at") != started_at.isoformat() or began > started_at:
            continue
        try:
            balance = Decimal(str(c0n.get("balance_usd")))
        except InvalidOperation:
            continue
        if not balance.is_finite() or (best is not None and began <= best[0]):
            continue
        best = (began, balance, path.name)
    return None if best is None else (best[1], best[2])


def manual_confirmation(
    ctx: SessionCtx, plan: PlanVerdict, *, ask_start_balance: bool = False
) -> dict[str, Any]:
    """C0's MANUAL half (§4, §8): the operator confirms CLAUDE.md's cap, that the RunPod
    serving account has auto-pay and auto-reload off and no top-up since its $50 funding
    (P5: else the $50 bound is per session, not for M4), and before the 70B that P11 is
    live and the FP8 smoke passed. The balance is not asked: the driver reads it, settled
    (`m4_c18.c0_balance`, §9 Q16). `ask_start_balance`: M4 started with no balance recorded
    and no report holds it, so the operator also gives the balance at M4's start (C18's
    teardown baseline, at most $50; `check_balance` then needs it at least today's balance,
    and the settled read checks it against RunPod's bill). Refused on a timeout or a wrong
    answer."""
    need = ["cap_usd", "auto_pay_off", "auto_reload_off", "no_top_up"]
    if ctx.phase == "70b":
        need += ["p11_reaper_live", "fp8_smoke_passed"]
    if ask_start_balance:
        need.append("m4_start_balance_usd")
    prompt = (
        f"confirm {', '.join(need)}: cap_usd is the driver's ${M4_CAP_USD} cap (CLAUDE.md: the"
        " user's answer of 2026-12-11, spec §9 Q23, one number for the driver's cap and the"
        f" user's M4 total: answer {M4_CAP_USD});"
        f" the RunPod serving account has auto-pay and auto-reload off and no top-up since its"
        f" ${SERVING_BALANCE_MAX_USD} funding of 2026-12-04 (P5). The driver reads the balance"
        f" itself after this answer (it must settle, be at most ${SERVING_BALANCE_MAX_USD} and"
        f" at least ${usd(plan.estimate_micros)}, the session's plan)"
    )
    if ask_start_balance:
        prompt += (
            f"; m4_start_balance_usd is the serving balance at M4's start ({ctx.start.started_at},"
            " from RunPod's billing history: no report holds it), C18's teardown baseline"
        )
    try:
        answer = ctx.manual("c0", prompt)
    except NotRun as e:
        raise AcceptanceError(f"preflight refused: {e}") from None
    missing = [k for k in need if k not in answer]
    if missing:
        raise AcceptanceError(f"preflight refused: the confirmation lacks {missing}")
    try:
        cap = Decimal(str(answer["cap_usd"]))
    except InvalidOperation:
        raise AcceptanceError("preflight refused: cap_usd must be a number") from None
    if cap != M4_CAP_USD:
        raise AcceptanceError(
            f"preflight refused: cap_usd is ${cap}, not the driver's ${M4_CAP_USD} (since"
            " 2026-12-11 the user's M4 total is the same number; raising the driver's cap is a code"
            " change for the user)"
        )
    if ask_start_balance:
        try:
            at_start = Decimal(str(answer["m4_start_balance_usd"]))
        except InvalidOperation:
            at_start = Decimal("NaN")
        if not at_start.is_finite() or not (0 <= at_start <= SERVING_BALANCE_MAX_USD):
            raise AcceptanceError(
                f"preflight refused: m4_start_balance_usd {answer['m4_start_balance_usd']!r}"
                f" is not a number between $0 and ${SERVING_BALANCE_MAX_USD}"
            )
    money = ("cap_usd", "m4_start_balance_usd")
    flags = [k for k in need if k not in money and answer[k] is not True]
    if flags:
        raise AcceptanceError(f"preflight refused: not confirmed: {flags}")
    return answer


def check_balance(balance: Decimal, plan: PlanVerdict, *, at_start: Decimal | None) -> None:
    """C0's limits on the settled balance the driver read (P5, §9 Q8): at most $50 (the
    backstop), at least the session's plan (RunPod stops the pods when it runs out), and
    at most the operator's balance at M4's start when one was asked for."""
    if usd_micros(balance) > usd_micros(SERVING_BALANCE_MAX_USD):
        raise AcceptanceError(
            f"preflight refused: the balance ${balance} > ${SERVING_BALANCE_MAX_USD},"
            " the serving account's backstop (P5)"
        )
    if usd_micros(balance) < plan.estimate_micros:
        raise AcceptanceError(
            f"preflight refused: the balance ${balance} < the session's plan"
            f" ${usd(plan.estimate_micros)} (RunPod stops the pods when it runs out)"
        )
    if at_start is not None and at_start < balance:
        raise AcceptanceError(
            f"preflight refused: m4_start_balance_usd ${at_start} is below today's balance"
            f" ${balance}"
        )


# ---------------------------------------------------------------------------- the session


def run_item(
    ctx: SessionCtx, key: str, fn: Callable[..., Any], *extra: Any, record: bool = True
) -> ItemResult:
    """Run one item: time it, record its window, catch its failure (the session goes on),
    `NotRun` (status NOT RUN), and let a `SessionStop` through after recording it."""
    res = ItemResult(key, TITLES[key])
    say(f"\n== {key}: {res.title}")
    start = ctx.clock.now()
    t0 = ctx.clock.monotonic()
    try:
        fn(ctx, res, *extra)
    except NotRun as e:
        res.status = "NOT RUN"
        res.notes.append(str(e))
    except Pending as e:  # C18's verdict waits for the console look (`c18-look`)
        res.status = PENDING
        res.notes.append(str(e))
    except SessionStop as e:
        res.status = "FAIL"
        res.notes.append(f"stopped: {e}")
        raise
    except Exception as e:  # recorded, and the run goes on
        res.status = "FAIL"
        res.notes.append(f"{type(e).__name__}: {e}"[:1000])
    finally:
        # Never the AWS account id (a failed S3 or STS call names it), in the log or report.
        res.notes = [redact(n) for n in res.notes]
        res.seconds = round(ctx.clock.monotonic() - t0, 1)
        ctx.windows[key] = (start, ctx.clock.now())
        ctx.results[key] = res
        if record:
            ctx.report.items.append(res)
        say(f"   {res.status} ({res.seconds} s) {json.dumps(res.numbers, default=str)[:2000]}")
        for n in res.notes:
            say(f"   note: {n}")
    return res


def wake_and_wait(ctx: SessionCtx, res: ItemResult) -> None:
    """The driver's half of C7 (and C1's wake): one request through the public URL while
    the model is cold (expect 503 `model_unavailable` + `Retry-After`), then
    `ctx.wait_ready()` with §3's stop rules. The rows are read before the request: the
    manager inserts the new pod's row as soon as the gateway publishes the wake, which it
    does before it answers."""
    before = ctx.pod_ids()
    ctx.woke = True
    if ctx.http is not None:
        prompt = f"{ctx.canary()} Reply with ok."
        r = ctx.http.post(
            "/chat/completions",
            json={
                "model": ctx.model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 4,
            },
        )
        code = None
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            code = (r.json().get("error") or {}).get("code")
        ctx.shared["wake"] = {
            "status": r.status_code,
            "code": code,
            "retry_after_s": r.headers.get("retry-after"),
            "at": ctx.clock.now().isoformat(),
        }
    res.numbers["ready_after_s"] = round(ctx.wait_ready(before=before), 1)


def run_step(ctx: SessionCtx, step: Step, table: ItemTable) -> None:
    pause = (
        ctx.trickle.paused() if step.quiet and ctx.trickle is not None else contextlib.nullcontext()
    )
    with pause:
        if step.key == "c7":

            def c7(c: SessionCtx, r: ItemResult) -> None:
                wake_and_wait(c, r)
                table.items["c7"](c, r)

            res = run_item(ctx, "c7", c7)
            if res.status != "PASS" and ctx.ready_replica() is None:
                # Every later item's requests would wake the model outside wait_ready's
                # stop rules (§3), and C10 would load a model that is not up.
                raise SessionStop("error", f"C7 {res.status} and {ctx.model} is not ready")
        elif step.key == "c5b" and not ctx.c5b_enabled:
            # C0 refuses a paid session with the gate off; reaching here is a failure,
            # never a C5b switched off (§9 Q11).
            why = ctx.c5b_gate.get("why", "the C5b gate is off")
            run_item(ctx, "c5b", lambda c, r: _fail(f"C5b gate off: {why}"))
        elif step.inner:
            run_window(ctx, step, table)
        elif step.companions:
            run_with_companions(ctx, step, table)
        elif step.key == RENEWAL:
            run_item(ctx, RENEWAL, table.companions[RENEWAL], Lead("c10", standalone=True))
        else:
            run_item(ctx, step.key, table.items[step.key])
    if step.key == "c5b" and "c5b" in ctx.shared:
        ctx.report.session["c5b"] = ctx.shared["c5b"]


def _not_run(why: str) -> None:
    raise NotRun(why)


def _fail(why: str) -> None:
    raise AcceptanceError(why)


def run_window(ctx: SessionCtx, step: Step, table: ItemTable) -> None:
    """C4's window around C1 (§3: "C4 opens its counters, C1, C4 closes them"). C1 runs
    even when C4 is not selected (it is then a plain step)."""
    selected = set(getattr(ctx.args, "selected", ()) or ())
    if step.key not in selected:
        for inner in step.inner:
            run_item(ctx, inner, table.items[inner])
        return
    state: dict[str, Any] = {}

    def window(c: SessionCtx, res: ItemResult) -> None:
        failed: Exception | None = None
        try:
            state["opened"] = table.c4_open(c, res)
        except SessionStop:
            raise
        except Exception as e:  # C4 fails; C1 is its own item and still runs
            failed = e
        for inner in step.inner:
            run_item(c, inner, table.items[inner])
        if failed is not None:
            raise failed
        table.c4_close(c, res, state["opened"])

    run_item(ctx, step.key, window)


def run_with_companions(ctx: SessionCtx, step: Step, table: ItemTable) -> None:
    """The lead (C10) in this thread, its companions in threads; each companion's `Lead`
    is set done when the lead ends, and the results are recorded in a fixed order: the
    lead, then the companions in the step's order."""
    lead = Lead(step.key)
    results: dict[str, ItemResult] = {}
    threads: list[threading.Thread] = []
    for comp in step.companions:

        def target(name: str = comp) -> None:
            with contextlib.suppress(SessionStop):
                results[name] = run_item(ctx, name, table.companions[name], lead, record=False)

        t = threading.Thread(target=target, name=f"m4-{comp}", daemon=True)
        threads.append(t)
    for t in threads:
        t.start()
    try:
        run_item(ctx, step.key, table.items[step.key])
    finally:
        lead.done.set()
        for t in threads:
            t.join(timeout=companion_join_s(ctx.manual_timeout_s))
        for comp in step.companions:
            r = results.get(comp) or ctx.results.get(comp)
            if r is None:  # still running after the join's timeout
                r = ItemResult(comp, TITLES[comp], status="FAIL", notes=["did not return"])
            ctx.report.items.append(r)


def run_session(
    ctx: SessionCtx,
    selected: list[str],
    table: ItemTable,
    *,
    setup: Callable[[SessionCtx], None] = lambda ctx: None,
    finish: Callable[[SessionCtx], None] = lambda ctx: None,
    save: Callable[[SessionCtx], None] = lambda ctx: None,
) -> None:
    """C0, then the steps in order with §3's budget check before each, then (every exit
    path) stop the model, wait for no live pod, save the report, C18, and `finish`
    (revoke the tenant).

    The stop runs only once the session has woken something (`ctx.woke`, set before the
    first step's work): a C0 that refuses, or a signal before the first step, stops no
    model this session did not wake (a live row C0 found belongs to someone else; the
    operator runs `teardown-money`). On a signal stop the exit path must fit the
    container's stop grace (720 s, §7): the settle after the fallback is shorter
    (`SIGNAL_SETTLE_S`), the report is saved right after the stop, and C18 is left to
    `teardown-money` and `teardown`."""
    ctx.args.selected = tuple(selected)
    reason = "end"
    try:
        res = run_item(ctx, "c0", table.items["c0"])
        save(ctx)
        if res.status != "PASS":
            raise SessionStop("preflight", "; ".join(res.notes)[:500] or "C0 failed")
        setup(ctx)
        for step in session_steps(ctx.phase, selected):
            ctx.checkpoint()
            ctx.require_budget(step.key, step.planned_s, creates=step.creates)
            ctx.woke = True
            run_step(ctx, step, table)
            if step.key == "c7" and ctx.trickle is not None and not ctx.trickle.stopped:
                ctx.trickle.start()
            ctx.report.steps.append({"step": step.key, "ended_at": ctx.clock.now().isoformat()})
            save(ctx)
        for item, why in PLANNED_NA.get(ctx.phase, {}).items():  # C15 on the 70B
            ctx.report.items.append(ItemResult(item, TITLES[item], status="N/A", notes=[why]))
    except SessionStop as e:
        reason = e.reason
        ctx.report.stop = {
            "reason": e.reason,
            "detail": redact(e.detail),
            "at": ctx.clock.now().isoformat(),
        }
        say(f"\n== STOP ({e.reason}): {redact(e.detail)}")
    except Exception as e:  # a driver error: still stop the model
        reason = "error"
        detail = redact(f"{type(e).__name__}: {e}")
        ctx.report.stop = {
            "reason": "error",
            "detail": detail[:1000],
            "at": ctx.clock.now().isoformat(),
        }
        say(f"\n== STOP (driver error): {detail}")
    finally:
        ctx.stopping = True
        if ctx.woke:
            settle = SIGNAL_SETTLE_S if reason == "signal" else FALLBACK_SETTLE_S
            ctx.report.stopping = ctx.stop_and_wait(reason, settle_s=settle)
        else:
            if ctx.trickle is not None:
                ctx.trickle.stop()
            ctx.report.stopping = {
                "reason": reason,
                "skipped": "the session woke no model: nothing of its own to stop",
            }
        save(ctx)
        c0_passed = ctx.results.get("c0") is not None and ctx.results["c0"].status == "PASS"
        if c0_passed and reason == "signal":
            run_item(
                ctx,
                "c18",
                lambda c, r: _not_run(
                    "a signal stop: the container's stop grace leaves no time for C18;"
                    " run `loom-m4-acceptance teardown-money` in this mode (it stops the"
                    " model, checks RunPod and M4's money), then `teardown` in mode m3"
                ),
            )
        elif c0_passed:
            with contextlib.suppress(SessionStop):
                run_item(ctx, "c18", table.items["c18"])
        try:
            finish(ctx)
        except Exception as e:
            ctx.report.session["finish_error"] = redact(f"{type(e).__name__}: {e}")[:300]
        if ctx.rehearsal:
            ctx.report.session["memory"] = memory_numbers()
        save(ctx)


# ---------------------------------------------------------------------------- signals


def install_signals(ctx: SessionCtx) -> Callable[[], None]:
    """SIGINT, SIGTERM and SIGHUP (a dropped SSM session, §7) end the session the same
    way: the first one raises `StopRequested` in the main thread unless the driver is
    already stopping; later ones are only recorded (and set the stop flag), so a second
    signal never interrupts the cleanup the first one started (C15's `docker start` of
    the poolmgr container, an item's stop). Returns a function that restores the
    previous handlers."""
    old: dict[int, Any] = {}

    def handler(signum: int, frame: Any) -> None:
        name = signal.Signals(signum).name
        first = ctx.stop_signal is None
        if first:
            ctx.stop_signal = name
        ctx.report.session.setdefault("signals", []).append(name)
        ctx.stop_event.set()
        if first and not ctx.stopping:
            raise StopRequested(name)

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            old[sig] = signal.signal(sig, handler)

    def restore() -> None:
        for sig, h in old.items():
            signal.signal(sig, h)

    return restore


# ---------------------------------------------------------------------------- the box


def make_tenant(db: Any, credit_micros: int = 20_000_000) -> tuple[str, str]:
    """§5: an approved org with $20 of ledger credit (no real money), raised limits and
    one API key, as M2's `_tenant`. Returns (org id, key); the key is never printed."""
    from loom_platform.apikeys import generate_api_key

    tag = secrets.token_hex(4)
    user = db.one(
        "INSERT INTO users (name, email, role) VALUES (%s, %s, 'admin') RETURNING id",
        f"m4-{tag}",
        f"m4-{tag}@m4-acceptance.test",
    )
    org = db.one(
        "INSERT INTO orgs (name, status) VALUES (%s, 'pending_approval') RETURNING id",
        f"{TENANT_PREFIX}{tag}",
    )
    db.conn.execute(
        "INSERT INTO org_members (org_id, user_id, role) VALUES (%s, %s, 'owner')", (org, user)
    )
    db.one("SELECT loom_approve_org(%s, %s, %s)", org, user, credit_micros)
    key = generate_api_key()
    db.conn.execute(
        "INSERT INTO api_keys (org_id, created_by, name, prefix, key_hash)"
        " VALUES (%s, %s, 'm4-acceptance', %s, %s)",
        (org, user, key.prefix, key.key_hash),
    )
    db.raise_limits(str(org))
    return str(org), key.plaintext


def box_ctx(args: argparse.Namespace, phase: str) -> SessionCtx:
    """A session's context on the box: the stack through the public URLs, the database
    and Redis from inside, the poolmgr container, the serving file it runs."""
    import redis as redis_lib
    import yaml

    from loom_devstack.acceptance import Db, Stack
    from loom_devstack.m3_acceptance import own_project
    from loom_devstack.m4_session import ComposePlatform, PoolmgrExec, SystemClock
    from loom_platform.serving import ServingConfig

    project = args.project or own_project() or "loom"
    stack = Stack(
        web=f"https://{args.domain}",
        gateway=args.gateway_url or public_gateway(args.domain),
        mailpit="",
        database_url=args.database_url or os.environ.get("LOOM_ACCEPT_DATABASE_URL", ""),
        redis_url=args.redis_url or os.environ.get("LOOM_ACCEPT_REDIS_URL", ""),
        project=project,
        admin_email="",
        gateway_metrics=args.gateway_metrics,
    )
    db = Db(stack.database_url)
    rds = redis_lib.Redis.from_url(stack.redis_url)
    poolmgr = PoolmgrExec(project)
    model = MODEL_OF.get(phase, MODEL_OF["8b"])
    serving = None
    with contextlib.suppress(Exception):
        flags = json.loads(poolmgr.module("m4_pod_ops", "preflight"))
        text = poolmgr.cat(flags["serving_yaml"])
        serving = ServingConfig.model_validate(yaml.safe_load(text))
    if phase in m4_c18.TEARDOWNS and serving is not None:
        model = sorted(serving.models)[0]
    acceptance_dir = Path(args.acceptance_dir)
    report = M4Report(phase, model)
    report.session["gateway_url"] = stack.gateway  # C0 of a paid session checks it (§3 step 1)
    return SessionCtx(
        phase=phase,
        model=model,
        args=args,
        report=report,
        clock=SystemClock(),
        platform=ComposePlatform(db, rds, stack.database_url),
        poolmgr=poolmgr,
        acceptance_dir=acceptance_dir,
        timing=Timing.from_serving(serving) if serving is not None else Timing(),
        serving=serving,
        stack=stack,
        db=db,
        redis=rds,
        rehearsal=phase == "rehearse",
        other_ip=getattr(args, "other_ip", None),
        c3_csr=getattr(args, "c3_csr", None),
        manual_timeout_s=args.manual_timeout_s,
        start=M4Start.load(acceptance_dir / START_FILE),
    )


def box_setup(ctx: SessionCtx) -> None:
    """After C0: the test tenant, the public client with its key, the trickle."""
    import httpx

    from loom_devstack.m3_acceptance import tls_verify
    from loom_devstack.m4_session import Tenant, Trickle

    org, key = make_tenant(ctx.db)
    ctx.tenant = Tenant(org, key)
    ctx.poolmgr.forbidden.add(key)
    ctx.http = httpx.Client(
        base_url=ctx.stack.gateway,
        headers={"Authorization": f"Bearer {key}"},
        verify=tls_verify(),
        timeout=60,
        trust_env=False,
    )
    ctx.trickle = Trickle(lambda: trickle_request(ctx), ctx.clock)


def trickle_request(ctx: SessionCtx) -> None:
    """One short canaried request (§3, the trickle; C12 looks for its canary)."""
    prompt = f"{ctx.canary()} Reply with ok."
    r = ctx.http.post(
        "/chat/completions",
        json={
            "model": ctx.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 4,
        },
    )
    if r.status_code != 200:
        raise AcceptanceError(f"trickle: {r.status_code}")


def box_finish(ctx: SessionCtx) -> None:
    """Revoke the tenant's key (C0 of the next session refuses other orgs' live keys; the
    driver's own tenants are named `m4 acceptance <tag>`), close the clients."""
    if ctx.tenant is not None and ctx.db is not None:
        ctx.db.conn.execute(
            "UPDATE api_keys SET revoked_at = now() WHERE org_id = %s AND revoked_at IS NULL",
            (ctx.tenant.org_id,),
        )
    if ctx.http is not None:
        ctx.http.close()


def report_path(args: argparse.Namespace, phase: str) -> Path:
    return Path(args.json) if args.json else Path(args.acceptance_dir) / f"m4-{phase}.json"


def write_report(ctx: SessionCtx, path: Path) -> None:
    """Written after every step, so a killed driver leaves the report so far."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(ctx.report.to_json(), indent=2, default=str))
        tmp.replace(path)
    except OSError as e:
        say(f"report not written to {path}: {e}")


def summary(ctx: SessionCtx) -> None:
    say("\n== summary")
    for i in ctx.report.items:
        say(f"{i.item:12} {i.status:8} {i.title}")
    if ctx.report.stop:
        say(f"stopped: {ctx.report.stop['reason']}: {ctx.report.stop['detail']}")
    r = ctx.report
    if not r.passed and not r.failed:
        say(
            f"incomplete (exit 4): not run {r.not_run or '-'}, pending {r.pending or '-'},"
            f" missing {r.missing or '-'}: the session does not pass"
        )


# ---------------------------------------------------------------------------- commands


LOCK_FILE = "m4.lock"


class SessionLocked(AcceptanceError):
    pass


@contextlib.contextmanager
def session_lock(acceptance_dir: Path) -> Iterator[None]:
    """One driver at a time on the box (`<acceptance dir>/m4.lock`, an exclusive,
    non-blocking flock): a second `run` or `teardown` while a detached session goes on
    (a dropped SSM session, §7) would otherwise stop that session's model and terminate
    its pod. Raises SessionLocked when it is held."""
    import fcntl

    acceptance_dir.mkdir(parents=True, exist_ok=True)
    f = (acceptance_dir / LOCK_FILE).open("a+")
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SessionLocked(
                f"another loom-m4-acceptance session holds {acceptance_dir / LOCK_FILE}:"
                " follow it (docker logs -f) or stop its container; never a second driver"
            ) from None
        yield
    finally:
        f.close()


def box_release(args: argparse.Namespace, acceptance_dir: Path) -> tuple[str | None, str | None]:
    """The release on the box for the check before an FP8 smoke run: only the acceptance
    directory's `release.json`, as `loom-deploy` copies it (`--release-json` may name
    only that file), which must agree with `--release` when that is given. A typed
    release is never taken in its place: with the file missing or unreadable the check is
    refused, as C0's `check_release` refuses it. Returns (the release or None, why it is
    refused or None)."""
    path = acceptance_dir / "release.json"
    named = getattr(args, "release_json", None)
    if named and Path(named).resolve() != path.resolve():
        return None, (
            f"--release-json {named}: the check reads the release only from the acceptance"
            f" directory's release.json ({path})"
        )
    doc = read_json(path)
    if doc is None:
        return None, (
            f"release.json is missing from the acceptance directory, or unreadable ({path};"
            " loom-deploy, P12): the release on the box cannot be read"
        )
    rel = str(doc.get("release") or "")
    if not SHA.fullmatch(rel):
        return None, f"release.json's release {rel!r} is not a 40-hex sha"
    given = getattr(args, "release", None)
    if given and rel != given:
        return rel, f"release.json's release {rel[:12]} is not --release {given[:12]}"
    return rel, None


def before_smoke_check(ctx: SessionCtx, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """`plan --phase 70b --before-fp8-smoke` (§3 stop rules, §9 answers 20 and 21): may
    one more FP8 smoke run start? The runs given are added to the driver's own list in
    m4-start.json and saved whatever the answer (so the count and the after-a-pass rule
    do not depend on the operator giving every run again); a run whose id is already kept
    is not replaced by a typed entry, a different record or a lower cost (refused, exit 3).
    Every start an earlier check allowed must be answered by a run record, and every
    counted run must match its own start and that start's release
    (`M4Start.start_problems`). On exit 0 the driver adds this start (the box's release,
    the time) to its list, for good. Returns the check's document and its exit code (0,
    or 3: stop and report)."""
    now = ctx.clock.now()
    release, problem = box_release(args, ctx.acceptance_dir)
    given = smoke_runs_of(args)
    conflicts = ctx.start.run_conflicts(given)
    start = ctx.start.with_runs(given)
    rule = start.start_problems()
    room = smoke_room_verdict(ctx.rows(), start, now, release=release)
    doc = room.to_json()
    refused = [p for p in (problem, *conflicts, *rule, doc.get("refused")) if p]
    ok = room.ok and problem is None and not conflicts and not rule
    doc["ok"] = ok
    doc["refused"] = "; ".join(refused) if refused else None
    if ok:
        start = start.with_start(SmokeStart(release, now))
        doc["pending_start"] = {"release": release, "at": now.isoformat()}
    if start != ctx.start:
        start.save(ctx.acceptance_dir / START_FILE)
        ctx.start = start
    doc["fp8_smoke_runs"] = [smoke_run_json(r) for r in start.fp8_smoke_runs]
    return doc, 0 if ok else 3


def cmd_plan(args: argparse.Namespace) -> int:
    if getattr(args, "before_fp8_smoke", False):
        # One driver at a time: the check writes m4-start.json.
        try:
            with session_lock(Path(args.acceptance_dir)):
                doc, code = before_smoke_check(box_ctx(args, args.phase), args)
        except SessionLocked as e:
            say(f"refused: {e}")
            return 3
        say(json.dumps(doc, indent=2))
        return code
    ctx = box_ctx(args, args.phase)
    selected = select_items(args.phase, args.only)
    smoke = smoke_runs_of(args)
    v = plan_verdict(
        args.phase,
        selected,
        ctx.rows(),
        ctx.start,
        ctx.clock.now(),
        lease_ttl_s=ctx.timing.lease_ttl_s,
        smoke_runs=smoke,
    )
    doc = v.to_json()
    conflicts = ctx.start.run_conflicts(smoke)
    if conflicts:  # the kept runs stay in the plan; the given ones are refused
        doc["ok"] = False
        doc["refused"] = "; ".join(conflicts)
    say(json.dumps(doc, indent=2))
    return 0 if v.ok and not conflicts else 3


def cmd_session(args: argparse.Namespace, phase: str, table: ItemTable | None = None) -> int:
    try:
        with session_lock(Path(args.acceptance_dir)):
            return _session(args, phase, table)
    except SessionLocked as e:
        say(f"refused: {e}")
        return 1


def clear_mock_pods(ctx: SessionCtx) -> list[str]:
    """`rehearse --local`: stop each model with a live (mock, free) pod an earlier run on
    the dev stack left, and wait for none, as the exit path's stop does: the rehearsal's
    C7 needs a cold model and its C0 refuses a live row. Returns the pods it stopped."""
    live = ctx.live_rows()
    for m in sorted({r.model_id for r in live}):
        ctx.abandon_warm(m)
    deadline = ctx.clock.monotonic() + ctx.timing.stop_fallback_s
    while live and ctx.live_rows() and ctx.clock.monotonic() < deadline:
        ctx.clock.sleep(POLL_S)
    return [r.pod_id or r.pod_name or r.id for r in live]


def local_prepare(ctx: SessionCtx) -> None:
    """`rehearse --local` before C0 (m4_local): the report says it is local, the request
    set (the prepared one, else a stand-in built from the repository), no mock pod left."""
    ctx.report.session["local"] = True
    try:
        ctx.report.session["request_set"] = m4_local.ensure_request_set(
            Path(ctx.args.requests_dir), m4_lab.REPO_ROOT
        )
    except Exception as e:  # C0 then reports the missing set
        ctx.report.session["request_set"] = {"error": f"{type(e).__name__}: {e}"[:300]}
    # Stop nothing before C0 unless the manager runs mock pods: `--local` given by mistake
    # on the box in an m4 mode would otherwise stop a paid session's model (it takes no
    # lock there: its acceptance directory is the dev stack's). C0 then refuses.
    why = local_clear_refused(ctx)
    if why is None:
        ctx.report.session["cleared_mock_pods"] = clear_mock_pods(ctx)
    else:
        ctx.report.session["cleared_mock_pods"] = {"skipped": why}


def local_clear_refused(ctx: SessionCtx) -> str | None:
    """Why `local_prepare` must not stop anything (None: the manager runs mock pods: the
    dev stack's local provider or the mock backend, and a serving file that is not
    RunPod's)."""
    try:
        flags = json.loads(ctx.poolmgr.module("m4_pod_ops", "preflight"))
    except Exception as e:
        return f"the poolmgr container's flags could not be read: {type(e).__name__}"
    if not (flags.get("mock_backend") or flags.get("dev_env")):
        return "the poolmgr runs neither the mock backend nor LOOM_ENV=dev"
    if ctx.serving is None:
        return "the serving file could not be read"
    if ctx.serving.provider == "runpod":
        return "the serving file's provider is runpod"
    return None


def _session(args: argparse.Namespace, phase: str, table: ItemTable | None) -> int:
    selected = select_items(phase, args.only)
    ctx = box_ctx(args, phase)
    if phase == "rehearse" and getattr(args, "local", False):
        local_prepare(ctx)
    if phase != "rehearse":
        v = plan_verdict(
            phase,
            selected,
            ctx.rows(),
            ctx.start,
            ctx.clock.now(),
            lease_ttl_s=ctx.timing.lease_ttl_s,
            smoke_runs=smoke_runs_of(args) if phase == "70b" else (),
        )
        say(json.dumps(v.to_json(), indent=2))
        if not v.ok:
            say("refused: the plan does not fit M4's open cap (exit 3)")
            return 3
    path = report_path(args, phase)
    restore = install_signals(ctx)
    try:
        run_session(
            ctx,
            selected,
            table or default_table(),
            setup=box_setup,
            finish=box_finish,
            save=lambda c: write_report(c, path),
        )
    finally:
        restore()
    summary(ctx)
    return ctx.report.exit_code


def cmd_teardown(
    args: argparse.Namespace, table: ItemTable | None = None, phase: str = "teardown"
) -> int:
    """`teardown` (mode m3) and `teardown-money` (an M4 mode, before the switch: C18's
    money step for all of M4, §9 Q17): the stop, then C18 (`m4_c18.c18` picks the half by
    the phase). One driver at a time."""
    try:
        with session_lock(Path(args.acceptance_dir)):
            return _teardown(args, table, phase)
    except SessionLocked as e:
        say(f"refused: {e}")
        return 1


def _teardown(args: argparse.Namespace, table: ItemTable | None, phase: str) -> int:
    ctx = box_ctx(args, phase)
    ctx.report.release = args.release  # the money step's record is checked against it
    path = report_path(args, phase)
    restore = install_signals(ctx)
    try:
        ctx.stopping = True
        ctx.report.stopping = ctx.stop_and_wait(phase)
        run_item(ctx, "c18", (table or default_table()).items["c18"])
    finally:
        restore()
        write_report(ctx, path)
    summary(ctx)
    return ctx.report.exit_code


VERDICT_FILE = "m4-verdict.json"


def _c18_checked_at(doc: dict[str, Any] | None) -> dt.datetime | None:
    c18: dict[str, Any] = next(
        (i for i in (doc or {}).get("items") or [] if i.get("item") == "c18"), {}
    )
    value = (c18.get("numbers") or {}).get("checked_at")
    try:
        t = dt.datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return None if t is None else (t if t.tzinfo else t.replace(tzinfo=dt.UTC))


def teardown_order_problems(
    numbers: dict[str, Any], docs: dict[str, dict[str, Any] | None], start: M4Start
) -> list[str]:
    """§3 step 5: the teardown that ends M4 ran after both sessions (its C18 checked
    after the 8B's and the 70B's own C18), and its balance window starts at M4's baseline
    in m4-start.json (so it covers every session). A teardown that cannot be placed after
    them is no evidence of the last one (incomplete, never a pass)."""
    out: list[str] = []
    td_at = _c18_checked_at({"items": [{"item": "c18", "numbers": numbers}]})
    if td_at is None:
        return ["m4-teardown.json: its C18 has no checked_at: the teardown cannot be dated"]
    for phase in ("8b", "70b"):
        if docs.get(phase) is None:
            continue  # reported as missing by check_session_report
        at = _c18_checked_at(docs[phase])
        if at is None:
            out.append(f"m4-{phase}.json: its C18 has no checked_at: the teardown cannot be dated")
        elif td_at <= at:
            out.append(
                f"m4-teardown.json is not the last teardown: its C18 ({td_at.isoformat()}) is not"
                f" after the {phase}'s ({at.isoformat()}); run `loom-m4-acceptance teardown`"
                " in mode m3"
            )
    base = start.balance_baseline_at
    window = numbers.get("balance_window_from")
    if base is None:
        out.append(f"{START_FILE} holds no balance baseline: the teardown reconciled nothing")
    elif window != base.isoformat():
        out.append(
            f"m4-teardown.json: its balance window starts at {window!r}, not M4's baseline"
            f" {base.isoformat()} ({START_FILE})"
        )
    return out


def m4_verdict(
    acceptance_dir: Path, domain: str | None, current_release: str | None, now: dt.datetime
) -> tuple[dict[str, Any], int]:
    """§3, §7: M4's verdict from the reports alone (no spend, no container): the box's
    rehearsal, the 8B's and the 70B's own reports (each recomputed from its items,
    `check_session_report`), all of one release, the last teardown (C18 PASS in mode m3),
    and m4-start.json (M4's start, the FP8 smoke recorded as passed before the 70B).
    Returns (the verdict document, the exit code: 0 passed, 1 something failed, 4
    incomplete: a report missing or holding a NOT RUN). M4 passes only on exit 0."""
    fails: list[str] = []
    incomplete: list[str] = []
    docs = {
        phase: read_json(acceptance_dir / f"m4-{phase}.json")
        for phase in ("rehearse", "8b", "70b", "teardown")
    }
    releases = {
        phase: (docs[phase] or {}).get("release")
        for phase in ("rehearse", "8b", "70b")
        if docs[phase] is not None
    }
    release = releases.get("8b") or releases.get("70b") or releases.get("rehearse")
    if len(set(releases.values())) > 1:
        fails.append(f"the reports are of different releases: {releases}")

    def judge(problems: list[str]) -> None:
        for prob in problems:
            if prob.startswith("no ") or "incomplete" in prob:
                incomplete.append(prob)
            else:
                fails.append(prob)

    if docs["rehearse"] is None:
        incomplete.append("no m4-rehearse.json")
    else:
        judge(check_rehearsal(docs["rehearse"], release, domain))
    for phase in ("8b", "70b"):
        judge(check_session_report(docs[phase], phase, release))
    try:
        start = M4Start.load(acceptance_dir / START_FILE)
    except (OSError, ValueError, KeyError) as e:
        fails.append(f"{START_FILE} unreadable: {type(e).__name__}")
        start = M4Start()
    td = docs["teardown"]
    if td is None:
        incomplete.append(
            "no m4-teardown.json: run `loom-m4-acceptance teardown-money` in the M4 mode, then"
            " `teardown` in mode m3 (§9 Q17)"
        )
    else:
        t_fails, t_incomplete = report_items_problems(td, "teardown")
        fails += [f"m4-teardown.json: {x}" for x in t_fails]
        incomplete += [f"m4-teardown.json: {x}" for x in t_incomplete]
        c18: dict[str, Any] = next((i for i in td.get("items") or [] if i.get("item") == "c18"), {})
        if (c18.get("numbers") or {}).get("serving_mode") != "m3":
            fails.append("m4-teardown.json: the last teardown did not see the box in mode m3")
        if td.get("driver") != "loom-m4-acceptance" or td.get("phase") != "teardown":
            fails.append("m4-teardown.json is not loom-m4-acceptance's teardown report")
        incomplete += teardown_order_problems(c18.get("numbers") or {}, docs, start)
        if c18.get("status") != "FAIL":  # D8, D9 (§9 Q17): named parts of the teardown
            incomplete += m4_c18.late_problems(c18.get("numbers") or {})
    if start.started_at is None:
        incomplete.append(f"no {START_FILE} with M4's start")
    if start.release_pass(release) is None:
        incomplete.append(
            f"{START_FILE} records no counted FP8 smoke run that passed on the release's"
            f" commit {str(release)[:12]} (§3 step 3, §9 answer 21)"
        )
    incomplete += [f"{START_FILE}: {p}" for p in start.start_problems()]
    incomplete += [f"{START_FILE}: {p}" for p in start.order_problems()]
    code = 1 if fails else (4 if incomplete else 0)
    doc = {
        "driver": "loom-m4-acceptance",
        "command": "verdict",
        "checked_at": now.isoformat(),
        "release": release,
        "releases": releases,
        "current_release": current_release,
        "passed": code == 0,
        "exit_code": code,
        "failures": fails,
        "incomplete": incomplete,
    }
    return doc, code


def cmd_verdict(args: argparse.Namespace) -> int:
    acceptance_dir = Path(args.acceptance_dir)
    doc, code = m4_verdict(acceptance_dir, args.domain, args.release, dt.datetime.now(dt.UTC))
    path = Path(args.json) if args.json else acceptance_dir / VERDICT_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2) + "\n")
    except OSError as e:
        say(f"verdict not written to {path}: {e}")
    say(json.dumps(doc, indent=2))
    say(f"M4 {'PASSED' if code == 0 else 'FAILED' if code == 1 else 'INCOMPLETE'} (exit {code})")
    return code


def cmd_c18_look(args: argparse.Namespace, clock: Any = None) -> int:
    """`c18-look --phase P [--kind look|late]` (§4 C18, §9 Q17, the user's D7 and D8): C18
    of `m4-P.json` is PENDING; the operator looks at the serving account's billing page
    once the money half has settled (`look_needed`: from `not_before` on) and answers the
    MANUAL step `manual/P-c18-look.json` (300 s), listing the hourly rows the page showed.
    The answer is judged (`m4_c18.judge_look`) and the report rewritten: C18 PASS (every
    billed hour listed, each Total within $0.001 of RunPod's bill, no data-transfer line),
    FAIL (a data-transfer line, or a Total above the bill by more than $0.001), or still
    PENDING ("not made yet": too early, an hour missing or a Total below the bill;
    "refused": an incomplete answer; look again later). `--kind late` (the teardown only):
    M4's late re-read, `manual/teardown-c18-late.json`, judged by `m4_c18.judge_late`; the
    teardown's C18 passes only when a look and the late re-read both passed. Every look is
    kept in C18's `looks` or `late_reads`. Exits with the report's code (0 passed, 1
    failed, 4 incomplete); 2 when the report cannot take the look. One driver at a time."""
    from loom_devstack.m4_session import SystemClock

    try:
        with session_lock(Path(args.acceptance_dir)):
            return _c18_look(args, clock or SystemClock())
    except SessionLocked as e:
        say(f"refused: {e}")
        return 1


def _c18_look(args: argparse.Namespace, clock: Any) -> int:
    acc = Path(args.acceptance_dir)
    path = acc / f"m4-{args.phase}.json"
    doc = read_json(path)
    if doc is None:
        say(f"refused: no {path.name} to take the look")
        return 2
    kind = getattr(args, "kind", "look")
    try:
        prompt = m4_c18.look_prompt(doc, kind)
    except m4_c18.LookRefused as e:
        say(f"refused: {path.name}: {e}")
        return 2
    name = m4_c18.LATE if kind == "late" else m4_c18.LOOK
    answer = m4_c18.wait_look(
        clock, acc / "manual" / f"{args.phase}-{name}.json", prompt, args.manual_timeout_s
    )
    record: dict[str, Any] = {
        "driver": "loom-m4-acceptance",
        "command": "c18-look",
        "phase": args.phase,
        "kind": kind,
        "report": path.name,
        "judged_at": clock.now().isoformat(),
        "answer": answer,
    }
    if answer is None:
        record["outcome"] = "no answer"
        say(f"no answer within {args.manual_timeout_s:.0f} s: C18 stays PENDING")
        code = 4
    else:
        record["outcome"] = m4_c18.apply_look(doc, answer, clock.now(), kind)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2, default=str))
        tmp.replace(path)
        code = M4Report.judged(doc).exit_code
        status = m4_c18.c18_item(doc)["status"]
        say(f"look: {record['outcome']}; {path.name}'s C18 is now {status}")
    record["exit_code"] = code
    if args.json:
        Path(args.json).write_text(json.dumps(record, indent=2) + "\n")
    return code


def cmd_probe(args: argparse.Namespace) -> int:
    """`probe`: `m4_probe.cmd_probe` (imported here: it imports this module)."""
    from loom_devstack import m4_probe

    return m4_probe.cmd_probe(args)


def _probe_cap(value: str) -> Decimal:
    from loom_devstack.m4_probe import PROBE_CAP_USD

    try:
        d = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{value!r} is not a dollar amount") from None
    if not d.is_finite() or d <= 0 or d > PROBE_CAP_USD:
        raise argparse.ArgumentTypeError(
            f"{value}: outside (0, {PROBE_CAP_USD}] (the owner's cap for the probe)"
        )
    return d


def _minutes(value: str) -> float:
    try:
        f = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of minutes") from None
    if not math.isfinite(f) or f <= 0:
        raise argparse.ArgumentTypeError(f"{value}: not a positive number of minutes")
    return f


def _global_ip(value: str) -> str:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an IP address") from None
    if ip.version != 4 or not ip.is_global:
        raise argparse.ArgumentTypeError(f"{value} is not a public IPv4 address")
    return value


def _usd(value: str) -> Decimal:
    try:
        d = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{value!r} is not a dollar amount") from None
    if d < 0 or d > FP8_SMOKE_CAP_USD:
        raise argparse.ArgumentTypeError(
            f"{value}: outside 0..{FP8_SMOKE_CAP_USD} (the smoke's cap)"
        )
    return d


BOX_GATEWAY_METRICS = "http://gateway:9100/metrics"


def resolve_defaults(args: argparse.Namespace) -> None:
    """The options left unset: the box's values, or with `rehearse --local` the dev
    stack's (`m4_local.apply_defaults`)."""
    if getattr(args, "local", False):
        m4_local.apply_defaults(args)
        return
    if not args.gateway_metrics:
        args.gateway_metrics = BOX_GATEWAY_METRICS
    if not args.acceptance_dir:
        args.acceptance_dir = str(ACCEPTANCE_DIR)
    if not args.requests_dir:
        args.requests_dir = str(Path(args.acceptance_dir) / "requests")
    if not args.lab_root:
        args.lab_root = m4_lab.IN_IMAGE_DIR


def _box_options(p: argparse.ArgumentParser) -> None:
    env = os.environ.get
    p.add_argument("--domain", default=env("LOOM_DOMAIN"), help="the site's domain")
    p.add_argument("--release", default=env("LOOM_RELEASE"), help="the release sha")
    p.add_argument(
        "--release-json",
        help="release.json as loom-deploy copies it (default: <acceptance dir>/release.json)",
    )
    p.add_argument(
        "--elastic-ip",
        default=env("LOOM_ELASTIC_IP"),
        help="the site's elastic_ip (required by `run`: C0's [<EIP>/32], C2, C13)",
    )
    p.add_argument("--project", default=env("COMPOSE_PROJECT_NAME"))
    p.add_argument("--database-url", dest="database_url")
    p.add_argument("--redis-url", dest="redis_url")
    p.add_argument(
        "--gateway-url",
        help="the public gateway URL (default https://api.<domain>/v1); another one only for"
        " a local rehearsal on the dev stack (http://gateway:8080/v1)",
    )
    p.add_argument("--gateway-metrics", help=f"default {BOX_GATEWAY_METRICS}")
    p.add_argument("--acceptance-dir", help=f"default {ACCEPTANCE_DIR}")
    p.add_argument("--requests-dir", help="default <acceptance dir>/requests")
    p.add_argument(
        "--lab-root", help=f"where the Lab CSVs are (P12), default {m4_lab.IN_IMAGE_DIR}"
    )
    p.add_argument("--json", help="the report (default: <acceptance dir>/m4-<phase>.json)")
    p.add_argument(
        "--manual-timeout-s",
        type=float,
        default=MANUAL_TIMEOUT_S,
        help=f"MANUAL steps' wait; at most {MANUAL_TIMEOUT_S:.0f} in a paid session (§3)",
    )
    p.add_argument("--only", help="comma-separated items, e.g. c1,c4 (C0, C7, C18 always run)")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loom-m4-acceptance", description=__doc__.splitlines()[0], allow_abbrev=False
    )
    sub = p.add_subparsers(dest="command", required=True)
    plan = sub.add_parser(
        "plan", help="estimate vs M4's open cap; exit 3 = refused", allow_abbrev=False
    )
    plan.add_argument("--phase", choices=("8b", "70b"), required=True)
    plan.add_argument(
        "--fp8-smoke-usd",
        type=_usd,
        action="append",
        help="70B: each FP8 smoke run's reported cost (at most two)",
    )
    plan.add_argument("--fp8-smoke-record", action="append", help=RECORD_HELP)
    plan.add_argument("--fp8-smoke-refused", action="append", help=REFUSED_HELP)
    plan.add_argument(
        "--before-fp8-smoke",
        action="store_true",
        help=(
            "before an FP8 smoke run: at most two counted runs, and after a pass only for a"
            " new release (the box's release differs from the passed run's recorded commit,"
            " §9 answer 21); and M4-to-date (every smoke run so far given with"
            " --fp8-smoke-record, --fp8-smoke-usd and --fp8-smoke-refused) + $1.25 x the"
            f" counted runs not yet used must be at most ${M4_CAP_USD} (§3, §9 answer 20);"
            " exit 3 = stop and report"
        ),
    )
    _box_options(plan)
    reh = sub.add_parser("rehearse", help="mode m3, mock backend, free", allow_abbrev=False)
    reh.add_argument(
        "--local",
        action="store_true",
        help="on the dev compose stack (docker-compose.yml, the mock backend) instead of the"
        " box: its URLs and database, a stand-in request set unless --requests-dir has one;"
        " the report never counts as the box's rehearsal (m4_local)",
    )
    _box_options(reh)
    run = sub.add_parser("run", help="a paid session (8B or 70B)", allow_abbrev=False)
    run.add_argument("--phase", choices=("8b", "70b"), required=True)
    run.add_argument("--other-ip", type=_global_ip, help="C3: the laptop's public IPv4")
    run.add_argument("--c3-csr", help="C3: the laptop's CSR, one base64 line (public)")
    run.add_argument(
        "--fp8-smoke",
        action="append",
        help=(
            "70B: an FP8 smoke run's id; one pair per run that got a pod, the failed one "
            "too (at most two; not a run that only waited for stock)"
        ),
    )
    run.add_argument(
        "--fp8-smoke-usd",
        type=_usd,
        action="append",
        help="70B: that run's reported cost, in the same order as --fp8-smoke",
    )
    run.add_argument("--fp8-smoke-record", action="append", help=RECORD_HELP)
    run.add_argument("--fp8-smoke-refused", action="append", help=REFUSED_HELP)
    _box_options(run)
    tm = sub.add_parser(
        "teardown-money",
        help="C18's money step for all of M4, in the M4 mode before the switch to m3 (§9 Q17)",
        allow_abbrev=False,
    )
    _box_options(tm)
    td = sub.add_parser(
        "teardown", help="C18 in mode m3, after `teardown-money` and the switch", allow_abbrev=False
    )
    _box_options(td)
    lk = sub.add_parser(
        "c18-look",
        help="C18's console look, made once the billing page lists the hours RunPod billed:"
        " its answer writes C18's verdict into m4-<phase>.json (§4 C18, §9 Q17)",
        allow_abbrev=False,
    )
    lk.add_argument("--phase", choices=("8b", "70b", "teardown"), required=True)
    lk.add_argument(
        "--kind",
        choices=m4_c18.KINDS,
        default="look",
        help="look (default), or late: the teardown's late re-read, 25 h after M4's last pod",
    )
    _box_options(lk)
    vd = sub.add_parser(
        "verdict",
        help="M4's verdict from the reports (rehearsal, 8B, 70B, teardown); exit 0 = passed",
        allow_abbrev=False,
    )
    _box_options(vd)
    pr = sub.add_parser(
        "probe",
        help="one 8B pod, a diagnostic run with no verdict (m4_probe; serving mode m4-8b only)",
        allow_abbrev=False,
    )
    pr.add_argument(
        "--cap-usd",
        type=_probe_cap,
        default=Decimal("2.50"),
        help="the probe's own cap, at most 2.50 (the owner's, 2026-12-10); default 2.50",
    )
    pr.add_argument(
        "--time-box-min",
        type=_minutes,
        default=90.0,
        help="the time box from the first create, minutes (default 90)",
    )
    pr.add_argument("--rep", type=int, default=2, help="the 8B set's repetition (default 2)")
    pr.add_argument("--skip-gateway-rep", action="store_true", help="skip (a)")
    pr.add_argument("--skip-sweep", action="store_true", help="skip (b), the mixed sweep")
    pr.add_argument("--skip-sampler-ab", action="store_true", help="skip (c), the sampler A/B")
    pr.add_argument(
        "--skip-pod-logs", action="store_true", help="skip both pod-log copies (after (b), and (d))"
    )
    _box_options(pr)
    return p


def external_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loom-m4-acceptance --external",
        description="C3 on the operator's laptop (§4, §8)",
        allow_abbrev=False,
    )
    p.add_argument("--external", action="store_true", required=True)
    p.add_argument("--c3-prepare", action="store_true", help="print the IP, make a key and CSR")
    p.add_argument("--c3-dir", required=True, help="where the key lives (0600, never printed)")
    p.add_argument("--pod", help="<ip>:<port> of the pod's proxy")
    p.add_argument("--server-name", help="the pod id")
    p.add_argument("--client-cert", help="the certificate the box run printed (base64)")
    return p


PROBE_REPORT = re.compile(r"^m4-probe-\d{8}T\d{6}Z\.json$")


def probe_usage(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """`probe`'s usage errors (exit 2): what a paid run needs (`--elastic-ip`, `--domain`,
    at most 300 s for a MANUAL step, the public URL), no `--only`, and a report named
    `m4-probe-<UTC>.json` (never a session's or the verdict's report)."""
    if args.only:
        p.error("probe takes no --only: skip its steps with --skip-*")
    if not args.elastic_ip:
        p.error("probe needs --elastic-ip (or LOOM_ELASTIC_IP): its preflight checks [<EIP>/32]")
    try:
        _global_ip(args.elastic_ip)
    except argparse.ArgumentTypeError as e:
        p.error(f"--elastic-ip: {e}")
    if not args.domain:
        p.error("--domain (or LOOM_DOMAIN) is required")
    if args.gateway_url:
        p.error("--gateway-url is for a local rehearsal: the probe goes through the site")
    if not 0 < args.manual_timeout_s <= MANUAL_TIMEOUT_S:
        p.error(
            f"--manual-timeout-s {args.manual_timeout_s:g}: a paid run waits at most"
            f" {MANUAL_TIMEOUT_S:.0f} s"
        )
    if args.json and not PROBE_REPORT.match(Path(args.json).name):
        p.error(
            f"--json {args.json}: the probe writes only m4-probe-<UTC>.json, never a session's"
            " or the verdict's report"
        )


def main(argv: list[str] | None = None, table: ItemTable | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--external" in argv:
        ext = external_parser()
        args = ext.parse_args(argv)
        if args.c3_prepare:
            if args.pod or args.server_name or args.client_cert:
                ext.error("--c3-prepare takes only --c3-dir")
            sys.exit(m4_items_tls.external_prepare(args))
        if not (args.pod and args.server_name and args.client_cert):
            ext.error("the probe needs --pod, --server-name and --client-cert")
        sys.exit(m4_items_tls.external_probe(args))
    p = parser()
    args = p.parse_args(argv)
    resolve_defaults(args)
    if args.command == "teardown":
        sys.exit(cmd_teardown(args, table))
    if args.command == "teardown-money":
        sys.exit(cmd_teardown(args, table, m4_c18.MONEY_PHASE))
    if args.command == "verdict":
        sys.exit(cmd_verdict(args))
    if args.command == "c18-look":
        sys.exit(cmd_c18_look(args))
    if args.command == "probe":
        probe_usage(p, args)
        sys.exit(cmd_probe(args))
    phase = "rehearse" if args.command == "rehearse" else args.phase
    try:
        selected = select_items(phase, args.only)
    except UsageError as e:
        p.error(str(e))
    if args.command == "run":
        if "c3" in selected and not (args.other_ip and args.c3_csr):
            p.error("C3 needs --other-ip and --c3-csr (or leave c3 out with --only)")
        if not args.elastic_ip:
            p.error("run needs --elastic-ip (or LOOM_ELASTIC_IP): C0 checks [<EIP>/32]")
        try:
            _global_ip(args.elastic_ip)
        except argparse.ArgumentTypeError as e:
            p.error(f"--elastic-ip: {e}")
        if not 0 < args.manual_timeout_s <= MANUAL_TIMEOUT_S:
            p.error(
                f"--manual-timeout-s {args.manual_timeout_s:g}: a paid session waits at most"
                f" {MANUAL_TIMEOUT_S:.0f} s (§3; the budget's planned lengths assume it)"
            )
        if phase == "70b" and not (args.fp8_smoke or args.fp8_smoke_record):
            p.error(
                "the 70B needs --fp8-smoke-record <run-record.json> of each counted smoke run"
                " (or --fp8-smoke <run id> --fp8-smoke-usd <usd> for a run with no bench record),"
                " one of them recorded as passed on this release's commit (§3 step 3)"
            )
    if args.command in ("run", "plan"):
        try:
            smoke_runs_of(args)
        except UsageError as e:
            p.error(str(e))
    if args.command in ("run", "rehearse") and not (args.domain or args.gateway_url):
        p.error("--domain (or LOOM_DOMAIN) is required")
    if args.command == "run" and args.gateway_url:
        p.error("--gateway-url is for a local rehearsal: a paid session goes through the site")
    if args.command == "rehearse" and args.gateway_url and not args.local:
        # §3 step 1: the box's rehearsal measures the path the paid runs use (Caddy,
        # Docker's NAT, the public URL); a report that skipped it must not gate C5b.
        p.error(
            "--gateway-url is for a local rehearsal (--local): the box's rehearsal goes"
            " through the public URL, https://api.<domain>/v1 (§3 step 1)"
        )
    if args.command == "plan":
        sys.exit(cmd_plan(args))
    sys.exit(cmd_session(args, phase, table))


if __name__ == "__main__":
    main()
