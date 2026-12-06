"""The PR job `flake-session`'s pytest step (plan R15, FU5): its real `run` text from
ci.yml, run with `bash -e` against a fake pytest, for each exit status pytest can give.
The step first lists the tests the two runs select and the out-of-scope ones
(`--collect-only`), then runs the main run under CPU load and the `perf` run alone. A
failing test or an empty selection does not fail the job (flake-check judges); a run that
hits its time limit fails the job, after both runs (audit 2.14, 2026-12-05: never a
warning); a failed collection or any other status fails it too."""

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
    sys.platform == "win32" or not shutil.which("bash"),
    reason="needs bash, as on the CI runner",
)

# What the fake `.venv/bin/python` must be called with in session 3 (the design's
# command lines), in this order: the main run, then the perf run.
EXPECTED_MAIN = [
    "-m",
    "pytest",
    "-q",
    "-n",
    "auto",
    "--count",
    "2",
    "--repeat-scope",
    "session",
    "-m",
    "not network and not acceptance and not perf",
    "--junitxml=flake-3.xml",
    "tests/test_x.py",
]
EXPECTED_PERF = [
    "-m",
    "pytest",
    "-q",
    "-n",
    "0",
    "--count",
    "2",
    "--repeat-scope",
    "session",
    "-m",
    "perf and not network and not acceptance",
    "--junitxml=flake-perf-3.xml",
    "tests/test_x.py",
]

# The fake python: a `--collect-only` call prints one test id (exit FAKE_COLLECT_EXIT);
# every other call is a run: its arguments go to $RUNS/<n>.txt, and it exits FAKE_EXIT
# (the main run, the first) or FAKE_PERF_EXIT (the perf run, the second).
FAKE_PYTHON = """\
case " $* " in
  *" --collect-only "*) echo "tests/test_x.py::test_a"; exit "${FAKE_COLLECT_EXIT:-0}" ;;
esac
mkdir -p "$RUNS"
n=$(( $(ls "$RUNS" | wc -l) + 1 ))
printf '%s\\n' "$@" > "$RUNS/$n.txt"
if [ "$n" = 1 ]; then exit "$FAKE_EXIT"; else exit "$FAKE_PERF_EXIT"; fi
"""


def session_steps() -> list[dict[str, Any]]:
    job: dict[str, Any] = yaml.safe_load(CI.read_text())["jobs"]["flake-session"]
    return list(job.get("steps") or [])


def session_step() -> str:
    """The `run` text of flake-session's step that calls pytest."""
    steps = [s for s in session_steps() if "pytest" in str(s.get("run") or "")]
    assert len(steps) == 1, f"flake-session: expected one pytest step, got {len(steps)}"
    return str(steps[0]["run"])


def write_exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def run_session(
    tmp_path: Path, fake_exit: int, perf_exit: int = 0, collect_exit: int = 0
) -> tuple[int, str, list[list[str]]]:
    """Run the step in tmp_path with a fake pytest; returns (rc, stdout + stderr, the
    arguments of each run in order)."""
    script = session_step()
    tmp_path.mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    # No busy loops in tests: `seq 0` prints nothing, so the step starts none.
    write_exe(bin_dir / "nproc", "echo 0\n")
    write_exe(tmp_path / ".venv" / "bin" / "python", FAKE_PYTHON)
    runs_dir = tmp_path / "runs"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SESSION": "3",
        "FLAKE_FILES": "tests/test_x.py",
        "FAKE_EXIT": str(fake_exit),
        "FAKE_PERF_EXIT": str(perf_exit),
        "FAKE_COLLECT_EXIT": str(collect_exit),
        "RUNS": str(runs_dir),
    }
    proc = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    files = sorted(runs_dir.glob("*.txt"), key=lambda f: int(f.stem)) if runs_dir.exists() else []
    return proc.returncode, proc.stdout + proc.stderr, [f.read_text().splitlines() for f in files]


@pytest.mark.parametrize("fake_exit", [0, 1, 5])
def test_pass_fail_or_nothing_to_repeat_passes_quietly(tmp_path: Path, fake_exit: int) -> None:
    rc, out, runs = run_session(tmp_path, fake_exit, perf_exit=fake_exit)
    assert rc == 0, f"pytest exit {fake_exit} must not fail the session job:\n{out}"
    assert "::warning::" not in out and "::error::" not in out
    assert len(runs) == 2, runs


@pytest.mark.parametrize("fake_exit", [124, 137])
def test_main_run_at_its_time_limit_fails_the_job(tmp_path: Path, fake_exit: int) -> None:
    rc, out, runs = run_session(tmp_path, fake_exit)
    assert rc != 0, f"a session at its limit (exit {fake_exit}) must fail its job:\n{out}"
    assert "::error::session 3: the main run hit its 7-minute limit" in out, out
    assert "split the PR or add sessions (never fewer runs)" in out
    assert len(runs) == 2, f"the perf run must still run (its evidence counts): {runs}"
    assert "::warning::" not in out


@pytest.mark.parametrize("fake_exit", [124, 137])
def test_perf_run_at_its_time_limit_fails_the_job(tmp_path: Path, fake_exit: int) -> None:
    rc, out, _ = run_session(tmp_path, 0, perf_exit=fake_exit)
    assert rc != 0, out
    assert "::error::session 3: the perf run hit its 4-minute limit" in out, out


@pytest.mark.parametrize("fake_exit", [2, 3])
def test_other_status_fails_the_job(tmp_path: Path, fake_exit: int) -> None:
    rc, out, _ = run_session(tmp_path, fake_exit)
    assert rc != 0, out
    assert f"pytest exited {fake_exit} (main run)" in out
    rc, out, _ = run_session(tmp_path / "perf", 0, perf_exit=fake_exit)
    assert rc != 0, out
    assert f"pytest exited {fake_exit} (perf run)" in out


def test_a_failed_collection_fails_the_job_before_any_run(tmp_path: Path) -> None:
    rc, out, runs = run_session(tmp_path, 0, collect_exit=2)
    assert rc != 0, out
    assert "pytest --collect-only exited 2" in out
    assert runs == []


def test_pytest_gets_the_session_command_lines(tmp_path: Path) -> None:
    _, out, runs = run_session(tmp_path, 0)
    assert len(runs) == 2, f"the step did not run the main and the perf run:\n{out}"
    for args, expected in zip(runs, (EXPECTED_MAIN, EXPECTED_PERF), strict=True):
        assert args[:2] == ["-m", "pytest"], args
        assert args[-1] == "tests/test_x.py", args
        # Each expected word, in order (other flags may sit between them).
        rest = iter(args)
        missing = [word for word in expected if word not in rest]
        assert not missing, f"missing or out of order: {missing}; got {args}"
    # The lists flake-check judges by, one collection each: the tests the two runs select
    # (each must run 20 times), and the ones out of scope. (That their marker expressions
    # match the runs' is test_devstack_ci_flaky.py's.)
    ids = (tmp_path / "flake-ids-3.txt").read_text().splitlines()
    assert ids == ["tests/test_x.py::test_a"], ids
    excluded = (tmp_path / "flake-excluded-3.txt").read_text().splitlines()
    assert excluded == ["tests/test_x.py::test_a"], excluded


def test_upload_tolerates_a_missing_file_and_reruns() -> None:
    upload = "actions/upload-artifact@"
    uploads = [s for s in session_steps() if str(s.get("uses", "")).startswith(upload)]
    assert len(uploads) == 1, f"flake-session: expected one upload step, got {len(uploads)}"
    with_ = uploads[0].get("with") or {}
    assert with_.get("if-no-files-found") == "ignore", with_
    assert with_.get("overwrite") is True, with_
