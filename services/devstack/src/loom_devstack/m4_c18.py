"""M4's C18, "Teardown verified" (docs/phase1-m4-spec.md §4 C18, §9 Q16 and Q17), and
C0's settled balance (§4 C0).

C18 has four halves, and passes only when all four are clean:

1. **Automated** (as before): no live `serving_pods` row, every terminated row marked,
   RunPod lists no pod and no lease record is left, and in the teardown the box in mode m3.
2. **MANUAL** (the operator, at the stop, 300 s): network volumes, the serving reaper's
   dry run, the P1a and P1b alarms.
3. **Money** (the user's D4, D5, D6, 2026-12-09): the driver reads the serving balance and
   RunPod's per-pod bill itself (`m4_billing_ops`, in the poolmgr container) until they
   agree: the balance's drop over the window equals RunPod's GPU + disk + CPU bill for the
   window's pods within $0.0001 ("settled": two separate RunPod pipelines agreeing; a
   spend rate of 0 or equal repeated reads are not settlement). It reads every minute, for
   at most 2 h after the window's last pod RunPod can bill is gone (a mock-backend row
   never moves that time, `last_gone_at`); a read after that never counts, and
   still unsettled then is a FAIL. On the
   settled balance: over-count (the driver's accrual above the drop) at most max($0.05,
   2% of the spend), under-count (the drop above the accrual) at most max($0.005, 0.5%).
   A pod RunPod billed in the window that no `serving_pods` row holds fails too. The
   `earlier_session_lag` line items are retired: every session's C0 reads a settled
   balance (C0 refuses otherwise), so no earlier session's charge can land in a window.
4. **The console look** (the user's D7 and D8, "When the page shows the hours"): someone
   looks at the serving account's billing page once the money half has settled and
   passed, lists the hourly rows the page showed, and the look decides only when every
   hour in which RunPod's per-pod bill holds an amount for the window's pods is among
   them, each with its Total within $0.001 of RunPod's bill for that hour (every pod). A
   look before the page shows those hours in full (an hour missing, or a Total below the
   bill by more than $0.001) is "not made yet": it decides nothing. A Total above the bill
   by more than $0.001 (a charge the bill does not explain) or a data-transfer line is a
   FAIL. The session ends with C18 `PENDING` (never a pass: the report is incomplete,
   exit 4), and `loom-m4-acceptance c18-look --phase <phase>` takes the look later.

The teardown (D9, "Check money before the switch") is two runs:

- `loom-m4-acceptance teardown-money`, while the box is still in an M4 mode (the poolmgr
  container holds the RunPod key and the lease writer): the stop, RunPod's pods and the
  lease prefix empty, and the money half over all of M4 (from `m4-start.json`'s baseline,
  the same settled rule, limits and 2 h bound). Its report, `m4-teardown-money.json`, is
  the money step's record.
- `loom-m4-acceptance teardown`, after `loom-deploy apply --serving m3`: mode m3, no live
  row, every terminated row marked, the MANUAL half, and the money step's record: it
  exists, is of this release and this M4 start, passed, was made after the last pod row
  ended, and no `serving_pods` row was created after it (a later row makes it stale). A
  record that failed fails C18; no record, or one that does not cover the teardown, leaves
  C18 NOT RUN (the check was not made; never a pass). C18
  then waits for the look over the hours billed in M4's window and for **M4's late
  re-read** (D8): made at least 25 h after the last pod was gone (the Global Volumes tab
  bills about a day late, plus the page's hour of lag), showing no data-transfer line, no
  Global Volumes amount in M4's window and the balance unchanged from the money step's
  settled balance to the cent the page shows (`c18-look --phase teardown --kind late`). A
  late re-read that shows a charge is a FAIL.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from loom_devstack.acceptance import AcceptanceError, ItemResult, check, say
from loom_devstack.m4_items_pod import pod_ops, probe
from loom_devstack.m4_session import (
    PENDING,
    M4Report,
    NotRun,
    Pending,
    PodRow,
    SessionCtx,
    billed_micros,
    usd,
)

BILLING = "m4_billing_ops"  # the piped script (loom_devstack/m4_billing_ops.py)
# How long RunPod's list and the lease prefix may take to empty after the stop.
SETTLE_S = 120.0
SETTLE_POLL_S = 10.0
C18_MANUAL_PROMPT = (
    "C18's MANUAL half, with your credentials and the RunPod console: network volumes in "
    'the serving account; invoke the serving reaper with {"dry_run": true}; check the P1a '
    'and P1b alarms. Answer {"volumes": <n>, "reaper_error": <bool>, "reaper_targets": <n>, '
    '"p1a_ok": <bool>, "p1b_ok": <bool>}. The driver reads the balance itself; the console '
    "look for a data-transfer line comes later, with `loom-m4-acceptance c18-look`."
)
# §4 C18, §9 Q16 (D6): settled = the balance drop equals RunPod's per-pod bill within this.
IDENTITY_USD = Decimal("0.0001")
# D6: read until settled, at most this long after the window's last pod is gone.
SETTLE_BOUND_S = 7200.0
BILLING_POLL_S = 60.0
# The mock backend's rows (`loom_poolmgr.local.LocalServing`): never billed by RunPod, so
# they never move D6's bound (`last_gone_at`).
MOCK_DATA_CENTER = "local"
MOCK_POD_ID = re.compile(r"local[0-9a-f]{12}")
# D4: the driver's accrual above the settled drop (over-count) at most max($0.05, 2%).
OVER_USD, OVER_SHARE = Decimal("0.05"), Decimal("0.02")
# D5: the settled drop above the accrual (under-count) at most max($0.005, 0.5%).
UNDER_USD, UNDER_SHARE = Decimal("0.005"), Decimal("0.005")
AMOUNTS = ("gpuAmount", "diskAmount", "cpuAmount")
# D9 (§9 Q17): the teardown's money step, run in an M4 mode before the switch to m3.
MONEY_PHASE = "teardown-money"
MONEY_FILE = "m4-teardown-money.json"
TEARDOWNS = ("teardown", MONEY_PHASE)
LOOK = "c18-look"  # the MANUAL name of the later look (manual/<phase>-c18-look.json)
LATE = "c18-late"  # the teardown's late re-read (manual/teardown-c18-late.json)
KINDS = ("look", "late")
LOOK_KEYS = ("looked_by", "looked_at", "hour_rows", "data_transfer_line")
LATE_KEYS = (
    "looked_by",
    "looked_at",
    "data_transfer_line",
    "global_volumes_usd",
    "balance_shown",
)
# The page shows amounts to $0.001; a listed hour's Total must equal RunPod's per-pod bill
# for that hour within one unit of that last digit (it may round or cut).
PAGE_USD = Decimal("0.001")
# D8 (§9 Q17): M4's late re-read, at least this long after M4's last pod was gone: the
# Global Volumes tab says its usage is billed about a day after it happens (24 h), plus
# the page's stated hour of lag ("Billing data is 1 hour behind").
LATE_AFTER = dt.timedelta(hours=25)
NO_BASELINE = (
    "no baseline yet: M4 has no pod before this read, so it is not checked against a bill"
    " here; it becomes M4's baseline, and the session's C18 identity checks it"
)


# ---------------------------------------------------------------------------- reading RunPod


def utc(value: Any) -> dt.datetime | None:
    """An ISO time as aware UTC (a naive one read as UTC); None when absent or bad."""
    if not isinstance(value, str) or not value:
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=dt.UTC)).astimezone(dt.UTC)


def floor_hour(t: dt.datetime) -> dt.datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def money(value: Any) -> Decimal | None:
    """A RunPod amount (its exact text, or an int) as a finite Decimal; None otherwise."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def shown_money(value: Any) -> Decimal | None:
    """An amount as the billing page shows it ("$47.56", "47.56", "0"): a finite Decimal
    that keeps the digits shown; None otherwise."""
    if isinstance(value, str):
        value = value.strip().removeprefix("$").replace(",", "")
    return money(value)


@dataclass(frozen=True)
class BillingRead:
    """One `billing-read`, judged against a window: the balance, RunPod's GPU + disk + CPU
    bill for the window's pods (`pods`), and why the answer cannot decide (`problems`)."""

    at: dt.datetime
    balance: Decimal | None
    spend_per_hr: Any
    billed: Decimal
    per_pod: dict[str, Decimal]
    hours: tuple[dt.datetime, dt.datetime] | None  # first bucket start, last bucket end
    unknown: dict[str, Decimal]  # pods no serving_pods row holds, billed from the window
    problems: list[str] = field(default_factory=list)
    # Every pod's GPU + disk + CPU bill per UTC hour start, for each hour in which RunPod's
    # records hold an amount (not 0) for the window's pods: what the billing page's hourly
    # Total should show for that hour (D8).
    hour_totals: dict[dt.datetime, Decimal] = field(default_factory=dict)


def parse_read(
    raw: Any,
    *,
    at: dt.datetime,
    pods: set[str],
    known: set[str],
    since: dt.datetime,
) -> BillingRead:
    """`raw` (the script's JSON) against the window from `since` whose pods are `pods`
    (`known`: every pod id `serving_pods` holds). Anything that would make the per-pod
    bill incomplete is a problem, never a smaller bill: a partial list, a window that
    starts after `since` (the API's default is a month back), a record without its pod,
    its hour or one of its three amounts."""
    problems: list[str] = []
    doc = raw if isinstance(raw, dict) else {}
    balance = money(doc.get("balance"))
    if balance is None:
        problems.append(f"no balance in the answer ({doc.get('balance')!r})")
    body = doc.get("billing_pods")
    records = body.get("records") if isinstance(body, dict) else None
    if not isinstance(records, list):
        problems.append("the per-pod bill has no list of records")
        records = []
    meta = (body or {}).get("metadata") if isinstance(body, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    if meta.get("recordCount") != len(records):
        problems.append(
            f"the per-pod bill lists {len(records)} records, its metadata says"
            f" {meta.get('recordCount')!r}: a partial list"
        )
    begins = utc((meta.get("query") or {}).get("startTime"))
    if begins is None or begins > since:
        problems.append(
            f"the per-pod bill starts at {begins.isoformat() if begins else None}, after the"
            f" window's start {since.isoformat()}: it cannot hold the window's whole bill"
        )
    billed = Decimal(0)
    per_pod: dict[str, Decimal] = {}
    unknown: dict[str, Decimal] = {}
    first: dt.datetime | None = None
    last: dt.datetime | None = None
    every_hour: dict[dt.datetime, Decimal] = {}
    window_hour: dict[dt.datetime, Decimal] = {}
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("podId"), str):
            problems.append(f"a record without its pod id: {str(rec)[:200]}")
            continue
        pod = rec["podId"]
        start, end = utc(rec.get("startTime")), utc(rec.get("endTime"))
        amounts = [money(rec.get(k)) for k in AMOUNTS]
        if start is None or end is None or any(a is None for a in amounts):
            problems.append(f"record of {pod} without its hour or one of {AMOUNTS}")
            continue
        amount = sum((a for a in amounts if a is not None), Decimal(0))
        every_hour[start] = every_hour.get(start, Decimal(0)) + amount
        if pod in pods:
            billed += amount
            per_pod[pod] = per_pod.get(pod, Decimal(0)) + amount
            window_hour[start] = window_hour.get(start, Decimal(0)) + amount
            first = start if first is None or start < first else first
            last = end if last is None or end > last else last
        elif pod not in known and start >= floor_hour(since) and amount:
            unknown[pod] = unknown.get(pod, Decimal(0)) + amount
    hours = None if first is None or last is None else (first, last)
    return BillingRead(
        at,
        balance,
        doc.get("current_spend_per_hr"),
        billed,
        per_pod,
        hours,
        unknown,
        problems,
        hour_totals={h: every_hour[h] for h in sorted(window_hour) if window_hour[h]},
    )


def identity_gap(base: Decimal, read: BillingRead) -> Decimal | None:
    """(the balance's drop since `base`) − (RunPod's bill for the window's pods); None when
    the read cannot decide."""
    if read.problems or read.balance is None:
        return None
    return (base - read.balance) - read.billed


def settled(base: Decimal, read: BillingRead) -> bool:
    gap = identity_gap(base, read)
    return gap is not None and abs(gap) <= IDENTITY_USD


def money_problems(spend_micros: int, drop: Decimal) -> tuple[list[str], dict[str, str]]:
    """D4 and D5 on a settled drop: the accrual (`spend_micros`) above the drop at most
    max($0.05, 2%), the drop above the accrual at most max($0.005, 0.5%); exact, no
    rounding in the limits' favour."""
    spend = Decimal(spend_micros) / 1_000_000
    over, under = spend - drop, drop - spend
    over_limit = max(OVER_USD, spend * OVER_SHARE)
    under_limit = max(UNDER_USD, spend * UNDER_SHARE)
    numbers = {
        "over_count_usd": str(over),
        "over_count_limit_usd": str(over_limit),
        "under_count_usd": str(under),
        "under_count_limit_usd": str(under_limit),
    }
    problems = []
    if over > over_limit:
        problems.append(
            f"the driver counted ${over} more than RunPod charged (spend ${spend}, settled drop"
            f" ${drop}): over max($0.05, 2%) = ${over_limit}: fix the accrual"
        )
    if under > under_limit:
        problems.append(
            f"RunPod charged ${under} more than the driver counted (spend ${spend}, settled"
            f" drop ${drop}): over max($0.005, 0.5%) = ${under_limit}"
        )
    return problems, numbers


# ---------------------------------------------------------------------------- the reads


def read_once(
    ctx: SessionCtx, *, pods: set[str], known: set[str], since: dt.datetime
) -> tuple[BillingRead, Any]:
    out = ctx.poolmgr.module(BILLING, "billing-read", timeout=180)
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    if not lines:
        raise AcceptanceError(f"{BILLING} billing-read: no output")
    raw = json.loads(lines[-1], parse_float=str)
    return parse_read(raw, at=ctx.clock.now(), pods=pods, known=known, since=since), raw


def _summary(base: Decimal, read: BillingRead) -> dict[str, Any]:
    gap = identity_gap(base, read)
    return {
        "at": read.at.isoformat(),
        "balance_usd": None if read.balance is None else str(read.balance),
        "drop_usd": None if read.balance is None else str(base - read.balance),
        "billed_usd": str(read.billed),
        "identity_gap_usd": None if gap is None else str(gap),
        "current_spend_per_hr": read.spend_per_hr,
        "unknown_pods_usd": {p: str(a) for p, a in sorted(read.unknown.items())},
        "problems": read.problems,
    }


def settle(
    ctx: SessionCtx,
    record: dict[str, Any],
    *,
    base: Decimal,
    since: dt.datetime,
    pods: set[str],
    known: set[str],
    last_gone: dt.datetime,
    bound: bool,
    on_signal: str | None = None,
) -> BillingRead | None:
    """Read the balance and the per-pod bill every `BILLING_POLL_S` until the balance's
    drop from `base` equals the window's per-pod bill within `IDENTITY_USD`, and at most
    until `SETTLE_BOUND_S` after `last_gone` (at least once; the last wait is cut so a
    read falls on the deadline). Returns the settled read, or None.

    `bound` (C18, D6): the deadline is the rule, so a read taken after it never counts
    as settled, even when it agrees: the balance was not shown settled 2 h after the last
    pod (recorded as `settled_after_bound_at`). A read's time is taken when the piped
    script has returned, never earlier than RunPod answered. Without `bound` (C0, which
    only needs a settled base), the deadline only ends the wait.

    `record` gets every read's summary, each distinct answer whole (RunPod's per-pod
    records: no key or token is in them), the errors, and the outcome. `on_signal`: after
    a signal the wait ends as NOT RUN with this reason (C18 in the exit path, where the
    container's stop grace leaves no time)."""
    deadline = last_gone + dt.timedelta(seconds=SETTLE_BOUND_S)
    reads: list[dict[str, Any]] = record.setdefault("reads", [])
    answers: list[dict[str, Any]] = record.setdefault("answers", [])
    errors: list[str] = record.setdefault("read_errors", [])
    record.update(
        base_usd=str(base),
        window_from=since.isoformat(),
        window_pods=sorted(pods),
        last_pod_gone_at=last_gone.isoformat(),
        settle_deadline=deadline.isoformat(),
    )
    while True:
        read: BillingRead | None = None
        try:
            read, raw = read_once(ctx, pods=pods, known=known, since=since)
        except Exception as e:  # a failed read is recorded, never a balance
            errors.append(f"{ctx.clock.now().isoformat()} {type(e).__name__}: {e}"[:400])
        if read is not None:
            reads.append(_summary(base, read))
            if answers and answers[-1]["answer"] == raw:
                answers[-1]["last_at"] = read.at.isoformat()
            else:
                answers.append(
                    {"first_at": read.at.isoformat(), "last_at": read.at.isoformat(), "answer": raw}
                )
            if settled(base, read):
                if bound and read.at > deadline:
                    record.update(settled=False, settled_after_bound_at=read.at.isoformat())
                    return None
                record.update(
                    settled=True,
                    settled_at=read.at.isoformat(),
                    settled_after_last_pod_s=round((read.at - last_gone).total_seconds(), 1),
                )
                return read
        now = ctx.clock.now()
        if now >= deadline:
            record["settled"] = False
            return None
        if on_signal is not None and ctx.stop_event.is_set():
            record["settled"] = False
            raise NotRun(on_signal)
        ctx.sleep(min(BILLING_POLL_S, (deadline - now).total_seconds()))


def window_pods(rows: Sequence[PodRow], since: dt.datetime) -> tuple[set[str], set[str]]:
    """(the pods created in the window, every pod id serving_pods holds)."""
    pods = {r.pod_id for r in rows if r.pod_id and r.created_at >= since}
    return pods, {r.pod_id for r in rows if r.pod_id}


def mock_row(row: PodRow) -> bool:
    """A pod of the mock backend or the dev stack's local provider (`loom_poolmgr.local`:
    data center "local", pod id `local` + 12 hex digits), which RunPod never bills. Either
    mark is enough, so a row is counted as RunPod's only when it has neither."""
    return row.data_center == MOCK_DATA_CENTER or bool(
        row.pod_id and MOCK_POD_ID.fullmatch(row.pod_id)
    )


def last_gone_at(rows: Sequence[PodRow], since: dt.datetime, now: dt.datetime) -> dt.datetime:
    """When the window's last pod RunPod can bill was gone: the latest `terminated_at` of
    the rows created in it that are not mock rows (C18 has already checked that none is
    live); `now` when it created none. D6's 2 h bound runs from here: a free mock pod (a
    rehearsal in mode m3 after the last paid session) never moves it later."""
    ends = [
        r.terminated_at
        for r in rows
        if r.created_at >= since and r.terminated_at and not mock_row(r)
    ]
    return max(ends, default=now)


# ---------------------------------------------------------------------------- C0


def c0_balance(
    ctx: SessionCtx, res: ItemResult, baseline: tuple[Decimal, dt.datetime] | None
) -> Decimal:
    """C0's settled balance (§4 C0, rule 6 of §9 Q16). With M4's baseline (`m4-start.json`,
    or the one this C0 is about to record from a report or the operator), the balance's
    drop since it must equal RunPod's per-pod bill for every pod created since, within
    $0.0001, read until it does, at most 2 h after M4's last pod was gone: a C0 long after
    the last session reads once. Without a baseline M4 has spent nothing: the read is
    recorded as the baseline, and C18's identity checks it at the session's end. Raises
    (C0 refuses) when the balance cannot be read or does not settle."""
    record: dict[str, Any] = {}
    res.numbers["balance_read"] = record
    rows = ctx.rows()
    now = ctx.clock.now()
    if baseline is None:
        known = {r.pod_id for r in rows if r.pod_id}
        first, raw = read_once(ctx, pods=set(), known=known, since=now)
        at = first.at.isoformat()
        record.update(
            reads=[{"at": at, "balance_usd": str(first.balance), "problems": first.problems}],
            answers=[{"first_at": at, "last_at": at, "answer": raw}],
            settled=None,
            basis=NO_BASELINE,
        )
        if first.balance is None or first.problems:
            raise AcceptanceError(
                f"preflight refused: the balance was not read cleanly: {first.problems}"
            )
        return first.balance
    base, since = baseline
    pods, known = window_pods(rows, since)
    gone = last_gone_at(rows, since, now)
    read = settle(
        ctx, record, base=base, since=since, pods=pods, known=known, last_gone=gone, bound=False
    )
    if read is None or read.balance is None:
        last = (record.get("reads") or [{}])[-1]
        raise AcceptanceError(
            "preflight refused: the serving balance is not settled: its drop since M4's"
            f" baseline (${base} at {since.isoformat()}) does not equal RunPod's per-pod bill"
            f" within ${IDENTITY_USD} by {record['settle_deadline']} (last read: {last};"
            f" errors: {record.get('read_errors') or 'none'})"
        )
    if read.unknown:
        raise AcceptanceError(
            f"preflight refused: RunPod billed pods no serving_pods row holds: "
            f"{ {p: str(a) for p, a in read.unknown.items()} }"
        )
    record["basis"] = "M4's baseline"
    return read.balance


# ---------------------------------------------------------------------------- C18


def session_since(ctx: SessionCtx) -> dt.datetime | None:
    """Where this session's spend starts: its C0 (rows of earlier sessions are
    terminated by then), else the first create; for the teardown's two runs, M4's start."""
    if ctx.phase in TEARDOWNS:
        # From the balance recorded at M4's first paid C0 (the window C18 reconciles).
        return ctx.start.balance_baseline_at or ctx.start.started_at
    if "c0" in ctx.windows:
        return ctx.windows["c0"][0]
    return ctx.first_create_at


def spend_micros(rows: Sequence[PodRow], since: dt.datetime | None, now: dt.datetime) -> int:
    if since is None:
        return 0
    return sum(billed_micros(r, since=since, now=now) for r in rows)


def wait_empty(ctx: SessionCtx, read: Any, empty: Any) -> tuple[Any, float]:
    """`read()` until `empty(value)` or `SETTLE_S`; returns the last value and the wait."""
    t0 = ctx.clock.monotonic()
    value = read()
    while not empty(value) and ctx.clock.monotonic() - t0 < SETTLE_S:
        ctx.sleep(SETTLE_POLL_S)
        value = read()
    return value, round(ctx.clock.monotonic() - t0, 1)


def rows_half(
    ctx: SessionCtx, res: ItemResult, rows: Sequence[PodRow], flags: dict[str, Any], spend: int
) -> list[str]:
    """What every C18 records about the box and `serving_pods`: the stop, the rows, the
    mode. Returns the problems: a live row, a terminated row without its mark."""
    stopping = ctx.report.stopping or {}
    live = [r for r in rows if r.live]
    unmarked = [r for r in rows if not r.live and (r.terminated_at is None or not r.terminated_by)]
    mock = bool(flags.get("mock_backend"))
    res.numbers.update(
        checked_at=ctx.clock.now().isoformat(),
        stopped_after_s=stopping.get("stopped_after_s"),
        fallback_terminated=stopping.get("fallback_terminated"),
        still_live_after_stop=stopping.get("still_live"),
        rows=len(rows),
        live_rows=[r.pod_id or r.pod_name for r in live],
        rows_without_termination=[r.pod_id or r.pod_name for r in unmarked],
        session_spend_usd=usd(spend),
        # the dev stack's local provider (`rehearse --local`) is mock pods too
        serving_mode="m3" if mock else ("dev" if flags.get("dev_env") else "m4"),
        serving_yaml=flags.get("serving_yaml"),
    )
    problems: list[str] = []
    if live:
        problems.append(f"serving_pods rows still live: {res.numbers['live_rows']}")
    if unmarked:
        problems.append(
            f"terminated rows without terminated_by/at: {res.numbers['rows_without_termination']}"
        )
    return problems


def runpod_half(
    ctx: SessionCtx, res: ItemResult, flags: dict[str, Any], *, need: bool
) -> list[str]:
    """RunPod's pod list and the lease prefix, each read until empty (at most `SETTLE_S`).
    `need`: a missing RunPod key or lease bucket is a problem (a paid session, the money
    step); otherwise it is recorded as not listed (None)."""
    problems: list[str] = []
    if flags.get("p6_runpod_key"):
        pods, waited = wait_empty(ctx, lambda: pod_ops(ctx, "list-pods"), lambda v: v == [])
        res.numbers.update(runpod_pods=pods, runpod_settled_after_s=waited)
        if pods:
            problems.append(f"RunPod still lists pods: {pods}")
    else:
        res.numbers["runpod_pods"] = None
        if need:
            problems.append("no RunPod key in the poolmgr container: RunPod's pods not listed")
    if flags.get("p10_lease_bucket"):
        rec, waited = wait_empty(
            ctx,
            lambda: probe(ctx, "lease-prefix", timeout=60),
            lambda v: not v.get("available") or v.get("keys") == [],
        )
        res.numbers["lease_keys"] = rec.get("keys") if rec.get("available") else None
        res.numbers["lease_settled_after_s"] = waited
        if not rec.get("available"):
            problems.append("the lease prefix cannot be listed from the poolmgr container")
        elif rec.get("error") or not isinstance(rec.get("keys"), list):
            res.numbers["lease_keys"] = None
            problems.append(f"listing the lease prefix failed: {rec.get('error')}")
        elif rec.get("keys"):
            problems.append(f"lease records left: {rec['keys']}")
    else:
        res.numbers["lease_keys"] = None
        if need:
            problems.append("no lease bucket in the poolmgr container: prefix not listed")
    return problems


def manual_half(ctx: SessionCtx, res: ItemResult, spend: int) -> None:
    since = (
        " since M4's first paid C0 (m4-start.json)"
        if ctx.phase in TEARDOWNS
        else " over this session"
    )
    prompt = C18_MANUAL_PROMPT + f" Serving spend from serving_pods{since}: ${usd(spend)}."
    a = ctx.manual("c18", prompt)
    res.numbers["manual"] = a
    problems: list[str] = []
    if a.get("volumes") != 0:
        problems.append(f"network volumes: {a.get('volumes')}")
    if a.get("reaper_error") is not False or a.get("reaper_targets") != 0:
        problems.append(
            f"the reaper's dry run: error {a.get('reaper_error')}, "
            f"targets {a.get('reaper_targets')}"
        )
    if a.get("p1a_ok") is not True or a.get("p1b_ok") is not True:
        problems.append(f"P1a {a.get('p1a_ok')}, P1b {a.get('p1b_ok')}")
    ignored = [k for k in ("balance_usd", "data_transfer_line", "line_items") if k in a]
    if ignored:
        res.notes.append(
            f"MANUAL keys not read: {ignored} (the driver reads the balance itself; the"
            " data-transfer look is `c18-look`; line items are retired, §9 Q16)"
        )
    check(not problems, "C18 MANUAL: " + "; ".join(problems))


def money_window(ctx: SessionCtx, res: ItemResult) -> tuple[Decimal, dt.datetime]:
    """(the balance at the window's start, the start): this session's C0, whose balance
    must be a settled read (§9 Q16 rule 6), or for the teardown's money step M4's
    baseline."""
    if ctx.phase in TEARDOWNS:
        base, at = ctx.start.balance_baseline_usd, ctx.start.balance_baseline_at
        if base is None or at is None:
            raise AcceptanceError("no balance recorded at M4's first paid C0 (m4-start.json)")
        res.numbers.update(balance_baseline_usd=str(base), balance_window_from=at.isoformat())
        return base, at
    c0 = ctx.results.get("c0")
    n = {} if c0 is None else c0.numbers
    base = money(n.get("balance_usd"))
    since = session_since(ctx)
    if base is None or since is None:
        raise AcceptanceError(
            f"no balance recorded at this session's C0 ({n.get('balance_usd')!r})"
        )
    read = n.get("balance_read") or {}
    if read.get("settled") is not True and not (
        read.get("settled") is None and read.get("basis") == NO_BASELINE
    ):
        raise AcceptanceError(
            "this session's C0 balance was not a settled read (§9 Q16): the window's base"
            " is not known"
        )
    if read.get("basis") == NO_BASELINE:
        res.notes.append(
            "C0 had no baseline to check its balance against (M4 had spent nothing): this"
            " C18's identity is that check, and it settles only if C0's balance was right"
        )
    res.numbers.update(balance_at_c0_usd=str(base), balance_window_from="this session's C0")
    return base, since


def money_half(ctx: SessionCtx, res: ItemResult, rows: Sequence[PodRow], spend: int) -> None:
    """§4 C18's money half (D4, D5, D6): settle, then the two limits; raises on a problem.
    Records under `money` every read, each distinct answer whole, and the verdict, and
    under `look_needed` what the console look must show (D8)."""
    base, since = money_window(ctx, res)
    record: dict[str, Any] = {}
    res.numbers["money"] = record
    pods, known = window_pods(rows, since)
    gone = last_gone_at(rows, since, ctx.clock.now())
    # recorded: the window's mock rows, which D6's bound does not run from
    record["mock_rows"] = sorted(
        r.pod_id or r.pod_name or r.id for r in rows if r.created_at >= since and mock_row(r)
    )
    if ctx.phase == MONEY_PHASE:
        on_signal = (
            "a signal stopped the money step's wait for a settled balance: no money record;"
            " run `loom-m4-acceptance teardown-money` again in the M4 mode (a read after"
            " the 2 h bound never counts, §9 Q16, D6)"
        )
    else:
        on_signal = (
            "a signal stopped C18's wait for a settled balance: this session's money check"
            " was not made and its report stays incomplete; no later command makes it"
            " (`teardown-money` checks M4's whole window, §9 Q17)"
        )
    read = settle(
        ctx,
        record,
        base=base,
        since=since,
        pods=pods,
        known=known,
        last_gone=gone,
        bound=True,
        on_signal=on_signal,
    )
    if read is None or read.balance is None:
        last = (record.get("reads") or [None])[-1]
        late = record.get("settled_after_bound_at")
        raise AcceptanceError(
            f"the balance did not settle within {SETTLE_BOUND_S / 3600:g} h after the last pod"
            f" was gone ({gone.isoformat()}, deadline {record['settle_deadline']}):"
            + (
                f" its drop first equalled RunPod's per-pod bill on a read at {late}, after"
                " the deadline, which does not count"
                if late
                else f" its drop never equalled RunPod's per-pod bill within ${IDENTITY_USD}"
            )
            + f" (last read: {last}; errors: {len(record.get('read_errors') or [])})"
            " (§9 Q16, D6)"
        )
    drop = base - read.balance
    problems, numbers = money_problems(spend, drop)
    record.update(numbers)
    record.update(
        balance_usd=str(read.balance),
        balance_drop_usd=str(drop),
        billed_usd=str(read.billed),
        per_pod_usd={p: str(a) for p, a in sorted(read.per_pod.items())},
        billed_hours=None
        if read.hours is None
        else [read.hours[0].isoformat(), read.hours[1].isoformat()],
    )
    res.numbers.update(balance_usd=str(read.balance), balance_drop_usd=str(drop))
    if read.unknown:
        problems.append(
            "RunPod billed pods no serving_pods row holds in the window: "
            + ", ".join(f"{p} ${a}" for p, a in sorted(read.unknown.items()))
        )
    check(not problems, "C18 money: " + "; ".join(problems))
    res.numbers["look_needed"] = look_needed(read)


def look_needed(read: BillingRead) -> dict[str, Any]:
    """What the console look must show (D8, "When the page shows the hours"): `hours`,
    RunPod's bill (every pod) for each UTC hour in which its records hold an amount for
    the window's pods, which the look must find among the page's hourly rows with a Total
    within $0.001; `not_before`, the settled read (a look counts only once the money half
    has settled and passed); `from` and `to`, the first of those hours and the end of the
    last (the operator's range on the page)."""
    hours = sorted(read.hour_totals)
    return {
        "from": hours[0].isoformat() if hours else None,
        "to": (hours[-1] + dt.timedelta(hours=1)).isoformat() if hours else None,
        "not_before": read.at.isoformat(),
        "hours": {h.isoformat(): str(read.hour_totals[h]) for h in hours},
    }


def c18(ctx: SessionCtx, res: ItemResult) -> None:
    """C18: teardown verified. The driver has already run `ctx.stop_and_wait` (its result
    is `ctx.report.stopping`); `ctx.stopping` is True, so `checkpoint` never raises.
    Also the body of `loom-m4-acceptance teardown` (`ctx.phase == "teardown"`, in mode m3)
    and `teardown-money` (in an M4 mode). A session's C18 ends PENDING (`Pending`) when
    everything it can check passed: the console look (`c18-look`) decides."""
    if ctx.phase == MONEY_PHASE:
        teardown_money(ctx, res)
        return
    if ctx.phase == "teardown":
        teardown_c18(ctx, res)
        return
    rows = ctx.rows()
    spend = spend_micros(rows, session_since(ctx), ctx.clock.now())
    flags = pod_ops(ctx, "preflight")
    problems = rows_half(ctx, res, rows, flags, spend)
    if ctx.rehearsal:
        res.notes.append(
            "rehearsal (mock backend): no RunPod list, lease prefix, MANUAL, money or look half"
        )
    else:
        problems += runpod_half(ctx, res, flags, need=True)
    check(not problems, "; ".join(problems))
    if ctx.rehearsal:
        return
    manual_half(ctx, res, spend)
    if not flags.get("p6_runpod_key"):  # runpod_half already failed a paid session
        raise NotRun(
            "C18's money check was not made: the poolmgr container holds no RunPod key"
            f" (serving mode {res.numbers['serving_mode']}), so the driver cannot read the"
            " serving balance or RunPod's per-pod bill (§4 C18)"
        )
    money_half(ctx, res, rows, spend)
    raise Pending(look_wait(res.numbers["look_needed"], ctx.phase))


def look_wait(need: dict[str, Any], phase: str) -> str:
    hours = ", ".join(sorted(need.get("hours") or {})) or "none"
    return (
        f"C18 waits for the console look: from {need.get('not_before')} on, when the serving"
        f" account's billing page lists the hours RunPod billed the window's pods in ({hours})"
        f" with each Total, look for a data-transfer line and run `loom-m4-acceptance c18-look"
        f" --phase {phase}`"
    )


# ---------------------------------------------------------------------------- the teardown


def teardown_money(ctx: SessionCtx, res: ItemResult) -> None:
    """`loom-m4-acceptance teardown-money` (D9, §9 Q17): C18's money step for all of M4,
    while the box is still in an M4 mode (the poolmgr container holds the RunPod key and
    the lease writer). The stop has run; no live row, every terminated row marked,
    RunPod's pods and the lease prefix empty, then the money half from M4's baseline
    (`m4-start.json`): the same settled rule, limits D4 and D5 and 2 h bound D6 as a
    session's. Passes when all of that is clean; its report (`m4-teardown-money.json`) is
    the record the teardown in mode m3 checks. No MANUAL step and no look here: those
    follow the teardown in mode m3."""
    rows = ctx.rows()
    since = session_since(ctx)
    spend = spend_micros(rows, since, ctx.clock.now())
    flags = pod_ops(ctx, "preflight")
    problems = rows_half(ctx, res, rows, flags, spend)
    res.numbers.update(
        release=ctx.report.release,
        m4_started_at=None if ctx.start.started_at is None else ctx.start.started_at.isoformat(),
    )
    if res.numbers["serving_mode"] != "m4":
        problems.append(
            f"the money step runs in an M4 mode, before the switch to m3; the box runs"
            f" {res.numbers['serving_mode']} (§9 Q17)"
        )
    if since is None:
        problems.append("no balance recorded at M4's first paid C0 (m4-start.json)")
    check(not problems, "; ".join(problems))
    problems += runpod_half(ctx, res, flags, need=True)
    check(not problems, "; ".join(problems))
    created = [r.created_at for r in rows]
    res.numbers["latest_row_created_at"] = max(created).isoformat() if created else None
    money_half(ctx, res, rows, spend)
    res.notes.append(
        "the money step passed; next: `loom-deploy apply --serving m3`, then"
        " `loom-m4-acceptance teardown` (it checks this record), the console look over the"
        " hours above and M4's late re-read (§9 Q17)"
    )


def money_step(
    ctx: SessionCtx, rows: Sequence[PodRow]
) -> tuple[dict[str, Any] | None, list[str], str | None]:
    """The money step's record (`m4-teardown-money.json`) as the teardown in mode m3
    takes it (D9, §9 Q17): (what the teardown copies from it, the problems, the record's
    C18 status or None when there is no record). It must
    exist, be the driver's `teardown-money` report with C18 PASS, of this release and of
    this M4 start and baseline, have seen RunPod's pods and the lease prefix empty, have
    been made after the last `serving_pods` row ended, and no row may have been created
    after it or be missing from its window (a later row makes it stale)."""
    path = ctx.acceptance_dir / MONEY_FILE
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        return (
            None,
            [
                f"no {MONEY_FILE}: run `loom-m4-acceptance teardown-money` in the M4 mode"
                " before the switch to m3 (§9 Q17)"
            ],
            None,
        )
    item: dict[str, Any] = next(
        (i for i in doc.get("items") or [] if isinstance(i, dict) and i.get("item") == "c18"), {}
    )
    n = item.get("numbers") or {}
    m = n.get("money") or {}
    out: list[str] = []
    if doc.get("driver") != "loom-m4-acceptance" or doc.get("phase") != MONEY_PHASE:
        out.append(f"{MONEY_FILE} is not loom-m4-acceptance's teardown-money report")
    if item.get("status") != "PASS":
        out.append(f"{MONEY_FILE}: the money step did not pass (C18 {item.get('status')})")
    release = ctx.report.release
    if not release or doc.get("release") != release:
        out.append(
            f"{MONEY_FILE} is of release {str(doc.get('release'))[:12]}, not this teardown's"
            f" {str(release)[:12]}"
        )
    started = ctx.start.started_at
    if started is None or n.get("m4_started_at") != started.isoformat():
        out.append(f"{MONEY_FILE} is of M4 started {n.get('m4_started_at')!r}, not {started}")
    base, base_at = ctx.start.balance_baseline_usd, ctx.start.balance_baseline_at
    if (
        base is None
        or base_at is None
        or n.get("balance_window_from") != base_at.isoformat()
        or money(n.get("balance_baseline_usd")) != base
    ):
        out.append(
            f"{MONEY_FILE}'s window ({n.get('balance_baseline_usd')!r} at"
            f" {n.get('balance_window_from')!r}) is not M4's baseline in m4-start.json"
        )
    if n.get("runpod_pods") != [] or n.get("lease_keys") != []:
        out.append(f"{MONEY_FILE} did not see RunPod's pods and the lease prefix empty")
    checked = utc(n.get("checked_at"))
    settled_at = utc(m.get("settled_at"))
    gone = utc(m.get("last_pod_gone_at"))
    balance = money(m.get("balance_usd"))
    need = n.get("look_needed")
    if checked is None or settled_at is None or gone is None or balance is None:
        out.append(f"{MONEY_FILE} records no check time, settled read or last pod")
    if not isinstance(need, dict) or not isinstance(need.get("hours"), dict):
        out.append(f"{MONEY_FILE} records no hours for the look (look_needed)")
    ended = max((r.terminated_at for r in rows if r.terminated_at), default=None)
    if checked is not None and ended is not None and checked < ended:
        out.append(
            f"{MONEY_FILE} was made at {checked.isoformat()}, before the last pod row ended"
            f" ({ended.isoformat()}): run `teardown-money` again in the M4 mode"
        )
    covered = set(m.get("window_pods") or [])
    stale = sorted(
        r.pod_id or r.pod_name or r.id
        for r in rows
        if (checked is not None and r.created_at >= checked)
        or (
            r.pod_id and base_at is not None and r.created_at >= base_at and r.pod_id not in covered
        )
    )
    if stale:
        out.append(
            f"serving_pods rows created after {MONEY_FILE} or outside its window: {stale}:"
            " the money record is stale (§9 Q17)"
        )
    status = str(item.get("status"))
    if out or checked is None or settled_at is None or gone is None or balance is None:
        return None, out, status
    last_gone = max(gone, ended) if ended is not None else gone
    return (
        {
            "file": MONEY_FILE,
            "checked_at": checked.isoformat(),
            "release": doc.get("release"),
            "settled_at": settled_at.isoformat(),
            "balance_usd": str(balance),
            "last_pod_gone_at": last_gone.isoformat(),
            "look_needed": need,
            "runpod_pods": n.get("runpod_pods"),
            "lease_keys": n.get("lease_keys"),
            "balance_window_from": n.get("balance_window_from"),
        },
        [],
        status,
    )


def teardown_c18(ctx: SessionCtx, res: ItemResult) -> None:
    """`loom-m4-acceptance teardown` in mode m3 (D9, §9 Q17): mode m3, no live row, every
    terminated row marked, the money step's record (`money_step`: a failed one fails C18,
    none or a stale one is NOT RUN), then the MANUAL half. Ends PENDING: the console look
    over the hours billed in M4's window (D8) and M4's late re-read, at least `LATE_AFTER`
    after the last pod was gone, decide (`c18-look --phase teardown`, `--kind look` and
    `--kind late`)."""
    rows = ctx.rows()
    spend = spend_micros(rows, session_since(ctx), ctx.clock.now())
    flags = pod_ops(ctx, "preflight")
    problems = rows_half(ctx, res, rows, flags, spend)
    if res.numbers["serving_mode"] != "m3":
        problems.append(
            "the box is not in mode m3 yet: run `loom-m4-acceptance teardown-money` in the M4"
            " mode (the money step), then `loom-deploy apply --serving m3`, then"
            " `loom-m4-acceptance teardown` again (this run checks the mode)"
        )
    step, why, status = money_step(ctx, rows)
    if status == "FAIL":  # the money step was made and failed: M4's money failed
        problems += why
    check(not problems, "; ".join(problems))
    if why or step is None:  # no record that covers this teardown: the check was not made
        raise NotRun(
            "M4's money check before the switch was not made for this teardown: "
            + "; ".join(why)
            + " (§9 Q17, D9)"
        )
    gone = utc(step["last_pod_gone_at"])
    assert gone is not None
    res.numbers.update(
        money_step={k: step[k] for k in ("file", "checked_at", "release", "settled_at")},
        runpod_pods=step["runpod_pods"],
        lease_keys=step["lease_keys"],
        balance_window_from=step["balance_window_from"],
        balance_usd=step["balance_usd"],
        look_needed=step["look_needed"],
        late_needed={
            "not_before": (gone + LATE_AFTER).isoformat(),
            "last_pod_gone_at": gone.isoformat(),
            "balance_usd": step["balance_usd"],
            "window_from": step["balance_window_from"],
        },
    )
    res.notes.append(
        f"RunPod's pods, the lease prefix and M4's money: from {MONEY_FILE} at"
        f" {step['checked_at']} (settled at {step['settled_at']})"
    )
    manual_half(ctx, res, spend)
    late = res.numbers["late_needed"]
    raise Pending(
        look_wait(res.numbers["look_needed"], "teardown")
        + f"; and M4's late re-read, from {late['not_before']} on (25 h after the last pod),"
        " for a data-transfer line, a Global Volumes amount and the balance: `c18-look"
        " --phase teardown --kind late`"
    )


# ---------------------------------------------------------------------------- the look


LOOK_PROMPT = (
    "C18's console look (§4 C18, §9 Q17, D8): on the serving account's RunPod billing page"
    " (Billing Explorer, Hourly), from {not_before} on. RunPod billed the window's pods in"
    " these UTC hours, its bill for each (every pod): {hours}. Answer"
    ' {{"looked_by": "<who looked>", "looked_at": "<UTC time of the look>",'
    ' "hour_rows": {{"<UTC hour start>": "<that hour\'s Total, as shown>", ...}},'
    ' "data_transfer_line": <true|false>, "note": "<what the page showed>"}}.'
    " hour_rows: every hourly row the page showed from {need_from} to {need_to} (the page"
    " labels hours in local time: give them in UTC), never the date picker's range. It"
    " decides when every hour above is listed with its Total within $0.001 of the bill; an"
    " hour missing or a Total below the bill: not made yet, look again later; a Total above"
    " the bill by more than $0.001, or a data-transfer line: FAIL."
)
LATE_PROMPT = (
    "M4's late re-read (§4 C18, §9 Q17, D8): on the serving account's RunPod billing page,"
    " from {not_before} on (25 h after M4's last pod was gone, {gone}). Answer"
    ' {{"looked_by": "<who looked>", "looked_at": "<UTC time of the look>",'
    ' "data_transfer_line": <true|false: a data-transfer line anywhere in M4\'s window, from'
    ' {window_from}>, "global_volumes_usd": "<the Global Volumes tab\'s amounts in M4\'s'
    ' window, summed, as shown; \\"0\\" when it lists none>", "balance_shown": "<the account'
    ' balance as the page shows it, to the cent>", "note": "<what the page showed>"}}. It'
    " passes when made from {not_before} on, with no data-transfer line, no Global Volumes"
    " amount and the balance equal to the money step's settled balance ${balance} to the"
    " cent the page shows; any of those charges is a FAIL."
)


class LookRefused(AcceptanceError):
    """The report cannot take a look: no C18, or a C18 that is not PENDING."""


def c18_item(doc: dict[str, Any]) -> dict[str, Any]:
    for item in doc.get("items") or []:
        if isinstance(item, dict) and item.get("item") == "c18":
            return item
    raise LookRefused("the report has no C18")


def pending_item(doc: dict[str, Any], kind: str) -> dict[str, Any]:
    """The report's C18, PENDING, able to take a look of `kind`; raises LookRefused."""
    if kind not in KINDS:
        raise LookRefused(f"a look's kind is one of {KINDS}, not {kind!r}")
    item = c18_item(doc)
    if item.get("status") != PENDING:
        raise LookRefused(f"C18 is {item.get('status')}, not {PENDING}: a look cannot change it")
    n = item.get("numbers") or {}
    if kind == "late" and (doc.get("phase") != "teardown" or not n.get("late_needed")):
        raise LookRefused("only the teardown's C18 takes M4's late re-read (§9 Q17)")
    return item


def look_prompt(doc: dict[str, Any], kind: str = "look") -> str:
    n = pending_item(doc, kind).get("numbers") or {}
    if kind == "late":
        late = n.get("late_needed") or {}
        return LATE_PROMPT.format(
            not_before=late.get("not_before"),
            gone=late.get("last_pod_gone_at"),
            window_from=late.get("window_from"),
            balance=late.get("balance_usd"),
        )
    need = n.get("look_needed") or {}
    hours = need.get("hours") or {}
    return LOOK_PROMPT.format(
        not_before=need.get("not_before"),
        need_from=need.get("from"),
        need_to=need.get("to"),
        hours=", ".join(f"{h} ${a}" for h, a in sorted(hours.items()))
        if hours
        else "none (RunPod billed no hour)",
    )


def _common(
    item: dict[str, Any], answer: dict[str, Any], keys: Sequence[str]
) -> tuple[list[str], dt.datetime | None, dt.datetime | None]:
    """The checks both kinds share: (why the answer is refused, `looked_at`, C18's
    `checked_at`)."""
    checked = utc((item.get("numbers") or {}).get("checked_at"))
    missing = [k for k in keys if k not in answer]
    if missing:
        return [f"the answer lacks {missing}"], None, checked
    why: list[str] = []
    by = answer.get("looked_by")
    if not isinstance(by, str) or not by.strip():
        why.append("looked_by is not a name")
    looked = utc(answer.get("looked_at"))
    if looked is None:
        why.append(f"looked_at {answer.get('looked_at')!r} is not an ISO time")
    line = answer.get("data_transfer_line")
    if not isinstance(line, bool):
        why.append(f"data_transfer_line {line!r} is not true or false")
    if checked is None:
        why.append("the report's C18 records no checked_at")
    return why, looked, checked


def judge_look(
    item: dict[str, Any], answer: dict[str, Any], now: dt.datetime
) -> tuple[str, list[str]]:
    """The look's outcome (D8, §9 Q17), with the reasons, in this order:

    - "refused": the answer is incomplete or ill-typed, or lists an hour that starts
      after the look (a date picker's range, not a row the page showed);
    - "not made yet": the look is not between the session's C18 and now;
    - "fail": the look saw a data-transfer line; or the page's Total for an hour RunPod
      billed the window's pods in is above RunPod's bill for that hour (every pod) by more
      than $0.001: a charge the bill does not explain;
    - "not made yet": the look was before the money half settled (`not_before`); an hour
      RunPod billed the window's pods in is not among the listed rows, or its Total is
      below the bill by more than $0.001 (the page has not shown it in full yet);
    - "pass": every such hour listed, each Total within $0.001 of the bill.

    Only "pass" and "fail" decide; "not made yet" and "refused" decide nothing, and a
    later look may be made."""
    need = (item.get("numbers") or {}).get("look_needed") or {}
    not_before = utc(need.get("not_before"))
    hours = need.get("hours")
    if not_before is None or not isinstance(hours, dict):
        return "refused", ["the report's C18 records no hours or time to look at"]
    bills: dict[dt.datetime, Decimal] = {}
    for h, text in hours.items():
        hour, bill = utc(h), money(text)
        if hour is None or bill is None:
            return "refused", [f"the report's look_needed hour {h!r}: {text!r} is unreadable"]
        bills[hour] = bill
    why, looked, checked = _common(item, answer, LOOK_KEYS)
    rows: dict[dt.datetime, Decimal] = {}
    listed = answer.get("hour_rows")
    if not isinstance(listed, dict):
        why.append(f"hour_rows {listed!r} is not an object")
    else:
        for key, value in listed.items():
            hour, amount = utc(key), shown_money(value)
            if hour is None or amount is None or hour != floor_hour(hour):
                why.append(f"hour_rows {key!r}: {value!r} is not a UTC hour and an amount")
            else:
                rows[hour] = amount
    if not why and looked is not None:
        future = sorted(h.isoformat() for h in rows if h >= looked)
        if future:
            why.append(
                f"hour_rows lists hours that start after the look ({future}): not rows the"
                " page showed"
            )
    if why:
        return "refused", why
    assert looked is not None and checked is not None
    if looked < checked or looked > now:
        return "not made yet", [
            f"looked_at {looked.isoformat()} is not between the session's C18"
            f" ({checked.isoformat()}) and now ({now.isoformat()})"
        ]
    if answer["data_transfer_line"]:
        return "fail", ["the billing page shows a data-transfer line"]
    above = [
        f"{h.isoformat()}: the page ${rows[h]}, RunPod's bill ${bills[h]}"
        for h in sorted(bills)
        if h in rows and rows[h] - bills[h] > PAGE_USD
    ]
    if above:
        return "fail", [
            f"the page's hourly Total is above RunPod's per-pod bill by more than ${PAGE_USD}"
            f" ({'; '.join(above)}): a charge the bill does not explain"
        ]
    if looked < not_before:
        return "not made yet", [
            f"looked_at {looked.isoformat()} is before the money half settled"
            f" ({not_before.isoformat()})"
        ]
    missing = sorted(h.isoformat() for h in bills if h not in rows)
    if missing:
        return "not made yet", [f"the page did not list the billed hours {missing}"]
    below = [
        f"{h.isoformat()}: the page ${rows[h]}, RunPod's bill ${bills[h]}"
        for h in sorted(bills)
        if bills[h] - rows[h] > PAGE_USD
    ]
    if below:
        return "not made yet", [
            f"the page's hourly Total is below RunPod's per-pod bill by more than ${PAGE_USD}"
            f" ({'; '.join(below)}): the page has not shown those hours in full yet"
        ]
    return "pass", []


def balance_unchanged(shown: Decimal, settled_balance: Decimal) -> bool:
    """The balance the page shows equals the settled balance to the digits it shows: the
    settled balance is within half a unit of the last digit shown (the page rounds: it
    showed $47.56 for 47.5586753462 on 2026-12-09, so it does not cut)."""
    exponent = shown.as_tuple().exponent
    assert isinstance(exponent, int)
    half = Decimal(1).scaleb(exponent) / 2
    return abs(settled_balance - shown) <= half


def judge_late(
    item: dict[str, Any], answer: dict[str, Any], now: dt.datetime
) -> tuple[str, list[str]]:
    """M4's late re-read (D8, §9 Q17), with the reasons, in this order:

    - "refused": the answer is incomplete or ill-typed (the balance must be given to the
      cent at least, as the page shows it);
    - "not made yet": not between the teardown's C18 and now;
    - "fail": a data-transfer line, a Global Volumes amount in M4's window, or a balance
      that differs from the money step's settled balance at the digits the page shows: a
      charge (or a change) after the teardown;
    - "not made yet": made before `late_needed.not_before` (25 h after the last pod);
    - "pass"."""
    late = (item.get("numbers") or {}).get("late_needed") or {}
    not_before = utc(late.get("not_before"))
    settled_balance = money(late.get("balance_usd"))
    if not_before is None or settled_balance is None:
        return "refused", ["the report's C18 records no late re-read to make"]
    why, looked, checked = _common(item, answer, LATE_KEYS)
    volumes = shown_money(answer.get("global_volumes_usd"))
    shown = shown_money(answer.get("balance_shown"))
    if "global_volumes_usd" in answer and volumes is None:
        why.append(f"global_volumes_usd {answer.get('global_volumes_usd')!r} is not an amount")
    if "balance_shown" in answer:
        exponent = None if shown is None else shown.as_tuple().exponent
        if shown is None or not isinstance(exponent, int) or exponent > -2:
            why.append(
                f"balance_shown {answer.get('balance_shown')!r} is not the balance to the"
                " cent as the page shows it"
            )
    if why:
        return "refused", why
    assert looked is not None and checked is not None
    assert volumes is not None and shown is not None
    if looked < checked or looked > now:
        return "not made yet", [
            f"looked_at {looked.isoformat()} is not between the teardown's C18"
            f" ({checked.isoformat()}) and now ({now.isoformat()})"
        ]
    charges = []
    if answer["data_transfer_line"]:
        charges.append("a data-transfer line")
    if volumes != 0:
        charges.append(f"Global Volumes ${volumes} in M4's window")
    if not balance_unchanged(shown, settled_balance):
        charges.append(
            f"the balance ${shown}, not the money step's settled ${settled_balance} at the"
            " digits the page shows"
        )
    if charges:
        return "fail", [f"the late re-read shows {'; '.join(charges)}"]
    if looked < not_before:
        return "not made yet", [
            f"looked_at {looked.isoformat()} is before {not_before.isoformat()} (25 h after"
            " M4's last pod): Global Volumes may not be billed yet"
        ]
    return "pass", []


def _passed(entries: Any) -> bool:
    return any(isinstance(e, dict) and e.get("outcome") == "pass" for e in entries or [])


def apply_look(
    doc: dict[str, Any], answer: dict[str, Any], now: dt.datetime, kind: str = "look"
) -> str:
    """Write a look of `kind` into the report `doc` (in place): every look is kept under
    C18's `looks` (the late re-read under `late_reads`). "fail" sets C18 FAIL. "pass" sets
    it PASS, for the teardown only once both a look and the late re-read passed. "not
    made yet" and "refused" leave it PENDING. Recomputes the report's `passed`,
    `complete`, `not_run`, `pending` and `missing` from its items. Returns the outcome."""
    item = pending_item(doc, kind)
    if kind == "late":
        outcome, why = judge_late(item, answer, now)
    else:
        outcome, why = judge_look(item, answer, now)
    numbers = item.setdefault("numbers", {})
    key = "late_reads" if kind == "late" else "looks"
    numbers.setdefault(key, []).append(
        {"judged_at": now.isoformat(), "outcome": outcome, "why": why, "answer": answer}
    )
    notes = item.setdefault("notes", [])
    notes.append(
        f"{'late re-read' if kind == 'late' else 'look'} judged {now.isoformat()}: {outcome}"
        + (f": {'; '.join(why)}" if why else "")
    )
    if outcome == "fail":
        item["status"] = "FAIL"
    elif outcome == "pass":
        both = _passed(numbers.get("looks")) and _passed(numbers.get("late_reads"))
        if doc.get("phase") != "teardown" or both:
            item["status"] = "PASS"
        else:
            left = "M4's late re-read" if kind == "look" else "the console look"
            notes.append(f"C18 stays {PENDING}: {left} has not passed yet")
    judged = M4Report.judged(doc)
    doc.update(
        passed=judged.passed,
        complete=judged.complete,
        not_run=judged.not_run,
        pending=judged.pending,
        missing=judged.missing,
    )
    return outcome


def late_problems(numbers: dict[str, Any]) -> list[str]:
    """For `verdict` (D8, §9 Q17): the teardown's C18 holds the money step's record and a
    passed late re-read made at least 25 h after M4's last pod was gone. Each problem
    makes M4 incomplete, never passed."""
    out: list[str] = []
    step = numbers.get("money_step")
    if not isinstance(step, dict) or step.get("file") != MONEY_FILE:
        out.append(f"m4-teardown.json: its C18 holds no money step ({MONEY_FILE}, §9 Q17)")
    late = numbers.get("late_needed") or {}
    not_before, gone = utc(late.get("not_before")), utc(late.get("last_pod_gone_at"))
    if not_before is None or gone is None or not_before - gone < LATE_AFTER:
        out.append("m4-teardown.json: its C18 records no late re-read 25 h after the last pod")
        return out
    good = []
    for e in numbers.get("late_reads") or []:
        if not isinstance(e, dict) or e.get("outcome") != "pass":
            continue
        looked = utc((e.get("answer") or {}).get("looked_at"))
        if looked is not None and looked >= not_before:
            good.append(e)
    if not good:
        out.append(
            "m4-teardown.json: no passed late re-read made from"
            f" {not_before.isoformat()} on (`c18-look --phase teardown --kind late`, §9 Q17)"
        )
    return out


def wait_look(ctx_clock: Any, path: Any, prompt: str, timeout_s: float) -> dict[str, Any] | None:
    """The look's MANUAL step, as `SessionCtx.manual` runs one: a stale answer deleted,
    the prompt printed, the file polled every 2 s up to `timeout_s`; None on a timeout."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    say(f"   MANUAL {path.stem}: {prompt}")
    say(f"   answer by writing a JSON object to {path} (waiting up to {timeout_s:.0f} s)")
    t0 = ctx_clock.monotonic()
    while True:
        if path.is_file():
            try:
                got = json.loads(path.read_text())
            except json.JSONDecodeError:
                got = None
            if isinstance(got, dict):
                path.unlink()
                return got
        if ctx_clock.monotonic() - t0 >= timeout_s:
            return None
        ctx_clock.sleep(2)
