"""The probe's pod script that pauses and resumes the pod sampler (`m4_probe.SAMPLER_SWITCH`,
run as root over the manager's SSH): against a stand-in sampler that keeps the real one's
contract (`scripts/pod_sampler.py`, VERSION 2: SIGUSR1 pauses and writes a `pause` line
with `paused: true`, SIGUSR2 resumes with `paused: false`, an `s` line a beat while it
runs, its pid in `sampler.pid`). The switch signals only a process whose command line is
the sampler's, and confirms the state from the sampler's own lines. Linux only (signals,
/proc): CI runs it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from loom_devstack import m4_probe as probe

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="SIGUSR1/SIGUSR2 and /proc: Linux (CI)"
)

# The stand-in: the real sampler's lines and signals, an `s` line every 0.1 s.
STAND_IN = r"""
import json, os, signal, sys, time
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
out = os.path.join(args["--out"], "podstats.jsonl")
flags = {"paused": False}
signal.signal(signal.SIGUSR1, lambda *_: flags.__setitem__("paused", True))
signal.signal(signal.SIGUSR2, lambda *_: flags.__setitem__("paused", False))
def write(obj):
    with open(out, "a") as f:
        f.write(json.dumps(obj, separators=(",", ":")) + "\n")
write({"kind": "start", "t": round(time.time(), 3), "version": 2})
paused = False
while True:
    if flags["paused"] != paused:
        paused = flags["paused"]
        write({"kind": "pause", "paused": paused, "t": round(time.time(), 3)})
    if not paused:
        write({"kind": "s", "t": round(time.time(), 3)})
    time.sleep(0.1)
"""
WAIT_S = 15.0  # the switch's own wait (SWITCH_WAIT_S)


def wait_for(cond: Callable[[], bool], what: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


@pytest.fixture
def pod(tmp_path: Path) -> Iterator[tuple[Path, subprocess.Popen[bytes]]]:
    """The pod's log directory with a running stand-in sampler and its pid file."""
    stats = tmp_path / "podstats"
    stats.mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", STAND_IN, "--engine-pid", "1", "--out", str(stats)]
    )
    (tmp_path / "sampler.pid").write_text(f"{proc.pid}\n")
    lines = stats / "podstats.jsonl"
    wait_for(lambda: lines.exists() and '"kind":"s"' in lines.read_text(), "the first s line")
    try:
        yield tmp_path, proc
    finally:
        proc.kill()
        proc.wait()


def switch(log_dir: Path, want: str, mode: str, wait_s: float = WAIT_S) -> dict[str, object]:
    """The program as the pod runs it (`python3 -I - <want> <mode> <wait> <log dir>`)."""
    r = subprocess.run(
        [sys.executable, "-I", "-", want, mode, str(wait_s), str(log_dir)],
        input=probe.SAMPLER_SWITCH_PY,
        capture_output=True,
        text=True,
        timeout=WAIT_S + 30,
        check=True,
    )
    return probe.parse_switch(r.stdout)


def last_pause(log_dir: Path) -> object:
    lines = (log_dir / "podstats" / "podstats.jsonl").read_text().splitlines()
    pauses = [json.loads(x) for x in lines if '"kind":"pause"' in x]
    return pauses[-1]["paused"] if pauses else None


def test_off_pauses_the_sampler_and_on_resumes_it(
    pod: tuple[Path, subprocess.Popen[bytes]],
) -> None:
    log_dir, proc = pod
    got = switch(log_dir, "on", "check")  # running at the start: no pause in force
    assert got["confirmed"] is True and got["state"] == "on" and got["pid"] == proc.pid
    got = switch(log_dir, "off", "set")
    assert got["confirmed"] is True and got["state"] == "off"
    assert last_pause(log_dir) is True and proc.poll() is None
    assert switch(log_dir, "off", "check")["confirmed"] is True
    # Paused, "on" never shows (no s line while paused): a short wait says so.
    assert switch(log_dir, "on", "check", wait_s=1.0)["confirmed"] is False
    got = switch(log_dir, "on", "set")
    assert got["confirmed"] is True and last_pause(log_dir) is False
    assert switch(log_dir, "on", "check")["confirmed"] is True
    assert proc.poll() is None  # still alive: it handled both signals


def test_a_pid_file_that_does_not_name_the_sampler_is_never_signalled(tmp_path: Path) -> None:
    other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"])
    try:
        (tmp_path / "podstats").mkdir()
        (tmp_path / "sampler.pid").write_text(f"{other.pid}\n")
        got = switch(tmp_path, "off", "set")
        assert got == {"confirmed": False, "why": "the pid file does not name the sampler",
                       "pid": other.pid}  # fmt: skip
        assert other.poll() is None  # SIGUSR1 would have killed it: never sent
    finally:
        other.kill()
        other.wait()


def test_no_pid_file_or_a_gone_sampler(tmp_path: Path) -> None:
    assert switch(tmp_path, "off", "set") == {
        "confirmed": False,
        "why": "no sampler pid file",
    }
    gone = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    gone.wait()
    (tmp_path / "sampler.pid").write_text(f"{gone.pid}\n")
    got = switch(tmp_path, "off", "set")
    assert got["confirmed"] is False
    assert got["why"] in ("the sampler is not running", "the pid file does not name the sampler")


def test_the_wrapper_runs_the_program_through_bash_s(
    pod: tuple[Path, subprocess.Popen[bytes]],
) -> None:
    """The script as `pod_sh` sends it (`bash -s`, the program in a heredoc), with the
    pod's log directory replaced by the stand-in's."""
    log_dir, proc = pod
    script = probe.sampler_script("off", "set").replace(probe.POD_LOG_DIR, str(log_dir))
    r = subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, timeout=60, check=True
    )
    got = probe.parse_switch(r.stdout)
    assert got["confirmed"] is True and got["state"] == "off"
    os.kill(proc.pid, signal.SIGUSR2)
    wait_for(lambda: last_pause(log_dir) is False, "the resume line")
