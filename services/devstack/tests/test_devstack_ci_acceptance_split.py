"""CI's acceptance suites in parallel (`.github/workflows/ci.yml`, 2026-12-09): the matrix
job `acceptance-suite` runs M1 acceptance, M2 acceptance and M4's local rehearsal, each
leg on its own freshly built compose stack, and job `acceptance` (the check `main`'s
branch protection requires) is the verdict over the legs. It must fail unless every leg
succeeded: a failed, cancelled or skipped leg fails it, and it is never itself skipped. A
leg passes only if its own suite's step ran and passed. Since 2026-12-10 M2 runs on two
legs, each with the driver's `--only`: together they run every check of the driver's
`CHECKS` exactly once."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from loom_devstack import m2_acceptance

ROOT = Path(__file__).resolve().parents[3]
CI = ROOT / ".github" / "workflows" / "ci.yml"

# leg -> its suite step's name and the words it runs. M1 and the rehearsal run exactly as
# the one `acceptance` job ran them; M2's two legs run the same driver with `--only`.
M2_POOL_CHECKS = "cold_wake_ready,pod_kill_replaced,no_capacity,spend_cap"
SUITES = {
    "m1": "uv run loom-m1-acceptance --json m1-acceptance.json",
    "m2-pool": f"uv run loom-m2-acceptance --only {M2_POOL_CHECKS} --json m2-pool-acceptance.json",
    "m2-idle": "uv run loom-m2-acceptance --only idle_stop --json m2-idle-acceptance.json",
    "m4-rehearsal": "uv run loom-m4-acceptance rehearse --local --json m4-rehearse.json",
}
STEP_NAMES = {
    "m1": "M1 acceptance",
    "m2-pool": "M2 acceptance (pool)",
    "m2-idle": "M2 acceptance (idle stop)",
    "m4-rehearsal": "M4 rehearsal (local)",
}
M2_LEGS = ("m2-pool", "m2-idle")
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
        assert step["name"] == STEP_NAMES[leg]


def only_lists(job: dict[str, Any]) -> dict[str, list[str]]:
    """leg -> the checks its `loom-m2-acceptance` call names with `--only`, for every step
    of the job that runs that driver (read from ci.yml, not from SUITES)."""
    found: dict[str, list[str]] = {}
    for step in job["steps"]:
        words = str(step.get("run") or "").split()
        if "loom-m2-acceptance" not in words:
            continue
        assert words.count("loom-m2-acceptance") == 1, step.get("name")
        # A call without `--only` runs every check: on a leg next to another M2 leg, that
        # would run some checks twice, so each M2 step must name its own list.
        assert words.count("--only") == 1, step.get("name")
        checks = words[words.index("--only") + 1].split(",")
        found[str(step.get("id"))] = checks
    return found


def test_the_m2_legs_run_every_driver_check_exactly_once() -> None:
    """The two M2 legs' `--only` lists, read from ci.yml, are disjoint, name no check
    twice, and together are exactly the driver's own `CHECKS`, so a check added to the
    driver later fails here until a leg runs it."""
    lists = only_lists(suite_job())
    assert set(lists) == set(M2_LEGS), sorted(lists)
    assert all(lists.values()), lists
    every = [c for leg in M2_LEGS for c in lists[leg]]
    assert len(every) == len(set(every)), every  # disjoint, and no check twice in one list
    assert set(every) == set(m2_acceptance.CHECKS), (every, m2_acceptance.CHECKS)
    assert len(every) == len(m2_acceptance.CHECKS)
    # idle_stop runs alone on its leg; the other four on theirs.
    assert lists["m2-idle"] == ["idle_stop"]


def test_only_m2_legs_run_the_m2_driver() -> None:
    job = suite_job()
    for step in job["steps"]:
        if "loom-m2-acceptance" in str(step.get("run") or ""):
            assert step.get("id") in M2_LEGS, step.get("name")
            assert step["if"] == f"matrix.suite == '{step['id']}'"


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
    # Unique per leg: one name for every leg would collide.
    assert upload["with"]["name"] == "acceptance-${{ matrix.suite }}"
    paths = set(str(upload["with"]["path"]).split())
    assert {"m1-acceptance.json", "m1-acceptance.log", "compose.log"} <= paths
    assert {"m2-pool-acceptance.json", "m2-pool-acceptance.log"} <= paths
    assert {"m2-idle-acceptance.json", "m2-idle-acceptance.log"} <= paths
    assert {"m4-rehearse.json", "m4-rehearse.log"} <= paths
    # Each suite step writes the JSON and log the upload keeps.
    for words in SUITES.values():
        assert words.split()[-1] in paths, words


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
    deciding = [step_named(job, STEP_NAMES[leg]) for leg in SUITES]
    assert [s["id"] for s in deciding] == list(SUITES)
    deciding += [step_named(job, "This leg's suite ran and passed")]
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


def guard_outcomes(m1: str, m2_pool: str, m2_idle: str, m4: str) -> str:
    return f"m1={m1} m2-pool={m2_pool} m2-idle={m2_idle} m4-rehearsal={m4}"


S, K = "success", "skipped"


@needs_bash
@pytest.mark.parametrize(
    ("suite", "outcomes", "passes"),
    [
        ("m1", guard_outcomes(S, K, K, K), True),
        ("m2-pool", guard_outcomes(K, S, K, K), True),
        ("m2-idle", guard_outcomes(K, K, S, K), True),
        ("m4-rehearsal", guard_outcomes(K, K, K, S), True),
        ("m1", guard_outcomes("failure", K, K, K), False),
        ("m2-pool", guard_outcomes(K, "failure", K, K), False),
        ("m2-idle", guard_outcomes(K, K, "failure", K), False),
        ("m2-pool", guard_outcomes(K, K, K, K), False),  # never ran
        ("m2-idle", guard_outcomes(K, K, K, K), False),  # never ran
        ("m2-pool", guard_outcomes(K, K, S, K), False),  # the other M2 leg's step passed
        ("m2-idle", guard_outcomes(K, S, K, K), False),  # the other M2 leg's step passed
        ("m4-rehearsal", guard_outcomes(K, K, K, "cancelled"), False),
        ("m2", guard_outcomes(K, S, S, K), False),  # the old leg: names no step now
        ("m4", guard_outcomes(K, K, K, S), False),  # names no step
        ("m2-idle", guard_outcomes("", "", "", ""), False),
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
