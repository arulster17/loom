"""`m4_probe_read` (piped into the poolmgr container by `loom-m4-acceptance probe`): it
reads only the probe's own copies in the pod-log archive and prints numbers and facts:
the pod fix's `compiles_after` counts after ready and per step, how much the records
cover, the vLLM plugin's lines, the warm-up's results and the sampler's host facts. On a
temporary archive with the real `loom_poolmgr.podlogs`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from loom_devstack import m4_probe_read as reader
from loom_devstack.m4_session import with_data
from loom_poolmgr import podlogs

POD = "abc123xyz"
STAMP = "20261211T010203Z"
READY = 1_765_000_000.0


def name(kind: str, label: str = "probe", stamp: str = STAMP) -> str:
    return f"{stamp}-{POD}-m4-{label}-{kind}"


ENGINE = "\n".join(
    [
        "(APIServer pid=1) INFO 12-11 01:00:00 starting",
        "(APIServer pid=1) loom-sampler-warmup plugin loaded pid=1 vllm=0.30.0"
        " cuda_initialized_before=False cuda_initialized_after=False sha256 jit_warmup.py=aa"
        " topk_topp_sampler.py=bb",
        "(EngineCore pid=88) loom-sampler-warmup plugin loaded pid=88 vllm=0.30.0"
        " cuda_initialized_before=False cuda_initialized_after=False sha256 jit_warmup.py=aa"
        " topk_topp_sampler.py=bb",
        "(EngineCore pid=88) loom-sampler-warmup registered pid=88 kernels=4 keys=120"
        " per_kernel=_topk_topp:20,_topp_split_stats:30,_topp_split_step:60,_topp_split_mask:10"
        " num_sm=142 max_num_seqs=256 vllm=0.30.0 cuda_initialized=True",
        "(EngineCore pid=88) loom-sampler-warmup done pid=88 keys=120 seconds=131.50",
    ]
)


def podstats_lines() -> list[str]:
    start = {
        "kind": "start",
        "t": READY - 300,
        "version": 2,
        "gpu_facts": None,
        "gpu_facts_err": None,
        "cpu": {"model": "AMD EPYC 9354", "models": 1, "cpus": 16, "mhz_mean": 3249.9},
        "pod_env": {"RUNPOD_DC_ID": "US-TX-4", "RUNPOD_GPU_COUNT": "1"},
        "cpu_count": 16,
    }
    facts = [{"index": 0, "uuid": "GPU-1", "power.limit": 350.0, "clocks.max.sm": 2520}]

    def s(t: float, gen: int, util: int, running: int = 1, **extra: Any) -> dict[str, Any]:
        return {
            "kind": "s",
            "t": t,
            "vllm": {"num_requests_running": running, "generation_tokens_total": gen},
            "vllm_t": t,
            "gpu": [{"i": 0, "util": util}],
            **extra,
        }

    rows = [
        start,
        s(READY - 10, 100, 50, gpu_facts=facts),
        s(READY + 10, 200, 60),
        s(READY + 11, 200, 0),  # flat, GPU 0%: one stall second after ready
        s(READY + 12, 300, 40, procs=[[901, "ptxas", "R", 3, 1, 1000, 0]]),
        {"kind": "pause", "paused": True, "t": READY + 20},
        {"kind": "pause", "paused": False, "t": READY + 30},
        s(READY + 31, 400, 0),  # after a pause line: nothing to compare with
        s(READY + 40, 500, 50, new_files={"n": 2, "newest": [[READY + 39, 10, "/tmp/x.cubin"]]}),
    ]
    return [json.dumps(r) for r in rows]


def guard_lines() -> list[str]:
    rows = [
        {"kind": "start", "t": READY - 1, "version": 1},
        {"kind": "sign", "sign": "file", "t": READY + 50, "path": "/tmp/y.cubin"},
        {"kind": "summary", "t": READY + 60},
    ]
    return [json.dumps(r) for r in rows]


def warmup_lines() -> list[str]:
    rows = [
        {"kind": "start", "phase": "warm", "t": READY - 200},
        {"kind": "item", "phase": "warm", "t": READY - 190, "status": 200},
        {"kind": "item", "phase": "warm", "t": READY - 189, "status": 400},
        {"kind": "result", "phase": "warm", "t": READY - 100, "ok": True, "exit": 0,
         "reason": None, "seconds": 41.5, "items": 30},
        {"kind": "result", "phase": "probe", "t": READY - 5, "ok": True, "exit": 0,
         "reason": None, "seconds": 52.0, "rounds": 21, "items": 40, "sizes": 17},
    ]  # fmt: skip
    return [json.dumps(r) for r in rows]


def archive(tmp_path: Path) -> Path:
    d = tmp_path / "pod-logs"
    d.mkdir()
    (d / name("engine.log")).write_text(ENGINE + "\n")
    (d / name("podstats.jsonl")).write_text("\n".join(podstats_lines()) + "\nmark line\n")
    (d / name("compile-guard.jsonl")).write_text("\n".join(guard_lines()) + "\n")
    (d / name("warmup.jsonl")).write_text("\n".join(warmup_lines()) + "\n")
    (d / name("proxy.log")).write_text("proxy text\n")
    return d


def test_only_the_probes_own_copies_are_read() -> None:
    assert reader.kind_of(name("engine.log")) == "engine"
    assert reader.kind_of(name("compile-guard.jsonl")) == "compile_guard"
    assert reader.kind_of(name("proxy.log")) is None  # not read
    assert reader.kind_of(f"{STAMP}-{POD}-m4-c9-engine.log") is None  # a session's copy
    assert reader.kind_of(f"../{name('engine.log')}") is None
    assert reader.kind_of(f"{STAMP}-{POD}/x-m4-probe-engine.log") is None
    # The copy after (b) is the probe's too, with its own label.
    assert reader.parse_name(name("engine.log", "probe-after-b")) == ("probe-after-b", "engine")
    assert reader.parse_name(name("warmup.jsonl")) == ("probe", "warmup")
    assert reader.kind_of(name("engine.log", "probe-other")) is None


def test_the_plugin_lines_are_read_behind_vllms_prefix() -> None:
    got = reader.plugin_facts(ENGINE)
    assert got["loaded_lines"] == 2 and got["registered_keys"] == 120
    assert got["registered"]["88"] == {
        "kernels": 4,
        "keys": 120,
        "per_kernel": {
            "_topk_topp": 20,
            "_topp_split_stats": 30,
            "_topp_split_step": 60,
            "_topp_split_mask": 10,
        },
        "num_sm": 142,
        "max_num_seqs": 256,
        "vllm": "0.30.0",
        "cuda_initialized": "True",
    }
    assert got["done"] == {"88": {"keys": 120, "seconds": 131.5}}
    assert got["done_seconds_max"] == 131.5
    assert reader.plugin_facts("nothing")["registered_keys"] == 0


def test_the_warmup_results_and_host_facts() -> None:
    w = reader.warmup_summary(warmup_lines())
    assert w["warm"]["result"] == {"exit": 0, "seconds": 41.5, "items": 30}
    assert w["warm"]["items_not_200"] == 1 and w["warm"]["records"]["item"] == 2
    assert w["probe"]["result"] == {"exit": 0, "seconds": 52.0, "rounds": 21, "items": 40,
                                    "sizes": 17}  # fmt: skip
    h = reader.host_facts(podstats_lines())
    assert h["sampler_version"] == 2 and h["gpu_facts_late"] is True
    assert h["gpu_facts"][0]["uuid"] == "GPU-1" and h["gpu_facts"][0]["power.limit"] == 350.0
    assert h["cpu"]["model"] == "AMD EPYC 9354" and h["pod_env"]["RUNPOD_DC_ID"] == "US-TX-4"


def test_the_counts_after_ready_come_from_the_pod_fixs_reader(tmp_path: Path) -> None:
    d = archive(tmp_path)
    data = {
        "files": [p.name for p in sorted(d.iterdir())],
        "ready_at": READY,
        "theta_s": None,
        "windows": [["sweep", READY + 5, READY + 15], ["sampler_ab", READY + 35, READY + 55]],
        "until": READY + 100,
    }
    got = reader.read(data, d, podlogs)
    assert sorted(f["kind"] for f in got["files"]) == [
        "compile_guard",
        "engine",
        "podstats",
        "warmup",
    ]
    after = got["cause_a"]["after_ready"]
    assert after == {
        "new_files": 1,
        "files_not_listed": 1,
        "compiler_seconds": 1,
        "compiler_pids": 1,
        "flat_seconds": 1,
        "monitor_lines": 0,
        "monitor_untimed": 0,
        "guard_signs": 1,
        "signs": 5,
    }
    assert got["cause_a"]["by_step"]["sweep"]["flat_seconds"] == 1
    assert got["cause_a"]["by_step"]["sweep"]["guard_signs"] == 0
    assert got["cause_a"]["by_step"]["sampler_ab"]["guard_signs"] == 1
    assert got["cause_a"]["by_step"]["sampler_ab"]["new_files"] == 1
    assert got["records"]["podstats"]["pause_lines"] == 2
    assert got["records"]["guard"]["kinds"] == {"start": 1, "sign": 1, "summary": 1}
    assert got["plugin"]["registered_keys"] == 120
    assert got["clock_shift_measured"] is False and got["clock_shift_s"] == 0.0
    text = json.dumps(got)
    assert "/tmp/x.cubin" not in text and "proxy text" not in text  # numbers, no paths


def test_a_measured_clock_shift_moves_the_window(tmp_path: Path) -> None:
    d = archive(tmp_path)
    data = {
        "files": [name("podstats.jsonl")],
        "ready_at": READY,
        "theta_s": 12.5,  # the pod's clock is 12.5 s ahead: ready at READY + 12.5 on it
        "windows": [],
        "until": READY + 100,
    }
    got = reader.read(data, d, podlogs)
    assert got["clock_shift_measured"] is True
    assert got["cause_a"]["after_ready"]["flat_seconds"] == 0  # READY + 11 is before it
    assert got["cause_a"]["after_ready"]["compiler_seconds"] == 0  # READY + 12 too


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW is POSIX (the container's)")
def test_a_link_is_not_read(tmp_path: Path) -> None:
    d = archive(tmp_path)
    target = d / name("engine.log")
    link = d / f"{STAMP}-other-m4-probe-engine.log"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("no symlinks here")
    got = reader.read(
        {"files": [link.name], "ready_at": READY, "windows": [], "until": None}, d, podlogs
    )
    assert got["files"] == [] and got["problems"] and got["plugin"]["registered_keys"] == 0


def test_the_piped_program_compiles() -> None:
    src = (Path(reader.__file__)).read_text()
    compile(with_data(src, {"files": []}), "m4_probe_read", "exec")


def test_each_kind_comes_from_the_latest_copy_that_has_it(tmp_path: Path) -> None:
    """Two copies: the one after (b) with every kind, the last one without its engine log
    (a fetch problem): the engine log is the first copy's, the rest the last copy's, and
    `sources` says so."""
    d = archive(tmp_path)  # the files of copy `probe` (STAMP)
    early = "20261211T000000Z"
    late_engine = ENGINE.replace("keys=120", "keys=999")
    (d / name("engine.log", "probe-after-b", early)).write_text(late_engine + "\n")
    (d / name("podstats.jsonl", "probe-after-b", early)).write_text(podstats_lines()[0] + "\n")
    after_b = [
        name("engine.log", "probe-after-b", early),
        name("podstats.jsonl", "probe-after-b", early),
    ]
    last = [name(k) for k in ("podstats.jsonl", "compile-guard.jsonl", "warmup.jsonl")]
    data = {
        "copies": [{"label": "probe-after-b", "files": after_b}, {"label": "probe", "files": last}],
        "ready_at": READY,
        "windows": [],
        "until": READY + 100,
    }
    got = reader.read(data, d, podlogs)
    assert got["copies"] == ["probe-after-b", "probe"]
    assert got["sources"] == {
        "engine": "probe-after-b",
        "podstats": "probe",
        "compile_guard": "probe",
        "warmup": "probe",
    }
    assert got["plugin"]["registered_keys"] == 999  # the copy after (b)'s engine log
    assert got["records"]["podstats"]["s_lines"] == 6  # the last copy's sampler lines only
    assert {(f["copy"], f["kind"]) for f in got["files"]} == {
        ("probe-after-b", "engine"),
        ("probe-after-b", "podstats"),
        ("probe", "podstats"),
        ("probe", "compile_guard"),
        ("probe", "warmup"),
    }
    # Only the copy after (b): every kind it has from it, the others from none.
    got = reader.read({**data, "copies": data["copies"][:1]}, d, podlogs)
    assert got["sources"] == {
        "engine": "probe-after-b",
        "podstats": "probe-after-b",
        "compile_guard": None,
        "warmup": None,
    }


def test_a_file_listed_under_another_copys_label_is_not_read(tmp_path: Path) -> None:
    d = archive(tmp_path)
    got = reader.read(
        {"copies": [{"label": "probe-after-b", "files": [name("engine.log")]}],
         "ready_at": READY, "windows": [], "until": None},
        d,
        podlogs,
    )  # fmt: skip
    assert got["files"] == [] and got["sources"]["engine"] is None
    assert got["problems"] == [
        f"{name('engine.log')}: listed in the copy 'probe-after-b', named 'probe'"
    ]
