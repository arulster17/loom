"""The PR job `flake-check`'s report step (plan R15, FU5): its real `run` text from ci.yml,
run with `bash -e` over the files the 10 `flake-session` jobs upload: each one pytest
session of pytest-repeat's `--count 2` (main and perf JUnit files) and the lists of the
tests the session selected and of the out-of-scope ones. The check fails, never warns,
when a test failed a run or ran fewer than 20 times, or a session did not report (audit
2.14, 2026-12-05)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
CI = ROOT / ".github" / "workflows" / "ci.yml"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash") or not shutil.which("python3"),
    reason="needs bash and python3, as on the CI runner",
)

TESTS = ("test_a", "test_b", "test_c")
PERF = ("test_p",)  # in the perf JUnit files
CLASSNAME = "services.x.tests.test_x"


def report_step() -> str:
    """The `run` text of flake-check's report step, which must read the downloaded
    session files under `junit/`."""
    check: dict[str, Any] = yaml.safe_load(CI.read_text())["jobs"]["flake-check"]
    steps = [s for s in check.get("steps") or [] if "flaky_report.py" in str(s.get("run") or "")]
    assert len(steps) == 1, f"flake-check: expected one flaky_report.py step, got {len(steps)}"
    run = str(steps[0]["run"])
    assert "junit/flake-[0-9]*.xml" in run, "the report step does not read junit/flake-N.xml"
    return run


Outcome = dict[tuple[str, int], str]  # (test, copy) -> "fail" | "skip" | "missing"


def junit_file(path: Path, tests: tuple[str, ...], outcome: Outcome) -> None:
    """One run's JUnit file: each test twice (`[1-2]`, `[2-2]`) unless `outcome` says."""
    cases = []
    for name in tests:
        for copy in (1, 2):
            how = outcome.get((name, copy), "pass")
            if how == "missing":
                continue
            body = {"pass": "", "fail": '<failure message="boom">x</failure>', "skip": "<skipped/>"}
            cases.append(
                f'<testcase classname="{CLASSNAME}" name="{name}[{copy}-2]"'
                f' time="0.01">{body[how]}</testcase>'
            )
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
        + "".join(cases)
        + "</testsuite></testsuites>"
    )


def run_report(
    tmp_path: Path,
    sessions: int,
    result: str = "success",
    outcomes: dict[int, Outcome] | None = None,
    extra_ids: tuple[str, ...] = (),
    excluded: tuple[str, ...] = (),
    tests: tuple[str, ...] = TESTS,
    perf: tuple[str, ...] = PERF,
    ids_of: dict[int, tuple[str, ...]] | None = None,
) -> tuple[int, str, str]:
    """Run the step in tmp_path with `sessions` sessions' files; `outcomes[i]` changes
    session i's results, `ids_of[i]` its list of selected tests. Returns (rc, output,
    summary)."""
    script = report_step()
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "flaky_report.py", tmp_path / "scripts" / "flaky_report.py")
    junit = tmp_path / "junit"
    junit.mkdir()
    for i in range(1, sessions + 1):
        outcome = (outcomes or {}).get(i, {})
        junit_file(junit / f"flake-{i}.xml", tests, outcome)
        junit_file(junit / f"flake-perf-{i}.xml", perf, outcome)
        selected = (ids_of or {}).get(i, (*tests, *perf, *extra_ids))
        (junit / f"flake-ids-{i}.txt").write_text(
            "".join(f"services/x/tests/test_x.py::{t}\n" for t in selected)
        )
        (junit / f"flake-excluded-{i}.txt").write_text(
            "".join(f"services/x/tests/test_n.py::{t}\n" for t in excluded)
        )
    summary = tmp_path / "summary.md"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "SESSIONS": result}
    proc = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    text = summary.read_text() if summary.exists() else ""
    return proc.returncode, proc.stdout + proc.stderr, text


def test_no_junit_file_fails(tmp_path: Path) -> None:
    rc, out, _ = run_report(tmp_path, 0)
    assert rc == 1, out
    assert "every session was killed or failed" in out


def test_all_ten_sessions_give_20_runs_per_test(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 10)
    assert rc == 0, out
    assert "10 of 10 sessions" in out
    assert f"{len(TESTS) + len(PERF)} tests" in out and "each test ran 20 to 20 times" in out
    assert "**0 flaky**" in out
    assert "::warning::" not in out and "::error::" not in out
    assert "each test ran 20 to 20 times" in summary, "report not added to the step summary"


def test_a_missing_session_fails(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 9)
    assert rc == 1, out
    assert "::error::every session must report: only 9 of 10 JUnit files" in out
    assert "each test ran 18 to 18 times" in out
    assert f"{len(TESTS) + len(PERF)} tests ran fewer than 20 times" in out
    assert "ran fewer than 20 times" in summary


def test_a_test_short_of_20_runs_fails(tmp_path: Path) -> None:
    """10 sessions reported, but one copy of a test is missing (the run stopped before
    it): 19 runs is a failure, named in the report."""
    rc, out, summary = run_report(tmp_path, 10, outcomes={5: {("test_c", 2): "missing"}})
    assert rc == 3, out
    assert f"`{CLASSNAME}::test_c`: 19 passed, 0 failed, 0 skipped" in summary


def test_a_test_skipped_in_some_runs_fails(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 10, outcomes={2: {("test_a", 1): "skip"}})
    assert rc == 3, out
    assert f"`{CLASSNAME}::test_a`: 19 passed, 0 failed, 1 skipped" in summary


def test_a_test_failing_every_run_fails(tmp_path: Path) -> None:
    every = {i: {("test_b", 1): "fail", ("test_b", 2): "fail"} for i in range(1, 11)}
    rc, out, summary = run_report(tmp_path, 10, outcomes=every)
    assert rc == 1, out
    assert "**0 flaky**" in out and "1 failed every run" in out
    assert f"`{CLASSNAME}::test_b`: 0 passed, 20 failed" in summary


def test_a_perf_test_short_of_20_runs_fails(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 10, outcomes={7: {("test_p", 1): "missing"}})
    assert rc == 3, out
    assert f"`{CLASSNAME}::test_p`: 19 passed" in summary


def test_a_selected_test_no_junit_file_holds_fails(tmp_path: Path) -> None:
    """A test the sessions selected that never ran (deselected or lost) ran 0 times."""
    rc, out, summary = run_report(tmp_path, 10, extra_ids=("test_gone",))
    assert rc == 3, out
    assert f"`{CLASSNAME}::test_gone`: 0 passed, 0 failed, 0 skipped" in summary


def test_out_of_scope_tests_are_named_not_checked(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 10, excluded=("test_downloads",))
    assert rc == 0, out
    assert "NOT flake-checked (scope exclusion" in summary
    assert "`services.x.tests.test_n::test_downloads`" in summary


def test_only_out_of_scope_tests_is_not_a_pass(tmp_path: Path) -> None:
    """Every changed test is network or acceptance: nothing was flake-checked, so the check
    cannot pass (the tests are named, and the check fails)."""
    rc, out, summary = run_report(tmp_path, 10, excluded=("test_downloads",), tests=(), perf=())
    assert rc == 3, out
    assert "No test in scope ran (the changed tests are all out of scope" in summary
    assert "`services.x.tests.test_n::test_downloads`" in summary


def test_id_lists_that_differ_or_miss_tests_fail(tmp_path: Path) -> None:
    """A session's list differing from the others', or lists missing a test that ran
    (empty lists, if `--collect-only`'s output changed), cannot show the selection."""
    rc, out, summary = run_report(tmp_path, 10, ids_of={6: ("test_a",)})
    assert rc == 3, out
    assert "the sessions' selected-test lists differ" in summary
    empty = {i: () for i in range(1, 11)}
    (tmp_path / "empty").mkdir()
    rc, out, summary = run_report(tmp_path / "empty", 10, ids_of=empty)
    assert rc == 3, out
    assert f"{len(TESTS) + len(PERF)} tests in the JUnit files are in no selected-test" in summary


def test_a_copy_failing_in_one_session_is_flaky(tmp_path: Path) -> None:
    rc, out, summary = run_report(tmp_path, 10, outcomes={4: {("test_b", 2): "fail"}})
    assert rc == 1, out
    assert "**1 flaky**" in out
    assert f"`{CLASSNAME}::test_b`: 19 passed, 1 failed" in out
    assert "**1 flaky**" in summary


def test_a_failed_session_job_fails_the_check(tmp_path: Path) -> None:
    rc, out, _ = run_report(tmp_path, 10, result="failure")
    assert rc == 1, out
    assert "a flake-session job failed" in out
    assert "**0 flaky**" in out, "the report still runs over the files the sessions wrote"
