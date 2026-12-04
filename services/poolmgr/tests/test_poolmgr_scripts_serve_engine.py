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
- the weights step fails when neither weights.log nor the bytes in the weights cache
  grew for ENGINE_STALL_S (a slow download that keeps writing is not failed);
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


def test_a_hung_weight_download_fails_after_the_stall_window_with_its_log(w: World) -> None:
    # A download that writes nothing more and never returns (a dead connection).
    w.python("exec sleep 120\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, ENGINE_STALL_S=3)
    assert proc.returncode == 1
    assert "loom-error weight download stalled: no progress for 3s" in proc.stderr
    assert f"Fetching 5 files for {REPO}" in proc.stderr  # weights.log's tail
    assert time.monotonic() - t0 < 30  # not the start's 1100 s
    assert not w.engine_started()
    assert not stage(proc, "weights_ready")
    # What the host reported before the hang is kept for the manager's log.
    assert "loom-sys gpus NVIDIA L40S" in proc.stdout.splitlines()


def test_a_hung_cached_weights_check_fails_after_the_stall_window(w: World) -> None:
    w.python("exec sleep 120\n")
    proc = w.run(timeout=40, ENGINE_STALL_S=3, FETCH_WEIGHTS=[], CACHED_WEIGHTS=[REPO, REV], WARM=1)
    assert proc.returncode == 1
    assert "loom-error cached weights check stalled: no progress for 3s" in proc.stderr
    assert not w.engine_started()


def test_a_slow_download_that_keeps_writing_blobs_is_not_stalled(w: World) -> None:
    # With progress bars off, huggingface_hub logs nothing while a large file (a 70B
    # shard) downloads: the growing *.incomplete blob in the cache is the only sign.
    w.python(
        'blobs="$HF_HOME/hub/models--Qwen--Qwen3-8B/blobs"; mkdir -p "$blobs"\n'
        "for i in 1 2 3 4 5 6 7 8; do\n"
        '  head -c 65536 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n"
    )
    proc = w.run(timeout=40, ENGINE_STALL_S=3)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready") and stage(proc, "first_token")


def test_a_slow_download_that_keeps_logging_is_not_stalled(w: World) -> None:
    w.python('for i in 1 2 3 4 5 6 7 8; do echo "file $i"; sleep 1; done\n')
    proc = w.run(timeout=40, ENGINE_STALL_S=3)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready")


def test_a_failing_download_fails_with_its_log(w: World) -> None:
    w.python('echo "401 Client Error: Unauthorized" >&2\nexit 1\n')
    proc = w.run()
    assert proc.returncode == 1
    assert "loom-error weight download failed" in proc.stderr
    assert "401 Client Error" in proc.stderr
    assert not w.engine_started()


def test_a_download_past_the_starts_deadline_fails_with_its_log(w: World) -> None:
    # Progressing, but not done before the start's deadline (the manager sets it before
    # its own bootstrap deadline): it fails with the log tail, before the manager's
    # timeout ends the bootstrap with none.
    w.python("while :; do echo still going; sleep 1; done\n")
    t0 = time.monotonic()
    proc = w.run(timeout=40, ENGINE_STALL_S=3, START_TIMEOUT_S=6)
    assert proc.returncode == 1
    assert "loom-error weight download not done within the start's 6s" in proc.stderr
    assert "still going" in proc.stderr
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
