"""The batch pre-merge check, `scripts/batch_merge_check.py` (CLAUDE.md, "Batch merges",
step 4, checks (a) to (e); (f) stays the operator's statement).

Each test builds real throwaway git repositories under `tmp_path` (a bare `origin` and a
working clone, fixed identity and dates, no user or system git config, no signing) and
answers the script's GitHub questions with a fake, so nothing here uses the network or
Docker. The fake answers only the exact gh arguments step 4 names: any other call gets an
error, so a changed command shows as a failed check. Each test names the checks that must
fail; the failed set is asserted whole, so a check that starts failing (or passing) for
another reason shows too.

Needs git 2.38 or later (`git merge-tree --write-tree`): skipped with the reason on an older
git, except on CI (`GITHUB_ACTIONS` set), where an older git fails.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "batch_merge_check.py"
BATCH = 200
# Step 4's gh arguments, as CLAUDE.md writes them (not the script's constants).
FIELDS = "headRefOid,state,baseRefName,isDraft"
TEMPLATE = "{{.headRefOid}} {{.state}} {{.baseRefName}} {{.isDraft}}"
PASS_SENTENCE = "This script's PASS covers (a) to (e) only"
# Where step 4 writes `origin/main`, the script names the remote-tracking branch in full.
MAIN = "refs/remotes/origin/main"
FULL_NAME_SENTENCE = (
    f"Where step 4 writes `origin/main`, this script names `{MAIN}` in full, so a local tag"
    " or branch called `origin/main` cannot stand in for it."
)
UNKNOWN_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("batch_merge_check", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def git_new_enough() -> None:
    try:
        out = subprocess.run(["git", "version"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        reason = f"git is not usable here ({e})"
    else:
        m = re.search(r"git version (\d+)\.(\d+)", out)
        if m and (int(m[1]), int(m[2])) >= (2, 38):
            return
        reason = f"{out.strip()!r}: the check needs git 2.38 or later (merge-tree --write-tree)"
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(f"{reason}; CI must run these tests")
    pytest.skip(reason)


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixed identity and dates, and none of the user's or the system's git config, for
    the test's own git commands and for the script's."""
    empty = tmp_path / "empty-gitconfig"
    empty.write_bytes(b"")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(name, raising=False)
    env = {
        "GIT_AUTHOR_NAME": "Batch Test",
        "GIT_AUTHOR_EMAIL": "batch@example.invalid",
        "GIT_AUTHOR_DATE": "2026-12-01T00:00:00+00:00",
        "GIT_COMMITTER_NAME": "Batch Test",
        "GIT_COMMITTER_EMAIL": "batch@example.invalid",
        "GIT_COMMITTER_DATE": "2026-12-01T00:00:00+00:00",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "commit.gpgsign",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "core.autocrlf",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_MERGE_AUTOEDIT": "no",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def git(cwd: Path, *args: str, ok: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if ok and p.returncode != 0:
        raise AssertionError(f"git {shlex.join(args)} exited {p.returncode}: {p.stderr}")
    return p.stdout.strip()


class World:
    """A bare `origin` with `main`, a working clone, and three member commits, each on its
    own branch from `main`, each adding its own file (so their merges are clean)."""

    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self.repo = root / "work"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(root, "init", "-q", "-b", "main", str(self.repo))
        self.git("remote", "add", "origin", self.origin.as_posix())
        self.commit("base.txt", "base\n", "base")
        self.git("push", "-q", "origin", "main")
        self.members = {
            101: self.member("m101"),
            102: self.member("m102"),
            103: self.member("m103"),
        }

    def git(self, *args: str, ok: bool = True) -> str:
        return git(self.repo, *args, ok=ok)

    def commit(self, path: str, text: str, message: str) -> str:
        (self.repo / path).write_bytes(text.encode())
        self.git("add", path)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def member(self, name: str, path: str | None = None, text: str | None = None) -> str:
        self.git("checkout", "-q", "-B", name, "origin/main")
        return self.commit(path or f"{name}.txt", text or f"{name}\n", name)

    def batch(self, shas: Sequence[str], base: str = "origin/main", name: str = "batch") -> str:
        """Step 2's batch: `git merge --no-ff <sha>` of each, on a branch from `base`."""
        self.git("checkout", "-q", "-B", name, base)
        for sha in shas:
            self.git("merge", "-q", "--no-ff", "-m", f"Merge {sha[:7]}", sha)
        return self.git("rev-parse", "HEAD")

    def advance_main(self) -> str:
        """Another PR merges into `main` on GitHub: origin's main moves on."""
        self.git("checkout", "-q", "-B", "main", "origin/main")
        sha = self.commit("later.txt", "later\n", "later on main")
        self.git("push", "-q", "origin", "main")
        return sha

    def elsewhere(self) -> Path:
        """A second clone of `origin`, as GitHub or another machine: what it pushes is not
        in the working clone's refs or objects until the script's `git fetch origin`."""
        other = self.origin.parent / "elsewhere"
        if not other.exists():
            git(self.origin.parent, "clone", "-q", self.origin.as_posix(), str(other))
        else:
            git(other, "fetch", "-q", "origin")
        return other

    def advance_main_elsewhere(self) -> str:
        """`main` moves on origin, pushed from the second clone: the working clone's
        `origin/main` stays stale until the script fetches."""
        other = self.elsewhere()
        git(other, "checkout", "-q", "-B", "main", "origin/main")
        (other / "later.txt").write_bytes(b"later\n")
        git(other, "add", "later.txt")
        git(other, "commit", "-q", "-m", "later on main")
        git(other, "push", "-q", "origin", "main")
        return git(other, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path: Path, git_env: None, git_new_enough: None) -> World:
    return World(tmp_path)


class FakeGitHub:
    """GitHub's answers to `gh pr view`, for exactly step 4's arguments."""

    def __init__(self, mod: ModuleType, head: str, members: dict[int, str]) -> None:
        self.run_type = mod.Run
        self.prs: dict[int, dict[str, Any]] = {
            n: {"headRefOid": sha, "state": "OPEN", "baseRefName": "main", "isDraft": False}
            for n, sha in {BATCH: head, **members}.items()
        }
        self.broken: set[int] = set()
        # A PR whose `--json` answer is this text as given, in place of its fields.
        self.raw: dict[int, str] = {}
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: Sequence[str]) -> Any:
        args = tuple(args)
        self.calls.append(args)

        def answer(code: int, out: str, err: str = "") -> Any:
            return self.run_type(("gh", *args), code, out, err)

        if args[:2] != ("pr", "view") or len(args) < 3 or not args[2].isdigit():
            return answer(1, "", "unknown command")
        n, rest = int(args[2]), args[3:]
        if n in self.broken or n not in self.prs:
            return answer(1, "", f"GraphQL: Could not resolve to a PullRequest ({n})")
        pr = self.prs[n]
        if rest == ("--json", FIELDS):
            return answer(0, self.raw[n] if n in self.raw else json.dumps(pr) + "\n")
        if rest == ("--json", FIELDS, "--template", TEMPLATE):
            draft = "true" if pr["isDraft"] else "false"
            return answer(0, f"{pr['headRefOid']} {pr['state']} {pr['baseRefName']} {draft}")
        return answer(1, "", f"unexpected arguments {rest}")


def run(
    mod: ModuleType,
    repo: Path,
    gh: FakeGitHub,
    members: dict[int, str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, set[str]]:
    """The exit code, the printed report, and the checks it marks FAIL ("batch PR" for the
    batch PR's own state). The merge command must appear only with exit 0, and on exit 0 or
    1 all five checks (a) to (e) must be shown: every check runs even after another fails."""
    argv = ["--repo", str(repo), "--batch", str(BATCH)]
    for n, sha in members.items():
        argv += ["--member", f"{n}={sha}"]
    code = mod.main(argv, gh=gh)
    out = capsys.readouterr().out
    marks = dict(re.findall(r"^### \(([a-e])\) .*: (PASS|FAIL)$", out, re.M))
    failed = {n for n, verdict in marks.items() if verdict == "FAIL"}
    if re.search(r"^### The batch PR is open, not a draft, based on main: FAIL$", out, re.M):
        failed.add("batch PR")
    merge_line = f"gh pr merge {BATCH} --merge --match-head-commit"
    if code == 0:
        assert set(marks) == set("abcde") and not failed, out
        assert merge_line in out and "**Verdict: PASS" in out, out
    else:
        if code == 1:
            assert set(marks) == set("abcde"), f"checks shown: {sorted(marks)}\n{out}"
        assert merge_line not in out, f"a merge command printed with exit {code}:\n{out}"
        assert "**Verdict: PASS" not in out, out
    assert PASS_SENTENCE in out and FULL_NAME_SENTENCE in out
    # The operator's lines for step 3's list and step 4's CI on `<head>` (checked by nobody
    # but the operator), and the (f) line of each member.
    assert (
        f"- The members above are the batch PR #{BATCH}'s list, one for each PR listed there"
        " and no others: ____"
    ) in out
    head = re.search(r"^- `<head>` \(the batch PR's head on GitHub\): `([^`]+)`$", out, re.M)
    assert head, out
    assert f"- Batch PR #{BATCH} `<head>` `{head[1]}`: CI run green on this SHA ____" in out
    for n, sha in members.items():
        assert (
            f"- #{n} `{sha}`: CI run green on this SHA ____; cleared by review ____;"
            " later reviews of this SHA: ____; the user's own yes needed: none, or that yes"
            " and its date ____"
        ) in out
    return code, out, failed


# ------------------------------------------------------------------ batches that pass


@pytest.mark.parametrize("size", [2, 3])
def test_a_correct_batch_passes_a_to_e(
    mod: ModuleType,
    world: World,
    size: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    members = dict(list(world.members.items())[:size])
    head = world.batch(list(members.values()))
    main = world.git("rev-parse", "origin/main")
    gh = FakeGitHub(mod, head, members)
    real, git_calls = mod.run_git, []

    def recorded(repo: Path, *args: str) -> Any:
        git_calls.append(("git", *args))
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", recorded)
    code, out, failed = run(mod, world.repo, gh, members, capsys)
    assert code == 0 and failed == set(), out
    assert f"gh pr merge {BATCH} --merge --match-head-commit {head}" in out
    assert f"`<head>` (the batch PR's head on GitHub): `{head}`" in out
    assert f"`{MAIN}` after the fetch: `{main}`" in out
    assert re.search(r"^- Time \(UTC\): \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", out, re.M)
    # Every command, argument for argument as step 4 writes it (shown shell-quoted), but
    # for `origin/main`, which the script names in full.
    rng = f"{MAIN}..{head}"
    want = [
        ["git", "fetch", "origin"],
        ["git", "show-ref", "--verify", "--hash", MAIN],
        ["git", "rev-list", "--first-parent", "--reverse", rng],
        ["git", "rev-parse", MAIN],
        ["git", "rev-list", "--first-parent", "--max-parents=1", rng],
        ["git", "rev-list", "--first-parent", "--min-parents=3", rng],
        ["git", "log", "--first-parent", "--format=%H %P", rng],
    ]
    merges = world.git("rev-list", "--first-parent", rng).split()
    assert len(merges) == size
    for m in merges:
        want.append(["git", "merge-tree", "--write-tree", f"{m}^1", f"{m}^2"])
        want.append(["git", "rev-parse", f"{m}^{{tree}}"])
    for n in members:
        want.append(["gh", "pr", "view", str(n), "--json", FIELDS, "--template", TEMPLATE])
    want.append(["gh", "pr", "view", str(BATCH), "--json", FIELDS])
    for args in want:
        assert f"$ {shlex.join(args)}\n" in out, args
    # ...and every command the script ran is in the report.
    assert len(git_calls) == 10 + 2 * size, git_calls
    for call in git_calls:
        assert f"$ {shlex.join(call)}\n" in out, call
        assert all(a.startswith(MAIN) for a in call if "origin/main" in a), call
    assert len(gh.calls) == size + 1
    for call in gh.calls:
        assert f"$ {shlex.join(('gh', *call))}\n" in out, call


# ------------------------------------------------------------------ (a)


def test_a_batch_made_from_an_older_main_fails_a(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    world.advance_main()
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"a"}, out


def test_main_moved_on_origin_only_is_seen_by_the_fetch_and_fails_a(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """`main` moved on origin but not in the working clone, whose `origin/main` is stale:
    the batch looks current there. The script's own `git fetch origin`, run before it reads
    `origin/main` and before the checks, is what makes (a) fail."""
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    stale = world.git("rev-parse", "origin/main")
    new_main = world.advance_main_elsewhere()
    assert new_main != stale and world.git("rev-parse", "origin/main") == stale
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"a"}, out
    assert f"`{MAIN}` after the fetch: `{new_main}`" in out
    assert f"not at {MAIN} {new_main}" in out


def test_a_batch_head_known_only_after_the_fetch_passes(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batch is built and pushed from the second clone, so `<head>` is not in the
    working clone until the script's `git fetch origin`: it passes only because the fetch
    runs before the checks."""
    members = {101: world.members[101], 102: world.members[102]}
    for name in ("m101", "m102"):
        world.git("push", "-q", "origin", name)
    other = world.elsewhere()
    git(other, "checkout", "-q", "-B", "batch", "origin/main")
    for sha in members.values():
        git(other, "merge", "-q", "--no-ff", "-m", f"Merge {sha[:7]}", sha)
    head = git(other, "rev-parse", "HEAD")
    git(other, "push", "-q", "origin", "batch")
    assert world.git("cat-file", "-t", head, ok=False) == ""
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 0 and failed == set(), out
    assert f"gh pr merge {BATCH} --merge --match-head-commit {head}" in out


def test_main_merged_into_the_batch_as_second_parent_fails_a(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batch updated with a merge of main, the batch as that merge's first parent: (a)
    fails (and (c), which sees main's head as a second parent nobody listed)."""
    members = {101: world.members[101], 102: world.members[102]}
    world.batch(list(members.values()))
    new_main = world.advance_main()
    world.git("checkout", "-q", "batch")
    world.git("merge", "-q", "--no-ff", "-m", "update from main", new_main)
    head = world.git("rev-parse", "HEAD")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"a", "c"}, out


def test_the_old_batch_merged_into_main_fails_c(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Merged the other way round (main first parent, the old batch head second): (a)
    and (b) hold, and (c) fails."""
    members = {101: world.members[101], 102: world.members[102]}
    old = world.batch(list(members.values()))
    world.advance_main()
    head = world.batch([old], name="batch2")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out


def test_an_empty_range_fails(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batch head is origin/main: nothing on the line is no evidence, so (a) to (d)
    fail; (e) still runs and passes."""
    members = {101: world.members[101]}
    head = world.git("rev-parse", "origin/main")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"a", "b", "c", "d"}, out
    assert "the first-parent line is empty" in out


@pytest.mark.parametrize("kind", ["tag", "branch"])
@pytest.mark.parametrize("built_on", ["old", "new"], ids=["stale-batch", "good-batch"])
def test_a_local_ref_named_origin_main_does_not_stand_in_for_it(
    mod: ModuleType,
    world: World,
    kind: str,
    built_on: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A local tag or branch called `origin/main` at the older main: git resolves the short
    name to it ahead of the remote-tracking branch (with only a warning). The verdict is the
    one `refs/remotes/origin/main` gives: a batch built on the older main fails (a), one
    built on the current main passes. The same run with the short name gives the opposite
    verdict, so the setup does catch a script that uses the short name."""
    members = {101: world.members[101], 102: world.members[102]}
    old = world.git("rev-parse", "origin/main")
    if built_on == "old":
        head = world.batch(list(members.values()))
        new = world.advance_main()
    else:
        new = world.advance_main()
        head = world.batch(list(members.values()))
    world.git(kind, "origin/main", old)
    assert world.git("rev-parse", MAIN) == new and world.git("rev-parse", "origin/main") == old
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    if built_on == "old":
        assert code == 1 and failed == {"a"}, out
        assert f"not at {MAIN} {new}" in out
    else:
        assert code == 0 and failed == set(), out
    assert f"`{MAIN}` after the fetch: `{new}`" in out
    # The counterfactual: the script with the short name, read with `rev-parse` (which
    # `show-ref --verify` would refuse), trusts the local ref.
    monkeypatch.setattr(mod, "MAIN_REF", "origin/main")
    real = mod.run_git

    def short_name_git(repo: Path, *args: str) -> Any:
        if args[:3] == ("show-ref", "--verify", "--hash"):
            return real(repo, "rev-parse", *args[3:])
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", short_name_git)
    argv = ["--repo", str(world.repo), "--batch", str(BATCH)]
    for n, sha in members.items():
        argv += ["--member", f"{n}={sha}"]
    short = mod.main(argv, gh=FakeGitHub(mod, head, members))
    short_out = capsys.readouterr().out
    assert short == (0 if built_on == "old" else 1), short_out


@pytest.mark.parametrize("stand_in", ["none", "heads", "tags"])
def test_no_remote_tracking_main_after_the_fetch_is_exit_2(
    mod: ModuleType, world: World, stand_in: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The fetch does not map origin's main to `refs/remotes/origin/main` (a fetch refspec
    to another name, as in a single-branch clone), and that ref is gone. With a local
    `refs/heads/refs/remotes/origin/main` or `refs/tags/refs/remotes/origin/main` at the
    older main, `git rev-parse refs/remotes/origin/main` resolves to it, and a stale batch
    would pass (a). The script reads the exact ref with `show-ref --verify`: a tool error,
    exit 2, with or without such a stand-in."""
    members = {101: world.members[101], 102: world.members[102]}
    old = world.git("rev-parse", "origin/main")
    head = world.batch(list(members.values()))
    world.advance_main()
    world.git("config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/trunk")
    world.git("update-ref", "-d", MAIN)
    if stand_in != "none":
        world.git("update-ref", f"refs/{stand_in}/{MAIN}", old)
        # The full name falls through to the stand-in: what the script must not trust.
        assert world.git("rev-parse", MAIN) == old
    code, out, _ = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 2, out
    assert f"**Verdict: ERROR: git show-ref --verify --hash {MAIN} gave no SHA." in out, out
    assert f"`{MAIN}` after the fetch: `not read`" in out
    assert world.git("show-ref", "--verify", "--hash", MAIN, ok=False) == ""


# ------------------------------------------------------------------ (b)


def test_an_ordinary_commit_on_the_line_fails_b(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """(b) fails; (c) cannot read that line as a merge with two parents, and (d) has no
    second parent to merge."""
    members = {101: world.members[101], 102: world.members[102]}
    world.batch([members[101]])
    world.commit("extra.txt", "extra\n", "a fix on the batch branch")
    world.git("merge", "-q", "--no-ff", "-m", "Merge 102", members[102])
    head = world.git("rev-parse", "HEAD")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"b", "c", "d"}, out
    assert "commits on the first-parent line with no merge" in out


def test_an_octopus_merge_fails_b(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = dict(world.members)
    world.batch([members[101]])
    world.git("merge", "-q", "--no-ff", "-m", "octopus", members[102], members[103])
    head = world.git("rev-parse", "HEAD")
    assert len(world.git("rev-list", "--parents", "-n", "1", head).split()) == 4
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"b", "c", "d"}, out
    assert "with more than two parents" in out


# ------------------------------------------------------------------ (c)


def test_a_listed_member_missing_from_the_branch_fails_c(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch([members[101]])
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out
    assert f"#102's listed SHA {members[102]} is not a second parent" in out


def test_an_extra_merge_of_an_unlisted_commit_fails_c(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch([members[101], members[102], world.members[103]])
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out
    assert f"a second parent that is no listed SHA: {world.members[103]}" in out


def test_a_member_merged_twice_fails_c(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """#101's listed SHA is a second parent twice: a second, clean merge of it (same tree)
    after the batch. (a), (b) and (d) hold; only (c)'s "one merge each" catches it."""
    members = {101: world.members[101], 102: world.members[102]}
    batch = world.batch(list(members.values()))
    tree = world.git("rev-parse", f"{batch}^{{tree}}")
    head = world.git("commit-tree", tree, "-p", batch, "-p", members[101], "-m", "again")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out
    assert f"#101's listed SHA {members[101]} is a second parent 2 times" in out


def test_a_member_merged_at_another_sha_fails_c(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its branch moved, and the batch merged the branch's new tip, not the listed SHA."""
    members = {101: world.members[101], 102: world.members[102]}
    world.git("checkout", "-q", "m102")
    moved = world.commit("m102.txt", "m102 moved\n", "m102 moved")
    head = world.batch([members[101], moved])
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out
    assert f"a second parent that is no listed SHA: {moved}" in out


@pytest.mark.parametrize(
    "order",
    [(101, 102), (102, 101), (101, 102, 103), (101, 103, 102), (102, 101, 103)],
    ids=["in-order", "out-of-order", "three-in-order", "three-last-pair", "three-first-pair"],
)
def test_the_merges_must_be_in_pr_number_order(
    mod: ModuleType, world: World, order: tuple[int, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    """Step 2 merges the members in PR-number order. The same members merged with a higher
    number before a lower one fail (c) only, and no merge command is printed. Three members
    out of order only in the last pair, or only in the first pair with the first and last
    merges in order, check that every pair is compared, not only the first or the ends."""
    members = {n: world.members[n] for n in order}
    head = world.batch([members[n] for n in order])
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    if list(order) == sorted(order):
        assert code == 0 and failed == set(), out
    else:
        assert code == 1 and failed == {"c"}, out
        shown = ", ".join(f"#{n}" for n in order)
        assert f"the merges, oldest first, are of {shown}: not in ascending PR-number" in out
        assert "gh pr merge" not in out


# ------------------------------------------------------------------ (d)


def test_a_conflict_resolved_on_the_batch_branch_fails_d(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    one = world.member("c1", "base.txt", "one\n")
    two = world.member("c2", "base.txt", "two\n")
    members = {111: one, 112: two}
    world.batch([one])
    world.git("merge", "-q", "--no-ff", two, ok=False)  # stops on the conflict
    assert world.git("diff", "--name-only", "--diff-filter=U") == "base.txt"
    (world.repo / "base.txt").write_bytes(b"one and two\n")
    world.git("add", "base.txt")
    world.git("commit", "-q", "--no-edit")
    head = world.git("rev-parse", "HEAD")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"d"}, out
    assert "merge-tree exited 1 (not a clean merge)" in out


def test_an_edit_slipped_into_a_clean_merge_fails_d(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    world.batch([members[101]])
    world.git("merge", "-q", "--no-ff", "--no-commit", members[102])
    (world.repo / "slipped.txt").write_bytes(b"not in any member\n")
    world.git("add", "slipped.txt")
    world.git("commit", "-q", "-m", "Merge 102")
    head = world.git("rev-parse", "HEAD")
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"d"}, out
    assert "is not the clean merge's tree" in out


# ------------------------------------------------------------------ (e)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("headRefOid", "moved"),
        ("state", "CLOSED"),
        ("state", "MERGED"),
        ("isDraft", True),
        ("baseRefName", "develop"),
    ],
    ids=["head-moved", "closed", "merged", "draft", "other-base"],
)
def test_a_member_not_as_listed_on_github_fails_e(
    mod: ModuleType,
    world: World,
    field: str,
    value: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.prs[102][field] = world.members[103] if value == "moved" else value
    code, out, failed = run(mod, world.repo, gh, members, capsys)
    assert code == 1 and failed == {"e"}, out
    assert "#102: printed '" in out and f"not '{members[102]} OPEN main false'" in out


def test_a_gh_error_on_a_member_fails_e(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.broken.add(101)
    code, out, failed = run(mod, world.repo, gh, members, capsys)
    assert code == 1 and failed == {"e"}, out
    assert "#101: gh exited 1" in out


# ------------------------------------------------------------------ the batch PR itself


@pytest.mark.parametrize(
    ("field", "value"),
    [("state", "CLOSED"), ("state", "MERGED"), ("isDraft", True), ("baseRefName", "develop")],
    ids=["closed", "merged", "draft", "other-base"],
)
def test_a_batch_pr_not_open_on_main_fails(
    mod: ModuleType,
    world: World,
    field: str,
    value: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The batch PR's own state fails the run; (a) to (e) still run and are shown."""
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.prs[BATCH][field] = value
    code, out, failed = run(mod, world.repo, gh, members, capsys)
    assert code == 1 and failed == {"batch PR"}, out
    assert "**Verdict: FAIL: batch PR." in out


def test_an_abbreviated_batch_head_on_github_fails(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub's answer gives the batch PR's head as 12 hex digits, a commit that exists: it
    is not used as `<head>`, so the batch PR check fails and (a) to (d) cannot run."""
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.prs[BATCH]["headRefOid"] = head[:12]
    code, out, failed = run(mod, world.repo, gh, members, capsys)
    assert code == 1 and failed == {"batch PR", "a", "b", "c", "d"}, out
    assert f"its head on GitHub, '{head[:12]}', is not a full 40-hex SHA" in out
    assert "cannot run: no <head> that is a commit in the local repository" in out


def test_a_batch_head_unknown_locally_fails(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101]}
    world.batch(list(members.values()))
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, UNKNOWN_SHA, members), members, capsys)
    assert code == 1 and failed == {"batch PR", "a", "b", "c", "d"}, out
    assert f"<head> {UNKNOWN_SHA} is not a commit in the local repository" in out
    assert "cannot run: no <head> that is a commit in the local repository" in out


# ------------------------------------------------------------------ tool errors


def test_a_gh_error_on_the_batch_pr_is_exit_2(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.broken.add(BATCH)
    code, out, _ = run(mod, world.repo, gh, members, capsys)
    assert code == 2 and f"**Verdict: ERROR: gh pr view {BATCH} exited 1." in out, out


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("not json\n", "is not JSON"),
        ("[]\n", "lacks"),
        ("{}\n", "lacks"),
        (json.dumps({"headRefOid": "x", "baseRefName": "main", "isDraft": False}), "lacks"),
    ],
    ids=["not-json", "a-list", "empty-object", "no-state"],
)
def test_an_unreadable_answer_about_the_batch_pr_is_exit_2(
    mod: ModuleType,
    world: World,
    answer: str,
    why: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """gh exits 0 but its answer about the batch PR is not JSON, or lacks one of the four
    fields: a tool error (exit 2), shown as such, never a crash or a check verdict."""
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    gh = FakeGitHub(mod, head, members)
    gh.raw[BATCH] = answer
    code, out, _ = run(mod, world.repo, gh, members, capsys)
    assert code == 2, out
    assert f"**Verdict: ERROR: gh pr view {BATCH}: the answer {why}" in out, out


def test_gh_missing_is_exit_2(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101]}
    world.batch(list(members.values()))
    argv = ["--repo", str(world.repo), "--batch", str(BATCH), "--member", f"101={members[101]}"]
    gh = mod.make_gh(world.repo, exe="no-such-gh-for-this-test")
    code = mod.main(argv, gh=gh)
    out = capsys.readouterr().out
    assert code == 2 and "cannot run no-such-gh-for-this-test" in out, out
    assert "gh pr merge" not in out


def test_a_failing_fetch_is_exit_2(
    mod: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    world.git("remote", "set-url", "origin", (world.repo.parent / "gone.git").as_posix())
    code, out, _ = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 2 and "**Verdict: ERROR: git fetch origin exited" in out, out


def test_a_git_command_failing_inside_a_check_fails_that_check(
    mod: ModuleType,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A rev-list of (b) that exits 128 printing nothing is a FAIL, not "printed nothing"."""
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    real = mod.run_git

    def flaky_git(repo: Path, *args: str) -> Any:
        if "--max-parents=1" in args:
            return mod.Run(("git", *args), 128, "", "fatal: simulated")
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", flaky_git)
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"b"}, out
    assert "rev-list --max-parents=1 exited non-zero" in out


def test_the_git_log_of_c_failing_fails_c(
    mod: ModuleType,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(c)'s `git log` exits 128 printing nothing: (c) fails, not "no second parents"."""
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    real = mod.run_git

    def flaky_git(repo: Path, *args: str) -> Any:
        if args[:1] == ("log",):
            return mod.Run(("git", *args), 128, "", "fatal: simulated")
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", flaky_git)
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"c"}, out
    assert "FAIL: git log exited non-zero" in out


def test_the_first_parent_rev_list_failing_fails_a_and_what_needs_it(
    mod: ModuleType,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(a)'s `rev-list --first-parent --reverse` exits 128: (a) fails, and (b) and (d),
    which need that line, say so and fail; (c) and (e) run their own commands and pass."""
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    real = mod.run_git

    def flaky_git(repo: Path, *args: str) -> Any:
        if "--reverse" in args:
            return mod.Run(("git", *args), 128, "", "fatal: simulated")
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", flaky_git)
    code, out, failed = run(mod, world.repo, FakeGitHub(mod, head, members), members, capsys)
    assert code == 1 and failed == {"a", "b", "d"}, out
    assert "the first-parent rev-list exited non-zero" in out
    assert "(a)'s first-parent rev-list could not be read, so nothing shows the line" in out
    assert "cannot run: (a)'s first-parent rev-list could not be read" in out


def test_git_older_than_2_38_is_exit_2(
    mod: ModuleType,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    members = {101: world.members[101]}
    head = world.batch(list(members.values()))
    real = mod.run_git

    def old_git(repo: Path, *args: str) -> Any:
        if args == ("version",):
            return mod.Run(("git", "version"), 0, "git version 2.37.4\n", "")
        return real(repo, *args)

    monkeypatch.setattr(mod, "run_git", old_git)
    gh = FakeGitHub(mod, head, members)
    code, out, _ = run(mod, world.repo, gh, members, capsys)
    assert code == 2 and "needs git 2.38 or later" in out, out
    assert gh.calls == []


def test_the_report_is_utf8_on_a_cp1252_stdout(
    mod: ModuleType, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a redirected stdout is cp1252. Output of gh or git that cp1252 cannot
    encode (a check mark, U+FFFD from an unreadable byte) must not stop the report."""
    members = {101: world.members[101], 102: world.members[102]}
    head = world.batch(list(members.values()))
    fake = FakeGitHub(mod, head, members)
    note = "✓ note �"

    def gh(args: Sequence[str]) -> Any:
        answer = fake(args)
        if tuple(args)[2] == str(BATCH):
            return mod.Run(answer.args, answer.returncode, answer.stdout, note)
        return answer

    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", newline=""))
    argv = ["--repo", str(world.repo), "--batch", str(BATCH)]
    for n, sha in members.items():
        argv += ["--member", f"{n}={sha}"]
    code = mod.main(argv, gh=gh)
    out = raw.getvalue().decode("utf-8")
    assert code == 0, out
    assert f"[stderr] {note}" in out
    assert f"gh pr merge {BATCH} --merge --match-head-commit {head}" in out


# ------------------------------------------------------------------ usage


SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.mark.parametrize(
    "argv",
    [
        ["--batch", "200", "--member", f"101={SHA_A[:12]}"],
        ["--batch", "200", "--member", f"101={SHA_A}0"],
        ["--batch", "200", "--member", f"101={'g' * 40}"],
        ["--batch", "200", "--member", f"#101={SHA_A}"],
        ["--batch", "200", "--member", f"101={SHA_A}", "--member", f"101={SHA_B}"],
        ["--batch", "200", "--member", f"101={SHA_A}", "--member", f"102={SHA_A}"],
        ["--batch", "200"],
        ["--member", f"101={SHA_A}"],
        ["--batch", "200", "--member", f"200={SHA_A}"],
        ["--batch", "x", "--member", f"101={SHA_A}"],
        ["--help"],
    ],
    ids=[
        "abbreviated-sha",
        "long-sha",
        "not-hex",
        "malformed-number",
        "duplicate-pr",
        "duplicate-sha",
        "no-members",
        "no-batch",
        "batch-as-member",
        "batch-not-a-number",
        "help",
    ],
)
def test_usage_errors_are_exit_2_and_check_nothing(
    mod: ModuleType, tmp_path: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub(mod, SHA_A, {})
    assert mod.main(["--repo", str(tmp_path), *argv], gh=gh) == 2
    out = capsys.readouterr().out
    assert gh.calls == [] and "gh pr merge" not in out and "Verdict" not in out
