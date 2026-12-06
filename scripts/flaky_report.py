"""Find tests with mixed results across repeated runs (plan R15), and, for the PR gate,
tests that did not run as often as they must or failed.

Reads pytest JUnit XML files (one repeated run from pytest-repeat, or several runs of the
same suite), groups every execution by test, and prints a Markdown report. A test is
flaky when at least one execution passed and at least one failed (a failure or an error).
A run is a pass or a failure; a skip is not a run.

    python3 scripts/flaky_report.py --repeat-count 2 --expect-runs 20 --require-pass \\
        --expect-ids flake-ids-1.txt ... flake-*.xml                 # CI job flake-check
    python3 scripts/flaky_report.py junit-1.xml junit-2.xml ...       # workflow flake-hunt

`--repeat-count N` strips pytest-repeat's `[i-N]` / `-i-N]` suffix from test names so the
copies of a test count as one test (across all the files given).

The gate's options (the flake hunt's mixed-results report passes none of them):
- `--expect-runs N`: every test must have run (passed or failed) at least N times: each
  test in the JUnit files (one that only skipped ran 0 times), and each test listed in an
  `--expect-ids` file (`pytest --collect-only -q` output: what the sessions selected; a
  test missing from every JUnit file ran 0 times). Short tests are listed by name.
- `--require-pass`: any failed run is a failure, not only a flaky test.
- `--excluded FILE`: tests out of the gate's scope (network, acceptance), listed by name
  as not flake-checked; never counted as checked.

Exit status: 1 when any test is flaky (or, with `--require-pass`, failed at all), else 3
when a test ran fewer than `--expect-runs` times (or, with `--expect-runs`, nothing ran
and nothing is excluded), else 2 when a file could not be read, else 0. Stdlib only: it
runs on the runner's own python3.
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# A `pytest --collect-only -q` line naming a test: `path/to/test_x.py::...`.
NODEID = re.compile(r"^[^\s:]+\.py::\S")


@dataclass
class Test:
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    messages: list[str] = field(default_factory=list)

    @property
    def runs(self) -> int:
        return self.passed + self.failed


def strip_repeat(name: str, count: int | None) -> str:
    """`t[3-20]` -> `t`, `t[a-3-20]` -> `t[a]` (only for the given repeat count). Also drops
    the `@<group>` that xdist's `--dist loadgroup` appends to `xdist_group` tests."""
    name = re.sub(r"@[^\[\]@]*$", "", name)
    if count is None:
        return name
    name = re.sub(rf"\[\d+-{count}\]$", "", name)
    return re.sub(rf"-\d+-{count}\]$", "]", name)


def nodeid_key(nodeid: str) -> str:
    """A pytest node id as its JUnit `classname::name` key, the way pytest's junitxml
    builds them: `a/tests/test_x.py::TestC::t[p]` -> `a.tests.test_x.TestC::t[p]`."""
    path, bracket, params = nodeid.strip().partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] = strip_repeat(names[-1] + bracket + params, None)
    return f"{'.'.join(names[:-1])}::{names[-1]}"


def read_ids(paths: list[Path], problems: list[str]) -> set[str]:
    """The test keys named in `pytest --collect-only -q` outputs (other lines ignored)."""
    keys: set[str] = set()
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            problems.append(f"{path}: unreadable ({e})")
            continue
        keys.update(nodeid_key(line) for line in text.splitlines() if NODEID.match(line))
    return keys


def first_line(text: str, limit: int = 200) -> str:
    line = next((s.strip() for s in text.splitlines() if s.strip()), "")
    line = line.replace("`", "'").replace("|", "/")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def collect(paths: list[Path], repeat_count: int | None) -> tuple[dict[str, Test], list[str]]:
    tests: dict[str, Test] = defaultdict(Test)
    problems: list[str] = []
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as e:
            problems.append(f"{path}: unreadable ({e})")
            continue
        for case in root.iter("testcase"):
            name = case.get("name")
            if not name:  # a test still running when the run was interrupted
                continue
            key = f"{case.get('classname', '')}::{strip_repeat(name, repeat_count)}"
            test = tests[key]
            bad = [c for c in case if c.tag in ("failure", "error")]
            if bad:
                test.failed += 1
                if len(test.messages) < 3:
                    test.messages.append(first_line(bad[0].get("message") or bad[0].text or ""))
            elif any(c.tag == "skipped" for c in case):
                test.skipped += 1
            else:
                test.passed += 1
    return dict(tests), problems


@dataclass
class Verdict:
    flaky: list[str]
    failed: list[str]  # failed in every run
    short: list[str]  # ran fewer than expect_runs times
    nothing_ran: bool  # with expect_runs: no test at all and none excluded


def report(
    tests: dict[str, Test],
    problems: list[str],
    expect_runs: int | None,
    title: str,
    *,
    excluded: set[str] | frozenset[str] = frozenset(),
) -> tuple[str, Verdict]:
    flaky = sorted(k for k, t in tests.items() if t.passed and t.failed)
    always = sorted(k for k, t in tests.items() if t.failed and not t.passed)
    short = sorted(k for k, t in tests.items() if expect_runs is not None and t.runs < expect_runs)
    ran = [t.runs for t in tests.values() if t.runs]
    nothing_ran = expect_runs is not None and not tests and not excluded
    out = [f"## {title}", ""]
    for p in problems:
        out.append(f"- :warning: {p}")
    if not ran:
        out.append("No test executions found.")
    else:
        out.append(
            f"{len(ran)} tests, {sum(ran)} executions (each test ran {min(ran)} to {max(ran)}"
            f" times). **{len(flaky)} flaky** (passed and failed), {len(always)} failed every"
            " run."
        )
    if nothing_ran:
        out.append(
            f"\n:x: No test ran and none is excluded: nothing shows {expect_runs} runs of anything."
        )
    if short:
        out.append(
            f"\n:x: {len(short)} tests ran fewer than {expect_runs} times (a skip is not a"
            " run; a test the sessions selected that no JUnit file holds ran 0 times)."
        )
    sections = (
        ("Flaky: passed and failed", flaky),
        ("Failed every run", always),
        (f"Ran fewer than {expect_runs} times", short),
    )
    for heading, keys in sections:
        if not keys:
            continue
        out += ["", f"### {heading}", ""]
        for k in keys:
            t = tests[k]
            out.append(f"- `{k}`: {t.passed} passed, {t.failed} failed, {t.skipped} skipped")
            out += [f"  - `{m}`" for m in t.messages if m]
    if excluded:
        out += [
            "",
            "### NOT flake-checked (scope exclusion: network and acceptance tests are not"
            " repeated)",
            "",
        ]
        out += [f"- `{k}`" for k in sorted(excluded)]
    verdict = Verdict(flaky=flaky, failed=always, short=short, nothing_ran=nothing_ran)
    return "\n".join(out) + "\n", verdict


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("junit", nargs="+", type=Path, help="pytest --junitxml files")
    p.add_argument("--repeat-count", type=int, help="pytest-repeat's --count, to merge copies")
    p.add_argument(
        "--expect-runs", type=int, help="fail (exit 3) when a test ran fewer times than this"
    )
    p.add_argument("--require-pass", action="store_true", help="fail (exit 1) on any failed run")
    p.add_argument(
        "--expect-ids",
        action="append",
        type=Path,
        default=[],
        help="pytest --collect-only -q output: tests that must have run (repeatable)",
    )
    p.add_argument(
        "--excluded",
        action="append",
        type=Path,
        default=[],
        help="pytest --collect-only -q output: tests out of scope, listed (repeatable)",
    )
    p.add_argument("--title", default="Flaky tests")
    args = p.parse_args(argv)
    tests, problems = collect(args.junit, args.repeat_count)
    for key in read_ids(args.expect_ids, problems):
        tests.setdefault(key, Test())
    excluded = read_ids(args.excluded, problems)
    text, verdict = report(tests, problems, args.expect_runs, args.title, excluded=excluded)
    sys.stdout.write(text)
    if verdict.flaky or (args.require_pass and any(t.failed for t in tests.values())):
        return 1
    if verdict.short or verdict.nothing_ran:
        return 3
    return 2 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
