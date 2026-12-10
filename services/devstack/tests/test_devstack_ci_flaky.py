"""Flake detection in CI (plan R15): `scripts/flaky_report.py`, the PR job `flake-check`,
the weekly `flake-hunt` workflow, the `perf` tests run alone, and the acceptance suites'
shorter idle stop."""

from __future__ import annotations

import importlib.util
import re
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text())
    return doc


def runs(job: dict[str, Any]) -> str:
    return "\n".join(str(s.get("run") or "") for s in job.get("steps") or [])


@pytest.fixture(scope="module")
def report() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flaky_report", ROOT / "scripts/flaky_report.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # its dataclass looks its module up there
    spec.loader.exec_module(mod)
    return mod


def junit(path: Path, cases: list[tuple[str, str]]) -> Path:
    body = {"pass": "", "fail": '<failure message="boom">x</failure>', "skip": "<skipped/>"}
    xml = "".join(
        f'<testcase classname="m" name="{n}" time="0">{body[o]}</testcase>' for n, o in cases
    )
    path.write_text(f'<testsuites><testsuite name="pytest">{xml}</testsuite></testsuites>')
    return path


def test_strip_repeat_merges_only_pytest_repeat_copies(report: ModuleType) -> None:
    assert report.strip_repeat("t[3-20]", 20) == "t"
    assert report.strip_repeat("t[a-b-3-20]", 20) == "t[a-b]"
    assert report.strip_repeat("t[3-20]", None) == "t[3-20]"
    assert report.strip_repeat("t[1-2]", 20) == "t[1-2]"
    # xdist --dist loadgroup appends the xdist_group name
    assert report.strip_repeat("t[3-20]@quality-e2e", 20) == "t"
    assert report.strip_repeat("t[a-3-20]@g", 20) == "t[a]"
    assert report.strip_repeat("t[x]@g", None) == "t[x]"


def test_mixed_results_are_flaky_and_exit_1(
    report: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = junit(
        tmp_path / "a.xml",
        [
            ("t[1-3]", "pass"),
            ("t[2-3]", "fail"),
            ("t[3-3]", "skip"),
            ("u[1-3]", "fail"),
            ("v[1-3]", "pass"),
            ("", "pass"),
        ],
    )
    assert report.main(["--repeat-count", "3", "--expect-runs", "3", str(f)]) == 1
    out = capsys.readouterr().out
    assert "`m::t`: 1 passed, 1 failed, 1 skipped" in out
    assert "**1 flaky**" in out and "1 failed every run" in out
    assert "ran fewer than 3 times" in out


def test_across_runs_without_repeat(report: ModuleType, tmp_path: Path) -> None:
    a = junit(tmp_path / "a.xml", [("t[x]", "pass"), ("u", "pass")])
    b = junit(tmp_path / "b.xml", [("t[x]", "fail"), ("u", "pass")])
    assert report.main([str(a), str(b)]) == 1
    assert report.main([str(a), str(a)]) == 0
    assert report.main([str(a), str(tmp_path / "missing.xml")]) == 2
    # The flake hunt passes no gate option: a test failing every run is not flaky there.
    c = junit(tmp_path / "c.xml", [("u", "fail")])
    assert report.main([str(c), str(c)]) == 0


def test_a_test_short_of_the_expected_runs_fails(
    report: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 3, the short test named with its counts. A skip is not a run: a test that
    skipped in one copy, or in all of them, is short too."""
    full = [("a[1-2]", "pass"), ("a[2-2]", "pass")]
    f = junit(tmp_path / "f.xml", full)
    g = junit(tmp_path / "g.xml", [("a[1-2]", "pass")])
    args = ["--repeat-count", "2", "--expect-runs", "4"]
    assert report.main([*args, str(f), str(f)]) == 0
    capsys.readouterr()
    assert report.main([*args, str(f), str(g)]) == 3
    out = capsys.readouterr().out
    assert "### Ran fewer than 4 times" in out and "`m::a`: 3 passed, 0 failed, 0 skipped" in out
    s = junit(tmp_path / "s.xml", [("a[1-2]", "pass"), ("a[2-2]", "skip")])
    assert report.main([*args, str(f), str(s)]) == 3
    assert "`m::a`: 3 passed, 0 failed, 1 skipped" in capsys.readouterr().out
    only_skips = junit(tmp_path / "o.xml", [("a[1-2]", "skip"), ("a[2-2]", "skip")])
    assert report.main([*args, str(only_skips), str(only_skips)]) == 3
    assert "`m::a`: 0 passed, 0 failed, 4 skipped" in capsys.readouterr().out


def test_require_pass_fails_a_test_that_failed_every_run(
    report: ModuleType, tmp_path: Path
) -> None:
    f = junit(tmp_path / "f.xml", [("a[1-2]", "fail"), ("a[2-2]", "fail"), ("b[1-2]", "pass")])
    assert report.main(["--repeat-count", "2", str(f)]) == 0
    assert report.main(["--repeat-count", "2", "--require-pass", str(f)]) == 1
    assert report.main(["--repeat-count", "2", "--expect-runs", "2", "--require-pass", str(f)]) == 1


def test_a_selected_test_no_junit_file_holds_ran_zero_times(
    report: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--expect-ids` (`pytest --collect-only -q` output) names what the sessions selected:
    a test none of the JUnit files holds ran 0 times. Ids map to JUnit keys the way
    pytest's junitxml builds them (class, parameters, pytest-repeat's suffix)."""
    f = tmp_path / "f.xml"
    f.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="pkg.tests.test_x.TestC" name="test_b[1-1]" time="0"/>'
        '<testcase classname="pkg.tests.test_x" name="test_p[p q-1-1]" time="0"/>'
        '<testcase classname="pkg.tests.test_x" name="test_s[1-1]@grp" time="0"/>'
        "</testsuite></testsuites>"
    )
    ids = tmp_path / "ids.txt"
    ids.write_text(
        "pkg/tests/test_x.py::TestC::test_b\n"
        "pkg/tests/test_x.py::test_p[p q]\n"
        "pkg/tests/test_x.py::test_s\n"
        "\n3 tests collected in 0.01s\n"
    )
    args = ["--repeat-count", "1", "--expect-runs", "1", "--expect-ids", str(ids), str(f)]
    assert report.main(args) == 0, capsys.readouterr().out
    ids.write_text(ids.read_text() + "pkg/tests/test_x.py::test_gone\n")
    assert report.main(args) == 3
    assert "`pkg.tests.test_x::test_gone`: 0 passed, 0 failed, 0 skipped" in capsys.readouterr().out
    assert report.nodeid_key("a/b/test_x.py::C::t[x::y]") == "a.b.test_x.C::t[x::y]"


def test_excluded_tests_are_listed_and_nothing_to_run_is_judged(
    report: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Network and acceptance tests are named as not flake-checked. With no test in scope
    run there is no evidence at all, whether or not some were excluded: exit 3 (a check
    that checked nothing is not a pass)."""
    empty = tmp_path / "e.xml"
    empty.write_text('<testsuites><testsuite name="pytest"></testsuite></testsuites>')
    excluded = tmp_path / "x.txt"
    excluded.write_text("pkg/tests/test_n.py::test_downloads\n")
    args = ["--repeat-count", "2", "--expect-runs", "20", "--require-pass"]
    assert report.main([*args, "--excluded", str(excluded), str(empty)]) == 3
    out = capsys.readouterr().out
    assert "### NOT flake-checked (scope exclusion" in out
    assert "- `pkg.tests.test_n::test_downloads`" in out
    assert "No test in scope ran (the changed tests are all out of scope" in out
    assert "Not a pass." in out
    assert report.main([*args, str(empty)]) == 3
    assert "No test in scope ran (none is excluded)" in capsys.readouterr().out
    # A test in scope that ran 20 times passes, with the exclusions listed beside it.
    ran = junit(tmp_path / "r.xml", [(f"t[{i}-20]", "pass") for i in range(1, 21)])
    args = ["--repeat-count", "20", "--expect-runs", "20", "--require-pass"]
    assert report.main([*args, "--excluded", str(excluded), str(ran)]) == 0
    assert "- `pkg.tests.test_n::test_downloads`" in capsys.readouterr().out


def test_id_lists_that_cannot_show_the_selection_fail(
    report: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The id lists are how a test that never ran is found. Lists read wrong (empty, say,
    if pytest's output changed) or differing between sessions would hide one: exit 3."""
    f = junit(tmp_path / "f.xml", [("test_a[1-1]", "pass"), ("test_b[1-1]", "pass")])
    good = tmp_path / "good.txt"
    good.write_text("m.py::test_a\nm.py::test_b\n")
    args = ["--repeat-count", "1", "--expect-runs", "1", "--require-pass"]
    assert report.main([*args, "--expect-ids", str(good), "--expect-ids", str(good), str(f)]) == 0
    capsys.readouterr()
    empty = tmp_path / "empty.txt"
    empty.write_text("2 tests collected in 0.01s\n")
    assert report.main([*args, "--expect-ids", str(empty), str(f)]) == 3
    assert "2 tests in the JUnit files are in no selected-test list" in capsys.readouterr().out
    short = tmp_path / "short.txt"
    short.write_text("m.py::test_a\n")
    assert report.main([*args, "--expect-ids", str(good), "--expect-ids", str(short), str(f)]) == 3
    assert "the sessions' selected-test lists differ (sizes [1, 2])" in capsys.readouterr().out
    x1, x2 = tmp_path / "x1.txt", tmp_path / "x2.txt"
    x1.write_text("n.py::test_net\n")
    x2.write_text("")
    lists = ["--expect-ids", str(good), "--excluded", str(x1), "--excluded", str(x2)]
    assert report.main([*args, *lists, str(f)]) == 3
    assert "the sessions' excluded-test lists differ" in capsys.readouterr().out


def uses_step(job: dict[str, Any], action: str) -> dict[str, Any]:
    """The one step of `job` that uses `action` (e.g. `actions/upload-artifact`)."""
    found = [s for s in job.get("steps") or [] if str(s.get("uses", "")).startswith(action + "@")]
    assert len(found) == 1, f"expected one {action} step, found {len(found)}"
    return found[0]


def test_flake_files_lists_changed_tests_on_prs() -> None:
    files = load("ci.yml")["jobs"]["flake-files"]
    assert files["if"] == "github.event_name == 'pull_request'"
    assert "git diff" in runs(files) and "HEAD^1 HEAD" in runs(files)


def test_flake_sessions_run_one_session_per_job() -> None:
    """20 runs per test: 10 parallel jobs (each re-runs module fixtures on a fresh
    Postgres and Redis) x pytest-repeat's 2 copies, one pytest session per job."""
    jobs = load("ci.yml")["jobs"]
    assert "flake-session" in jobs, "no `flake-session` job in ci.yml"
    session = jobs["flake-session"]
    assert session["needs"] == "flake-files"
    assert session["if"] == "needs.flake-files.outputs.files != ''"
    assert {"postgres", "redis"} <= set(session["services"])
    assert session["strategy"]["matrix"]["session"] == list(range(1, 11))
    assert session["strategy"]["fail-fast"] is False
    assert session["env"]["SESSION"] == "${{ matrix.session }}"
    # Set-up, the main run (420 s + 60 s to stop) and the perf run (240 s + 30 s) fit: a
    # job cancelled at its limit uploads nothing.
    assert 2 * 60 + 420 + 60 + 240 + 30 <= session["timeout-minutes"] * 60 <= 18 * 60
    cmd = runs(session)
    assert "for i in" not in cmd, "a session job runs one pytest session, not a loop"
    assert '--count 2 --repeat-scope session"' in cmd
    assert "-n auto $repeat" in cmd and "$FLAKE_FILES" in cmd
    # Changed `podroot` files are repeated too (pytest.ini deselects them by default), and
    # a missing Docker fails them instead of skipping them.
    assert "-m 'not network and not acceptance and not perf'" in cmd
    assert session["env"]["LOOM_TEST_REQUIRE_DOCKER"] == "1"
    assert '--junitxml="flake-$SESSION.xml"' in cmd
    assert "timeout -k 60 -s INT 420 " in cmd
    assert "nproc" in cmd, "no deliberate CPU load"
    upload = uses_step(session, "actions/upload-artifact")
    assert upload["if"] == "${{ !cancelled() }}"
    assert upload["with"]["name"] == "flake-session-${{ matrix.session }}"
    assert upload["with"]["path"].splitlines() == [
        "flake-${{ matrix.session }}.xml",
        "flake-perf-${{ matrix.session }}.xml",
        "flake-ids-${{ matrix.session }}.txt",
        "flake-excluded-${{ matrix.session }}.txt",
    ]


def test_pod_scripts_job_runs_the_podroot_test_and_requires_docker() -> None:
    job = load("ci.yml")["jobs"]["pod-scripts"]
    assert job["env"]["LOOM_TEST_REQUIRE_DOCKER"] == "1"
    cmd = runs(job)
    assert "-m podroot services/poolmgr/tests/test_poolmgr_scripts_pod_root.py" in cmd


def test_flake_check_reports_over_all_sessions() -> None:
    check = load("ci.yml")["jobs"]["flake-check"]
    assert check["needs"] == ["flake-files", "flake-session"]
    assert check["if"] == "${{ !cancelled() && needs.flake-files.outputs.files != '' }}"
    assert "services" not in check, "the report job runs no tests: no Postgres or Redis"
    assert check["timeout-minutes"] <= 5
    download = uses_step(check, "actions/download-artifact")
    assert download["with"]["pattern"] == "flake-session-*"
    assert download["with"]["merge-multiple"] is True
    assert download["with"]["path"] == "junit"
    rep = runs(check)
    assert 'args="--repeat-count 2 --expect-runs 20 --require-pass"' in rep
    assert "flaky_report.py $args" in rep and "junit/flake-[0-9]*.xml" in rep
    assert "junit/flake-perf-*.xml" in rep and "junit/flake-ids-*.txt" in rep
    assert '[ "$SESSIONS" != success ]' in rep
    reporting = [s for s in check["steps"] if "flaky_report.py" in str(s.get("run") or "")]
    assert len(reporting) == 1
    assert (reporting[0].get("env") or {}).get("SESSIONS") == "${{ needs.flake-session.result }}"


def test_the_flake_gate_fails_where_it_used_to_warn() -> None:
    """A run short of 20 is a failure, never a warning (audit 2.14, 2026-12-05): a session
    at its time limit fails its job, fewer than 10 sessions' files fail the check, and the
    report fails short tests and any failed run. 10 sessions x `--count 2` is the 20."""
    jobs = load("ci.yml")["jobs"]
    session, check = jobs["flake-session"], jobs["flake-check"]
    for job in (session, check):
        assert "::warning::" not in runs(job)
    cmd = runs(session)
    assert '124|137) echo "::error::' in cmd and "failed=1" in cmd and "exit $failed" in cmd
    sessions = len(session["strategy"]["matrix"]["session"])
    count = int(re.search(r"--count (\d+) ", cmd).group(1))  # type: ignore[union-attr]
    rep = runs(check)
    expect = int(re.search(r"--expect-runs (\d+)", rep).group(1))  # type: ignore[union-attr]
    assert sessions * count == expect == 20
    for files in ("sessions", "perf", "ids"):
        assert f"[ ${{#{files}[@]}} -lt {sessions} ]" in rep
    assert "--expect-ids" in rep and "--excluded" in rep


def test_the_id_lists_select_exactly_what_the_runs_select() -> None:
    """flake-check judges the runs by the lists: the selected list's marker expression
    must select exactly the tests the main run or the perf run selects (no test in
    both), and the excluded list's exactly the rest. Checked over every combination of
    the markers the expressions name, as pytest evaluates them."""
    from _pytest.mark.expression import Expression

    cmd = runs(load("ci.yml")["jobs"]["flake-session"])

    def expr(pattern: str) -> Expression:
        (found,) = re.findall(pattern, cmd)
        return Expression.compile(found)

    selected = expr(r"collect \"flake-ids-\$SESSION\.txt\" '([^']+)'")
    excluded = expr(r"collect \"flake-excluded-\$SESSION\.txt\" '([^']+)'")
    main = expr(r"-m '([^']+)' --junitxml=\"flake-\$SESSION\.xml\"")
    perf = expr(r"-m '([^']+)' --junitxml=\"flake-perf-\$SESSION\.xml\"")
    markers = ("network", "acceptance", "perf", "podroot", "postgres")
    for bits in range(2 ** len(markers)):
        have = {m for i, m in enumerate(markers) if bits >> i & 1}

        def has(name: str, **_: object) -> bool:
            return name in have  # noqa: B023 (used at once, in this iteration)

        in_main, in_perf = main.evaluate(has), perf.evaluate(has)
        assert not (in_main and in_perf), have
        assert selected.evaluate(has) == (in_main or in_perf), have
        assert excluded.evaluate(has) == (not selected.evaluate(has)), have
    assert len(re.findall(r"^\s*collect \"", cmd, re.M)) == 2, "one collection per list"


def test_perf_tests_run_alone() -> None:
    """Timing benchmarks (marker `perf`) never share the CPU with the parallel suite and
    measure once (audit 2.15): deselected by default, run in their own step after the
    suite, in flake-check after the CPU load stops, and in the flake hunt; a skip or an
    empty selection is not a pass."""
    ini = (ROOT / "pytest.ini").read_text()
    deselect = "-m 'not network and not acceptance and not podroot and not perf'"
    assert f"addopts = --dist loadgroup {deselect}" in ini
    assert re.search(r"^    perf: ", ini, re.M), "marker `perf` is not registered"
    bench = load("ci.yml")["jobs"]["bench"]
    steps = [str(s.get("run") or "") for s in bench["steps"]]
    suite = steps.index("uv run pytest -q -n auto")
    (perf,) = [i for i, r in enumerate(steps) if "-m perf" in r]
    assert perf > suite
    assert "uv run pytest -q -n 0 -m perf --junitxml=perf.xml" in steps[perf]
    assert "flaky_report.py --expect-runs 1 --require-pass" in steps[perf]
    cmd = runs(load("ci.yml")["jobs"]["flake-session"])
    perf_run = cmd.index("-m 'perf and not network and not acceptance'")
    assert cmd.index("kill $hogs") < cmd.index("wait\n") < perf_run
    assert "-n 0 $repeat" in cmd[perf_run - 200 : perf_run]
    assert '--junitxml="flake-perf-$SESSION.xml"' in cmd
    hunt = runs(load("flake-hunt.yml")["jobs"]["suite"])
    assert "pytest -q -n 0 -m perf --junitxml=junit-perf.xml" in hunt
    report_job = runs(load("flake-hunt.yml")["jobs"]["report"])
    assert "--expect-runs 3 --require-pass" in report_job and "junit-perf.xml" in report_job
    overhead = (ROOT / "services/gateway/tests/test_gateway_overhead.py").read_text()
    assert "pytest.mark.perf" in overhead
    assert "ATTEMPTS" not in overhead and "min(" not in overhead


def test_flake_jobs_pin_actions_by_commit() -> None:
    jobs = load("ci.yml")["jobs"]
    assert "flake-session" in jobs, "no `flake-session` job in ci.yml"
    for name in ("flake-session", "flake-check"):
        used = [str(s["uses"]) for s in jobs[name]["steps"] if "uses" in s]
        assert used, f"{name} uses no actions"
        for action in used:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action), (
                f"{name}: {action} is not pinned by commit"
            )


def test_pytest_randomly_only_in_the_flake_hunt() -> None:
    """Installed, pytest-randomly shuffles every run; the hunt adds it with `--with`."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    names = {p["name"] for p in lock["package"]}
    assert "pytest-randomly" not in names
    assert "pytest-repeat" in names
    hunt = load("flake-hunt.yml")
    assert "schedule" in hunt[True] and "workflow_dispatch" in hunt[True]  # yaml: on -> True
    suite = hunt["jobs"]["suite"]
    assert suite["strategy"]["matrix"]["run"] == [1, 2, 3]
    assert "uv run --frozen --with pytest-randomly==" in runs(suite)
    assert "randomly" not in (WORKFLOWS / "ci.yml").read_text()
    report_job = hunt["jobs"]["report"]
    assert report_job["permissions"]["issues"] == "write"
    assert "gh issue create" in runs(report_job) and "gh issue edit" in runs(report_job)
    # The hunt's issue is found by its exact title, not as the newest `flaky-tests` issue
    # (other issues carry the label; the hunt would overwrite one's body).
    assert "--limit 1 \\" not in runs(report_job)
    assert 'title="Flaky tests (weekly flake hunt)"' in runs(report_job)
    assert "select(.title ==" in runs(report_job)


def test_acceptance_idle_stop_outlasts_m1s_longest_request_gap() -> None:
    """M1's longest stretch without a request to a ready model is qwen3-8b's in item a:
    the other model's killed pod is replaced (183-196 s in CI), its `reset` is applied
    (up to two 15 s manager ticks), then a few seconds of requests; 211 s in run
    48428410422. M2's idle_stop check accepts at most 900 s."""
    longest_gap_s = 196 + 2 * 15 + 20
    env = load("ci.yml")["jobs"]["acceptance-suite"]["env"]
    assert longest_gap_s < int(env["LOOM_POOLMGR_IDLE_STOP_S"]) <= 900
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "LOOM_POOLMGR_IDLE_STOP_S: ${LOOM_POOLMGR_IDLE_STOP_S:-600}" in compose
