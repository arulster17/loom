"""CI's acceptance suites in parallel (`.github/workflows/ci.yml`, 2026-12-09): the matrix
job `acceptance-suite` runs M1 acceptance, M2 acceptance and M4's local rehearsal, each
leg on its own freshly built compose stack, and job `acceptance` (the check `main`'s
branch protection requires) is the verdict over the legs. It must fail unless every leg
succeeded: a failed, cancelled or skipped leg fails it, and it is never itself skipped. A
leg passes only if its own suite's step ran and passed. Since PR #136 M2 runs on two
legs, each with the driver's `--only`: together they run every check of the driver's
`CHECKS` exactly once."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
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
# The M2 driver, started either as its console script or as a module.
M2_DRIVER = re.compile(r"loom-m2-acceptance|m2_acceptance")
# What differs between legs: anything that reads the `matrix` or `strategy` context, in
# any form (`matrix.suite`, `strategy.job-index`, `strategy['job-index']`,
# `toJSON(strategy)`...) and any case, as GitHub's expressions ignore case.
PER_LEG = re.compile(r"matrix|strategy", re.IGNORECASE)
# The keys each step that decides the verdict has, exactly: a `shell`, `working-directory`,
# `continue-on-error`, `timeout-minutes` or `env` added to one would change its pass rule.
SUITE_STEP_KEYS = {"name", "id", "if", "run"}
GUARD_STEP_KEYS = {"name", "if", "env", "run"}
VERDICT_STEP_KEYS = {"name", "env", "run"}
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
    driver = re.compile(rf"loom-m|{M2_DRIVER.pattern}")
    by_id = {s.get("id"): s for s in runs if driver.search(str(s.get("run")))}
    assert set(by_id) == set(SUITES), sorted(map(str, by_id))
    for leg, words in SUITES.items():
        step = by_id[leg]
        # What is pinned, so the step's pass rule is: its keys, exactly name, id, if and
        # run (no `shell`, which could run the lines through `true {0}`, and no
        # `working-directory`, `env`, `continue-on-error` or `timeout-minutes`); its `if`;
        # its name; and its run lines: pipefail on, the suite's exit status through `tee`,
        # and nothing (`|| true`, a commented-out line) that hides it. That no `defaults`
        # sets a shell for it: test_no_defaults_change_how_the_deciding_steps_run.
        assert set(step) == SUITE_STEP_KEYS, sorted(step)
        assert step["if"] == f"matrix.suite == '{leg}'"
        log = words.split()[-1].removesuffix(".json") + ".log"
        lines = [line.strip() for line in str(step["run"]).strip().splitlines()]
        assert lines == ["set -o pipefail", f"{words} 2>&1 | tee {log}"], lines
        assert step["name"] == STEP_NAMES[leg]


def test_no_defaults_change_how_the_deciding_steps_run() -> None:
    """A `defaults.run.shell` (or `working-directory`) on the workflow or on either
    acceptance job would change how the suite steps, the leg guard and the verdict run
    their lines without touching the steps; none is set. The guard and the verdict step
    have exactly the keys they have today, as the suite steps do."""
    doc: dict[str, Any] = yaml.safe_load(CI.read_text())
    assert "defaults" not in doc, doc.get("defaults")
    for name in ("acceptance-suite", "acceptance"):
        assert "defaults" not in jobs()[name], name
    guard = step_named(suite_job(), "This leg's suite ran and passed")
    assert set(guard) == GUARD_STEP_KEYS, sorted(guard)
    (verdict,) = jobs()["acceptance"]["steps"]
    assert set(verdict) == VERDICT_STEP_KEYS, sorted(verdict)


# Everything outside the deciding steps that could change how they run, as ci.yml has it
# today. PyYAML reads the key `on` as the boolean True.
WORKFLOW_KEYS = {"name", True, "concurrency", "jobs"}
SUITE_JOB_KEYS = {"runs-on", "timeout-minutes", "strategy", "env", "steps"}
SUITE_JOB_ENV_NAMES = {
    "COMPOSE_PROJECT_NAME",
    "LOOM_ADMIN_EMAILS",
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
    "LOOM_POOLMGR_IDLE_STOP_S",
}
VERDICT_JOB_KEYS = {"needs", "if", "runs-on", "timeout-minutes", "steps"}
VERDICT_ENV = {"SUITES": "${{ needs.acceptance-suite.result }}"}
# acceptance-suite's other steps, in order: (keys, the action without its ref, run text).
OTHER_SUITE_STEPS = [
    ({"uses"}, "actions/checkout", None),
    ({"uses"}, "astral-sh/setup-uv", None),
    ({"run"}, None, "uv sync --frozen"),
    ({"name", "run"}, None, "docker compose up -d --build --wait --wait-timeout 600"),
    (
        {"name", "if", "run"},
        None,
        "docker compose ps -a\n"
        "docker compose logs --no-color --timestamps > compose.log 2>&1 || true",
    ),
    ({"uses", "if", "with"}, "actions/upload-artifact", None),
    ({"name", "if", "run"}, None, "docker compose down -v"),
]


def test_nothing_outside_the_deciding_steps_changes_how_they_run() -> None:
    """The suite steps, the leg guard and the verdict run bash, whose behaviour the
    environment can change (`BASH_ENV` or `SHELLOPTS: noexec` make it exit 0 without
    running a line), as can a `container`, a `defaults`, another `runs-on` or an earlier
    step. So the workflow's top-level keys, both acceptance jobs' keys and `runs-on`,
    acceptance-suite's env names (values free unless pinned elsewhere), the verdict step's
    env, and acceptance-suite's other steps (keys, action and run text) are pinned exactly
    as they are today.

    A later, deliberate change to any of these has to change the pinned values here in
    the same PR, where a reviewer sees it."""
    doc: dict[str, Any] = yaml.safe_load(CI.read_text())
    assert set(doc) == WORKFLOW_KEYS, sorted(map(str, doc))
    suite = suite_job()
    assert set(suite) == SUITE_JOB_KEYS, sorted(suite)
    assert set(suite["env"]) == SUITE_JOB_ENV_NAMES, sorted(suite["env"])
    assert suite["runs-on"] == "ubuntu-latest"
    verdict = jobs()["acceptance"]
    assert set(verdict) == VERDICT_JOB_KEYS, sorted(verdict)
    assert verdict["runs-on"] == "ubuntu-latest"
    (step,) = verdict["steps"]
    assert step["env"] == VERDICT_ENV, step["env"]
    deciding = {STEP_NAMES[leg] for leg in SUITES} | {"This leg's suite ran and passed"}
    others = [s for s in suite["steps"] if s.get("name") not in deciding]
    seen = [
        (
            set(s),
            str(s["uses"]).split("@")[0] if "uses" in s else None,
            str(s["run"]).strip() if "run" in s else None,
        )
        for s in others
    ]
    assert seen == OTHER_SUITE_STEPS, seen


def m2_driver_args(job: dict[str, Any]) -> dict[str, list[str]]:
    """leg -> the arguments of its M2 driver call, for every step of the job that starts
    the M2 driver in either form (`loom-m2-acceptance` or the module `m2_acceptance`),
    read from ci.yml, not from SUITES."""
    found: dict[str, list[str]] = {}
    for step in job["steps"]:
        words = str(step.get("run") or "").split()
        at = [i for i, w in enumerate(words) if M2_DRIVER.search(w)]
        if not at:
            continue
        assert len(at) == 1, step.get("name")
        args = words[at[0] + 1 :]
        for end in ("2>&1", "|"):
            if end in args:
                args = args[: args.index(end)]
        found[str(step.get("id"))] = args
    return found


def only_lists(job: dict[str, Any]) -> dict[str, list[str]]:
    """leg -> the checks its M2 driver call names with `--only`."""
    found: dict[str, list[str]] = {}
    for leg, args in m2_driver_args(job).items():
        # A call without `--only` runs every check: on a leg next to another M2 leg, that
        # would run some checks twice, so each M2 step must name its own list.
        assert args.count("--only") == 1, leg
        found[leg] = args[args.index("--only") + 1].split(",")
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


@pytest.mark.parametrize(
    ("outcome", "code"),
    [("every item PASS", 0), ("one item FAIL", 1), ("no item recorded", 1)],
)
def test_the_driver_cli_runs_exactly_the_checks_each_leg_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str, code: int
) -> None:
    """Each M2 leg's driver arguments, as ci.yml writes them, go through the driver's own
    `main()`, and `run()` gets exactly that leg's `--only` list: a CLI that dropped or
    misread `--only` would run every check on both legs. The leg's exit status is the
    pass rule: 0 only when every recorded item is PASS, and 1 on a FAIL or on an empty
    report (a leg that recorded nothing never passes)."""
    calls = m2_driver_args(suite_job())
    assert set(calls) == set(M2_LEGS), sorted(calls)
    stack = SimpleNamespace(gateway="http://gateway.invalid/v1", project="loom-ci")
    monkeypatch.setattr(m2_acceptance.m1, "stack_from_env", lambda args: stack)
    seen: list[tuple[str, ...]] = []

    def fake_run(
        got: object,
        model: str,
        report: m2_acceptance.Report,
        only: tuple[str, ...] = m2_acceptance.CHECKS,
    ) -> None:
        assert got is stack and model == m2_acceptance.MODEL
        seen.append(tuple(only))
        if outcome == "no item recorded":
            return
        for name in only:
            report.items.append(m2_acceptance.ItemResult(name, m2_acceptance.TITLES[name]))
        if outcome == "one item FAIL":
            report.items[-1].status = "FAIL"

    monkeypatch.setattr(m2_acceptance, "run", fake_run)
    monkeypatch.chdir(tmp_path)  # the call's `--json` file lands here
    lists = only_lists(suite_job())
    for n, leg in enumerate(M2_LEGS, start=1):
        with pytest.raises(SystemExit) as exit_:
            m2_acceptance.main(calls[leg])
        assert exit_.value.code == code, (leg, outcome, exit_.value.code)
        assert len(seen) == n, (leg, seen)
        assert seen[-1] == tuple(lists[leg]), (leg, seen[-1])
    every = [c for only in seen for c in only]
    assert len(every) == len(set(every)), every
    assert set(every) == set(m2_acceptance.CHECKS), (every, m2_acceptance.CHECKS)


def test_the_driver_run_executes_every_check_each_leg_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver's own `run()`, given each M2 leg's `--only` list from ci.yml, calls every
    named check once, in `CHECKS` order, records one item for each, and closes; over the
    two legs every check of `CHECKS` runs exactly once. A `run()` that stopped after the
    first named check, or skipped one, would leave a check on no leg."""
    called: list[str] = []
    closed: list[bool] = []

    class FakeM2:
        def __init__(self, stack: object, model: str) -> None:
            assert model == m2_acceptance.MODEL

        def close(self) -> None:
            closed.append(True)

        def __getattr__(self, name: str) -> Any:
            if name not in m2_acceptance.CHECKS:
                raise AttributeError(name)
            return lambda res: called.append(name)

    monkeypatch.setattr(m2_acceptance, "M2", FakeM2)
    monkeypatch.setattr(m2_acceptance, "say", lambda msg: None)
    lists = only_lists(suite_job())
    everywhere: list[str] = []
    for leg in M2_LEGS:
        called.clear()
        closed.clear()
        report = m2_acceptance.Report()
        stack: Any = SimpleNamespace()
        m2_acceptance.run(stack, m2_acceptance.MODEL, report, tuple(lists[leg]))
        want = [c for c in m2_acceptance.CHECKS if c in lists[leg]]
        assert sorted(want) == sorted(lists[leg]), (leg, lists[leg])
        assert called == want, (leg, called)
        assert [i.item for i in report.items] == want, (leg, report.items)
        assert all(i.status == "PASS" for i in report.items), report.items
        assert closed == [True], leg
        everywhere += called
    assert sorted(everywhere) == sorted(m2_acceptance.CHECKS), everywhere
    assert len(everywhere) == len(set(everywhere)), everywhere


def test_only_m2_legs_run_the_m2_driver() -> None:
    job = suite_job()
    for step in job["steps"]:
        if M2_DRIVER.search(str(step.get("run") or "")):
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
    """The env sits on the job, so every leg has all of it (none per leg): no job-level
    value depends on the matrix, and no step but the leg guard has an `env` of its own.
    Nor can a step change the stack for one leg: only the four suite steps (their keys,
    `if`, name and run lines pinned above) depend on the leg in their `if`, and elsewhere
    the leg (any mention of `matrix` or `strategy`, any case) is read only for the
    artifact's name and by the guard's `SUITE`; no step writes `$GITHUB_ENV` or
    `$GITHUB_PATH`; and exactly one step, on every leg, starts the stack."""
    job = suite_job()
    env = job["env"]
    assert not [k for k, v in env.items() if PER_LEG.search(str(v))], env
    # Nothing else at job level (runs-on, services, container, defaults...) is per leg.
    rest = {k: v for k, v in job.items() if k not in ("strategy", "steps")}
    assert not PER_LEG.search(str(rest)), rest
    with_env = [s for s in job["steps"] if "env" in s]
    assert [s.get("name") for s in with_env] == ["This leg's suite ran and passed"]
    assert set(with_env[0]["env"]) == {"SUITE", "OUTCOMES"}
    # The steps that read the leg, and where.
    per_leg_if = [s.get("id") for s in job["steps"] if PER_LEG.search(str(s.get("if") or ""))]
    assert per_leg_if == list(SUITES), per_leg_if
    for step in job["steps"]:
        if step.get("id") in SUITES:
            continue
        seen = dict(step)
        if "upload-artifact" in str(step.get("uses")):
            seen["with"] = {k: v for k, v in step["with"].items() if k != "name"}
        if step.get("name") == "This leg's suite ran and passed":
            seen["env"] = {k: v for k, v in step["env"].items() if k != "SUITE"}
            assert step["env"]["SUITE"] == "${{ matrix.suite }}"
        assert not PER_LEG.search(str(seen)), step.get("name")
    assert not re.search(r"GITHUB_ENV|GITHUB_PATH", str(job)), "a step sets env or PATH"
    ups = [s for s in job["steps"] if "docker compose up" in str(s.get("run") or "")]
    assert len(ups) == 1, [s.get("name") for s in ups]
    assert "if" not in ups[0], ups[0]
    assert str(ups[0]["run"]).strip() == "docker compose up -d --build --wait --wait-timeout 600"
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


GUARD_OUTCOMES = " ".join(f"{leg}=${{{{ steps.{leg}.outcome }}}}" for leg in SUITES)
OUTCOME_EXPR = re.compile(r"\$\{\{ steps\.([a-z0-9-]+)\.outcome \}\}")


def test_the_leg_guard_reads_exactly_each_leg_s_own_step() -> None:
    """The guard's env, compared whole: `SUITE` is the matrix value, and `OUTCOMES` is
    `<leg>=${{ steps.<leg>.outcome }}` for the four legs, joined by single spaces, and
    nothing else. A literal token added to it (` m2-idle=success`) would pass a leg whose
    step never ran."""
    guard = step_named(suite_job(), "This leg's suite ran and passed")
    assert guard["env"] == {"SUITE": "${{ matrix.suite }}", "OUTCOMES": GUARD_OUTCOMES}


def guard_outcomes(m1: str, m2_pool: str, m2_idle: str, m4: str) -> dict[str, str]:
    return {"m1": m1, "m2-pool": m2_pool, "m2-idle": m2_idle, "m4-rehearsal": m4}


def render_outcomes(template: str, outcomes: dict[str, str]) -> str:
    """ci.yml's `OUTCOMES` as GitHub would give it to the step: each
    `${{ steps.<leg>.outcome }}` replaced by that step's outcome (empty for no step)."""
    rendered = OUTCOME_EXPR.sub(lambda m: outcomes[m.group(1)], template)
    assert "${{" not in rendered, rendered
    return rendered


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
    suite: str, outcomes: dict[str, str], passes: bool
) -> None:
    job = suite_job()
    guard = step_named(job, "This leg's suite ran and passed")
    assert guard["if"] == "always()"
    template = str(guard["env"]["OUTCOMES"])
    assert template == GUARD_OUTCOMES, template
    # The guard's own run text, fed ci.yml's own OUTCOMES with the case's outcomes.
    rendered = render_outcomes(template, outcomes)
    done = run_script(str(guard["run"]), {"SUITE": suite, "OUTCOMES": rendered})
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
