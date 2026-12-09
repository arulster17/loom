"""The freeze after collection (`loom_platform.testing_gcfreeze`, issues #74 and #86).

Each test runs pytest in a subprocess on a tiny test tree that loads the plugin (and the
gc watch, which records the heap before and after the freeze) from that tree's own
pytest.ini, the way the repo's pytest.ini loads them, so xdist workers load them too.

What is asserted exactly: CPython's collections examine generations 0-2 only, and
`gc.get_objects()` returns exactly those generations; so an object that `gc.is_tracked()`
but that `gc.get_objects()` does not return is in the permanent generation, and no
collection examines it. The tree's test checks that for objects that exist when
collection finishes (the session, the config, the test's item, module and function).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from loom_platform import testing_gcfreeze as gf
from loom_platform import testing_gcwatch as gw

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "loom_platform.testing_gcfreeze"

CONFTEST = """
import gc
import json
import os
from pathlib import Path

# The freeze count before collection finishes (CPython starts with some objects frozen).
BASE = gc.get_freeze_count()


def out(name, doc):
    Path(os.environ["TREE_OUT"], f"{name}-{os.getpid()}.json").write_text(json.dumps(doc))


def pytest_sessionfinish(session):
    plugin = session.config.pluginmanager.get_plugin("loom_platform.testing_gcfreeze")
    out("session", {
        "base": BASE,
        "freeze_count": gc.get_freeze_count(),
        "state": plugin.state(session.config) if plugin is not None else None,
        "worker": os.environ.get("PYTEST_XDIST_WORKER"),
    })
"""

TREE = """
import gc
import sys

import conftest


def examined(obj, objs):
    # in a generation that collections examine (gc.get_objects() is exactly those)
    return any(o is obj for o in objs)


def test_first(request):
    objs = gc.get_objects()
    named = {
        "session": request.session,
        "config": request.config,
        "item": request.node,
        "module": sys.modules[__name__],
        "function": test_first,
    }
    conftest.out(f"test-{request.node.name}", {
        "freeze_count": gc.get_freeze_count(),
        "unfrozen": len(objs),
        "tracked": {k: gc.is_tracked(v) for k, v in named.items()},
        "examined": {k: examined(v, objs) for k, v in named.items()},
    })
    del objs


def test_second():
    assert len([object() for _ in range(1000)]) == 1000
"""


def run_tree(
    tmp_path: Path,
    *args: str,
    env: dict[str, str] | None = None,
    plugins: str = PLUGIN,
    extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]], dict[str, Any]]:
    """The finished run, what the tree wrote (one doc per file), and the gc watch JSON."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "pytest.ini").write_text(
        "[pytest]\naddopts = -p loom_platform.testing_gcwatch"
        f" -p {plugins} -p no:cacheprovider -p no:randomly\n"
    )
    (tree / "conftest.py").write_text(CONFTEST)
    for name, text in {"test_freeze_tree.py": TREE, **(extra or {})}.items():
        (tree / name).write_text(text)
    out = tmp_path / "out"
    out.mkdir()
    # Nothing from this run's own environment: CI sets LOOM_TEST_GC_* for the suite, and
    # xdist names its worker in the environment.
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_TEST_", "PYTEST_"))}
    clean.update(
        {gw.REPORT_ENV: "1", gw.JSON_ENV: str(out / "gc.json"), "TREE_OUT": str(out)},
        **(env or {}),
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args],
        cwd=tree,
        env=clean,
        capture_output=True,
        text=True,
        timeout=100,
    )
    docs = [
        {"file": p.name, **json.loads(p.read_text())}
        for p in sorted(out.glob("*.json"))
        if p.name != "gc.json"
    ]
    watch = json.loads((out / "gc.json").read_text()) if (out / "gc.json").exists() else {}
    return proc, docs, watch


def sessions(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in docs if d["file"].startswith("session-")]


def first_tests(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in docs if d["file"].startswith("test-test_first")]


def assert_frozen_heap(test: dict[str, Any], base: int) -> None:
    assert test["freeze_count"] > base, test
    assert all(test["tracked"].values()), test
    # In the permanent generation: no collection examines them.
    assert not any(test["examined"].values()), test


def checkpoints(watch: dict[str, Any], proc: str) -> dict[str, dict[str, Any]]:
    return {c["why"]: c for c in watch["processes"][proc]["checkpoints"]}


def test_the_heap_is_frozen_once_collection_has_finished(tmp_path: Path) -> None:
    proc, docs, watch = run_tree(tmp_path, "-p", "no:xdist")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (session,) = sessions(docs)
    (test,) = first_tests(docs)
    state = session["state"]
    assert state["enabled"] and state["froze"] and state["frozen_before"] == session["base"]
    assert state["collected"] >= 0 and state["seconds"] >= 0
    assert_frozen_heap(test, session["base"])
    # The gc watch saw the heap before the freeze and after it: tracked objects move to
    # the permanent generation; what is tracked right after is what the hooks after
    # gc.freeze() allocated (2 on the PC), against tens of thousands frozen.
    cps = checkpoints(watch, "main")
    before, after = cps["after collection"], cps["after freeze"]
    assert before["frozen"] == session["base"] and sum(before["tracked"]) > 10_000, before
    # Without another freeze the count only falls (a frozen object freed by its reference
    # count leaves the permanent generation: 1 between the two readings on the PC).
    assert state["frozen"] >= after["frozen"] > sum(before["tracked"]) // 2, (before, after)
    assert sum(after["tracked"]) < 100, after
    assert [c["why"] for c in watch["processes"]["main"]["checkpoints"]].count("after freeze") == 1
    record = watch["processes"]["main"]
    assert record["freeze"]["froze"] is True and record["frozen_now"] > session["base"]
    assert "freeze after collection: " in proc.stdout and "objects frozen" in proc.stdout


def test_each_xdist_worker_freezes_its_own_heap(tmp_path: Path) -> None:
    proc, docs, watch = run_tree(tmp_path, "-n", "2")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    by_worker = {d["worker"]: d for d in sessions(docs)}
    assert set(by_worker) == {None, "gw0", "gw1"}, by_worker
    # The controller collects nothing (xdist's DSession skips collection) and freezes nothing.
    controller = by_worker[None]
    assert "froze" not in controller["state"] and controller["freeze_count"] == controller["base"]
    for wid in ("gw0", "gw1"):
        w = by_worker[wid]
        assert w["state"]["froze"] is True and w["state"]["frozen"] > w["base"], w
        after = checkpoints(watch, wid)["after freeze"]
        assert w["state"]["frozen"] >= after["frozen"] > w["base"], (w, after)
        assert sum(after["tracked"]) < 100, after
    (test,) = first_tests(docs)
    assert_frozen_heap(test, controller["base"])


def test_pytest_repeat_copies_freeze_once(tmp_path: Path) -> None:
    proc, docs, watch = run_tree(tmp_path, "-p", "no:xdist", "--count", "2")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "4 passed" in proc.stdout, proc.stdout
    whys = [c["why"] for c in watch["processes"]["main"]["checkpoints"]]
    assert whys.count("after freeze") == 1, whys
    (session,) = sessions(docs)
    tests = first_tests(docs)
    assert len(tests) == 2, docs
    for test in tests:
        assert_frozen_heap(test, session["base"])


@pytest.mark.parametrize(
    ("how", "args", "env", "plugins"),
    [
        ("switch off", (), {gf.FREEZE_ENV: "0"}, PLUGIN),
        ("plugin blocked", ("-p", f"no:{PLUGIN}"), {}, PLUGIN),
        ("plugin not loaded", (), {}, "no:xdist"),
    ],
)
def test_without_the_freeze_nothing_is_frozen(
    tmp_path: Path, how: str, args: tuple[str, ...], env: dict[str, str], plugins: str
) -> None:
    proc, docs, watch = run_tree(tmp_path, "-p", "no:xdist", *args, env=env, plugins=plugins)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (session,) = sessions(docs)
    (test,) = first_tests(docs)
    assert session["freeze_count"] == session["base"] == test["freeze_count"], (how, session)
    assert all(test["examined"].values()), (how, test)
    whys = [c["why"] for c in watch["processes"]["main"]["checkpoints"]]
    assert "after freeze" not in whys, (how, whys)
    if how == "switch off":
        assert session["state"] == {"enabled": False, "frozen_before": session["base"]}
        assert "freeze after collection: off" in proc.stdout
    else:
        assert session["state"] is None, (how, session)


def test_collect_only_freezes_nothing(tmp_path: Path) -> None:
    proc, docs, _ = run_tree(tmp_path, "-p", "no:xdist", "--collect-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (session,) = sessions(docs)
    assert session["freeze_count"] == session["base"] and "froze" not in session["state"]


def test_a_bad_switch_value_is_a_usage_error(tmp_path: Path) -> None:
    proc, _, _ = run_tree(tmp_path, "-p", "no:xdist", env={gf.FREEZE_ENV: "off"})
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, proc.stdout + proc.stderr
    assert f"{gf.FREEZE_ENV} must be 0 or 1, not 'off'" in proc.stderr


NESTED = """
import gc
from pathlib import Path

import pytest

import conftest
from loom_platform import testing_gcfreeze


class Recorder:
    state = None

    def pytest_sessionfinish(self, session):
        self.state = dict(testing_gcfreeze.state(session.config))


def test_nested(request, tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\\n")
    (tmp_path / "test_inner.py").write_text("def test_inner():\\n    pass\\n")
    outer = testing_gcfreeze._frozen_by
    rec = Recorder()
    args = ["-q", "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:randomly"]
    args += ["-p", "loom_platform.testing_gcfreeze", "--rootdir", str(tmp_path), str(tmp_path)]
    assert pytest.main(args, plugins=[rec]) == 0
    conftest.out("nested", {"outer_is_this_run": outer is request.config, "inner": rec.state,
                            "after": testing_gcfreeze._frozen_by is request.config})
"""


def test_a_nested_in_process_run_leaves_the_outer_freeze_alone(tmp_path: Path) -> None:
    proc, docs, _ = run_tree(tmp_path, "-p", "no:xdist", extra={"test_nested.py": NESTED})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (nested,) = [d for d in docs if d["file"].startswith("nested-")]
    assert nested["outer_is_this_run"] is True and nested["after"] is True, nested
    inner = nested["inner"]
    assert inner["skipped"] == "an outer pytest run in this process froze the heap already"
    assert "froze" not in inner, inner


def test_the_repo_loads_the_plugin_in_every_pytest_run() -> None:
    ini = (ROOT / "pytest.ini").read_text()
    assert f"\n    -p {PLUGIN}\n" in ini
