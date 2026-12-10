"""The pre-merge check of a batch PR (CLAUDE.md, "Batch merges", step 4, checks (a) to (e)).

It runs `git fetch origin`, reads the batch PR's head from GitHub (`<head>`, used by every
check), then runs checks (a) to (e) with the git and gh commands step 4 names, argument for
argument, with two changes: (a)'s `| head -1` is done by the script, which runs the `git rev-list`
alone, fails (a) unless every line it prints is a full SHA, and takes the first line; and
where step 4 writes `origin/main`, the script names `refs/remotes/origin/main` in full, so a
local tag or branch called `origin/main` (which git resolves first, with only a warning)
cannot stand in for the remote-tracking branch. Before the checks it reads that ref with
`git show-ref --verify --hash`, which takes only that exact ref; if it is missing after the
fetch, that is a tool error (exit 2), because git would then resolve the full name to a
local `refs/heads/` or `refs/tags/` ref of that name. Every check runs even when an earlier
one failed, where it can; a check that cannot run says why and counts as failed. A check passes
only on positive evidence: an empty first-parent line, a command that exits non-zero, or
output it cannot read is a FAIL, never a pass. So its per-check marks can show more checks
failed than step 4's commands alone: (b) and (d) also fail on an empty or unreadable
first-parent line, (c) on a `git log` line that is not a commit with exactly two parents,
and (d) runs on every commit on the line, so an ordinary commit fails (d) as well as (b). In
each such case (a) or (b) fails by step 4's commands too, so the verdict is the same.

Check (f), no review finding open on a member's listed SHA, is a judgement, not a command's
output: the script prints one line per member for the operator to complete (the CI run that
was green on the listed SHA, the review that cleared it, later reviews of it, and the user's
own yes if the member needs one), checks none of it, and its PASS covers (a) to (e) only.
It also prints, for the operator to complete and checking neither, a line for the CI run
green on `<head>` (step 4) and a line stating that the `--member` arguments are the batch
PR's own list (step 3): the script does not read that list. It never merges, pushes or
writes to GitHub; when (a) to (e) all pass it prints step 5's merge command for the operator.

Its output is Markdown to paste into the batch PR: the time (UTC), the batch PR and
`<head>`, `refs/remotes/origin/main`'s SHA, each command run with its output, each check's
PASS or FAIL, the operator's lines, and one verdict line, written as UTF-8. Stdlib only; git and
gh run as argument lists, so it runs the same on Linux, in Git Bash and in PowerShell. It
needs git 2.38 or later (for `git merge-tree --write-tree`) and gh signed in to the
repository.

    uv run python scripts/batch_merge_check.py --batch 130 \\
        --member 123=<full 40-hex SHA> --member 127=<full 40-hex SHA>

It needs Python 3.11 or later (for `datetime.UTC`); the repository pins 3.12, which
`uv run python` gives (a bare `python3` may be missing or older). `--repo PATH` runs it
on another checkout (default: the current directory).

Exit status: 0 when the batch PR is open, not a draft and based on `main`, and checks (a)
to (e) all pass; 1 when any of those fails; 2 for a usage error (an abbreviated or
malformed SHA, a duplicate PR number or SHA, no member, `--help`) or a tool error (git or
gh missing or failing outside a check, git older than 2.38, no `refs/remotes/origin/main`
after the fetch, an unreadable answer about the batch PR). Only exit 0 allows the merge,
and only on the `<head>` it names.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
MEMBER = re.compile(r"(\d+)=([0-9a-fA-F]+)")
GIT_VERSION = re.compile(r"git version (\d+)\.(\d+)")
MIN_GIT = (2, 38)
PR_FIELDS = "headRefOid,state,baseRefName,isDraft"
MEMBER_TEMPLATE = "{{.headRefOid}} {{.state}} {{.baseRefName}} {{.isDraft}}"
# Step 4's `origin/main`, named in full: a local tag or branch `origin/main` resolves first.
MAIN_REF = "refs/remotes/origin/main"
CHECKS = ("a", "b", "c", "d", "e")
TITLES = {
    "a": "The first-parent line starts at the current origin/main",
    "b": "Only merge commits of two parents on the first-parent line",
    "c": "The second parents are exactly the listed SHAs, one merge each, in PR-number order",
    "d": "Each merge's tree is a clean merge of its two parents",
    "e": "Each member PR is open, not a draft, based on main, head still its listed SHA",
}


@dataclass(frozen=True)
class Run:
    """One command the script ran: its arguments (the tool first) and what it gave."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    def shown(self) -> str:
        return shlex.join(self.args)


# Runs `gh <args>` and returns the Run; a test passes a fake that never touches the network.
GhRunner = Callable[[Sequence[str]], Run]


class UsageError(Exception):
    """The command line cannot name a batch to check (exit 2)."""


class ToolError(Exception):
    """git or gh is missing, too old, or failed outside a check (exit 2)."""


def run_tool(repo: Path, args: Sequence[str]) -> Run:
    try:
        p = subprocess.run(
            list(args),
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as e:
        raise ToolError(f"cannot run {args[0]}: {e}") from None
    return Run(tuple(args), p.returncode, p.stdout, p.stderr)


def run_git(repo: Path, *args: str) -> Run:
    return run_tool(repo, ["git", *args])


def make_gh(repo: Path, exe: str = "gh") -> GhRunner:
    """The real GitHub answers: `gh` run in the repository (it finds the repo from there)."""

    def gh(args: Sequence[str]) -> Run:
        run = run_tool(repo, [exe, *args])
        return Run(("gh", *run.args[1:]), run.returncode, run.stdout, run.stderr)

    return gh


def git_version(text: str) -> tuple[int, int]:
    m = GIT_VERSION.search(text)
    if not m:
        raise ToolError(f"cannot read git's version from {text.strip()!r}")
    return int(m[1]), int(m[2])


@dataclass
class Check:
    name: str
    runs: list[Run] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    passed: bool = False

    def fail(self, note: str) -> None:
        self.notes.append(f"FAIL: {note}")
        self.passed = False


@dataclass
class Report:
    batch: int
    members: dict[int, str]
    started: str
    setup: list[Run] = field(default_factory=list)
    head: str = ""
    origin_main: str = ""
    batch_pr: Check = field(default_factory=lambda: Check("batch PR"))
    checks: dict[str, Check] = field(default_factory=dict)
    error: str = ""

    @property
    def failed(self) -> list[str]:
        """The checks that did not pass, `batch PR` first, then (a) to (e) in order."""
        out = [] if self.batch_pr.passed else ["batch PR"]
        return out + [n for n in CHECKS if not (n in self.checks and self.checks[n].passed)]

    @property
    def ok(self) -> bool:
        return not self.error and not self.failed

    def exit_code(self) -> int:
        return 2 if self.error else (0 if self.ok else 1)


def parse_members(raw: Sequence[str]) -> dict[int, str]:
    """`N=SHA` pairs, each a PR number and its listed full 40-hex SHA."""
    if not raw:
        raise UsageError("no member: give each PR in the batch as --member <number>=<full SHA>")
    members: dict[int, str] = {}
    for item in raw:
        m = MEMBER.fullmatch(item.strip())
        if not m or int(m[1]) <= 0:
            raise UsageError(f"--member {item!r}: not <PR number>=<full 40-hex SHA>")
        number, sha = int(m[1]), m[2].lower()
        if not SHA.fullmatch(sha):
            raise UsageError(f"--member {item!r}: the SHA must be the full 40 hex digits")
        if number in members:
            raise UsageError(f"--member {item!r}: PR #{number} is listed twice")
        if sha in members.values():
            raise UsageError(f"--member {item!r}: SHA {sha} is listed twice")
        members[number] = sha
    return dict(sorted(members.items()))


def read_batch_pr(report: Report, gh: GhRunner) -> None:
    """The batch PR's head, state, base and draft flag from GitHub; `<head>` for every check."""
    run = gh(["pr", "view", str(report.batch), "--json", PR_FIELDS])
    report.setup.append(run)
    if run.returncode != 0:
        raise ToolError(f"gh pr view {report.batch} exited {run.returncode}")
    try:
        doc = json.loads(run.stdout)
    except ValueError:
        raise ToolError(f"gh pr view {report.batch}: the answer is not JSON") from None
    if not isinstance(doc, dict) or set(PR_FIELDS.split(",")) - set(doc):
        raise ToolError(f"gh pr view {report.batch}: the answer lacks {PR_FIELDS}")
    head, check = doc["headRefOid"], report.batch_pr
    check.passed = True
    if isinstance(head, str) and SHA.fullmatch(head):
        report.head = head
    else:
        check.fail(f"its head on GitHub, {head!r}, is not a full 40-hex SHA")
    if doc["state"] != "OPEN":
        check.fail(f"the batch PR is {doc['state']}, not OPEN")
    if doc["isDraft"] is not False:
        check.fail(f"the batch PR's isDraft is {doc['isDraft']!r}, not false")
    if doc["baseRefName"] != "main":
        check.fail(f"the batch PR is based on {doc['baseRefName']!r}, not main")


def head_is_local(report: Report, repo: Path) -> bool:
    if not report.head:
        return False
    run = run_git(repo, "cat-file", "-t", report.head)
    report.batch_pr.runs.append(run)
    if run.returncode == 0 and run.stdout.strip() == "commit":
        return True
    report.batch_pr.fail(f"<head> {report.head} is not a commit in the local repository")
    return False


def check_a(repo: Path, head: str) -> tuple[Check, list[str] | None]:
    """(a), and the first-parent line (oldest first) for (b) and (d); None if unreadable."""
    c = Check("a")
    rng = f"{MAIN_REF}..{head}"
    line_run = run_git(repo, "rev-list", "--first-parent", "--reverse", rng)
    c.runs.append(line_run)
    if line_run.returncode != 0:
        c.fail("the first-parent rev-list exited non-zero")
        return c, None
    line = line_run.stdout.split()
    if not all(SHA.fullmatch(s) for s in line):
        c.fail("the first-parent rev-list printed something other than full SHAs")
        return c, None
    if not line:
        c.fail("the first-parent line is empty (step 4's command errors on it)")
        return c, line
    first = run_git(repo, "rev-parse", f"{line[0]}^1")
    main = run_git(repo, "rev-parse", MAIN_REF)
    c.runs += [first, main]
    got, want = first.stdout.strip(), main.stdout.strip()
    if first.returncode != 0 or main.returncode != 0:
        c.fail("a rev-parse exited non-zero")
    elif not (SHA.fullmatch(got) and SHA.fullmatch(want)):
        c.fail("a rev-parse printed something other than one full SHA")
    elif got != want:
        c.fail(f"the line starts at {got}, not at {MAIN_REF} {want}")
    else:
        c.passed = True
    return c, line


def check_b(repo: Path, head: str, line: list[str] | None) -> Check:
    c = Check("b")
    rng = f"{MAIN_REF}..{head}"
    c.passed = True
    for limit in ("--max-parents=1", "--min-parents=3"):
        run = run_git(repo, "rev-list", "--first-parent", limit, rng)
        c.runs.append(run)
        if run.returncode != 0:
            c.fail(f"rev-list {limit} exited non-zero")
        elif run.stdout.strip():
            what = "no merge" if limit == "--max-parents=1" else "more than two parents"
            c.fail(f"commits on the first-parent line with {what}: {run.stdout.split()}")
    if line is None:
        c.fail("(a)'s first-parent rev-list could not be read, so nothing shows the line holds")
    elif not line:
        c.fail("the first-parent line is empty: printing nothing shows nothing")
    return c


def check_c(repo: Path, head: str, members: dict[int, str]) -> Check:
    c = Check("c")
    run = run_git(repo, "log", "--first-parent", "--format=%H %P", f"{MAIN_REF}..{head}")
    c.runs.append(run)
    if run.returncode != 0:
        c.fail("git log exited non-zero")
        return c
    rows = [r.split() for r in run.stdout.splitlines() if r.strip()]  # newest first
    c.passed = True
    bad = [" ".join(r) for r in rows if len(r) != 3 or not all(SHA.fullmatch(s) for s in r)]
    if bad:
        c.fail(f"lines that are not a merge with its two parents: {bad}")
    third = Counter(r[2] for r in rows if len(r) >= 3)
    listed = {sha: n for n, sha in members.items()}
    for sha, n in listed.items():
        if third[sha] == 0:
            c.fail(f"#{n}'s listed SHA {sha} is not a second parent on the line")
        elif third[sha] > 1:
            c.fail(f"#{n}'s listed SHA {sha} is a second parent {third[sha]} times")
    for sha in sorted(set(third) - set(listed)):
        c.fail(f"a second parent that is no listed SHA: {sha}")
    # Step 2: one merge per PR, in PR-number order. Read oldest to newest along the line.
    order = [listed[r[2]] for r in reversed(rows) if len(r) >= 3 and r[2] in listed]
    if any(a >= b for a, b in pairwise(order)):
        shown = ", ".join(f"#{n}" for n in order)
        c.fail(f"the merges, oldest first, are of {shown}: not in ascending PR-number order")
    return c


def check_d(repo: Path, line: list[str] | None) -> Check:
    c = Check("d")
    if line is None:
        c.fail("cannot run: (a)'s first-parent rev-list could not be read")
        return c
    if not line:
        c.fail("the first-parent line is empty: no merge to show")
        return c
    c.passed = True
    for merge in line:
        mt = run_git(repo, "merge-tree", "--write-tree", f"{merge}^1", f"{merge}^2")
        tree = run_git(repo, "rev-parse", f"{merge}^{{tree}}")
        c.runs += [mt, tree]
        got = (mt.stdout.splitlines() or [""])[0].strip()
        want = tree.stdout.strip()
        if mt.returncode != 0:
            c.fail(f"{merge}: merge-tree exited {mt.returncode} (not a clean merge)")
        elif tree.returncode != 0 or not SHA.fullmatch(want) or not SHA.fullmatch(got):
            c.fail(f"{merge}: a tree id could not be read")
        elif got != want:
            c.fail(f"{merge}: its tree {want} is not the clean merge's tree {got}")
    return c


def check_e(gh: GhRunner, members: dict[int, str]) -> Check:
    c = Check("e")
    c.passed = True
    for n, sha in members.items():
        run = gh(["pr", "view", str(n), "--json", PR_FIELDS, "--template", MEMBER_TEMPLATE])
        c.runs.append(run)
        want = f"{sha} OPEN main false"
        if run.returncode != 0:
            c.fail(f"#{n}: gh exited {run.returncode}")
        elif run.stdout.strip() != want:
            c.fail(f"#{n}: printed {run.stdout.strip()!r}, not {want!r}")
    return c


def check_batch(repo: Path, batch: int, members: dict[int, str], gh: GhRunner) -> Report:
    """Fetch, read the batch PR, and run (a) to (e). A tool error is kept in the report."""
    started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    report = Report(batch=batch, members=members, started=started)
    try:
        version = run_git(repo, "version")
        report.setup.append(version)
        if version.returncode != 0:
            raise ToolError("git version exited non-zero")
        if git_version(version.stdout) < MIN_GIT:
            raise ToolError(f"{version.stdout.strip()}: check (d) needs git 2.38 or later")
        fetch = run_git(repo, "fetch", "origin")
        report.setup.append(fetch)
        if fetch.returncode != 0:
            raise ToolError(f"git fetch origin exited {fetch.returncode}")
        # `show-ref --verify` takes only that exact ref. If it is missing, `rev-parse` of the
        # full name falls through to a local `refs/heads/` or `refs/tags/` ref of that name.
        main = run_git(repo, "show-ref", "--verify", "--hash", MAIN_REF)
        report.setup.append(main)
        if main.returncode != 0 or not SHA.fullmatch(main.stdout.strip()):
            raise ToolError(f"git show-ref --verify --hash {MAIN_REF} gave no SHA")
        report.origin_main = main.stdout.strip()
        read_batch_pr(report, gh)
        if head_is_local(report, repo):
            a, line = check_a(repo, report.head)
            report.checks["a"] = a
            report.checks["b"] = check_b(repo, report.head, line)
            report.checks["c"] = check_c(repo, report.head, members)
            report.checks["d"] = check_d(repo, line)
        else:
            for n in ("a", "b", "c", "d"):
                c = Check(n)
                c.fail("cannot run: no <head> that is a commit in the local repository")
                report.checks[n] = c
        report.checks["e"] = check_e(gh, members)
    except ToolError as e:
        report.error = str(e)
    return report


def fence(text: str) -> str:
    """A fence longer than any backtick run in `text`."""
    runs = [len(m) for m in re.findall(r"`+", text)]
    return "`" * max(3, max(runs, default=0) + 1)


def show_runs(runs: list[Run]) -> list[str]:
    if not runs:
        return []
    body = []
    for r in runs:
        body.append(f"$ {r.shown()}")
        body += [s for s in r.stdout.rstrip("\n").splitlines()]
        body += [f"[stderr] {s}" for s in r.stderr.rstrip("\n").splitlines()]
        body.append(f"[exit {r.returncode}]")
    text = "\n".join(body)
    f = fence(text)
    return [f + "text", text, f]


def render(report: Report) -> str:
    out = ['## Batch pre-merge check (CLAUDE.md, "Batch merges", step 4)', ""]
    out.append(f"- Time (UTC): {report.started}")
    out.append(f"- Batch PR: #{report.batch}")
    out.append(f"- `<head>` (the batch PR's head on GitHub): `{report.head or 'not read'}`")
    out.append(f"- `{MAIN_REF}` after the fetch: `{report.origin_main or 'not read'}`")
    out.append(
        f"- Where step 4 writes `origin/main`, this script names `{MAIN_REF}` in full, so a"
        " local tag or branch called `origin/main` cannot stand in for it."
    )
    for n, sha in report.members.items():
        out.append(f"- Member #{n}, listed SHA `{sha}`")
    out += ["", f"### Setup: git version, fetch, {MAIN_REF} and the batch PR", ""]
    out += show_runs(report.setup)
    if report.head or report.batch_pr.notes:
        verdict = "PASS" if report.batch_pr.passed else "FAIL"
        out += ["", f"### The batch PR is open, not a draft, based on main: {verdict}", ""]
        out += show_runs(report.batch_pr.runs)
        out += [f"- {note}" for note in report.batch_pr.notes]
    for name in CHECKS:
        if name not in report.checks:
            continue
        c = report.checks[name]
        out += ["", f"### ({name}) {TITLES[name]}: {'PASS' if c.passed else 'FAIL'}", ""]
        out += show_runs(c.runs)
        out += [f"- {note}" for note in c.notes]
    out += ["", "### The member list and CI on `<head>`: NOT CHECKED here", ""]
    out.append(
        "Not checked by this script. The operator completes each line (step 4): the `--member`"
        " arguments are copied from the batch PR's list (step 3), one for each PR listed there"
        " and no others; and the CI run that was green on `<head>`."
    )
    out.append("")
    out.append(
        f"- The members above are the batch PR #{report.batch}'s list, one for each PR listed"
        " there and no others: ____"
    )
    out.append(
        f"- Batch PR #{report.batch} `<head>` `{report.head or 'not read'}`:"
        " CI run green on this SHA ____"
    )
    out += ["", "### (f) No review finding open on a member's listed SHA: NOT CHECKED here", ""]
    out.append(
        "Not checked by this script. The operator completes each line (step 4 (f)): the CI run"
        " that was green on the listed SHA, the review that cleared it and any later review of"
        ' it, and whether the member needs the user\'s own yes ("Merging into `main`") and, if'
        " it does, that yes with its date. A member with a finding open, with no green CI run"
        " on its listed SHA, or without a yes it needs leaves the batch (step 1)."
    )
    out.append("")
    for n, sha in report.members.items():
        out.append(
            f"- #{n} `{sha}`: CI run green on this SHA ____; cleared by review ____;"
            " later reviews of this SHA: ____; the user's own yes needed: none, or that yes"
            " and its date ____"
        )
    out += [
        "",
        "This script's PASS covers (a) to (e) only; the member list, the CI run on `<head>`"
        " and (f) are the operator's statements.",
        "",
    ]
    if report.error:
        out.append(f"**Verdict: ERROR: {report.error}. Nothing may be merged (exit 2).**")
    elif report.ok:
        out.append(f"**Verdict: PASS: (a) to (e) on `<head>` {report.head} (exit 0).**")
        out += [
            "",
            "Step 5's merge command, for this head only, once the operator's lines above are"
            " completed:",
            "",
            f"    gh pr merge {report.batch} --merge --match-head-commit {report.head}",
        ]
    else:
        failed = ", ".join(n if n == "batch PR" else f"({n})" for n in report.failed)
        out.append(f"**Verdict: FAIL: {failed}. Nothing may be merged (exit 1).**")
    return "\n".join(out) + "\n"


def write_report(text: str) -> None:
    """Writes the report to stdout as UTF-8. On Windows a redirected stdout is cp1252, which
    cannot encode every character git or gh may print (U+FFFD from an unreadable byte)."""
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(text)
        return
    sys.stdout.flush()
    buffer.write(text.encode("utf-8"))
    buffer.flush()


def main(argv: Sequence[str] | None = None, gh: GhRunner | None = None) -> int:
    p = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0], add_help=False, exit_on_error=False
    )
    p.add_argument("-h", "--help", action="store_true", help="print this and exit 2")
    p.add_argument("--batch", type=int, help="the batch PR's number")
    p.add_argument("--member", action="append", default=[], help="<PR number>=<full SHA>")
    p.add_argument("--repo", type=Path, default=Path("."), help="the checkout (default: .)")
    try:
        args = p.parse_args(argv)
    except (argparse.ArgumentError, SystemExit) as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    if args.help:
        p.print_help()
        print("\nExit 2: --help runs no check.")
        return 2
    try:
        if args.batch is None or args.batch <= 0:
            raise UsageError("--batch <the batch PR's number> is required")
        members = parse_members(args.member)
        if args.batch in members:
            raise UsageError(f"the batch PR #{args.batch} is also listed as a member")
    except UsageError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    report = check_batch(args.repo, args.batch, members, gh or make_gh(args.repo))
    write_report(render(report))
    return report.exit_code()


if __name__ == "__main__":
    sys.exit(main())
