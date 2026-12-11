"""`loom-m4-acceptance probe`: one 8B pod for a diagnostic run, with no verdict.

Why it exists. The paid 8B session of 2026-12-10 on release a0f7154 failed C10. That
FAIL stands, and nothing here changes it. The owner's answer of 2026-12-10 (about
23:34Z, in the question form) chose "Both runs (Recommended)". Its text says: "Bench run
first (about $1-1.50 with its smoke, cap $3, bench budget), then the probe pod (about
$1.10, cap $2.50, inside M4's $48)". The probe option's text adds: "Proves the freeze fix
and measures the pod sampler's cost. Reverses your 2026-12-09 choice of no separate
diagnostic pod; its numbers are never a verdict." The design is W2 of the scope study
(a new subcommand, allowed in serving mode m4-8b only, reusing the driver's session
context with its caps, stop rules, time box and exit-path stop, C7's wake, C10's
repetition runner and the pod-log copy).

    loom-m4-acceptance probe [--cap-usd 2.50] [--time-box-min 90] [--rep 2]
        [--skip-gateway-rep] [--skip-sweep] [--skip-sampler-ab] [--skip-pod-logs]

On the box it runs only through `loom-deploy acceptance --driver m4 -- probe ...`, which
refuses it in any serving mode but m4-8b and names its report `m4-probe-<UTC>.json`.

What it does, in order:

1. Preflight (before any pod), the checks a paid run's C0 makes, for the 8B: the release
   and serving mode (m4-8b), the poolmgr container's prerequisites, the serving file, the
   gateway's metrics, the request set and the Lab files, the lease writer, no live pod
   row, no hold, no other org's key, RunPod listing no pod, and this release's rehearsal
   (`m4_acceptance.check_rehearsal`, as `run` does). Then the money (below). Then the
   operator's MANUAL confirmation (`manual/probe-c0.json`, as C0's: the prompt says this
   is a diagnostic probe and names its cap). Then the serving balance, read and settled
   by the driver itself (`m4_c18.c0_balance`) against M4's baseline.
2. C7's wake (`m4_acceptance.wake_and_wait`, with every stop rule of `SessionCtx`). The
   pod's stages are recorded, with the seconds of each.
3. Both paths' C10 preflight (`m4_items_load.c10_preflight`), once.
4. (a) One C10-shaped gateway repetition (`m4_items_load.gateway_rep`) of one fixed
   repetition of the 8B set (`--rep`, default 2), with the trickle running.
5. (b) The customer-mix sweep through the gateway, PLAN.md §4's load (2): at each batch
   size of `SWEEP_SIZES` (1 to 80) that many requests at once, one full pass, then on in
   turn until `SWEEP_LOAD_S` (600 s, the plan's "about 10 min") has gone by. Row 0 of
   each batch is greedy; the others take the kinds of `SWEEP_FIELDS` in turn (default-
   sampled, seeded, temperature only, p-only, k-only, greedy with a presence penalty,
   min_p, each penalty, logit_bias, n 4 and 16, json_schema, tools with tool_choice
   required, and logprobs at each class of `SWEEP_LOGPROB_CLASSES`). Numbers only.
6. The pod-log copy after (b) (label `probe-after-b`, `POD_LOGS_AFTER_B_LABEL`) and its
   reading, as in step 8, so the evidence of (a) and (b) is on the box before (c)
   starts: a stop during (c) (the time box, most likely: a slow cold start eats its
   slack) never runs step 8. A copy or a reading that fails is recorded and the probe
   goes on. It runs when both (c) and the copies are planned.
7. (c) The pod sampler's on/off comparison on the direct path: `SAMPLER_ORDER` (on, off,
   off, on, off, on, on, off), 8 direct repetitions of the same fixed repetition (the
   same seed every time; `direct_rep` gives each a fresh cache_salt) at C10's rate and
   window. First the sampler's start line is read: a sampler older than
   `SAMPLER_PAUSE_VERSION` has no SIGUSR1 handler and would die on it, so then (or when
   the line cannot be read) no signal is sent and (c) is skipped with its reason. Before
   each repetition the sampler is paused (SIGUSR1) or resumed (SIGUSR2) over the
   manager's SSH, and its state is read back ("off": its last `pause` line says paused
   and no nvidia-smi is a child of it any more; "on": an `s` line after the signal);
   after it, the state is read again, and the sampler's `s` lines inside the
   repetition's measured window are counted: an "on" repetition with fewer than
   `SAMPLER_ON_MIN_LINES_FRACTION` of the window's seconds, or an "off" one with any,
   does not count ("sampler state not confirmed"). Pairs are (0,1), (2,3), (4,5), (6,7);
   each holds one "on" and one "off".
8. (d) The pod-log copy (`m4_items_pod.snapshot_pod_logs`, label `probe`), with the
   compile guard's and the warm-up's files, and the reader `m4_probe_read` in the poolmgr
   container: the pod fix's own `compiles_after` counts after ready, the plugin's lines,
   the warm-up's results and the sampler's host facts. The reader takes each kind of
   file from the latest copy that has it; the report's `pod_evidence` names the copies
   made (or failed) and the copy each kind came from (`read_from`).

Each of steps 3-8 can be skipped by its flag (`--skip-pod-logs` skips both copies); by
default all run. A step that raises is recorded (its `error`) and the probe goes on; a
stop (`SessionStop`) ends it.

Money. Three bounds, all checked before the first create:
- M4's own rule: the driver's cap (`M4_CAP_USD`, $52.50 since the user's answer of
  2026-12-11; $35 when the probe was approved) and M4's open cap (the cap - M4 to date -
  $1.25 x the FP8 smoke runs still allowed). The probe's plan is
  priced as `plan` prices a session: the 8B's price ceiling ($1.16/h) x max(time box +
  lease_ttl_s, the reaper's tail of 2.5 h). `ctx.require_budget` runs before every step,
  as in a session. The serving guard (`monthly_cap_usd`, exactly `SERVING_GUARD_USD`,
  $29.50 since 2026-12-11; it was 32.5) is the manager's, and the preflight checks it as
  C0 does.
- The probe's own cap (`--cap-usd`, default and highest $2.50: `PROBE_CAP_USD`). Who needs
  it: the owner, who approved the probe at that cap. Where it comes from: the owner's
  answer above ("cap $2.50, inside M4's $48"). It is never above M4's open cap. The plan
  (the price ceiling x (time box + lease_ttl_s)) must fit it, and before every step the
  pod spend since the probe started plus the step's need (live pods x (the step's planned
  seconds + lease_ttl_s), a create at the price ceiling) must fit it too.
  One window is outside the $2.50: the wake, from the create until the pod's container
  starts (while it pulls the image). If the manager or the box is lost in that window,
  the pod has no lease watchdog yet (M4 spec §6, "Lost manager before the container
  starts") and nothing stops it but the reaper, up to 2.5 h from its create
  (`REAPER_TAIL_S`): about $2.90 at the price ceiling (an estimate, not measured), above
  the owner's $2.50. Once the container runs, `serve_start.sh`'s watchdog ends the pod
  within `lease_ttl_s` (1200 s in m4-8b) of the last lease write, and the probe's cap
  counts that (each step's need is its planned seconds + `lease_ttl_s`). M4's rule above
  counts the wake's window (it prices the create at the reaper's tail); the probe's own
  cap does not. The owner's answer of 2026-12-04 (an overrun accepted up to the serving
  account's $50 balance) does NOT cover it: that answer is for a pod the manager creates
  on its own (a second create after a failed bootstrap, or a replacement), and the
  probe's pod is the driver's own wake create. The owner decides that window's case
  before the run; no answer on record covers it. (If only the driver dies and the
  manager lives, the manager's idle stop ends the pod; not measured.)
- The pod's spend lands in `serving_pods`, as a session's does, so M4 to date (and every
  later C0 and C18) counts it.

The time box (`--time-box-min`, default 90 min, `PROBE_TIME_BOX_S`) runs from the first
create, as a session's does (`SessionCtx.time_box_s`). Who needs it: the cap arithmetic
above. Where it comes from: the scope study's W2 ("Worst case about 2.0 USD with a 90 min
time box plus the 20 min lease tail"), copied. Every exit path (the end, an error, a
stop rule, SIGINT, SIGTERM, SIGHUP) stops the model and waits for no live pod, with the
same 630 s fallback terminate as a session (`SessionCtx.stop_and_wait`).

The report, `m4-probe-<UTC>.json`, holds numbers and facts only. Its first field says it
is diagnostic only. It never holds an item verdict: no field whose value is an item
status (`ITEM_STATUSES`), no `verdict` field and no item record (`item` with `status`);
`withhold_verdicts` replaces any such field before the report is written and lists it in
`verdict_fields_withheld`. Every other text (identifiers, keys, the driver's stop reasons
and state names, an error's own words) is written exactly as the driver has it. It never
reads or writes `m4-8b.json` (or any other
session or verdict report), and never writes `m4-start.json`. It reads `m4-start.json`
(M4's start and balance baseline, for the money rules above) and `m4-rehearse.json` (the
rehearsal check `run` makes), both read-only. It also writes the repetitions'
per-request client rows as `c10/c10-probe-<UTC>.json.gz` (`m4_items_load.write_records`,
no prompt, key or token).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import json
import math
import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from loom_devstack import m4_acceptance as drv
from loom_devstack import m4_c10_judge as judge
from loom_devstack import m4_c18
from loom_devstack import m4_items_load as load
from loom_devstack import m4_items_pod as pod
from loom_devstack.acceptance import AcceptanceError, ItemResult, say
from loom_devstack.m4_requests import RequestSetError, load_set
from loom_devstack.m4_session import (
    FALLBACK_SETTLE_S,
    M4_CAP_USD,
    PRICE_CEILING_USD_PER_H,
    REAPER_TAIL_S,
    SERVING_BALANCE_MAX_USD,
    SIGNAL_SETTLE_S,
    NotRun,
    PodRow,
    SessionCtx,
    SessionStop,
    billed_micros,
    m4_to_date_micros,
    open_cap_micros,
    redact,
    usd,
    usd_micros,
)

# ---------------------------------------------------------------------------- constants

PROBE_PHASE = "probe"
PROBE_SET = "8b"  # the 8B's serving file, request set and checks
DRIVER = "loom-m4-acceptance probe"  # never "loom-m4-acceptance": no session report reader
REPORT_FORMAT = "loom-m4-probe/1"
REPORT_NAME = drv.PROBE_REPORT  # m4-probe-<UTC>.json (deploy.M4Args.report)
DIAGNOSTIC_ONLY = (
    "Diagnostic only. This is loom-m4-acceptance probe: one 8B pod measured for the owner's"
    " questions after the C10 result of 2026-12-10. Its numbers are never a verdict on any"
    " M4 item, never an item's evidence, and change no report, record, limit or rule."
)
# The owner's answer of 2026-12-10 (about 23:34Z): "cap $2.50, inside M4's $48". The
# probe's default and highest cap; a higher one needs a new answer from the owner.
PROBE_CAP_USD = Decimal("2.50")
# 90 min: the scope study's W2 ("a 90 min time box"), copied. With the 8B's price ceiling
# and lease_ttl_s 1200 it prices at $2.1267, inside the cap (test_devstack_m4_probe.py).
PROBE_TIME_BOX_S = 5400.0
PROBE_REP = load.REHEARSAL_REP  # the 8B set's rep 2, the one the rehearsal sends
# The sampler comparison's order (the scope study's: "4 pairs, ordered on-off-off-on, then
# off-on-on-off: 8 reps"). Pairs are consecutive: (0,1), (2,3), (4,5), (6,7).
SAMPLER_ORDER: tuple[str, ...] = ("on", "off", "off", "on", "off", "on", "on", "off")
# The mixed-batch sweep's batch sizes: the pod fix's compile-probe sizes (PLAN.md §2.2 P,
# design 2's list, which straddles every split-kernel edge at 142 SMs), copied.
SWEEP_SIZES: tuple[int, ...] = (1, 2, 3, 4, 5, 8, 9, 16, 17, 18, 32, 35, 36, 48, 64, 65, 80)
# The sweep's load: PLAN.md §4 ("Only a paid pod proves the fix", load (2)): "about 10 min
# of customer-mix load through the gateway: greedy, default-sampled, seeded, p-only,
# k-only, logprobs at each class up to 20, min_p, penalties, logit_bias, n up to 16,
# json_schema, tools with tool_choice required, concurrency stepped over the probe's
# sizes". Who needs it: the owner, reading the probe's compile counts after ready against
# that load. 600 s is the plan's "about 10 min", copied. The sweep always sends one full
# pass over `SWEEP_SIZES`, then goes on batch by batch until the 600 s are over.
SWEEP_LOAD_S = 600.0
SWEEP_MAX_TOKENS = 16
SWEEP_SEED_BASE = 1234
# Every logprobs class up to vLLM's max_logprobs 20: `pod_warmup.LOGPROB_CLASSES`, copied
# (test_devstack_m4_probe.py checks they stay equal).
SWEEP_LOGPROB_CLASSES: tuple[int, ...] = (0, 1, 2, 3, 4, 7, 8, 14, 15, 16, 20)
# The two guided kinds run without `ignore_eos` (the grammar must be able to end) and
# with `pod_warmup.TOOLS_MAX_TOKENS`, copied: a required tool call shorter than this
# completes, so vLLM's parse of it does not fail on truncated JSON (INFERRED there).
SWEEP_GUIDED_MAX_TOKENS = 128
_SWEEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
# The mix's kinds and their fields (the values are `pod_warmup`'s W1 and W3 items', copied;
# the test checks they stay equal). "seeded" gets its seed and "logprobs" its
# `top_logprobs` class per row (`sweep_body`).
SWEEP_FIELDS: dict[str, dict[str, Any]] = {
    "greedy": {"temperature": 0},
    "default": {},  # the model's own sampling (generation_config)
    "seeded": {},
    "temp07": {"temperature": 0.7, "top_p": 1, "top_k": -1},
    "p_only": {"top_k": -1, "top_p": 0.9},
    "k_only": {"top_k": 20, "top_p": 1},
    "greedy_presence": {"temperature": 0, "presence_penalty": 0.5},
    "min_p": {"min_p": 0.1},
    "frequency_penalty": {"frequency_penalty": 0.5},
    "presence_penalty": {"presence_penalty": 0.5},
    "repetition_penalty": {"repetition_penalty": 1.1},
    "logit_bias": {"logit_bias": {"0": -1}},
    "n4": {"n": 4},
    "n16": {"n": 16},
    "json_schema": {
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "city", "schema": _SWEEP_SCHEMA},
        }
    },
    "tools_required": {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "The weather in a city.",
                    "parameters": _SWEEP_SCHEMA,
                },
            }
        ],
        "tool_choice": "required",
    },
    "logprobs": {"logprobs": True},
}
SWEEP_KINDS: tuple[str, ...] = tuple(SWEEP_FIELDS)
SWEEP_GUIDED = frozenset({"json_schema", "tools_required"})
SWEEP_TIMEOUT_S = 120.0
SWEEP_PROMPT = "Count from one to forty in words, one number per line."
# vLLM's own histograms the probe reads at each window's edges (names as the 2026-12-10
# pod listed them in its sampler's `vllm_names`).
ENGINE_METRICS: dict[str, str] = {
    "ttft": "vllm:time_to_first_token_seconds",
    "e2e": "vllm:e2e_request_latency_seconds",
    "prefill": "vllm:request_prefill_time_seconds",
    "queue": "vllm:request_queue_time_seconds",
    "tpot": "vllm:request_time_per_output_token_seconds",
    "itl": "vllm:inter_token_latency_seconds",
}

# Planned seconds per step (the budget rules' `planned_s`), from the session's own numbers.
REP_PLANNED_S = load.LAB_WINDOW[PROBE_SET][0] + load.LAB_WINDOW[PROBE_SET][2]  # 255 + 60
WAKE_PLANNED_S = 420.0  # the 8B's C7 step (m4_acceptance.STEPS["8b"])
PATHS_PREFLIGHT_S = 120.0  # both paths' 3 streams, the log join (an estimate)
# The sweep's load and one batch begun at its end (a batch waits at most its timeout).
SWEEP_PLANNED_S = SWEEP_LOAD_S + SWEEP_TIMEOUT_S
SWITCH_PLANNED_S = 30.0  # two SSH calls per repetition, 15 s each at most (SWITCH_WAIT_S)
# Each pod-log copy (the one after (b) and the last one): the copy and its reading.
POD_LOGS_PLANNED_S = pod.POD_LOGS_TIMEOUT_S + pod.POD_LOGS_EXEC_EXTRA_S + 60.0
SWITCH_WAIT_S = 15.0
SWITCH_SSH_TIMEOUT_S = 60.0
READ_TIMEOUT_S = 300.0
# The pod-log copies' labels (`m4_probe_read.LABELS`): the one right after (b), the last.
POD_LOGS_AFTER_B_LABEL = "probe-after-b"
POD_LOGS_LABEL = "probe"
# The pod sampler's VERSION that added the pause and resume signals (SIGUSR1, SIGUSR2;
# `loom_poolmgr/scripts/pod_sampler.py`: "VERSION = 2  # 2: the start line's host facts,
# the pause and resume lines"), copied. Its start line's `version` must be at least this
# before the first pause is sent: an older sampler has no handler and SIGUSR1 kills it.
SAMPLER_PAUSE_VERSION = 2
# An "on" repetition counts only when the sampler's `s` lines inside its measured window
# are at least this fraction of the window's seconds. Who needs it: the owner, reading
# the paired comparison, so that an "on" arm is one in which the sampler sampled. Where
# it comes from: the sampler writes one `s` line a second (`pod_sampler.EVERY_S`, 1 s),
# so a window of W s holds about W lines; 0.9 is this probe's own choice, not measured,
# for a few seconds of clock offset (the pod's clock against the box's is measured only
# at a copy) and a late line.
SAMPLER_ON_MIN_LINES_FRACTION = 0.9

# An M4 item's statuses (`ItemResult.status`, `m4_session.PENDING`) and their past
# tenses, as the driver writes them (upper case): a report value that is exactly one of
# these is an item verdict field, which the probe never writes (`withhold_verdicts`). A
# lower-case word ("failed", a pod's state) is the driver's own name and stays.
ITEM_STATUSES = frozenset({"PASS", "FAIL", "NOT RUN", "N/A", "PENDING", "PASSED", "FAILED"})
VERDICT_KEYS = frozenset({"verdict", "verdicts"})
WITHHELD = "withheld: an item verdict (the probe gives none)"


class ProbeRefused(AcceptanceError):
    """The probe does not start: no pod is created."""


# ---------------------------------------------------------------------------- the plan


@dataclass(frozen=True)
class ProbeStep:
    name: str
    planned_s: float
    creates: bool = False


@dataclass(frozen=True)
class ProbePlan:
    cap_micros: int = usd_micros(PROBE_CAP_USD)
    time_box_s: float = PROBE_TIME_BOX_S
    rep: int = PROBE_REP
    gateway_rep: bool = True
    sweep: bool = True
    sampler_ab: bool = True
    pod_logs: bool = True

    def steps(self) -> list[ProbeStep]:
        out = [ProbeStep("wake", WAKE_PLANNED_S, creates=True)]
        if self.gateway_rep or self.sampler_ab:
            out.append(ProbeStep("paths_preflight", PATHS_PREFLIGHT_S))
        if self.gateway_rep:
            out.append(ProbeStep("gateway_rep", REP_PLANNED_S + load.C10_REP_OVERHEAD_S))
        if self.sweep:
            out.append(ProbeStep("sweep", SWEEP_PLANNED_S))
        if self.pod_logs and self.sampler_ab:
            out.append(ProbeStep("pod_logs_after_b", POD_LOGS_PLANNED_S))
        if self.sampler_ab:
            each = REP_PLANNED_S + load.C10_REP_OVERHEAD_S + load.DIRECT_START_LEAD_S
            # Each repetition with its switch and check, plus the version read before
            # the first and the resume after the last (one SWITCH_PLANNED_S for both).
            reps_s = len(SAMPLER_ORDER) * (each + SWITCH_PLANNED_S)
            out.append(ProbeStep("sampler_ab", reps_s + SWITCH_PLANNED_S))
        if self.pod_logs:
            out.append(ProbeStep("pod_logs", POD_LOGS_PLANNED_S))
        return out

    @property
    def planned_s(self) -> float:
        return sum(s.planned_s for s in self.steps())

    def to_json(self) -> dict[str, Any]:
        return {
            "cap_usd": usd(self.cap_micros),
            "time_box_s": self.time_box_s,
            "rep": self.rep,
            "steps": [
                {"step": s.name, "planned_s": s.planned_s, "creates": s.creates}
                for s in self.steps()
            ],
            "planned_s": self.planned_s,
            "sampler_order": list(SAMPLER_ORDER),
            "sweep_sizes": list(SWEEP_SIZES),
            "sweep_load_s": SWEEP_LOAD_S,
            "sweep_kinds": list(SWEEP_KINDS),
            "sweep_logprob_classes": list(SWEEP_LOGPROB_CLASSES),
        }


def plan_of(args: argparse.Namespace) -> ProbePlan:
    return ProbePlan(
        cap_micros=usd_micros(args.cap_usd),
        time_box_s=float(args.time_box_min) * 60.0,
        rep=int(args.rep),
        gateway_rep=not args.skip_gateway_rep,
        sweep=not args.skip_sweep,
        sampler_ab=not args.skip_sampler_ab,
        pod_logs=not args.skip_pod_logs,
    )


# ---------------------------------------------------------------------------- money


def _price_micros() -> int:
    return usd_micros(PRICE_CEILING_USD_PER_H[PROBE_PHASE])


def _ceil(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def probe_estimate_micros(time_box_s: float, lease_ttl_s: float) -> int:
    """The probe's own worst case: the price ceiling for the time box and a lease."""
    return _ceil(Decimal(_price_micros()) * Decimal(str(time_box_s + lease_ttl_s)) / 3600)


def m4_estimate_micros(time_box_s: float, lease_ttl_s: float) -> int:
    """The probe priced as `m4_acceptance.plan_verdict` prices a session: the time box and
    a lease, but at least the reaper's tail (a manager lost before the container starts)."""
    seconds = max(time_box_s + lease_ttl_s, REAPER_TAIL_S)
    return _ceil(Decimal(_price_micros()) * Decimal(str(seconds)) / 3600)


def money_check(
    plan: ProbePlan,
    rows: Sequence[PodRow],
    start: Any,
    now: dt.datetime,
    lease_ttl_s: float,
) -> tuple[dict[str, Any], list[str]]:
    """The probe's money before any pod (module docstring, "Money"). Returns the record
    and the problems (any problem refuses the probe)."""
    problems: list[str] = []
    to_date = m4_to_date_micros(
        list(rows), started_at=start.started_at, smoke_micros=start.smoke_micros, now=now
    )
    left = start.smoke_runs_left
    open_cap = open_cap_micros(to_date, smoke_runs_left=left)
    probe_est = probe_estimate_micros(plan.time_box_s, lease_ttl_s)
    m4_est = m4_estimate_micros(plan.time_box_s, lease_ttl_s)
    if start.started_at is None:
        problems.append(
            "m4-start.json records no M4 start: M4 to date cannot be counted (the probe never"
            " writes m4-start.json)"
        )
    if plan.cap_micros <= 0 or plan.cap_micros > usd_micros(PROBE_CAP_USD):
        problems.append(
            f"the probe's cap ${usd(plan.cap_micros)} is not in (0, ${PROBE_CAP_USD}] (the"
            " owner's cap for the probe)"
        )
    if plan.cap_micros > open_cap:
        problems.append(f"the probe's cap ${usd(plan.cap_micros)} > M4's open cap ${usd(open_cap)}")
    if m4_est > open_cap:
        problems.append(
            f"the probe priced by M4's rule ${usd(m4_est)} > M4's open cap ${usd(open_cap)}"
        )
    if probe_est > plan.cap_micros:
        problems.append(
            f"the time box and a lease at the price ceiling, ${usd(probe_est)}, > the probe's"
            f" cap ${usd(plan.cap_micros)}: a shorter --time-box-min"
        )
    if plan.planned_s > plan.time_box_s:
        problems.append(
            f"the steps' planned {plan.planned_s:.0f} s > the time box {plan.time_box_s:.0f} s:"
            " skip a step or a longer --time-box-min"
        )
    record = {
        "price_ceiling_usd_per_h": str(PRICE_CEILING_USD_PER_H[PROBE_PHASE]),
        "lease_ttl_s": lease_ttl_s,
        "m4_cap_usd": str(M4_CAP_USD),
        "m4_to_date_usd": usd(to_date),
        "fp8_smoke_runs_left": left,
        "m4_open_cap_usd": usd(open_cap),
        "m4_rule_estimate_usd": usd(m4_est),
        "probe_cap_usd": usd(plan.cap_micros),
        "probe_estimate_usd": usd(probe_est),
        "planned_s": plan.planned_s,
        "time_box_s": plan.time_box_s,
        "problems": list(problems),
    }
    return record, problems


def probe_spent_micros(rows: Sequence[PodRow], since: dt.datetime, now: dt.datetime) -> int:
    """`serving_pods`' accrual since the probe started (the manager's price x seconds, not
    RunPod's bill)."""
    return sum(billed_micros(r, since=since, now=now) for r in rows)


def probe_need_micros(rows: Sequence[PodRow], step: ProbeStep, lease_ttl_s: float) -> int:
    """A step's need under the probe's own cap: every live pod for the step's planned
    seconds and a lease, and a pod it creates at the price ceiling for as long."""
    hours = Decimal(str(step.planned_s + lease_ttl_s)) / 3600
    total = sum((Decimal(r.cost_per_hr_micros or 0) * hours for r in rows if r.live), Decimal(0))
    if step.creates:
        total += Decimal(_price_micros()) * hours
    return _ceil(total)


def require_probe_budget(
    ctx: SessionCtx, plan: ProbePlan, step: ProbeStep, since: dt.datetime, log: list[Any]
) -> None:
    """Before each step, after M4's own rule (`ctx.require_budget`): the probe's spend so
    far plus the step's need within the probe's cap, else `SessionStop('budget')`."""
    rows = ctx.rows()
    spent = probe_spent_micros(rows, since, ctx.clock.now())
    need = probe_need_micros(rows, step, ctx.timing.lease_ttl_s)
    ok = spent + need <= plan.cap_micros
    log.append(
        {
            "step": step.name,
            "ok": ok,
            "spent_usd": usd(spent),
            "need_usd": usd(need),
            "probe_cap_usd": usd(plan.cap_micros),
        }
    )
    if not ok:
        raise SessionStop(
            "budget",
            f"probe {step.name}: spent ${usd(spent)} + need ${usd(need)} > the probe's cap"
            f" ${usd(plan.cap_micros)}",
        )


# ---------------------------------------------------------------------------- preflight


def probe_confirmation(ctx: SessionCtx, plan: ProbePlan, m4_est: int) -> dict[str, Any]:
    """The operator's MANUAL confirmation before the wake (`manual/probe-c0.json`), as a
    paid run's C0: the probe's cap and the serving account's three settings. Refused on a
    timeout or a wrong answer (no pod is created)."""
    need = ["probe_cap_usd", "auto_pay_off", "auto_reload_off", "no_top_up"]
    cap = usd(plan.cap_micros)
    prompt = (
        f"a DIAGNOSTIC PROBE, not an acceptance session: one {ctx.model} pod on this release;"
        " its numbers are never an item's evidence. Its own cap is"
        f" ${cap} (the owner's answer of 2026-12-10: cap $2.50, inside M4's $48); M4's"
        f" ${M4_CAP_USD} driver cap and the serving guard still apply. Confirm"
        f" {', '.join(need)}: probe_cap_usd is this probe's cap (answer {cap}); the RunPod"
        " serving account has auto-pay and auto-reload off and no top-up since its"
        f" ${SERVING_BALANCE_MAX_USD} funding of 2026-12-04 (P5). The driver then reads the"
        f" balance itself (it must settle, be at most ${SERVING_BALANCE_MAX_USD} and at least"
        f" ${usd(m4_est)})"
    )
    try:
        answer = ctx.manual("c0", prompt)
    except NotRun as e:
        raise ProbeRefused(f"probe refused: {e}") from None
    missing = [k for k in need if k not in answer]
    if missing:
        raise ProbeRefused(f"probe refused: the confirmation lacks {missing}")
    try:
        given = Decimal(str(answer["probe_cap_usd"]))
    except InvalidOperation:
        raise ProbeRefused("probe refused: probe_cap_usd must be a number") from None
    if not given.is_finite() or usd_micros(given) != plan.cap_micros:
        raise ProbeRefused(
            f"probe refused: probe_cap_usd is {answer['probe_cap_usd']!r}, not this probe's"
            f" cap {cap}"
        )
    flags = [k for k in need if k != "probe_cap_usd" and answer[k] is not True]
    if flags:
        raise ProbeRefused(f"probe refused: not confirmed: {flags}")
    return answer


def probe_preflight(ctx: SessionCtx, plan: ProbePlan, report: dict[str, Any]) -> None:
    """Every check a paid 8B run's C0 makes before its create (module docstring), then the
    money, the operator's confirmation and the settled balance. Raises `ProbeRefused`."""
    args = ctx.args
    now = ctx.clock.now()
    problems: list[str] = []
    record: dict[str, Any] = {}
    report["preflight"] = record
    release_doc = drv.read_json(Path(args.release_json or ctx.acceptance_dir / "release.json"))
    problems += drv.check_release(release_doc, args.release, PROBE_SET)
    ctx.report.release = (release_doc or {}).get("release") or args.release
    report["release"] = ctx.report.release
    flags = json.loads(ctx.poolmgr.module("m4_pod_ops", "preflight"))
    problems += drv.check_poolmgr_env(flags, PROBE_SET)
    rows = ctx.rows()
    if ctx.serving is not None:
        problems += drv.check_serving(
            ctx.serving,
            PROBE_SET,
            elastic_ip=args.elastic_ip,
            earlier_months_micros=drv.earlier_months_micros(rows, ctx.start, now),
        )
    else:
        problems.append("the serving file could not be read from the poolmgr container")
    try:
        problems += drv.check_gateway_metrics(drv.fetch_text(args.gateway_metrics))
    except Exception as e:
        problems.append(f"gateway metrics: {type(e).__name__}: {e}"[:300])
    problems += drv.check_lab_files(Path(args.lab_root))
    problems += drv.check_request_sets(Path(args.requests_dir), PROBE_SET, ctx.report.release)
    problems += load.check_load_inputs(Path(args.requests_dir), PROBE_SET, load.lab_roots(args))
    try:
        reps = [r.rep for r in load_set(Path(args.requests_dir), PROBE_SET).reps]
        if plan.rep not in reps:
            problems.append(f"the request set has no repetition {plan.rep} (it has {reps})")
    except (RequestSetError, OSError, ValueError, KeyError) as e:
        problems.append(f"request set {PROBE_SET}: {type(e).__name__}"[:300])
    try:
        lease = json.loads(ctx.poolmgr.module("m4_pod_ops", "lease-check", timeout=120))
        record["lease_writer"] = {"caller": lease.get("caller"), "steps": lease.get("steps")}
        problems += drv.check_lease_writer(lease)
    except Exception as e:
        problems.append(f"lease writer check: {type(e).__name__}: {e}"[:300])
    live = [r for r in rows if r.live]
    if live:
        problems.append(
            f"{len(live)} live serving_pods row(s): {[r.pod_id or r.pod_name for r in live]}"
        )
    pool = ctx.platform.pool(ctx.model)
    if pool.get("state") == "unavailable" and pool.get("reason") in drv.ADMIN_HOLDS:
        problems.append(f"{ctx.model} is held ({pool.get('reason')}): loom-poolmgr reset first")
    others = [
        n for _, n in ctx.platform.orgs_with_live_keys() if not n.startswith(drv.TENANT_PREFIX)
    ]
    if others:
        problems.append(f"{len(others)} other org(s) hold an unrevoked API key: revoke them first")
    try:
        pods = json.loads(ctx.poolmgr.module("m4_pod_ops", "list-pods"))
        if pods:
            problems.append(f"RunPod lists {len(pods)} pod(s): {[p.get('id') for p in pods]}")
        record["runpod_pods"] = len(pods)
    except Exception as e:
        problems.append(f"RunPod's pod list: {type(e).__name__}: {e}"[:300])
    # This release's rehearsal, as `run` requires it (read only).
    problems += drv.check_rehearsal(
        drv.read_json(ctx.acceptance_dir / "m4-rehearse.json"), ctx.report.release, args.domain
    )
    money, money_problems = money_check(plan, rows, ctx.start, now, ctx.timing.lease_ttl_s)
    report["money"] = money
    problems += money_problems
    if problems:
        record["problems"] = problems
        raise ProbeRefused(f"probe refused: {len(problems)} problem(s): {'; '.join(problems)}")
    m4_est = m4_estimate_micros(plan.time_box_s, ctx.timing.lease_ttl_s)
    probe_confirmation(ctx, plan, m4_est)
    record["confirmed"] = True
    # The settled balance, against M4's baseline (read only: the probe never records one).
    start = ctx.start
    if start.balance_baseline_usd is None or start.balance_baseline_at is None:
        raise ProbeRefused(
            "probe refused: m4-start.json holds no balance baseline (a paid session's C0"
            " records it; the probe never does)"
        )
    res = ItemResult("c0", "probe preflight")
    try:
        balance = m4_c18.c0_balance(
            ctx, res, (start.balance_baseline_usd, start.balance_baseline_at)
        )
    except Exception as e:
        record["balance_read"] = res.numbers.get("balance_read")
        raise ProbeRefused(
            f"probe refused: the serving balance: {type(e).__name__}: {e}"[:600]
        ) from None
    record["balance_read"] = res.numbers.get("balance_read")
    record["balance_usd"] = str(balance)
    priced = drv.PlanVerdict(
        PROBE_PHASE,
        plan.time_box_s,
        m4_est,
        usd_micros(money["m4_to_date_usd"]),
        usd_micros(money["m4_open_cap_usd"]),
        start.smoke_runs_left,
    )
    try:
        drv.check_balance(balance, priced, at_start=None)
    except AcceptanceError as e:
        raise ProbeRefused(str(e).replace("preflight refused", "probe refused")) from None


# ---------------------------------------------------------------------------- figures


def stage_seconds(stages: dict[str, float]) -> list[dict[str, Any]]:
    """Each bootstrap stage's offset from the create and its seconds since the stage
    before it (in the order the offsets give)."""
    out: list[dict[str, Any]] = []
    prev = 0.0
    for name, at in sorted(stages.items(), key=lambda kv: kv[1]):
        out.append({"stage": name, "at_s": round(at, 1), "since_previous_s": round(at - prev, 1)})
        prev = at
    return out


def engine_figures(page: dict[str, Any] | None) -> dict[str, Any]:
    """vLLM's own histograms over a repetition's measured window (the deltas between the
    pages read at its edges): per histogram n, the exact mean, and p50/p95/p99
    interpolated inside their buckets."""
    if not page or not page.get("start") or not page.get("end"):
        return {"not_measured": "no engine page at a window edge"}
    out: dict[str, Any] = {"quantiles": "interpolated inside histogram buckets; means exact"}
    for label, metric in ENGINE_METRICS.items():
        h = load.merged(
            list(
                load.hist_deltas(
                    load.parse_histograms(str(page["end"]), metric),
                    load.parse_histograms(str(page["start"]), metric),
                ).values()
            )
        )
        out[label] = h.summary_ms()
    return out


def _last_page(ctx: SessionCtx, path: str) -> dict[str, Any] | None:
    pages = ctx.shared.get(load.ENGINE_PAGES_KEY) or []
    for p in reversed(pages):
        if p.get("path") == path:
            page: dict[str, Any] = p
            return page
    return None


def rtt_figures(raw: Sequence[float] | None, hist: Any = None) -> dict[str, Any]:
    """The repetition's RTT: exact percentiles of raw TCP_INFO min_rtt samples (ms), else
    the gateway's histogram interpolated."""
    if raw:
        e = judge.exact(raw)
        return {"n": e["n"], "p50_ms": e["p50"], "p95_ms": e["p95"], "source": "raw, exact"}
    if hist is not None and getattr(hist, "count", 0) > 0:
        p50, p95 = hist.quantile(0.5), hist.quantile(0.95)
        return {
            "n": int(hist.count),
            "p50_ms": None if p50 is None else round(p50 * 1000, 3),
            "p95_ms": None if p95 is None else round(p95 * 1000, 3),
            "source": "the gateway's histogram, interpolated",
        }
    return {"n": 0, "p50_ms": None, "p95_ms": None, "source": "none"}


def rep_figures(
    doc: dict[str, Any], page: dict[str, Any] | None, rtt: dict[str, Any]
) -> dict[str, Any]:
    """A repetition's numbers: the client's TTFT and TPOT, vLLM's own, the RTT, and C10's
    code's two lists, kept apart: `measurement_problems`, its invalid-measurement reasons
    (a test client that fell behind, a missing sample), and `c10_product_reasons`, the
    reasons it would charge to the product (for example "gateway CPU-bound"). Both are
    recorded, never judged here."""
    problems = [*(doc.get("invalid") or []), *(doc.get("invalid_new") or [])]
    product = list(doc.get("product") or [])
    return {
        "rep": doc.get("rep"),
        "seed": doc.get("seed"),
        "path": doc.get("path"),
        "window": doc.get("window"),
        "requests_in_window": (doc.get("connections") or {}).get("requests_in_window"),
        "counts": doc.get("counts"),
        "error_rate": doc.get("error_rate"),
        "client": {
            "ttft_p95_ms": doc.get("ttft_p95_ms"),
            "ttft_mean_ms": doc.get("ttft_mean_ms"),
            "tpot_p95_ms": doc.get("tpot_p95_ms"),
            "output_tok_s": doc.get("output_tok_s"),
        },
        "engine": engine_figures(page),
        "rtt": rtt,
        "cached_prompt_fraction": doc.get("cached_prompt_fraction"),
        "send_lag_p99_ms": doc.get("send_lag_p99_ms"),
        "measurement_problems": [str(p) for p in problems],
        "c10_product_reasons": [str(p) for p in product],
    }


# The paired comparison's figures: (name, path into a repetition record).
PAIR_METRICS: dict[str, tuple[str, ...]] = {
    "engine_ttft_mean_ms": ("engine", "ttft", "mean_ms"),
    "engine_ttft_p95_ms": ("engine", "ttft", "p95_ms"),
    "engine_prefill_mean_ms": ("engine", "prefill", "mean_ms"),
    "engine_queue_mean_ms": ("engine", "queue", "mean_ms"),
    "engine_tpot_mean_ms": ("engine", "tpot", "mean_ms"),
    "client_ttft_p95_ms": ("client", "ttft_p95_ms"),
    "client_tpot_p95_ms": ("client", "tpot_p95_ms"),
    "rtt_p95_ms": ("rtt", "p95_ms"),
}


def pairs_of(order: Sequence[str]) -> list[tuple[int, int]]:
    """Consecutive pairs of the order; each must hold one "on" and one "off"."""
    out = []
    for i in range(0, len(order) - 1, 2):
        if sorted((order[i], order[i + 1])) != ["off", "on"]:
            raise ValueError(f"pair {i},{i + 1} of {list(order)} is not one on and one off")
        out.append((i, i + 1))
    return out


def _at(rec: dict[str, Any], path: tuple[str, ...]) -> float | None:
    v: Any = rec
    for k in path:
        v = v.get(k) if isinstance(v, dict) else None
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def paired_differences(reps: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """On minus off per pair (`pairs_of(SAMPLER_ORDER)`), for each of `PAIR_METRICS`, over
    the pairs whose two repetitions both count (`counted`): the differences, their mean
    and its standard error (the differences' sample standard deviation over sqrt(k); None
    with fewer than 2 pairs), and each arm's mean over those pairs."""
    pairs: list[dict[str, Any]] = []
    used: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for a, b in pairs_of(SAMPLER_ORDER):
        if b >= len(reps):
            break
        on, off = (reps[a], reps[b]) if reps[a].get("arm") == "on" else (reps[b], reps[a])
        counted = bool(on.get("counted")) and bool(off.get("counted"))
        pairs.append({"indices": [a, b], "counted": counted})
        if counted:
            used.append((on, off))
    metrics: dict[str, Any] = {}
    for name, path in PAIR_METRICS.items():
        diffs: list[float] = []
        ons: list[float] = []
        offs: list[float] = []
        for on, off in used:
            x, y = _at(on, path), _at(off, path)
            if x is None or y is None:
                continue
            diffs.append(x - y)
            ons.append(x)
            offs.append(y)
        k = len(diffs)
        metrics[name] = {
            "k": k,
            "diffs_ms": [round(d, 3) for d in diffs],
            "mean_ms": round(statistics.fmean(diffs), 3) if k else None,
            "se_ms": round(statistics.stdev(diffs) / math.sqrt(k), 3) if k >= 2 else None,
            "on_mean_ms": round(statistics.fmean(ons), 3) if k else None,
            "off_mean_ms": round(statistics.fmean(offs), 3) if k else None,
        }
    return {
        "difference": "on minus off, per pair",
        "se": "sample standard deviation of the pair differences / sqrt(k)",
        "pairs": pairs,
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------- the sampler switch

# Runs on the pod as root (`bash -s`, `m4_items_pod.pod_sh`): pause (SIGUSR1) or resume
# (SIGUSR2) the pod sampler, or only read its state or its version, and print one
# `loom-sampler <json>` line. The pid comes from serve_engine's root-owned `sampler.pid`,
# and is signalled only when its command line is the sampler's (`--engine-pid` and its
# `--out` directory): SIGUSR1 kills a process with no handler for it. Everything is read
# from the sampler's own lines (regular files only, never through a link) and /proc:
# - "version": the `version` of the sampler's last `start` line (the probe sends no
#   signal to a sampler older than `SAMPLER_PAUSE_VERSION`);
# - "off" once its last `pause` line says paused and no nvidia-smi (or the stdbuf it runs
#   under) is a live child of the sampler pid (the sampler terminates its nvidia-smi on
#   SIGUSR1; a zombie is not live);
# - "on" once an `s` line came after the signal (a check: within the last 3 s) with no
#   pause in force;
# - a check given a window (two epochs, `W0 W1`, the box's clock) also counts the `s`
#   lines whose time falls inside it (`s_lines_in_window`; the times are the pod's clock).
SAMPLER_SWITCH_PY = r"""import json, os, re, signal, stat, sys, time

want, mode, wait_s, LOG = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4]
W = sys.argv[5:7] if len(sys.argv) >= 7 and "-" not in sys.argv[5:7] else None
OUT = LOG + "/podstats/podstats.jsonl"
TAIL = 262144
READ_CAP = 128 * 1024 * 1024
S_LINE = re.compile(rb'^\{"kind":"s","t":(-?[0-9]+(?:\.[0-9]+)?)[,}]')
SMI = ("nvidia-smi", "stdbuf")


def say(**kw):
    print("loom-sampler " + json.dumps(kw, separators=(",", ":")))
    sys.exit(0)


def opened(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return fd


def tail(path):
    fd = opened(path)
    if fd is None:
        return []
    try:
        st = os.fstat(fd)
        os.lseek(fd, max(0, st.st_size - TAIL), 0)
        data = os.read(fd, TAIL)
    finally:
        os.close(fd)
    out = []
    for line in data.decode("ascii", "replace").splitlines():
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def whole(path):
    fd = opened(path)
    if fd is None:
        return []
    with os.fdopen(fd, "rb") as f:
        return f.read(READ_CAP).splitlines()


def state():
    paused, last_s = None, None
    for r in tail(OUT + ".1") + tail(OUT):
        k = r.get("kind")
        if k == "pause":
            paused, last_s = bool(r.get("paused")), None
        elif k == "start":
            paused, last_s = None, None
        elif k == "s" and isinstance(r.get("t"), (int, float)):
            last_s = float(r["t"])
    return paused, last_s


def version():
    found = None
    for line in whole(OUT + ".1") + whole(OUT):
        if line.startswith(b'{"kind":"start"'):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                found = obj.get("version")
    return found


def s_lines(w0, w1):
    n = 0
    for line in whole(OUT + ".1") + whole(OUT):
        m = S_LINE.match(line)
        if m and w0 <= float(m.group(1)) <= w1:
            n += 1
    return n


def smi_children(pid):
    kids = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/" + name + "/stat", "rb") as f:
                raw = f.read().decode("ascii", "replace")
        except OSError:
            continue
        comm = raw[raw.find("(") + 1 : raw.rfind(")")]
        rest = raw[raw.rfind(")") + 2 :].split()
        if len(rest) >= 2 and rest[1] == str(pid) and rest[0] != "Z" and comm in SMI:
            kids.append([int(name), comm, rest[0]])
    return kids


try:
    with open(LOG + "/sampler.pid") as f:
        pid = int(f.read().strip())
except (OSError, ValueError):
    say(confirmed=False, why="no sampler pid file")
try:
    with open("/proc/%d/cmdline" % pid, "rb") as f:
        argv = f.read().split(b"\0")
except OSError:
    say(confirmed=False, why="the sampler is not running", pid=pid)
if b"--engine-pid" not in argv or (LOG + "/podstats").encode() not in argv:
    say(confirmed=False, why="the pid file does not name the sampler", pid=pid)
if mode == "version":
    v = version()
    if v is None:
        say(confirmed=False, why="no start line with a version", pid=pid, version=None)
    say(confirmed=True, pid=pid, version=v)
extra = {}
if mode == "check" and W is not None:
    w0, w1 = float(W[0]), float(W[1])
    extra = {"s_lines_in_window": s_lines(w0, w1), "window_s": round(w1 - w0, 3)}
t_sig = time.time()
if mode == "set":
    os.kill(pid, signal.SIGUSR1 if want == "off" else signal.SIGUSR2)
since = t_sig if mode == "set" else t_sig - 3.0
deadline = t_sig + wait_s
while True:
    paused, last_s = state()
    kids = smi_children(pid) if want == "off" and paused is True else None
    if want == "off" and paused is True and not kids:
        say(confirmed=True, state="off", pid=pid, smi_children=0,
            after_s=round(time.time() - t_sig, 3), **extra)
    if want == "on" and paused is not True and last_s is not None and last_s > since:
        say(confirmed=True, state="on", pid=pid, after_s=round(time.time() - t_sig, 3), **extra)
    if time.time() >= deadline:
        if kids:
            say(confirmed=False, why="an nvidia-smi child of the sampler still runs", pid=pid,
                paused=paused, smi_children=len(kids), children=kids[:8], **extra)
        say(confirmed=False, why="the state did not show", pid=pid, paused=paused,
            last_s_age=None if last_s is None else round(time.time() - last_s, 3), **extra)
    time.sleep(0.25)
"""
# The pod's log directory (bootstrap's LOG_DIR), where serve_engine writes `sampler.pid`
# and the sampler its `podstats/` lines.
POD_LOG_DIR = "/var/log/loom"
SAMPLER_SWITCH = (
    "set -u\n"
    "py=$(command -v python3 || true)\n"
    'if [ -z "$py" ]; then\n'
    '  echo \'loom-sampler {"confirmed":false,"why":"no python3 on the pod"}\'\n'
    "  exit 0\n"
    "fi\n"
    '"$py" -I - @WANT@ @MODE@ @WAIT@ '
    + POD_LOG_DIR
    + " @W0@ @W1@ <<'LOOM_SAMPLER_PY'\n"
    + SAMPLER_SWITCH_PY
    + "LOOM_SAMPLER_PY\n"
)


def sampler_script(
    want: str,
    mode: str,
    wait_s: float = SWITCH_WAIT_S,
    window: tuple[float, float] | None = None,
) -> str:
    """`SAMPLER_SWITCH` for `want` ("on" or "off") and `mode` ("set": signal, then read
    back; "check": read only; "version": the start line's version only). A check given
    `window` (box epochs) also counts the sampler's `s` lines inside it."""
    if want not in ("on", "off") or mode not in ("set", "check", "version"):
        raise ValueError(f"sampler_script: {want!r} {mode!r}")
    w0, w1 = ("-", "-") if window is None else (f"{window[0]:.3f}", f"{window[1]:.3f}")
    return (
        SAMPLER_SWITCH.replace("@WANT@", want)
        .replace("@MODE@", mode)
        .replace("@WAIT@", f"{float(wait_s):g}")
        .replace("@W0@", w0)
        .replace("@W1@", w1)
    )


def parse_switch(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        head, _, rest = line.strip().partition(" ")
        if head == "loom-sampler":
            try:
                doc = json.loads(rest)
            except ValueError:
                break
            if isinstance(doc, dict):
                return doc
    return {"confirmed": False, "why": "no loom-sampler line"}


def sampler_switch(
    ctx: SessionCtx,
    row: PodRow,
    want: str,
    mode: str,
    *,
    window: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """The pod sampler set to (or read as) `want` over the manager's SSH (a check with
    `window` also counts its `s` lines inside it). Never raises but for a stop: a failed
    call is `{"confirmed": false, "why": ...}`."""
    script = sampler_script(want, mode, window=window)
    try:
        out = pod.pod_sh(ctx, row, script, timeout_s=SWITCH_SSH_TIMEOUT_S)
    except SessionStop:
        raise
    except Exception as e:
        return {"confirmed": False, "why": f"{type(e).__name__}: {e}"[:300]}
    doc = parse_switch(out)
    doc["want"] = want
    doc["mode"] = mode
    return doc


def sampler_version(ctx: SessionCtx, row: PodRow) -> dict[str, Any]:
    """The pod sampler's start-line version, read before the first pause (no signal).
    `pausable` only when it is an integer of at least `SAMPLER_PAUSE_VERSION`, else
    `why`. Never raises but for a stop."""
    try:
        out = pod.pod_sh(ctx, row, sampler_script("on", "version"), timeout_s=SWITCH_SSH_TIMEOUT_S)
    except SessionStop:
        raise
    except Exception as e:
        return {"pausable": False, "why": f"{type(e).__name__}: {e}"[:300]}
    doc = parse_switch(out)
    v = doc.get("version")
    if not doc.get("confirmed"):
        doc["pausable"] = False
        doc.setdefault("why", "its start line could not be read")
    elif not isinstance(v, int) or isinstance(v, bool):
        doc["pausable"] = False
        doc["why"] = f"its start line's version {v!r} is not a number"
    elif v < SAMPLER_PAUSE_VERSION:
        doc["pausable"] = False
        doc["why"] = (
            f"its version {v} is older than {SAMPLER_PAUSE_VERSION}, the first with the pause"
            " handler"
        )
    else:
        doc["pausable"] = True
    doc["needs_version"] = SAMPLER_PAUSE_VERSION
    return doc


def window_epochs(doc: dict[str, Any]) -> tuple[float, float] | None:
    """A repetition's measured window (`window`, two ISO times) as epochs, or None."""
    w = doc.get("window")
    if not isinstance(w, list | tuple) or len(w) != 2:
        return None
    try:
        a, b = (dt.datetime.fromisoformat(str(x)).timestamp() for x in w)
    except ValueError:
        return None
    return (a, b) if b > a else None


# ---------------------------------------------------------------------------- the sweep


def sweep_body(kind: str, g: int, model: str, text: str) -> dict[str, Any]:
    """One sweep request (chat): `SWEEP_FIELDS[kind]`, `SWEEP_MAX_TOKENS` tokens with
    `ignore_eos` (the guided kinds: `SWEEP_GUIDED_MAX_TOKENS`, no `ignore_eos`). `g` is
    the row's place in the sweep's mix: "seeded" takes seed `SWEEP_SEED_BASE + g`, and
    the n-th "logprobs" row (n = g // len(SWEEP_KINDS)) the n-th class of
    `SWEEP_LOGPROB_CLASSES`, in turn."""
    if kind not in SWEEP_FIELDS:
        raise ValueError(f"sweep kind {kind!r}")
    guided = kind in SWEEP_GUIDED
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": SWEEP_GUIDED_MAX_TOKENS if guided else SWEEP_MAX_TOKENS,
    }
    if not guided:
        body["ignore_eos"] = True
    body.update(json.loads(json.dumps(SWEEP_FIELDS[kind])))
    if kind == "seeded":
        body["seed"] = SWEEP_SEED_BASE + g
    elif kind == "logprobs":
        n = g // len(SWEEP_KINDS)
        body["top_logprobs"] = SWEEP_LOGPROB_CLASSES[n % len(SWEEP_LOGPROB_CLASSES)]
    return body


def sweep_rows(b: int, start: int) -> list[tuple[str, int]]:
    """A batch of `b` rows as (kind, g): row 0 greedy, so every sampled row shares its
    batch with a greedy one (the freeze's trigger, DIAGNOSIS.md); rows 1.. the mix's kinds
    in turn from the sweep's running place `start` (g = start, start + 1, ...). The
    caller's next `start` is `start + b - 1`."""
    rows = [("greedy", -1)]
    for g in range(start, start + b - 1):
        rows.append((SWEEP_KINDS[g % len(SWEEP_KINDS)], g))
    return rows


async def sweep_batch(
    url: str,
    key: str,
    model: str,
    b: int,
    text: str,
    *,
    start: int = 0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """`b` requests at once (`sweep_rows(b, start)`) through the gateway: their statuses,
    the latency of the answered ones (exact), the tokens, the batch's wall time."""
    rows = sweep_rows(b, start)
    kinds = [k for k, _ in rows]
    logprob_classes = sorted(
        {sweep_body(k, g, model, "")["top_logprobs"] for k, g in rows if k == "logprobs"}
    )
    async with httpx.AsyncClient(
        base_url=url,
        headers={"Authorization": f"Bearer {key}"},
        timeout=SWEEP_TIMEOUT_S,
        limits=httpx.Limits(max_connections=b, max_keepalive_connections=b),
        transport=transport,
        trust_env=False,
    ) as client:

        async def one(kind: str, g: int) -> tuple[str, str, float, int | None]:
            t = time.perf_counter()
            tokens: int | None = None
            try:
                r = await client.post("/chat/completions", json=sweep_body(kind, g, model, text))
                status = str(r.status_code)
                if r.status_code == 200:
                    with contextlib.suppress(ValueError, AttributeError, TypeError):
                        n = (r.json().get("usage") or {}).get("completion_tokens")
                        tokens = n if isinstance(n, int) and not isinstance(n, bool) else None
            except httpx.HTTPError as e:
                status = type(e).__name__
            return kind, status, (time.perf_counter() - t) * 1000, tokens

        t0 = time.perf_counter()
        got = await asyncio.gather(*(one(k, g) for k, g in rows))
        wall = (time.perf_counter() - t0) * 1000
    ok = [ms for _, s, ms, _ in got if s == "200"]
    return {
        "b": b,
        "start": start,
        "kinds": dict(Counter(kinds)),
        "logprob_classes": logprob_classes,
        "status": dict(Counter(s for _, s, _, _ in got)),
        "status_by_kind": {
            k: dict(Counter(s for kk, s, _, _ in got if kk == k)) for k in sorted(set(kinds))
        },
        "latency_ms": judge.exact(ok),
        "completion_tokens": sum(t for *_, t in got if t is not None),
        "wall_ms": round(wall, 3),
    }


# ---------------------------------------------------------------------------- the steps

StepFn = Callable[[SessionCtx, ProbePlan, dict[str, Any], dict[str, Any]], None]


def _rep_plan(ctx: SessionCtx, plan: ProbePlan) -> load.RepPlan:
    got = ctx.shared.get("probe_rep_plan")
    if isinstance(got, load.RepPlan):
        return got
    try:
        rset = load_set(Path(ctx.args.requests_dir), PROBE_SET)
    except RequestSetError as e:
        raise AcceptanceError(f"request set {PROBE_SET} (P13): {e}") from None
    for rp in load.plan_reps(rset, rehearsal=False):
        if rp.rep == plan.rep:
            ctx.shared["probe_rep_plan"] = rp
            return rp
    raise AcceptanceError(f"the request set has no repetition {plan.rep}")


def _gpus(ctx: SessionCtx) -> int:
    with contextlib.suppress(Exception):
        n = ctx.ready_pod().gpu_count
        if n:
            return int(n)
    return load.LAB[PROBE_SET].gpus


def step_wake(ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: Any) -> None:
    """C7's wake (`m4_acceptance.wake_and_wait`, every stop rule of `wait_ready`), then the
    pod's cold start: its row's stages and the seconds of each."""
    res = ItemResult("c7", "probe wake")
    drv.wake_and_wait(ctx, res)
    out["ready_after_s"] = res.numbers.get("ready_after_s")
    out["wake"] = ctx.shared.get("wake")
    row = ctx.ready_pod()
    out["cold_start"] = pod.cold_start_numbers(row)
    out["stage_seconds"] = stage_seconds(row.stages)
    with contextlib.suppress(AttributeError, KeyError, TypeError):
        out["cold_start_estimate_s"] = int(ctx.serving.models[ctx.model].cold_start_estimate_s)
    ctx.shared["probe_ready_at"] = row.ready_at


def step_paths_preflight(
    ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: Any
) -> None:
    """Both paths' C10 preflight (3 streams each), once, as C10 runs it."""
    assert ctx.tenant is not None
    out.update(load.c10_preflight(ctx, _rep_plan(ctx, plan), ctx.tenant.key))


def step_gateway_rep(ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: Any) -> None:
    """(a) One C10-shaped gateway repetition, the trickle running."""
    assert ctx.tenant is not None
    rp = _rep_plan(ctx, plan)
    rep = ctx.ready_replica()
    _, doc, rtt = load.gateway_rep(ctx, rp, ctx.tenant.key, rep, _gpus(ctx))
    raw = (ctx.shared.get("c10_gateway_rtt_raw") or [None])[-1]
    out.update(
        rep_figures(
            doc, _last_page(ctx, "gateway"), rtt_figures(raw, load.merged(list(rtt.values())))
        )
    )


def step_sweep(ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: Any) -> None:
    """(b) The customer-mix sweep through the gateway: the batch sizes of `SWEEP_SIZES` one
    after another, once in full, then on in turn until `SWEEP_LOAD_S` has gone by since
    the first batch (a batch begun before then runs to its end)."""
    assert ctx.tenant is not None
    text = f"{ctx.canary()} {SWEEP_PROMPT}"
    batches: list[dict[str, Any]] = []
    out["batches"] = batches
    t0 = ctx.clock.monotonic()
    i = g = 0
    while i < len(SWEEP_SIZES) or ctx.clock.monotonic() - t0 < SWEEP_LOAD_S:
        b = SWEEP_SIZES[i % len(SWEEP_SIZES)]
        ctx.checkpoint()
        batches.append(
            asyncio.run(
                sweep_batch(load.load_url(ctx), ctx.tenant.key, ctx.model, b, text, start=g)
            )
        )
        i += 1
        g += b - 1
    out["load_s"] = round(ctx.clock.monotonic() - t0, 1)
    out["full_passes"] = i // len(SWEEP_SIZES)
    out["requests"] = sum(x["b"] for x in batches)
    total: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    by_kind: dict[str, Counter[str]] = {}
    classes: set[int] = set()
    for x in batches:
        total.update(x["status"])
        kinds.update(x["kinds"])
        for k, st in x["status_by_kind"].items():
            by_kind.setdefault(k, Counter()).update(st)
        classes.update(x["logprob_classes"])
    out["status"] = dict(total)
    out["kinds"] = dict(kinds)
    out["status_by_kind"] = {k: dict(v) for k, v in sorted(by_kind.items())}
    out["logprob_classes"] = sorted(classes)
    out["kinds_not_sent"] = [k for k in SWEEP_KINDS if k not in kinds]


def sampler_window_reasons(arm: str, held: dict[str, Any]) -> list[str]:
    """Why the sampler's state over a repetition's window is not confirmed by its own
    `s` lines inside it (`held`'s count): an "on" window with fewer than
    `SAMPLER_ON_MIN_LINES_FRACTION` of its seconds, an "off" one with any, or no count."""
    lines = held.get("s_lines_in_window")
    window_s = held.get("window_s")
    if (
        not isinstance(lines, int)
        or isinstance(lines, bool)
        or not isinstance(window_s, int | float)
        or window_s <= 0
    ):
        return ["sampler state not confirmed: its lines in the window were not counted"]
    if arm == "on" and lines < SAMPLER_ON_MIN_LINES_FRACTION * float(window_s):
        return [
            f"sampler state not confirmed: {lines} sample lines in the {float(window_s):.0f} s"
            f" window (fewer than {SAMPLER_ON_MIN_LINES_FRACTION:g} a second)"
        ]
    if arm == "off" and lines > 0:
        return [f"sampler state not confirmed: {lines} sample lines in the off window"]
    return []


def ab_rep_record(
    i: int,
    arm: str,
    switch: dict[str, Any],
    held: dict[str, Any],
    summary: Any,
    doc: dict[str, Any],
    raw: dict[str, list[float]],
    page: dict[str, Any] | None,
) -> dict[str, Any]:
    """One sampler-comparison repetition: its arm, the switch before it and the check
    after it (with the sampler's `s` lines counted inside its window), its figures, and
    whether it counts in the pairs (and why not)."""
    fig = rep_figures(doc, page, rtt_figures(raw.get("per_request")))
    why: list[str] = []
    if summary is None:
        why.append("the repetition has no summary")
    if fig["measurement_problems"]:
        why.append("measurement problems")
    if fig["c10_product_reasons"]:
        why.append("C10's product reasons")
    if not switch.get("confirmed"):
        why.append(f"the sampler was not confirmed {arm} before it")
    if not held.get("confirmed"):
        why.append(f"the sampler was not confirmed {arm} after it")
    why += sampler_window_reasons(arm, held)
    return {
        "index": i,
        "arm": arm,
        "switch": switch,
        "held": held,
        "sampler_lines_in_window": held.get("s_lines_in_window"),
        **fig,
        "counted": not why,
        "not_counted_because": why,
    }


def step_sampler_ab(ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: Any) -> None:
    """(c) The paired sampler comparison on the direct path (`SAMPLER_ORDER`), then the
    sampler resumed (the pod-log copy and the guard's lines need it). Skipped, with no
    signal sent, when the sampler's start line does not show a pausable version."""
    rp = _rep_plan(ctx, plan)
    row = ctx.ready_pod()
    gpus = _gpus(ctx)
    version = sampler_version(ctx, row)
    out["sampler_version"] = version
    if not version.get("pausable"):
        out["skipped"] = (
            f"(c) not run: the pod sampler is not known to be pausable ({version.get('why')});"
            f" a sampler older than version {SAMPLER_PAUSE_VERSION} has no SIGUSR1 handler"
            " and would die on the pause, so no signal was sent"
        )
        say(f"   {out['skipped']}")
        return
    reps: list[dict[str, Any]] = []
    out.update(order=list(SAMPLER_ORDER), reps=reps)
    stopped = False
    try:
        for i, arm in enumerate(SAMPLER_ORDER):
            ctx.checkpoint()
            switch = sampler_switch(ctx, row, arm, "set")
            summary, doc, raw = load.direct_rep(ctx, rp, ctx.ready_replica(), gpus)
            held = sampler_switch(ctx, row, arm, "check", window=window_epochs(doc))
            reps.append(
                ab_rep_record(i, arm, switch, held, summary, doc, raw, _last_page(ctx, "direct"))
            )
    except SessionStop:
        stopped = True
        raise
    finally:
        out["paired"] = paired_differences(reps)
        if not stopped:
            out["resumed"] = sampler_switch(ctx, row, "on", "set")


def new_evidence() -> dict[str, Any]:
    """The report's `pod_evidence`: the pod-log copies made (or failed), in order, and
    which copy each kind of file the report's `cause_a`, `records`, `plugin`, `warmup`
    and `host` were read from."""
    return {
        "copies": [],
        "read_after_copy": None,
        "read_from": None,
        "note": (
            "cause_a, records, plugin, warmup and host come from the reading after the copy"
            " named in read_after_copy, each kind of file from the latest copy that holds it"
            " (read_from); a later copy that failed leaves them as they were"
        ),
    }


def _pod_clock(ctx: SessionCtx, row: PodRow, out: dict[str, Any]) -> float | None:
    """The pod's clock against the box's (`m4_pod_checks pod-clock`): its offset, or None."""
    try:
        clock = pod.probe(ctx, "pod-clock", pod.target(row), timeout=120)
        out["pod_clock"] = clock
        if clock.get("measured"):
            return (float(clock["theta_lo"]) + float(clock["theta_hi"])) / 2
    except SessionStop:
        raise
    except Exception as e:
        out["pod_clock"] = {"measured": False, "error": f"{type(e).__name__}: {e}"[:300]}
    return None


def copy_and_read(ctx: SessionCtx, label: str, out: dict[str, Any], report: dict[str, Any]) -> None:
    """The pod's clock against the box's, the pod-log copy `label`, and the reader in the
    poolmgr container (`m4_probe_read`) over every copy made so far; its findings go to
    the report's `cause_a`, `records`, `plugin`, `warmup` and `host`, and the copy and
    the sources to `pod_evidence`. A copy that failed is recorded (`not_copied`) and
    leaves the report's earlier reading as it was."""
    evidence = report.get("pod_evidence")
    if not isinstance(evidence, dict):
        evidence = report["pod_evidence"] = new_evidence()
    row = ctx.ready_pod()
    theta = _pod_clock(ctx, row, out)
    snap = pod.snapshot_pod_logs(ctx, row, label)
    out["copy"] = snap
    entry: dict[str, Any] = {
        "label": label,
        "at": snap.get("at"),
        "fetched": bool(snap.get("fetched")),
    }
    evidence["copies"].append(entry)
    if not snap.get("fetched"):
        entry["error"] = str(snap.get("error") or "no file came back")[:300]
        out["not_copied"] = f"the pod-log copy {label!r} was not made: {entry['error']}"
        say(f"   {out['not_copied']}")
        return
    copies = ctx.shared.setdefault("probe_copies", [])
    copies.append({"label": label, "files": [f.get("name") for f in snap.get("files") or []]})
    ready_at = ctx.shared.get("probe_ready_at") or row.ready_at
    if ready_at is None:
        raise AcceptanceError("the pod has no ready_at: the counts after ready cannot be read")
    data = {
        "copies": [dict(c) for c in copies],
        "ready_at": ready_at.timestamp(),
        "theta_s": theta,
        "windows": list(ctx.shared.get("probe_windows") or []),
        "until": ctx.clock.now().timestamp(),
    }
    lines = [
        ln
        for ln in ctx.poolmgr.module("m4_probe_read", "read", data=data, timeout=READ_TIMEOUT_S)
        .strip()
        .splitlines()
        if ln.strip()
    ]
    if not lines:
        raise AcceptanceError("m4_probe_read: no output")
    got = json.loads(lines[-1])
    out["read"] = {
        k: got.get(k)
        for k in ("files", "copies", "sources", "problems", "clock_shift_s", "clock_shift_measured")
    }
    for key in ("cause_a", "records", "plugin", "warmup", "host"):
        report[key] = got.get(key)
    evidence["read_after_copy"] = label
    evidence["read_from"] = got.get("sources")


def step_pod_logs_after_b(
    ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: dict[str, Any]
) -> None:
    """The pod-log copy right after (b) and its reading (`copy_and_read`, label
    `POD_LOGS_AFTER_B_LABEL`), so the evidence of (a) and (b) is on the box and in the
    report before (c). Any failure but a stop is recorded plainly and the probe goes on."""
    try:
        copy_and_read(ctx, POD_LOGS_AFTER_B_LABEL, out, report)
    except SessionStop:
        raise
    except Exception as e:
        out["error"] = redact(f"{type(e).__name__}: {e}")[:1000]
        out["not_read"] = (
            f"the copy {POD_LOGS_AFTER_B_LABEL!r} or its reading did not complete; the"
            " evidence of (a) and (b) rests on the last copy (d), if it runs"
        )
        say(f"   {out['not_read']}: {out['error']}")


def step_pod_logs(
    ctx: SessionCtx, plan: ProbePlan, out: dict[str, Any], report: dict[str, Any]
) -> None:
    """(d) The last pod-log copy and its reading (`copy_and_read`, label `POD_LOGS_LABEL`)
    over every copy made: each kind of file from the latest copy that holds it."""
    copy_and_read(ctx, POD_LOGS_LABEL, out, report)


STEPS: dict[str, StepFn] = {
    "wake": step_wake,
    "paths_preflight": step_paths_preflight,
    "gateway_rep": step_gateway_rep,
    "sweep": step_sweep,
    "pod_logs_after_b": step_pod_logs_after_b,
    "sampler_ab": step_sampler_ab,
    "pod_logs": step_pod_logs,
}


# ---------------------------------------------------------------------------- the run


@dataclass
class ProbeTable:
    """Where each part's code lives; tests pass fakes."""

    preflight: Callable[[SessionCtx, ProbePlan, dict[str, Any]], None] = probe_preflight
    setup: Callable[[SessionCtx], None] = drv.box_setup
    finish: Callable[[SessionCtx], None] = drv.box_finish
    steps: dict[str, StepFn] = field(default_factory=lambda: dict(STEPS))


def new_report(ctx: SessionCtx, plan: ProbePlan) -> dict[str, Any]:
    """The report's fields, `diagnostic_only` first."""
    return {
        "diagnostic_only": DIAGNOSTIC_ONLY,
        "driver": DRIVER,
        "command": "probe",
        "format": REPORT_FORMAT,
        "model": ctx.model,
        "release": None,
        "started_at": None,
        "ended_at": None,
        "plan": plan.to_json(),
        "money": None,
        "preflight": None,
        "manual": [],
        "budget": [],
        "probe_budget": [],
        "windows": [],
        "steps": {},
        "pod_evidence": new_evidence(),
        "cause_a": None,
        "records": None,
        "plugin": None,
        "warmup": None,
        "host": None,
        "records_file": None,
        "spend": None,
        "stop": None,
        "stopping": None,
        "session": {},
        "verdict_fields_withheld": [],
    }


def withhold_verdicts(doc: Any) -> tuple[Any, list[str]]:
    """`doc` (JSON-shaped) with every item verdict field replaced by `WITHHELD`, and the
    paths of those it replaced: a value that is exactly an item status (`ITEM_STATUSES`),
    a `verdict` field (`VERDICT_KEYS`), an item record's `status` (a mapping with `item`
    and `status`), and a key that is an item status. Nothing else is changed: keys,
    identifiers, stop reasons, state names and the words inside a longer text stay as
    they are."""
    found: list[str] = []

    def is_status(x: Any) -> bool:
        return isinstance(x, str) and x.strip() in ITEM_STATUSES

    def walk(x: Any, path: str) -> Any:
        if isinstance(x, dict):
            item_record = "item" in x and "status" in x
            out: dict[str, Any] = {}
            for k, v in x.items():
                key, here = str(k), f"{path}.{k}"
                if is_status(key):
                    found.append(here)
                    out[f"withheld_key_{len(found)}"] = WITHHELD
                elif key.lower() in VERDICT_KEYS or (item_record and key == "status"):
                    if v != WITHHELD:  # already withheld: nothing to take out
                        found.append(here)
                    out[key] = WITHHELD
                else:
                    out[key] = walk(v, here)
            return out
        if isinstance(x, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(x)]
        if is_status(x):
            found.append(path)
            return WITHHELD
        return x

    return walk(doc, "$"), found


def write_report(report: dict[str, Any], path: Path) -> None:
    """The report as it stands (after every step), with no item verdict field
    (`withhold_verdicts`)."""
    doc, found = withhold_verdicts(json.loads(json.dumps(report, default=str)))
    doc["verdict_fields_withheld"] = found
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n")
        tmp.replace(path)
    except OSError as e:
        say(f"report not written to {path}: {e}")


def _sync(ctx: SessionCtx, report: dict[str, Any]) -> None:
    report["manual"] = list(ctx.report.manual)
    report["budget"] = list(ctx.report.budget)
    report["session"] = dict(ctx.report.session)


def run_step(
    ctx: SessionCtx, plan: ProbePlan, step: ProbeStep, fn: StepFn, report: dict[str, Any]
) -> None:
    """One step: timed, its window recorded (for the counts per step), an error recorded
    and the probe going on; a stop goes through."""
    out: dict[str, Any] = report["steps"].setdefault(step.name, {})
    say(f"\n== probe {step.name}")
    start = ctx.clock.now()
    t0 = ctx.clock.monotonic()
    try:
        fn(ctx, plan, out, report)
    except SessionStop as e:
        out["stopped"] = redact(str(e))[:500]
        raise
    except Exception as e:
        out["error"] = redact(f"{type(e).__name__}: {e}")[:1000]
        say(f"   error: {out['error']}")
    finally:
        end = ctx.clock.now()
        out["seconds"] = round(ctx.clock.monotonic() - t0, 1)
        report["windows"].append(
            {"step": step.name, "from": start.isoformat(), "to": end.isoformat()}
        )
        ctx.shared.setdefault("probe_windows", []).append(
            [step.name, start.timestamp(), end.timestamp()]
        )
    if step.name == "wake" and ctx.ready_replica() is None:
        raise SessionStop("error", f"the wake ended and {ctx.model} is not ready")


def probe_records(ctx: SessionCtx) -> dict[str, Any] | None:
    """The repetitions' per-request rows (`write_records`), when a repetition ran."""
    if not ctx.shared.get("c10_requests"):
        return None
    timeline = load.timeline_of(ctx) or load.StatsTimeline()
    return load.write_records(ctx, timeline)


def run_probe(
    ctx: SessionCtx,
    plan: ProbePlan,
    table: ProbeTable,
    report: dict[str, Any],
    *,
    save: Callable[[], None] = lambda: None,
) -> str:
    """The preflight, then the steps with both budget rules before each, then (every exit
    path) the stop and the wait for no live pod, as `m4_acceptance.run_session` does it.
    Returns the reason it ended: "end", or a stop's reason."""
    reason = "end"
    since = ctx.clock.now()
    report["started_at"] = since.isoformat()
    ctx.shared[load.ENGINE_KEEP_KEY] = list(ENGINE_METRICS.values())
    ctx.shared[load.ENGINE_PAGES_KEY] = []
    ctx.shared["c10_timeline"] = load.StatsTimeline()
    ctx.shared.update(
        c10_requests=[],
        c10_attempt_no=0,
        c10_windows=[],
        c10_rtt=[],
        c10_direct_rtt=[],
        c10_gateway_rtt_raw=[],
        c10_oop_values={"gateway": [], "direct": []},
    )
    try:
        try:
            table.preflight(ctx, plan, report)
        except SessionStop:
            raise
        except Exception as e:  # no pod is created
            raise SessionStop("preflight", redact(f"{e}")[:1500]) from None
        _sync(ctx, report)
        save()
        table.setup(ctx)
        for step in plan.steps():
            ctx.checkpoint()
            ctx.require_budget(f"probe {step.name}", step.planned_s, creates=step.creates)
            require_probe_budget(ctx, plan, step, since, report["probe_budget"])
            ctx.woke = True
            run_step(ctx, plan, step, table.steps[step.name], report)
            if step.name == "wake" and ctx.trickle is not None and not ctx.trickle.stopped:
                ctx.trickle.start()
            _sync(ctx, report)
            save()
    except SessionStop as e:
        reason = e.reason
        report["stop"] = {
            "reason": e.reason,
            "detail": redact(e.detail),
            "at": ctx.clock.now().isoformat(),
        }
        say(f"\n== probe STOP ({e.reason}): {redact(e.detail)}")
    except Exception as e:  # a driver error: still stop the model
        reason = "error"
        detail = redact(f"{type(e).__name__}: {e}")
        report["stop"] = {
            "reason": "error",
            "detail": detail[:1000],
            "at": ctx.clock.now().isoformat(),
        }
        say(f"\n== probe STOP (driver error): {detail}")
    finally:
        ctx.stopping = True
        if ctx.woke:
            settle = SIGNAL_SETTLE_S if reason == "signal" else FALLBACK_SETTLE_S
            report["stopping"] = ctx.stop_and_wait(reason, settle_s=settle)
        else:
            if ctx.trickle is not None:
                ctx.trickle.stop()
            report["stopping"] = {
                "reason": reason,
                "skipped": "the probe woke no model: nothing of its own to stop",
            }
        _sync(ctx, report)
        save()
        with contextlib.suppress(Exception):
            report["records_file"] = probe_records(ctx)
        try:
            table.finish(ctx)
        except Exception as e:
            report["finish_error"] = redact(f"{type(e).__name__}: {e}")[:300]
        now = ctx.clock.now()
        try:
            rows = ctx.rows()
            report["spend"] = {
                "probe_accrual_usd": usd(probe_spent_micros(rows, since, now)),
                "source": "serving_pods: the manager's price x seconds, not RunPod's bill",
                "m4_to_date_usd": usd(
                    m4_to_date_micros(
                        rows,
                        started_at=ctx.start.started_at,
                        smoke_micros=ctx.start.smoke_micros,
                        now=now,
                    )
                ),
            }
        except Exception as e:
            report["spend"] = {"error": f"{type(e).__name__}"}
        report["ended_at"] = now.isoformat()
        report["exit_reason"] = reason
        _sync(ctx, report)
        save()
    return reason


# ---------------------------------------------------------------------------- the command


def report_path(args: argparse.Namespace, now: dt.datetime) -> Path:
    """`--json` (loom-deploy's `m4-probe-<UTC>.json`), else that name in the acceptance
    directory."""
    if args.json:
        return Path(args.json)
    return Path(args.acceptance_dir) / f"m4-probe-{now.astimezone(dt.UTC):%Y%m%dT%H%M%SZ}.json"


def cmd_probe(args: argparse.Namespace, table: ProbeTable | None = None) -> int:
    """Exit 0: the probe ran every step it was asked to (a step's error is in its record);
    1: it stopped (refused before the wake, a stop rule, a signal, a driver error); 3: its
    money does not fit (before the preflight). Never a verdict."""
    try:
        with drv.session_lock(Path(args.acceptance_dir)):
            return _probe(args, table)
    except drv.SessionLocked as e:
        say(f"refused: {e}")
        return 1


def _probe(args: argparse.Namespace, table: ProbeTable | None) -> int:
    plan = plan_of(args)
    ctx = drv.box_ctx(args, PROBE_PHASE)
    ctx.time_box_s = plan.time_box_s
    path = report_path(args, ctx.clock.now())
    report = new_report(ctx, plan)
    money, problems = money_check(
        plan, ctx.rows(), ctx.start, ctx.clock.now(), ctx.timing.lease_ttl_s
    )
    report["money"] = money
    say(json.dumps(money, indent=2))
    if problems:
        report["stop"] = {"reason": "plan", "detail": "; ".join(problems)}
        write_report(report, path)
        say("refused: the probe's money does not fit (exit 3)")
        return 3
    restore = drv.install_signals(ctx)
    try:
        reason = run_probe(
            ctx, plan, table or ProbeTable(), report, save=lambda: write_report(report, path)
        )
    finally:
        restore()
    say(f"probe ended: {reason} (report {path})")
    return 0 if reason == "end" else 1
