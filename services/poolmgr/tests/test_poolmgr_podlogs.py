"""A serving pod's logs into the box's pod-log archive (`loom_poolmgr.podlogs`; M4
decision D2, 2026-12-09: the next 8B session records on the pod why the engine paused).

- The fetch's output (per file a header and one line of gzip'd base64) parses back into
  each kind's bytes, files concatenated in the order sent; a cut output says so; a
  payload that does not decode is a problem, never an exception.
- Each kind is written as `<UTC>Z-<pod id>[-<label>]<suffix>` (0600, the directory 0700),
  ended by the manager's mark: it says the file was fetched while the pod ran on, so it
  is never read as complete, and how many bytes of which files were kept.
- Retention per kind, as for the proxy logs: a kind's files never push out another's.
- On Linux, `fetch_script` runs under bash against files on disk: a file over its cap
  keeps its head and its tail around a `[loom: <n> bytes cut here]` line, a missing file
  is named. (The engine uid's reads, `setpriv`, run as root in the podroot test.)
"""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from loom_poolmgr import podlogs
from loom_poolmgr.podlogs import (
    ENGINE_SUFFIX,
    PODSTATS_SUFFIX,
    PROXY_SUFFIX,
    PodFile,
    archive_fetched,
    archive_name,
    fetch_script,
    parse_fetch,
    prune_archive,
)

NOW = dt.datetime(2026, 12, 9, 0, 55, 57, 590000, tzinfo=dt.UTC)
BASH = shutil.which("bash")


def block(kind: str, path: str, data: bytes, size: int | None = None) -> str:
    payload = base64.b64encode(gzip.compress(data)).decode()
    return f"loom-log {kind} {path} {len(data) if size is None else size}\n{payload}\n"


def test_parse_joins_a_kinds_files_in_order_and_names_the_missing() -> None:
    out = (
        block("engine", "/var/log/loom/engine.log", b"INFO started\n")
        + "loom-log-missing proxy /opt/loom/proxy-venv.log\n"
        + block("podstats", "/var/log/loom/podstats/podstats.jsonl.1", b'{"t":1}\n')
        + block("podstats", "/var/log/loom/podstats/podstats.jsonl", b'{"t":2}\n')
        + "loom-log-end\n"
    )
    kinds, ended = parse_fetch(out)
    assert ended
    assert kinds["engine"].data == b"INFO started\n"
    assert kinds["proxy"].files == [("/opt/loom/proxy-venv.log", None)]
    assert kinds["podstats"].data == b'{"t":1}\n{"t":2}\n'
    assert kinds["podstats"].size_on_pod == 16


def test_a_cut_output_and_a_bad_payload_are_problems_not_exceptions() -> None:
    out = "loom-log engine /var/log/loom/engine.log 99\nnot base64 at all!\n"
    kinds, ended = parse_fetch(out)
    assert not ended
    assert kinds["engine"].data == b""
    assert kinds["engine"].problems and "engine.log" in kinds["engine"].problems[0]


def test_each_kind_is_archived_with_the_managers_mark(tmp_path: Path) -> None:
    archive = tmp_path / "pod-logs"
    out = (
        block("engine", "/var/log/loom/engine.log", b"line 1\nline 2 cut mid-li")
        + "loom-log-missing proxy /opt/loom/proxy-venv.log\n"
        + block("podstats", "/var/log/loom/podstats/podstats.jsonl", b'{"t":2}\n', 900)
        + "loom-log-end\n"
    )
    written, problems = archive_fetched(
        archive, "1do565kq537qd6", out, why="before its termination by manager", now=NOW
    )
    assert problems == []
    names = sorted(p.name for p in written)
    assert names == [
        "20261209T005557Z-1do565kq537qd6-engine.log",
        "20261209T005557Z-1do565kq537qd6-podstats.jsonl",
    ]  # no proxy file: it was missing
    engine = (archive / names[0]).read_text().splitlines()
    assert engine[:2] == ["line 1", "line 2 cut mid-li"]  # the unfinished line kept whole
    mark = engine[2]
    assert mark.startswith("2026-12-09 00:55:57,590 INFO loom_poolmgr.podlogs pod 1do565kq537qd6")
    assert "fetched over SSH (before its termination by manager)" in mark
    assert "not known to be complete" in mark and "24 bytes kept" in mark
    stats = (archive / names[1]).read_text().splitlines()
    assert stats[0] == '{"t":2}' and "8 bytes kept of /var/log/loom/podstats" in stats[1]
    assert "900 bytes" in stats[1]
    if os.name == "posix":
        assert archive.stat().st_mode & 0o777 == 0o700
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in written)
    assert not list(archive.glob(".*.part"))


def test_a_label_names_the_drivers_copy(tmp_path: Path) -> None:
    out = block("engine", "/var/log/loom/engine.log", b"x\n") + "loom-log-end\n"
    [p], _ = archive_fetched(tmp_path, "pod1", out, why="the M4 driver's copy", label="m4-c9")
    assert p.name.endswith("Z-pod1-m4-c9-engine.log")
    assert archive_name(NOW, "pod1", "proxy") == "20261209T005557Z-pod1-proxy.log"


def test_a_cut_fetch_is_archived_and_said(tmp_path: Path) -> None:
    out = block("engine", "/var/log/loom/engine.log", b"x\n")  # no end line
    written, problems = archive_fetched(tmp_path, "pod1", out, why="test", now=NOW)
    assert len(written) == 1 and problems == ["the fetch's output ended early"]


def test_retention_is_per_kind(tmp_path: Path) -> None:
    for i in range(4):
        for suffix in (PROXY_SUFFIX, ENGINE_SUFFIX, PODSTATS_SUFFIX):
            (tmp_path / f"20261209T00000{i}Z-pod{i}{suffix}").write_bytes(b"x" * 10)
    deleted = prune_archive(tmp_path, max_files=2, max_bytes=10**6, suffix=ENGINE_SUFFIX)
    assert sorted(p.name for p in deleted) == [
        f"20261209T00000{i}Z-pod{i}{ENGINE_SUFFIX}" for i in (0, 1)
    ]
    assert len(list(tmp_path.glob(f"*{PROXY_SUFFIX}"))) == 4
    assert len(list(tmp_path.glob(f"*{PODSTATS_SUFFIX}"))) == 4


def test_the_fetch_reads_the_samplers_files_as_the_engine_uid() -> None:
    script = podlogs.FETCH_SCRIPT
    assert "one podstats 41943040 0 as_engine /var/log/loom/podstats/podstats.jsonl.1" in script
    assert "one engine 33554432 2097152 as_root /var/log/loom/engine.log" in script
    assert "--reuid=10003" in script and script.rstrip().endswith("echo loom-log-end")
    from loom_poolmgr import bootstrap

    assert podlogs.ENGINE_UID == bootstrap.ENGINE_UID


@pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="bash, gzip, base64")
def test_the_script_keeps_head_and_tail_of_a_file_over_its_cap(tmp_path: Path) -> None:
    big = tmp_path / "engine.log"
    big.write_bytes(b"H" * 100 + b"M" * 1000 + b"T" * 50)
    small = tmp_path / "proxy.log"
    small.write_bytes(b"whole\n")
    files = (
        PodFile("engine", str(big), 150, 100),
        PodFile("proxy", str(small), 1000, 10),
        PodFile("sampler", str(tmp_path / "absent.log"), 1000, 0),
    )
    assert BASH is not None
    proc = subprocess.run(
        [BASH, "-s"],
        input=fetch_script(files, kernel=False),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    kinds, ended = parse_fetch(proc.stdout)
    assert ended
    assert kinds["engine"].data == b"H" * 100 + b"\n[loom: 1000 bytes cut here]\n" + b"T" * 50
    assert kinds["engine"].files == [(str(big), 1150)]
    assert kinds["proxy"].data == b"whole\n"
    assert kinds["sampler"].files == [(str(tmp_path / "absent.log"), None)]


def test_a_refused_file_is_a_problem_said_in_the_mark(tmp_path: Path) -> None:
    out = (
        "loom-log-refused podstats /var/log/loom/podstats/podstats.jsonl.1\n"
        + block("podstats", "/var/log/loom/podstats/podstats.jsonl", b'{"t":2}\n')
        + "loom-log-end\n"
    )
    kinds, ended = parse_fetch(out)
    assert ended and kinds["podstats"].data == b'{"t":2}\n'
    assert kinds["podstats"].problems == [
        "/var/log/loom/podstats/podstats.jsonl.1: not a regular file, not read"
    ]
    [p], problems = archive_fetched(tmp_path, "pod1", out, why="test", now=NOW)
    assert problems == [
        "podstats: /var/log/loom/podstats/podstats.jsonl.1: not a regular file, not read"
    ]
    assert "not a regular file" in p.read_text().splitlines()[-1]


@pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="bash, gzip, base64, mkfifo")
def test_the_script_reads_only_regular_files_and_never_past_a_cap(tmp_path: Path) -> None:
    """A link (to a file far over the cap, or to /dev/zero) or a FIFO where a log should
    be is refused, never read: the output's size never depends on the file's owner."""
    big = tmp_path / "weights.safetensors"
    big.write_bytes(b"W" * 100_000)
    link = tmp_path / "podstats.jsonl"
    link.symlink_to(big)
    zero = tmp_path / "podstats.jsonl.1"
    zero.symlink_to("/dev/zero")
    fifo = tmp_path / "sampler.log"
    os.mkfifo(fifo)
    empty = tmp_path / "engine.log"
    empty.write_bytes(b"")
    files = (
        PodFile("podstats", str(zero), 1000, 0),
        PodFile("podstats", str(link), 1000, 0),
        PodFile("sampler", str(fifo), 1000, 0),
        PodFile("engine", str(empty), 1000, 100),
    )
    assert BASH is not None
    proc = subprocess.run(
        [BASH, "-s"],
        input=fetch_script(files, kernel=False),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout) < 2000, len(proc.stdout)
    kinds, ended = parse_fetch(proc.stdout)
    assert ended
    assert kinds["podstats"].data == b"" and kinds["sampler"].data == b""
    assert kinds["podstats"].files == [(str(zero), None), (str(link), None)]
    assert len(kinds["podstats"].problems) == 2 and len(kinds["sampler"].problems) == 1
    assert kinds["engine"].files == [(str(empty), 0)] and kinds["engine"].data == b""


@pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="bash, gzip, base64")
@pytest.mark.parametrize("readable", [True, False])
def test_the_kernel_part_keeps_only_gpu_driver_lines_or_says_it_cannot_read(
    tmp_path: Path, readable: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    dmesg = bin_dir / "dmesg"
    body = (
        "echo '[  1.0] usb 1-1: new device'\n"
        "echo '[ 99.5] NVRM: Xid (PCI:0000:01:00): 119, pid=42, GSP RPC timeout'\n"
        if readable
        else "echo 'dmesg: read kernel buffer failed: Operation not permitted' >&2; exit 1\n"
    )
    dmesg.write_text("#!/bin/bash\n" + body)
    dmesg.chmod(0o755)
    assert BASH is not None
    proc = subprocess.run(
        [BASH, "-s"],
        input=fetch_script((), kernel=True),
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    kinds, ended = parse_fetch(proc.stdout)
    assert ended
    if readable:
        lines = kinds["kernel"].data.decode().splitlines()
        assert lines[0].startswith("dmesg readable at ")
        assert lines[1:] == ["[ 99.5] NVRM: Xid (PCI:0000:01:00): 119, pid=42, GSP RPC timeout"]
    else:
        assert kinds["kernel"].files == [("dmesg", None)] and kinds["kernel"].data == b""


# ---------------------------------------------------------------------------- part 3

# Part 3 of the pod fix (the C10 FAIL of 2026-12-10 on release a0f7154, Cause A): the
# compile guard's files and the traffic warm-up's record come back with the others, and
# `compiles_after` reads the signs of a compile after a time back from the records.


def test_the_fetch_brings_back_the_guards_files_as_the_engine_uid_and_the_warmups() -> None:
    script = podlogs.FETCH_SCRIPT
    guard = "/var/log/loom/compile-guard/compile-guard.jsonl"
    assert f"one compile_guard 4194304 0 as_engine {guard}.1\n" in script
    assert f"one compile_guard 4194304 0 as_engine {guard}\n" in script
    assert script.index(f"{guard}.1") < script.index(f"{guard}\n")  # the older file first
    # The warm-up's record is root's file (serve_engine appends to it), read as root.
    assert "one warmup 4194304 1048576 as_root /var/log/loom/warmup.jsonl\n" in script
    # The guard keeps each of its files under its own bound, which the cap keeps whole.
    from loom_poolmgr.scripts import pod_compile_guard

    caps = {f.path: f.cap for f in podlogs.POD_FILES if f.kind == "compile_guard"}
    assert set(caps.values()) == {pod_compile_guard.MAX_BYTES}
    assert archive_name(NOW, "pod1", "compile_guard") == "20261209T005557Z-pod1-compile-guard.jsonl"
    assert archive_name(NOW, "pod1", "warmup") == "20261209T005557Z-pod1-warmup.jsonl"


def test_the_guard_and_warmup_kinds_are_archived(tmp_path: Path) -> None:
    out = (
        "loom-log-missing compile_guard /var/log/loom/compile-guard/compile-guard.jsonl.1\n"
        + block(
            "compile_guard",
            "/var/log/loom/compile-guard/compile-guard.jsonl",
            b'{"kind":"start","t":1}\n',
        )
        + "loom-log-missing warmup /var/log/loom/warmup.jsonl\n"
        + "loom-log-end\n"
    )
    [p], problems = archive_fetched(tmp_path, "pod1", out, why="test", now=NOW)
    assert problems == []
    assert p.name == "20261209T005557Z-pod1-compile-guard.jsonl"
    assert p.read_text().splitlines()[0] == '{"kind":"start","t":1}'


# The 2026-12-10 pod's records, cut (`fixtures/podstats_8b_2026-12-10_cut.jsonl`): 260 of
# the sampler's 2,457 lines (its start line and the seconds around each of the five stops
# F1-F5, the 20:22:13 logprobs compile, stretches of the three direct repetitions with
# their trickles, the three usage_stats.json writes and some low-load seconds), each kept
# with only the fields `compiles_after` reads (`t`, the GPU rows' `i` and `util`, the
# engine's running and generated-token counters and `vllm_t`, the processes' pid and
# command name, `new_files`). No request, prompt or completion text is in it. Times are
# the pod's clock.
FIXTURE = Path(__file__).parent / "fixtures" / "podstats_8b_2026-12-10_cut.jsonl"
# Its engine log's JIT-monitor lines (the monitor logs a kernel name once: none after F1).
ENGINE_LOG = "\n".join(
    [
        "(EngineCore pid=5449) INFO 12-10 20:20:49 [kernel_warmup.py:185] JIT kernel warmup "
        "finished in 0.00s.",
        "(EngineCore pid=5449) INFO 12-10 20:21:03 [jit_monitor.py:85] Kernel JIT monitor "
        "activated; monitored JIT compilations during inference will use mode=warn.",
    ]
    + [
        f"(EngineCore pid=5449) WARNING 12-10 {hms} [jit_monitor.py:141] Triton kernel JIT "
        f"compilation during inference: {k}. This causes a latency spike; consider extending "
        "warmup to cover this shape/config."
        for hms, k in (
            ("20:22:13", "_topk_log_softmax_kernel"),
            ("20:25:37", "_topk_topp_kernel"),
            ("20:25:38", "_topp_sb_stats_kernel"),
            ("20:25:38", "_topp_sb_step_kernel"),
            ("20:25:40", "_topp_sb_mask_kernel"),
            ("20:25:40", "_gumbel_sample_kernel"),
        )
    ]
)


def at(hms: str) -> float:
    """Epoch seconds of `HH:MM:SS[.fff]` on 2026-12-10 UTC."""
    return dt.datetime.fromisoformat(f"2026-12-10T{hms}+00:00").timestamp()


def hms(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%H:%M:%S.%f")[:-3]


# The five stops (DIAGNOSIS.md of 2026-12-10, pod clock), and the three direct repetitions'
# windows (first send to last completion, from the C10 record; the box's clock).
STOPS = {
    "F1": ("20:25:33.8", "20:25:40.6"),
    "F2": ("20:26:34.1", "20:26:36.9"),
    "F3": ("20:27:35.1", "20:27:37.9"),
    "F4": ("20:39:40.1", "20:39:44.0"),
    "F5": ("20:43:41.5", "20:43:44.0"),
}
DIRECT = {
    "direct 0": ("20:29:36.559", "20:34:09.713"),
    "direct 1": ("20:34:29.982", "20:39:01.591"),
    "direct 2": ("20:44:06.233", "20:48:38.366"),
}
# The 11 seconds with requests running, the token counter flat and the GPU at 0%, all
# inside F1-F5 (the fix plan's count on the whole file, MEASURED).
FLAT_SECONDS = [
    "20:25:35.790",
    "20:25:36.791",
    "20:25:37.791",
    "20:25:38.791",
    "20:25:39.791",
    "20:25:40.791",
    "20:26:36.790",
    "20:27:37.791",
    "20:39:42.790",
    "20:39:43.790",
    "20:43:43.790",
]


def _fixture() -> list[str]:
    return FIXTURE.read_text(encoding="ascii").splitlines()


def test_the_recorded_stops_are_the_flat_seconds_and_nothing_else() -> None:
    lines = _fixture()
    assert len(lines) <= 300
    found = podlogs.compiles_after(0.0, [], lines, ENGINE_LOG)
    assert [hms(t) for t in found.stall_seconds] == FLAT_SECONDS
    # Not vacuous: the cut keeps seconds with the GPU at 0% and requests running whose
    # token counter moved (low load, the seconds next to a stop), and none counts.
    samples = [json.loads(x) for x in lines if '"kind":"s"' in x]
    idle_gpu = [
        x
        for x in samples
        if x["vllm"]
        and x["vllm"]["num_requests_running"] > 0
        and x["gpu"]
        and all(g["util"] == 0 for g in x["gpu"])
    ]
    assert len(idle_gpu) - len(FLAT_SECONDS) >= 5
    # vLLM's usage stats (every 10 minutes) never count as a compile.
    assert not [p for _, _, p in found.files if p.endswith("usage_stats.json")]
    assert (
        sum(
            1
            for x in samples
            for _, _, p in (x.get("new_files") or {}).get("newest", [])
            if p.endswith("usage_stats.json")
        )
        == 3
    )


@pytest.mark.parametrize("stop", sorted(STOPS))
def test_each_recorded_stop_counts(stop: str) -> None:
    start, end = STOPS[stop]
    found = podlogs.compiles_after(at(start) - 1, [], _fixture(), ENGINE_LOG, until=at(end) + 1)
    assert found.stall_seconds, stop
    assert found.compiler_seconds and {c for _, _, c in found.compiler_seconds} == {"ptxas"}
    assert found.files, stop
    assert found.signs > 0


@pytest.mark.parametrize("rep", sorted(DIRECT))
def test_nothing_counts_in_the_direct_repetitions(rep: str) -> None:
    start, end = DIRECT[rep]
    lines = _fixture()
    found = podlogs.compiles_after(at(start), [], lines, ENGINE_LOG, until=at(end))
    assert found.signs == 0, found
    # Not vacuous: the cut holds busy seconds of each repetition.
    busy = [
        x
        for x in (json.loads(y) for y in lines if '"kind":"s"' in y)
        if at(start) < x["t"] <= at(end) and x["vllm"] and x["vllm"]["num_requests_running"] > 0
    ]
    assert len(busy) >= 30, rep


def test_the_monitor_lines_after_a_time() -> None:
    lines = _fixture()
    f1 = podlogs.compiles_after(at("20:25:33.8"), [], lines, ENGINE_LOG)
    assert [x.split("inference: ")[1].split(".")[0] for x in f1.monitor_lines] == [
        "_topk_topp_kernel",
        "_topp_sb_stats_kernel",
        "_topp_sb_step_kernel",
        "_topp_sb_mask_kernel",
        "_gumbel_sample_kernel",
    ]
    # The 20:22:13 logprobs compile (C5b) is before F1, and counted from before it.
    before = podlogs.compiles_after(at("20:22:00"), [], lines, ENGINE_LOG)
    assert len(before.monitor_lines) == 6
    assert any("_topk_log_softmax_kernel" in p for _, _, p in before.files)
    # A line with no time (Triton's autotuning print) is kept whatever the window.
    untimed = podlogs.compiles_after(at("20:50:00"), [], [], "Triton autotuning for function f,")
    assert untimed.monitor_untimed == ["Triton autotuning for function f,"]
    assert untimed.signs == 1


def test_the_guards_signs_in_the_window() -> None:
    guard = [
        '{"kind":"start","t":100.0}',
        '{"kind":"sign","t":150.0,"sign":"file","path":"/tmp/x.cubin"}',
        '{"kind":"known","t":160.0,"path":"/x/usage_stats.json"}',
        '{"kind":"flat","t":170.0,"note":"GPU busy"}',
        {"kind": "sign", "t": 250.0, "sign": "stall"},
        "2026-12-10 21:00:00,000 INFO loom_poolmgr.podlogs pod p: compile_guard log fetched",
    ]
    found = podlogs.compiles_after(120.0, guard, [], "", until=200.0)
    assert [g["sign"] for g in found.guard_signs] == ["file"]
    assert podlogs.compiles_after(120.0, guard, [], "").signs == 2


def test_a_pause_or_a_repeated_scrape_is_never_a_flat_second() -> None:
    def s(t: float, gen: float, vllm_t: float) -> dict[str, object]:
        return {
            "kind": "s",
            "t": t,
            "gpu": [{"i": 0, "util": 0}],
            "vllm": {"num_requests_running": 3.0, "generation_tokens_total": gen},
            "vllm_t": vllm_t,
            "procs": [],
        }

    flat = [s(10.0, 5.0, 9.5), s(11.0, 5.0, 10.5)]
    assert podlogs.compiles_after(0.0, [], flat, "").stall_seconds == [11.0]
    paused = [flat[0], {"kind": "pause", "paused": True, "t": 10.2}, flat[1]]
    assert podlogs.compiles_after(0.0, [], paused, "").stall_seconds == []
    resumed = [flat[0], {"kind": "pause", "paused": False, "t": 10.2}, flat[1]]
    assert podlogs.compiles_after(0.0, [], resumed, "").stall_seconds == []
    same_scrape = [s(10.0, 5.0, 9.5), s(11.0, 5.0, 9.5)]
    assert podlogs.compiles_after(0.0, [], same_scrape, "").stall_seconds == []
    no_gpu_row = [flat[0], {**flat[1], "gpu": []}]
    assert podlogs.compiles_after(0.0, [], no_gpu_row, "").stall_seconds == []
