"""M4's C18 and C0's settled balance (docs/phase1-m4-spec.md §4 C0 and C18, §9 Q16 and
Q17: the user's D4-D9 of 2026-12-09), on the driver kit's fakes; nothing waits (the fake
clock moves only when slept on) and nothing calls RunPod.

- the rule's pure parts: reading RunPod's answer, "settled" (the balance's drop equals
  RunPod's per-pod bill within $0.0001), the over- and under-count limits;
- the rule on the stored data of the 8B session of 2026-12-09 (release 24324b4), its
  teardown and M4 through 2026-12-05 (numbers copied from the evidence files named beside
  them);
- C18 as an item: the automated and MANUAL halves, the money half's wait, PENDING until
  the look;
- the teardown (D9): `teardown-money` in an M4 mode, then `teardown` in mode m3 taking its
  record;
- the look (D8) and M4's late re-read (`c18-look`): their judgement and the report they
  rewrite;
- what reads a report: PENDING is incomplete everywhere, never a pass;
- C0's settled balance.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_c18_kit import FakeBilling, answer, record
from devstack_m4_driver_kit import PRICE_8B, T0, Kit, answer_manual, make_ctx

from loom_devstack import deploy
from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_c18 as c18m
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import (
    PENDING,
    M4Report,
    M4Start,
    NotRun,
    Pending,
    PodRow,
    SessionCtx,
)

D = Decimal
GOOD_FLAGS = {
    "p6_runpod_key": True,
    "p10_lease_bucket": True,
    "mock_backend": False,
    "serving_yaml": "/etc/loom/serving/serving.yaml",
}
GOOD_MANUAL = {
    "volumes": 0,
    "reaper_error": False,
    "reaper_targets": 0,
    "p1a_ok": True,
    "p1b_ok": True,
}


def at(seconds: float) -> dt.datetime:
    return T0 + dt.timedelta(seconds=seconds)


def box(k: Kit, **flags: Any) -> dict[str, Any]:
    f = {**GOOD_FLAGS, **flags}
    k.runner.scripts["preflight"] = lambda a, s: json.dumps(f)
    k.runner.scripts["list-pods"] = lambda a, s: "[]"
    k.runner.scripts["lease-prefix"] = lambda a, s: json.dumps({"available": True, "keys": []})
    return f


def session(
    tmp_path: Path, *, phase: str = "8b", base: str = "20.00", run_s: float = 3590, **flags: Any
) -> tuple[SessionCtx, Kit, FakeBilling]:
    """A session whose C0 at T0 read a settled balance `base`, one pod from T0 + 10 s for
    `run_s`, then the driver's stop. Billing answers `base` and no record until a test
    says otherwise."""
    ctx, k = make_ctx(tmp_path, phase=phase)
    box(k, **flags)
    ctx.windows["c0"] = (T0, T0)
    ctx.results["c0"] = ItemResult(
        "c0", "c0", numbers={"balance_usd": base, "balance_read": {"settled": True}}
    )
    k.platform.add_row("pod1", created_at=at(10), ready=True)
    k.clock.sleep(10 + run_s)
    ctx.report.stopping = ctx.stop_and_wait("end")
    return ctx, k, FakeBilling(k, balance=base)


def spend_of(ctx: SessionCtx) -> D:
    micros = c18m.spend_micros(ctx.rows(), T0, ctx.clock.now())
    return D(micros) / 1_000_000


def run_c18(ctx: SessionCtx, k: Kit, manual: dict[str, Any] | None = GOOD_MANUAL) -> ItemResult:
    if manual is not None:
        answer_manual(ctx, k.clock, "c18", manual, at=k.clock.t + 5)
    res = ItemResult("c18", "Teardown verified")
    try:
        c18m.c18(ctx, res)
    except Pending as e:
        res.status = PENDING
        res.notes.append(str(e))
    except NotRun as e:
        res.status = "NOT RUN"
        res.notes.append(str(e))
    except AcceptanceError as e:
        res.status = "FAIL"
        res.notes.append(str(e))
    return res


# ---------------------------------------------------------------------------- the rule


def test_parse_read_bills_the_windows_pods_only_and_names_unknown_ones() -> None:
    raw = answer(
        "10.0",
        [
            record("pod1", at(0), gpu="1.0", disk="0.01"),
            record("pod1", at(3600), gpu="0.5", cpu=0),
            record("old", at(-86400), gpu="9.0"),  # an earlier session's pod
            record("stray", at(0), gpu="0.2"),  # no serving_pods row holds it
        ],
    )
    got = c18m.parse_read(raw, at=at(0), pods={"pod1"}, known={"pod1", "old"}, since=T0)
    assert got.problems == [] and got.balance == D("10.0")
    assert got.billed == D("1.51") and got.per_pod == {"pod1": D("1.51")}
    assert got.unknown == {"stray": D("0.2")}
    assert got.hours == (at(0), at(7200))


def test_the_look_needs_only_hours_with_an_amount_for_the_windows_pods() -> None:
    """D8: "every hour for which RunPod's own per-pod billing records hold an amount for
    the session's pods"; the bill quoted for such an hour is every pod's."""
    raw = answer(
        "10.0",
        [
            record("pod1", at(0), gpu="1.0"),
            record("other", at(0), gpu="0.25"),  # another pod in the same hour
            record("pod1", at(3600), gpu="0"),  # a record with no amount
            record("other", at(7200), gpu="0.5"),  # no record of the window's pods
        ],
    )
    got = c18m.parse_read(raw, at=at(0), pods={"pod1"}, known={"pod1", "other"}, since=T0)
    assert got.hour_totals == {at(0): D("1.25")}


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (answer(None, []), "no balance"),
        (answer("1", [record("pod1", T0, gpu="1")], count=2), "a partial list"),
        (answer("1", [], starts=at(60)), "after the window's start"),
        (answer("1", [{**record("pod1", T0, gpu="1"), "cpuAmount": None}]), "one of"),
        (answer("1", [{"startTime": "x"}]), "without its pod id"),
    ],
)
def test_parse_read_never_takes_an_incomplete_bill(raw: dict[str, Any], why: str) -> None:
    got = c18m.parse_read(raw, at=T0, pods={"pod1"}, known={"pod1"}, since=T0)
    assert any(why in p for p in got.problems), got.problems
    assert not c18m.settled(D("1"), got)


@pytest.mark.parametrize(
    ("balance", "ok"),
    [("18.8301", True), ("18.8299", True), ("18.83011", False), ("18.8298", False)],
)
def test_settled_means_the_drop_equals_the_bill_within_a_hundredth_of_a_cent(
    balance: str, ok: bool
) -> None:
    raw = answer(balance, [record("pod1", T0, gpu="1.17")])
    read = c18m.parse_read(raw, at=T0, pods={"pod1"}, known={"pod1"}, since=T0)
    assert c18m.settled(D("20.00"), read) is ok


@pytest.mark.parametrize(
    ("spend", "drop", "why"),
    [
        (1_000_000, D("0.95"), None),  # over-count exactly $0.05
        (1_000_000, D("0.949999"), "more than RunPod charged"),
        (5_000_000, D("4.90"), None),  # 2% of $5 is $0.10
        (5_000_000, D("4.899999"), "more than RunPod charged"),
        (1_000_000, D("1.005"), None),  # under-count exactly $0.005
        (1_000_000, D("1.005001"), "more than the driver counted"),
        (2_000_000, D("2.01"), None),  # 0.5% of $2 is $0.01
        (2_000_000, D("2.010001"), "more than the driver counted"),
    ],
)
def test_the_over_and_under_count_limits(spend: int, drop: D, why: str | None) -> None:
    problems, numbers = c18m.money_problems(spend, drop)
    if why is None:
        assert problems == []
    else:
        assert len(problems) == 1 and why in problems[0]
    assert set(numbers) >= {"over_count_limit_usd", "under_count_limit_usd"}


# ---------------------------------------------------------------------------- the stored data

# evidence/8b-1/balance-*.txt (C:/Users/Arul/tools/m4ops/m4-24324b4, read 2026-12-09):
# GraphQL clientBalance and the /v2/billing/pods totals. balance.sh cut each body at 800
# characters, so the session's two pods' own records were lost: they are represented by
# their sum (the totals' change since C0; the three earlier pods' records are the same in
# every cut body). Pod 1 is 1do565kq537qd6 (the C3 prompt); pod 2's id was not recorded.
EARLIER = [  # balance-0.txt: the three pods of 2026-12-05, before the session
    record("vl1zypagwztlgr", dt.datetime(2026, 12, 5, 8, tzinfo=dt.UTC), gpu="0.00672530010342598"),
    record(
        "m9lsjoj0aik954",
        dt.datetime(2026, 12, 5, 13, tzinfo=dt.UTC),
        gpu="0.8145588114857674",
        disk="0.007407407276332378",
    ),
]
C0_TOTALS = ("1.194544319063425", "0.011111110914498568")  # gpu, disk
THIRD = record(  # the third 2026-12-05 pod, by difference (its id was cut)
    "third-1205",
    dt.datetime(2026, 12, 5, 14, tzinfo=dt.UTC),
    gpu=str(D(C0_TOTALS[0]) - D("0.00672530010342598") - D("0.8145588114857674")),
    disk=str(D(C0_TOTALS[1]) - D("0.007407407276332378")),
)
STORED = {  # read time, clientBalance, gpuAmount total, diskAmount total
    "c18": ("2026-12-09T01:23:33Z", "47.6035642712", "1.3794613070786", "0.012962962733581662"),
    "end": ("2026-12-09T01:26:36Z", "47.5586753462", "1.4712390042841434", "0.01388888864312321"),
    "now": ("2026-12-09T01:37:33Z", "47.5586753462", "1.6544471122324467", "0.015740740462206304"),
    "late": ("2026-12-09T02:40:20Z", "47.5586753462", "2.418176496401429", "0.023148147738538682"),
}
C0_BALANCE = D("48.7943445666")  # balance-c0.txt, 00:14:10Z; m4-8b.json c0.balance_usd
GONE = dt.datetime(2026, 12, 9, 1, 21, 59, 682895, tzinfo=dt.UTC)  # m4-8b.json c15.gone_at
SPEND_8B = 1_243_400  # m4-8b.json c18.session_spend_usd 1.2434
M4_BEFORE = 1_222_800  # m4-8b.json c0.m4_to_date_usd 1.2228 (M4 through 2026-12-05)
SINCE = dt.datetime(2026, 12, 9, 0, 14, 10, tzinfo=dt.UTC)


def stored_read(name: str, *, pods: set[str], since: dt.datetime) -> c18m.BillingRead:
    when, balance, gpu, disk = STORED[name]
    session_pods = record(
        "session-8b-1",
        dt.datetime(2026, 12, 9, 0, tzinfo=dt.UTC),
        gpu=str(D(gpu) - D(C0_TOTALS[0])),
        disk=str(D(disk) - D(C0_TOTALS[1])),
    )
    raw = answer(
        balance,
        [*EARLIER, THIRD, session_pods],
        starts=dt.datetime(2026, 11, 9, 1, tzinfo=dt.UTC),
    )
    known = {"vl1zypagwztlgr", "m9lsjoj0aik954", "third-1205", "session-8b-1"}
    return c18m.parse_read(raw, at=c18m.utc(when) or T0, pods=pods, known=known, since=since)


def test_the_8b_session_of_2026_12_09_settles_only_at_the_0240_read() -> None:
    """The corrected rule on the failed session's stored reads: only 02:40:20Z settles
    (78.3 min after the last pod was gone, inside the 2 h bound); on it the driver's
    accrual is $0.0077 above RunPod's charge (within max($0.05, 2%)) and RunPod charged
    nothing above it. The money half passes there. The looks: below. The recorded FAIL of
    24324b4 stands whatever the corrected rule says (a later judgement never turns a
    recorded FAIL into a pass)."""
    reads = {n: stored_read(n, pods={"session-8b-1"}, since=SINCE) for n in STORED}
    assert [n for n, r in reads.items() if c18m.settled(C0_BALANCE, r)] == ["late"]
    gap = c18m.identity_gap(C0_BALANCE, reads["late"])
    assert gap is not None and abs(gap) < D("0.00000001")
    assert (reads["late"].at - GONE).total_seconds() < c18m.SETTLE_BOUND_S
    drop = C0_BALANCE - D(STORED["late"][1])
    assert drop == D("1.2356692204")
    problems, n = c18m.money_problems(SPEND_8B, drop)
    assert problems == []
    assert D(n["over_count_usd"]) == D("0.0077307796") and D(n["under_count_usd"]) < 0
    # The old rule on the read it used (01:23:33Z, 93 s after): the recorded FAIL.
    old_gap = abs((C0_BALANCE - D(STORED["c18"][1])) - D(SPEND_8B) / 1_000_000)
    assert old_gap > D("0.05")


C18_CHECKED_8B = "2026-12-09T01:22:11.609552+00:00"  # m4-8b.json c18.checked_at
H = dt.timedelta(hours=1)
DEC9_00, DEC9_01 = (dt.datetime(2026, 12, 9, h, tzinfo=dt.UTC) for h in (0, 1))
# evidence/teardown-1/balance-v2-first.capture.json (read 2026-12-09T11:19:39Z): the first
# stored /v2/billing/pods body that was not cut, 6 records, 5 pods; totals equal to the
# 02:40:20Z read's (2.441324644139968), so the session's per-hour bills below are those of
# its settled read only by that sum: the 02:40:20Z split per hour is not stored.
CAPTURE_1119 = [
    record("vl1zypagwztlgr", dt.datetime(2026, 12, 5, 8, tzinfo=dt.UTC), gpu="0.00672530010342598"),
    record("m9lsjoj0aik954", dt.datetime(2026, 12, 5, 13, tzinfo=dt.UTC),
           gpu="0.8145588114857674", disk="0.007407407276332378"),
    record("rw8yj3xv88erps", dt.datetime(2026, 12, 5, 14, tzinfo=dt.UTC),
           gpu="0.3732602074742317", disk="0.003703703638166189"),
    record("1do565kq537qd6", DEC9_00, gpu="0.7563606929033995", disk="0.007407407276332378"),
    record("kplte6jirp1m85", DEC9_00, gpu="0.05974259600043297", disk="0.0009259259095415473"),
    record("kplte6jirp1m85", DEC9_01, gpu="0.4075288884341717", disk="0.003703703638166189"),
]  # fmt: skip
SESSION_PODS = {"1do565kq537qd6", "kplte6jirp1m85"}
M4_PODS = SESSION_PODS | {"vl1zypagwztlgr", "m9lsjoj0aik954", "rw8yj3xv88erps"}
SETTLED_0240 = dt.datetime(2026, 12, 9, 2, 40, 20, tzinfo=dt.UTC)
# The page's hourly rows, as each look recorded them (local PST labels turned to UTC).
ROWS_1205 = {
    "2026-12-05T08:00:00Z": "0.007",
    "2026-12-05T13:00:00Z": "0.822",
    "2026-12-05T14:00:00Z": "0.377",
}
ROWS_ALL = {**ROWS_1205, "2026-12-09T00:00:00Z": "0.824", "2026-12-09T01:00:00Z": "0.412"}


def capture_read(pods: set[str], since: dt.datetime) -> c18m.BillingRead:
    raw = answer("47.5586753462", CAPTURE_1119, starts=dt.datetime(2026, 11, 9, 11, tzinfo=dt.UTC))
    return c18m.parse_read(raw, at=SETTLED_0240, pods=pods, known=M4_PODS, since=since)


def test_the_capture_holds_the_settled_reads_sums() -> None:
    """What the 11:19Z capture can stand for: its session sum equals the 02:40:20Z read's
    to 1e-15, and its M4 sum the 09:36:41Z read's totals; the drops from C0 and from $50
    equal them within 1e-8 (settled)."""
    session = capture_read(SESSION_PODS, SINCE)
    assert abs(session.billed - D("1.2356692141620444")) < D("1e-15")
    assert c18m.settled(C0_BALANCE, session)
    m4 = capture_read(M4_PODS, dt.datetime(2026, 12, 5, 7, 50, 53, tzinfo=dt.UTC))
    assert abs(m4.billed - D("2.441324644139968")) < D("1e-15")
    assert c18m.settled(D("50"), m4)


@pytest.mark.parametrize(
    ("looked_at", "rows", "outcome"),
    [
        # look-c18.json: the three 2026-12-05 rows, none of the session's; before the
        # money settled (02:40:20Z): not made yet.
        ("2026-12-09T01:23:05Z", ROWS_1205, "not made yet"),
        # console-c18-late.txt (8b-1): the same rows at 02:39:29Z (before the settle) and
        # 02:50:20Z (after it, the session's hours still missing): not made yet.
        ("2026-12-09T02:39:29Z", ROWS_1205, "not made yet"),
        ("2026-12-09T02:50:20Z", ROWS_1205, "not made yet"),
        # console-c18-look3.txt: the session's hours, $0.824 and $0.412, each within
        # $0.001 of the bill (0.82444, 0.41123), no data-transfer line: a look that decides.
        ("2026-12-09T09:30:30Z", ROWS_ALL, "pass"),
    ],
)
def test_the_8b_sessions_looks_under_the_corrected_rule(
    looked_at: str, rows: dict[str, str], outcome: str
) -> None:
    """D8 on the failed session's stored looks: the first two are "not made yet", the third
    would have decided C18 as passed. C18 of 24324b4 was recorded FAIL on 2026-12-09
    (the old rule's read at 93 s), and that FAIL stands: a later judgement never turns a
    recorded FAIL into a pass."""
    need = c18m.look_needed(capture_read(SESSION_PODS, SINCE))
    # RunPod's totalAmount per hour (every pod): 0.8244366220897063, 0.41123259207233787
    # (the parsed sums of gpu + disk differ from those floats in the 17th digit).
    assert sorted(need["hours"]) == [DEC9_00.isoformat(), DEC9_01.isoformat()]
    for hour, total in ((DEC9_00, "0.8244366220897063"), (DEC9_01, "0.41123259207233787")):
        assert abs(D(need["hours"][hour.isoformat()]) - D(total)) < D("1e-15")
    assert need["not_before"] == SETTLED_0240.isoformat()
    item = {
        "item": "c18",
        "status": PENDING,
        "numbers": {"checked_at": C18_CHECKED_8B, "look_needed": need},
    }
    look = {
        "looked_by": "the operator, in the user's Chrome",
        "looked_at": looked_at,
        "hour_rows": rows,
        "data_transfer_line": False,
    }
    got, why = c18m.judge_look(item, look, dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC))
    assert got == outcome, why


def test_the_teardown_look_of_2026_12_09_meets_d8_ii_and_iii_but_not_i() -> None:
    """look-c18-td.json (09:36:06Z): the five hours of M4's window, each within $0.001 of
    RunPod's bill. Judged as a look it would pass, but no money step was made in an M4
    mode before the switch (the box went to m3 at 02:41Z; the teardown's own read at
    09:36:41Z came 8 h 15 min after the last pod, past the 2 h bound), so the teardown's
    C18 never reaches PENDING and the look decides nothing (`test_..._not_run`)."""
    base_at = dt.datetime(2026, 12, 5, 7, 50, 53, tzinfo=dt.UTC)
    need = c18m.look_needed(capture_read(M4_PODS, base_at))
    assert {c18m.utc(h) for h in need["hours"]} == {c18m.utc(h) for h in ROWS_ALL}
    item = {
        "item": "c18",
        "status": PENDING,
        "numbers": {"checked_at": "2026-12-09T09:35:15Z", "look_needed": need},
    }
    look = {"looked_by": "the operator", "looked_at": "2026-12-09T09:36:06Z",
            "hour_rows": ROWS_ALL, "data_transfer_line": False}  # fmt: skip
    assert c18m.judge_look(item, look, dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC))[0] == "pass"
    read_0936 = dt.datetime(2026, 12, 9, 9, 36, 41, tzinfo=dt.UTC)
    assert (read_0936 - GONE).total_seconds() > c18m.SETTLE_BOUND_S


def test_the_late_reread_of_2026_12_09_is_not_made_yet_and_shows_no_charge() -> None:
    """console-c18-late.txt (teardown-1, 10:55:07Z): 9 h 33 min after the last pod, before
    the 25 h mark (2026-12-10T02:21:59Z): not made yet. It shows no data-transfer line, no
    Global Volumes row, and $47.56 for the API balance 47.5586753462 (rounded to the cent),
    so no FAIL either."""
    item = {
        "item": "c18",
        "status": PENDING,
        "numbers": {
            "checked_at": "2026-12-09T09:35:15Z",
            "late_needed": {
                "not_before": (GONE + c18m.LATE_AFTER).isoformat(),
                "last_pod_gone_at": GONE.isoformat(),
                "balance_usd": "47.5586753462",
            },
        },
    }
    late = {
        "looked_by": "the operator",
        "looked_at": "2026-12-09T10:55:07Z",
        "data_transfer_line": False,
        "global_volumes_usd": "0",
        "balance_shown": "$47.56",
    }
    got, why = c18m.judge_late(item, late, dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC))
    assert got == "not made yet" and "2026-12-10T02:21:59.682895+00:00" in why[0], why


def test_m4_through_the_teardown_window_settles_on_the_same_read() -> None:
    """The teardown's window (M4's baseline $50 at 2026-12-05T07:50:53Z): every M4 pod's
    bill against the drop from $50; the driver's M4 spend is $0.0249 below it."""
    base_at = dt.datetime(2026, 12, 5, 7, 50, 53, tzinfo=dt.UTC)
    pods = {"vl1zypagwztlgr", "m9lsjoj0aik954", "third-1205", "session-8b-1"}
    late = stored_read("late", pods=pods, since=base_at)
    assert c18m.settled(D("50"), late)
    problems, n = c18m.money_problems(M4_BEFORE + SPEND_8B, D("50") - D(STORED["late"][1]))
    assert problems == [] and D(n["under_count_usd"]) == D("-0.0248753462")


def test_m4_through_2026_12_05_settles_by_the_next_stored_read() -> None:
    """2026-12-05 (the sessions on 076e3db and 9cf1e8d; their own reports are not on the
    PC): the first stored read after them, 2026-12-08T03:47:13Z (balance-0.txt), settles
    against the baseline $50, and the accrual $1.2228 is $0.0171 above it. That read is
    about 70 h after the last pod, far past the 2 h bound: whether those sessions settled
    in time is not known from stored data (their C18 read, 45 s after the stop, was
    $0.0318 short)."""
    raw = answer(
        "48.7943445666", [*EARLIER, THIRD], starts=dt.datetime(2026, 11, 8, 3, tzinfo=dt.UTC)
    )
    base_at = dt.datetime(2026, 12, 5, 7, 50, 53, tzinfo=dt.UTC)
    read = c18m.parse_read(
        raw,
        at=dt.datetime(2026, 12, 8, 3, 47, 13, tzinfo=dt.UTC),
        pods={"vl1zypagwztlgr", "m9lsjoj0aik954", "third-1205"},
        known=set(),
        since=base_at,
    )
    assert c18m.settled(D("50"), read)
    problems, n = c18m.money_problems(M4_BEFORE, D("50") - C0_BALANCE)
    assert problems == [] and D(n["over_count_usd"]) == D("0.0171445666")


# ---------------------------------------------------------------------------- C18, the item


def bill_of(ctx: SessionCtx, k: Kit, bill: FakeBilling, *, billed: D, base: str = "20.00") -> None:
    """RunPod billed `billed` for pod1 (one hour bucket) and took it from the balance."""
    bill.balance = str(D(base) - billed)
    bill.records = [record("pod1", T0, gpu=str(billed))]


def test_c18_after_a_session_settles_then_waits_for_the_look(tmp_path: Path) -> None:
    """RunPod posts late: the balance first lacks part of the charge, and the per-pod bill
    lags longer (as on 2026-12-09). The driver reads until both agree, then checks the
    limits; C18 ends PENDING with the hours the look must show."""
    ctx, k, bill = session(tmp_path)
    spend = spend_of(ctx)
    billed = spend - D("0.0077")
    t_stop = k.clock.t

    def posting(t: float) -> tuple[str, list[dict[str, Any]]]:
        if t < t_stop + 300:  # the balance lacks $0.0449, the bill shows 15%
            return str(D("20.00") - billed + D("0.0449")), [
                record("pod1", T0, gpu=str(billed * D("0.15")))
            ]
        if t < t_stop + 3600:  # the balance settled, the bill still behind
            return str(D("20.00") - billed), [record("pod1", T0, gpu=str(billed * D("0.6")))]
        return str(D("20.00") - billed), [record("pod1", T0, gpu=str(billed))]

    bill.at = posting
    res = run_c18(ctx, k)
    assert res.status == PENDING, res.notes
    n = res.numbers
    money = n["money"]
    assert money["settled"] is True
    assert dt.datetime.fromisoformat(money["settled_at"]) >= at(7200)
    assert money["settled_after_last_pod_s"] >= 3600
    assert D(money["balance_drop_usd"]) == billed
    assert D(money["over_count_usd"]) == D("0.0077")
    # D8: the hour RunPod billed the pod in, with its bill; the look counts from the
    # settled read on.
    assert n["look_needed"] == {
        "from": at(0).isoformat(),
        "to": at(3600).isoformat(),
        "not_before": money["settled_at"],
        "hours": {at(0).isoformat(): str(billed)},
    }
    assert "c18-look --phase 8b" in res.notes[-1] and money["settled_at"] in res.notes[-1]
    # Every read is summarised; each distinct answer is kept whole, once.
    assert len(money["reads"]) == bill.reads
    assert len(money["answers"]) == 3
    assert money["answers"][-1]["answer"]["billing_pods"]["records"][0]["podId"] == "pod1"
    assert '"balance_usd"' not in ctx.report.manual[-1]["prompt"]  # the driver reads it


def test_a_zero_rate_or_equal_reads_are_not_settled(tmp_path: Path) -> None:
    """The balance stops moving and the spend rate reads 0, but RunPod's per-pod bill
    never reaches the drop: not settled, and 2 h after the last pod it is a FAIL (D6)."""
    ctx, k, bill = session(tmp_path)
    bill_of(ctx, k, bill, billed=D("1.15"))
    bill.records = [record("pod1", T0, gpu="1.10")]  # $0.05 never posts to the bill
    res = run_c18(ctx, k)
    assert res.status == "FAIL"
    assert "did not settle within 2 h" in res.notes[0]
    money = res.numbers["money"]
    assert money["settled"] is False
    # Read every minute from the stop, the last read on the deadline, 2 h after the last
    # pod was gone; none after it.
    last = dt.datetime.fromisoformat(money["reads"][-1]["at"])
    assert last == dt.datetime.fromisoformat(money["settle_deadline"]) == at(3600 + 7200)
    assert len(money["answers"]) == 1  # the same answer every time, kept once


@pytest.mark.parametrize(("settles_at", "status"), [(0, PENDING), (1, "FAIL")])
def test_a_read_after_the_2h_bound_never_counts_as_settled(
    tmp_path: Path, settles_at: float, status: str
) -> None:
    """D6 exactly: the balance agrees with the bill first on the read at the deadline
    (settled in time) or on one taken 1 s after it (not settled at 2 h: FAIL, even
    though that read agrees)."""
    ctx, k, bill = session(tmp_path)
    spend = spend_of(ctx)
    deadline = 3600 + 7200  # the fake clock's seconds at the 2 h bound

    def posting(t: float) -> dict[str, Any]:
        if t < deadline:  # $0.01 of the bill not posted yet
            return answer(str(D("20.00") - spend), [record("pod1", T0, gpu=str(spend - D("0.01")))])
        k.clock.t += settles_at  # the read on the deadline takes this long
        return answer(str(D("20.00") - spend), [record("pod1", T0, gpu=str(spend))])

    bill.raw = posting
    res = run_c18(ctx, k)
    assert res.status == status, res.notes
    money = res.numbers["money"]
    if status == "FAIL":
        assert money["settled"] is False
        assert money["settled_after_bound_at"] == at(deadline + 1).isoformat()
        assert "after the deadline, which does not count" in res.notes[0]
    else:
        assert money["settled_at"] == at(deadline).isoformat()


def test_c18_starting_after_the_2h_bound_fails_on_an_agreeing_read(tmp_path: Path) -> None:
    """The window's last pod was gone more than 2 h before C18 (a pod lost early): its
    first read agrees, but nothing shows the balance settled 2 h after that pod."""
    ctx, k, bill = session(tmp_path)
    k.clock.sleep(7300)
    bill_of(ctx, k, bill, billed=spend_of(ctx))
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "after the deadline" in res.notes[0], res.notes
    assert bill.reads == 1


def test_reads_that_always_fail_are_a_fail_with_the_errors(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    bill.fail = True
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "did not settle" in res.notes[0]
    assert len(res.numbers["money"]["read_errors"]) == bill.reads > 100


@pytest.mark.parametrize(
    ("delta", "why"),
    [
        (D("0.0501"), "more than RunPod charged"),  # the accrual $0.0501 above the charge
        (D("-0.0060"), "more than the driver counted"),  # RunPod $0.0060 above the accrual
    ],
)
def test_c18_fails_outside_the_limits_on_a_settled_balance(
    tmp_path: Path, delta: D, why: str
) -> None:
    ctx, k, bill = session(tmp_path)
    bill_of(ctx, k, bill, billed=spend_of(ctx) - delta)
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and why in res.notes[0], res.notes
    assert res.numbers["money"]["settled"] is True


def test_a_pod_no_row_holds_never_settles_and_is_named(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    billed = spend_of(ctx)
    bill.balance = str(D("20.00") - billed - D("0.30"))
    bill.records = [record("pod1", T0, gpu=str(billed)), record("stray", T0, gpu="0.30")]
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "did not settle" in res.notes[0]
    assert "'stray': '0.30'" in res.notes[0]


def test_c18_needs_a_settled_c0_balance(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    bill_of(ctx, k, bill, billed=spend_of(ctx))
    for unsettled in ({"settled": False}, {"settled": None}, {"settled": None, "basis": "x"}):
        ctx.results["c0"].numbers["balance_read"] = unsettled
        res = run_c18(ctx, k)
        assert res.status == "FAIL" and "not a settled read" in res.notes[0]
    ctx.results["c0"].numbers.pop("balance_usd")
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "no balance recorded at this session's C0" in res.notes[0]


def test_c18_fails_on_left_pods_and_records_before_the_manual_half(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    k.runner.scripts["lease-prefix"] = lambda a, s: json.dumps(
        {"available": True, "keys": ["serving/leases/pod1"]}
    )
    res = run_c18(ctx, k, manual=None)
    assert res.status == "FAIL" and "lease records left" in res.notes[0]
    assert ctx.report.manual == [] and bill.reads == 0


def test_c18_manual_timeout_is_not_run_before_any_read(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    res = run_c18(ctx, k, manual=None)
    assert res.status == "NOT RUN" and "MANUAL c18" in res.notes[0]
    assert res.numbers["runpod_pods"] == [] and bill.reads == 0


def test_c18_manual_half_failures_and_old_keys(tmp_path: Path) -> None:
    ctx, k, _ = session(tmp_path)
    res = run_c18(ctx, k, manual={**GOOD_MANUAL, "volumes": 1})
    assert res.status == "FAIL" and "network volumes: 1" in res.notes[0]
    ctx2, k2, bill2 = session(tmp_path / "old")
    bill_of(ctx2, k2, bill2, billed=spend_of(ctx2))
    old = {**GOOD_MANUAL, "balance_usd": "1", "data_transfer_line": False, "line_items": []}
    res2 = run_c18(ctx2, k2, manual=old)
    assert res2.status == PENDING  # the balance is the driver's read, the look comes later
    assert any("MANUAL keys not read" in n for n in res2.notes)


def test_c18_in_the_rehearsal_skips_runpod_manual_money_and_look(tmp_path: Path) -> None:
    ctx, k, bill = session(
        tmp_path, phase="rehearse", p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True
    )
    res = run_c18(ctx, k, manual=None)
    assert res.status == "PASS", res.notes
    assert ctx.report.manual == [] and bill.reads == 0


def test_c18_in_a_paid_session_needs_the_runpod_key(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path, p6_runpod_key=False)
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "no RunPod key" in res.notes[0]
    assert bill.reads == 0


def test_a_signal_during_the_wait_is_not_run(tmp_path: Path) -> None:
    ctx, k, bill = session(tmp_path)
    bill.balance = "19.00"  # never settles
    k.clock.on_sleep.append(lambda t: ctx.stop_event.set() if bill.reads >= 3 else None)
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN" and "a signal stopped" in res.notes[0]


BASE_AT = at(-7200)  # M4's baseline in the teardown tests: $20 two hours before T0


def money_ctx(tmp_path: Path, **flags: Any) -> tuple[SessionCtx, Kit, FakeBilling]:
    """`teardown-money` in an M4 mode: one M4 pod from T0 + 10 s, stopped at T0 + 1 h; the
    balance and the bill settled at once (each test may change that)."""
    base = M4Start(started_at=BASE_AT, balance_baseline_usd=D("20"), balance_baseline_at=BASE_AT)
    ctx, k = make_ctx(tmp_path, phase=c18m.MONEY_PHASE, start=base)
    ctx.report.release = ctx.args.release
    box(k, **flags)
    k.platform.add_row("pod1", created_at=at(10), ready=True)
    k.clock.sleep(3600)
    ctx.report.stopping = ctx.stop_and_wait("teardown-money")
    bill = FakeBilling(k, balance="20")
    spend = D(c18m.spend_micros(ctx.rows(), BASE_AT, ctx.clock.now())) / 1_000_000
    bill.balance = str(D("20") - spend)
    bill.records = [record("pod1", T0, gpu=str(spend))]
    return ctx, k, bill


def run_money(ctx: SessionCtx, k: Kit) -> ItemResult:
    res = run_c18(ctx, k, manual=None)  # the money step asks no MANUAL
    ctx.report.items.append(res)
    return res


def write_money(ctx: SessionCtx) -> dict[str, Any]:
    doc = ctx.report.to_json()
    ctx.acceptance_dir.mkdir(parents=True, exist_ok=True)
    (ctx.acceptance_dir / c18m.MONEY_FILE).write_text(json.dumps(doc, default=str))
    return doc


def test_teardown_money_settles_all_of_m4_in_an_m4_mode(tmp_path: Path) -> None:
    """D9: the money step, before the switch: the stop, RunPod and the lease prefix empty,
    then M4's whole window from the baseline settled within the 2 h bound. It passes (no
    MANUAL, no look: those follow the teardown in mode m3) and records what that one
    checks."""
    ctx, k, bill = money_ctx(tmp_path)
    res = run_money(ctx, k)
    assert res.status == "PASS", res.notes
    n = res.numbers
    assert n["serving_mode"] == "m4" and n["runpod_pods"] == [] and n["lease_keys"] == []
    assert n["release"] == "a" * 40 and n["m4_started_at"] == BASE_AT.isoformat()
    assert n["balance_window_from"] == BASE_AT.isoformat() and n["money"]["settled"] is True
    assert n["look_needed"]["hours"] == {at(0).isoformat(): bill.records[0]["gpuAmount"]}
    assert ctx.report.manual == []
    assert "teardown-money" in deploy.M4_COMMANDS


@pytest.mark.parametrize(
    ("flags", "why"),
    [
        ({"mock_backend": True}, "runs in an M4 mode"),
        ({"p6_runpod_key": False}, "no RunPod key"),
        ({"p10_lease_bucket": False}, "no lease bucket"),
    ],
)
def test_teardown_money_needs_an_m4_mode(tmp_path: Path, flags: dict[str, Any], why: str) -> None:
    ctx, k, bill = money_ctx(tmp_path, **flags)
    res = run_money(ctx, k)
    assert res.status == "FAIL" and why in res.notes[0], res.notes
    assert bill.reads == 0


def test_teardown_money_has_the_same_2h_bound(tmp_path: Path) -> None:
    """Started more than 2 h after M4's last pod was gone: its first read agrees, but it
    does not count (D6), so the money step fails."""
    ctx, k, _ = money_ctx(tmp_path)
    k.clock.sleep(7300)
    res = run_money(ctx, k)
    assert res.status == "FAIL" and "after the deadline" in res.notes[0], res.notes


MOCK_ID = "local0123456789ab"  # `loom_poolmgr.local`'s pod ids: "local" + 12 hex digits


def add_mock_row(k: Kit, ended_ago_s: float, *, pod_id: str = MOCK_ID, **over: Any) -> None:
    """A mock-backend row (a rehearsal in mode m3), created 10 min before it ended."""
    now = k.clock.now()
    fields: dict[str, Any] = {"data_center": "local", **over}
    k.platform.add_row(
        pod_id,
        price=None,
        state="terminated",
        created_at=now - dt.timedelta(seconds=ended_ago_s + 600),
        terminated_at=now - dt.timedelta(seconds=ended_ago_s),
        terminated_by="manager",
        **fields,
    )


def test_mock_rows_are_known_by_either_mark() -> None:
    def row(pod_id: str, data_center: str | None) -> PodRow:
        return PodRow(id="r", model_id="m", state="terminated", created_at=T0, pod_id=pod_id,
                      data_center=data_center)  # fmt: skip

    assert c18m.mock_row(row(MOCK_ID, "local"))
    assert c18m.mock_row(row(MOCK_ID, None)) and c18m.mock_row(row("abcd1234efgh56", "local"))
    assert not c18m.mock_row(row("abcd1234efgh56", "US-TX-3"))
    assert not c18m.mock_row(row("abcd1234efgh56", None))
    assert not c18m.mock_row(row("localpod", "EU-RO-1"))  # not "local" + 12 hex digits


@pytest.mark.parametrize("marks", [{}, {"data_center": None}, {"pod_id": "x0123456789abc"}])
def test_teardown_money_bound_ignores_mock_rows_after_the_last_paid_pod(
    tmp_path: Path, marks: dict[str, Any]
) -> None:
    """D6 (§9 Q16, Q17): the 2 h bound runs from the last pod RunPod can bill. A rehearsal
    in mode m3 after it (free mock rows, ended 1 min before the money step) does not move
    it: started more than 2 h after the paid pod, the money step still fails."""
    ctx, k, _ = money_ctx(tmp_path)
    paid_gone = ctx.clock.now()
    k.clock.sleep(7300)
    add_mock_row(k, 60, **marks)
    res = run_money(ctx, k)
    assert res.status == "FAIL" and "after the deadline" in res.notes[0], res.notes
    money_rec = res.numbers["money"]
    assert money_rec["last_pod_gone_at"] == paid_gone.isoformat()
    assert money_rec["mock_rows"] == [marks.get("pod_id", MOCK_ID)]


def test_teardown_money_with_mock_rows_in_the_window_still_passes_in_time(
    tmp_path: Path,
) -> None:
    """A mock row earlier in M4's window (a rehearsal before a session) changes nothing."""
    ctx, k, _ = money_ctx(tmp_path)
    k.platform.add_row(
        MOCK_ID,
        price=None,
        state="terminated",
        created_at=BASE_AT + dt.timedelta(seconds=60),
        terminated_at=BASE_AT + dt.timedelta(seconds=600),
        terminated_by="manager",
        data_center="local",
    )
    res = run_money(ctx, k)
    assert res.status == "PASS", res.notes
    assert res.numbers["money"]["mock_rows"] == [MOCK_ID]


def test_teardown_money_fails_on_a_lease_record_left(tmp_path: Path) -> None:
    ctx, k, bill = money_ctx(tmp_path)
    k.runner.scripts["lease-prefix"] = lambda a, s: json.dumps(
        {"available": True, "keys": ["serving/leases/pod1"]}
    )
    res = run_money(ctx, k)
    assert res.status == "FAIL" and "lease records left" in res.notes[0]
    assert bill.reads == 0


def m3_ctx(tmp_path: Path, money: SessionCtx, after_s: float = 600) -> tuple[SessionCtx, Kit]:
    """The teardown in mode m3, `after_s` after the money step, on the same rows."""
    ctx, k = make_ctx(tmp_path, phase="teardown", start=money.start)
    ctx.report.release = ctx.args.release
    box(k, p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True)
    k.platform.rows = list(money.platform.rows)  # type: ignore[attr-defined]
    k.clock.t = money.clock.t + after_s  # type: ignore[attr-defined]
    ctx.report.stopping = ctx.stop_and_wait("teardown")
    return ctx, k


def m3_after_money(tmp_path: Path) -> tuple[SessionCtx, Kit, SessionCtx]:
    money, mk, _ = money_ctx(tmp_path)
    assert run_money(money, mk).status == "PASS"
    write_money(money)
    ctx, k = m3_ctx(tmp_path, money)
    return ctx, k, money


def test_teardown_in_mode_m3_takes_the_money_step_and_waits_for_look_and_late_read(
    tmp_path: Path,
) -> None:
    ctx, k, money = m3_after_money(tmp_path)
    res = run_c18(ctx, k)
    assert res.status == PENDING, res.notes
    n = res.numbers
    m = money.report.items[0].numbers
    assert n["serving_mode"] == "m3" and n["money_step"]["file"] == c18m.MONEY_FILE
    assert n["money_step"]["checked_at"] == m["checked_at"]
    assert n["look_needed"] == m["look_needed"] and n["balance_usd"] == m["balance_usd"]
    assert n["runpod_pods"] == [] and n["lease_keys"] == []
    gone = c18m.utc(m["money"]["last_pod_gone_at"])
    assert gone is not None
    assert n["late_needed"] == {
        "not_before": (gone + dt.timedelta(hours=25)).isoformat(),
        "last_pod_gone_at": gone.isoformat(),
        "balance_usd": m["balance_usd"],
        "window_from": BASE_AT.isoformat(),
    }
    assert "--kind late" in res.notes[-1]
    assert ctx.report.manual[-1]["name"] == "c18"  # the MANUAL half is asked here


def test_teardown_in_mode_m3_without_the_money_step_is_not_run(tmp_path: Path) -> None:
    """The teardown of 2026-12-09 on the corrected rule: no money step was made in an M4
    mode, so its C18 is NOT RUN (the check was not made), never a pass."""
    money, _, _ = money_ctx(tmp_path)
    ctx, k = m3_ctx(tmp_path, money)
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN" and "no m4-teardown-money.json" in res.notes[-1], res.notes
    assert ctx.report.manual == []


def test_a_failed_money_step_fails_the_teardown(tmp_path: Path) -> None:
    money, mk, bill = money_ctx(tmp_path)
    bill.balance = "19.00"  # never settles
    assert run_money(money, mk).status == "FAIL"
    write_money(money)
    ctx, k = m3_ctx(tmp_path, money, after_s=60)
    res = run_c18(ctx, k)
    assert res.status == "FAIL" and "did not pass (C18 FAIL)" in res.notes[0], res.notes


def edit_money(ctx: SessionCtx, change: Any) -> None:
    path = ctx.acceptance_dir / c18m.MONEY_FILE
    doc = json.loads(path.read_text())
    change(doc, doc["items"][0]["numbers"])
    path.write_text(json.dumps(doc))


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda d, n: d.update(release="b" * 40), "is of release bbbbbbbbbbbb"),
        (lambda d, n: d.update(phase="teardown"), "not loom-m4-acceptance's teardown-money"),
        (lambda d, n: n.update(m4_started_at=T0.isoformat()), "is of M4 started"),
        (lambda d, n: n.update(balance_baseline_usd="21"), "is not M4's baseline"),
        (lambda d, n: n.update(lease_keys=None), "the lease prefix empty"),
        (lambda d, n: n.update(checked_at=at(60).isoformat()), "before the last pod row ended"),
        (lambda d, n: n.pop("look_needed"), "no hours for the look"),
    ],
)
def test_a_money_record_that_does_not_cover_the_teardown_is_not_run(
    tmp_path: Path, change: Any, why: str
) -> None:
    ctx, k, _ = m3_after_money(tmp_path)
    edit_money(ctx, change)
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN" and why in res.notes[-1], res.notes


def test_a_row_created_after_the_money_step_makes_it_stale(tmp_path: Path) -> None:
    ctx, k, money = m3_after_money(tmp_path)
    later = money.clock.now() + dt.timedelta(seconds=30)
    k.platform.add_row("pod2", created_at=later, state="terminated", terminated_at=later,
                       terminated_by="manager")  # fmt: skip
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN" and "the money record is stale" in res.notes[-1], res.notes
    assert "pod2" in res.notes[-1]


def test_a_row_the_money_step_did_not_bill_makes_it_stale(tmp_path: Path) -> None:
    """A row created inside M4's window, before the money step, that its window did not
    hold (a row the money step's database read missed)."""
    ctx, k, _ = m3_after_money(tmp_path)
    k.platform.add_row("pod3", created_at=at(20), state="terminated", terminated_at=at(30),
                       terminated_by="manager")  # fmt: skip
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN" and "pod3" in res.notes[-1], res.notes


def test_teardown_in_an_m4_mode_asks_for_the_switch(tmp_path: Path) -> None:
    ctx, k, _ = m3_after_money(tmp_path)
    box(k)  # the poolmgr still runs RunPod: mode m4
    res = run_c18(ctx, k, manual=None)
    assert res.status == "FAIL" and "not in mode m3 yet" in res.notes[0]
    assert "teardown-money" in res.notes[0]


# ---------------------------------------------------------------------------- the look


def pending_doc(phase: str = "8b") -> dict[str, Any]:
    names = ["c18"] if phase == "teardown" else [*m4.run_order(phase), m4.RENEWAL]
    items = [{"item": i, "title": i, "status": "PASS", "numbers": {}, "notes": []} for i in names]
    for i in items:
        if i["item"] == "c18":
            i["status"] = PENDING
            # The session's pod billed $1.1702 in T0's hour; the money settled at T0 + 4000 s.
            i["numbers"] = {
                "checked_at": at(3600).isoformat(),
                "look_needed": {
                    "from": at(0).isoformat(),
                    "to": at(3600).isoformat(),
                    "not_before": at(4000).isoformat(),
                    "hours": {at(0).isoformat(): "1.1702"},
                },
            }
            if phase == "teardown":
                i["numbers"]["late_needed"] = {
                    "not_before": at(3600 + 25 * 3600).isoformat(),
                    "last_pod_gone_at": at(3600).isoformat(),
                    "balance_usd": "18.8298",
                    "window_from": BASE_AT.isoformat(),
                }
    return {"driver": "loom-m4-acceptance", "phase": phase, "model": m4.MODEL_OF.get(phase, ""),
            "stop": None, "items": items, "passed": False}  # fmt: skip


LOOK = {
    "looked_by": "the operator, in the user's Chrome",
    "looked_at": at(20000).isoformat(),
    # The page's hourly rows: the session's hour and an earlier one (listed, not judged).
    "hour_rows": {at(0).isoformat(): "1.170", at(-3600).isoformat(): "0.500"},
    "data_transfer_line": False,
    "note": "Hourly Summary: GPU cloud and Storage only",
}
HOUR = at(0).isoformat()


@pytest.mark.parametrize(
    ("change", "outcome", "status"),
    [
        ({}, "pass", "PASS"),
        ({"hour_rows": {HOUR: "1.171"}}, "pass", "PASS"),  # $0.0008 above: within $0.001
        ({"hour_rows": {HOUR: "$1.170"}}, "pass", "PASS"),  # as the page shows it
        ({"hour_rows": {HOUR: "1.1692"}}, "pass", "PASS"),  # $0.001 below exactly
        ({"data_transfer_line": True}, "fail", "FAIL"),
        # A line seen on an early look fails too: it is a charge whenever it is seen.
        ({"data_transfer_line": True, "looked_at": at(3700).isoformat()}, "fail", "FAIL"),
        # A Total above the bill by more than $0.001: a charge the bill does not explain.
        ({"hour_rows": {HOUR: "1.172"}}, "fail", "FAIL"),
        ({"hour_rows": {HOUR: "1.172"}, "looked_at": at(3700).isoformat()}, "fail", "FAIL"),
        # A Total below the bill, or the hour not listed: the page has not shown it in
        # full yet. Not made yet, never a pass, a later look may be made.
        ({"hour_rows": {HOUR: "1.169"}}, "not made yet", PENDING),  # $0.0012 below
        ({"hour_rows": {HOUR: "0.300"}}, "not made yet", PENDING),
        ({"hour_rows": {}}, "not made yet", PENDING),
        ({"hour_rows": {at(-3600).isoformat(): "0.5"}}, "not made yet", PENDING),
        ({"looked_at": at(3700).isoformat()}, "not made yet", PENDING),  # before the settle
        ({"looked_at": at(3000).isoformat()}, "not made yet", PENDING),  # before C18
        ({"looked_at": at(90000).isoformat()}, "not made yet", PENDING),  # in the future
        # Rows for hours that start after the look: a date picker's range, not rows.
        ({"hour_rows": {HOUR: "1.170", at(21600).isoformat(): "0"}}, "refused", PENDING),
        ({"hour_rows": {at(60).isoformat(): "1.170"}}, "refused", PENDING),  # not an hour
        ({"hour_rows": "1.170"}, "refused", PENDING),
        ({"hour_rows": {"tomorrow": "1.170"}}, "refused", PENDING),
        ({"hour_rows": {HOUR: 1.17}}, "refused", PENDING),  # a float
        ({"data_transfer_line": "false"}, "refused", PENDING),
        ({"looked_by": ""}, "refused", PENDING),
        ({"looked_at": "tomorrow"}, "refused", PENDING),
        ({"looked_by": None}, "refused", PENDING),
    ],
)  # fmt: skip
def test_the_look_decides_c18(change: dict[str, Any], outcome: str, status: str) -> None:
    doc = pending_doc()
    got = c18m.apply_look(doc, {**LOOK, **change}, at(50000))
    item = c18m.c18_item(doc)
    assert got == outcome and item["status"] == status
    assert item["numbers"]["looks"][-1]["outcome"] == outcome
    assert doc["passed"] is (status == "PASS")
    assert doc["pending"] == ([] if status != PENDING else ["c18"])
    assert M4Report.judged(doc).exit_code == {"PASS": 0, "FAIL": 1, PENDING: 4}[status]


def test_a_look_has_no_outcome_between_pass_and_fail_that_could_pass() -> None:
    """D8 maps the old "mismatch" onto two cases: a Total below the bill is "not made yet",
    above it is a FAIL. No other outcome exists, and only "pass" sets PASS."""
    doc = pending_doc()
    seen = set()
    for total in ("1.000", "1.1690", "1.1691", "1.1702", "1.1712", "1.1713", "2.000"):
        got, _ = c18m.judge_look(
            c18m.c18_item(doc), {**LOOK, "hour_rows": {HOUR: total}}, at(50000)
        )
        seen.add(got)
    assert seen == {"not made yet", "pass", "fail"}


def test_a_look_without_a_key_is_refused_and_a_decided_c18_takes_none() -> None:
    doc = pending_doc()
    short = {k: v for k, v in LOOK.items() if k != "hour_rows"}
    assert c18m.apply_look(doc, short, at(50000)) == "refused"
    assert c18m.apply_look(doc, LOOK, at(50000)) == "pass"
    with pytest.raises(c18m.LookRefused, match="C18 is PASS"):
        c18m.apply_look(doc, LOOK, at(50001))
    with pytest.raises(c18m.LookRefused, match="C18 is PASS"):
        c18m.look_prompt(doc)
    assert len(c18m.c18_item(doc)["numbers"]["looks"]) == 2


LATE_AT = at(3600 + 25 * 3600)
LATE = {
    "looked_by": "the operator, in the user's Chrome",
    "looked_at": (LATE_AT + dt.timedelta(minutes=5)).isoformat(),
    "data_transfer_line": False,
    "global_volumes_usd": "0",
    "balance_shown": "$18.83",  # 18.8298 to the cent
    "note": "Global Volumes: no rows",
}
LATE_NOW = LATE_AT + dt.timedelta(hours=1)


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ({}, "pass"),
        ({"balance_shown": "18.8298"}, "pass"),
        ({"global_volumes_usd": "$0.00"}, "pass"),
        ({"balance_shown": "18.82"}, "fail"),  # a cent gone after the teardown
        ({"balance_shown": "18.84"}, "fail"),  # changed the other way: not unchanged
        ({"global_volumes_usd": "0.01"}, "fail"),
        ({"data_transfer_line": True}, "fail"),
        # A charge seen before the 25 h mark fails too; no charge before it decides nothing.
        ({"balance_shown": "18.82", "looked_at": at(7200).isoformat()}, "fail"),
        ({"looked_at": (LATE_AT - dt.timedelta(seconds=1)).isoformat()}, "not made yet"),
        ({"looked_at": at(3000).isoformat()}, "not made yet"),  # before the teardown's C18
        ({"balance_shown": "18.8"}, "refused"),  # not to the cent
        ({"balance_shown": "about 18"}, "refused"),
        ({"global_volumes_usd": None}, "refused"),
        ({"data_transfer_line": None}, "refused"),
    ],
)
def test_m4s_late_reread(change: dict[str, Any], outcome: str) -> None:
    doc = pending_doc("teardown")
    got = c18m.apply_look(doc, {**LATE, **change}, LATE_NOW, "late")
    item = c18m.c18_item(doc)
    assert got == outcome, item["numbers"]["late_reads"][-1]["why"]
    # The late re-read alone never passes the teardown: the look must pass too.
    assert item["status"] == ("FAIL" if outcome == "fail" else PENDING)


def test_the_teardown_passes_only_with_a_look_and_the_late_reread() -> None:
    doc = pending_doc("teardown")
    assert c18m.apply_look(doc, LATE, LATE_NOW, "late") == "pass"
    assert c18m.c18_item(doc)["status"] == PENDING
    assert "the console look has not passed" in c18m.c18_item(doc)["notes"][-1]
    assert c18m.apply_look(doc, LOOK, LATE_NOW) == "pass"
    assert c18m.c18_item(doc)["status"] == "PASS" and doc["passed"] is True
    other = pending_doc("teardown")
    assert c18m.apply_look(other, LOOK, LATE_NOW) == "pass"
    assert c18m.c18_item(other)["status"] == PENDING
    assert "M4's late re-read has not passed" in c18m.c18_item(other)["notes"][-1]


def test_only_the_teardown_takes_a_late_reread() -> None:
    with pytest.raises(c18m.LookRefused, match="only the teardown"):
        c18m.apply_look(pending_doc("8b"), LATE, LATE_NOW, "late")
    with pytest.raises(c18m.LookRefused, match="kind"):
        c18m.look_prompt(pending_doc("teardown"), "later")
    assert "25 h after" in c18m.look_prompt(pending_doc("teardown"), "late")


def test_late_problems_for_the_verdict() -> None:
    doc = pending_doc("teardown")
    n = c18m.c18_item(doc)["numbers"]
    assert any("no money step" in p for p in c18m.late_problems(n))
    n["money_step"] = {"file": c18m.MONEY_FILE}
    assert any("no passed late re-read" in p for p in c18m.late_problems(n))
    c18m.apply_look(doc, LATE, LATE_NOW, "late")
    assert c18m.late_problems(n) == []
    n["late_needed"]["not_before"] = at(3600 + 24 * 3600).isoformat()  # 24 h: too short
    assert any("25 h" in p for p in c18m.late_problems(n))


@pytest.mark.skipif(sys.platform == "win32", reason="the one-driver lock is fcntl's (Linux)")
def test_cmd_c18_look_rewrites_the_report(tmp_path: Path) -> None:
    from devstack_m4_driver_kit import FakeClock, box_args

    args = box_args(tmp_path, command="c18-look", phase="8b", kind="look")
    acc = Path(args.acceptance_dir)
    acc.mkdir(parents=True)
    (acc / "m4-8b.json").write_text(json.dumps(pending_doc()))
    clock = FakeClock(start=at(50000))
    path = acc / "manual" / "8b-c18-look.json"

    def operator(t: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(LOOK))
        clock.on_sleep.remove(operator)

    clock.on_sleep.append(operator)
    args.json = str(acc / "m4-c18-look-8b.json")
    assert m4.cmd_c18_look(args, clock) == 0
    doc = json.loads((acc / "m4-8b.json").read_text())
    assert c18m.c18_item(doc)["status"] == "PASS" and doc["passed"] is True
    assert json.loads((acc / "m4-c18-look-8b.json").read_text())["outcome"] == "pass"
    assert m4.cmd_c18_look(args, clock) == 2  # nothing PENDING any more


@pytest.mark.skipif(sys.platform == "win32", reason="the one-driver lock is fcntl's (Linux)")
def test_cmd_c18_look_takes_the_late_reread(tmp_path: Path) -> None:
    from devstack_m4_driver_kit import FakeClock, box_args

    args = box_args(tmp_path, command="c18-look", phase="teardown", kind="late")
    acc = Path(args.acceptance_dir)
    acc.mkdir(parents=True)
    (acc / "m4-teardown.json").write_text(json.dumps(pending_doc("teardown")))
    clock = FakeClock(start=LATE_NOW)
    path = acc / "manual" / "teardown-c18-late.json"

    def operator(t: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(LATE))
        clock.on_sleep.remove(operator)

    clock.on_sleep.append(operator)
    assert m4.cmd_c18_look(args, clock) == 4  # the look has not passed yet
    doc = json.loads((acc / "m4-teardown.json").read_text())
    assert c18m.c18_item(doc)["numbers"]["late_reads"][-1]["outcome"] == "pass"


# ---------------------------------------------------------------------------- PENDING downstream


def test_pending_is_incomplete_never_a_pass() -> None:
    r = M4Report("8b", m4.MODEL_OF["8b"])
    r.items = [ItemResult(i, i) for i in m4.run_order("8b")] + [ItemResult(m4.RENEWAL, "r")]
    assert r.passed and r.exit_code == 0
    next(i for i in r.items if i.item == "c18").status = PENDING
    assert not r.passed and not r.complete and r.pending == ["c18"] and r.exit_code == 4
    assert r.to_json()["pending"] == ["c18"]


def test_run_item_records_pending(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path)

    def item(c: SessionCtx, res: ItemResult) -> None:
        raise Pending("waits for the look")

    assert m4.run_item(ctx, "c18", item).status == PENDING


def test_reports_with_a_pending_c18_open_nothing(tmp_path: Path) -> None:
    doc = {**pending_doc(), "release": "a" * 40, "session": {}}
    fails, incomplete = m4.report_items_problems(doc, "8b")
    assert fails == [] and any("c18 PENDING" in i and "c18-look" in i for i in incomplete)
    got = m4.check_before_70b(doc, "a" * 40, M4Start(started_at=T0))
    assert any("incomplete" in g and "c18 PENDING" in g for g in got), got
    assert not any("rerun the session" in g for g in got)


def test_loom_deploy_passes_c18_look_through() -> None:
    got = deploy.m4_args(["c18-look", "--phase", "teardown"])
    assert got.command == "c18-look" and got.report() == "m4-c18-look-teardown.json"
    assert deploy.m4_args(["c18-look", "--phase=8b"]).report() == "m4-c18-look-8b.json"
    late = deploy.m4_args(["c18-look", "--phase", "teardown", "--kind", "late"])
    assert late.kind == "late" and late.report() == "m4-c18-look-teardown-late.json"
    assert deploy.m4_args(["c18-look", "--phase=teardown", "--kind=late"]).kind == "late"
    assert deploy.m4_args(["teardown-money"]).report() == "m4-teardown-money.json"
    for bad in (
        ["c18-look"],
        ["c18-look", "--phase", "rehearse"],
        ["c18-look", "--phase", "8b", "--only", "c1"],
        ["c18-look", "--phase", "8b", "--kind", "late"],
        ["c18-look", "--phase", "teardown", "--kind", "later"],
        ["teardown", "--kind", "late"],
    ):
        with pytest.raises(deploy.Refused):
            deploy.m4_args(bad)


@pytest.mark.parametrize(
    ("command", "phase", "mode", "runs"),
    [
        ("teardown-money", None, "m4-8b", True),
        ("teardown-money", None, "m4-70b", True),
        ("teardown-money", None, "m3", False),  # no RunPod key there
        ("teardown-money", None, None, False),
        ("teardown", None, "m4-70b", True),  # it checks the mode itself (exit 1)
        ("teardown", None, "m3", True),
        ("c18-look", "teardown", "m3", True),
        ("rehearse", None, "m4-8b", False),
        ("run", "8b", "m4-70b", False),
        ("run", "70b", "m4-70b", True),
    ],
)
def test_loom_deploys_mode_gate(
    command: str, phase: str | None, mode: str | None, runs: bool
) -> None:
    assert (deploy.m4_mode_refusal(command, phase, mode) is None) is runs


# ---------------------------------------------------------------------------- C0


def c0_ctx(tmp_path: Path, start: M4Start) -> tuple[SessionCtx, Kit, FakeBilling]:
    ctx, k = make_ctx(tmp_path, start=start)
    return ctx, k, FakeBilling(k, balance="30")


def test_c0_settles_against_m4s_baseline(tmp_path: Path) -> None:
    """An earlier session's pod was billed $1.20 since M4's baseline ($31.20): the drop to
    $30 equals it, so C0's balance is settled."""
    start = M4Start(started_at=T0, balance_baseline_usd=D("31.20"), balance_baseline_at=T0)
    ctx, k, bill = c0_ctx(tmp_path, start)
    k.platform.add_row("old1", created_at=at(60), state="terminated", terminated_at=at(3000),
                       terminated_by="manager")  # fmt: skip
    k.clock.sleep(20000)
    bill.records = [record("old1", T0, gpu="1.19", disk="0.01")]
    res = ItemResult("c0", "c0")
    assert c18m.c0_balance(ctx, res, (D("31.20"), T0)) == D("30")
    assert res.numbers["balance_read"]["settled"] is True
    assert bill.reads == 1  # long after the last pod: one read


def test_c0_waits_for_the_bill_then_refuses_when_it_never_settles(tmp_path: Path) -> None:
    start = M4Start(started_at=T0, balance_baseline_usd=D("31.20"), balance_baseline_at=T0)
    ctx, k, bill = c0_ctx(tmp_path, start)
    k.platform.add_row("old1", created_at=at(60), state="terminated", terminated_at=at(3000),
                       terminated_by="manager")  # fmt: skip
    k.clock.sleep(3100)  # 100 s after the last pod: the bill may still post
    t0 = k.clock.t
    bill.at = lambda t: ("30", [record("old1", T0, gpu="1.20" if t >= t0 + 600 else "0.4")])
    res = ItemResult("c0", "c0")
    assert c18m.c0_balance(ctx, res, (D("31.20"), T0)) == D("30")
    assert res.numbers["balance_read"]["settled_after_last_pod_s"] >= 600
    bill.at = lambda t: ("30", [record("old1", T0, gpu="0.4")])
    with pytest.raises(AcceptanceError, match="not settled"):
        c18m.c0_balance(ctx, ItemResult("c0", "c0"), (D("31.20"), T0))


@pytest.mark.parametrize(("balance", "why"), [("50.01", "> $50"), ("1", "< the session's plan")])
def test_c0_limits_apply_to_the_balance_the_driver_read(balance: str, why: str) -> None:
    plan = m4.plan_verdict("8b", m4.run_order("8b"), [], M4Start(), T0, lease_ttl_s=1200)
    with pytest.raises(AcceptanceError, match=why.replace("$", r"\$")):
        m4.check_balance(D(balance), plan, at_start=None)
    m4.check_balance(D("23.5"), plan, at_start=None)
    with pytest.raises(AcceptanceError, match="below today's balance"):
        m4.check_balance(D("23.5"), plan, at_start=D("20"))


def test_c0_without_a_baseline_reads_once_and_records_it(tmp_path: Path) -> None:
    ctx, _, bill = c0_ctx(tmp_path, M4Start())
    res = ItemResult("c0", "c0")
    assert c18m.c0_balance(ctx, res, None) == D("30")
    # Not checked against a bill here, and recorded so: C18's identity is the check.
    assert res.numbers["balance_read"]["settled"] is None
    assert res.numbers["balance_read"]["basis"] == c18m.NO_BASELINE
    assert PRICE_8B and bill.reads == 1


def test_c0_without_a_baseline_refuses_an_answer_with_a_problem(tmp_path: Path) -> None:
    ctx, _, bill = c0_ctx(tmp_path, M4Start())
    bill.raw = lambda t: answer("30", [record("pod1", T0, gpu="1")], count=2)
    with pytest.raises(AcceptanceError, match="not read cleanly"):
        c18m.c0_balance(ctx, ItemResult("c0", "c0"), None)


def test_c18_takes_c0s_unchecked_first_baseline_and_its_identity_checks_it(
    tmp_path: Path,
) -> None:
    """M4's first C0 had no baseline: its read was recorded unchecked. C18 takes it as the
    window's base, says so, and settles only if it was right."""
    ctx, k, bill = session(tmp_path)
    ctx.results["c0"].numbers["balance_read"] = {"settled": None, "basis": c18m.NO_BASELINE}
    bill_of(ctx, k, bill, billed=spend_of(ctx))
    res = run_c18(ctx, k)
    assert res.status == PENDING, res.notes
    assert any("C18's identity is that check" in n for n in res.notes)
    ctx2, k2, bill2 = session(tmp_path / "wrong")
    ctx2.results["c0"].numbers["balance_read"] = {"settled": None, "basis": c18m.NO_BASELINE}
    bill_of(ctx2, k2, bill2, billed=spend_of(ctx2))
    # $0.02 gone from the balance that no pod's bill holds: C0's base was not settled.
    bill2.balance = str(D(bill2.balance or "0") - D("0.02"))
    assert run_c18(ctx2, k2).status == "FAIL"
