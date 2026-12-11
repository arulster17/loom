"""CI cancels a pull request's superseded run (`.github/workflows/ci.yml`, top-level
`concurrency`, since PR #136). A newer run of the same pull request cancels the older one;
runs of different pull requests never share a group; a push to `main` is never cancelled
and never cancels anything (its group is its own commit SHA, and `cancel-in-progress` is
false for it).

The group and `cancel-in-progress` are GitHub expressions. This test evaluates them with a
small evaluator for the part of GitHub's expression language they may use (literals,
context paths, `==`, `!=`, `!`, `&&`, `||`, parentheses and `format()`), against the
contexts each trigger gives, so it checks what the expressions do and not only how they
are spelt. Anything outside that subset fails the test."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
CI = ROOT / ".github" / "workflows" / "ci.yml"

SHA_A = "a" * 40
SHA_B = "b" * 40


def workflow() -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load(CI.read_text(encoding="utf-8"))
    return doc


# --- a small evaluator for GitHub expressions -------------------------------------------

TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>\d+)|(?P<op>==|!=|&&|\|\||[!(),])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_\-]*(?:\.[A-Za-z_][A-Za-z0-9_\-]*)*))"
)


def tokenize(expr: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        m = TOKEN.match(expr, pos)
        if not m or m.end() == pos:
            raise ValueError(f"cannot read {expr[pos:]!r}")
        kind = m.lastgroup
        assert kind is not None
        out.append((kind, m.group(kind)))
        pos = m.end()
    return out


def truthy(v: Any) -> bool:
    return v not in (None, False, 0, "")


def as_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def equal(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()  # GitHub compares strings ignoring case
    return bool(a == b)


class Expr:
    def __init__(self, expr: str, ctx: dict[str, Any]) -> None:
        self.toks = tokenize(expr)
        self.i = 0
        self.ctx = ctx

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        tok = self.peek()
        if tok is None or (value is not None and tok[1] != value):
            raise ValueError(f"expected {value!r}, got {tok!r}")
        self.i += 1
        return tok

    def value(self) -> Any:
        v = self.or_()
        if self.peek() is not None:
            raise ValueError(f"left over: {self.toks[self.i :]}")
        return v

    def or_(self) -> Any:
        v = self.and_()
        while self.peek() == ("op", "||"):
            self.take()
            right = self.and_()
            v = v if truthy(v) else right
        return v

    def and_(self) -> Any:
        v = self.eq()
        while self.peek() == ("op", "&&"):
            self.take()
            right = self.eq()
            v = right if truthy(v) else v
        return v

    def eq(self) -> Any:
        v = self.unary()
        tok = self.peek()
        if tok in (("op", "=="), ("op", "!=")):
            self.take()
            right = self.unary()
            same = equal(v, right)
            return same if tok == ("op", "==") else not same
        return v

    def unary(self) -> Any:
        if self.peek() == ("op", "!"):
            self.take()
            return not truthy(self.unary())
        return self.primary()

    def primary(self) -> Any:
        kind, text = self.take()
        if kind == "str":
            return text[1:-1].replace("''", "'")
        if kind == "num":
            return int(text)
        if (kind, text) == ("op", "("):
            v = self.or_()
            self.take(")")
            return v
        if kind != "name":
            raise ValueError(f"unexpected {text!r}")
        if text in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[text]
        if self.peek() == ("op", "("):
            if text != "format":
                raise ValueError(f"function {text!r} is not in this evaluator")
            self.take("(")
            args = [self.or_()]
            while self.peek() == ("op", ","):
                self.take()
                args.append(self.or_())
            self.take(")")
            fmt, rest = as_text(args[0]), [as_text(a) for a in args[1:]]
            return re.sub(r"\{(\d+)\}", lambda m: rest[int(m.group(1))], fmt)
        node: Any = self.ctx
        for part in text.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return node


def evaluate(template: Any, ctx: dict[str, Any]) -> Any:
    """A workflow value: a whole `${{ }}` keeps its type; otherwise text with each
    `${{ }}` replaced by its value as text."""
    text = str(template)
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", text.strip(), re.S)
    if whole and "${{" not in whole.group(1):
        return Expr(whole.group(1), ctx).value()
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: as_text(Expr(m.group(1), ctx).value()), text)


def pr(number: int, sha: str, head_ref: str = "feature") -> dict[str, Any]:
    return {
        "github": {
            "event_name": "pull_request",
            "sha": sha,  # GitHub's merge commit; differs per push
            "ref": f"refs/pull/{number}/merge",
            "head_ref": head_ref,
            "workflow": "ci",
            "event": {"pull_request": {"number": number, "head": {"sha": sha}}},
        }
    }


def push(sha: str) -> dict[str, Any]:
    return {
        "github": {
            "event_name": "push",
            "sha": sha,
            "ref": "refs/heads/main",
            "head_ref": "",
            "workflow": "ci",
            "event": {"head_commit": {"id": sha}},
        }
    }


def group(ctx: dict[str, Any]) -> str:
    return str(evaluate(workflow()["concurrency"]["group"], ctx))


def cancels(ctx: dict[str, Any]) -> bool:
    v = evaluate(workflow()["concurrency"]["cancel-in-progress"], ctx)
    assert isinstance(v, bool), v  # a string here would be read as a literal by GitHub
    return v


# --- the evaluator itself ------------------------------------------------------------


@pytest.mark.parametrize(
    ("expr", "want"),
    [
        ("'a' == 'A'", True),
        ("'a' != 'b'", True),
        ("!('a' == 'a')", False),
        ("github.event_name == 'push' && 'x' || 'y'", "y"),
        ("github.event_name == 'pull_request' && 'x' || 'y'", "x"),
        ("format('n-{0}-{1}', 7, 'z')", "n-7-z"),
        ("github.event.pull_request.number", None),
        ("format('n-{0}', github.event.pull_request.number)", "n-"),
        ("'it''s'", "it's"),
    ],
)
def test_the_evaluator_reads_the_subset(expr: str, want: Any) -> None:
    assert Expr(expr, {"github": {"event_name": "pull_request", "event": {}}}).value() == want


def test_the_evaluator_refuses_what_it_does_not_know() -> None:
    with pytest.raises(ValueError):
        Expr("contains(github.ref, 'x')", {}).value()
    with pytest.raises(ValueError):
        Expr("'a' ~ 'b'", {}).value()


# --- the workflow's concurrency ------------------------------------------------------


def test_the_triggers_are_the_ones_this_test_covers() -> None:
    """Only a push to `main` and pull requests start ci.yml; a new trigger needs a case
    here (PyYAML reads the key `on` as True)."""
    doc = workflow()
    on: dict[str, Any] = doc["on"] if "on" in doc else doc[True]
    assert set(on) == {"push", "pull_request"}
    assert on["push"] == {"branches": ["main"]}


def test_concurrency_is_set_once_for_the_whole_workflow() -> None:
    doc = workflow()
    conc = doc["concurrency"]
    assert set(conc) == {"group", "cancel-in-progress"}  # no `queue:` (and no `queue: max`)
    for name, job in doc["jobs"].items():
        assert "concurrency" not in job, name


def other_workflows_groups() -> list[tuple[str, str]]:
    """(where, group) for every top-level and job-level `concurrency` of every workflow
    file but ci.yml, in both forms: a plain string, or a mapping with `group`."""
    found: list[tuple[str, str]] = []
    files = sorted({*CI.parent.glob("*.yml"), *CI.parent.glob("*.yaml")} - {CI})
    assert files, "no other workflow files read"
    for path in files:
        doc: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        parts: list[tuple[str, Any]] = [(path.name, doc)]
        jobs = doc.get("jobs") or {}
        parts += [(f"{path.name}: job {name}", job) for name, job in jobs.items()]
        for where, part in parts:
            conc = part.get("concurrency") if isinstance(part, dict) else None
            if conc is None:
                continue
            value = conc.get("group") if isinstance(conc, dict) else conc
            assert value is not None, f"{where}: a concurrency without a group"
            found.append((where, str(value)))
    return found


def may_share_ci_groups(value: str) -> bool:
    """Whether a group, as written, can evaluate to a name in ci's `ci-` space. Names are
    compared ignoring case. A group with an expression is safe only behind a literal
    prefix that already differs from `ci-`: an expression could produce anything."""
    literal = value.split("${{", 1)[0].lower()
    if "${{" not in value:
        return literal.startswith("ci-")
    return not literal or literal.startswith("ci-") or "ci-".startswith(literal)


@pytest.mark.parametrize(
    ("value", "shares"),
    [
        ("images", False),
        ("pages", False),
        ("pages-${{ github.ref }}", False),
        ("ci-pr-1", True),
        ("CI-pr-1", True),
        ("Ci-push-abc", True),
        ("ci-${{ github.ref }}", True),
        ("${{ github.workflow }}-x", True),
        ("c${{ github.ref }}", True),
        ("CI${{ github.ref }}", True),
        ("cip", False),
        ("ci", False),
    ],
)
def test_the_collision_rule_reads_groups_as_github_compares_them(value: str, shares: bool) -> None:
    assert may_share_ci_groups(value) is shares


def test_the_group_has_this_workflows_own_prefix() -> None:
    """Groups are repository-wide and compared ignoring case: ci's carries the literal
    prefix `ci-`, and no other workflow's group, top-level or per job, can evaluate to a
    name with that prefix."""
    for ctx in (pr(1, SHA_A), push(SHA_A)):
        assert group(ctx).startswith("ci-"), group(ctx)
    # A literal prefix: it does not depend on the workflow's `name:` line.
    assert str(workflow()["concurrency"]["group"]).startswith("ci-")
    others = other_workflows_groups()
    clashes = [(where, value) for where, value in others if may_share_ci_groups(value)]
    assert not clashes, clashes


def test_a_newer_run_of_the_same_pr_shares_its_group_and_cancels() -> None:
    old, new = pr(41, SHA_A), pr(41, SHA_B)
    assert group(old) == group(new)
    assert cancels(new) is True
    assert group(pr(41, SHA_A)) == "ci-pr-41"


def test_runs_of_different_prs_never_share_a_group() -> None:
    # Even from branches of the same name (a fork's `main`, one branch against two bases).
    groups = {group(pr(n, SHA_A, head_ref="main")) for n in (1, 2, 10, 11, 12, 120, 121)}
    assert len(groups) == 7, groups
    assert group(pr(1, SHA_A)) != group(pr(12, SHA_A))
    assert group(pr(12, SHA_A)) != group(pr(1, SHA_A, head_ref="other"))


def test_a_push_to_main_is_never_cancelled_and_cancels_nothing() -> None:
    a, b = push(SHA_A), push(SHA_B)
    assert cancels(a) is False and cancels(b) is False
    # Each push has its own group, so it neither waits for nor replaces another run.
    assert group(a) != group(b)
    assert group(a) == f"ci-push-{SHA_A}"
    assert SHA_A in group(a)
    # And no pull request's group can equal a push's.
    for n in (1, 41, 999):
        assert group(pr(n, SHA_A)) != group(a)


def test_a_pr_group_never_falls_through_to_the_push_form() -> None:
    """With `&&`/`||`, an empty first value would fall through; the PR's group must not
    depend on its head SHA, or a new push would not cancel the old run."""
    assert group(pr(7, SHA_A)) == group(pr(7, SHA_B)) == "ci-pr-7"
    assert not group(pr(7, SHA_A)).endswith(SHA_A)
