"""`loom-deploy` stays runnable on Python 3.9 (M4-1 review round 3).

`loom_devstack.deploy` also runs on the box's system `python3` (AL2023: 3.9; M3 spec
§6.6, the m3-p step of B10-B19) and on an operator's laptop (`ses-smtp-password`, "any
Python 3.9 or later", §6.3). CI runs 3.12 only, so this checks the source:

- it parses with `feature_version=(3, 9)` (this rejects `match`; it does not reject every
  newer form, see below);
- no `typing` name newer than 3.9 is imported at run time (under `if TYPE_CHECKING:` is
  fine: the module has `from __future__ import annotations`, so annotations are never
  evaluated);
- no call passes `strict=` (zip, 3.10) and nothing uses `datetime.UTC` (3.11);
- no `X | Y` union of types outside annotations (`isinstance(v, int | str)`, a type alias:
  3.10), where an operand looks like a type: a builtin type, `None`, a CamelCase name or
  attribute, or a subscript of one.

The checks above are heuristics (`feature_version` is not 3.9's parser, and a union of
two lowercase names would pass), so when a `python3.9` is on PATH (never downloaded: the
test is skipped without one) the module is also compiled by it and run with `--help` (its
top level executes).
"""

from __future__ import annotations

import ast
import builtins
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "services" / "devstack" / "src" / "loom_devstack" / "deploy.py"

# `typing` names added after 3.9.
NEWER_TYPING = frozenset(
    {
        # 3.10
        "TypeGuard",
        "ParamSpec",
        "ParamSpecArgs",
        "ParamSpecKwargs",
        "Concatenate",
        "TypeAlias",
        "is_typeddict",
        # 3.11
        "Self",
        "LiteralString",
        "Never",
        "TypeVarTuple",
        "Unpack",
        "Required",
        "NotRequired",
        "assert_never",
        "assert_type",
        "reveal_type",
        "dataclass_transform",
        "get_overloads",
        "clear_overloads",
        # 3.12
        "override",
        "TypeAliasType",
        "get_protocol_members",
        "is_protocol",
        # 3.13
        "TypeIs",
        "ReadOnly",
        "NoDefault",
    }
)


def _tree() -> ast.Module:
    return ast.parse(MODULE.read_text(encoding="utf-8"), filename=str(MODULE))


def _type_checking_only(tree: ast.Module) -> set[int]:
    """ids of the nodes inside an `if TYPE_CHECKING:` body (never run)."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            name = test.id if isinstance(test, ast.Name) else getattr(test, "attr", None)
            if name == "TYPE_CHECKING":
                for stmt in node.body:
                    out.update(id(n) for n in ast.walk(stmt))
    return out


def test_it_parses_with_the_3_9_grammar() -> None:
    ast.parse(MODULE.read_text(encoding="utf-8"), filename=str(MODULE), feature_version=(3, 9))


def test_no_typing_name_newer_than_3_9_is_imported_at_run_time() -> None:
    tree = _tree()
    skip = _type_checking_only(tree)
    bad: list[str] = []
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.ImportFrom) and node.module in ("typing", "typing_extensions"):
            bad += [f"{a.name} (line {node.lineno})" for a in node.names if a.name in NEWER_TYPING]
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "typing"
            and node.attr in NEWER_TYPING
        ):
            bad.append(f"typing.{node.attr} (line {node.lineno})")
    assert not bad, f"deploy.py uses typing names newer than 3.9 at run time: {bad}"


def test_no_3_10_or_later_call_forms() -> None:
    bad: list[str] = []
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call) and any(k.arg == "strict" for k in node.keywords):
            bad.append(f"strict= (line {node.lineno})")
        if isinstance(node, ast.Attribute) and node.attr == "UTC":
            bad.append(f".UTC (line {node.lineno})")
    assert not bad, f"deploy.py uses Python 3.10+ forms: {bad}"


BUILTIN_TYPES = frozenset(n for n in dir(builtins) if isinstance(getattr(builtins, n), type))


def _annotation_nodes(tree: ast.Module) -> set[int]:
    """ids of the nodes inside annotations (never evaluated: `from __future__ import
    annotations`)."""
    out: set[int] = set()
    roots: list[ast.AST | None] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            roots.append(node.returns)
            a = node.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                roots.append(arg.annotation if arg is not None else None)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
    for root in roots:
        if root is not None:
            out.update(id(n) for n in ast.walk(root))
    return out


def _looks_like_a_type(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    if isinstance(node, ast.Name):
        return node.id in BUILTIN_TYPES or (node.id[:1].isupper() and not node.id.isupper())
    if isinstance(node, ast.Attribute):
        return node.attr[:1].isupper() and not node.attr.isupper()
    if isinstance(node, ast.Subscript):
        return _looks_like_a_type(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _looks_like_a_type(node.left) or _looks_like_a_type(node.right)
    return False


def _run_time_unions(source: str) -> list[str]:
    tree = ast.parse(source)
    skip = _annotation_nodes(tree) | _type_checking_only(tree)
    lines = {
        node.lineno
        for node in ast.walk(tree)
        if id(node) not in skip
        and isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.BitOr)
        and (_looks_like_a_type(node.left) or _looks_like_a_type(node.right))
    }
    return [f"line {n}" for n in sorted(lines)]


def test_no_type_union_outside_annotations() -> None:
    bad = _run_time_unions(MODULE.read_text(encoding="utf-8"))
    assert not bad, f"deploy.py builds an `X | Y` type union at run time (3.10+): {bad}"


def test_the_union_check_finds_run_time_unions() -> None:
    """The check itself: run-time unions found, annotations and bitwise ors left alone."""
    src = (
        "from __future__ import annotations\n"
        "import stat\n"
        "def f(v: int | None) -> str | None:\n"
        "    x: list[str] | None = None\n"
        "    m = stat.S_IRUSR | stat.S_IWUSR | flags\n"
        "    return isinstance(v, int | str)\n"
        "Alias = dict[str, int] | None\n"
        "ok = isinstance(1, (int, str)) or Path | 0\n"
    )
    assert _run_time_unions(src) == ["line 6", "line 7", "line 8"]


PY39 = shutil.which("python3.9")


@pytest.mark.skipif(PY39 is None, reason="no python3.9 on PATH (never downloaded)")
def test_python_3_9_compiles_and_runs_it() -> None:
    assert PY39 is not None
    compiled = subprocess.run(
        [PY39, "-S", "-c", "import sys; compile(open(sys.argv[1]).read(), sys.argv[1], 'exec')",
         str(MODULE)],
        capture_output=True,
        text=True,
        timeout=60,
    )  # fmt: skip
    assert compiled.returncode == 0, compiled.stderr
    ran = subprocess.run(
        [PY39, "-S", str(MODULE), "--help"], capture_output=True, text=True, timeout=60
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "apply" in ran.stdout, ran.stdout
