"""The serving pod's compile guard (`loom_poolmgr/scripts/pod_compile_guard.py`; part 3 of
the pod fix for the C10 FAIL of 2026-12-10 on release a0f7154, Cause A: vLLM 0.30.0
stopped every stream for 2.5 to 6.8 s to JIT-compile Triton sampling kernels under
traffic). Measurement only: no gate reads it.

- Its parsers: vLLM's JIT-monitor lines as the 2026-12-10 engine log has them (prefixed by
  the engine process, so never anchored at the start of the line), Triton's autotuning
  print, a new file's class and kernel name.
- The engine log is read from where it was, whole lines only, and again from the start
  when it shrank; a log it cannot read is counted and named, never silently empty.
- serve_engine gets exactly this file's source (`GUARD_B64`).
- On Linux, as a process (`python -I -c <source>`, as serve_engine runs it) against a
  stand-in engine (a session with a `ptxas` in it): a `sign` line for a new file under a
  watched directory, for the compiler, for a monitor line; `usage_stats.json` is `known`,
  never a sign; one `unreadable` line when the engine log cannot be read; a `stop` line
  when the engine is gone. It never asks the engine anything (no port, no nvidia-smi). As
  root with the real uids: the podroot test.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from loom_poolmgr import bootstrap, scripts
from loom_poolmgr.scripts import pod_compile_guard as cg

LINUX = sys.platform.startswith("linux")
BASH = shutil.which("bash")
WAIT_S = 60.0  # a bound for a broken guard; each wait ends on what it waits for

# Lines of the 2026-12-10 engine log (release a0f7154, pod clock): two JIT-monitor
# warnings, and lines that are not a sign.
MONITOR_F1 = (
    "(EngineCore pid=5449) WARNING 12-10 20:25:37 [jit_monitor.py:141] Triton kernel JIT "
    "compilation during inference: _topk_topp_kernel. This causes a latency spike; consider "
    "extending warmup to cover this shape/config."
)
MONITOR_C5B = (
    "(EngineCore pid=5449) WARNING 12-10 20:22:13 [jit_monitor.py:141] Triton kernel JIT "
    "compilation during inference: _topk_log_softmax_kernel. This causes a latency spike; "
    "consider extending warmup to cover this shape/config."
)
NOT_SIGNS = (
    "(EngineCore pid=5449) INFO 12-10 20:20:49 [kernel_warmup.py:185] JIT kernel warmup "
    "finished in 0.00s.",
    "(EngineCore pid=5449) INFO 12-10 20:21:03 [jit_monitor.py:85] Kernel JIT monitor "
    "activated; monitored JIT compilations during inference will use mode=warn.",
)


# ---------------------------------------------------------------------------- parsers


def test_monitor_lines_are_signs_wherever_they_start() -> None:
    got = cg.monitor_sign(MONITOR_F1)
    assert got is not None
    assert got["sign"] == "monitor" and got["kernel"] == "_topk_topp_kernel"
    assert got["backend"] == "Triton" and got["event"] == "kernel JIT compilation"
    assert got["text"] == MONITOR_F1 and "detail" not in got
    assert cg.monitor_sign(MONITOR_C5B)["kernel"] == "_topk_log_softmax_kernel"  # type: ignore[index]
    # With --jit-monitor-verbose the line carries the kernel's constants and key.
    verbose = MONITOR_F1.replace(
        "_topk_topp_kernel.", "_topk_topp_kernel (constexprs={BLOCK=1024}; key='abc')."
    )
    got = cg.monitor_sign(verbose)
    assert got is not None and got["kernel"] == "_topk_topp_kernel"
    assert got["detail"] == "constexprs={BLOCK=1024}; key='abc'"
    auto = cg.monitor_sign("Triton autotuning for function _fwd_kernel,")
    assert auto == {"sign": "autotune", "text": "Triton autotuning for function _fwd_kernel,"}
    for line in NOT_SIGNS:
        assert cg.monitor_sign(line) is None, line
    assert len(cg.monitor_sign("x during inference: " + "y" * 9000)["text"]) == cg.TEXT_MAX  # type: ignore[index]


def test_a_new_files_class_and_kernel() -> None:
    triton = (
        "/var/lib/loom/engine-home/.cache/vllm/torch_compile_cache/x/inductor_cache/triton/0/AB"
    )
    assert cg.classify(f"{triton}/_topk_topp_kernel.cubin") == ("binary", "_topk_topp_kernel")
    assert cg.classify(f"{triton}/__grp___topp_sb_mask_kernel.json") == (
        "other",
        "_topp_sb_mask_kernel",
    )
    assert cg.classify("/tmp/tmpdzvdcv0w.ptx.o") == ("binary", None)
    assert cg.classify("/var/lib/loom/engine-home/.config/vllm/usage_stats.json") == (
        "other",
        None,
    )
    assert "usage_stats.json" in cg.KNOWN_FILES


def test_the_log_is_read_from_where_it_was_whole_lines_only(tmp_path: Path) -> None:
    log = tmp_path / "engine.log"
    log.write_bytes(b"before the guard\n")
    tail = cg.LogTail(str(log), log.stat().st_size)
    assert tail.lines() == []
    with log.open("ab") as f:
        f.write(b"one\ntwo, unfinis")
    assert tail.lines() == ["one"]
    with log.open("ab") as f:
        f.write(b"hed\n")
    assert tail.lines() == ["two, unfinished"]
    log.write_bytes(b"new\n")  # shrank (a new file): read from its start
    assert tail.lines() == ["new"]
    assert tail.error is None and tail.failed == 0
    # A log it cannot read: no lines, and the error kept and counted (never silent).
    absent = cg.LogTail(str(tmp_path / "absent.log"), 0)
    assert absent.lines() == [] and absent.lines() == []
    assert absent.failed == 2 and absent.error is not None
    assert absent.error.startswith("FileNotFoundError: ")
    (tmp_path / "absent.log").write_bytes(b"now\n")
    assert absent.lines() == ["now"] and absent.error is None and absent.failed == 2


def test_the_walk_finds_files_after_the_mark(tmp_path: Path) -> None:
    old = tmp_path / "a" / "old.bin"
    old.parent.mkdir()
    old.write_bytes(b"x")
    os.utime(old, (1000.0, 1000.0))
    new = tmp_path / "a" / "b" / "new.cubin"
    new.parent.mkdir()
    new.write_bytes(b"xy")
    found, entries, truncated = cg.walk([str(tmp_path), str(tmp_path / "absent")], 2000.0)
    assert [(size, Path(p).name) for _, size, p in found] == [(2, "new.cubin")]
    assert entries == 4 and not truncated


def test_serve_engine_gets_this_files_source() -> None:
    source = Path(cg.__file__).read_text().replace("\r\n", "\n")
    assert base64.b64decode(scripts.guard_b64()).decode() == source
    assert "\n" not in scripts.guard_b64()
    from poolmgr_fakes import deployment, serving_config

    dep = deployment(serving_config(["qwen3-8b"]), "qwen3-8b")
    rendered = bootstrap.engine_script(dep, stall_s=600, ready_timeout_s=1800, start_timeout_s=1080)
    assert scripts.script_var(rendered, "GUARD_B64") == scripts.guard_b64()


def test_the_numbers_copied_from_the_sampler_stay_the_samplers() -> None:
    from loom_poolmgr.scripts import pod_sampler as ps

    assert cg.WALK_EVERY_S == ps.WATCH_EVERY_S
    assert cg.WALK_MAX_ENTRIES == ps.WATCH_MAX_ENTRIES
    assert cg.LOOK_EVERY_S == ps.EVERY_S
    from loom_poolmgr import podlogs

    assert podlogs.COMPILER_COMMS == cg.COMPILERS
    assert podlogs.KNOWN_FILES == cg.KNOWN_FILES


# ---------------------------------------------------------------------------- as a process

# The engine: a session (its leader is this script) with a compiler in it.
FAKE_ENGINE = """#!/bin/bash
"$(dirname "$0")/ptxas" &
wait
"""
FAKE_PTXAS = """#!/bin/bash
while :; do sleep 0.2; done
"""


def _lines(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    return [json.loads(x) for x in text.splitlines() if x.endswith("}")]


def _wait_for(what: str, check: Any, deadline: float, path: Path) -> Any:
    while True:
        got = check()
        if got:
            return got
        assert time.monotonic() < deadline, f"not seen in {WAIT_S} s: {what}: {_lines(path)}"
        time.sleep(0.1)


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, sessions, signals")
def test_the_guard_names_each_sign_and_stops_with_the_engine(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("engine", FAKE_ENGINE), ("ptxas", FAKE_PTXAS)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    home = tmp_path / "engine-home"
    home.mkdir()
    log = tmp_path / "engine.log"
    log.write_text(MONITOR_C5B + "\n")  # before the guard: never a sign
    out = tmp_path / "out"
    out.mkdir()
    engine = subprocess.Popen([str(bin_dir / "engine")], start_new_session=True)
    argv = [sys.executable, "-I", "-c", scripts.guard_source()]
    argv += ["--log", str(log), "--engine-pid", str(engine.pid)]
    argv += ["--out", str(out), "--watch", f"{home},{tmp_path / 'absent'}"]
    guard = subprocess.Popen(argv, stderr=subprocess.PIPE, text=True)
    path = out / cg.FILE_NAME
    deadline = time.monotonic() + WAIT_S

    def signs(kind: str) -> list[dict[str, Any]]:
        return [x for x in _lines(path) if x.get("kind") == "sign" and x.get("sign") == kind]

    try:
        _wait_for("the start line", lambda: _lines(path), deadline, path)
        # The compiler in the engine's session.
        [ptxas] = _wait_for("the compiler", lambda: signs("compiler"), deadline, path)
        assert ptxas["comm"] == "ptxas" and isinstance(ptxas["pid"], int)
        # A monitor line appended to the engine log.
        with log.open("a") as f:
            f.write(MONITOR_F1 + "\n" + NOT_SIGNS[0] + "\n")
        [mon] = _wait_for("the monitor line", lambda: signs("monitor"), deadline, path)
        assert mon["kernel"] == "_topk_topp_kernel"
        # A new file in a watched directory, and vLLM's usage stats (known, not a sign).
        # Each written whole outside the watched directories, then moved in: a walk never
        # sees a half-written file (that would be a second sign, with another mtime).
        cache = home / ".cache" / "triton" / "AB"
        cache.mkdir(parents=True)
        for name, data, dest in (
            ("k", b"x" * 10, cache / "_topk_topp_kernel.cubin"),
            ("u", b"{}", home / "usage_stats.json"),
        ):
            (tmp_path / name).write_bytes(data)
            os.replace(tmp_path / name, dest)
        [f] = _wait_for("the new file", lambda: signs("file"), deadline, path)
        assert f["path"].endswith("_topk_topp_kernel.cubin")
        assert f["class"] == "binary" and f["kernel"] == "_topk_topp_kernel" and f["size"] == 10
        _wait_for(
            "the known file",
            lambda: [x for x in _lines(path) if x.get("kind") == "known"],
            deadline,
            path,
        )
        assert guard.poll() is None
    finally:
        os.killpg(engine.pid, signal.SIGKILL)
        engine.wait(10)
    assert guard.wait(WAIT_S) == 0  # it noticed the engine is gone
    lines = _lines(path)
    start, stop = lines[0], lines[-1]
    assert start["kind"] == "start" and start["version"] == cg.VERSION
    assert start["log_offset"] == len(MONITOR_C5B) + 1 and start["uid"] == os.getuid()
    assert start["watch"] == [str(home), str(tmp_path / "absent")]
    assert "port" not in start
    assert not [x for x in lines if x.get("kind") == "unreadable"]
    assert stop["log_reads_failed"] == 0
    assert stop["kind"] == "stop" and stop["why"] == "the engine is gone"
    signed = [x for x in lines if x.get("kind") == "sign"]
    assert stop["signs"] == len(signed)
    # Never a sign: the monitor line from before the guard, usage_stats.json, the line
    # that only says the monitor is on.
    assert not [x for x in signed if "_topk_log_softmax_kernel" in json.dumps(x)]
    assert not [x for x in signed if "usage_stats.json" in json.dumps(x)]
    assert len([x for x in signed if x["sign"] == "monitor"]) == 1
    assert len([x for x in signed if x["sign"] == "file"]) == 1  # named once, not per walk
    assert len([x for x in signed if x["sign"] == "compiler"]) == 1  # once per process


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, sessions, signals")
def test_an_unreadable_engine_log_is_named_once_and_counted(tmp_path: Path) -> None:
    """On a pod the engine log was root's 0600 (run_detached's umask 077) while the guard
    runs as the engine uid: its monitor signs were blind and nothing said so."""
    engine = subprocess.Popen([BASH, "-c", "sleep 600"], start_new_session=True)
    out = tmp_path / "out"
    out.mkdir()
    log = tmp_path / "absent" / "engine.log"  # never there: every read fails
    argv = [sys.executable, "-I", "-c", scripts.guard_source()]
    argv += ["--log", str(log), "--engine-pid", str(engine.pid), "--out", str(out)]
    guard = subprocess.Popen(argv, stderr=subprocess.PIPE, text=True)
    path = out / cg.FILE_NAME
    deadline = time.monotonic() + WAIT_S
    try:
        [bad] = _wait_for(
            "the unreadable line",
            lambda: [x for x in _lines(path) if x.get("kind") == "unreadable"],
            deadline,
            path,
        )
        assert bad["log"] == str(log) and bad["error"].startswith("FileNotFoundError: ")
        assert guard.poll() is None
    finally:
        os.killpg(engine.pid, signal.SIGKILL)
        engine.wait(10)
    assert guard.wait(WAIT_S) == 0
    _, err = guard.communicate()
    lines = _lines(path)
    stop = lines[-1]
    assert stop["kind"] == "stop" and stop["log_reads_failed"] >= 1
    # Named once, however many looks failed.
    assert len([x for x in lines if x.get("kind") == "unreadable"]) == 1
    assert err.count("pod_compile_guard log: FileNotFoundError") == 1, err
