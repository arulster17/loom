"""`loom-deploy` stays runnable on Python 3.9 (M4-1 review round 3).

`loom_devstack.deploy` also runs on the box's system `python3` (AL2023: 3.9; M3 spec
§6.6, the m3-p step of B10-B19) and on an operator's laptop (`ses-smtp-password`, "any
Python 3.9 or later", §6.3). CI runs 3.12 only, so this checks the source instead:

- it parses with the 3.9 grammar (no `match`, no parenthesised context managers);
- no `typing` name newer than 3.9 is imported at run time (under `if TYPE_CHECKING:` is
  fine: the module has `from __future__ import annotations`);
- no call passes `strict=` (zip, 3.10) and nothing uses `datetime.UTC` (3.11).
"""

from __future__ import annotations

import ast
from pathlib import Path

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
