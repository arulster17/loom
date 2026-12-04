"""serve_engine.sh, the serving pod's engine start (docs/phase1-m2-spec.md §5 "Bootstrap",
§11 "Serve scripts"), run under bash with stub binaries on PATH, as the bench's
`bench/tests/runpod/test_runpod_scripts.py` runs its start_engine.

bench smoke bb8c6d53 (2026-12-04): a pod's engine start went silent before the engine
printed anything (a hung nvidia-smi or weight download; CPU and GPU idle) until the pod's
TTL. serve_engine had the same gaps: bare nvidia-smi calls and a foreground download with
no stall guard, so a serving pod that hangs there waited for the manager's
`bootstrap_timeout_s` and failed with no log. Now no step before the first token may wait
forever, and each failure carries its log tail:

- each nvidia-smi call must answer within SMI_TIMEOUT_S (it runs in the background: a
  call stuck in the driver cannot hold the start);
- the weights step stalls when the weights cache grew by under
  WEIGHTS_MIN_PROGRESS_BYTES in WEIGHTS_STALL_S (a trickle too: bench smoke run 3); a
  stalled download's process group is killed and the download started again, up to
  WEIGHTS_RESTARTS times, before the start fails (a steady download is never restarted);
- the whole start ends by START_TIMEOUT_S, which the manager sets to end before its own
  bootstrap deadline, so the script fails first, with its log tail.

The stubs: `setpriv` drops its options and runs the rest as the current user, denying
the engine uid PID 1's environ and the proxy's directory; `install` drops `-o`/`-g`;
`setsid` runs its command; `python3` (the image's, found on PID 1's PATH) is the weights
step; `nvidia-smi`, `curl` and the engine are stubs per test.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

BASH = shutil.which("bash")
pytestmark = [
    pytest.mark.skipif(BASH is None, reason="bash not installed"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and stubs"),
]

POD_KEY = "rpa_PODSCOPEDFAKEKEYFAKEKEY"
REPO, REV = "Qwen/Qwen3-8B", "b" * 40


def render(**values: Any) -> str:
    scripts = importlib.import_module("loom_poolmgr.scripts")
    out = scripts.render("serve_engine", **values)
    assert isinstance(out, str)
    return out


def stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


def run_bash(
    script: str, *, env: dict[str, str], timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [BASH, "-s"], input=script, env=env, capture_output=True, text=True, timeout=timeout
    )


class World:
    """A fake pod for one serve_engine run: stubs on PATH, PID 1's environ in a file,
    the proxy's directory, a weights cache and a stage file serve_start wrote."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.logs = tmp / "logs"  # what the stubs record
        self.logs.mkdir()
        self.log_dir = tmp / "log"  # serve_engine's LOG_DIR
        scan = tmp / "scan"
        self.weights = scan / "hf"
        self.weights.mkdir(parents=True)
        (scan / "etc.conf").write_text("nothing secret\n")
        self.proxy_dir = tmp / "proxy"
        self.proxy_dir.mkdir()
        (self.proxy_dir / "token").write_text("pod-token\n")
        stages = tmp / "stages"
        stages.write_text("image_pulled 100.0\nsshd_ready 101.5\n")
        self.proc1 = tmp / "proc1_environ"
        proc1_env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "CUDA_HOME": "/usr/local/cuda",
            "RUNPOD_API_KEY": POD_KEY,
            "RUNPOD_POD_ID": "fakepod000001",
            "RUNPOD_DC_ID": "US-TX-3",
        }
        self.proc1.write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in proc1_env.items()))
        self.pidfile = tmp / "run" / "engine.pid"
        self.pidfile.parent.mkdir()
        self._stubs()
        self.values: dict[str, Any] = {
            "WARM": 0,
            "FETCH_WEIGHTS": [REPO, REV],
            "CACHED_WEIGHTS": [],
            "WEIGHTS_DIR": str(self.weights),
            "PORT": 8000,
            "SERVED_MODEL": "qwen3-8b",
            "READY_TIMEOUT_S": 1200,
            "ENGINE_STALL_S": 600,
            "WEIGHTS_STALL_S": 120,
            "WEIGHTS_MIN_PROGRESS_BYTES": 64 * 1024 * 1024,
            "WEIGHTS_RESTARTS": 3,
            "START_TIMEOUT_S": 1100,
            "SMI_TIMEOUT_S": 120,
            "LOG_DIR": str(self.log_dir),
            "STAGE_FILE": str(stages),
            "ENGINE_ENV": ["VLLM_LOGGING_LEVEL=INFO"],
            "ENGINE_CMD": [str(self.bin / "fake-engine"), "serve", REPO, "--host", "127.0.0.1"],
            "ENGINE_PIDFILE": str(self.pidfile),
            "PROC1_ENVIRON": str(self.proc1),
            "SCAN_DIRS": [str(scan), str(tmp / "does-not-exist")],
            "ENGINE_UID": os.getuid(),
            "PROXY_DIR": str(self.proxy_dir),
        }
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(tmp)}

    def _stubs(self) -> None:
        q = shlex.quote
        denied = f"{q(str(self.proc1))}|{q(str(self.proxy_dir))}|{q(str(self.proxy_dir))}/*"
        stub(
            self.bin,
            "setpriv",
            'while [ "${1#--}" != "$1" ]; do shift; done\n'
            f'for a in "$@"; do case "$a" in {denied}) exit 1 ;; esac; done\n'
            'exec "$@"\n',
        )
        stub(self.bin, "setsid", 'exec "$@"\n')
        stub(
            self.bin,
            "install",
            'mode=0755; while [ $# -gt 1 ]; do case "$1" in -m) mode=$2; shift 2 ;; '
            "-o|-g) shift 2 ;; *) shift ;; esac; done\n"
            'mkdir -p "$1" && chmod "$mode" "$1"\n',
        )
        self.python("")
        stub(self.bin, "curl", "exit 0\n")
        stub(
            self.bin,
            "nvidia-smi",
            'case "$*" in\n'
            '  *--query-gpu=name*) echo "NVIDIA L40S" ;;\n'
            '  *--query-gpu=driver_version*) echo "580.159.03" ;;\n'
            '  "") echo "| NVIDIA-SMI 580.159.03  Driver Version: 580.159.03  '
            'CUDA Version: 13.0" ;;\n'
            "esac\n",
        )
        self.engine('echo "engine up"\nexec sleep 30\n')

    def python(self, body: str) -> None:
        """The image's python3 as the weights step (`python3 -c DOWNLOAD_PY repo rev`):
        logs a line to weights.log (its stdout), then runs `body` with $HF_HOME set."""
        log = shlex.quote(str(self.logs / "weights_args"))
        stub(self.bin, "python3", f'echo "$*" >>{log}\necho "Fetching 5 files for $3"\n' + body)

    def engine(self, body: str) -> None:
        stub(self.bin, "fake-engine", body)

    def run(self, timeout: float = 60, **over: Any) -> subprocess.CompletedProcess[str]:
        try:
            return run_bash(render(**{**self.values, **over}), env=self.env, timeout=timeout)
        finally:
            with contextlib.suppress(FileNotFoundError, ProcessLookupError, ValueError):
                os.kill(int(self.pidfile.read_text()), signal.SIGKILL)

    def engine_started(self) -> bool:
        return self.pidfile.exists()


def stage(proc: subprocess.CompletedProcess[str], name: str) -> bool:
    return re.search(rf"^loom-stage {name} ", proc.stdout, re.MULTILINE) is not None


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


# ---------------------------------------------------------------------------- baseline


def test_serve_engine_starts_the_engine_and_proves_its_isolation(w: World) -> None:
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    for line in [
        "loom-sys gpus NVIDIA L40S",
        "loom-sys gpu_count 1",
        "loom-sys driver_version 580.159.03",
        "loom-sys cuda_version 13.0",
        "loom-sys data_center US-TX-3",
        "loom-sys engine_isolation ok",
        "loom-stage image_pulled 100.0",
        "loom-stage sshd_ready 101.5",
    ]:
        assert line in lines, line
    for name in ("weights_ready", "engine_started", "engine_healthy", "first_token"):
        assert stage(proc, name), name
    assert f"{REPO} {REV}" in (w.logs / "weights_args").read_text()
    assert POD_KEY not in proc.stdout + proc.stderr


# ---------------------------------------------------------------------------- weights


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    return text[i : text.index(end, i) + len(end)]


def test_the_weights_guard_is_the_benchs() -> None:
    # serve_engine keeps the bench's weights step (PR #62's guard and its restarts): the
    # same download code, the same wait_weights, the same numbers.
    from importlib.resources import files

    from loom_bench.providers import runpod as bench_runpod
    from loom_poolmgr import bootstrap

    bench = (files("loom_bench.providers") / "runpod_scripts" / "start_engine.sh").read_text()
    ours = (files("loom_poolmgr.scripts") / "serve_engine.sh").read_text()
    blocks = [("DOWNLOAD_PY='", "status)'\n"), ('weights_pid=""', "  done\n}\n")]
    for start, end in blocks:
        assert _between(ours, start, end) == _between(bench, start, end), start
    for name in ("WEIGHTS_STALL_S", "WEIGHTS_MIN_PROGRESS_BYTES", "WEIGHTS_RESTARTS"):
        assert getattr(bootstrap, name) == getattr(bench_runpod, name), name


BLOBS = 'blobs="$HF_HOME/hub/models--Qwen--Qwen3-8B/blobs"; mkdir -p "$blobs"\n'
# The weights stall guard, shrunk for tests: under 256 KiB in 2 s is a stall.
FAST_GUARD: dict[str, Any] = {"WEIGHTS_STALL_S": 2, "WEIGHTS_MIN_PROGRESS_BYTES": 256 * 1024}


def attempts_python(w: World, bodies: dict[int, str], default: str) -> None:
    """The image's python3 as a weights step that counts its attempts. Attempt n (from
    1) appends `attempt <n> HF_HUB_DISABLE_XET=<value|unset>` to logs/attempts, saves its
    environment as logs/env.<n>, logs a line to weights.log (its stdout), makes the blobs
    directory ($blobs), then runs bodies[n] (else `default`)."""
    q = shlex.quote
    cases = "".join(f"  {n}) {body}\n  ;;\n" for n, body in bodies.items())
    count, logs = q(str(w.logs / "count")), q(str(w.logs))
    stub(
        w.bin,
        "python3",
        f'n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo "$n" >{count}\n'
        f'echo "attempt $n HF_HUB_DISABLE_XET=${{HF_HUB_DISABLE_XET:-unset}}" >>{logs}/attempts\n'
        f'env >{logs}/env."$n"\n'
        'echo "Fetching 5 files for $3"\n'
        + BLOBS
        + 'case "$n" in\n'
        + cases
        + f"  *) {default} ;;\n"
        "esac\n",
    )


def attempts(w: World) -> list[str]:
    path = w.logs / "attempts"
    return path.read_text().splitlines() if path.exists() else []


def alive(pid: int) -> bool:
    """Whether `pid` runs (a zombie, killed and not yet reaped, does not)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


def test_a_hung_weight_download_fails_after_the_stall_window_with_its_log(w: World) -> None:
    # A download that writes nothing more and never returns (a dead connection).
    w.python("exec sleep 120\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, WEIGHTS_STALL_S=3, WEIGHTS_RESTARTS=0)
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 67108864 bytes in 3s" in proc.stderr
    assert f"Fetching 5 files for {REPO}" in proc.stderr  # weights.log's tail
    assert "no restart left" in proc.stderr
    assert time.monotonic() - t0 < 30  # not the start's 1100 s
    assert not w.engine_started()
    assert not stage(proc, "weights_ready")
    # What the host reported before the hang is kept for the manager's log.
    assert "loom-sys gpus NVIDIA L40S" in proc.stdout.splitlines()


def test_a_hung_cached_weights_check_fails_after_the_stall_window(w: World) -> None:
    # The offline check downloads nothing: a hang there is never restarted.
    attempts_python(w, {}, "exec sleep 120")
    proc = w.run(
        timeout=40, WEIGHTS_STALL_S=3, FETCH_WEIGHTS=[], CACHED_WEIGHTS=[REPO, REV], WARM=1
    )
    assert proc.returncode == 1
    assert "loom-error cached weights check stalled: under 67108864 bytes in 3s" in proc.stderr
    assert len(attempts(w)) == 1
    assert not w.engine_started()


def test_a_slow_download_that_keeps_writing_blobs_is_not_stalled(w: World) -> None:
    # With progress bars off, huggingface_hub logs nothing while a large file (a 70B
    # shard) downloads: the growing *.incomplete blob in the cache is the only sign.
    w.python(
        BLOBS + "for i in 1 2 3 4 5 6 7 8; do\n"
        '  head -c 65536 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n"
    )
    proc = w.run(timeout=40, WEIGHTS_STALL_S=3, WEIGHTS_MIN_PROGRESS_BYTES=128 * 1024)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready") and stage(proc, "first_token")


def test_a_download_into_a_file_sized_up_front_is_not_stalled(w: World) -> None:
    # A downloader that sizes its file first and fills it in place leaves the bytes
    # written (du -sb) flat while the blocks allocated grow.
    w.python(
        BLOBS + 'truncate -s 8M "$blobs/abc.incomplete"\n'
        "for i in 0 1 2 3 4 5 6 7; do\n"
        '  dd if=/dev/urandom of="$blobs/abc.incomplete" bs=64K count=1 seek="$i" '
        "conv=notrunc status=none; sleep 1\n"
        "done\n"
    )
    proc = w.run(
        timeout=40, ENGINE_STALL_S=3, WEIGHTS_STALL_S=3, WEIGHTS_MIN_PROGRESS_BYTES=128 * 1024
    )
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready")


# Bench smoke run 3 (2026-12-04, pod 7q9xg8xwplf4gc): 45 min into the cold start the
# download had written 3.85 GB of Qwen3-8B's ~16 GB, its five *.incomplete blobs growing
# at 656 B/s in total (stuck connections). Any growth counted as progress, so the stall
# guard never fired. M4 downloads the 70B here: under WEIGHTS_MIN_PROGRESS_BYTES in
# WEIGHTS_STALL_S is now a stall, and a stalled download is killed and started again on
# fresh connections, WEIGHTS_RESTARTS times, before the start fails.


def test_a_trickling_download_is_a_stall(w: World) -> None:
    # Bytes and log lines keep coming, far too slowly: still a stall.
    w.python(
        BLOBS + "while :; do\n"
        '  head -c 100 /dev/urandom >>"$blobs/abc.incomplete"\n'
        '  echo "Error while downloading: timed out. Trying to resume download..."\n'
        "  sleep 0.2\n"
        "done\n"
    )
    t0 = time.monotonic()
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=0)
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 262144 bytes in 2s" in proc.stderr
    assert re.search(r"loom: weight download stalled: \d+ bytes in \ds \(\d+ B/s\)", proc.stderr)
    assert time.monotonic() - t0 < 30
    assert not w.engine_started()


def test_a_download_that_only_logs_is_stalled(w: World) -> None:
    # Log lines are not progress: weights.log growing is not bytes landing.
    w.python('while :; do echo "file $RANDOM"; sleep 0.5; done\n')
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=0)
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 262144 bytes in 2s" in proc.stderr


def test_a_stalled_download_restarts_and_then_completes(w: World) -> None:
    attempts_python(
        w,
        {
            # A partial blob, then a stuck connection.
            1: 'head -c 1000 /dev/urandom >"$blobs/abc.1a2b3c4d.incomplete"; exec sleep 120',
            # The restart finds the partial removed and downloads at speed.
            2: '[ -e "$blobs/abc.1a2b3c4d.incomplete" ] && echo partial-kept >&2;'
            ' head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready") and stage(proc, "first_token")
    # The first attempt takes the image's default path; the restart the plain HTTP one.
    assert attempts(w) == ["attempt 1 HF_HUB_DISABLE_XET=unset", "attempt 2 HF_HUB_DISABLE_XET=1"]
    weights_log = (w.log_dir / "weights.log").read_text()
    assert "partial-kept" not in weights_log
    assert re.search(
        r"^loom: weight download stalled: \d+ bytes in \ds \(\d+ B/s\), \d+ bytes in the "
        r"weights cache; restart 1 of 3$",
        weights_log,
        re.MULTILINE,
    ), weights_log
    # No secret reaches the download or its log (the served checkpoints are ungated);
    # each attempt gets hf_xet's read timeout well under the stall window.
    for n in (1, 2):
        assert POD_KEY not in (w.logs / f"env.{n}").read_text()
        assert "HF_XET_CLIENT_READ_TIMEOUT=30s" in (w.logs / f"env.{n}").read_text().split()
    assert POD_KEY not in weights_log + proc.stdout + proc.stderr


def test_a_download_still_stalled_after_its_restarts_fails_with_its_log(w: World) -> None:
    attempts_python(w, {}, "exec sleep 120")
    t0 = time.monotonic()
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=2)
    assert proc.returncode == 1
    assert (
        "loom-error weight download stalled: under 262144 bytes in 2s after 2 restarts"
        in proc.stderr
    )
    for line in ("restart 1 of 2", "restart 2 of 2", "no restart left", "Fetching 5 files"):
        assert line in proc.stderr, line  # weights.log's tail
    assert len(attempts(w)) == 3
    assert time.monotonic() - t0 < 30
    assert not w.engine_started()


# An attempt that exits non-zero is restarted too (hf_xet gives up after its own
# retries; on the HTTP path huggingface_hub gives up on a connection that delivers
# nothing after about 66 s, inside the stall window), and attempts alternate the xet and
# HTTP transports, so a fault in one is retried on the other.


def test_restarts_alternate_the_two_transports(w: World) -> None:
    attempts_python(
        w,
        {
            1: 'echo "RuntimeError: Data processing error: CAS service error" >&2; exit 1',
            2: "exec sleep 120",
            3: "exit 1",
            4: 'head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready")
    assert attempts(w) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
        "attempt 3 HF_HUB_DISABLE_XET=unset",
        "attempt 4 HF_HUB_DISABLE_XET=1",
    ]
    weights_log = (w.log_dir / "weights.log").read_text()
    for line in (
        "loom: weight download failed (exit 1); restart 1 of 3",
        "restart 2 of 3",
        "loom: weight download failed (exit 1); restart 3 of 3",
        "CAS service error",
    ):
        assert line in weights_log, line


def test_a_download_that_keeps_failing_fails_after_its_restarts(w: World) -> None:
    attempts_python(w, {}, 'echo "httpx.ReadTimeout: The read operation timed out"; exit 1')
    t0 = time.monotonic()
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=2)
    assert proc.returncode == 1
    assert "loom-error weight download failed" in proc.stderr
    for line in ("restart 1 of 2", "restart 2 of 2", "(exit 1); no restart left", "ReadTimeout"):
        assert line in proc.stderr, line  # weights.log's tail
    assert len(attempts(w)) == 3
    assert time.monotonic() - t0 < 30
    assert not w.engine_started()


def test_a_steady_download_is_never_restarted(w: World) -> None:
    # A healthy download (the 70B's shards) must never be killed: 512 KiB/s against a
    # guard of 256 KiB in 3 s, for longer than two stall windows.
    attempts_python(
        w,
        {
            1: "for i in $(seq 32); do head -c 131072 /dev/urandom >>"
            '"$blobs/abc.incomplete"; sleep 0.25; done; exit 0'
        },
        "exit 3",
    )
    proc = w.run(timeout=40, **{**FAST_GUARD, "WEIGHTS_STALL_S": 3}, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "stalled" not in (w.log_dir / "weights.log").read_text()


@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs util-linux setsid")
def test_a_restart_kills_the_whole_download(w: World) -> None:
    # The download runs in its own process group (setsid): a stall kills every process
    # in it, so a stuck child cannot keep writing next to the restarted download.
    real_setsid = shutil.which("setsid", path="/usr/bin:/bin")
    assert real_setsid is not None
    stub(w.bin, "setsid", f'exec {real_setsid} "$@"\n')
    child = w.logs / "child.pid"
    attempts_python(
        w,
        {
            1: '(while :; do head -c 100 /dev/urandom >>"$blobs/abc.incomplete"; sleep 0.2;'
            f" done) & echo $! >{shlex.quote(str(child))}; wait",
            2: 'head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 2
    assert not alive(int(child.read_text()))


def test_the_starts_deadline_wins_over_restarts(w: World) -> None:
    # Restarts left, but the start's deadline (before the manager's) comes first: it
    # fails the start with the log tail, restarts and all.
    attempts_python(w, {}, "exec sleep 120")
    t0 = time.monotonic()
    proc = w.run(timeout=40, **FAST_GUARD, WEIGHTS_RESTARTS=10, START_TIMEOUT_S=7)
    assert proc.returncode == 1
    assert "loom-error weight download not done within the start's 7s" in proc.stderr
    assert "restart 1 of 10" in proc.stderr
    assert "stalled: under" not in proc.stderr
    assert time.monotonic() - t0 < 30
    assert not w.engine_started()


def test_a_failing_download_fails_with_its_log(w: World) -> None:
    # DOWNLOAD_PY exits 3 on an error no restart fixes (HTTP 401, 403 or 404; no
    # huggingface_hub): the start fails at once.
    w.python('echo "401 Client Error: Unauthorized" >&2\nexit 3\n')
    proc = w.run()
    assert proc.returncode == 1
    assert "loom-error weight download failed" in proc.stderr
    assert "401 Client Error" in proc.stderr
    assert "loom: weight download failed (exit 3); not restarted" in proc.stderr
    assert (w.logs / "weights_args").read_text().count(f"{REPO} {REV}") == 1  # one attempt
    assert not w.engine_started()


def test_a_download_past_the_starts_deadline_fails_with_its_log(w: World) -> None:
    # Progressing, but not done before the start's deadline (the manager sets it before
    # its own bootstrap deadline): it fails with the log tail, before the manager's
    # timeout ends the bootstrap with none.
    w.python(
        BLOBS + "while :; do\n"
        '  echo still going; head -c 131072 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n"
    )
    t0 = time.monotonic()
    proc = w.run(
        timeout=40, WEIGHTS_STALL_S=3, WEIGHTS_MIN_PROGRESS_BYTES=128 * 1024, START_TIMEOUT_S=6
    )
    assert proc.returncode == 1
    assert "loom-error weight download not done within the start's 6s" in proc.stderr
    assert "still going" in proc.stderr
    assert "stalled" not in proc.stderr
    assert time.monotonic() - t0 < 30
    assert not w.engine_started()


# ---------------------------------------------------------------------------- nvidia-smi


def test_a_hung_nvidia_smi_fails_within_smi_timeout(w: World) -> None:
    # A GPU or driver in a bad state can leave nvidia-smi blocked in the kernel, where
    # not even SIGKILL ends it: the start must not wait on it.
    stub(w.bin, "nvidia-smi", "exec sleep 120\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, SMI_TIMEOUT_S=2)
    assert proc.returncode == 1
    assert "loom-error nvidia-smi --query-gpu=name" in proc.stderr
    assert "did not answer within 2s: the GPU or its driver is hung" in proc.stderr
    assert time.monotonic() - t0 < 30
    assert not (w.logs / "weights_args").exists()
    assert not w.engine_started()


def test_the_starts_deadline_also_bounds_an_nvidia_smi_call(w: World) -> None:
    stub(w.bin, "nvidia-smi", "exec sleep 120\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, SMI_TIMEOUT_S=120, START_TIMEOUT_S=3)
    assert proc.returncode == 1
    assert "not done within the start's 3s" in proc.stderr
    assert time.monotonic() - t0 < 20


def test_a_hung_nvidia_smi_later_in_the_facts_also_fails(w: World) -> None:
    # The first calls answer; the plain `nvidia-smi` (CUDA version) hangs.
    stub(
        w.bin,
        "nvidia-smi",
        'case "$*" in\n'
        '  *--query-gpu=name*) echo "NVIDIA H100 80GB HBM3" ;;\n'
        '  *--query-gpu=driver_version*) echo "580.159.03" ;;\n'
        '  "") exec sleep 120 ;;\n'
        "esac\n",
    )
    proc = w.run(timeout=40, SMI_TIMEOUT_S=2)
    assert proc.returncode == 1
    assert "did not answer within 2s" in proc.stderr
    assert "loom-sys driver_version 580.159.03" in proc.stdout.splitlines()
    assert not w.engine_started()


def test_a_failing_nvidia_smi_reports_its_stderr(w: World) -> None:
    stub(
        w.bin,
        "nvidia-smi",
        'echo "Unable to determine the device handle for GPU0: Unknown Error" >&2\nexit 15\n',
    )
    proc = w.run()
    assert proc.returncode == 1
    assert "loom-error nvidia-smi --query-gpu=name --format=csv,noheader failed" in proc.stderr
    assert "Unable to determine the device handle" in proc.stderr


# ---------------------------------------------------------------------------- engine


def test_the_starts_deadline_also_bounds_the_health_wait(w: World) -> None:
    stub(w.bin, "curl", "exit 7\n")  # never healthy
    w.engine("while :; do echo loading; sleep 1; done\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, ENGINE_STALL_S=3, READY_TIMEOUT_S=600, START_TIMEOUT_S=6)
    assert proc.returncode == 1
    assert "loom-error engine not healthy within the start's 6s" in proc.stderr
    assert "loading" in proc.stderr  # engine.log's tail
    assert time.monotonic() - t0 < 30


def test_a_silent_engine_still_fails_after_the_stall_window(w: World) -> None:
    stub(w.bin, "curl", "exit 7\n")
    w.engine('echo "vLLM is using nccl"\nexec sleep 60\n')
    proc = w.run(timeout=40, ENGINE_STALL_S=3)
    assert proc.returncode == 1
    assert "loom-error engine stalled: no output for 3s before it was healthy" in proc.stderr
    assert "vLLM is using nccl" in proc.stderr


def completion_curl(w: World) -> None:
    """Healthy at once; the first completion never answers: curl sleeps out its
    --max-time (recorded) and exits 28, as curl does on a timeout."""
    stub(
        w.bin,
        "curl",
        'case "$*" in *"/v1/completions"*) ;; *) exit 0 ;; esac\n'
        "m=\n"
        'while [ $# -gt 0 ]; do [ "$1" = --max-time ] && m=$2; shift; done\n'
        f'echo "$m" >{shlex.quote(str(w.logs / "completion_max_time"))}\n'
        'sleep "${m:-120}"\n'
        "exit 28\n",
    )
    w.engine('echo "engine wedged after health"\nexec sleep 60\n')


def test_a_first_completion_that_does_not_answer_fails_after_the_stall_window(
    w: World,
) -> None:
    completion_curl(w)
    proc = w.run(timeout=40, ENGINE_STALL_S=2)
    assert proc.returncode == 1
    assert "loom-error first completion did not answer within 2s" in proc.stderr
    assert "engine wedged after health" in proc.stderr
    assert (w.logs / "completion_max_time").read_text().strip() == "2"


def test_the_starts_deadline_also_bounds_the_first_completion(w: World) -> None:
    completion_curl(w)
    t0 = time.monotonic()
    proc = w.run(timeout=40, ENGINE_STALL_S=600, START_TIMEOUT_S=4)
    assert proc.returncode == 1
    assert "loom-error first completion not done within the start's 4s" in proc.stderr
    assert 1 <= int((w.logs / "completion_max_time").read_text()) <= 4
    assert time.monotonic() - t0 < 20
    assert stage(proc, "engine_healthy") and not stage(proc, "first_token")
