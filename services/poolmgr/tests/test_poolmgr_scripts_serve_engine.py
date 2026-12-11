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
import dataclasses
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
# The image's python3 stubs answer the sampler's start (`python3 -I -c <source> ...`, M4
# D2) apart from the weights step: they record its arguments after the source, its nice
# value and uid in logs/sampler, and exit (test_poolmgr_pod_sampler.py runs the real one).
# Pod fix part 1: the engine uid's entry-point check (`python3 -s -c ...`) runs on this
# interpreter, so it finds the unpacked plugin through the engine's PYTHONPATH.
PLUGIN_CHECK_STUB = (
    'if [ "${1:-}" = "-s" ]; then exec ' + shlex.quote(sys.executable) + ' "$@"; fi\n'
)
SAMPLER_STUB = (
    'if [ "${{1:-}}" = "-I" ]; then shift 3; '
    'echo "args $* nice $(nice) uid $(id -u)" >>{logs}/sampler; exit 0; fi\n'
    + PLUGIN_CHECK_STUB.replace("{", "{{").replace("}", "}}")
)
# Pod fix part 1: what vLLM 0.30.0 with the sampler warm-up plugin writes to engine.log
# before it is healthy (each line prefixed as vLLM prefixes an engine process's lines).
PLUGIN_ECHO = (
    'p="(EngineCore pid=$$) "\n'
    'echo "${p}loom-sampler-warmup plugin loaded pid=$$ vllm=0.30.0 '
    "cuda_initialized_before=no-torch cuda_initialized_after=0 sha256 jit_warmup.py=a "
    'topk_topp_sampler.py=b"\n'
    'echo "${p}loom-sampler-warmup registered pid=$$ kernels=4 keys=120 '
    "per_kernel=_topk_topp:20,_topp_split_stats:33,_topp_split_step:60,_topp_split_mask:7 "
    'num_sm=142 max_num_seqs=256 vllm=0.30.0 cuda_initialized=1"\n'
    'echo "${p}loom-sampler-warmup done pid=$$ keys=120 seconds=95.25"\n'
)


def health_when_up(ready: Path) -> str:
    """Pod fix part 1: the curl stub's /health, which answers once the engine stub is up
    (`ready` exists: its plugin lines are in engine.log), within curl's own --max-time
    (10 s), as a real engine's /health starts answering when it is up."""
    r = shlex.quote(str(ready))
    return f"for _ in $(seq 200); do [ -e {r} ] && exit 0; sleep 0.05; done; exit 7"


# Part 2 of the Cause A fix: they answer the traffic warm-up and compile probe too
# (`python3 -I -c <source> warm|probe ...`): they record the phase, its arguments and uid
# in logs/warmup, run logs/warmup-<phase>.sh when a test wrote one (to print lines and
# exit as it wants), else print the phase's success lines (the probe's with its mark for
# the compile guard, MARK) and exit 0 (test_poolmgr_pod_warmup.py runs the real one).
MARK_SINCE, MARK_OFFSET = "1765400000.250000", 42
WARMUP_STUB = (
    'if [ "${{1:-}}" = "-I" ] && {{ [ "${{4:-}}" = warm ] || [ "${{4:-}}" = probe ]; }}; then '
    'phase=$4; shift 4; echo "$phase $* uid $(id -u)" >>{logs}/warmup; '
    "if [ -f {logs}/warmup-$phase.sh ]; then . {logs}/warmup-$phase.sh; fi; "
    'if [ "$phase" = probe ]; then '
    f'echo "loom-warmup-mark since={MARK_SINCE} log_offset={MARK_OFFSET}" >&2; '
    'echo "loom-sys compile_probe clean rounds=0 seconds=0" >&2; '
    'else echo "loom-sys traffic_warm ok items=0" >&2; fi; exit 0; fi\n'
)


def scripts_module() -> Any:
    return importlib.import_module("loom_poolmgr.scripts")


def render(**values: Any) -> str:
    out = scripts_module().render("serve_engine", **values)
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
        self.ready = self.logs / "engine-ready"  # the engine stub is up
        self.plugin_dir = scan / "vllm-plugin"  # serve_engine's PLUGIN_DIR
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
            # 0: the too-slow check off, so the stall and deadline tests see only their
            # own guard.
            "WEIGHTS_EXPECTED_BYTES": 0,
            "WEIGHTS_ENGINE_ALLOWANCE_S": 60,
            "WEIGHTS_MIN_BYTES_PER_S": 0,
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
            "SAMPLER_B64": scripts_module().sampler_b64(),
            "PLUGIN_B64": scripts_module().plugin_b64(),
            "JIT_WARMUP_RANKS": 1,
            "WARMUP_B64": scripts_module().warmup_b64(),  # part 2 of the Cause A fix
            "GUARD_B64": scripts_module().guard_b64(),  # part 3 (pod fix)
        }
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(tmp)}

    def _stubs(self) -> None:
        q = shlex.quote
        denied = f"{q(str(self.proc1))}|{q(str(self.proxy_dir))}|{q(str(self.proxy_dir))}/*"
        # Pod fix part 1: the engine uid creates nothing in the plugin's directories.
        denied += "|*/.loom-write-probe"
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
        # /health answers once the engine stub is up (pod fix part 1: its plugin lines
        # are then in engine.log, as a real engine's are before it is healthy).
        stub(
            self.bin,
            "curl",
            f'case "$*" in *"/health"*) {health_when_up(self.ready)} ;; esac\nexit 0\n',
        )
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
        logs = shlex.quote(str(self.logs))
        guard = WARMUP_STUB.format(logs=logs) + SAMPLER_STUB.format(logs=logs)  # part 2
        stub(
            self.bin,
            "python3",
            guard + f'echo "$*" >>{log}\necho "Fetching 5 files for $3"\n' + body,
        )

    def engine(self, body: str, *, plugin: str = PLUGIN_ECHO) -> None:
        """The engine stub: the plugin's lines (`plugin`), then up (`self.ready`), then
        `body`."""
        stub(self.bin, "fake-engine", plugin + f"touch {shlex.quote(str(self.ready))}\n" + body)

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


# ---------------------------------------------------------------------------- the sampler


def test_serve_engine_starts_the_sampler_next_to_the_engine_niced(w: World) -> None:
    """M4 D2: the pod's 1 s sampler starts once the engine has, as the engine uid (the
    setpriv stub runs it as this user), niced, with the engine's pid, port and its own
    directory; the start says so."""
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    m = re.search(r"^loom-sys sampler started (\d+)$", proc.stdout, re.MULTILINE)
    assert m, proc.stdout
    engine_pid = w.pidfile.read_text().strip()
    out = w.log_dir / "podstats"
    deadline = time.monotonic() + 30
    # part 3 (pod fix): the compile guard is started the same way (its args start --log).
    while not _sampler_calls(w):  # it runs in the background
        assert time.monotonic() < deadline, "the sampler never ran"
        time.sleep(0.05)
    [line] = _sampler_calls(w)
    home = w.pidfile.parent / "engine-home"  # serve_engine's ENGINE_HOME
    assert line == (
        f"args --engine-pid {engine_pid} --port 8000 --out {out} --watch {home},/tmp "
        f"nice 19 uid {os.getuid()}"
    )
    assert out.is_dir() and out.stat().st_mode & 0o777 == 0o755
    assert (w.log_dir / "sampler.log").exists()  # its stderr, root's file
    # Started after the engine: the stage order is unchanged.
    assert proc.stdout.index("loom-stage engine_started") < m.start()


def test_a_sampler_without_its_directory_never_fails_the_start(w: World) -> None:
    w.log_dir.mkdir(parents=True)
    (w.log_dir / "podstats").write_text("a file where the sampler's directory goes")
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    assert f"loom-sys sampler none: cannot make {w.log_dir}/podstats" in proc.stdout.splitlines()
    assert stage(proc, "first_token")
    assert not _sampler_calls(w)  # part 3 (pod fix): the guard's own call may be there


def _sampler_calls(w: World) -> list[str]:
    """The stub's lines for the sampler's start (part 3 of the pod fix: not the guard's)."""
    path = w.logs / "sampler"
    lines = path.read_text().splitlines() if path.exists() else []
    return [x for x in lines if x.startswith("args --engine-pid")]


def test_a_sampler_source_that_does_not_decode_never_fails_the_start(w: World) -> None:
    proc = w.run(SAMPLER_B64="not*base64")
    assert proc.returncode == 0, proc.stderr
    assert "loom-sys sampler none: SAMPLER_B64 does not decode" in proc.stdout.splitlines()
    assert stage(proc, "first_token")


# ---------------------------------------------------------------------------- part 2: warm-up
# Part 2 of the Cause A fix (C10 FAIL of 2026-12-10): after the isolation checks,
# pod_warmup.py's `warm` (stage traffic_warm) then `probe` (stage compile_probe), each as
# the engine uid with the image's `python3 -I`; a failed phase fails the start naming why;
# the probe runs once.


def warmup_calls(w: World) -> list[str]:
    path = w.logs / "warmup"
    return path.read_text().splitlines() if path.exists() else []


def phase_script(w: World, phase: str, body: str) -> None:
    """What the python3 stub runs for `phase` (sourced: it may print and `exit`)."""
    (w.logs / f"warmup-{phase}.sh").write_text(body)


def test_the_warm_up_then_the_probe_run_after_the_isolation_checks(w: World) -> None:
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert (
        out.index("loom-sys engine_isolation ok")
        < out.index("loom-stage traffic_warm ")
        < out.index("loom-stage compile_probe ")
    ), out
    lines = out.splitlines()
    assert "loom-sys traffic_warm ok items=0" in lines
    assert "loom-sys compile_probe clean rounds=0 seconds=0" in lines
    engine_pid = w.pidfile.read_text().strip()
    home = w.pidfile.parent / "engine-home"  # serve_engine's ENGINE_HOME
    calls = warmup_calls(w)
    assert [c.split()[0] for c in calls] == ["warm", "probe"]
    for phase, call in zip(("warm", "probe"), calls, strict=True):
        assert re.fullmatch(
            rf"{phase} --port 8000 --model qwen3-8b --engine-pid {engine_pid}"
            rf" --engine-log {re.escape(str(w.log_dir))}/engine.log"
            rf" --watch {re.escape(str(home))},/tmp --deadline \d+ --stall-s 600"
            rf" uid {os.getuid()}",
            call,
        ), call
    for name in ("warmup.jsonl", "warmup.log"):
        assert (w.log_dir / name).stat().st_mode & 0o777 == 0o644, name


def test_the_warm_ups_records_go_to_warmup_jsonl_and_only_its_result_lines_out(
    w: World,
) -> None:
    phase_script(
        w,
        "warm",
        'echo \'{"kind":"start","phase":"warm"}\'\n'
        'echo "loom-stage forged 1.0" >&2\n'
        'echo "loom-sys engine_isolation forged" >&2\n',
    )
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    assert (w.log_dir / "warmup.jsonl").read_text().splitlines() == [
        '{"kind":"start","phase":"warm"}'
    ]
    assert "forged" not in proc.stdout
    log = (w.log_dir / "warmup.log").read_text()
    assert "loom-stage forged 1.0" in log and "loom-sys traffic_warm ok" in log


@pytest.mark.parametrize(
    ("phase", "rc", "reason", "error"),
    [
        (
            "probe",
            2,
            "kernels _topk_topp_kernel; 1 files, first /h/_topk_topp_kernel.cubin",
            "compile after warm-up: kernels _topk_topp_kernel; 1 files, first"
            " /h/_topk_topp_kernel.cubin",
        ),
        (
            "warm",
            3,
            "w1_default: G ended or sent no chunk after its reply",
            "traffic warm-up could not show co-scheduling: w1_default: G ended or sent no"
            " chunk after its reply",
        ),
        ("warm", 4, "w3_min_p: HTTP 400", "traffic warm-up engine error: w3_min_p: HTTP 400"),
        (
            "probe",
            4,
            "probe round mix b=80: 1 of 80 failed: HTTP 500",
            "compile probe engine error: probe round mix b=80: 1 of 80 failed: HTTP 500",
        ),
        (
            "probe",
            6,
            "the file walk passed 50000 entries: not shown clean",
            "compile probe could not check: the file walk passed 50000 entries: not shown clean",
        ),
        (
            "warm",
            5,
            "the start's deadline was reached",
            "traffic warm-up not done within the start's 1100s",
        ),
        (
            "warm",
            1,
            "",
            "traffic warm-up failed (exit 1): no reason given (see {log}/warmup.log)",
        ),
    ],
)
def test_a_failed_phase_fails_the_start_naming_why_and_the_probe_runs_once(
    w: World, phase: str, rc: int, reason: str, error: str
) -> None:
    body = (f'echo "loom-warmup-error {reason}" >&2\n' if reason else "") + f"exit {rc}\n"
    phase_script(w, phase, body)
    proc = w.run()
    assert proc.returncode == 1, proc.stdout
    assert proc.stderr.splitlines()[-1] == "loom-error " + error.format(log=w.log_dir)
    assert not stage(proc, "compile_probe")
    assert stage(proc, "traffic_warm") == (phase == "probe")
    phases = [c.split()[0] for c in warmup_calls(w)]
    assert phases == (["warm"] if phase == "warm" else ["warm", "probe"])


def test_a_probe_with_no_clean_result_fails_the_start(w: World) -> None:
    phase_script(w, "probe", "exit 0\n")
    proc = w.run()
    assert proc.returncode == 1
    assert proc.stderr.splitlines()[-1] == (
        "loom-error compile probe exited 0 without a clean result"
    )
    assert not stage(proc, "compile_probe")


def test_a_warm_up_past_the_starts_deadline_is_stopped(w: World) -> None:
    phase_script(w, "warm", "exec sleep 600\n")
    proc = w.run(START_TIMEOUT_S=10)
    assert proc.returncode == 1
    assert proc.stderr.splitlines()[-1] == (
        "loom-error traffic warm-up not done within the start's 10s"
    )
    assert [c.split()[0] for c in warmup_calls(w)] == ["warm"]


def test_a_warm_up_source_that_does_not_decode_fails_the_start(w: World) -> None:
    proc = w.run(WARMUP_B64="not*base64")
    assert proc.returncode == 1
    assert proc.stderr.splitlines()[-1] == "loom-error WARMUP_B64 does not decode"
    assert warmup_calls(w) == []


# ---------------------------------------------------------------------------- part 3

# Part 3 of the pod fix (the C10 FAIL of 2026-12-10, Cause A): the compile guard starts
# once the pod is ready; the sampler gets PID 1's allowed RunPod facts and leaves its pid.


def _iargs_python(w: World) -> Path:
    """The image's python3 recording, for each `python3 -I -c <source> ...` (the sampler,
    the guard), its arguments, nice value, uid and the RunPod names and values it was given;
    the traffic warm-up, the plugin's entry-point check and the weights step as before."""
    calls = w.logs / "icalls"
    stub(
        w.bin,
        "python3",
        WARMUP_STUB.format(logs=shlex.quote(str(w.logs)))  # part 2's warm-up and probe
        + 'if [ "${1:-}" = "-I" ]; then shift 3; '
        "echo \"args $* nice $(nice) uid $(id -u) env $(env | grep '^RUNPOD_' | sort | "
        f'paste -sd, -)" >>{shlex.quote(str(calls))}; exit 0; fi\n'
        + PLUGIN_CHECK_STUB  # part 1's entry-point check
        + 'echo "Fetching 5 files for $3"\n',
    )
    return calls


def _calls(path: Path, n: int) -> list[str]:
    deadline = time.monotonic() + 30
    while len(path.read_text().splitlines() if path.exists() else []) < n:  # in the background
        assert time.monotonic() < deadline, "not every call ran"
        time.sleep(0.05)
    return path.read_text().splitlines()


def test_the_compile_guard_starts_last_as_the_engine_uid_niced(w: World) -> None:
    calls = _iargs_python(w)
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    m = re.search(r"^loom-sys compile_guard started (\d+)$", proc.stdout, re.MULTILINE)
    assert m, proc.stdout
    # After the isolation checks, the sampler's own lines and the clean compile probe: the
    # pod is ready by then.
    assert proc.stdout.index("loom-sys engine_isolation ok") < m.start()
    assert proc.stdout.index("loom-sys sampler_alive") < m.start()
    assert proc.stdout.index("loom-stage compile_probe ") < m.start()
    engine_pid = w.pidfile.read_text().strip()
    home = w.pidfile.parent / "engine-home"
    out = w.log_dir / "compile-guard"
    [guard] = [x for x in _calls(calls, 2) if x.startswith("args --log")]
    # Its baseline is the probe's mark (`loom-warmup-mark`): no gap after the probe.
    assert guard == (
        f"args --log {w.log_dir}/engine.log --engine-pid {engine_pid} --port 8000 "
        f"--out {out} --watch {home},/tmp --since {MARK_SINCE} --log-offset {MARK_OFFSET} "
        f"nice 19 uid {os.getuid()} env "
    )
    assert out.is_dir() and out.stat().st_mode & 0o777 == 0o755
    assert (w.log_dir / "compile-guard.log").exists()  # its stderr, root's file


@pytest.mark.parametrize(
    "mark",
    ["", "loom-warmup-mark since=soon log_offset=42", "loom-warmup-mark since=1.5 log_offset="],
)
def test_without_the_probes_mark_the_guard_starts_from_its_own_start(w: World, mark: str) -> None:
    calls = _iargs_python(w)
    body = f'echo "{mark}" >&2\n' if mark else ""
    phase_script(
        w, "probe", body + 'echo "loom-sys compile_probe clean rounds=1 seconds=1" >&2\nexit 0\n'
    )
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-sys compile_guard started \d+$", proc.stdout, re.MULTILINE)
    [guard] = [x for x in _calls(calls, 2) if x.startswith("args --log")]
    assert f"--watch {w.pidfile.parent / 'engine-home'},/tmp nice 19 " in guard, guard
    assert "--since" not in guard and "--log-offset" not in guard


def test_the_sampler_gets_only_the_allowed_runpod_facts_and_leaves_its_pid(w: World) -> None:
    calls = _iargs_python(w)
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    [sampler] = [x for x in _calls(calls, 2) if x.startswith("args --engine-pid")]
    # PID 1 has RUNPOD_API_KEY, RUNPOD_POD_ID and RUNPOD_DC_ID: the key never reaches it.
    assert sampler.endswith(" env RUNPOD_DC_ID=US-TX-3,RUNPOD_POD_ID=fakepod000001")
    assert POD_KEY not in calls.read_text()
    m = re.search(r"^loom-sys sampler started (\d+)$", proc.stdout, re.MULTILINE)
    assert m and (w.log_dir / "sampler.pid").read_text().strip() == m.group(1)


def test_a_guard_without_its_directory_never_fails_the_start(w: World) -> None:
    w.log_dir.mkdir(parents=True)
    (w.log_dir / "compile-guard").write_text("a file where the guard's directory goes")
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    line = f"loom-sys compile_guard none: cannot make {w.log_dir}/compile-guard"
    assert line in proc.stdout.splitlines()
    assert stage(proc, "first_token")


def test_a_guard_source_that_does_not_decode_never_fails_the_start(w: World) -> None:
    proc = w.run(GUARD_B64="not*base64")
    assert proc.returncode == 0, proc.stderr
    assert "loom-sys compile_guard none: GUARD_B64 does not decode" in proc.stdout.splitlines()


# ---------------------------------------------------------------------------- weights


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    return text[i : text.index(end, i) + len(end)]


def test_the_weights_guard_is_the_benchs() -> None:
    # serve_engine keeps the bench's weights step (PR #62's guard and its restarts, the
    # too-slow check): the same download code, the same wait_weights and its helpers, the
    # same numbers.
    from importlib.resources import files

    from loom_bench.providers import runpod as bench_runpod
    from loom_poolmgr import bootstrap

    bench = (files("loom_bench.providers") / "runpod_scripts" / "start_engine.sh").read_text()
    ours = (files("loom_poolmgr.scripts") / "serve_engine.sh").read_text()
    blocks = [("DOWNLOAD_PY='", "status)'\n"), ('weights_pid=""', "  done\n}\n")]
    for start, end in blocks:
        assert _between(ours, start, end) == _between(bench, start, end), start
    for name in (
        "WEIGHTS_STALL_S",
        "WEIGHTS_MIN_PROGRESS_BYTES",
        "WEIGHTS_RESTARTS",
        "WEIGHTS_ENGINE_ALLOWANCE_S",
    ):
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
        WARMUP_STUB.format(logs=logs)  # part 2
        + SAMPLER_STUB.format(logs=logs)
        + f'n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo "$n" >{count}\n'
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


# ---------------------------------------------------------------------------- too slow

# Bench smoke run 4 (2026-12-04, EU-NL-1): a steady ~6 MB/s, far above the stall guard's
# floor, took 46 min for Qwen3-8B's 16 GB. M4's 70B needs ~84-145 MB/s to fetch its
# 72.7 GB inside the 1200 s bootstrap, so such a host only fails at the start's deadline,
# 20 min in, with neither bytes nor rate. With the weights' size known
# (WEIGHTS_EXPECTED_BYTES), a download that cannot finish WEIGHTS_ENGINE_ALLOWANCE_S
# before the deadline at its measured rate, judged from its second window on, is
# restarted once on the other transport, then fails the start at once with the rates and
# the bytes.

MiB = 1024 * 1024
# The check shrunk for tests: windows of 2 s (FAST_GUARD's stall window), 128 MiB of
# weights, a 40 s start, 2 s kept for the engine. 128 MiB in 38 s needs ~3.4 MiB/s.
SLOW_CHECK: dict[str, Any] = {
    **FAST_GUARD,
    "WEIGHTS_EXPECTED_BYTES": 128 * MiB,
    "WEIGHTS_ENGINE_ALLOWANCE_S": 2,
    "START_TIMEOUT_S": 40,
}
# 512 KiB/s, forever: twice the stall guard's floor (256 KiB in 2 s), so never a stall,
# and under a sixth of what the weights need.
SLOW = 'while :; do head -c 131072 /dev/zero >>"$blobs/abc.incomplete"; sleep 0.25; done'
# 32 MiB/s (a sparse file grown 8 MiB at a time: nothing is written) to the whole
# 128 MiB in about 4 s, two windows, then the finished blob.
FAST = (
    'for i in $(seq 16); do truncate -s +8M "$blobs/abc.incomplete"; sleep 0.25; done;'
    ' mv "$blobs/abc.incomplete" "$blobs/abc"; exit 0'
)
TOO_SLOW_RE = (
    r"^loom-error weight download too slow: (\d+) B/s, needs (\d+) B/s to finish 2s before "
    r"the start's deadline; (\d+) of 134217728 bytes done"
)


def test_a_download_too_slow_for_the_start_restarts_once_then_fails(w: World) -> None:
    attempts_python(w, {}, SLOW)
    t0 = time.monotonic()
    proc = w.run(timeout=60, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 1
    m = re.search(TOO_SLOW_RE + "; after a too-slow restart$", proc.stderr, re.M)
    assert m, proc.stderr
    rate, needed, done = (int(x) for x in m.groups())
    assert 0 < rate < needed and 0 < done < 128 * MiB
    # One restart, on the other transport, then the start fails: restarts were left.
    assert attempts(w) == ["attempt 1 HF_HUB_DISABLE_XET=unset", "attempt 2 HF_HUB_DISABLE_XET=1"]
    weights_log = (w.log_dir / "weights.log").read_text()
    assert re.search(
        r"^loom: weight download too slow: \d+ B/s, needs \d+ B/s to finish 2s before the "
        r"start's deadline; \d+ of 134217728 bytes done; restart 1 of 3$",
        weights_log,
        re.M,
    ), weights_log
    assert "bytes done; after a too-slow restart" in weights_log
    assert "stalled" not in weights_log
    # Two windows on each attempt (the first verdict comes two windows in), not 40 s.
    assert time.monotonic() - t0 < 25
    assert not w.engine_started() and not stage(proc, "weights_ready")


def test_a_too_slow_download_fast_enough_after_its_restart_completes(w: World) -> None:
    attempts_python(w, {1: SLOW, 2: FAST}, "exit 3")
    proc = w.run(timeout=60, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert stage(proc, "weights_ready") and stage(proc, "first_token")
    assert attempts(w) == ["attempt 1 HF_HUB_DISABLE_XET=unset", "attempt 2 HF_HUB_DISABLE_XET=1"]
    weights_log = (w.log_dir / "weights.log").read_text()
    assert weights_log.count("too slow") == 1 and "restart 1 of 3" in weights_log


def test_a_download_fast_enough_is_never_restarted(w: World) -> None:
    attempts_python(w, {1: FAST}, "exit 3")
    proc = w.run(timeout=60, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "too slow" not in (w.log_dir / "weights.log").read_text()


def test_the_too_slow_restart_is_one_of_the_restarts(w: World) -> None:
    # A stall used the only restart: too slow then fails at once, with no restart.
    attempts_python(w, {1: "exec sleep 120"}, SLOW)
    proc = w.run(timeout=60, **SLOW_CHECK, WEIGHTS_RESTARTS=1)
    assert proc.returncode == 1
    m = re.search(TOO_SLOW_RE + "; no restart left$", proc.stderr, re.M)
    assert m, proc.stderr
    assert len(attempts(w)) == 2
    weights_log = (w.log_dir / "weights.log").read_text()
    assert "stalled" in weights_log and "restart 1 of 1" in weights_log
    assert "bytes done; no restart left" in weights_log


def test_too_slow_with_no_time_for_a_restart_fails_at_once(w: World) -> None:
    # The first verdict (4 s in) comes with under a window (2 s) to the deadline less the
    # 8 s kept for the engine: a restart, its partial files removed, could neither fetch
    # them again in time nor be judged, so the start fails at once, saying why, and not
    # later at the deadline with the restart's bytes.
    attempts_python(w, {}, SLOW)
    proc = w.run(
        timeout=60,
        **{**SLOW_CHECK, "WEIGHTS_ENGINE_ALLOWANCE_S": 8, "START_TIMEOUT_S": 13},
        WEIGHTS_RESTARTS=3,
    )
    assert proc.returncode == 1
    assert re.search(
        r"^loom-error weight download too slow: \d+ B/s, (needs \d+ B/s to finish|with under) "
        r"8s (before|left before) the start's deadline; \d+ of 134217728 bytes done; too late "
        r"for a restart$",
        proc.stderr,
        re.M,
    ), proc.stderr
    assert len(attempts(w)) == 1
    assert "not done within" not in proc.stderr


def test_a_slow_first_window_is_not_judged_alone(w: World) -> None:
    # A download that starts slowly (hf_xet's ramp-up: 256 KiB/s for most of the first
    # window, enough for the stall guard) and then runs at 8 MiB/s. Its first window alone
    # reads too slow for 64 MiB in 36 s; the first verdict comes at the end of the second,
    # on that window's rate, and the download finishes in time.
    attempts_python(
        w,
        {
            1: 'for i in $(seq 7); do head -c 65536 /dev/zero >>"$blobs/abc.incomplete";'
            " sleep 0.25; done;"
            ' for i in $(seq 32); do truncate -s +2M "$blobs/abc.incomplete"; sleep 0.25; done;'
            ' mv "$blobs/abc.incomplete" "$blobs/abc"; exit 0'
        },
        "exit 3",
    )
    proc = w.run(timeout=60, **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 64 * MiB})
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "too slow" not in (w.log_dir / "weights.log").read_text()


def test_a_cache_that_shrank_keeps_the_attempts_average(w: World) -> None:
    # 64 MiB land at once with a 16 MiB side file, then 512 KiB/s; the side file is
    # removed in the second window (as XFS frees a finished file's preallocation, or a
    # temporary file goes), which gives no verdict; then a 7 s lull at 128 KiB/s. Judged
    # on the lull alone, the 64 MiB left read ~15 times too slow; the attempt's average,
    # its base moved down by the drop, says it finishes in time, and it does.
    attempts_python(
        w,
        {
            1: 'sleep 1; truncate -s 64M "$blobs/abc.incomplete";'
            ' head -c 16777216 /dev/zero >"$blobs/side";'
            ' for i in $(seq 16); do head -c 131072 /dev/zero >>"$blobs/abc.incomplete";'
            ' sleep 0.25; done; rm -f "$blobs/side";'
            ' for i in $(seq 28); do head -c 32768 /dev/zero >>"$blobs/abc.incomplete";'
            ' sleep 0.25; done; truncate -s 128M "$blobs/abc.incomplete";'
            ' mv "$blobs/abc.incomplete" "$blobs/abc"; exit 0'
        },
        "exit 3",
    )
    proc = w.run(
        timeout=60,
        **{**SLOW_CHECK, "WEIGHTS_STALL_S": 3, "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024},
    )
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "too slow" not in (w.log_dir / "weights.log").read_text()


def test_with_the_weights_size_unknown_the_check_is_off(w: World) -> None:
    # WEIGHTS_EXPECTED_BYTES 0 (a speculative draft's size is not in the registry): the
    # slow download runs to the start's deadline, whose error now says how far it got.
    attempts_python(w, {}, SLOW)
    proc = w.run(timeout=60, **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 0, "START_TIMEOUT_S": 8})
    assert proc.returncode == 1
    m = re.search(
        r"^loom-error weight download not done within the start's 8s: (\d+) bytes in the "
        r"weights cache, (\d+) B/s over the last (\d+)s$",
        proc.stderr,
        re.M,
    )
    assert m, proc.stderr
    cached, rate, _ = (int(x) for x in m.groups())
    assert cached > MiB and 128 * 1024 < rate < 2 * MiB  # about 512 KiB/s
    assert len(attempts(w)) == 1
    assert "too slow" not in proc.stderr


def test_the_deadline_error_says_the_bytes_done_and_the_rate(w: World) -> None:
    # A download already past its expected size is never too slow (nothing left), so
    # only the deadline ends this one; its error names the bytes done against the size.
    attempts_python(w, {}, SLOW)
    proc = w.run(
        timeout=60, **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 256 * 1024, "START_TIMEOUT_S": 8}
    )
    assert proc.returncode == 1
    m = re.search(
        r"^loom-error weight download not done within the start's 8s: (\d+) of 262144 bytes "
        r"done, (\d+) B/s over the last \d+s$",
        proc.stderr,
        re.M,
    )
    assert m, proc.stderr
    done, rate = (int(x) for x in m.groups())
    assert done > MiB and rate > 128 * 1024
    assert len(attempts(w)) == 1 and "too slow" not in proc.stderr


def test_weights_already_in_the_cache_count_as_done(w: World) -> None:
    # Two repos to fetch (a draft, or a model whose files an earlier start on this pod
    # downloaded): the first one's 120 MiB are complete in the cache, so the 3 MiB left of
    # the second need ~0.1 MiB/s and the 512 KiB/s download is fast enough. Counted from
    # zero, 123 MiB would need ~3.5 MiB/s: too slow.
    fp8 = "RedHatAI/Qwen3-8B-FP8-dynamic"
    held = w.weights / "hub" / "models--Qwen--Qwen3-8B" / "blobs"
    held.mkdir(parents=True)
    with (held / "complete").open("wb") as f:
        f.truncate(120 * MiB)
    attempts_python(
        w,
        {
            1: 'b2="$HF_HOME/hub/models--RedHatAI--Qwen3-8B-FP8-dynamic/blobs"; mkdir -p "$b2";'
            ' for i in $(seq 24); do head -c 131072 /dev/zero >>"$b2/f.incomplete"; sleep 0.25;'
            ' done; mv "$b2/f.incomplete" "$b2/f"; exit 0'
        },
        "exit 3",
    )
    proc = w.run(
        timeout=60,
        **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 123 * MiB},
        FETCH_WEIGHTS=[REPO, REV, fp8, "c" * 40],
    )
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "too slow" not in (w.log_dir / "weights.log").read_text()


def test_a_burst_then_a_slow_stretch_is_not_too_slow(w: World) -> None:
    # xet lands bytes in bursts: half the weights at once, then a 6 s stretch at 128 KiB/s
    # (one window alone reads ~30 times too slow), then the rest. The attempt's average
    # says it finishes in time, and it does.
    attempts_python(
        w,
        {
            1: 'truncate -s 64M "$blobs/abc.incomplete";'
            ' for i in $(seq 24); do head -c 32768 /dev/zero >>"$blobs/abc.incomplete";'
            ' sleep 0.25; done; truncate -s 128M "$blobs/abc.incomplete";'
            ' mv "$blobs/abc.incomplete" "$blobs/abc"; exit 0'
        },
        "exit 3",
    )
    proc = w.run(
        timeout=60,
        **{**SLOW_CHECK, "WEIGHTS_STALL_S": 3, "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024},
    )
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w)) == 1
    assert "too slow" not in (w.log_dir / "weights.log").read_text()


@pytest.mark.parametrize("base", ["qwen3-8b", "llama-3.3-70b-instruct-fp8"])
def test_serve_engine_gets_the_weights_size(base: str) -> None:
    # The registry row's `hf.size_bytes` (M4's two models).
    from poolmgr_fakes import deployment, registry, serving_config, unique_model_id

    from loom_poolmgr import bootstrap, scripts

    model = unique_model_id(base)
    dep = deployment(serving_config([model]), model, base=base)
    script = bootstrap.engine_script(dep, stall_s=600, ready_timeout_s=1200, start_timeout_s=900)
    size = registry().get(base).hf.size_bytes
    assert scripts.script_var(script, "WEIGHTS_EXPECTED_BYTES") == str(size)
    assert scripts.script_var(script, "WEIGHTS_ENGINE_ALLOWANCE_S") == str(
        bootstrap.WEIGHTS_ENGINE_ALLOWANCE_S
    )
    # No floor: serve_engine's deadline is the bootstrap's, which the check sees.
    assert scripts.script_var(script, "WEIGHTS_MIN_BYTES_PER_S") == "0"


def test_a_speculative_draft_turns_the_check_off() -> None:
    # A draft checkpoint has no size in the registry row: the start fetches it with the
    # model, and the too-slow check is off (0) rather than wrong.
    from poolmgr_fakes import deployment, serving_config, unique_model_id

    from loom_poolmgr import bootstrap, scripts

    model = unique_model_id("llama-3.3-70b-instruct")
    dep = deployment(serving_config([model]), model, base="llama-3.3-70b-instruct")
    draft = {
        "method": "eagle3",
        "model": "RedHatAI/Llama-3.3-70B-Instruct-speculator.eagle3",
        "revision": "42864f78d503693ae5fd317419f099ab3b7c13e4",
        "num_speculative_tokens": 3,
    }
    engine = dep.spec.engine.model_copy(
        update={"args": {**dep.spec.engine.args, "speculative_config": draft}}
    )
    dep = dataclasses.replace(dep, spec=dep.spec.model_copy(update={"engine": engine}))
    script = bootstrap.engine_script(dep, stall_s=600, ready_timeout_s=1200, start_timeout_s=900)
    fetch = scripts.script_var(script, "FETCH_WEIGHTS")
    assert isinstance(fetch, list) and draft["model"] in fetch
    assert scripts.script_var(script, "WEIGHTS_EXPECTED_BYTES") == "0"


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
        # /health once the engine stub is up (its plugin lines are in engine.log).
        'case "$*" in *"/v1/completions"*) ;; '
        f"*) {health_when_up(w.ready)} ;; esac\n"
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
    # JIT_WARMUP_RANKS 0 (pod fix part 1): the plugin's steps stay out of this 4 s start,
    # whose subject is the first completion's deadline.
    proc = w.run(timeout=40, ENGINE_STALL_S=600, START_TIMEOUT_S=4, JIT_WARMUP_RANKS=0)
    assert proc.returncode == 1
    assert "loom-error first completion not done within the start's 4s" in proc.stderr
    assert 1 <= int((w.logs / "completion_max_time").read_text()) <= 4
    assert time.monotonic() - t0 < 20
    assert stage(proc, "engine_healthy") and not stage(proc, "first_token")


# ---------------------------------------------------------------------------- pod fix part 1

# The sampler warm-up plugin (scripts/vllm_plugin/): vLLM 0.30.0's V2 runner never
# registers the top-k/top-p sampler warm-ups, so the 2026-12-10 8B session's engine
# stopped five times in traffic to compile them. serve_engine unpacks the plugin
# root-owned, puts it first on the engine's PYTHONPATH, checks as the engine uid that
# vLLM's entry point group holds it, and, once the engine is healthy, that each of
# JIT_WARMUP_RANKS ranks wrote its `registered` and `done` lines into engine.log.


def lines_of(proc: subprocess.CompletedProcess[str], prefix: str) -> list[str]:
    return [x for x in proc.stdout.splitlines() if x.startswith(prefix)]


def test_the_plugin_is_installed_checked_and_its_stage_comes_after_health(w: World) -> None:
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    files = {p.relative_to(w.plugin_dir).as_posix(): p for p in w.plugin_dir.rglob("*")}
    assert sorted(f for f, p in files.items() if p.is_file()) == sorted(
        scripts_module().PLUGIN_FILES
    )
    for p in [w.plugin_dir, *files.values()]:
        assert p.stat().st_mode & 0o777 == (0o755 if p.is_dir() else 0o644), p
    assert f"loom-sys engine_pythonpath {w.plugin_dir}" in proc.stdout.splitlines()
    assert "loom-sys vllm_plugins loom_sampler_warmup" in proc.stdout.splitlines()
    assert lines_of(proc, "loom-sys jit_warmup ") == [
        "loom-sys jit_warmup keys=120 seconds=95.25 num_sm=142 max_num_seqs=256 ranks=1"
    ]
    order = [x.split()[1] for x in lines_of(proc, "loom-stage ")]
    at = [order.index(n) for n in ("engine_healthy", "jit_warmup_checked", "first_token")]
    assert at == sorted(at), order


def test_the_engine_runs_with_the_plugin_first_on_pythonpath(w: World) -> None:
    # PID 1's own PYTHONPATH (an image may set one) follows the plugin's directory.
    w.proc1.write_bytes(w.proc1.read_bytes() + b"PYTHONPATH=/image/lib\0")
    w.engine(f"env >{shlex.quote(str(w.logs / 'engine_env'))}\nexec sleep 30\n")
    proc = w.run()
    assert proc.returncode == 0, proc.stderr
    env = (w.logs / "engine_env").read_text().splitlines()
    assert [x for x in env if x.startswith("PYTHONPATH=")] == [
        f"PYTHONPATH={w.plugin_dir}:/image/lib"
    ]


def test_the_real_plugin_on_a_stand_in_vllm_passes_the_check(w: World) -> None:
    # The whole chain with a stand-in vLLM (poolmgr_vllm_standin): serve_engine unpacks
    # the plugin, the engine finds its entry point through PYTHONPATH, the plugin wraps
    # the registry's warm-up and writes its lines, prefixed as vLLM prefixes them, and
    # serve_engine's check reads them.
    from poolmgr_vllm_standin import write_standin

    q = shlex.quote
    standin = write_standin(w.tmp / "standin")
    stub(
        w.bin,
        "fake-engine",
        f'STANDIN_READY_FILE={q(str(w.ready))} PYTHONPATH="$PYTHONPATH:{q(str(standin))}" '
        f"exec {q(sys.executable)} -s {q(str(standin / 'standin_engine.py'))} serve\n",
    )
    proc = w.run()
    assert proc.returncode == 0, proc.stderr + (w.log_dir / "engine.log").read_text()
    [line] = lines_of(proc, "loom-sys jit_warmup ")
    assert re.fullmatch(
        r"loom-sys jit_warmup keys=120 seconds=\d+\.\d\d num_sm=142 max_num_seqs=256 ranks=1",
        line,
    ), line
    assert stage(proc, "jit_warmup_checked") and stage(proc, "first_token")
    log = (w.log_dir / "engine.log").read_text()
    assert re.search(r"^\(EngineCore pid=\d+\) loom-sampler-warmup registered ", log, re.M)


def test_two_ranks_write_two_sets_of_lines(w: World) -> None:
    # The 70B (tensor parallel 2): each worker process loads the plugin and warms up.
    rank = PLUGIN_ECHO.replace("$$", "$1").replace("EngineCore", "Worker_TP$2")
    two = f"two() {{\n{rank}}}\ntwo 101 0\ntwo 102 1\n"
    w.engine("exec sleep 30\n", plugin=two)
    proc = w.run(JIT_WARMUP_RANKS=2)
    assert proc.returncode == 0, proc.stderr
    assert lines_of(proc, "loom-sys jit_warmup ") == [
        "loom-sys jit_warmup keys=120 seconds=95.25 num_sm=142 max_num_seqs=256 ranks=2"
    ]


def test_one_ranks_lines_are_not_two_ranks(w: World) -> None:
    proc = w.run(JIT_WARMUP_RANKS=2)
    assert proc.returncode == 1
    assert (
        "loom-error sampler warm-up plugin did not run: 1 of 2 ranks wrote a "
        '"loom-sampler-warmup registered kernels=4" line'
    ) in proc.stderr.splitlines()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (("plugin loaded", "plugin skipped"), 'no "loom-sampler-warmup plugin loaded" line'),
        (
            ("kernels=4", "kernels=3"),
            'a "loom-sampler-warmup registered" line without kernels=4 and counts over 0',
        ),
        (
            ("_topp_split_mask:7", "_topp_split_mask:0"),
            'a "loom-sampler-warmup registered" line without kernels=4 and counts over 0',
        ),
        (
            ("num_sm=142", "num_sm=0"),
            'a "loom-sampler-warmup registered" line without kernels=4 and counts over 0',
        ),
        (
            ("warmup done pid=$$ keys=120", "warmup done pid=$$ keys=0"),
            'no "loom-sampler-warmup done" line with keys over 0 from pid ',
        ),
        (
            ("warmup done", "warmup undone"),
            'no "loom-sampler-warmup done" line with keys over 0 from pid ',
        ),
    ],
)
def test_a_missing_or_bad_plugin_line_fails_the_start_with_the_engine_log(
    w: World, change: tuple[str, str], reason: str
) -> None:
    w.engine('echo "engine up"\nexec sleep 30\n', plugin=PLUGIN_ECHO.replace(*change))
    proc = w.run()
    assert proc.returncode == 1
    assert f"loom-error sampler warm-up plugin did not run: {reason}" in proc.stderr
    assert "engine up" in proc.stderr  # engine.log's tail
    assert stage(proc, "engine_healthy") and not stage(proc, "jit_warmup_checked")
    assert not stage(proc, "first_token")


def test_lines_from_an_earlier_start_do_not_count(w: World) -> None:
    # engine.log is appended across starts: only this start's lines count.
    w.log_dir.mkdir(parents=True)
    # A valid set of lines, from an earlier engine.
    earlier = run_bash(PLUGIN_ECHO.replace("$$", "7"), env=w.env).stdout
    assert earlier.count("loom-sampler-warmup ") == 3
    (w.log_dir / "engine.log").write_text(earlier)
    w.engine("exec sleep 30\n", plugin="")
    proc = w.run()
    assert proc.returncode == 1
    assert (
        'loom-error sampler warm-up plugin did not run: no "loom-sampler-warmup plugin loaded" '
        "line" in proc.stderr.splitlines()
    )


def test_an_engine_that_is_not_vllm_gets_no_plugin(w: World) -> None:
    w.proc1.write_bytes(w.proc1.read_bytes() + b"PYTHONPATH=/image/lib\0")
    w.engine(f"env >{shlex.quote(str(w.logs / 'engine_env'))}\nexec sleep 30\n", plugin="")
    proc = w.run(JIT_WARMUP_RANKS=0)
    assert proc.returncode == 0, proc.stderr
    assert not w.plugin_dir.exists()
    assert lines_of(proc, "loom-sys jit_warmup ") == ["loom-sys jit_warmup none: not a vLLM engine"]
    assert not lines_of(proc, "loom-sys vllm_plugins") and not stage(proc, "jit_warmup_checked")
    env = (w.logs / "engine_env").read_text().splitlines()
    assert [x for x in env if x.startswith("PYTHONPATH=")] == ["PYTHONPATH=/image/lib"]


def test_an_engine_environment_that_hides_the_plugin_fails_before_the_engine(w: World) -> None:
    # A launch env PYTHONPATH comes last and replaces the plugin's: vLLM would not load it.
    proc = w.run(ENGINE_ENV=["PYTHONPATH=/nowhere"])
    assert proc.returncode == 1
    assert "loom-error the engine cannot see the sampler warm-up plugin" in proc.stderr
    assert "entry point loom_sampler_warmup: found []" in proc.stderr  # its log's tail
    assert stage(proc, "weights_ready") and not w.engine_started()


def test_a_plugin_payload_that_does_not_unpack_fails_before_the_download(w: World) -> None:
    proc = w.run(PLUGIN_B64="not*base64")
    assert proc.returncode == 1
    assert "loom-error the sampler warm-up plugin (PLUGIN_B64) does not unpack" in proc.stderr
    assert not (w.logs / "weights_args").exists()


def test_a_plugin_directory_the_engine_uid_can_write_fails_the_start(w: World) -> None:
    # The setpriv stub without its write-probe denial: the engine uid (this user) can
    # create a file in the plugin's directory, as a wrong owner or mode would allow.
    q = shlex.quote
    denied = f"{q(str(w.proc1))}|{q(str(w.proxy_dir))}|{q(str(w.proxy_dir))}/*"
    stub(
        w.bin,
        "setpriv",
        'while [ "${1#--}" != "$1" ]; do shift; done\n'
        f'for a in "$@"; do case "$a" in {denied}) exit 1 ;; esac; done\n'
        'exec "$@"\n',
    )
    proc = w.run()
    assert proc.returncode == 1
    assert re.search(
        rf"^loom-error the engine uid can write {re.escape(str(w.plugin_dir))}", proc.stderr, re.M
    ), proc.stderr
    assert not list(w.plugin_dir.rglob(".loom-write-probe"))
    assert not (w.logs / "weights_args").exists()
