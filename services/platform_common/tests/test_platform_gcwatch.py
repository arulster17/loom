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


# ---------------------------------------------------------------- heap gate

# A tree's own heap is about 40k tracked objects (39.4k on the PC without xdist); the
# limit is 5 times that, and the kept test adds 300k objects: object counts, not times,
# so neither side depends on the machine's speed.
LIMIT = 200_000
KEEP = 300_000
GATE_TREE = f"""
import gc

KEPT = []


def test_keep():
    KEPT.extend([] for _ in range({KEEP}))
    gc.collect()


def test_plain():
    assert len([object() for _ in range(1000)]) == 1000
"""
FAILING = """

def test_fails():
    assert False, "the tree's own failure"
"""
CRASH = """
import os


def test_crash():
    os._exit(3)
"""


def run_gate_tree(
    tmp_path: Path, tests: str, *args: str, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    """A tree loaded the way the repo loads both plugins (gc watch and freeze)."""
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p loom_platform.testing_gcwatch"
        " -p loom_platform.testing_gcfreeze -p no:cacheprovider -p no:randomly\n"
    )
    (tmp_path / "test_gate_tree.py").write_text(tests)
    out = tmp_path / "out" / "gc.json"
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_TEST_", "PYTEST_"))}
    clean.update(env, **{gw.JSON_ENV: str(out)})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", *args],
        cwd=tmp_path,
        env=clean,
        capture_output=True,
        text=True,
        timeout=100,
    )
    return proc, json.loads(out.read_text()) if out.exists() else None


GATED = {gw.REPORT_ENV: "1", gw.HEAP_LIMIT_ENV: str(LIMIT)}


@pytest.mark.parametrize("xdist", [("-p", "no:xdist"), ("-n", "2")], ids=["one", "xdist"])
def test_a_heap_over_the_limit_fails_the_run_with_the_block(
    tmp_path: Path, xdist: tuple[str, str]
) -> None:
    proc, doc = run_gate_tree(tmp_path, GATE_TREE, *xdist, env=GATED)
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, proc.stdout + proc.stderr
    assert "2 passed" in proc.stdout, proc.stdout
    assert doc is not None
    gate = doc["heap_gate"]
    assert gate["passed"] is False and gate["limit"] == LIMIT
    over = {p: e for p, e in gate["processes"].items() if e["status"] == "over"}
    # Exactly the process that ran test_keep, and the reading is the kept heap.
    (proc_id,) = over
    e = over[proc_id]
    assert KEEP < e["objects"] < KEEP + LIMIT, e
    assert e["at"]["test"].endswith("::test_keep") and e["at"]["phase"] == "call", e
    assert e["growth_top"][0]["test"].endswith("::test_keep"), e
    assert any(g.startswith("builtins.list +") for g in e["grew"]), e
    assert set(gate["processes"]) == ({"main"} if xdist[1] == "no:xdist" else {"gw0", "gw1"})
    for p, other in gate["processes"].items():
        if p != proc_id:
            assert other["status"] == "ok" and other["objects"] < LIMIT, other
    assert "heap gate FAILED (issues #74, #86)" in proc.stdout
    assert f"{proc_id}: {e['objects']} objects (" in proc.stdout and "OVER the limit" in proc.stdout
    assert "an exit status of 0 becomes 1" in proc.stdout


def test_a_heap_within_the_limit_passes_and_says_so(tmp_path: Path) -> None:
    tests = GATE_TREE.replace(f"range({KEEP})", "range(1000)")
    proc, doc = run_gate_tree(tmp_path, tests, "-n", "2", env=GATED)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert doc is not None and doc["heap_gate"]["passed"] is True
    for e in doc["heap_gate"]["processes"].values():
        # Each worker has at least its freeze's reading.
        assert e["status"] == "ok" and e["samples"] >= 1 and e["frozen"] > 10_000, e
    assert "heap gate passed (issues #74, #86)" in proc.stdout


def test_without_the_limit_nothing_is_gated(tmp_path: Path) -> None:
    proc, doc = run_gate_tree(tmp_path, GATE_TREE, "-p", "no:xdist", env={gw.REPORT_ENV: "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert doc is not None and "heap_gate" not in doc
    assert "heap gate" not in proc.stdout


@pytest.mark.parametrize(
    ("env", "message"),
    [
        (
            {gw.HEAP_LIMIT_ENV: str(LIMIT)},
            f"{gw.HEAP_LIMIT_ENV} is set but {gw.REPORT_ENV}=1 is not",
        ),
        (
            {gw.HEAP_LIMIT_ENV: str(LIMIT), gw.REPORT_ENV: "0"},
            f"{gw.HEAP_LIMIT_ENV} is set but {gw.REPORT_ENV}=1 is not",
        ),
        (
            {gw.HEAP_LIMIT_ENV: "1.2M", gw.REPORT_ENV: "1"},
            f"{gw.HEAP_LIMIT_ENV} must be a positive integer, not '1.2M'",
        ),
        (
            {gw.HEAP_LIMIT_ENV: "0", gw.REPORT_ENV: "1"},
            f"{gw.HEAP_LIMIT_ENV} must be a positive integer, not '0'",
        ),
    ],
)
def test_a_gate_that_cannot_measure_is_a_usage_error(
    tmp_path: Path, env: dict[str, str], message: str
) -> None:
    proc, doc = run_gate_tree(tmp_path, GATE_TREE, "-n", "2", env=env)
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, proc.stdout + proc.stderr
    assert message in proc.stderr, proc.stderr
    assert "passed" not in proc.stdout and doc is None


def test_a_run_that_fails_by_itself_keeps_its_failure(tmp_path: Path) -> None:
    proc, doc = run_gate_tree(tmp_path, GATE_TREE + FAILING, "-p", "no:xdist", env=GATED)
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, proc.stdout + proc.stderr
    assert "FAILED test_gate_tree.py::test_fails" in proc.stdout
    assert "1 failed, 2 passed" in proc.stdout
    assert doc is not None and doc["heap_gate"]["passed"] is False
    assert "heap gate FAILED" in proc.stdout


def test_a_run_with_no_tests_keeps_its_own_status(tmp_path: Path) -> None:
    # Kept at import: the heap is over the limit already when collection finishes.
    tests = GATE_TREE + f"\nBIG = [[] for _ in range({KEEP})]\n"
    proc, doc = run_gate_tree(tmp_path, tests, "-p", "no:xdist", "-k", "nothing", env=GATED)
    assert proc.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, proc.stdout + proc.stderr
    assert doc is not None and doc["heap_gate"]["passed"] is False, doc
    assert doc["heap_gate"]["processes"]["main"]["at"]["phase"] == "collection"
    assert "heap gate FAILED" in proc.stdout


def test_a_lost_worker_is_not_measured(tmp_path: Path) -> None:
    tests = GATE_TREE.replace(f"range({KEEP})", "range(1000)") + CRASH
    proc, doc = run_gate_tree(tmp_path, tests, "-n", "2", env=GATED)
    # The crash fails the run by itself (xdist reports the crashed test); the gate lists
    # the worker as not measured and keeps that status.
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, proc.stdout + proc.stderr
    assert doc is not None
    gate = doc["heap_gate"]
    lost = [p for p, e in gate["processes"].items() if e["status"] == "not measured"]
    assert len(lost) == 1, gate
    assert gate["passed"] is False
    assert f"  {lost[0]}: not measured: no record from this worker" in proc.stdout


def _rec(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"runs_tests": True, "full_collections": [], "censuses": []}
    return {**base, **kw}


def _gen2(tracked: int, frozen: int, later: int, phase: str = "call") -> dict[str, Any]:
    return {
        "t_s": 1.0,
        "test": "t.py::t",
        "phase": phase,
        "tests_done": 1,
        "wall_s": 0.1,
        "tracked_next_boundary": tracked,
        "frozen_next_boundary": frozen,
        "boundary_tests_later": later,
    }


def test_the_gate_reads_only_heaps_right_after_a_full_collection() -> None:
    d = _rec(
        full_collections=[
            _gen2(100, 50, 0),
            _gen2(120, 50, 1),
            _gen2(900, 50, 2),  # read two tests later: other tests' garbage in it
            _gen2(800, 50, 0, phase="gcwatch"),  # triggered by a checkpoint
            {"phase": "call", "boundary_tests_later": 0},  # never read
        ]
    )
    controller = {"runs_tests": False}
    g = gw.heap_gate({"controller": controller, "gw0": d}, 170)
    assert g["passed"] is True and set(g["processes"]) == {"gw0"}
    assert g["processes"]["gw0"]["objects"] == 170 and g["processes"]["gw0"]["samples"] == 2
    assert gw.heap_gate({"gw0": d}, 169)["passed"] is False


def test_no_reading_or_no_record_is_not_a_pass() -> None:
    g = gw.heap_gate(
        {"gw0": _rec(), "gw1": {"proc": "gw1", "missing": True, "error": "crashed"}}, 10**9
    )
    assert g["passed"] is False
    assert {e["status"] for e in g["processes"].values()} == {"not measured"}
    assert gw.heap_gate({"controller": {"runs_tests": False}}, 10**9)["passed"] is False
