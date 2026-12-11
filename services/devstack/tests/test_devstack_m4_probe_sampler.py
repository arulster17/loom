"""The probe's pod script that pauses and resumes the pod sampler (`m4_probe.SAMPLER_SWITCH`,
run as root over the manager's SSH): against a stand-in sampler that keeps the real one's
contract (`scripts/pod_sampler.py`, VERSION 2: SIGUSR1 pauses and writes a `pause` line
with `paused: true`, SIGUSR2 resumes with `paused: false`, an `s` line a beat while it
runs, its pid in `sampler.pid`, and an nvidia-smi child it terminates on the pause and
starts again on the resume). The switch signals only a process whose command line is the
sampler's, reads its version first, confirms "off" from its own lines and /proc (no live
nvidia-smi child), and counts its `s` lines inside a window. Linux only (signals, /proc):
CI runs it.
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
from typing import Any

import pytest

from loom_devstack import m4_probe as probe

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="SIGUSR1/SIGUSR2 and /proc: Linux (CI)"
)

# The stand-in: the real sampler's lines and signals, an `s` line every 0.1 s, and an
# `nvidia-smi` child (`SMI`, a script file of that name, so its comm is nvidia-smi) that the pause
# terminates and reaps and the resume starts again, as the real sampler's GpuReader does.
# `--version` is its start line's; `--old 1` installs no handler (SIGUSR1 kills it, as it
# would a sampler before version 2); `--keep-smi 1` leaves the child running on a pause.
STAND_IN = r"""
import json, os, signal, subprocess, sys, time
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
out = os.path.join(args["--out"], "podstats.jsonl")
flags = {"paused": False}
if args.get("--old") != "1":
    signal.signal(signal.SIGUSR1, lambda *_: flags.__setitem__("paused", True))
    signal.signal(signal.SIGUSR2, lambda *_: flags.__setitem__("paused", False))
def write(obj):
    with open(out, "a") as f:
        f.write(json.dumps(obj, separators=(",", ":")) + "\n")
def smi():
    return subprocess.Popen([args["--smi"], "600"])
child = smi()
write({"kind": "start", "t": round(time.time(), 3), "version": int(args["--version"])})
paused = False
while True:
    if flags["paused"] != paused:
        paused = flags["paused"]
        if paused and args.get("--keep-smi") != "1":
            child.terminate()
            child.wait()
        elif not paused and child.poll() is not None:
            child = smi()
        write({"kind": "pause", "paused": paused, "t": round(time.time(), 3)})
    if not paused:
        write({"kind": "s", "t": round(time.time(), 3)})
    time.sleep(0.1)
"""
WAIT_S = 15.0  # the switch's own wait (SWITCH_WAIT_S)
# The stand-in's nvidia-smi: a Python script named `nvidia-smi` that sleeps until it is
# terminated. A script, not a link to `sleep`: a multi-call coreutils binary run under
# another name exits at once.
SMI = "#!{python} -I\nimport time\ntime.sleep(600)\n"


def wait_for(cond: Callable[[], bool], what: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


def smi_children(pid: int) -> list[int]:
    """The live (not zombie) nvidia-smi children of `pid`, read from /proc."""
    kids = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            raw = Path(f"/proc/{name}/stat").read_text()
        except OSError:
            continue
        comm = raw[raw.find("(") + 1 : raw.rfind(")")]
        rest = raw[raw.rfind(")") + 2 :].split()
        if comm == "nvidia-smi" and rest[1] == str(pid) and rest[0] != "Z":
            kids.append(int(name))
    return kids


def start_pod(
    log_dir: Path, *, version: int = 2, old: bool = False, keep_smi: bool = False
) -> subprocess.Popen[bytes]:
    """A running stand-in sampler in `log_dir`, its pid file, its first `s` line written
    and its nvidia-smi child running."""
    stats = log_dir / "podstats"
    stats.mkdir()
    smi = log_dir / "nvidia-smi"
    smi.write_text(SMI.format(python=sys.executable))
    smi.chmod(0o755)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", STAND_IN, "--engine-pid", "1", "--out", str(stats),
         "--smi", str(smi), "--version", str(version), "--old", "1" if old else "0",
         "--keep-smi", "1" if keep_smi else "0"]
    )  # fmt: skip
    (log_dir / "sampler.pid").write_text(f"{proc.pid}\n")
    lines = stats / "podstats.jsonl"
    wait_for(lambda: lines.exists() and '"kind":"s"' in lines.read_text(), "the first s line")
    wait_for(lambda: bool(smi_children(proc.pid)), "the nvidia-smi child")
    return proc


def stop_pod(proc: subprocess.Popen[bytes]) -> None:
    for kid in smi_children(proc.pid):
        os.kill(kid, signal.SIGKILL)
    proc.kill()
    proc.wait()


@pytest.fixture
def pod(tmp_path: Path) -> Iterator[tuple[Path, subprocess.Popen[bytes]]]:
    """The pod's log directory with a running stand-in sampler and its pid file."""
    proc = start_pod(tmp_path)
    try:
        yield tmp_path, proc
    finally:
        stop_pod(proc)


def switch(
    log_dir: Path,
    want: str,
    mode: str,
    wait_s: float = WAIT_S,
    window: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """The program as the pod runs it (`python3 -I - <want> <mode> <wait> <log dir> <W0>
    <W1>`)."""
    w = ["-", "-"] if window is None else [f"{window[0]:.3f}", f"{window[1]:.3f}"]
    r = subprocess.run(
        [sys.executable, "-I", "-", want, mode, str(wait_s), str(log_dir), *w],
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
    assert got["confirmed"] is True and got["state"] == "off" and got["smi_children"] == 0
    assert last_pause(log_dir) is True and proc.poll() is None
    assert smi_children(proc.pid) == []  # its nvidia-smi ended with the pause
    assert switch(log_dir, "off", "check")["confirmed"] is True
    # Paused, "on" never shows (no s line while paused): a short wait says so.
    assert switch(log_dir, "on", "check", wait_s=1.0)["confirmed"] is False
    got = switch(log_dir, "on", "set")
    assert got["confirmed"] is True and last_pause(log_dir) is False
    assert switch(log_dir, "on", "check")["confirmed"] is True
    assert proc.poll() is None  # still alive: it handled both signals


def test_off_is_not_confirmed_while_an_nvidia_smi_child_still_runs(tmp_path: Path) -> None:
    proc = start_pod(tmp_path, keep_smi=True)
    try:
        got = switch(tmp_path, "off", "set", wait_s=1.0)
        assert last_pause(tmp_path) is True  # its own line says paused, but /proc does not
        assert got["confirmed"] is False
        assert got["why"] == "an nvidia-smi child of the sampler still runs"
        kids = smi_children(proc.pid)
        assert got["smi_children"] == len(kids) == 1
        assert [c[0] for c in got["children"]] == kids
        assert got["children"][0][1] == "nvidia-smi"
        assert switch(tmp_path, "off", "check", wait_s=1.0)["confirmed"] is False
    finally:
        stop_pod(proc)


def test_a_check_counts_the_samplers_lines_inside_the_window(
    pod: tuple[Path, subprocess.Popen[bytes]],
) -> None:
    log_dir, _ = pod
    lines = log_dir / "podstats" / "podstats.jsonl"

    def s_times() -> list[float]:
        return [json.loads(x)["t"] for x in lines.read_text().splitlines() if '"kind":"s"' in x]

    t0 = s_times()[0]
    wait_for(lambda: s_times()[-1] - t0 >= 1.0, "a second of s lines")
    w_on = (t0, s_times()[-1])
    want = sum(1 for t in s_times() if w_on[0] <= t <= w_on[1])
    got = switch(log_dir, "on", "check", window=w_on)
    assert got["confirmed"] is True
    assert got["s_lines_in_window"] == want >= 10  # a line each 0.1 s
    assert got["window_s"] == pytest.approx(w_on[1] - w_on[0], abs=1e-3)
    assert switch(log_dir, "off", "set")["confirmed"] is True
    paused_at = time.time()
    wait_for(lambda: time.time() - paused_at >= 0.5, "half a second paused")
    got = switch(log_dir, "off", "check", window=(paused_at + 0.05, time.time()))
    assert got["confirmed"] is True and got["s_lines_in_window"] == 0
    assert "s_lines_in_window" not in switch(log_dir, "off", "check")  # no window, no count


def test_the_version_is_read_without_a_signal(tmp_path: Path) -> None:
    for version, old in ((2, False), (1, True)):
        log_dir = tmp_path / f"v{version}"
        log_dir.mkdir()
        proc = start_pod(log_dir, version=version, old=old)
        try:
            got = switch(log_dir, "on", "version")
            assert got == {"confirmed": True, "pid": proc.pid, "version": version}
            assert proc.poll() is None  # read only: an old sampler would die on SIGUSR1
        finally:
            stop_pod(proc)


def test_the_step_never_signals_a_sampler_older_than_the_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sampler_version` as the probe calls it, its script run through `bash -s` against
    a version-1 stand-in with no SIGUSR1 handler: not pausable, and still alive."""
    proc = start_pod(tmp_path, version=1, old=True)
    sent: list[str] = []

    def pod_sh(ctx: Any, row: Any, script: str, *, timeout_s: float = 60) -> str:
        sent.append(script)
        script = script.replace(probe.POD_LOG_DIR, str(tmp_path))
        r = subprocess.run(
            ["bash", "-s"], input=script, capture_output=True, text=True, timeout=60, check=True
        )
        return r.stdout

    monkeypatch.setattr(probe.pod, "pod_sh", pod_sh)
    try:
        got = probe.sampler_version(None, None)  # type: ignore[arg-type]
        assert got["pausable"] is False and got["version"] == 1
        assert "older than 2" in got["why"] and len(sent) == 1
        assert proc.poll() is None
    finally:
        stop_pod(proc)


def test_no_start_line_is_no_version(tmp_path: Path) -> None:
    proc = start_pod(tmp_path)
    try:
        lines = tmp_path / "podstats" / "podstats.jsonl"
        kept = [x for x in lines.read_text().splitlines() if '"kind":"start"' not in x]
        lines.write_text("\n".join(kept) + "\n")
        got = switch(tmp_path, "on", "version")
        assert got["confirmed"] is False and got["version"] is None
        assert got["why"] == "no start line with a version"
    finally:
        stop_pod(proc)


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
