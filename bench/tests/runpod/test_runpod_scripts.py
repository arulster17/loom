"""The RunPod pod scripts: rendering, static safety properties, and behaviour run
locally with stub binaries on PATH (setpriv, setsid, curl, nvidia-smi, ...).

The stubs stand in for Linux-only tools so the control flow is tested on any
machine; the real kernel enforcement (the job uid denied /proc/1/environ) is
asserted again inside the pod by the smoke test (`loom-sys job_isolation ok`).
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from loom_bench.engines import engine_process_argv, render_launch
from loom_bench.metrics.gpu import parse_gpu_record
from loom_bench.providers.aws_ssm import render_script, required_vars
from loom_bench.registry import load_registry

from .gpu_smi_stub import NVIDIA_SMI_STUB

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not installed")
DIR = "runpod_scripts"
TOKEN = "hf_FAKEtokenFAKEtokenFAKEtoken"
POD_KEY = "rpa_PODSCOPEDFAKEKEYFAKEKEY"

POD_START_VARS: dict[str, Any] = {
    "TTL_EPOCH": 1_790_000_000,
    "STAGE_FILE": "/var/lib/loom/stages",
    "LOOM_ROOT": "/var/lib/loom",
    "SSH_DIR": "/root/.ssh",
    "SSHD_CONFIG": "/var/lib/loom/sshd_config",
    "CTL_ROOT": "/var/lib/loom/ctl",
    "JOB_UID": 10001,
    "JOB_USER": "loom",
    "JOB_HOME": "/var/lib/loom/home",
    "AUTHORIZE_ACCOUNT_KEY": 1,
    "GRAPHQL_URL": "https://api.runpod.io/graphql",
}
START_VARS: dict[str, Any] = {
    "WARM": 0,
    "FETCH_WEIGHTS": ["Qwen/Qwen3-8B", "b" * 40],
    "CACHED_WEIGHTS": [],
    "WEIGHTS_DIR": "/opt/loom/hf",
    "PORT": 8000,
    "SERVED_MODEL": "qwen3-8b",
    "READY_TIMEOUT_S": 1800,
    "ENGINE_STALL_S": 600,
    "WEIGHTS_STALL_S": 120,
    "WEIGHTS_MIN_PROGRESS_BYTES": 64 * 1024 * 1024,
    "WEIGHTS_RESTARTS": 3,
    # 0: the too-slow check off, so the stall and deadline tests see only their own guard.
    "WEIGHTS_EXPECTED_BYTES": 0,
    "WEIGHTS_ENGINE_ALLOWANCE_S": 60,
    "WEIGHTS_MIN_BYTES_PER_S": 0,
    "START_TIMEOUT_S": 5100,
    "SMI_TIMEOUT_S": 120,
    "LOG_DIR": "/var/log/loom",
    "STAGE_FILE": "/var/lib/loom/stages",
    "ENGINE_ENV": ["VLLM_LOGGING_LEVEL=INFO"],
    "ENGINE_CMD": ["vllm", "serve", "Qwen/Qwen3-8B", "--host", "127.0.0.1"],
    "ENGINE_PIDFILE": "/var/lib/loom/engine.pid",
    "PROC1_ENVIRON": "/proc/1/environ",
    "JOB_UID": 10001,
    "JOB_HOME": "/var/lib/loom/home",
    "SCAN_DIRS": ["/etc", "/opt/loom", "/var/lib/loom", "/tmp", "/root"],
}
JOB_VARS: dict[str, Any] = {
    "WORK_DIR": "/var/lib/loom/jobs/r1",
    "ENV_ROOT": "/opt/loom/clientenv",
    "PYTHON_DIR": "/opt/loom/python",
    "PYTHON_URL": "https://example.test/cpython.tar.gz",
    "PYTHON_SHA256": "e" * 64,
    "JOB_URL": "https://b.s3.amazonaws.com/runs/e/r1/job.json?X-Amz-Signature=1&b=2",
    "WHEEL_URL": "https://b.s3.amazonaws.com/w.whl?X-Amz-Signature=3",
    "WHEEL_NAME": "loom_bench-0.1.0-py3-none-any.whl",
    "WHEEL_SHA256": "c" * 64,
    "REQS_URL": "https://b.s3.amazonaws.com/requirements.txt?X-Amz-Signature=4",
    "REQS_SHA256": "d" * 64,
    "BENCH_CMD": ["job", "run"],
    "RESULT_URL": "https://b.s3.amazonaws.com/result.json?X-Amz-Signature=2",
    "GPU_CSV_URL": "",
    "SAMPLE_GPU": 0,
    "MODEL_CACHE_DIR": "",
    "MODEL_REVISION": "",
    "DATA_URL": "",
    "DATA_SHA256": "",
    "DATA_PATH": "",
    "PROC1_ENVIRON": "/proc/1/environ",
    "JOB_UID": 10001,
    "JOB_HOME": "/var/lib/loom/home",
    "PROC_ROOT": "/proc",
}
RENDERED = {
    "pod_start": POD_START_VARS,
    "start_engine": START_VARS,
    "stop_engine": {"ENGINE_PIDFILE": "/var/lib/loom/engine.pid", "STOP_TIMEOUT_S": 60},
    "run_job": JOB_VARS,
}


def render(name: str, **over: Any) -> str:
    return render_script(name, template_dir=DIR, **{**RENDERED[name], **over})


def template(name: str) -> str:
    from importlib.resources import files

    return (files("loom_bench.providers") / DIR / f"{name}.sh").read_text()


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


def proc1_file(path: Path, env: dict[str, str], *, drop: tuple[str, ...] = ()) -> Path:
    items = [(k, v) for k, v in env.items() if k not in drop]
    path.write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in items))
    return path


def setpriv_stub(bin_dir: Path, log: Path, proc1: Path) -> None:
    """Drops setpriv's options and runs the rest as the current user. It denies the
    job user PID 1's environ unless `$STUB_JOB_READS_PROC1` is 1 (simulating a
    kernel or setup that leaks it)."""
    stub(
        bin_dir,
        "setpriv",
        f'echo "setpriv $*" >>{shlex.quote(str(log))}\n'
        'opts=(); while [ "${1#--}" != "$1" ]; do opts+=("$1"); shift; done\n'
        f'if [ "${{STUB_JOB_READS_PROC1:-0}}" != 1 ]; then\n'
        f'  for a in "$@"; do [ "$a" = {shlex.quote(str(proc1))} ] && exit 1; done\n'
        "fi\n"
        'exec "$@"\n',
    )


# ---------------------------------------------------------------------------- rendering


def test_required_vars_match() -> None:
    for name, values in RENDERED.items():
        assert required_vars(name, template_dir=DIR) == set(values), name


def test_aws_templates_still_render_by_default() -> None:
    assert required_vars("stop_engine") == {"CONTAINER"}
    assert "docker rm -f" in render_script("stop_engine", CONTAINER="c")


@pytest.mark.parametrize("name", sorted(RENDERED))
def test_rendered_scripts_are_valid_bash(name: str) -> None:
    script = render(name)
    assert BASH is not None
    assert not re.search(r"^\s*set -[a-z]*x|xtrace", script, re.MULTILINE)
    subprocess.run([BASH, "-n"], input=script, text=True, check=True)
    assert "loom-stage" in script or name == "stop_engine"


def test_values_are_quoted_not_interpreted() -> None:
    hostile = 'x\'; echo pwned; $(id) `id` "q"'
    script = render("start_engine", SERVED_MODEL=hostile, ENGINE_CMD=[hostile, "b c"])
    header = script.split("\n\n", 1)[0]
    out = run_bash(
        header + '\nprintf "%s|" "$SERVED_MODEL" "${ENGINE_CMD[@]}"', env=dict(os.environ)
    ).stdout
    assert out == f"{hostile}|{hostile}|b c|"


def test_no_script_holds_aws_credentials_or_secret_placeholders() -> None:
    for name in RENDERED:
        script = render(name)
        assert "RUNPOD_SECRET" not in script
        assert "AWS_ACCESS_KEY" not in script and "AWS_SECRET" not in script
        assert "aws " not in script  # no AWS CLI anywhere in the pod
        assert not re.search(r"\$\{?RUNPOD_API_KEY", script), name  # never expanded in shell


# ---------------------------------------------------------------------------- pod_start


def test_pod_start_arms_the_watchdog_before_anything_can_fail() -> None:
    script = render("pod_start")
    body = script.split("\n\n", 1)[1]
    watchdog = body.index("loom_terminate ttl")
    assert watchdog < body.index("apt-get")
    assert watchdog < body.index("loom_setup()")
    assert "TTL_EPOCH=1790000000" in script
    # Absolute: a container restart re-runs this with the same epoch.
    assert "remaining=$((TTL_EPOCH - $(date +%s)))" in script
    assert "set +euo pipefail" in body


def test_pod_start_never_exits_and_never_stops_the_pod() -> None:
    body = template("pod_start")
    assert not re.search(r"^\s*exit\b", body, re.MULTILINE)
    assert re.search(r"while :; do\n  sleep infinity\ndone\n$", body)
    assert "podTerminate" in body
    assert "podStop" not in body and "/stop" not in body
    # Setup failure terminates the pod instead of leaving it billing.
    assert "loom_terminate setup_failed &" in body


def test_pod_start_sshd_is_key_only_and_env_free() -> None:
    body = template("pod_start")
    assert "env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin /usr/sbin/sshd -f" in body
    for line in [
        "PermitRootLogin prohibit-password",
        "AllowUsers root",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "AllowTcpForwarding no",
        "AllowAgentForwarding no",
        "PermitUserEnvironment no",
    ]:
        assert f"\n{line}\n" in body
    assert 'useradd --uid "$JOB_UID"' in body
    assert "--shell /usr/sbin/nologin" in body
    assert 'chmod 700 "$SSH_DIR" "$CTL_ROOT"' in body


def test_pod_start_fits_a_start_command() -> None:
    # The whole script is the pod's start command (v2 `cmd`); keep it small.
    assert len(render("pod_start").encode()) < 8192


def test_authorized_keys_filter(tmp_path: Path) -> None:
    body = template("pod_start")
    m = re.search(r"(  \{\n    printf.*?\n  \} \| grep -E '[^']+')", body, re.DOTALL)
    assert m is not None
    snippet = m.group(1).strip()
    good = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKE loom-bench"
    env = {
        **os.environ,
        "LOOM_SSH_PUBKEY": good,
        "PUBLIC_KEY": "garbage; rm -rf /\nssh-rsa AAAAB3Nza account",
        "AUTHORIZE_ACCOUNT_KEY": "1",
    }
    out = run_bash(snippet + "\n", env=env).stdout.splitlines()
    assert out == [good, "ssh-rsa AAAAB3Nza account"]
    env["AUTHORIZE_ACCOUNT_KEY"] = "0"
    assert run_bash(snippet + "\n", env=env).stdout.splitlines() == [good]


class _GraphqlHandler(BaseHTTPRequestHandler):
    seen: ClassVar[list[dict[str, Any]]] = []

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self.seen.append(
            {"auth": self.headers["Authorization"], "body": json.loads(self.rfile.read(length))}
        )
        payload = json.dumps({"data": {"podTerminate": None}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a: Any) -> None:
        return None


def test_in_pod_terminate_uses_the_pod_key_from_its_environment() -> None:
    body = template("pod_start")
    m = re.search(r"^TERMINATE_PY='(.*?)'$", body, re.MULTILINE | re.DOTALL)
    assert m is not None
    code = m.group(1)
    # A fresh list per run: `seen` is class state, shared by every run in this worker
    # (pytest-repeat's copies included).
    _GraphqlHandler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _GraphqlHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/graphql"
        env = {**os.environ, "RUNPOD_API_KEY": POD_KEY, "RUNPOD_POD_ID": "fakepod000001"}
        proc = subprocess.run(
            ["python3", "-c", code, url], env=env, capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "terminate requested"
        (req,) = _GraphqlHandler.seen
        assert req["auth"] == f"Bearer {POD_KEY}"
        assert "podTerminate" in req["body"]["query"]
        assert req["body"]["variables"] == {"podId": "fakepod000001"}
        missing = subprocess.run(
            ["python3", "-c", code, url],
            env={k: v for k, v in env.items() if k != "RUNPOD_API_KEY"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert missing.returncode != 0 and "missing" in missing.stderr
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------- start_engine


def engine_env_world(
    tmp_path: Path, *, token: str = TOKEN, drop: tuple[str, ...] = ()
) -> dict[str, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    scan = tmp_path / "scan"
    (scan / "hf").mkdir(parents=True)
    (scan / "hf" / "weights.bin").write_text(f"weights may embed anything {token}")
    (scan / "etc.conf").write_text("nothing secret\n")
    stages = tmp_path / "stages"
    stages.write_text("image_pulled 100.0\nsshd_ready 101.5\n")
    proc1 = proc1_file(
        tmp_path / "proc1_environ",
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LD_LIBRARY_PATH": "/usr/local/cuda/lib64",
            "CUDA_HOME": "/usr/local/cuda",
            "HF_TOKEN": token,
            "RUNPOD_API_KEY": POD_KEY,
            "RUNPOD_POD_ID": "fakepod000001",
            "RUNPOD_DC_ID": "EUR-IS-2",
            "PUBLIC_KEY": "ssh-ed25519 AAAA account",
            "LOOM_SSH_PUBKEY": "ssh-ed25519 AAAA runner",
            "MY_SERVICE_PASSWORD": "hunter2hunter2",
            "WANDB_API_KEY": "wandbwandbwandb",
        },
        drop=drop,
    )
    setpriv_stub(bin_dir, logs / "setpriv", proc1)
    stub(bin_dir, "setsid", 'exec "$@"\n')
    stub(
        bin_dir,
        "python3",
        f"env >{shlex.quote(str(logs / 'download_env'))}\n"
        f'echo "$*" >{shlex.quote(str(logs / "download_args"))}\n',
    )
    stub(bin_dir, "curl", "exit 0\n")
    stub(
        bin_dir,
        "nvidia-smi",
        'case "$*" in\n'
        "  *--query-gpu=name*)\n"
        '    echo "NVIDIA L40S"; [ -z "$STUB_TWO_GPUS" ] || echo "NVIDIA L40S" ;;\n'
        '  *--query-gpu=driver_version*) echo "580.159.03" ;;\n'
        '  "topo -m")\n'
        '    if [ -n "$STUB_TWO_GPUS" ]; then\n'
        "      printf '\\tGPU0\\tGPU1\\tNIC0\\tCPU Affinity\\n'\n"
        "      printf 'GPU0\\t X \\tSYS\\tPXB\\t0-31\\nGPU1\\tSYS\\t X \\tNODE\\t32-63\\n'\n"
        "    else\n"
        "      printf '\\tGPU0\\tNIC0\\tCPU Affinity\\nGPU0\\t X \\tPXB\\t0-31\\n'\n"
        "    fi ;;\n"
        '  "") echo "| NVIDIA-SMI 580.159.03  Driver Version: 580.159.03  CUDA Version: 13.0" ;;\n'
        "esac\n",
    )
    engine = stub(
        bin_dir,
        "fake-engine",
        f"env >{shlex.quote(str(logs / 'engine_env'))}\n"
        f'echo "$*" >{shlex.quote(str(logs / "engine_args"))}\n'
        "exec sleep 30\n",
    )
    launch = render_launch(load_registry().get("qwen3-8b"))
    argv = engine_process_argv(launch, host="127.0.0.1")
    values = {
        **START_VARS,
        "WEIGHTS_DIR": str(scan / "hf"),
        "LOG_DIR": str(tmp_path / "log"),
        "STAGE_FILE": str(stages),
        "ENGINE_CMD": [str(engine), *argv[1:]],
        "ENGINE_PIDFILE": str(tmp_path / "engine.pid"),
        "PROC1_ENVIRON": str(proc1),
        "JOB_HOME": str(tmp_path / "home"),
        "SCAN_DIRS": [str(scan), str(tmp_path / "does-not-exist")],
    }
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    return {
        "values": values,
        "env": env,
        "logs": logs,
        "scan": scan,
        "pidfile": values["ENGINE_PIDFILE"],
    }


def kill_engine(pidfile: str) -> None:
    with contextlib.suppress(FileNotFoundError, ProcessLookupError, ValueError):
        os.kill(int(Path(pidfile).read_text()), signal.SIGKILL)


def read_env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


def test_start_engine_keeps_secrets_from_the_engine_and_proves_isolation(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    for line in [
        "loom-stage image_pulled 100.0",
        "loom-stage sshd_ready 101.5",
        "loom-sys job_isolation ok",
        "loom-sys gpus NVIDIA L40S",
        "loom-sys gpu_count 1",
        "loom-sys driver_version 580.159.03",
        "loom-sys cuda_version 13.0",
        "loom-sys data_center EUR-IS-2",
        # Whether RunPod (v2) still injects what the TTL watchdog needs: flags, never values.
        "loom-sys runpod_pod_id_set 1",
        "loom-sys runpod_api_key_set 1",
        "loom-sys gpu_topology GPU0:X",
    ]:
        assert line in proc.stdout.splitlines()
    for name in ["weights_ready", "engine_started", "engine_healthy", "first_token"]:
        assert re.search(rf"^loom-stage {name} ", proc.stdout, re.MULTILINE)
    # Only the download child got the token, and nobody printed it.
    download = read_env(w["logs"] / "download_env")
    assert download["HF_TOKEN"] == TOKEN
    assert download["HF_HOME"] == w["values"]["WEIGHTS_DIR"]
    assert TOKEN not in proc.stdout + proc.stderr and POD_KEY not in proc.stdout + proc.stderr
    engine = read_env(w["logs"] / "engine_env")
    for secret in [
        "HF_TOKEN",
        "RUNPOD_API_KEY",
        "RUNPOD_POD_ID",
        "PUBLIC_KEY",
        "LOOM_SSH_PUBKEY",
        "MY_SERVICE_PASSWORD",
        "WANDB_API_KEY",
    ]:
        assert secret not in engine
    assert engine["LD_LIBRARY_PATH"] == "/usr/local/cuda/lib64"
    assert engine["CUDA_HOME"] == "/usr/local/cuda"
    assert engine["HF_HUB_OFFLINE"] == "1" and engine["TRANSFORMERS_OFFLINE"] == "1"
    assert engine["VLLM_LOGGING_LEVEL"] == "INFO"
    args = (w["logs"] / "engine_args").read_text()
    assert "--host 127.0.0.1 --port 8000" in args
    assert "0.0.0.0" not in args


def test_start_engine_reports_missing_runpod_variables_as_flags(tmp_path: Path) -> None:
    """Spec §6.1: `runpod_pod_id_set`/`runpod_api_key_set` are 0 when RunPod injected no
    RUNPOD_POD_ID/RUNPOD_API_KEY (the watchdog could not terminate the pod)."""
    w = engine_env_world(tmp_path, drop=("RUNPOD_POD_ID", "RUNPOD_API_KEY"))
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "loom-sys runpod_pod_id_set 0" in lines
    assert "loom-sys runpod_api_key_set 0" in lines
    assert POD_KEY not in proc.stdout + proc.stderr


def test_start_engine_records_the_gpu_topology_before_the_engine(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]),
            env={**w["env"], "STUB_TWO_GPUS": "1"},
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    # The NICs and CPU affinity columns are dropped; SYS marks a cross-socket pair.
    assert "loom-sys gpu_topology GPU0:X,SYS;GPU1:SYS,X" in lines
    assert "loom-sys gpu_count 2" in lines
    started = next(i for i, x in enumerate(lines) if x.startswith("loom-stage engine_started"))
    assert lines.index("loom-sys gpu_topology GPU0:X,SYS;GPU1:SYS,X") < started


def stalled_world(tmp_path: Path, engine_body: str, **values: Any) -> dict[str, Any]:
    w = engine_env_world(tmp_path)
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "curl", "exit 7\n")  # never healthy
    engine = stub(bin_dir, "fake-engine", engine_body)
    w["values"] = {**w["values"], "ENGINE_CMD": [str(engine)], **values}
    return w


def test_start_engine_fails_fast_when_the_engine_goes_silent(tmp_path: Path) -> None:
    # 874110b6: vLLM printed its NCCL line, then nothing until the 1800 s timeout.
    w = stalled_world(tmp_path, 'echo "vLLM is using nccl"\nexec sleep 60\n', ENGINE_STALL_S=3)
    t0 = time.monotonic()
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error engine stalled: no output for 3s before it was healthy" in proc.stderr
    assert "vLLM is using nccl" in proc.stderr  # the log tail comes with the error
    assert time.monotonic() - t0 < 30  # not the 1800 s ready timeout
    assert "loom-sys gpu_topology GPU0:X" in proc.stdout.splitlines()


def test_start_engine_output_resets_the_stall_clock(tmp_path: Path) -> None:
    # An engine that keeps logging is slow, not stalled: only the deadline stops it.
    w = stalled_world(
        tmp_path,
        "while :; do echo loading; sleep 1; done\n",
        ENGINE_STALL_S=3,
        READY_TIMEOUT_S=8,
    )
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error engine not healthy after 8s" in proc.stderr
    assert "stalled" not in proc.stderr


# bb8c6d53 (2026-12-04): a cold start went silent before the engine printed anything
# and polled for an hour until the pod's TTL watchdog terminated the pod (HostLost, no
# pod-side log kept). ENGINE_STALL_S guarded only the engine's own output; now every
# step of the start before health fails fast, with its log tail.


def download_python(bin_dir: Path, body: str) -> None:
    """A python3 for the weight steps (`python3 -c DOWNLOAD_PY repo rev ...`): logs a
    line to weights.log (its stdout), then runs `body` with $HF_HOME set."""
    stub(bin_dir, "python3", 'echo "Fetching 5 files for $3"\n' + body)


BLOBS = 'blobs="$HF_HOME/hub/models--Qwen--Qwen3-8B/blobs"; mkdir -p "$blobs"\n'
# The weights stall guard, shrunk for tests: under 256 KiB in 2 s is a stall.
FAST_GUARD: dict[str, Any] = {
    "WEIGHTS_STALL_S": 2,
    "WEIGHTS_MIN_PROGRESS_BYTES": 256 * 1024,
}


def attempts_python(bin_dir: Path, logs: Path, bodies: dict[int, str], default: str) -> None:
    """A python3 for the weights step that counts its attempts. Attempt n (from 1) appends
    `HF_HUB_DISABLE_XET=<value|unset>` to logs/attempts (its n-th line), saves its
    environment and argv as logs/env.<n> and logs/args.<n>, logs a line to weights.log (its
    stdout), makes the blobs directory ($blobs), then runs bodies[n] (else `default`).

    The append is the stub's first command and one write, and n is counted from it: the
    stall guard can kill an attempt at any point, and a count kept apart from the record
    (a counter file, then the line) let a stalled attempt that was killed between the two
    take its number and leave no line (flake-check, PR #139, 1 run in 20 under load)."""
    cases = "".join(f"  {n}) {body}\n  ;;\n" for n, body in bodies.items())
    at = shlex.quote(str(logs))
    stub(
        bin_dir,
        "python3",
        f'echo "HF_HUB_DISABLE_XET=${{HF_HUB_DISABLE_XET:-unset}}" >>{at}/attempts\n'
        f"n=$(( $(wc -l <{at}/attempts) ))\n"
        f'env >{at}/env."$n"\n'
        f'echo "$*" >{at}/args."$n"\n'
        'echo "Fetching 5 files for $3"\n'
        + BLOBS
        + 'case "$n" in\n'
        + cases
        + f"  *) {default} ;;\n"
        "esac\n",
    )


def attempts(logs: Path) -> list[str]:
    """`attempt <n> HF_HUB_DISABLE_XET=<value|unset>` for each attempt, in order."""
    path = logs / "attempts"
    lines = path.read_text().splitlines() if path.exists() else []
    return [f"attempt {n} {line}" for n, line in enumerate(lines, 1)]


def alive(pid: int) -> bool:
    """Whether `pid` runs (a zombie, killed and not yet reaped, does not)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


def test_start_engine_fails_fast_when_the_weight_download_stalls(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    # A download that writes nothing more and never returns (a dead connection).
    download_python(tmp_path / "bin", "exec sleep 120\n")
    values = {**w["values"], "WEIGHTS_STALL_S": 3, "WEIGHTS_RESTARTS": 0}
    t0 = time.monotonic()
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 67108864 bytes in 3s" in proc.stderr
    assert "after 0 restarts" not in proc.stderr
    assert "Fetching 5 files for Qwen/Qwen3-8B" in proc.stderr  # weights.log's tail
    assert "no restart left" in proc.stderr
    assert time.monotonic() - t0 < 30
    assert not (w["logs"] / "engine_args").exists()
    # What the host reported before the stall is kept for engine_start_failed.
    assert "loom-sys gpu_topology GPU0:X" in proc.stdout.splitlines()
    assert "weights_ready" not in proc.stdout
    assert TOKEN not in proc.stdout + proc.stderr


def test_start_engine_fails_fast_when_a_cached_weights_check_stalls(tmp_path: Path) -> None:
    # The offline check downloads nothing: a hang there is never restarted.
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, "exec sleep 120")
    values = {
        **w["values"],
        "WARM": 1,
        "FETCH_WEIGHTS": [],
        "CACHED_WEIGHTS": BF16,
        "WEIGHTS_STALL_S": 3,
    }
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error cached weights check stalled: under 67108864 bytes in 3s" in proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert not (w["logs"] / "engine_args").exists()


def test_a_slow_download_that_keeps_writing_blobs_is_not_stalled(tmp_path: Path) -> None:
    # With progress bars off, huggingface_hub logs nothing while a large file downloads:
    # the growing *.incomplete blob in the cache is the only sign of progress.
    w = engine_env_world(tmp_path)
    download_python(
        tmp_path / "bin",
        BLOBS + "for i in 1 2 3 4 5 6 7 8; do\n"
        '  head -c 65536 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n",
    )
    values = {**w["values"], "WEIGHTS_STALL_S": 3, "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)


# Smoke run 3 (2026-12-04, pod 7q9xg8xwplf4gc, EU-NL-1): 45 min into the cold start the
# download had written 3.85 GB of Qwen3-8B's ~16 GB, and its five *.incomplete blobs grew
# at 656 B/s in total (stuck connections). Any growth counted as progress, so the stall
# guard never fired: the start would have run to its deadline. Now under
# WEIGHTS_MIN_PROGRESS_BYTES in WEIGHTS_STALL_S is a stall, and a stalled download is
# killed and started again on fresh connections, WEIGHTS_RESTARTS times, before the start
# fails.


def test_a_trickling_download_is_a_stall(tmp_path: Path) -> None:
    # Bytes and log lines keep coming, far too slowly: still a stall.
    w = engine_env_world(tmp_path)
    download_python(
        tmp_path / "bin",
        BLOBS + "while :; do\n"
        '  head -c 100 /dev/urandom >>"$blobs/abc.incomplete"\n'
        '  echo "Error while downloading: timed out. Trying to resume download..."\n'
        "  sleep 0.2\n"
        "done\n",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 0}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 262144 bytes in 2s" in proc.stderr
    assert re.search(r"loom: weight download stalled: \d+ bytes in \ds \(\d+ B/s\)", proc.stderr)
    assert time.monotonic() - t0 < 30
    assert not (w["logs"] / "engine_args").exists()


def test_a_download_that_only_logs_is_stalled(tmp_path: Path) -> None:
    # Log lines are not progress: weights.log growing is not bytes landing.
    w = engine_env_world(tmp_path)
    download_python(tmp_path / "bin", 'while :; do echo "file $RANDOM"; sleep 0.5; done\n')
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 0}
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download stalled: under 262144 bytes in 2s" in proc.stderr


def test_a_stalled_download_restarts_and_then_completes(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    logs = w["logs"]
    # setsid's argv is what a process listing shows for the download's whole tree.
    stub(
        tmp_path / "bin",
        "setsid",
        f'echo "$*" >>{shlex.quote(str(logs / "setsid_args"))}\nexec "$@"\n',
    )
    attempts_python(
        tmp_path / "bin",
        logs,
        {
            # A partial blob, then a stuck connection.
            1: 'head -c 1000 /dev/urandom >"$blobs/abc.1a2b3c4d.incomplete"; exec sleep 120',
            # The restart finds the partial removed and downloads at speed.
            2: '[ -e "$blobs/abc.1a2b3c4d.incomplete" ] && echo partial-kept >&2;'
            ' head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)
    # The first attempt takes the image's default path; the restart the plain HTTP one.
    assert attempts(logs) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
    ]
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    assert "partial-kept" not in weights_log
    assert re.search(
        r"^loom: weight download stalled: \d+ bytes in \ds \(\d+ B/s\), \d+ bytes in the "
        r"weights cache; restart 1 of 3$",
        weights_log,
        re.MULTILINE,
    ), weights_log
    # Each attempt gets the token in its environment, and nowhere else; and hf_xet's
    # read timeout well under the stall window (its default is 300 s).
    for n in (1, 2):
        assert read_env(logs / f"env.{n}")["HF_TOKEN"] == TOKEN
        assert read_env(logs / f"env.{n}")["HF_XET_CLIENT_READ_TIMEOUT"] == "30s"
        assert TOKEN not in (logs / f"args.{n}").read_text()
    assert TOKEN not in (logs / "setsid_args").read_text()
    assert TOKEN not in weights_log + proc.stdout + proc.stderr
    assert "HF_TOKEN" not in read_env(logs / "engine_env")


def test_a_download_still_stalled_after_its_restarts_fails_with_its_log(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, "exec sleep 120")
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 2}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert (
        "loom-error weight download stalled: under 262144 bytes in 2s after 2 restarts"
        in proc.stderr
    )
    for line in ("restart 1 of 2", "restart 2 of 2", "no restart left", "Fetching 5 files"):
        assert line in proc.stderr, line  # weights.log's tail
    assert len(attempts(w["logs"])) == 3
    assert time.monotonic() - t0 < 30
    assert not (w["logs"] / "engine_args").exists()
    assert TOKEN not in proc.stdout + proc.stderr


# An attempt that exits non-zero is restarted too: hf_xet gives up after its own
# retries, and on the HTTP path huggingface_hub gives up on a connection that delivers
# nothing after about 66 s (six 10 s reads, 1 s apart), inside the stall window, so a
# dead connection there exits instead of stalling. Attempts alternate the xet and HTTP
# transports, so a fault in one is retried on the other.


def test_a_failed_attempt_is_restarted_on_the_other_transport(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {
            1: 'head -c 1000 /dev/urandom >"$blobs/abc.1a2b3c4d.incomplete";'
            ' echo "RuntimeError: Data processing error: CAS service error" >&2; exit 1',
            2: '[ -e "$blobs/abc.1a2b3c4d.incomplete" ] && echo partial-kept >&2;'
            ' head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)
    assert attempts(w["logs"]) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
    ]
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    assert "partial-kept" not in weights_log
    assert "loom: weight download failed (exit 1); restart 1 of 3\n" in weights_log
    assert "CAS service error" in weights_log
    assert TOKEN not in weights_log + proc.stdout + proc.stderr


def test_restarts_alternate_the_two_transports(tmp_path: Path) -> None:
    # Stalls and failures both count against WEIGHTS_RESTARTS; each restart takes the
    # transport the one before did not.
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {
            1: "exit 1",
            2: "exec sleep 120",
            3: "exit 1",
            4: 'head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert attempts(w["logs"]) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
        "attempt 3 HF_HUB_DISABLE_XET=unset",
        "attempt 4 HF_HUB_DISABLE_XET=1",
    ]
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    for line in (
        "failed (exit 1); restart 1 of 3",
        "restart 2 of 3",
        "failed (exit 1); restart 3 of 3",
    ):
        assert line in weights_log, line
    for n in (1, 2, 3, 4):
        assert read_env(w["logs"] / f"env.{n}")["HF_XET_CLIENT_READ_TIMEOUT"] == "30s"


def test_a_download_that_keeps_failing_fails_after_its_restarts(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {},
        'echo "httpx.ReadTimeout: The read operation timed out"; exit 1',
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 2}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download failed" in proc.stderr
    for line in (
        "failed (exit 1); restart 1 of 2",
        "failed (exit 1); restart 2 of 2",
        "failed (exit 1); no restart left",
        "httpx.ReadTimeout",
    ):
        assert line in proc.stderr, line  # weights.log's tail
    assert len(attempts(w["logs"])) == 3
    assert time.monotonic() - t0 < 30
    assert not (w["logs"] / "engine_args").exists()


def test_a_download_failing_for_good_is_not_restarted(tmp_path: Path) -> None:
    # DOWNLOAD_PY exits 3 on an error no restart fixes (HTTP 401, 403 or 404; no
    # huggingface_hub): the start fails at once.
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {1: 'echo "RevisionNotFoundError: 404 Client Error"; exit 3'},
        'head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 3}
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download failed" in proc.stderr
    assert "RevisionNotFoundError: 404 Client Error" in proc.stderr
    assert "loom: weight download failed (exit 3); not restarted" in proc.stderr
    assert len(attempts(w["logs"])) == 1


def test_a_restart_after_a_failure_pauses_first(tmp_path: Path) -> None:
    # A twelfth of the stall window (10 s on a pod), so a short outage that fails each
    # attempt at once does not use up every restart in a second.
    w = engine_env_world(tmp_path)
    stamps = w["logs"] / "stamps"
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {
            1: f"date +%s.%N >>{shlex.quote(str(stamps))}; exit 1",
            2: f"date +%s.%N >>{shlex.quote(str(stamps))};"
            ' head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_STALL_S": 24, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    first, second = (float(s) for s in stamps.read_text().split())
    assert second - first >= 2


def real_download_python(bin_dir: Path, fake_hub: Path, logs: Path, outcomes: list[str]) -> None:
    """The image's python3 as this test's own Python running the real DOWNLOAD_PY, with a
    fake huggingface_hub (in `fake_hub`) ahead of the real one: call n of its
    snapshot_download raises an HfHubHTTPError with status outcomes[n - 1] ("ok":
    returns; "noimport": the package has no snapshot_download at all). Each call
    appends its outcome to logs/hub_calls."""
    pkg = fake_hub / "huggingface_hub"
    pkg.mkdir(parents=True)
    calls, count = logs / "hub_calls", logs / "hub_count"
    if outcomes == ["noimport"]:
        (pkg / "__init__.py").write_text("")
    else:
        (pkg / "__init__.py").write_text(
            "from pathlib import Path\n"
            "class _Response:\n"
            "    def __init__(self, status_code):\n"
            "        self.status_code = status_code\n"
            "class HfHubHTTPError(OSError):\n"
            "    def __init__(self, message, status_code):\n"
            "        super().__init__(message)\n"
            "        self.response = _Response(status_code)\n"
            "def snapshot_download(repo_id, revision, ignore_patterns):\n"
            f"    count = Path({str(count)!r})\n"
            "    n = int(count.read_text()) + 1 if count.exists() else 1\n"
            "    count.write_text(str(n))\n"
            f"    outcome = {outcomes!r}[n - 1]\n"
            f"    with open({str(calls)!r}, 'a') as f:\n"
            "        f.write(outcome + '\\n')\n"
            "    if outcome != 'ok':\n"
            "        raise HfHubHTTPError(f'{outcome} Client Error for {repo_id}', int(outcome))\n"
        )
    stub(
        bin_dir,
        "python3",
        f"export PYTHONPATH={shlex.quote(str(fake_hub))}\n"
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )


@pytest.mark.parametrize(
    ("outcomes", "rc", "calls", "says"),
    [
        (["503", "ok"], 0, ["503", "ok"], "503 Client Error"),
        (["404"], 1, ["404"], "HTTP 404: not a transient error"),
        (["401"], 1, ["401"], "HTTP 401: not a transient error"),
        (["noimport"], 1, [], "no huggingface_hub: not a transient error"),
    ],
)
def test_download_py_tells_a_lasting_error_from_a_passing_one(
    tmp_path: Path, outcomes: list[str], rc: int, calls: list[str], says: str
) -> None:
    w = engine_env_world(tmp_path)
    real_download_python(tmp_path / "bin", tmp_path / "fake_hub", w["logs"], outcomes)
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_STALL_S": 12, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == rc, proc.stderr
    hub_calls = w["logs"] / "hub_calls"
    assert (hub_calls.read_text().split() if hub_calls.exists() else []) == calls
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    assert says in weights_log, weights_log
    if rc:
        assert "loom: weight download failed (exit 3); not restarted" in weights_log
    else:
        assert "loom: weight download failed (exit 1); restart 1 of 3" in weights_log
    assert TOKEN not in weights_log + proc.stdout + proc.stderr


def test_download_py_logs_hf_xets_read_timeout(tmp_path: Path) -> None:
    # The first weights.log line shows the read timeout hf_xet actually took from
    # HF_XET_CLIENT_READ_TIMEOUT (it needs the unit: a bare "30" is ignored).
    hf_xet = pytest.importorskip("hf_xet")
    if not hasattr(hf_xet, "XetConfig"):
        pytest.skip("this hf_xet has no XetConfig")
    w = engine_env_world(tmp_path)
    real_download_python(tmp_path / "bin", tmp_path / "fake_hub", w["logs"], ["ok"])
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    assert re.search(
        r"^loom: huggingface_hub \S+, hf_xet \S+, HF_HUB_DISABLE_XET=unset, "
        r"hf_xet read timeout 0:00:30$",
        weights_log,
        re.MULTILINE,
    ), weights_log


def test_a_steady_download_is_never_restarted(tmp_path: Path) -> None:
    # A healthy download (a 70B's shards) must never be killed: 512 KiB/s against a
    # guard of 256 KiB in 3 s, for longer than two stall windows.
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {
            1: "for i in $(seq 32); do head -c 131072 /dev/urandom >>"
            '"$blobs/abc.incomplete"; sleep 0.25; done; exit 0'
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_STALL_S": 3, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert "stalled" not in (tmp_path / "log" / "weights.log").read_text()


@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs util-linux setsid")
def test_a_restart_kills_the_whole_download(tmp_path: Path) -> None:
    # The download runs in its own process group (setsid): a stall kills every process
    # in it, so a stuck child cannot keep writing next to the restarted download.
    w = engine_env_world(tmp_path)
    real_setsid = shutil.which("setsid", path="/usr/bin:/bin")
    assert real_setsid is not None
    stub(tmp_path / "bin", "setsid", f'exec {real_setsid} "$@"\n')
    child = w["logs"] / "child.pid"
    attempts_python(
        tmp_path / "bin",
        w["logs"],
        {
            1: '(while :; do head -c 100 /dev/urandom >>"$blobs/abc.incomplete"; sleep 0.2;'
            f" done) & echo $! >{shlex.quote(str(child))}; wait",
            2: 'head -c 524288 /dev/urandom >"$blobs/abc"; exit 0',
        },
        "exit 3",
    )
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 3}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w["logs"])) == 2
    assert not alive(int(child.read_text()))


def test_the_starts_deadline_wins_over_restarts(tmp_path: Path) -> None:
    # Restarts left, but the start's deadline (the runner sets it from the pod's TTL)
    # comes first: it fails the start with the log tail, restarts and all.
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, "exec sleep 120")
    values = {**w["values"], **FAST_GUARD, "WEIGHTS_RESTARTS": 10, "START_TIMEOUT_S": 7}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download not done within the start's 7s" in proc.stderr
    assert "restart 1 of 10" in proc.stderr
    assert "stalled: under" not in proc.stderr
    assert time.monotonic() - t0 < 30


def test_a_download_past_the_starts_deadline_fails_with_its_log(tmp_path: Path) -> None:
    # Progressing, but not done before the pod's TTL: the start's own deadline (the
    # runner sets it from the TTL) fails it with the log tail, before the runner's
    # timeout or the TTL watchdog ends it with nothing.
    w = engine_env_world(tmp_path)
    download_python(
        tmp_path / "bin",
        BLOBS + "while :; do\n"
        '  echo still going; head -c 131072 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n",
    )
    values = {
        **w["values"],
        "WEIGHTS_STALL_S": 3,
        "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024,
        "START_TIMEOUT_S": 8,
    }
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error weight download not done within the start's 8s" in proc.stderr
    assert "still going" in proc.stderr
    assert "stalled" not in proc.stderr
    assert time.monotonic() - t0 < 30


# Smoke run 4 (2026-12-04, 56630e3b, EU-NL-1): a steady ~6 MB/s, far above the stall
# guard's floor, took 46 min for Qwen3-8B's 16 GB and the run hit its TTL. With the
# weights' size known (WEIGHTS_EXPECTED_BYTES, from the registry), a download that cannot
# finish WEIGHTS_ENGINE_ALLOWANCE_S before the start's deadline at its measured rate, or
# that is slower than the run's floor (WEIGHTS_MIN_BYTES_PER_S), judged from its second
# window on, is restarted once on the other transport, then fails the start at once with
# the rates and the bytes. The pool manager's serve_engine has the same wait_weights; its
# tests cover more cases (services/poolmgr/tests/test_poolmgr_scripts_serve_engine.py).

MiB = 1024 * 1024
# The check shrunk for tests: windows of 2 s (FAST_GUARD's stall window), 128 MiB of
# weights, a 40 s start, 2 s kept for the engine. 128 MiB in 38 s needs ~3.4 MiB/s.
SLOW_CHECK: dict[str, Any] = {
    **FAST_GUARD,
    "WEIGHTS_EXPECTED_BYTES": 128 * MiB,
    "WEIGHTS_ENGINE_ALLOWANCE_S": 2,
    "START_TIMEOUT_S": 40,
}
# 512 KiB/s, forever: twice the stall guard's floor, and under a sixth of what is needed.
SLOW = 'while :; do head -c 131072 /dev/zero >>"$blobs/abc.incomplete"; sleep 0.25; done'
# 32 MiB/s (a sparse file grown 8 MiB at a time) to the whole 128 MiB in about 4 s.
FAST = (
    'for i in $(seq 16); do truncate -s +8M "$blobs/abc.incomplete"; sleep 0.25; done;'
    ' mv "$blobs/abc.incomplete" "$blobs/abc"; exit 0'
)


def run_start(
    w: dict[str, Any], timeout: float = 60, **over: Any
) -> subprocess.CompletedProcess[str]:
    try:
        return run_bash(
            render_script("start_engine", template_dir=DIR, **{**w["values"], **over}),
            env=w["env"],
            timeout=timeout,
        )
    finally:
        kill_engine(w["pidfile"])


def test_a_download_too_slow_for_the_start_restarts_once_then_fails(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, SLOW)
    t0 = time.monotonic()
    proc = run_start(w, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 1
    m = re.search(
        r"^loom-error weight download too slow: (\d+) B/s, needs (\d+) B/s to finish 2s "
        r"before the start's deadline; (\d+) of 134217728 bytes done; after a too-slow "
        r"restart$",
        proc.stderr,
        re.MULTILINE,
    )
    assert m, proc.stderr
    rate, needed, done = (int(x) for x in m.groups())
    assert 0 < rate < needed and 0 < done < 128 * MiB
    assert attempts(w["logs"]) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
    ]
    weights_log = (tmp_path / "log" / "weights.log").read_text()
    assert re.search(r"too slow: .* bytes done; restart 1 of 3$", weights_log, re.MULTILINE)
    assert "bytes done; after a too-slow restart" in weights_log
    assert time.monotonic() - t0 < 25  # two windows on each attempt, not the start's 40 s
    assert not (w["logs"] / "engine_args").exists()
    assert TOKEN not in weights_log + proc.stdout + proc.stderr


def test_a_too_slow_download_fast_enough_after_its_restart_completes(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {1: SLOW, 2: FAST}, "exit 3")
    proc = run_start(w, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)
    assert len(attempts(w["logs"])) == 2
    assert (tmp_path / "log" / "weights.log").read_text().count("too slow") == 1


def test_a_download_fast_enough_is_never_restarted(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {1: FAST}, "exit 3")
    proc = run_start(w, **SLOW_CHECK, WEIGHTS_RESTARTS=3)
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert "too slow" not in (tmp_path / "log" / "weights.log").read_text()


def test_a_download_under_the_runs_floor_restarts_once_then_fails(tmp_path: Path) -> None:
    # 512 KiB/s would fetch these 12 MiB in time for the start's deadline, but the run
    # (the FP8 smoke: a warm fetch and its jobs come after this start) sets a 1 MiB/s
    # floor: one restart on the other transport, then the start fails with both rates.
    # The 90 s start keeps the deadline's need (~200 KiB/s at the second verdict) far
    # under the fake's rate, so a slowed fake under CI's load still fails on the floor
    # alone (with a 40 s start the need was ~512 KiB/s, and a loaded run failed on it).
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, SLOW)
    proc = run_start(
        w,
        timeout=100,
        **{
            **SLOW_CHECK,
            "WEIGHTS_EXPECTED_BYTES": 12 * MiB,
            "WEIGHTS_MIN_BYTES_PER_S": MiB,
            "START_TIMEOUT_S": 90,
        },
    )
    assert proc.returncode == 1
    m = re.search(
        r"^loom-error weight download too slow: (\d+) B/s, under the run's floor of 1048576 "
        r"B/s; (\d+) of 12582912 bytes done; after a too-slow restart$",
        proc.stderr,
        re.MULTILINE,
    )
    assert m, proc.stderr
    assert 0 < int(m.group(1)) < MiB
    assert attempts(w["logs"]) == [
        "attempt 1 HF_HUB_DISABLE_XET=unset",
        "attempt 2 HF_HUB_DISABLE_XET=1",
    ]


def test_a_download_over_the_runs_floor_is_not_restarted(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {1: FAST}, "exit 3")
    proc = run_start(w, **SLOW_CHECK, WEIGHTS_MIN_BYTES_PER_S=MiB)
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w["logs"])) == 1


def test_too_slow_with_no_time_for_a_restart_fails_at_once(tmp_path: Path) -> None:
    # The first verdict comes with under a window to the deadline less the 8 s kept for
    # the engine: no restart, which could neither fetch the partial files again in time
    # nor be judged; the start fails at once with the rate, not later at the deadline.
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, SLOW)
    proc = run_start(w, **{**SLOW_CHECK, "WEIGHTS_ENGINE_ALLOWANCE_S": 8, "START_TIMEOUT_S": 13})
    assert proc.returncode == 1
    assert re.search(
        r"^loom-error weight download too slow: \d+ B/s, .*; \d+ of 134217728 bytes done; "
        r"too late for a restart$",
        proc.stderr,
        re.MULTILINE,
    ), proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert "not done within" not in proc.stderr


def test_a_cache_that_shrank_keeps_the_attempts_average(tmp_path: Path) -> None:
    # A burst, a side file removed in the second window (no verdict), then a lull that
    # alone reads too slow: the attempt's average, its base moved down by the drop, says
    # the download finishes in time, and it does.
    w = engine_env_world(tmp_path)
    attempts_python(
        tmp_path / "bin",
        w["logs"],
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
    proc = run_start(
        w, **{**SLOW_CHECK, "WEIGHTS_STALL_S": 3, "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024}
    )
    assert proc.returncode == 0, proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert "too slow" not in (tmp_path / "log" / "weights.log").read_text()


def test_with_the_weights_size_unknown_the_check_is_off(tmp_path: Path) -> None:
    # WEIGHTS_EXPECTED_BYTES 0: the slow download runs to the start's deadline, whose
    # error now says how far it got.
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, SLOW)
    proc = run_start(w, **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 0, "START_TIMEOUT_S": 8})
    assert proc.returncode == 1
    assert re.search(
        r"^loom-error weight download not done within the start's 8s: \d+ bytes in the "
        r"weights cache, \d+ B/s over the last \d+s$",
        proc.stderr,
        re.MULTILINE,
    ), proc.stderr
    assert len(attempts(w["logs"])) == 1
    assert "too slow" not in proc.stderr


def test_the_deadline_error_says_the_bytes_done_and_the_rate(tmp_path: Path) -> None:
    # A download already past its expected size is never too slow (nothing left): only
    # the deadline ends this one, and its error names the bytes done against the size.
    w = engine_env_world(tmp_path)
    attempts_python(tmp_path / "bin", w["logs"], {}, SLOW)
    proc = run_start(
        w, **{**SLOW_CHECK, "WEIGHTS_EXPECTED_BYTES": 256 * 1024, "START_TIMEOUT_S": 8}
    )
    assert proc.returncode == 1
    m = re.search(
        r"^loom-error weight download not done within the start's 8s: (\d+) of 262144 "
        r"bytes done, (\d+) B/s over the last \d+s$",
        proc.stderr,
        re.MULTILINE,
    )
    assert m, proc.stderr
    assert int(m.group(1)) > MiB and int(m.group(2)) > 128 * 1024
    assert "too slow" not in proc.stderr


def test_the_starts_deadline_also_bounds_the_health_wait(tmp_path: Path) -> None:
    w = stalled_world(
        tmp_path,
        "while :; do echo loading; sleep 1; done\n",
        ENGINE_STALL_S=3,
        READY_TIMEOUT_S=600,
        START_TIMEOUT_S=10,
    )
    t0 = time.monotonic()
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]),
            env=w["env"],
            timeout=40,
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error engine not healthy within the start's 10s" in proc.stderr
    assert "loading" in proc.stderr
    assert time.monotonic() - t0 < 30


def test_start_engine_fails_fast_when_nvidia_smi_hangs(tmp_path: Path) -> None:
    # A GPU or driver in a bad state can leave nvidia-smi blocked in the kernel, where
    # not even SIGKILL ends it: the start must not wait on it.
    w = engine_env_world(tmp_path)
    stub(tmp_path / "bin", "nvidia-smi", "exec sleep 120\n")
    values = {**w["values"], "SMI_TIMEOUT_S": 2}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error nvidia-smi --query-gpu=name" in proc.stderr
    assert "did not answer within 2s" in proc.stderr
    assert time.monotonic() - t0 < 30
    assert not (w["logs"] / "download_env").exists()


def test_start_engine_reports_a_failing_nvidia_smi(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    stub(
        tmp_path / "bin",
        "nvidia-smi",
        'echo "Unable to determine the device handle for GPU0: Unknown Error" >&2\nexit 15\n',
    )
    proc = run_bash(render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"])
    assert proc.returncode == 1
    assert "loom-error nvidia-smi --query-gpu=name --format=csv,noheader failed" in proc.stderr
    assert "Unable to determine the device handle" in proc.stderr


def test_the_starts_deadline_also_bounds_an_nvidia_smi_call(tmp_path: Path) -> None:
    # A start the pod's TTL leaves short (its deadline under SMI_TIMEOUT_S): a hung
    # nvidia-smi fails it at the start's deadline, before the runner's timeout kills
    # the script with nothing to say.
    w = engine_env_world(tmp_path)
    stub(tmp_path / "bin", "nvidia-smi", "exec sleep 120\n")
    values = {**w["values"], "SMI_TIMEOUT_S": 120, "START_TIMEOUT_S": 3}
    t0 = time.monotonic()
    proc = run_bash(
        render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
    )
    assert proc.returncode == 1
    assert "loom-error nvidia-smi --query-gpu=name" in proc.stderr
    assert "not done within the start's 3s" in proc.stderr
    assert time.monotonic() - t0 < 20


def completion_world(tmp_path: Path, **values: Any) -> dict[str, Any]:
    """An engine that turns healthy at once, then never answers its first completion
    (an engine wedged after /health): curl sleeps out its --max-time (recorded in
    logs/completion_max_time) and exits 28, as curl does on a timeout."""
    w = engine_env_world(tmp_path)
    bin_dir = tmp_path / "bin"
    stub(
        bin_dir,
        "curl",
        'case "$*" in *"/v1/completions"*) ;; *) exit 0 ;; esac\n'
        "m=\n"
        'while [ $# -gt 0 ]; do [ "$1" = --max-time ] && m=$2; shift; done\n'
        f'echo "$m" >{shlex.quote(str(w["logs"] / "completion_max_time"))}\n'
        'sleep "${m:-120}"\n'
        "exit 28\n",
    )
    engine = stub(bin_dir, "fake-engine", 'echo "engine wedged after health"\nexec sleep 60\n')
    w["values"] = {**w["values"], "ENGINE_CMD": [str(engine)], **values}
    return w


def test_the_starts_deadline_also_bounds_the_first_completion(tmp_path: Path) -> None:
    # Healthy just before the start's deadline, then the first completion hangs: it
    # fails at the deadline with engine.log's tail, not ENGINE_STALL_S later, after
    # the runner's timeout has killed the script with no log.
    w = completion_world(tmp_path, ENGINE_STALL_S=600, START_TIMEOUT_S=5)
    t0 = time.monotonic()
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]),
            env=w["env"],
            timeout=40,
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error first completion not done within the start's 5s" in proc.stderr
    assert "engine wedged after health" in proc.stderr  # engine.log's tail
    assert 1 <= int((w["logs"] / "completion_max_time").read_text()) <= 5
    assert time.monotonic() - t0 < 20
    assert re.search(r"^loom-stage engine_healthy ", proc.stdout, re.MULTILINE)
    assert "first_token" not in proc.stdout


def test_a_first_completion_that_does_not_answer_fails_after_the_stall_window(
    tmp_path: Path,
) -> None:
    w = completion_world(tmp_path, ENGINE_STALL_S=2)
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]),
            env=w["env"],
            timeout=40,
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error first completion did not answer within 2s" in proc.stderr
    assert "engine wedged after health" in proc.stderr
    assert (w["logs"] / "completion_max_time").read_text().strip() == "2"


def test_a_first_completion_the_engine_refuses_fails_with_its_log(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    stub(
        tmp_path / "bin",
        "curl",
        'case "$*" in *"/v1/completions"*) echo "curl: (22) 500" >&2; exit 22 ;; esac\nexit 0\n',
    )
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error first completion failed" in proc.stderr


def keeps_size_preallocation(path: Path) -> bool:
    """Whether this filesystem lets `fallocate --keep-size` reserve blocks past a file's
    end (as XFS's speculative preallocation does on its own)."""
    if shutil.which("fallocate") is None:
        return False
    path.touch()  # --keep-size does not create the file
    done = subprocess.run(["fallocate", "-n", "-l", "1M", str(path)], capture_output=True)
    st = path.stat()
    return done.returncode == 0 and st.st_size == 0 and st.st_blocks >= 2048


def test_a_download_into_preallocated_space_is_not_stalled(tmp_path: Path) -> None:
    # XFS reserves blocks well past a growing file's end (up to GiBs), so a blob's
    # allocated size (du -sk) can stay flat for minutes while bytes land in it: the
    # bytes written count as progress, not only the blocks allocated.
    if not keeps_size_preallocation(tmp_path / "probe"):
        pytest.skip("this filesystem cannot preallocate past a file's end")
    w = engine_env_world(tmp_path)
    download_python(
        tmp_path / "bin",
        BLOBS + ': >"$blobs/abc.incomplete"; fallocate -n -l 8M "$blobs/abc.incomplete"\n'
        "for i in 1 2 3 4 5 6 7 8; do\n"
        '  head -c 65536 /dev/urandom >>"$blobs/abc.incomplete"; sleep 1\n'
        "done\n",
    )
    values = {**w["values"], "WEIGHTS_STALL_S": 3, "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024}
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)


def test_a_download_into_a_file_sized_up_front_is_not_stalled(tmp_path: Path) -> None:
    # The other way round: a downloader that sizes its file first and fills it in place
    # leaves the bytes written (du -sb) flat while the blocks allocated grow.
    w = engine_env_world(tmp_path)
    download_python(
        tmp_path / "bin",
        BLOBS + 'truncate -s 8M "$blobs/abc.incomplete"\n'
        "for i in 0 1 2 3 4 5 6 7; do\n"
        '  dd if=/dev/urandom of="$blobs/abc.incomplete" bs=64K count=1 seek="$i" '
        "conv=notrunc status=none; sleep 1\n"
        "done\n",
    )
    values = {
        **w["values"],
        "ENGINE_STALL_S": 3,
        "WEIGHTS_STALL_S": 3,
        "WEIGHTS_MIN_PROGRESS_BYTES": 128 * 1024,
    }
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **values), env=w["env"], timeout=40
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)


def test_start_engine_fails_when_the_job_user_can_read_proc1(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]),
            env={**w["env"], "STUB_JOB_READS_PROC1": "1"},
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error job user can read" in proc.stderr
    assert "job_isolation ok" not in proc.stdout


def test_start_engine_fails_on_a_stored_secret(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    (w["scan"] / "leak.env").write_text(f"export HF_TOKEN={TOKEN}\n")
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert "loom-error a secret value is stored under" in proc.stderr
    assert TOKEN not in proc.stderr


def test_start_engine_refuses_an_unsubstituted_secret(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path, token="{{ RUNPOD_SECRET_hf_token }}")
    proc = run_bash(render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"])
    assert proc.returncode == 1
    assert "was not substituted" in proc.stderr
    assert not (w["logs"] / "engine_args").exists()


def test_warm_start_on_held_weights_downloads_nothing_and_needs_no_token(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    values = {
        **w["values"],
        "WARM": 1,
        "FETCH_WEIGHTS": [],
        "CACHED_WEIGHTS": ["Qwen/Qwen3-8B", "b" * 40],
    }
    try:
        proc = run_bash(render_script("start_engine", template_dir=DIR, **values), env=w["env"])
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    download = read_env(w["logs"] / "download_env")
    assert "HF_TOKEN" not in download
    assert download["HF_HUB_OFFLINE"] == "1"
    assert "loom-stage sshd_ready" not in proc.stdout


def hf_cache_python(bin_dir: Path, log: Path) -> None:
    """A python3 that runs DOWNLOAD_PY against a fake HF cache under $HF_HOME, as
    huggingface_hub would: online (a token in its environment) it creates each pinned
    snapshot; with HF_HUB_OFFLINE=1 it fails on a snapshot that is not there. Each call
    appends `<online|offline> <repo> <revision> ...` to `log`."""
    stub(
        bin_dir,
        "python3",
        "shift 2  # -c DOWNLOAD_PY\n"
        'mode=online; [ "${HF_HUB_OFFLINE:-0}" = 1 ] && mode=offline\n'
        f'echo "$mode $*" >>{shlex.quote(str(log))}\n'
        "while [ $# -gt 0 ]; do\n"
        '  snap="$HF_HOME/hub/models--${1/\\//--}/snapshots/$2"\n'
        '  if [ "$mode" = offline ]; then\n'
        '    [ -d "$snap" ] || { echo "OfflineModeIsEnabled: $1@$2" >&2; exit 1; }\n'
        "  else\n"
        '    [ -n "${HF_TOKEN:-}" ] || { echo "no token" >&2; exit 1; }\n'
        '    mkdir -p "$snap"\n'
        "  fi\n"
        "  shift 2\n"
        "done\n",
    )


BF16 = ["Qwen/Qwen3-8B", "b" * 40]
FP8 = ["RedHatAI/Qwen3-8B-FP8-dynamic", "0" * 40]


def test_a_cold_then_warm_start_onto_another_checkpoint_downloads_it(tmp_path: Path) -> None:
    # runpod-smoke-h100 (4e50b5a5): the warm restart onto the FP8 cell checked its
    # checkpoint offline only and failed "weights for RedHatAI/Qwen3-8B-FP8-dynamic ...
    # are not cached". On one pod's cache: BF16 cold, FP8 warm (downloaded with the
    # token), then BF16 again (held: offline only).
    w = engine_env_world(tmp_path)
    log = tmp_path / "hf_calls"
    hf_cache_python(tmp_path / "bin", log)
    starts = [
        {"WARM": 0, "FETCH_WEIGHTS": BF16, "CACHED_WEIGHTS": []},
        {"WARM": 1, "FETCH_WEIGHTS": FP8, "CACHED_WEIGHTS": []},
        {"WARM": 1, "FETCH_WEIGHTS": [], "CACHED_WEIGHTS": BF16},
    ]
    for over in starts:
        try:
            proc = run_bash(
                render_script("start_engine", template_dir=DIR, **{**w["values"], **over}),
                env=w["env"],
            )
        finally:
            kill_engine(w["pidfile"])
        assert proc.returncode == 0, proc.stderr
        assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)
    assert log.read_text().splitlines() == [
        "online " + " ".join(BF16),
        "online " + " ".join(FP8),
        "offline " + " ".join(BF16),
    ]


def test_a_warm_start_whose_weights_are_not_held_fails_before_the_engine(tmp_path: Path) -> None:
    # What the smoke hit: the FP8 checkpoint offered as cached when no start downloaded it.
    w = engine_env_world(tmp_path)
    hf_cache_python(tmp_path / "bin", tmp_path / "hf_calls")
    values = {**w["values"], "WARM": 1, "FETCH_WEIGHTS": [], "CACHED_WEIGHTS": FP8}
    try:
        proc = run_bash(render_script("start_engine", template_dir=DIR, **values), env=w["env"])
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 1
    assert f"weights for {' '.join(FP8)} are not cached" in proc.stderr
    assert not (w["logs"] / "engine_args").exists()


def with_proc1_path(w: dict[str, Any], path: str) -> None:
    """Rewrite PATH in the world's fake /proc/1/environ."""
    proc1 = Path(w["values"]["PROC1_ENVIRON"])
    entries = [kv for kv in proc1.read_bytes().split(b"\0") if kv]
    env = dict(kv.decode().split("=", 1) for kv in entries)
    proc1_file(proc1, {**env, "PATH": path})


def test_start_engine_downloads_with_the_images_python(tmp_path: Path) -> None:
    # SGLang's Python is a venv on the image's PATH (/opt/sglang/bin). The SSH session's
    # default PATH misses it and finds a system python3 without huggingface_hub, which
    # is how the 2026-10-06 smoke test failed.
    w = engine_env_world(tmp_path)
    bin_dir = tmp_path / "bin"
    venv_bin = tmp_path / "opt-sglang-bin"
    venv_bin.mkdir()
    (bin_dir / "python3").rename(venv_bin / "python3")
    stub(
        bin_dir,
        "python3",
        "echo \"ModuleNotFoundError: No module named 'huggingface_hub'\" >&2\nexit 1\n",
    )
    with_proc1_path(w, f"{venv_bin}:{bin_dir}:/usr/bin:/bin")
    try:
        proc = run_bash(
            render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"]
        )
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    assert read_env(w["logs"] / "download_env")["HF_TOKEN"] == TOKEN
    assert re.search(r"^loom-stage weights_ready ", proc.stdout, re.MULTILINE)


def test_start_engine_downloads_a_speculative_draft_with_the_model(tmp_path: Path) -> None:
    # The engine runs offline (HF_HUB_OFFLINE=1), so a draft named in
    # --speculative-config must be in the cache before it starts: 2026-10-08's tuning
    # pod failed with "Cannot reach .../model.safetensors: offline mode is enabled".
    w = engine_env_world(tmp_path)
    draft = ["RedHatAI/Llama-3.3-70B-Instruct-speculator.eagle3", "c" * 40]
    values = {**w["values"], "FETCH_WEIGHTS": [*w["values"]["FETCH_WEIGHTS"], *draft]}
    try:
        proc = run_bash(render_script("start_engine", template_dir=DIR, **values), env=w["env"])
    finally:
        kill_engine(w["pidfile"])
    assert proc.returncode == 0, proc.stderr
    args = (w["logs"] / "download_args").read_text().split()
    assert args[-4:] == ["Qwen/Qwen3-8B", "b" * 40, *draft]


def test_start_engine_fails_when_the_image_has_no_python(tmp_path: Path) -> None:
    w = engine_env_world(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    with_proc1_path(w, str(empty))
    proc = run_bash(render_script("start_engine", template_dir=DIR, **w["values"]), env=w["env"])
    assert proc.returncode == 1
    assert "python3 is not on the image's PATH" in proc.stderr
    assert not (w["logs"] / "download_env").exists()


# ---------------------------------------------------------------------------- stop_engine


def test_stop_engine_kills_the_process_group(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "nvidia-smi", "exit 0\n")
    victim = subprocess.Popen(["sleep", "60"], start_new_session=True)
    pidfile = tmp_path / "engine.pid"
    pidfile.write_text(str(victim.pid))
    proc = run_bash(
        render_script(
            "stop_engine", template_dir=DIR, ENGINE_PIDFILE=str(pidfile), STOP_TIMEOUT_S=10
        ),
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    assert victim.wait(timeout=10) != 0
    assert not pidfile.exists()
    assert "loom-stopped" in proc.stdout


# ---------------------------------------------------------------------------- run_job


def fake_python_tarball(logs: Path) -> bytes:
    """A python-build-standalone-shaped tarball whose `python3 -m venv DIR` makes a
    venv with stub `pip` and `bench` that log what they see."""
    # With GPU sampling on (run_job.sh wrote gpu-host.csv before the job), the stub job
    # first waits, up to 60 s, for the background GPU record's last line and the
    # sampler's first sample, as a real job outlasts both: the script then stops them.
    bench = (
        "#!/bin/bash\n"
        f"env >{shlex.quote(str(logs / 'bench_env'))}\n"
        f'echo "$*" >{shlex.quote(str(logs / "bench_args"))}\n'
        'work=""\n'
        'for a in "$@"; do [ "${prev-}" = --in ] && work="$(dirname "$a")"; prev="$a"; done\n'
        'if [ -n "$work" ] && [ -f "$work/gpu-host.csv" ]; then\n'
        "  for _ in $(seq 1200); do\n"
        "    grep -q '^[^#]' \"$work/gpu-samples.csv\" 2>/dev/null"
        ' && grep -q cuda_version "$work/gpu-info.csv" 2>/dev/null && break\n'
        "    sleep 0.05\n"
        "  done\n"
        "fi\n"
        'while [ $# -gt 0 ]; do [ "$1" = --out ] && echo \'{"ok": true}\' >"$2"; shift; done\n'
    )
    python = (
        "#!/bin/bash\n"
        '[ "$1 $2" = "-m venv" ] || exit 2\n'
        'mkdir -p "$3/bin"\n'
        f"cat >\"$3/bin/pip\" <<'EOF'\n#!/bin/bash\n"
        f'echo "pip $*" >>{shlex.quote(str(logs / "pip"))}\nEOF\n'
        f"cat >\"$3/bin/bench\" <<'EOF'\n{bench}EOF\n"
        'chmod 755 "$3/bin/pip" "$3/bin/bench"\n'
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = python.encode()
        info = tarfile.TarInfo("python/bin/python3")
        info.size, info.mode = len(data), 0o755
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


SHA256_CHECK_PY = """
import hashlib, sys
for line in sys.stdin:
    want, path = line.split(None, 1)
    if hashlib.sha256(open(path.strip(), "rb").read()).hexdigest() != want:
        sys.exit(1)
"""


def job_world(tmp_path: Path) -> dict[str, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    served = tmp_path / "served"
    served.mkdir()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    proc1 = proc1_file(
        tmp_path / "proc1_environ",
        {
            "HF_TOKEN": TOKEN,
            "RUNPOD_API_KEY": POD_KEY,
            "RUNPOD_DC_ID": "EUR-IS-2",
            "RUNPOD_POD_HOSTNAME": "fakepod000001-64410f1a",
            "RUNPOD_PUBLIC_IP": "203.0.113.7",
            "PUBLIC_KEY": "ssh-ed25519 AAAA account",
        },
    )
    setpriv_stub(bin_dir, logs / "setpriv", proc1)
    stub(bin_dir, "chown", "exit 0\n")
    # GNU `sha256sum --check --quiet` as in the pod's Ubuntu (macOS's lacks --quiet).
    stub(bin_dir, "sha256sum", f"exec python3 -c {shlex.quote(SHA256_CHECK_PY)}\n")
    stub(
        bin_dir,
        "install",
        'mode=""\n'
        "while [ $# -gt 1 ]; do\n"
        '  case "$1" in -m) mode="$2"; shift ;; -o|-g) shift ;; esac\n'
        "  shift\n"
        "done\n"
        'mkdir -p "$1"; [ -z "$mode" ] || chmod "$mode" "$1"\n',
    )
    stub(
        bin_dir,
        "curl",
        f'echo "$*" >>{shlex.quote(str(logs / "curl_argv"))}\n'
        'cfg=""; case " $* " in *" -K - "*) cfg="$(cat)" ;; esac\n'
        'url="$(printf \'%s\\n\' "$cfg" | sed -n \'s/^url = "\\(.*\\)"$/\\1/p\')"\n'
        'up="$(printf \'%s\\n\' "$cfg" | sed -n \'s/^upload-file = "\\(.*\\)"$/\\1/p\')"\n'
        'out=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
        'key="${url%%\\?*}"; key="${key##*/}"\n'
        f'if [ -n "$up" ]; then cp "$up" {shlex.quote(str(uploads))}/"$key"; exit 0; fi\n'
        f'[ -f {shlex.quote(str(served))}/"$key" ] || exit 22\n'
        f'cp {shlex.quote(str(served))}/"$key" "$out"\n',
    )
    stub(bin_dir, "nvidia-smi", NVIDIA_SMI_STUB)
    wheel = b"fake wheel"
    reqs = b"pkg==1.0 --hash=sha256:00\n"
    tarball = fake_python_tarball(logs)
    (served / "job.json").write_text('{"run_id": "r1"}')
    (served / JOB_VARS["WHEEL_NAME"]).write_bytes(wheel)
    (served / "w.whl").write_bytes(wheel)
    (served / "requirements.txt").write_bytes(reqs)
    (served / "cpython.tar.gz").write_bytes(tarball)
    lingering = subprocess.Popen(["sleep", "60"])
    fake_proc = tmp_path / "proc"
    (fake_proc / str(lingering.pid)).mkdir(parents=True)
    values = {
        **JOB_VARS,
        "WORK_DIR": str(tmp_path / "work" / "r1"),
        "ENV_ROOT": str(tmp_path / "clientenv"),
        "PYTHON_DIR": str(tmp_path / "python"),
        "PYTHON_SHA256": hashlib.sha256(tarball).hexdigest(),
        "WHEEL_SHA256": hashlib.sha256(wheel).hexdigest(),
        "REQS_SHA256": hashlib.sha256(reqs).hexdigest(),
        "PROC1_ENVIRON": str(proc1),
        "JOB_UID": os.getuid(),
        "JOB_HOME": str(tmp_path / "home"),
        "PROC_ROOT": str(fake_proc),
    }
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/sbin",
        "HOME": str(tmp_path),
        # The SSH session's own environment may hold anything; none of it reaches the job.
        "HF_TOKEN": TOKEN,
        "RUNPOD_API_KEY": POD_KEY,
        "AWS_SECRET_ACCESS_KEY": "awsawsawsaws",
    }
    return {
        "values": values,
        "env": env,
        "logs": logs,
        "uploads": uploads,
        "lingering": lingering,
    }


def test_run_job_isolates_the_job_and_round_trips_results(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    values = {
        **w["values"],
        "SAMPLE_GPU": 1,
        "GPU_CSV_URL": "https://b.s3.amazonaws.com/gpu.csv?X-Amz-Signature=5",
    }
    try:
        proc = run_bash(render_script("run_job", template_dir=DIR, **values), env=w["env"])
    finally:
        w["lingering"].kill()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[0] == "loom-sys job_isolation ok"
    assert proc.stdout.splitlines()[-1] == "loom-job-done"
    bench_env = read_env(w["logs"] / "bench_env")
    assert set(bench_env) - {"PWD", "SHLVL", "_", "OLDPWD"} == {"HOME", "PATH", "LANG"}
    assert bench_env["HOME"] == values["JOB_HOME"]
    assert bench_env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert (w["logs"] / "bench_args").read_text().split() == [
        "job",
        "run",
        "--in",
        f"{values['WORK_DIR']}/job.json",
        "--out",
        f"{values['WORK_DIR']}/result.json",
    ]
    setpriv = (w["logs"] / "setpriv").read_text().splitlines()
    uid = os.getuid()
    expected = f"setpriv --reuid={uid} --regid={uid} --clear-groups --no-new-privs env -i "
    assert setpriv and all(line.startswith(expected) for line in setpriv)
    pip = (w["logs"] / "pip").read_text()
    assert f"--require-hashes --no-deps -r {values['WORK_DIR']}/requirements.txt" in pip
    assert "pip check" in pip
    assert json.loads((w["uploads"] / "result.json").read_text()) == {"ok": True}
    gpu_csv = (w["uploads"] / "gpu.csv").read_text()
    record = parse_gpu_record(gpu_csv)
    assert [s.timestamp for s in record.samples] == ["2026/10/06 07:05:00.000"]
    sample = record.samples[0]
    assert (sample.power_w, sample.sm_clock_mhz, sample.temperature_c) == (300.5, 2520, 61)
    assert (sample.clock_reasons, sample.sw_power_cap) == (0x4, True)
    info = record.info[0]
    assert (info.name, info.power_limit_w, info.enforced_power_limit_w) == ("NVIDIA L40S", 350, 350)
    assert info.max_sm_clock_mhz == 2520 and info.pci_bus_id == "00000000:01:00.0"
    assert record.rejected == []
    # The pod's allow-listed variables only: never a key, the public IP or another value.
    assert record.host["RUNPOD_DC_ID"] == "EUR-IS-2"
    assert record.host["RUNPOD_POD_HOSTNAME"] == "fakepod000001-64410f1a"
    assert record.host["cuda_version"] == "13.0"
    assert "cpu_model" in record.host
    assert set(record.host) <= {
        "cpu_model",
        "cuda_version",
        "RUNPOD_DC_ID",
        "RUNPOD_POD_HOSTNAME",
        "RUNPOD_POD_ID",
        "RUNPOD_GPU_COUNT",
        "RUNPOD_CPU_COUNT",
    }
    for secret in (TOKEN, POD_KEY, "203.0.113.7", "ssh-ed25519"):
        assert secret not in gpu_csv
    # URLs went to curl on stdin only.
    curl_argv = (w["logs"] / "curl_argv").read_text()
    assert "Signature" not in curl_argv and "https://" not in curl_argv
    # Downloads follow HTTPS-only redirects: the client Python's GitHub release URL
    # answers 302, and without -L curl saved the empty redirect body (smoke test).
    fetches = [line for line in curl_argv.splitlines() if " -o /dev/null" not in line]
    assert fetches and all("-L --proto =https --proto-redir =https" in line for line in fetches)
    # A process the job user left behind was killed.
    assert w["lingering"].wait(timeout=5) == -signal.SIGKILL
    env_dir = Path(values["ENV_ROOT"]) / f"{values['WHEEL_SHA256']}-{values['REQS_SHA256']}"
    assert not os.stat(env_dir / "bin" / "bench").st_mode & 0o022


def test_run_job_keeps_sampling_when_the_driver_refuses_fields(tmp_path: Path) -> None:
    # An older driver knows only the "throttle" names of the reasons, and this one also
    # refuses temperature.gpu and power.min_limit outright: nvidia-smi fails a whole
    # query over one such field, so each is left out alone and named, and the job, its
    # result and the other columns go through.
    w = job_world(tmp_path)
    values = {
        **w["values"],
        "SAMPLE_GPU": 1,
        "GPU_CSV_URL": "https://b.s3.amazonaws.com/gpu.csv?X-Amz-Signature=5",
    }
    refuse = (
        "clocks_event_reasons.active clocks_event_reasons.sw_power_cap"
        " temperature.gpu power.min_limit"
    )
    try:
        proc = run_bash(
            render_script("run_job", template_dir=DIR, **values),
            env={**w["env"], "STUB_SMI_REFUSE": refuse},
        )
    finally:
        w["lingering"].kill()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[-1] == "loom-job-done"
    assert json.loads((w["uploads"] / "result.json").read_text()) == {"ok": True}
    record = parse_gpu_record((w["uploads"] / "gpu.csv").read_text())
    assert sorted(record.rejected) == ["power.min_limit", "temperature.gpu"]
    assert record.sample_fields is not None
    assert "clocks_throttle_reasons.active" in record.sample_fields
    assert "temperature.gpu" not in record.sample_fields
    (sample,) = record.samples
    assert (sample.power_w, sample.sm_clock_mhz, sample.temperature_c) == (300.5, 2520, None)
    assert (sample.clock_reasons, sample.sw_power_cap) == (0x4, True)
    assert record.info[0].power_limit_w == 350 and record.info[0].min_power_limit_w is None


def test_run_job_reuses_the_env_and_python(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    try:
        for _ in range(2):
            proc = run_bash(render_script("run_job", template_dir=DIR, **w["values"]), env=w["env"])
            assert proc.returncode == 0, proc.stderr
    finally:
        w["lingering"].kill()
    curl_argv = (w["logs"] / "curl_argv").read_text().splitlines()
    assert len(curl_argv) == 3 + 1 + 1 + 3 + 1  # inputs, python once, result, inputs, result
    assert (w["logs"] / "pip").read_text().count("pip check") == 1


def test_run_job_fails_before_the_job_when_proc1_is_readable(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    try:
        proc = run_bash(
            render_script("run_job", template_dir=DIR, **w["values"]),
            env={**w["env"], "STUB_JOB_READS_PROC1": "1"},
        )
    finally:
        w["lingering"].kill()
    assert proc.returncode == 1
    assert "loom-error job user can read" in proc.stderr
    assert not (w["logs"] / "bench_args").exists()
    assert not (w["logs"] / "curl_argv").exists()


def test_run_job_checks_checksums(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    try:
        proc = run_bash(
            render_script(
                "run_job", template_dir=DIR, **{**w["values"], "PYTHON_SHA256": "0" * 64}
            ),
            env=w["env"],
        )
    finally:
        w["lingering"].kill()
    assert proc.returncode == 1
    assert "client Python checksum mismatch" in proc.stderr
    assert not (w["logs"] / "bench_args").exists()


def test_run_job_needs_the_tokenizer_snapshot(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    values = {
        **w["values"],
        "MODEL_CACHE_DIR": str(tmp_path / "hub" / "models--Qwen--Qwen3-8B"),
        "MODEL_REVISION": "b" * 40,
    }
    try:
        proc = run_bash(render_script("run_job", template_dir=DIR, **values), env=w["env"])
        assert proc.returncode == 1 and "no tokenizer.json in snapshot" in proc.stderr
        snap = Path(values["MODEL_CACHE_DIR"]) / "snapshots" / ("b" * 40)
        snap.mkdir(parents=True)
        (snap / "tokenizer.json").write_text("{}")
        proc = run_bash(render_script("run_job", template_dir=DIR, **values), env=w["env"])
        assert proc.returncode == 0, proc.stderr
    finally:
        w["lingering"].kill()


def _dataset_values(w: dict[str, Any], tmp_path: Path, body: bytes) -> dict[str, Any]:
    """The world serves `body` as a pinned dataset file at its HF resolve URL."""
    name = "convs.json"
    (tmp_path / "served" / name).write_bytes(body)
    return {
        **w["values"],
        "DATA_URL": f"https://huggingface.co/datasets/o/d/resolve/{'a' * 40}/{name}",
        "DATA_SHA256": hashlib.sha256(b"conversations").hexdigest(),
        "DATA_PATH": str(tmp_path / "data" / ("f" * 64) / name),
    }


def test_run_job_fetches_a_pinned_dataset_once_and_checks_it(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    values = _dataset_values(w, tmp_path, b"conversations")
    try:
        for _ in range(2):
            proc = run_bash(render_script("run_job", template_dir=DIR, **values), env=w["env"])
            assert proc.returncode == 0, proc.stderr
    finally:
        w["lingering"].kill()
    data = Path(values["DATA_PATH"])
    assert data.read_bytes() == b"conversations"
    # Root-owned in the pod and readable by the job user, which only reads it.
    assert data.stat().st_mode & 0o777 == 0o644
    assert data.parent.stat().st_mode & 0o777 == 0o755
    assert not data.with_name(data.name + ".part").exists()
    curl = (w["logs"] / "curl_argv").read_text().splitlines()
    # inputs, dataset, python, result; then inputs and result: the dataset is reused.
    assert len(curl) == 3 + 1 + 1 + 1 + 3 + 1


def test_run_job_refuses_a_dataset_with_the_wrong_checksum(tmp_path: Path) -> None:
    w = job_world(tmp_path)
    values = _dataset_values(w, tmp_path, b"something else")
    try:
        proc = run_bash(render_script("run_job", template_dir=DIR, **values), env=w["env"])
    finally:
        w["lingering"].kill()
    assert proc.returncode == 1
    assert "workload dataset checksum mismatch" in proc.stderr
    assert not (w["logs"] / "bench_args").exists()
    data = Path(values["DATA_PATH"])
    assert not data.exists() and not data.with_name(data.name + ".part").exists()


def test_engine_process_argv_rewrites_only_the_host() -> None:
    launch = render_launch(load_registry().get("qwen3-8b"))
    argv = engine_process_argv(launch, host="127.0.0.1")
    assert argv[:2] == ["vllm", "serve"]
    assert argv[2:] == [("127.0.0.1" if a == "0.0.0.0" else a) for a in launch.args]
    assert launch.args.count("0.0.0.0") == 1  # the launch (and its config hash) is unchanged
    bad = launch.model_copy(
        update={"args": [a for a in launch.args if a not in ("--host", "0.0.0.0")]}
    )
    with pytest.raises(ValueError, match="--host"):
        engine_process_argv(bad, host="127.0.0.1")
    with pytest.raises(ValueError, match="secrets"):
        engine_process_argv(launch.model_copy(update={"env": {"HF_TOKEN": "x"}}), host="127.0.0.1")
    with pytest.raises(ValueError, match="entrypoint"):
        engine_process_argv(launch.model_copy(update={"engine": "mock"}), host="127.0.0.1")


def test_layout_renders_every_script() -> None:
    from loom_bench.providers import runpod_layout as L

    render_script(
        "pod_start",
        template_dir=DIR,
        TTL_EPOCH=1_790_000_000,
        STAGE_FILE=L.STAGE_FILE,
        LOOM_ROOT=L.LOOM_ROOT,
        SSH_DIR=L.SSH_DIR,
        SSHD_CONFIG=L.SSHD_CONFIG,
        CTL_ROOT=L.CTL_ROOT,
        JOB_UID=L.JOB_UID,
        JOB_USER=L.JOB_USER,
        JOB_HOME=L.JOB_HOME,
        AUTHORIZE_ACCOUNT_KEY=1,
        GRAPHQL_URL="https://api.runpod.io/graphql",
    )
    assert L.WEIGHTS_DIR.startswith("/opt/loom/")  # inside a scanned dir, excluded by name
    assert any(L.WEIGHTS_DIR.startswith(d + "/") for d in L.SECRET_SCAN_DIRS)
    assert L.CTL_ROOT.startswith(L.LOOM_ROOT + "/")
    assert re.fullmatch(r"[0-9a-f]{64}", L.CLIENT_PYTHON_SHA256)
    assert L.CLIENT_PYTHON_URL.startswith(
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
    )
    assert "x86_64-unknown-linux-gnu-install_only" in L.CLIENT_PYTHON_URL
    assert '"' not in L.CLIENT_PYTHON_URL and "\\" not in L.CLIENT_PYTHON_URL
