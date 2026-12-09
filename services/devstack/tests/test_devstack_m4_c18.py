"""M4's C18 and C0's settled balance (docs/phase1-m4-spec.md §4 C0 and C18, §9 Q14: the
user's D4-D7 of 2026-12-09), on the driver kit's fakes; nothing waits (the fake clock
moves only when slept on) and nothing calls RunPod.

- the rule's pure parts: reading RunPod's answer, "settled" (the balance's drop equals
  RunPod's per-pod bill within $0.0001), the over- and under-count limits;
- the rule on the stored data of the 8B session of 2026-12-09 (release 24324b4) and of
  M4 through 2026-12-05 (numbers copied from the evidence files named beside them);
- C18 as an item: the automated and MANUAL halves, the money half's wait, PENDING until
  the look, the teardown in mode m3 (no RunPod key: NOT RUN, naming the check);
- the look (`c18-look`): its judgement and the report it rewrites;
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
from loom_devstack.m4_session import PENDING, M4Report, M4Start, NotRun, Pending, SessionCtx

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


@pytest.mark.parametrize(
    ("look", "outcome"),
    [
        # look-c18.json and console-c18-late.txt: the explorer's date picker said "Dec 1 ->
        # 8" (local dates: up to 2026-12-09T08:00Z) and listed no row of the session.
        ({"looked_at": "2026-12-09T01:23:05Z", "shown_from": "2026-12-01T08:00:00Z",
          "shown_to": "2026-12-09T08:00:00Z", "hour_totals": {}}, "not made"),
        ({"looked_at": "2026-12-09T02:39:29Z", "shown_from": "2026-12-01T08:00:00Z",
          "shown_to": "2026-12-09T08:00:00Z", "hour_totals": {}}, "not made"),
        # console-c18-look3.txt: the session's two hours listed ($0.824 at 00:00Z, $0.412
        # at 01:00Z; Daily Dec 9 $1.236), no data-transfer line, but made at 09:30Z, before
        # the UTC day 2026-12-09 ended: not the whole day (D7), so not made.
        ({"looked_at": "2026-12-09T09:30:30Z", "shown_from": "2026-12-01T00:00:00Z",
          "shown_to": "2026-12-09T09:00:00Z",
          "hour_totals": {"2026-12-09T00:00:00Z": "0.824", "2026-12-09T01:00:00Z": "0.412"}},
         "not made"),
    ],
)  # fmt: skip
def test_the_8b_session_of_2026_12_09_had_no_look_that_decides(
    look: dict[str, Any], outcome: str
) -> None:
    """The three stored looks of the failed session under the corrected look rule: none
    decides C18 (the day 2026-12-09 had not ended by any of them), so on the corrected
    rule C18 would be PENDING; the recorded FAIL of 24324b4 stands in any case."""
    late = stored_read("late", pods={"session-8b-1"}, since=SINCE)
    need = c18m.look_needed(late, SINCE, GONE)
    assert need["from"] == "2026-12-09T00:00:00+00:00"
    assert need["to"] == "2026-12-10T00:00:00+00:00"
    assert need["not_before"] == "2026-12-10T01:00:00+00:00"
    item = {
        "item": "c18",
        "status": PENDING,
        "numbers": {"checked_at": C18_CHECKED_8B, "look_needed": need},
    }
    answer_ = {"looked_by": "the operator", "data_transfer_line": False, **look}
    now = dt.datetime(2026, 12, 9, 10, tzinfo=dt.UTC)
    got, why = c18m.judge_look(item, answer_, now)
    assert got == outcome and "before 2026-12-10T01:00:00+00:00" in why[0], why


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
    # D7: the session's whole UTC day (T0 is 12:00Z), looked at once it ended plus the
    # page's hour of lag; the Total of the hour RunPod billed the pod in, to quote.
    assert n["look_needed"] == {
        "from": at(-12 * 3600).isoformat(),
        "to": at(12 * 3600).isoformat(),
        "not_before": at(13 * 3600).isoformat(),
        "hours": {at(0).isoformat(): str(billed)},
    }
    assert "c18-look --phase 8b" in res.notes[-1] and at(13 * 3600).isoformat() in res.notes[-1]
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


def teardown(tmp_path: Path, **flags: Any) -> tuple[SessionCtx, Kit, FakeBilling]:
    base = M4Start(
        started_at=at(-7200), balance_baseline_usd=D("20"), balance_baseline_at=at(-7200)
    )
    ctx, k = make_ctx(tmp_path, phase="teardown", start=base)
    box(k, **flags)
    k.platform.add_row("pod1", created_at=at(10), ready=True)
    k.clock.sleep(3600)
    ctx.report.stopping = ctx.stop_and_wait("teardown")
    return ctx, k, FakeBilling(k, balance="20")


def write_c18_report(ctx: SessionCtx, name: str, checked: dt.datetime) -> None:
    doc = {
        "items": [
            {
                "item": "c18",
                "numbers": {"checked_at": checked.isoformat(), "runpod_pods": [], "lease_keys": []},
            }
        ]
    }
    ctx.acceptance_dir.mkdir(parents=True, exist_ok=True)
    (ctx.acceptance_dir / name).write_text(json.dumps(doc))


def test_teardown_in_mode_m3_cannot_read_the_balance_so_c18_is_not_run(tmp_path: Path) -> None:
    """Mode m3: no RunPod key in the poolmgr container. The pods and the lease prefix come
    from an earlier C18; the money check cannot be made, so C18 is NOT RUN and says so,
    never a pass (how the teardown reads the balance is the user's choice, §9 Q14)."""
    ctx, k, bill = teardown(
        tmp_path, p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True
    )
    write_c18_report(ctx, "m4-70b.json", at(3700))
    res = run_c18(ctx, k)
    assert res.status == "NOT RUN", res.notes
    assert "money check was not made" in res.notes[-1] and "no RunPod key" in res.notes[-1]
    assert res.numbers["earlier_c18"]["file"] == "m4-70b.json"
    assert bill.reads == 0


def test_teardown_in_an_m4_mode_asks_for_the_switch(tmp_path: Path) -> None:
    ctx, k, _ = teardown(tmp_path)
    res = run_c18(ctx, k, manual=None)
    assert res.status == "FAIL" and "not in mode m3 yet" in res.notes[0]


def test_teardown_with_a_key_reconciles_all_of_m4(tmp_path: Path) -> None:
    """Were the teardown able to read (a key in mode m3, the user's choice): its window is
    M4's baseline, every M4 pod's bill."""
    ctx, k, bill = teardown(tmp_path, mock_backend=True)
    spend = D(c18m.spend_micros(ctx.rows(), at(-7200), ctx.clock.now())) / 1_000_000
    bill.balance = str(D("20") - spend)
    bill.records = [record("pod1", T0, gpu=str(spend))]
    res = run_c18(ctx, k)
    assert res.status == PENDING, res.notes
    assert res.numbers["balance_window_from"] == at(-7200).isoformat()
    assert res.numbers["money"]["base_usd"] == "20"


# ---------------------------------------------------------------------------- the look


def pending_doc(phase: str = "8b") -> dict[str, Any]:
    items = [
        {"item": i, "title": i, "status": "PASS", "numbers": {}, "notes": []}
        for i in m4.run_order(phase) + ([m4.RENEWAL] if phase in ("8b", "70b") else [])
    ]
    for i in items:
        if i["item"] == "c18":
            i["status"] = PENDING
            # A session on T0's UTC day (2026-12-07), its pod billed in T0's hour.
            i["numbers"] = {
                "checked_at": at(3600).isoformat(),
                "look_needed": {
                    "from": DAY_START.isoformat(),
                    "to": DAY_END.isoformat(),
                    "not_before": (DAY_END + dt.timedelta(hours=1)).isoformat(),
                    "hours": {at(0).isoformat(): "1.1702"},
                },
            }
    return {"driver": "loom-m4-acceptance", "phase": phase, "model": m4.MODEL_OF.get(phase, ""),
            "stop": None, "items": items, "passed": False}  # fmt: skip


DAY_START, DAY_END = at(-12 * 3600), at(12 * 3600)  # T0 is 12:00Z
LOOK = {
    "looked_by": "the operator, in the user's Chrome",
    "looked_at": at(49000).isoformat(),  # 1 h 36 min after the day ended
    "shown_from": at(-6 * 86400 - 12 * 3600).isoformat(),  # Daily rows from Dec 1
    "shown_to": DAY_END.isoformat(),  # the last row: the session's UTC day
    "hour_totals": {at(0).isoformat(): "1.170"},  # the page's Total, to $0.001
    "data_transfer_line": False,
    "note": "Daily and Hourly Summary: GPU cloud and Storage only",
}


@pytest.mark.parametrize(
    ("change", "outcome", "status"),
    [
        ({}, "pass", "PASS"),
        ({"hour_totals": {at(0).isoformat(): "1.171"}}, "pass", "PASS"),  # $0.0008 off
        ({"data_transfer_line": True}, "fail", "FAIL"),
        # A line seen on an early look fails too: it is a charge whenever it is seen.
        (
            {
                "data_transfer_line": True,
                "looked_at": at(4000).isoformat(),
                "shown_to": at(3600).isoformat(),
            },
            "fail",
            "FAIL",
        ),
        ({"shown_to": at(40000).isoformat()}, "not made", PENDING),  # rows stop early
        ({"shown_from": at(60).isoformat()}, "not made", PENDING),
        ({"looked_at": at(3000).isoformat()}, "not made", PENDING),  # before C18
        ({"looked_at": at(90000).isoformat()}, "not made", PENDING),  # in the future
        # After C18 but before the day ended (plus the page's hour of lag): the page
        # cannot show the whole day yet, even if every billed hour is listed.
        (
            {"looked_at": at(7200).isoformat(), "shown_to": at(7200).isoformat()},
            "not made",
            PENDING,
        ),
        ({"looked_at": at(46000).isoformat()}, "not made", PENDING),  # inside the lag
        # The date picker's range, not the rows: it ends after the look.
        ({"shown_to": at(50000).isoformat()}, "not made", PENDING),
        ({"hour_totals": {}}, "not made", PENDING),  # the billed hour not quoted
        ({"hour_totals": {at(0).isoformat(): "1.172"}}, "mismatch", PENDING),  # $0.0018 off
        ({"hour_totals": {at(0).isoformat(): "1.169"}}, "mismatch", PENDING),  # $0.0012 off
        ({"hour_totals": "1.170"}, "refused", PENDING),
        ({"hour_totals": {"tomorrow": "1.170"}}, "refused", PENDING),
        ({"hour_totals": {at(0).isoformat(): 1.17}}, "refused", PENDING),  # a float
        ({"data_transfer_line": "false"}, "refused", PENDING),
        ({"looked_by": ""}, "refused", PENDING),
        ({"shown_to": "tomorrow"}, "refused", PENDING),
        ({"looked_by": None}, "refused", PENDING),
    ],
)
def test_the_look_decides_c18(change: dict[str, Any], outcome: str, status: str) -> None:
    doc = pending_doc()
    got = c18m.apply_look(doc, {**LOOK, **change}, at(50000))
    item = c18m.c18_item(doc)
    assert got == outcome and item["status"] == status
    assert item["numbers"]["looks"][-1]["outcome"] == outcome
    assert doc["passed"] is (status == "PASS")
    assert doc["pending"] == ([] if status != PENDING else ["c18"])
    assert M4Report.judged(doc).exit_code == {"PASS": 0, "FAIL": 1, PENDING: 4}[status]


def test_a_look_without_a_key_is_refused_and_a_decided_c18_takes_none() -> None:
    doc = pending_doc()
    assert c18m.apply_look(doc, {k: v for k, v in LOOK.items() if k != "shown_to"}, at(50000)) == (
        "refused"
    )
    assert c18m.apply_look(doc, LOOK, at(50000)) == "pass"
    with pytest.raises(c18m.LookRefused, match="C18 is PASS"):
        c18m.apply_look(doc, LOOK, at(50001))
    with pytest.raises(c18m.LookRefused, match="C18 is PASS"):
        c18m.look_prompt(doc)
    assert len(c18m.c18_item(doc)["numbers"]["looks"]) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="the one-driver lock is fcntl's (Linux)")
def test_cmd_c18_look_rewrites_the_report(tmp_path: Path) -> None:
    from devstack_m4_driver_kit import FakeClock, box_args

    args = box_args(tmp_path, command="c18-look", phase="8b")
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
    for bad in (
        ["c18-look"],
        ["c18-look", "--phase", "rehearse"],
        ["c18-look", "--phase", "8b", "--only", "c1"],
    ):
        with pytest.raises(deploy.Refused):
            deploy.m4_args(bad)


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
