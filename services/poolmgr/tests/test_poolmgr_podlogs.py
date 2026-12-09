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
