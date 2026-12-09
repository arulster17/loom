"""bench/tests/conftest.py's `_drop_store_engines` (issues #74 and #86).

Pytest in a subprocess on a tiny tree, in a fixed order: the tree's conftest takes the
fixture itself from bench/tests/conftest.py (loaded by path), and a test after one that
made a results-store engine finds `loom_bench.store.db`'s engine and sessionmaker caches
empty. The control run, the same tree without the fixture, finds that test's engine
still cached, which shows both that the store keeps it and that this test sees it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

CONFTEST = Path(__file__).resolve().parent / "conftest.py"

TREE_CONFTEST = """
import importlib.util

spec = importlib.util.spec_from_file_location("bench_suite_conftest", {path!r})
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
{export}
"""

TESTS = '''
from loom_bench.store import db


def sizes():
    """Entries in (db._engine, db._sessionmaker)."""
    return db._engine.cache_info().currsize, db._sessionmaker.cache_info().currsize


def test_makes_an_engine(tmp_path):
    with db.session_scope(f"sqlite:///{tmp_path / 'results.db'}"):
        pass
    assert sizes() == (1, 1)


def test_after_it():
    assert sizes() == (0, 0)
'''


def run_tree(tmp_path: Path, export: str) -> dict[str, str]:
    """Outcome per test id (PASSED, FAILED or ERROR)."""
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p no:cacheprovider -p no:randomly -p no:xdist\n"
    )
    (tmp_path / "conftest.py").write_text(TREE_CONFTEST.format(path=str(CONFTEST), export=export))
    (tmp_path / "test_store.py").write_text(TESTS)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "LOOM_"))}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-rA", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=100,
    )
    outcomes = {
        m[2]: m[1]
        for m in re.finditer(r"^(PASSED|FAILED|ERROR) (\S+?\.py::\w+)", proc.stdout, re.M)
    }
    assert len(outcomes) == 2, proc.stdout + proc.stderr
    return outcomes


def test_the_fixture_drops_each_tests_engines(tmp_path: Path) -> None:
    outcomes = run_tree(tmp_path, "_drop_store_engines = suite._drop_store_engines")
    assert set(outcomes.values()) == {"PASSED"}


def test_without_the_fixture_the_store_keeps_them(tmp_path: Path) -> None:
    outcomes = run_tree(tmp_path, "")
    assert outcomes == {
        "test_store.py::test_makes_an_engine": "PASSED",
        "test_store.py::test_after_it": "FAILED",
    }
