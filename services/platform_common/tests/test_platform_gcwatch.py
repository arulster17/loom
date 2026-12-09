"""The gc watch plugin (`loom_platform.testing_gcwatch`, issues #74 and #86).

Each test runs pytest in a subprocess on a tiny test tree whose one test forces a
generation-2 collection (`gc.collect()`), with the plugin loaded from that tree's
pytest.ini the way the repo's pytest.ini loads it (so xdist workers load it too).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from loom_platform import testing_gcwatch as gw

ROOT = Path(__file__).resolve().parents[3]
FORCED = "test_gcwatch_tree.py::test_forced"
TREE = """
import gc


def test_forced():
    gc.collect()


def test_plain():
    assert len([object() for _ in range(1000)]) == 1000


def test_other():
    assert {i: str(i) for i in range(100)}
"""


def run_tree(tmp_path: Path, *args: str, env: dict[str, str]) -> tuple[str, dict[str, Any]]:
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p loom_platform.testing_gcwatch -p no:cacheprovider\n"
    )
    (tmp_path / "test_gcwatch_tree.py").write_text(TREE)
    out = tmp_path / "out" / "gc.json"
    # Nothing from this run's own environment: CI sets the report and JSON variables for
    # the suite, and xdist names its worker in the environment.
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_TEST_GC_", "PYTEST_"))}
    clean.update(env, **{gw.JSON_ENV: str(out)})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args],
        cwd=tmp_path,
        env=clean,
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout, json.loads(out.read_text())


def forced_records(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The gen-2 collections recorded in `test_forced`'s call: its `gc.collect()` (an
    automatic one there too is possible, though unlikely)."""
    recs = [
        r
        for d in doc["processes"].values()
        for r in d["full_collections"]
        if r["test"] == FORCED and r["phase"] == "call"
    ]
    assert recs, doc
    return recs


def test_xdist_workers_report_the_forced_collection_with_the_heavy_parts(
    tmp_path: Path,
) -> None:
    stdout, doc = run_tree(tmp_path, "-n", "2", env={gw.REPORT_ENV: "1"})
    procs = doc["processes"]
    assert doc["version"] == 2
    assert set(procs) == {"controller", "gw0", "gw1"}, procs.keys()
    assert procs["controller"]["runs_tests"] is False
    assert sum(procs[w]["tests"] for w in ("gw0", "gw1")) == 3
    rec = forced_records(doc)[-1]
    assert rec["gen"] == 2 and rec["main_thread"] is True
    assert rec["wall_s"] > 0 and rec["cpu_s"] >= 0
    assert rec["collected"] >= 0 and rec["uncollectable"] >= 0
    assert rec["blocks_before"] > 0 and rec["blocks_after"] > 0
    assert {"t_s", "at", "thread", "tests_done"} <= rec.keys()
    # The session-end checkpoint at the latest gives every gen-2 collection its count.
    assert rec["tracked_next_boundary"] > 0 and rec["boundary_tests_later"] >= 0
    if sys.platform == "linux":
        assert set(rec["probe"]) == set(gw.PROBE_FIELDS), rec
        assert rec["probe"]["user_s"] is not None and rec["probe"]["invol_cs"] is not None
    for wid in ("gw0", "gw1"):
        d = procs[wid]
        assert d["heavy"] is True and d["callback_errors"] == 0 and d["errors"] == []
        assert len(d["by_generation"]) == 3
        assert d["checkpoints"][0]["why"] == "after collection"
        assert d["checkpoints"][-1]["why"] == "session end"
        cp = d["checkpoints"][-1]
        assert len(cp["tracked"]) == 3 and len(cp["gc_count"]) == 3 and cp["blocks"] > 0
        first, last = d["censuses"][0], d["censuses"][-1]
        assert first["why"] == "after collection" and last["why"] == "session end"
        assert last["total"] > 0
        assert 0 < len(last["types"]) <= gw.CENSUS_TOP
        assert last["contents"], last
        assert last["finalizable"]["objects"] > 0, last
        assert any(w["type"] == "_pytest.config.Config" for w in last["watch"]), last
        assert all("tracked_next_boundary" in r for r in d["full_collections"]), d
        assert all(g["test"].startswith("test_gcwatch_tree.py::") for g in d["growth_top"])
    assert "gc watch (issues #74, #86)" in stdout
    assert "largest allocated-block growth per test" in stdout
    assert "every gen-2 collection" in stdout and "with __del__:" in stdout


def test_without_xdist_and_without_the_report_only_the_cheap_parts_run(
    tmp_path: Path,
) -> None:
    stdout, doc = run_tree(tmp_path, "-p", "no:xdist", env={gw.PRINT_ENV: "0"})
    (d,) = doc["processes"].values()
    assert d["proc"] == "main" and d["runs_tests"] is True and d["tests"] == 3
    assert d["heavy"] is False
    assert d["checkpoints"] == [] and d["censuses"] == []
    rec = forced_records(doc)[-1]
    assert rec["wall_s"] > 0
    assert len(d["growth_top"]) == 3
    # A threshold of 0 prints every recorded collection, without the full report.
    assert f"main gen 2 {rec['wall_s']:.3f} s" in stdout
    assert f"test {FORCED} [call]" in stdout
    assert "largest allocated-block growth" not in stdout


def test_nothing_is_printed_without_a_slow_collection_or_the_report() -> None:
    proc = {
        "proc": "main",
        "full_collections": [{"wall_s": 0.01}],
        "slow_young_collections": [],
    }
    assert gw.render({"main": proc}, heavy=False, print_s=0.2, json_path=None) == []


def test_the_full_report_stays_short_with_many_workers() -> None:
    rec = {
        "t_s": 1.0,
        "at": 0.0,
        "gen": 2,
        "wall_s": 1.3,
        "cpu_s": 1.3,
        "collected": 1,
        "uncollectable": 0,
        "main_thread": True,
        "thread": "MainThread",
        "test": "a.py::t",
        "phase": "call",
        "blocks_before": 10,
        "blocks_after": 9,
        "tracked_next_boundary": 3_000_000,
        "boundary_tests_later": 0,
        "probe": {**dict.fromkeys(gw.PROBE_FIELDS, 0.0), "steal_s": None},
    }
    line = gw._gc_line("", rec)
    assert "tracked 3.0M 0 tests later" in line and "steal ? s" in line, line
    cp = {"t_s": 1.0, "tests_done": 1, "tracked": [1, 2, 3], "blocks": 5, "cost_s": 0.01}
    proc = {
        "pid": 1,
        "python": "3.12",
        "tests": 9,
        "elapsed_s": 1.0,
        "by_generation": [{"count": 1, "wall_s": 0.1}] * 3,
        "full_collections": [rec] * 30,
        "slow_young_collections": [{**rec, "gen": 0}] * 5,
        "checkpoints": [cp] * 40,
        "censuses": [
            {
                "why": why,
                "t_s": 1.0,
                "tests_done": 1,
                "total": total,
                "types": [{"type": f"m.T{i}", "count": total - i} for i in range(100)],
                "watch": [{"type": "asyncio.tasks.Task", "count": 3}] * 8,
                "finalizable": {"objects": 9, "types": [{"type": "m.T", "count": 9}] * 10},
                "contents": [{"type": "builtins.dict", "sampled": 9, "top": []}] * 4,
            }
            for why, total in (("after collection", 1000), ("session end", 5000))
        ],
        "growth_top": [{"blocks": 5, "test": "a.py::t"}] * 30,
        "runs_tests": True,
    }
    controller = {**proc, "runs_tests": False, "full_collections": [], "checkpoints": []}
    controller.update(slow_young_collections=[], censuses=[], growth_top=[])
    full = len(gw._proc_block("gw0", proc))
    assert full > 2 * gw.PROC_LINES_MIN
    # The workers share REPORT_LINES; beyond that each still gets PROC_LINES_MIN lines.
    for n in (1, 4, 16, 64):
        procs = {"controller": controller, **{f"gw{i}": proc for i in range(n)}}
        lines = gw.render(procs, heavy=True, print_s=0.2, json_path="x.json")
        assert len(lines) <= max(gw.REPORT_LINES, gw.PROC_LINES_MIN * n + 2), (n, len(lines))
        assert lines[-1] == "  JSON: x.json"
        assert lines[0].startswith("  controller (pid 1")
    # With CI's 4 workers, nothing is cut.
    lines = gw.render({f"gw{i}": proc for i in range(4)}, heavy=True, print_s=0.2, json_path=None)
    assert len(lines) == 4 * full and not any("lines more in the JSON" in x for x in lines)


class Task:
    """Named like asyncio's, so the census counts it as a watched type."""

    def __del__(self) -> None:
        pass


def test_the_census_counts_watched_types_and_finalizers() -> None:
    objs: list[object] = [Task() for _ in range(3)] + [{"k": 1}, {"k": 2}, [1, 2]]
    c = gw.census(objs)
    assert c["total"] == 6
    assert {"type": f"{__name__}.Task", "count": 3} in c["watch"]
    assert c["finalizable"]["objects"] == 3
    assert {"type": "builtins.dict", "count": 2} in c["types"]
    dicts = next(h for h in c["contents"] if h["type"] == "builtins.dict")
    assert dicts["top"] == [{"holds": "{k}", "count": 2}]


def test_a_failing_checkpoint_is_recorded_and_never_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(objs: list[object]) -> dict[str, object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(gw, "census", broken)
    watch = gw.Watch(None, "main", heavy=True)  # type: ignore[arg-type]
    watch.checkpoint("after collection")
    assert watch.errors == ["checkpoint after collection: RuntimeError: boom"]
    assert watch.phase == "collection" and watch.checkpoints == []


def test_the_repo_loads_the_plugin_in_every_pytest_run() -> None:
    ini = (ROOT / "pytest.ini").read_text()
    assert "\n    -p loom_platform.testing_gcwatch\n" in ini
