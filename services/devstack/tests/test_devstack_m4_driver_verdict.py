"""`loom-m4-acceptance verdict` (docs/phase1-m4-spec.md §3, §7, §9 Q11): M4 passes only
when the box's rehearsal, the 8B's and the 70B's own reports (each recomputed from its
items: NOT RUN, a missing item, an `--only` report never pass), all of one release, the
last teardown (C18 PASS in mode m3) and m4-start.json (M4's start, the FP8 smoke passed)
hold. Exit 0 passed, 1 a failure, 4 incomplete. Pure: JSON files in a directory."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_c18
from loom_devstack.m4_session import START_FILE, M4Start, SmokeRun, SmokeStart

RELEASE = "a" * 40
DOMAIN = "example.test"
PUBLIC = f"https://api.{DOMAIN}/v1"
NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)
CUT = {"cut_fired": True, "bytes_at_cut": 700_000, "bytes_source": "gateway_log"}
BASELINE_AT = NOW - dt.timedelta(days=1)  # M4's start, the first paid C0's balance
# Each report's C18 time: the 8B's, then the 70B's, then the last teardown's.
C18_AT = {
    "rehearse": NOW - dt.timedelta(days=2),
    "8b": NOW - dt.timedelta(hours=20),
    "70b": NOW - dt.timedelta(hours=2),
    "teardown": NOW - dt.timedelta(hours=1),
}


def report(phase: str, **status: str) -> dict[str, Any]:
    items = [
        {"item": i, "title": i, "status": status.get(i, "PASS"), "numbers": {}, "notes": []}
        for i in sorted(m4.expected_items(phase))
    ]
    for i in items:
        if i["item"] == "c18":
            i["numbers"] = {"checked_at": C18_AT[phase].isoformat()}
    if phase == "70b":
        items.append({"item": "c15", "title": "c15", "status": "N/A", "numbers": {}, "notes": []})
    passed = all(i["status"] in ("PASS", "N/A") for i in items)
    return {
        "driver": "loom-m4-acceptance",
        "phase": phase,
        "model": m4.MODEL_OF[phase],
        "release": RELEASE,
        "passed": passed,
        "stop": None,
        "items": items,
        "session": {"c5b": dict(CUT), "gateway_url": PUBLIC},
    }


LAST_POD_GONE = C18_AT["70b"] - dt.timedelta(minutes=5)
LATE_FROM = LAST_POD_GONE + dt.timedelta(hours=25)  # D8: M4's late re-read (§9 Q17)


def teardown(
    mode: str = "m3",
    *,
    checked_at: dt.datetime | None = C18_AT["teardown"],
    window_from: dt.datetime | None = BASELINE_AT,
    late_at: dt.datetime | None = LATE_FROM + dt.timedelta(minutes=10),
    money_step: bool = True,
) -> dict[str, Any]:
    late_reads = (
        []
        if late_at is None
        else [{"outcome": "pass", "answer": {"looked_at": late_at.isoformat()}}]
    )
    return {
        "driver": "loom-m4-acceptance",
        "phase": "teardown",
        "model": m4.MODEL_OF["8b"],
        "release": None,
        "passed": True,
        "stop": None,
        "items": [
            {
                "item": "c18",
                "title": "c18",
                "status": "PASS",
                "numbers": {
                    "serving_mode": mode,
                    "checked_at": None if checked_at is None else checked_at.isoformat(),
                    "balance_window_from": None if window_from is None else window_from.isoformat(),
                    "money_step": {"file": m4_c18.MONEY_FILE} if money_step else None,
                    "late_needed": {
                        "not_before": LATE_FROM.isoformat(),
                        "last_pod_gone_at": LAST_POD_GONE.isoformat(),
                    },
                    "late_reads": late_reads,
                },
                "notes": [],
            }
        ],
        "session": {},
    }


def box(tmp_path: Path, **docs: dict[str, Any] | None) -> Path:
    full: dict[str, dict[str, Any] | None] = {
        "rehearse": report("rehearse"),
        "8b": report("8b"),
        "70b": report("70b"),
        "teardown": teardown(),
    }
    full.update(docs)
    for phase, doc in full.items():
        if doc is not None:
            (tmp_path / f"m4-{phase}.json").write_text(json.dumps(doc))
    M4Start(
        started_at=BASELINE_AT,
        # The bench's record shows the smoke passed on the release's commit (§9 answer 21),
        # and it began a minute after the start the check allowed on that release.
        fp8_smoke_runs=[
            SmokeRun(
                "smoke-1",
                Decimal("0.93"),
                commit=RELEASE,
                passed=True,
                started_at=BASELINE_AT + dt.timedelta(minutes=1),
            )
        ],
        fp8_smoke_starts=[SmokeStart(RELEASE, BASELINE_AT)],
        balance_baseline_usd=Decimal("50.00"),
        balance_baseline_at=BASELINE_AT,
    ).save(tmp_path / START_FILE)
    return tmp_path


def verdict(d: Path) -> tuple[dict[str, Any], int]:
    return m4.m4_verdict(d, DOMAIN, RELEASE, NOW)


def test_a_full_set_passes(tmp_path: Path) -> None:
    doc, code = verdict(box(tmp_path))
    assert code == 0 and doc["passed"] is True, doc
    assert doc["failures"] == [] and doc["incomplete"] == []
    assert doc["release"] == RELEASE and doc["current_release"] == RELEASE


def test_the_70bs_own_report_is_rechecked(tmp_path: Path) -> None:
    """The old driver re-read only the 8B's report (before the 70B): a 70B whose C19 was
    NOT RUN exited 0 and nothing read it again."""
    doc, code = verdict(box(tmp_path, **{"70b": report("70b", c19="NOT RUN")}))
    assert code == 4 and not doc["passed"]
    assert any("m4-70b.json" in p and "c19 NOT RUN" in p for p in doc["incomplete"]), doc


def test_a_failed_item_fails(tmp_path: Path) -> None:
    doc, code = verdict(box(tmp_path, **{"70b": report("70b", c10="FAIL")}))
    assert code == 1 and any("c10 FAIL" in p for p in doc["failures"]), doc


def test_a_missing_report_is_incomplete(tmp_path: Path) -> None:
    doc, code = verdict(box(tmp_path, **{"70b": None}))
    assert code == 4 and any("no m4-70b.json" in p for p in doc["incomplete"]), doc


def test_the_teardown_must_have_seen_mode_m3(tmp_path: Path) -> None:
    doc, code = verdict(box(tmp_path, teardown=teardown("m4")))
    assert code == 1 and any("mode m3" in p for p in doc["failures"]), doc


@pytest.mark.parametrize(
    ("td", "why"),
    [
        # Run after the 8B, before the 70B: the last switch to m3 and the 70B's teardown
        # were never checked (the stale teardown the old verdict accepted).
        (teardown(checked_at=C18_AT["8b"] + dt.timedelta(hours=1)), "not the last teardown"),
        # Left over from an earlier M4 attempt, before both sessions.
        (teardown(checked_at=C18_AT["8b"] - dt.timedelta(days=1)), "not the last teardown"),
        (teardown(checked_at=None), "cannot be dated"),
        # Its balance window does not start at M4's baseline: not all of M4 reconciled.
        (teardown(window_from=C18_AT["8b"]), "not M4's baseline"),
        (teardown(window_from=None), "not M4's baseline"),
    ],
)
def test_a_teardown_that_is_not_the_last_one_is_incomplete(
    tmp_path: Path, td: dict[str, Any], why: str
) -> None:
    doc, code = verdict(box(tmp_path, teardown=td))
    assert code == 4 and not doc["passed"], doc
    assert any(why in p for p in doc["incomplete"]), doc


@pytest.mark.parametrize(
    ("td", "why"),
    [
        (teardown(late_at=None), "no passed late re-read"),
        # A late re-read before 25 h after M4's last pod does not count (D8).
        (teardown(late_at=LATE_FROM - dt.timedelta(minutes=1)), "no passed late re-read"),
        (teardown(money_step=False), "holds no money step"),
    ],
)
def test_the_teardowns_named_parts_are_needed(tmp_path: Path, td: dict[str, Any], why: str) -> None:
    """D8 and D9 (§9 Q17): M4 cannot pass without the money step's record and a passed
    late re-read made at least 25 h after the last pod was gone."""
    doc, code = verdict(box(tmp_path, teardown=td))
    assert code == 4 and any(why in p for p in doc["incomplete"]), doc


def test_a_teardown_needs_dated_session_reports(tmp_path: Path) -> None:
    undated = report("70b")
    for i in undated["items"]:
        if i["item"] == "c18":
            i["numbers"] = {}
    doc, code = verdict(box(tmp_path, **{"70b": undated}))
    undated_msg = "m4-70b.json: its C18 has no checked_at"
    assert code == 4 and any(undated_msg in p for p in doc["incomplete"]), doc


def test_mixed_releases_are_refused(tmp_path: Path) -> None:
    other = {**report("70b"), "release": "b" * 40}
    doc, code = verdict(box(tmp_path, **{"70b": other}))
    assert code == 1 and any("different releases" in p for p in doc["failures"]), doc


def test_a_70b_c15_na_is_planned_but_another_na_is_not(tmp_path: Path) -> None:
    doc, code = verdict(box(tmp_path, **{"70b": report("70b", c3="N/A")}))
    assert code == 4 and any("c3 N/A" in p for p in doc["incomplete"]), doc


@pytest.mark.parametrize(
    "cut",
    [
        {**CUT, "bytes_source": "estimate"},
        {**CUT, "bytes_at_cut": None},
        {"cut_fired": True},
        {**CUT, "bytes_at_cut": 6_000_000},
    ],
)
def test_a_c5b_cut_not_measured_under_6_mb_fails(tmp_path: Path, cut: dict[str, Any]) -> None:
    doc8 = report("8b")
    doc8["session"]["c5b"] = cut
    doc, code = verdict(box(tmp_path, **{"8b": doc8}))
    assert code == 1 and any("m4-8b.json's C5b" in p for p in doc["failures"]), doc


def test_no_passed_smoke_is_incomplete(tmp_path: Path) -> None:
    d = box(tmp_path)
    M4Start(started_at=NOW).save(d / START_FILE)
    doc, code = verdict(d)
    assert code == 4 and any("FP8 smoke" in p for p in doc["incomplete"]), doc


@pytest.mark.parametrize(
    "runs",
    [
        # A pass on another release's commit is not this release's smoke (§9 answer 21).
        [SmokeRun("smoke-1", Decimal("0.93"), commit="b" * 40, passed=True)],
        # A run whose result and commit are not recorded (given by id and cost alone).
        [SmokeRun("smoke-1", Decimal("0.93"))],
        # A failed run on the release's commit.
        [SmokeRun("smoke-1", Decimal("0.93"), commit=RELEASE, passed=False)],
    ],
)
def test_only_a_recorded_pass_on_the_release_counts(tmp_path: Path, runs: list[SmokeRun]) -> None:
    d = box(tmp_path)
    # The old flag alone (a pass with no run or commit named) no longer counts either.
    M4Start(started_at=BASELINE_AT, fp8_smoke_runs=runs, fp8_smoke_passed=True).save(d / START_FILE)
    doc, code = verdict(d)
    assert code != 0 and any("passed on the release's commit" in p for p in doc["incomplete"])


def test_an_unanswered_smoke_start_or_a_run_after_a_pass_is_incomplete(tmp_path: Path) -> None:
    # The driver's own list of smoke runs (§9 answer 21): a start the check allowed with no
    # run record after it, or a counted run on a passed run's commit after that pass.
    d = box(tmp_path)
    start = M4Start.load(d / START_FILE)
    start.with_start(SmokeStart(RELEASE, NOW)).save(d / START_FILE)
    doc, code = verdict(d)
    assert code == 4 and any("no run record that began" in p for p in doc["incomplete"]), doc
    # smoke-2 began after smoke-1 passed on the same commit, with no check of its own.
    later = SmokeRun(
        "smoke-2",
        Decimal("0.93"),
        commit=RELEASE,
        passed=False,
        started_at=BASELINE_AT + dt.timedelta(hours=2),
    )
    start.with_runs([later]).save(d / START_FILE)
    doc, code = verdict(d)
    assert code == 4 and any("after run smoke-1 passed" in p for p in doc["incomplete"]), doc
    assert any("each run, counted or not, needs its own check" in p for p in doc["incomplete"]), doc


def test_a_smoke_run_on_another_commit_than_its_allowed_start_is_incomplete(
    tmp_path: Path,
) -> None:
    # The review of 9d6cca0: the check allowed a start on the box's release, and the run
    # that answered it ran on another commit. A later pass on the release does not help.
    d = box(tmp_path)
    start = M4Start.load(d / START_FILE)
    other = SmokeRun("smoke-c", Decimal("0.93"), commit="c" * 40, passed=True, started_at=NOW)
    start.with_runs([other]).with_start(SmokeStart(RELEASE, NOW - dt.timedelta(minutes=1))).save(
        d / START_FILE
    )
    doc, code = verdict(d)
    assert code == 4, doc
    assert any("smoke-c ran on commit cccccccccccc" in p for p in doc["incomplete"]), doc


def test_two_counted_runs_on_one_allowed_start_are_incomplete_in_any_order(
    tmp_path: Path,
) -> None:
    # The review of d884ea4: one start allowed on the release; run s1 from another commit
    # passed, then run s2 on the release passed with no check of its own. Whatever order
    # the runs are in the file, `verdict` reads the same problems.
    s1 = SmokeRun(
        "s1",
        Decimal("0.93"),
        commit="c" * 40,
        passed=True,
        started_at=BASELINE_AT + dt.timedelta(minutes=1),
    )
    s2 = SmokeRun(
        "s2",
        Decimal("0.93"),
        commit=RELEASE,
        passed=True,
        started_at=BASELINE_AT + dt.timedelta(hours=3),
    )
    seen = []
    for runs in ([s1, s2], [s2, s1]):
        (tmp_path / runs[0].run_id).mkdir()
        d = box(tmp_path / runs[0].run_id)
        M4Start(
            started_at=BASELINE_AT,
            fp8_smoke_runs=runs,
            balance_baseline_usd=Decimal("50.00"),
            balance_baseline_at=BASELINE_AT,
            fp8_smoke_starts=[SmokeStart(RELEASE, BASELINE_AT)],
        ).save(d / START_FILE)
        doc, code = verdict(d)
        assert code == 4 and not doc["passed"], doc
        assert any("s1 ran on commit cccccccccccc" in p for p in doc["incomplete"]), doc
        assert any("s1, s2 all began after the one start" in p for p in doc["incomplete"]), doc
        seen.append(sorted(doc["incomplete"]))
    assert seen[0] == seen[1]


def test_cmd_verdict_writes_its_report(tmp_path: Path) -> None:
    d = box(tmp_path)
    args = m4.parser().parse_args(
        ["verdict", "--acceptance-dir", str(d), "--domain", DOMAIN, "--release", RELEASE]
    )
    assert m4.cmd_verdict(args) == 0
    assert json.loads((d / m4.VERDICT_FILE).read_text())["passed"] is True
