"""M4's C18, "Teardown verified" (docs/phase1-m4-spec.md §4 C18, §9 Q14), and C0's
settled balance (§4 C0).

C18 has four halves, and passes only when all four are clean:

1. **Automated** (as before): no live `serving_pods` row, every terminated row marked,
   RunPod lists no pod and no lease record is left (in mode m3 the newest earlier C18
   that saw both empty after the last pod ended), and in the teardown the box in mode m3.
2. **MANUAL** (the operator, at the stop, 300 s): network volumes, the serving reaper's
   dry run, the P1a and P1b alarms.
3. **Money** (the user's D4, D5, D6, 2026-12-09): the driver reads the serving balance and
   RunPod's per-pod bill itself (`m4_billing_ops`, in the poolmgr container) until they
   agree: the balance's drop over the window equals RunPod's GPU + disk + CPU bill for the
   window's pods within $0.0001 ("settled": two separate RunPod pipelines agreeing; a
   spend rate of 0 or equal repeated reads are not settlement). It reads every minute, for
   at most 2 h after the window's last pod is gone; a read after that never counts, and
   still unsettled then is a FAIL. On the
   settled balance: over-count (the driver's accrual above the drop) at most max($0.05,
   2% of the spend), under-count (the drop above the accrual) at most max($0.005, 0.5%).
   A pod RunPod billed in the window that no `serving_pods` row holds fails too. The
   `earlier_session_lag` line items are retired: every session's C0 reads a settled
   balance (C0 refuses otherwise), so no earlier session's charge can land in a window.
4. **The console look** (the user's D7, "when the page shows the session's UTC day"):
   someone looks at the serving account's billing page for a data-transfer line once it
   can show the window's UTC days whole (the last one ended, plus the page's stated hour
   of lag), and quotes the page's hourly Total for each hour RunPod billed the window's
   pods in, which must match RunPod's per-pod bill for that hour within $0.001 (the
   proof that the look saw those rows). The page cannot show them at the session's end,
   so the session ends with C18 `PENDING` (never a pass: the report is incomplete, exit
   4, and nothing downstream takes it as passed), and `loom-m4-acceptance c18-look
   --phase <phase>` takes the look's answer later and writes the verdict: PASS with no
   data-transfer line, FAIL with one; any other look ("not made", "mismatch", "refused")
   leaves C18 `PENDING`.

The teardown (`loom-m4-acceptance teardown`) runs C18 over all of M4 (from the balance
`m4-start.json` records). It runs in mode m3, where the poolmgr container holds no RunPod
key: the money half cannot be read there, and C18 is then NOT RUN, naming that check (how
the teardown reads it is the user's choice, §9 Q14).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from loom_devstack.acceptance import AcceptanceError, ItemResult, check, say
from loom_devstack.m4_items_pod import parse_time, pod_ops, probe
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
# §4 C18, §9 Q14 (D6): settled = the balance drop equals RunPod's per-pod bill within this.
IDENTITY_USD = Decimal("0.0001")
# D6: read until settled, at most this long after the window's last pod is gone.
SETTLE_BOUND_S = 7200.0
BILLING_POLL_S = 60.0
# D4: the driver's accrual above the settled drop (over-count) at most max($0.05, 2%).
OVER_USD, OVER_SHARE = Decimal("0.05"), Decimal("0.02")
# D5: the settled drop above the accrual (under-count) at most max($0.005, 0.5%).
UNDER_USD, UNDER_SHARE = Decimal("0.005"), Decimal("0.005")
AMOUNTS = ("gpuAmount", "diskAmount", "cpuAmount")
LOOK = "c18-look"  # the MANUAL name of the later look (manual/<phase>-c18-look.json)
LOOK_KEYS = (
    "looked_by",
    "looked_at",
    "shown_from",
    "shown_to",
    "hour_totals",
    "data_transfer_line",
)
# The billing page says "Billing data is 1 hour behind": a look shows a UTC day whole only
# this long after the day has ended.
LOOK_LAG = dt.timedelta(hours=1)
# The page shows amounts to $0.001; a quoted hour's Total must equal RunPod's per-pod
# bill for that hour within one unit of that last digit (it may round or cut).
PAGE_USD = Decimal("0.001")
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


def floor_day(t: dt.datetime) -> dt.datetime:
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


def ceil_day(t: dt.datetime) -> dt.datetime:
    f = floor_day(t)
    return f if f == t else f + dt.timedelta(days=1)


def money(value: Any) -> Decimal | None:
    """A RunPod amount (its exact text, or an int) as a finite Decimal; None otherwise."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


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
    # Every pod's GPU + disk + CPU bill per UTC hour start, for the hours in which the
    # window's pods were billed (what the billing page's hourly Total should show).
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
    pod_hours: set[dt.datetime] = set()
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
            pod_hours.add(start)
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
        hour_totals={h: every_hour[h] for h in sorted(pod_hours)},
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


def last_gone_at(rows: Sequence[PodRow], since: dt.datetime, now: dt.datetime) -> dt.datetime:
    """When the window's last pod was gone: the latest `terminated_at` of the rows created
    in it (C18 has already checked that none is live); `now` when it created none."""
    ends = [r.terminated_at for r in rows if r.created_at >= since and r.terminated_at]
    return max(ends, default=now)


# ---------------------------------------------------------------------------- C0


def c0_balance(
    ctx: SessionCtx, res: ItemResult, baseline: tuple[Decimal, dt.datetime] | None
) -> Decimal:
    """C0's settled balance (§4 C0, rule 6 of §9 Q14). With M4's baseline (`m4-start.json`,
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
    terminated by then), else the first create; for the teardown command, M4's start."""
    if ctx.phase == "teardown":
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


def earlier_evidence(ctx: SessionCtx, after: dt.datetime | None) -> dict[str, Any] | None:
    """In mode m3 the poolmgr container holds neither the RunPod key nor the lease
    writer's credentials (deploy.py, `m4_secrets`): the newest earlier C18 (the teardown
    run before the switch, else a session's) that saw RunPod's pods and the lease prefix
    empty, checked after the last row ended."""
    best: dict[str, Any] | None = None
    for name in ("m4-teardown.json", "m4-70b.json", "m4-8b.json"):
        path = ctx.acceptance_dir / name
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for item in doc.get("items") or []:
            if item.get("item") != "c18":
                continue
            n = item.get("numbers") or {}
            checked = parse_time(n.get("checked_at"))
            if checked is None or n.get("runpod_pods") != [] or n.get("lease_keys") != []:
                continue
            if after is not None and checked < after:
                continue
            if best is None or checked > best["checked"]:
                best = {"file": name, "checked": checked}
    if best is None:
        return None
    return {"file": best["file"], "checked_at": best["checked"].isoformat()}


def manual_half(ctx: SessionCtx, res: ItemResult, spend: int) -> None:
    since = (
        " since M4's first paid C0 (m4-start.json)"
        if ctx.phase == "teardown"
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
            " data-transfer look is `c18-look`; line items are retired, §9 Q14)"
        )
    check(not problems, "C18 MANUAL: " + "; ".join(problems))


def money_window(ctx: SessionCtx, res: ItemResult) -> tuple[Decimal, dt.datetime]:
    """(the balance at the window's start, the start): this session's C0, whose balance
    must be a settled read (§9 Q14 rule 6), or for the teardown M4's baseline."""
    if ctx.phase == "teardown":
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
            "this session's C0 balance was not a settled read (§9 Q14): the window's base"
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
    Records under `money` every read, each distinct answer whole, and the verdict."""
    base, since = money_window(ctx, res)
    record: dict[str, Any] = {}
    res.numbers["money"] = record
    pods, known = window_pods(rows, since)
    gone = last_gone_at(rows, since, ctx.clock.now())
    read = settle(
        ctx,
        record,
        base=base,
        since=since,
        pods=pods,
        known=known,
        last_gone=gone,
        bound=True,
        on_signal="a signal stopped C18's wait for a settled balance: this session's money"
        " check was not made and its report stays incomplete; no later command makes it"
        " (`teardown` checks M4's whole window, and in mode m3 cannot read the balance,"
        " spec §9 Q14)",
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
            " (§9 Q14, D6)"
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
    res.numbers["look_needed"] = look_needed(read, since, gone)


def look_needed(read: BillingRead, since: dt.datetime, gone: dt.datetime) -> dict[str, Any]:
    """What the console look must show (D7: "when the page shows the session's UTC day"):
    every UTC day holding an hour in which RunPod billed the window's pods (none billed:
    the days from the window's start to its last pod's end), whole; so it can be made
    only once the last of those days has ended and the page's stated hour of lag has
    passed, and not before the money half settled. `hours`: RunPod's bill per UTC hour
    (every pod) for the hours the window's pods were billed in, which the look quotes
    from the page's hourly Total, proving it saw those rows."""
    first = read.hours[0] if read.hours else since
    last = read.hours[1] if read.hours else gone
    need_from, need_to = floor_day(first), ceil_day(last)
    earliest = max(need_to + LOOK_LAG, read.at)
    return {
        "from": need_from.isoformat(),
        "to": need_to.isoformat(),
        "not_before": earliest.isoformat(),
        "hours": {h.isoformat(): str(a) for h, a in read.hour_totals.items()},
    }


def c18(ctx: SessionCtx, res: ItemResult) -> None:
    """C18: teardown verified. The driver has already run `ctx.stop_and_wait` (its result
    is `ctx.report.stopping`); `ctx.stopping` is True, so `checkpoint` never raises.
    Also the body of `loom-m4-acceptance teardown` (`ctx.phase == "teardown"`). Ends
    PENDING (`Pending`) when everything the session can check passed: the console look
    (`c18-look`) decides."""
    now = ctx.clock.now()
    stopping = ctx.report.stopping or {}
    rows = ctx.rows()
    live = [r for r in rows if r.live]
    unmarked = [r for r in rows if not r.live and (r.terminated_at is None or not r.terminated_by)]
    spend = spend_micros(rows, session_since(ctx), now)
    flags = pod_ops(ctx, "preflight")
    mock = bool(flags.get("mock_backend"))
    paid = ctx.phase in ("8b", "70b")
    res.numbers.update(
        checked_at=now.isoformat(),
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
    if ctx.rehearsal:
        res.notes.append(
            "rehearsal (mock backend): no RunPod list, lease prefix, MANUAL, money or look half"
        )
    elif flags.get("p6_runpod_key"):
        pods, waited = wait_empty(ctx, lambda: pod_ops(ctx, "list-pods"), lambda v: v == [])
        res.numbers.update(runpod_pods=pods, runpod_settled_after_s=waited)
        if pods:
            problems.append(f"RunPod still lists pods: {pods}")
    else:
        res.numbers["runpod_pods"] = None
        if paid:
            problems.append("no RunPod key in the poolmgr container: RunPod's pods not listed")
    if not ctx.rehearsal:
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
            if paid:
                problems.append("no lease bucket in the poolmgr container: prefix not listed")
    if ctx.phase == "teardown":
        if not mock:
            problems.append(
                "the box is not in mode m3 yet: run `loom-deploy apply --serving m3`, then "
                "`loom-m4-acceptance teardown` again (this run checked RunPod and the lease "
                "prefix; that one checks the mode)"
            )
        if res.numbers.get("runpod_pods") is None or res.numbers.get("lease_keys") is None:
            ended = max((r.terminated_at for r in rows if r.terminated_at), default=None)
            ev = earlier_evidence(ctx, ended)
            res.numbers["earlier_c18"] = ev
            if ev is None:
                problems.append(
                    "mode m3 cannot list RunPod's pods or the lease prefix, and no earlier C18 "
                    "(m4-teardown.json, m4-70b.json, m4-8b.json) saw both empty after the last "
                    "pod ended"
                )
            else:
                res.notes.append(
                    "RunPod's pods and the lease prefix: empty in "
                    f"{ev['file']} at {ev['checked_at']}"
                )
    check(not problems, "; ".join(problems))
    if ctx.rehearsal:
        return
    manual_half(ctx, res, spend)
    if not flags.get("p6_runpod_key"):
        raise NotRun(
            "C18's money check was not made: the poolmgr container holds no RunPod key"
            f" (serving mode {res.numbers['serving_mode']}), so the driver cannot read the"
            " serving balance or RunPod's per-pod bill (§4 C18; how the teardown reads them"
            " is the user's choice, spec §9 Q14)"
        )
    money_half(ctx, res, rows, spend)
    need = res.numbers["look_needed"]
    raise Pending(
        "C18 waits for the console look: not before"
        f" {need['not_before']}, when the serving account's billing page can show the whole"
        f" UTC days {need['from']} to {need['to']}, look for a data-transfer line and run"
        f" `loom-m4-acceptance c18-look --phase {ctx.phase}`"
    )


# ---------------------------------------------------------------------------- the look


LOOK_PROMPT = (
    "C18's console look (§4 C18, §9 Q14): on the serving account's RunPod billing page"
    " (Billing explorer), not before {not_before}, the whole UTC days {need_from} to"
    " {need_to}. Answer"
    ' {{"looked_by": "<who looked>", "looked_at": "<UTC time of the look>",'
    ' "shown_from": "<UTC start of the first row the page listed>",'
    ' "shown_to": "<UTC end of the last row the page listed>",'
    ' "hour_totals": {{"<UTC hour start>": "<that hour\'s Total on the Hourly Summary, as'
    ' shown>", ...}}, "data_transfer_line": <true|false>, "note": "<what the page showed>"}}.'
    " shown_from and shown_to are the rows the page listed (Daily: UTC days), never the"
    " date picker's range. hour_totals: every one of these UTC hours, {hours} (the page"
    " labels hours in local time). A look before that time, a page that did not list all"
    " of those days, or Totals that differ from RunPod's per-pod bill is no look: C18"
    " stays PENDING."
)


class LookRefused(AcceptanceError):
    """The report cannot take a look: no C18, or a C18 that is not PENDING."""


def c18_item(doc: dict[str, Any]) -> dict[str, Any]:
    for item in doc.get("items") or []:
        if isinstance(item, dict) and item.get("item") == "c18":
            return item
    raise LookRefused("the report has no C18")


def look_prompt(doc: dict[str, Any]) -> str:
    item = c18_item(doc)
    if item.get("status") != PENDING:
        raise LookRefused(f"C18 is {item.get('status')}, not {PENDING}: a look cannot change it")
    need = (item.get("numbers") or {}).get("look_needed") or {}
    hours = need.get("hours") or {}
    return LOOK_PROMPT.format(
        not_before=need.get("not_before"),
        need_from=need.get("from"),
        need_to=need.get("to"),
        hours=", ".join(sorted(hours)) if hours else "none (RunPod billed no hour: answer {})",
    )


def judge_look(
    item: dict[str, Any], answer: dict[str, Any], now: dt.datetime
) -> tuple[str, list[str]]:
    """The look's outcome, with the reasons, in this order:

    - "refused": the answer is incomplete or ill-typed;
    - "not made": the look is not between the session's C18 and now;
    - "fail": the look saw a data-transfer line (made after C18, early or not);
    - "not made": the look was before `look_needed.not_before` (the window's last UTC day
      ended, plus the page's hour of lag, and the money half settled); the rows it gives
      end after the look (a date picker's range, not rows the page could list); they do
      not cover the window's whole UTC days; or it does not quote the Total of every hour
      RunPod billed the window's pods in;
    - "mismatch": a quoted hourly Total differs from RunPod's per-pod bill for that hour
      (every pod) by more than $0.001: an unexplained charge or a misread, never a pass;
    - "pass".

    Only "pass" and "fail" decide C18; the others leave it PENDING."""
    n = item.get("numbers") or {}
    need = n.get("look_needed") or {}
    need_from, need_to = utc(need.get("from")), utc(need.get("to"))
    not_before = utc(need.get("not_before"))
    need_hours = need.get("hours")
    checked = utc(n.get("checked_at"))
    why: list[str] = []
    if (
        need_from is None
        or need_to is None
        or not_before is None
        or checked is None
        or not isinstance(need_hours, dict)
    ):
        return "refused", ["the report's C18 records no days, hours or time to look at"]
    missing = [k for k in LOOK_KEYS if k not in answer]
    if missing:
        return "refused", [f"the answer lacks {missing}"]
    by = answer.get("looked_by")
    if not isinstance(by, str) or not by.strip():
        why.append("looked_by is not a name")
    looked = utc(answer.get("looked_at"))
    shown_from, shown_to = utc(answer.get("shown_from")), utc(answer.get("shown_to"))
    for key, value in (("looked_at", looked), ("shown_from", shown_from), ("shown_to", shown_to)):
        if value is None:
            why.append(f"{key} {answer.get(key)!r} is not an ISO time")
    line = answer.get("data_transfer_line")
    if not isinstance(line, bool):
        why.append(f"data_transfer_line {line!r} is not true or false")
    quoted: dict[dt.datetime, Decimal] = {}
    totals = answer.get("hour_totals")
    if not isinstance(totals, dict):
        why.append(f"hour_totals {totals!r} is not an object")
    else:
        for key, value in totals.items():
            hour, amount = utc(key), money(value)
            if hour is None or amount is None:
                why.append(f"hour_totals {key!r}: {value!r} is not a UTC hour and an amount")
            else:
                quoted[hour] = amount
    if why:
        return "refused", why
    assert looked is not None and shown_from is not None and shown_to is not None
    if looked < checked or looked > now:
        return "not made", [
            f"looked_at {looked.isoformat()} is not between the session's C18"
            f" ({checked.isoformat()}) and now ({now.isoformat()})"
        ]
    if line:  # a data-transfer line seen in the window's days fails C18, early or not
        return "fail", ["the billing page shows a data-transfer line in the window's days"]
    if looked < not_before:
        return "not made", [
            f"looked_at {looked.isoformat()} is before {not_before.isoformat()}: the page"
            " cannot yet show the window's last UTC day whole (the day's end plus the"
            " page's hour of lag, and not before the money half settled)"
        ]
    if shown_to > looked:
        return "not made", [
            f"shown_to {shown_to.isoformat()} is after the look ({looked.isoformat()}): the"
            " page cannot list rows that have not happened (a date picker's range is not"
            " what the page showed)"
        ]
    if shown_from > need_from or shown_to < need_to:
        return "not made", [
            f"the page listed {shown_from.isoformat()} to {shown_to.isoformat()}, not all of"
            f" the window's UTC days {need_from.isoformat()} to {need_to.isoformat()}"
        ]
    lacking = sorted(h for h in need_hours if utc(h) not in quoted)
    if lacking:
        return "not made", [f"hour_totals does not quote the window's billed hours {lacking}"]
    off = []
    for h, text in sorted(need_hours.items()):
        hour, billed = utc(h), money(text)
        assert hour is not None
        if billed is None or abs(quoted[hour] - billed) > PAGE_USD:
            off.append(f"{h}: the page ${quoted[hour]}, RunPod's per-pod bill ${text}")
    if off:
        return "mismatch", [
            f"hourly Totals differ from RunPod's per-pod bill by more than ${PAGE_USD} ("
            + "; ".join(off)
            + "): an unexplained charge or a misread; C18 cannot pass while they differ"
        ]
    return "pass", []


def apply_look(doc: dict[str, Any], answer: dict[str, Any], now: dt.datetime) -> str:
    """Write the look into the report `doc` (in place): every look is kept under C18's
    `looks`; "pass" and "fail" set C18's status, "not made", "mismatch" and "refused" leave it
    PENDING. Recomputes the report's `passed`, `complete`, `not_run`, `pending` and
    `missing` from its items. Returns the outcome."""
    item = c18_item(doc)
    if item.get("status") != PENDING:
        raise LookRefused(f"C18 is {item.get('status')}, not {PENDING}: a look cannot change it")
    outcome, why = judge_look(item, answer, now)
    numbers = item.setdefault("numbers", {})
    numbers.setdefault("looks", []).append(
        {"judged_at": now.isoformat(), "outcome": outcome, "why": why, "answer": answer}
    )
    notes = item.setdefault("notes", [])
    notes.append(
        f"look judged {now.isoformat()}: {outcome}" + (f": {'; '.join(why)}" if why else "")
    )
    if outcome == "pass":
        item["status"] = "PASS"
    elif outcome == "fail":
        item["status"] = "FAIL"
    judged = M4Report.judged(doc)
    doc.update(
        passed=judged.passed,
        complete=judged.complete,
        not_run=judged.not_run,
        pending=judged.pending,
        missing=judged.missing,
    )
    return outcome


def wait_look(ctx_clock: Any, path: Any, prompt: str, timeout_s: float) -> dict[str, Any] | None:
    """The look's MANUAL step, as `SessionCtx.manual` runs one: a stale answer deleted,
    the prompt printed, the file polled every 2 s up to `timeout_s`; None on a timeout."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    say(f"   MANUAL {LOOK}: {prompt}")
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
