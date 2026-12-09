"""CI's acceptance suites in parallel (`.github/workflows/ci.yml`, 2026-12-09): the matrix
job `acceptance-suite` runs M1 acceptance, M2 acceptance and M4's local rehearsal, one
per leg, each on its own freshly built compose stack, and job `acceptance` (the check
`main`'s branch protection requires) is the verdict over the legs. It must fail unless
every leg succeeded: a failed, cancelled or skipped leg fails it, and it is never itself
skipped. A leg passes only if its own suite's step ran and passed."""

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

# leg -> the words its suite step runs, exactly as the one `acceptance` job ran them.
SUITES = {
    "m1": "uv run loom-m1-acceptance --json m1-acceptance.json",
    "m2": "uv run loom-m2-acceptance --json m2-acceptance.json",
    "m4-rehearsal": "uv run loom-m4-acceptance rehearse --local --json m4-rehearse.json",
}
needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"),
    reason="needs bash, as on the CI runner",
)


def jobs() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(CI.read_text())
    return dict(doc["jobs"])


def suite_job() -> dict[str, Any]:
    job: dict[str, Any] = jobs()["acceptance-suite"]
    return job


def step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    found = [s for s in job["steps"] if s.get("name") == name]
    assert len(found) == 1, f"expected one step {name!r}, got {len(found)}"
    return found[0]


def test_one_leg_per_suite_none_cancels_another() -> None:
    job = suite_job()
    assert job["strategy"]["matrix"] == {"suite": list(SUITES)}
    assert job["strategy"]["fail-fast"] is False
    assert int(job["timeout-minutes"]) <= 60


def test_each_suite_step_runs_on_its_own_leg_only() -> None:
    job = suite_job()
    runs = [s for s in job["steps"] if "acceptance" in str(s.get("run") or "")]
    by_id = {s.get("id"): s for s in runs if "loom-m" in str(s.get("run"))}
    assert set(by_id) == set(SUITES), sorted(map(str, by_id))
    for leg, words in SUITES.items():
        step = by_id[leg]
        assert step["if"] == f"matrix.suite == '{leg}'"
        run = str(step["run"])
        assert "set -o pipefail" in run
        assert words in " ".join(run.split())


def test_every_leg_builds_its_own_stack_and_keeps_its_evidence() -> None:
    job = suite_job()
    runs = [str(s.get("run") or "") for s in job["steps"]]
    assert "docker compose up -d --build --wait --wait-timeout 600" in runs
    logs = step_named(job, "Stack state and logs")
    assert logs["if"] == "always()"
    assert "docker compose logs" in str(logs["run"])
    down = step_named(job, "Tear down")
    assert down["if"] == "always()" and str(down["run"]).strip() == "docker compose down -v"
    upload = next(s for s in job["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["if"] == "always()"
    # Unique per leg: one name for all three would collide.
    assert upload["with"]["name"] == "acceptance-${{ matrix.suite }}"
    paths = set(str(upload["with"]["path"]).split())
    assert {"m1-acceptance.json", "m1-acceptance.log", "m2-acceptance.json"} <= paths
    assert {"m2-acceptance.log", "m4-rehearse.json", "m4-rehearse.log", "compose.log"} <= paths


def test_the_stack_settings_are_the_same_on_every_leg() -> None:
    """The env sits on the job, so every leg has all of it (none per leg)."""
    env = suite_job()["env"]
    assert env["COMPOSE_PROJECT_NAME"] == "loom-ci"
    assert env["LOOM_ADMIN_EMAILS"] == "admin@m1.test"
    assert env["LOOM_POOLMGR_IDLE_STOP_S"] == "300"
    for port in (
        "LOOM_PG_PORT",
        "LOOM_REDIS_PORT",
        "LOOM_GATEWAY_PORT",
        "LOOM_GATEWAY_METRICS_PORT",
        "LOOM_BILLING_PORT",
        "LOOM_BILLING_METRICS_PORT",
        "LOOM_STRIPE_STUB_PORT",
        "LOOM_WEB_PORT",
        "LOOM_MAILPIT_UI_PORT",
        "LOOM_MAILPIT_SMTP_PORT",
        "LOOM_POOLMGR_METRICS_PORT",
    ):
        assert env[port], port


def test_acceptance_is_the_never_skipped_verdict_over_the_legs() -> None:
    job = jobs()["acceptance"]
    assert job["needs"] in ("acceptance-suite", ["acceptance-suite"])
    assert job["if"] == "always()"
    assert "strategy" not in job and "name" not in job  # its check name stays `acceptance`
    (step,) = job["steps"]
    assert step["env"]["SUITES"] == "${{ needs.acceptance-suite.result }}"


def test_nothing_that_decides_the_verdict_may_fail_quietly() -> None:
    """`continue-on-error` would turn a failed suite, guard or verdict into a green one."""
    job = suite_job()
    verdict = jobs()["acceptance"]
    deciding = [step_named(job, n) for n in ("M1 acceptance", "M2 acceptance")]
    deciding += [step_named(job, "M4 rehearsal (local)")]
    deciding += [step_named(job, "This leg's suite ran and passed")]
    assert [s["id"] for s in deciding[:3]] == list(SUITES)
    for name, part in [("acceptance-suite", job), ("acceptance", verdict)]:
        assert "continue-on-error" not in part, name
    for step in deciding + list(verdict["steps"]):
        assert "continue-on-error" not in step, step.get("name")


def run_script(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-e", "-c", script],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=30,
    )


@needs_bash
@pytest.mark.parametrize(
    ("result", "passes"),
    [("success", True), ("failure", False), ("cancelled", False), ("skipped", False), ("", False)],
)
def test_acceptance_passes_only_when_every_leg_succeeded(result: str, passes: bool) -> None:
    (step,) = jobs()["acceptance"]["steps"]
    done = run_script(str(step["run"]), {"SUITES": result})
    assert (done.returncode == 0) is passes, done.stdout + done.stderr


def guard_outcomes(m1: str, m2: str, m4: str) -> str:
    return f"m1={m1} m2={m2} m4-rehearsal={m4}"


@needs_bash
@pytest.mark.parametrize(
    ("suite", "outcomes", "passes"),
    [
        ("m1", guard_outcomes("success", "skipped", "skipped"), True),
        ("m2", guard_outcomes("skipped", "success", "skipped"), True),
        ("m4-rehearsal", guard_outcomes("skipped", "skipped", "success"), True),
        ("m1", guard_outcomes("failure", "skipped", "skipped"), False),
        ("m2", guard_outcomes("skipped", "skipped", "skipped"), False),  # never ran
        ("m4-rehearsal", guard_outcomes("skipped", "skipped", "cancelled"), False),
        ("m4", guard_outcomes("skipped", "skipped", "success"), False),  # names no step
        ("m2", guard_outcomes("", "", ""), False),
    ],
)
def test_a_leg_passes_only_if_its_own_suite_ran_and_passed(
    suite: str, outcomes: str, passes: bool
) -> None:
    job = suite_job()
    guard = step_named(job, "This leg's suite ran and passed")
    assert guard["if"] == "always()"
    for leg in SUITES:
        assert f"{leg}=${{{{ steps.{leg}.outcome }}}}" in guard["env"]["OUTCOMES"]
    done = run_script(str(guard["run"]), {"SUITE": suite, "OUTCOMES": outcomes})
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
