"""serve_bootstrap and serve_engine run for real, as root, with the pod's two service users
(loomproxy 10002, loomengine 10003), in a throwaway Linux container: what no other test
does. The other script tests stub `setpriv`, `install` and `useradd` and run everything
as the current user, and the fakes and the local backend start the proxy as that user,
so a directory mode a non-root uid cannot pass went unseen until the M4 8B session
(2026-12-05): under serve_bootstrap's `umask 077` a plain `mkdir -p` made /opt/loom and
/etc/loom 0700 root, and the proxy uid could not exec its venv (`env:
'/opt/loom/proxy-venv/bin/loom-podproxy': Permission denied`), nor would it have read its
files in /etc/loom/proxy, nor the engine uid its weights in /opt/loom/hf.

One container (`python:3.12-slim-bookworm`, pinned; Debian like the vLLM image's Ubuntu:
`useradd`, `setpriv`, `install`, `python3 -m venv` and pip), no network, PID 1 as root
with a stand-in pod-scoped key in its environment, then, as a pod sees them:

1. serve_start's part (LOOM_ROOT 0755, the stage file; its sshd needs apt, so not run);
2. serve_bootstrap with the production paths and uids, piped to `bash -s` from /root
   (an SSH session's cwd), with a stand-in proxy bundle: a `loom-podproxy` wheel that
   opens every file the real proxy opens, binds 0.0.0.0:8443 and re-reads them on SIGHUP;
3. serve_bootstrap again (a re-key: `loom-proxy reloaded`);
4. serve_engine with the production paths, /opt/loom set back to 0700 first (it repairs
   it itself): stubs for the image's python3 (the weights step, run as root, writing
   under umask 077 and recording its cwd), nvidia-smi and curl, and a stand-in engine
   that reads its weights, writes its home, resolves a relative repo id against its cwd
   and serves 127.0.0.1:8000;
5. the modes, owners and listeners, and what each uid can and cannot reach;
6. a pod an earlier bootstrap left with 0700 parents, re-keyed: the bootstrap repairs them;
7. the checks as each uid before a start: a venv the proxy uid cannot run fails the
   bootstrap, weights the engine uid cannot reach fail serve_engine, each naming the path;
8. the pod's 1 s sampler (M4 decision D2, 2026-12-09), started by serve_engine next to the
   engine: it runs as loomengine at nice 19, writes one JSON line a second with the GPU
   rows of a long-running nvidia-smi loop (a stand-in), the engine's /metrics and its
   cgroup's cpu.stat into a loomengine directory; the pod-log fetch the manager and the
   driver run (`loom_poolmgr.podlogs.FETCH_SCRIPT`, as root) brings back the engine log,
   the proxy log and those lines; the sampler exits when the engine dies;
9. the traffic warm-up and compile probe (`pod_warmup.py`, part 2 of the Cause A fix),
   run for real by serve_engine against the stand-in engine as loomengine, its records
   in root's /var/log/loom/warmup.jsonl.
10. (part 3 of the pod fix for the C10 FAIL of 2026-12-10) the compile guard, started by
    serve_engine once the pod is ready, from the clean probe's mark: it runs as loomengine
    at nice 19, writes a `sign` line when the engine uid writes a file under its home
    after ready (and a `known` line for vLLM's usage_stats.json), the pod-log fetch
    brings its file and the traffic warm-up's record back, and it exits when the engine
    dies. The sampler's start line carries PID 1's allowed RunPod variables, never its key.

Marker `podroot` (deselected by default; CI job `pod-scripts`, and the PR flake check
when this file changes): needs Docker and, the first time, the image pull. About a
minute. It skips without Docker unless LOOM_TEST_REQUIRE_DOCKER=1 (both CI jobs set it),
which turns a missing Docker into a failure.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest

from loom_bench.providers import runpod_layout
from loom_poolmgr import bootstrap, podlogs, scripts

IMAGE = (
    "python:3.12-slim-bookworm"
    "@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
)
DOCKER = shutil.which("docker")
POD_KEY = "rpa_PODROOTFAKEKEYFAKEKEYFAKE"
REPO, REV = "Qwen/Qwen3-8B", "c" * 40
PROXY_PORT = 8443
# sshd's default PATH for root; PID 1's puts the stubs first (serve_engine finds the
# image's python3 there).
SSH_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
POD_PATH = f"/stubs:{SSH_PATH}"


# Set by the CI jobs that run this file: no working Docker is then a failure, not a skip.
REQUIRE_DOCKER = os.environ.get("LOOM_TEST_REQUIRE_DOCKER") == "1"


def _docker_ok() -> bool:
    if DOCKER is None:
        return False
    try:
        return subprocess.run([DOCKER, "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# One worker builds the container (`--dist loadgroup`), so a `-n` run starts one, not one
# per worker. The limit leaves the CI job's own (15 min) room to report the hung step.
pytestmark = [pytest.mark.podroot, pytest.mark.xdist_group("podroot"), pytest.mark.timeout(600)]

# ---------------------------------------------------------------------------- stand-ins

PROXY_STANDIN = '''\
"""Stand-in loom-podproxy: opens what the real one opens, as the uid it runs as."""
import argparse, os, signal, socket

FILES = ("cert", "key", "client_ca", "token_file", "allow_ip_file")


def read_all(a):
    for name in FILES:
        with open(getattr(a, name), "rb") as f:
            f.read()


def main():
    p = argparse.ArgumentParser(prog="loom-podproxy")
    for opt in ("--host", "--port", "--upstream", "--cert", "--key", "--client-ca",
                "--token-file", "--allow-ip-file"):
        p.add_argument(opt, required=True)
    a = p.parse_args()
    os.stat(".")
    read_all(a)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((a.host, int(a.port)))
    s.listen()

    def hup(*_):
        try:
            read_all(a)
            print("standin reloaded uid=%d" % os.getuid(), flush=True)
        except OSError as e:
            print("standin reload failed: %r" % e, flush=True)

    signal.signal(signal.SIGHUP, hup)
    print("standin listening on %s:%s uid=%d" % (a.host, a.port, os.getuid()), flush=True)
    while True:
        signal.pause()
'''

# The image's python3 as serve_engine's weights step (`python3 -c DOWNLOAD_PY repo rev
# ...`, as root): a snapshot per pair, written under umask 077 (serve_engine opens it).
# It records its cwd and PYTHONSAFEPATH: root's Python never runs with its cwd (first on
# sys.path) in a directory the engine uid can write.
PYTHON3_STUB = """#!/bin/bash
# The pod's sampler (`python3 -I -c <source> ...`, M4 D2) runs on the image's real Python.
if [ "${1:-}" = "-I" ]; then exec /usr/local/bin/python3 "$@"; fi
# Pod fix part 1: so does the engine uid's plugin entry-point check (`python3 -s -c ...`).
if [ "${1:-}" = "-s" ]; then exec /usr/local/bin/python3 "$@"; fi
umask 077
echo "python3-stub cwd=$(pwd) safepath=${PYTHONSAFEPATH:-unset}"
shift 2
while [ $# -ge 2 ]; do
  d="$HF_HOME/hub/models--${1//\\//--}/snapshots/$2"
  mkdir -p "$d" && echo '{"model_type": "standin"}' >"$d/config.json"
  shift 2
done
"""

NVIDIA_SMI_STUB = """#!/bin/bash
case "$*" in
  *--query-gpu=name*) echo "Stand-in GPU" ;;
  *--query-gpu=driver_version*) echo "580.0" ;;
  "") echo "| NVIDIA-SMI 580.0  Driver Version: 580.0  CUDA Version: 13.0" ;;
  *--query-gpu=timestamp*)
    # The sampler's query (once, then a loop with -lms): one value per field asked.
    q=""; loop=0
    for a in "$@"; do
      case "$a" in --query-gpu=*) q="${a#--query-gpu=}" ;; -lms) loop=1 ;; esac
    done
    row() {
      local f x out=()
      IFS=, read -ra f <<<"$q"
      for x in "${f[@]}"; do
        case "$x" in
          timestamp) out+=("2026/12/09 00:21:50.123") ;;
          index) out+=("0") ;;
          pstate) out+=("P0") ;;
          clocks_event_reasons.active) out+=("0x0000000000000001") ;;
          *) out+=("42") ;;
        esac
      done
      local IFS=,
      echo "${out[*]}"
    }
    row
    if [ "$loop" = 1 ]; then while sleep 0.5; do row; done; fi
    ;;
esac
"""

# serve_engine's two curl calls (the image has no curl): GET /health, POST a completion.
CURL_STUB = """#!/usr/local/bin/python3
import socket, sys, urllib.error, urllib.request
args, url, data, headers, timeout, i = sys.argv[1:], None, None, {}, 10.0, 0
while i < len(args):
    a = args[i]
    if a in ("--max-time", "-o", "-H", "-d"):
        v = args[i + 1]
        if a == "--max-time":
            timeout = float(v)
        elif a == "-H":
            k, _, val = v.partition(":")
            headers[k.strip()] = val.strip()
        elif a == "-d":
            data = v.encode()
        i += 2
        continue
    if a.startswith("http"):
        url = a
    i += 1
try:
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=timeout) as r:
        r.read()
except urllib.error.HTTPError:
    sys.exit(22)
except (TimeoutError, socket.timeout):
    sys.exit(28)
except OSError:
    sys.exit(7)
"""

# The engine as loomengine: what vLLM does with the paths it is given (argv: serve REPO
# --host H --port P). pathlib raises PermissionError on a relative path under a cwd the
# uid cannot search.
ENGINE_STANDIN = """#!/usr/local/bin/python3
import http.server, json, os, pathlib, sys, threading, time
repo, host, port = sys.argv[2], sys.argv[4], int(sys.argv[6])
os.stat(".")
pathlib.Path(repo).exists()
hub = pathlib.Path(os.environ["HF_HOME"]) / "hub" / ("models--" + repo.replace("/", "--"))
next(hub.glob("snapshots/*/config.json")).read_bytes()
cache = pathlib.Path(os.environ["HOME"]) / ".cache"
cache.mkdir(exist_ok=True)
(cache / "probe").write_text("x")
print("engine-standin ok uid=%d cwd=%s" % (os.getuid(), os.getcwd()), flush=True)
# Pod fix part 1: what vLLM does with its general plugins, short of calling one (no vLLM
# here): find the entry point through PYTHONPATH and import it as this uid. Then the
# lines the plugin writes in a vLLM engine process, prefixed as vLLM prefixes them.
from importlib.metadata import entry_points
[ep] = [e for e in entry_points(group="vllm.general_plugins") if e.name == "loom_sampler_warmup"]
register = ep.load()
print("engine-standin plugin %s %s" % (ep.value, sys.modules[register.__module__].__file__))
pre = "(EngineCore pid=%d) loom-sampler-warmup " % os.getpid()
print(pre + "plugin loaded pid=%d vllm=0.30.0" % os.getpid())
print(pre + "registered pid=%d kernels=4 keys=120 per_kernel=_topk_topp:20,"
      "_topp_split_stats:33,_topp_split_step:60,_topp_split_mask:7 num_sm=142 "
      "max_num_seqs=256 vllm=0.30.0 cuda_initialized=1" % os.getpid())
print(pre + "done pid=%d keys=120 seconds=1.00" % os.getpid(), flush=True)


# Part 2 of the Cause A fix: threaded, so the traffic warm-up (pod_warmup.py, run for
# real) finds what it checks: /metrics counts the requests in flight; a greedy stream
# (temperature 0, max_tokens 4096) sends a chunk every 10 ms until dropped; any other
# stream holds after its first chunk until the warm-up's next /metrics read came in, so
# W1's co-scheduling checks hold on any machine.
cond = threading.Condition()
state = {"running": 0, "reads": 0}


class H(http.server.BaseHTTPRequestHandler):
    def _ok(self, body, ctype="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/metrics":
            with cond:
                # Only the warm-up's reads release a held stream (not the sampler's).
                if self.headers.get("User-Agent", "").startswith("loom-pod-warmup/"):
                    state["reads"] += 1
                running = state["running"]
                cond.notify_all()
            self._ok(('vllm:num_requests_running{model_name="qwen3-8b"} %d.0\\n'
                      'vllm:num_requests_waiting{model_name="qwen3-8b"} 0.0\\n'
                      'vllm:num_preemptions_total{model_name="qwen3-8b"} 0.0\\n'
                      'vllm:kv_cache_usage_perc{model_name="qwen3-8b"} 0.0\\n' % running).encode())
            return
        self._ok(b"{}")

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        with cond:
            state["running"] += 1
            reads = state["reads"]
        try:
            if data.get("stream"):
                self._stream(data, reads)
            else:
                n = int(data.get("n", 1))
                self._ok(json.dumps({"choices": [{"text": "hi"}] * n,
                                     "usage": {"completion_tokens": n}}).encode())
        except OSError:
            pass
        finally:
            with cond:
                state["running"] -= 1

    def _stream(self, data, reads):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        event = b'data: {"choices": [{"text": "hi"}]}\\n\\n'
        if data.get("temperature") == 0 and data.get("max_tokens") == 4096:
            while True:
                self.wfile.write(event)
                self.wfile.flush()
                time.sleep(0.01)
        self.wfile.write(event)
        self.wfile.flush()
        with cond:
            cond.wait_for(lambda: state["reads"] > reads, timeout=60)
        for _ in range(int(data.get("max_tokens", 1)) - 1):
            self.wfile.write(event)
        self.wfile.write(b"data: [DONE]\\n\\n")
        self.wfile.flush()

    def log_message(self, *a):
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


Server((host, port), H).serve_forever()
"""

# Run as root after the engine started: modes, owners, listeners, and what each uid can
# reach (`yes`/`no`), one tagged line each.
CHECK_SCRIPT = r"""set -u
for p in /etc/loom /etc/loom/proxy /etc/loom/proxy/* /opt/loom /opt/loom/proxy-venv \
  /opt/loom/proxy-venv.log /opt/loom/proxy-venv.pid /opt/loom/hf; do
  stat -c 'mode %n %a %U' "$p"
done
echo "etc_loom_entries $(ls -A /etc/loom | tr '\n' ' ')"
echo "proxy_uid $(stat -c %u "/proc/$(cat /opt/loom/proxy-venv.pid)")"
echo "engine_uid $(stat -c %u "/proc/$(cat /var/lib/loom/engine.pid)")"
as() {
  local who=$1 uid=$2 what=$3
  shift 3
  if setpriv --reuid="$uid" --regid="$uid" --clear-groups --no-new-privs \
    env -i PATH=/usr/bin:/bin "$@" >/dev/null 2>&1; then
    echo "access $who $what yes"
  else
    echo "access $who $what no"
  fi
}
for f in server.crt server.key ca.crt token allow; do
  as proxy 10002 "read_$f" test -r "/etc/loom/proxy/$f"
  as engine 10003 "read_$f" cat "/etc/loom/proxy/$f"
done
as engine 10003 list_proxy_dir ls /etc/loom/proxy
as engine 10003 list_etc_loom ls /etc/loom
as engine 10003 proc1_environ cat /proc/1/environ
as proxy 10002 proc1_environ cat /proc/1/environ
as engine 10003 proxy_log cat /opt/loom/proxy-venv.log
as engine 10003 engine_log cat /var/log/loom/engine.log
as engine 10003 read_weights sh -c 'cat /opt/loom/hf/hub/models--*/snapshots/*/config.json'
as proxy 10002 exec_venv /opt/loom/proxy-venv/bin/loom-podproxy --help
as proxy 10002 write_venv touch /opt/loom/proxy-venv/written
awk 'NR > 1 && $4 == "0A" { print "listen", $2, $8 }' /proc/net/tcp
sed 's/^/proxylog /' /opt/loom/proxy-venv.log
sed 's/^/enginelog /' /var/log/loom/engine.log
stat -c 'logmode %n %a %U' /var/log/loom /var/log/loom/engine.log
sed 's/^/weightslog /' /var/log/loom/weights.log
# Part 2 of the Cause A fix: the warm-up's two files and its records.
stat -c 'warmupmode %n %a %U' /var/log/loom/warmup.jsonl /var/log/loom/warmup.log
sed 's/^/warmuprec /' /var/log/loom/warmup.jsonl
"""


def _wheel() -> tuple[str, bytes]:
    """A `loom-podproxy` wheel holding the stand-in, with its console script."""
    name = "loom_podproxy-0.0.0-py3-none-any.whl"
    info = "loom_podproxy-0.0.0.dist-info"
    members = {
        "loom_podproxy_standin.py": PROXY_STANDIN.encode(),
        f"{info}/METADATA": b"Metadata-Version: 2.1\nName: loom-podproxy\nVersion: 0.0.0\n",
        f"{info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: loom-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{info}/entry_points.txt": (
            b"[console_scripts]\nloom-podproxy = loom_podproxy_standin:main\n"
        ),
    }
    record = []
    for path, data in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(data)}")
    record.append(f"{info}/RECORD,,")
    members[f"{info}/RECORD"] = ("\n".join(record) + "\n").encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for path, data in members.items():
            z.writestr(path, data)
    return name, buf.getvalue()


def _tar(files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, (data, mode) in files.items():
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def bootstrap_stdin() -> bytes:
    """serve_bootstrap's stdin, rendered as the manager renders it, with the stand-in
    bundle and stand-in secrets."""
    wheel_name, wheel = _wheel()
    data = _tar({wheel_name: (wheel, 0o644)})
    bundle = bootstrap.ProxyBundle(data, hashlib.sha256(data).hexdigest())
    secrets = bootstrap.PodSecrets(
        server_cert=b"-----BEGIN CERTIFICATE-----\nstand-in\n-----END CERTIFICATE-----\n",
        server_key=b"-----BEGIN PRIVATE KEY-----\nstand-in\n-----END PRIVATE KEY-----\n",
        ca_cert=b"-----BEGIN CERTIFICATE-----\nstand-in ca\n-----END CERTIFICATE-----\n",
        token="podroot-token-standin",
        allow=("127.0.0.0/8",),
    )
    script = bootstrap.bootstrap_script(bundle, proxy_port=PROXY_PORT)
    return bootstrap.bootstrap_stdin(script, bootstrap.payload_files(secrets, bundle)).encode()


def engine_script() -> bytes:
    """serve_engine with the production paths and uid, the stand-in engine as ENGINE_CMD,
    started under `umask 077` as on a pod: the bench's run_detached launch sets it before
    `bash run.sh` (`loom_bench.providers.runpod_ssh._launch_script`), where `docker exec`
    keeps 022. The rendered script sets `umask 022` itself (`scripts.render`), so the
    files it makes keep their modes and loomengine (the probe, the guard) reads
    engine.log."""
    port = bootstrap.ENGINE_PORT
    return (
        b"umask 077\n"
        + scripts.render(
            "serve_engine",
            WARM=0,
            FETCH_WEIGHTS=[REPO, REV],
            CACHED_WEIGHTS=[],
            WEIGHTS_DIR=runpod_layout.WEIGHTS_DIR,
            PORT=port,
            SERVED_MODEL="qwen3-8b",
            READY_TIMEOUT_S=120,
            ENGINE_STALL_S=60,
            WEIGHTS_STALL_S=60,
            WEIGHTS_MIN_PROGRESS_BYTES=1,
            WEIGHTS_RESTARTS=0,
            WEIGHTS_EXPECTED_BYTES=0,
            WEIGHTS_ENGINE_ALLOWANCE_S=0,
            WEIGHTS_MIN_BYTES_PER_S=0,
            START_TIMEOUT_S=180,
            SMI_TIMEOUT_S=30,
            LOG_DIR=runpod_layout.LOG_DIR,
            STAGE_FILE=bootstrap.STAGE_FILE,
            ENGINE_ENV=[],
            ENGINE_CMD=[
                "engine-standin",
                "serve",
                REPO,
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            ENGINE_PIDFILE=runpod_layout.ENGINE_PIDFILE,
            PROC1_ENVIRON=runpod_layout.PROC1_ENVIRON,
            SCAN_DIRS=list(runpod_layout.SECRET_SCAN_DIRS),
            ENGINE_UID=bootstrap.ENGINE_UID,
            PROXY_DIR=bootstrap.PROXY_DIR,
            SAMPLER_B64=scripts.sampler_b64(),
            PLUGIN_B64=scripts.plugin_b64(),
            JIT_WARMUP_RANKS=1,
            WARMUP_B64=scripts.warmup_b64(),  # part 2 of the Cause A fix
            GUARD_B64=scripts.guard_b64(),  # part 3 (pod fix)
        ).encode()
    )


# Pod fix part 1: the vLLM sampler warm-up plugin's directory, as root and as loomengine.
PLUGIN_SCRIPT = r"""set -u
d=/opt/loom/vllm-plugin
find "$d" -printf 'mode %p %m %u\n'
ls -A "$d/loom_vllm_warmup" | sed 's/^/pkgentry /'
as() {
  local what=$1
  shift
  if setpriv --reuid=10003 --regid=10003 --clear-groups --no-new-privs \
    env -i PATH=/usr/bin:/bin "$@" >/dev/null 2>&1; then
    echo "access $what yes"
  else
    echo "access $what no"
  fi
}
as read_package cat "$d/loom_vllm_warmup/__init__.py"
as read_entry_points cat "$d/loom_vllm_warmup-1.0.dist-info/entry_points.txt"
as write_dir touch "$d/written"
as write_package_dir touch "$d/loom_vllm_warmup/written"
as write_dist_info touch "$d/loom_vllm_warmup-1.0.dist-info/written"
as write_file sh -c "echo x >>$d/loom_vllm_warmup/__init__.py"
"""


# The sampler on the running pod (M4 D2): its process (uid, nice), its directory and file,
# and its lines once three of them carry the GPU rows and the engine's metrics, the last
# of them written more than 2 s after @SINCE@ (serve_engine's last stage: the traffic
# warm-up's requests, part 2, end before it, and the sampler scrapes once a second, so a
# row that late reads the engine as the pod left it).
SAMPLER_SCRIPT = r"""set -u
f=/var/log/loom/podstats/podstats.jsonl
for i in $(seq 1 240); do
  /usr/local/bin/python3 - "$f" @SINCE@ <<'PY' && break
import json, sys
try:
    rows = [json.loads(x) for x in open(sys.argv[1]) if x.endswith("\n")]
except (OSError, ValueError):
    sys.exit(1)
full = [r for r in rows if r.get("kind") == "s" and r.get("gpu") and r.get("vllm")]
sys.exit(0 if len(full) >= 3 and full[-1]["t"] > float(sys.argv[2]) + 2 else 1)
PY
  sleep 0.25
done
pid=@PID@
echo "sampler_uid $(awk '/^Uid:/ {print $2}' /proc/$pid/status)"
echo "sampler_nice $(cut -d' ' -f19 /proc/$pid/stat)"
stat -c 'mode %n %a %U' /var/log/loom/podstats "$f"
sed 's/^/line /' "$f"
sed 's/^/samplerlog /' /var/log/loom/sampler.log
"""


# part 3 (pod fix): the compile guard on the running pod: its process (uid, nice), a file
# the engine uid writes under its home after ready, its directory and lines.
GUARD_SCRIPT = r"""set -u
f=/var/log/loom/compile-guard/compile-guard.jsonl
for i in $(seq 1 240); do grep -q '"kind":"start"' "$f" 2>/dev/null && break; sleep 0.25; done
pid=@PID@
echo "guard_uid $(awk '/^Uid:/ {print $2}' /proc/$pid/status)"
echo "guard_nice $(cut -d' ' -f19 /proc/$pid/stat)"
h=/var/lib/loom/engine-home
setpriv --reuid=10003 --regid=10003 --clear-groups --no-new-privs sh -c "
mkdir -p $h/.cache/triton/AB $h/.config/vllm
printf x >$h/.cache/triton/AB/_standin_kernel.cubin
printf '{}' >$h/.config/vllm/usage_stats.json"
for i in $(seq 1 240); do
  grep -q '_standin_kernel.cubin' "$f" && grep -q '"kind":"known"' "$f" && break
  sleep 0.25
done
stat -c 'mode %n %a %U' /var/log/loom/compile-guard "$f"
sed 's/^/line /' "$f"
sed 's/^/guardlog /' /var/log/loom/compile-guard.log
"""


# ---------------------------------------------------------------------------- the pod


@dataclass
class Run:
    rc: int
    out: str
    err: str


@dataclass
class Pod:
    """What the container's run produced (every step runs; the tests judge)."""

    boot1: Run
    boot2: Run
    engine: Run
    check: dict[str, list[str]]
    boot3: Run
    after_repair: dict[str, list[str]]
    boot_denied: Run
    engine_denied: Run
    sampler: dict[str, list[str]] = field(default_factory=dict)
    plugin: dict[str, list[str]] = field(default_factory=dict)  # pod fix part 1
    fetched: Run | None = None
    stopped: Run | None = None
    guard: dict[str, list[str]] = field(default_factory=dict)  # part 3 (pod fix)
    guard_stopped: Run | None = None  # part 3 (pod fix)
    outputs: list[str] = field(default_factory=list)

    def one(self, tag: str) -> str:
        (v,) = self.check.get(tag, ["<missing>"])
        return v

    def modes(self, check: dict[str, list[str]] | None = None) -> dict[str, str]:
        out = {}
        for v in (check or self.check).get("mode", []):
            path, mode, owner = v.rsplit(" ", 2)
            out[path] = f"{mode} {owner}"
        return out

    def access(self) -> dict[str, str]:
        out = {}
        for v in self.check.get("access", []):
            who, what, answer = v.split()
            out[f"{who} {what}"] = answer
        return out


def _tagged(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        tag, _, rest = line.partition(" ")
        out.setdefault(tag, []).append(rest)
    return out


class Container:
    def __init__(self) -> None:
        assert DOCKER is not None
        self.name = f"loom-podroot-{uuid.uuid4().hex[:12]}"
        subprocess.run(
            [
                DOCKER,
                "run",
                "-d",
                "--rm",
                "--network",
                "none",
                "--name",
                self.name,
                "-e",
                f"PATH={POD_PATH}",
                "-e",
                f"RUNPOD_API_KEY={POD_KEY}",
                "-e",
                "RUNPOD_POD_ID=podrootpod0001",
                IMAGE,
                "sleep",
                "infinity",
            ],
            check=True,
            capture_output=True,
            timeout=600,
        )

    def sh(self, stdin: bytes, *, path: str = SSH_PATH, cwd: str = "/root") -> Run:
        """`bash -s` as root, reading `stdin`, like an SSH session."""
        assert DOCKER is not None
        proc = subprocess.run(
            [DOCKER, "exec", "-i", "-w", cwd, "-e", f"PATH={path}", self.name, "bash", "-s"],
            input=stdin,
            capture_output=True,
            timeout=300,
        )
        return Run(proc.returncode, proc.stdout.decode(), proc.stderr.decode())

    def put(self, files: dict[str, tuple[bytes, int]]) -> None:
        assert DOCKER is not None
        subprocess.run(
            [DOCKER, "exec", "-i", self.name, "tar", "-x", "-C", "/", "--no-same-owner"],
            input=_tar(files),
            check=True,
            capture_output=True,
            timeout=60,
        )

    def remove(self) -> None:
        assert DOCKER is not None
        subprocess.run([DOCKER, "rm", "-f", self.name], capture_output=True, timeout=60)


def _wait_for_reloads(c: Container, n: int) -> None:
    """Until the stand-in proxy logged `n` reloads (SIGHUP is asynchronous), or 10 s."""
    for _ in range(40):
        r = c.sh(b"grep -c 'standin reloaded' /opt/loom/proxy-venv.log || true\n", cwd="/")
        if r.out.strip().isdigit() and int(r.out.strip()) >= n:
            return
        time.sleep(0.25)


@pytest.fixture(scope="module")
def pod() -> Iterator[Pod]:
    if not _docker_ok():
        if REQUIRE_DOCKER:
            pytest.fail("LOOM_TEST_REQUIRE_DOCKER=1, but `docker info` fails")
        pytest.skip("needs a working docker (LOOM_TEST_REQUIRE_DOCKER=1 makes this a failure)")
    c = Container()
    try:
        c.put(
            {
                "stubs/python3": (PYTHON3_STUB.encode(), 0o755),
                "stubs/nvidia-smi": (NVIDIA_SMI_STUB.encode(), 0o755),
                "stubs/curl": (CURL_STUB.encode(), 0o755),
                # The sampler runs with PATH=/usr/bin:/bin, where a pod has nvidia-smi.
                "usr/bin/nvidia-smi": (NVIDIA_SMI_STUB.encode(), 0o755),
                "stubs/engine-standin": (ENGINE_STANDIN.encode(), 0o755),
            }
        )
        # serve_start's part the others rely on.
        start = c.sh(
            f"set -e\nmkdir -p {bootstrap.LOOM_ROOT}\nchmod 755 {bootstrap.LOOM_ROOT}\n"
            f"echo 'sshd_ready 1.0' >{bootstrap.STAGE_FILE}\n".encode()
        )
        assert start.rc == 0, start.err
        stdin = bootstrap_stdin()
        boot1 = c.sh(stdin)
        boot2 = c.sh(stdin)
        _wait_for_reloads(c, 1)
        # serve_engine repairs WEIGHTS_DIR's parent itself, bootstrap or not.
        c.sh(b"chmod 700 /opt/loom\n")
        engine = c.sh(engine_script(), path=POD_PATH)
        check = c.sh(CHECK_SCRIPT.encode(), cwd="/")
        plugin = c.sh(PLUGIN_SCRIPT.encode(), cwd="/")  # pod fix part 1
        # The sampler (M4 D2): its pid from serve_engine's own line, and the time of
        # serve_engine's last stage.
        started = re.search(r"^loom-sys sampler started (\d+)$", engine.out, re.M)
        pid = started.group(1) if started else "0"
        last = re.findall(r"^loom-stage \S+ ([0-9.]+)$", engine.out, re.M)
        since = last[-1] if last else "0"
        script = SAMPLER_SCRIPT.replace("@PID@", pid).replace("@SINCE@", since)
        sampler = c.sh(script.encode(), cwd="/")
        # part 3 (pod fix): the compile guard, its pid from serve_engine's own line.
        started = re.search(r"^loom-sys compile_guard started (\d+)$", engine.out, re.M)
        guard_pid = started.group(1) if started else "0"
        guard = c.sh(GUARD_SCRIPT.replace("@PID@", guard_pid).encode(), cwd="/")
        fetched = c.sh(podlogs.FETCH_SCRIPT.encode(), cwd="/")
        c.sh(b"kill -KILL -- -$(cat /var/lib/loom/engine.pid)\n", cwd="/")
        stopped = c.sh(
            b"f=/var/log/loom/podstats/podstats.jsonl\n"
            b'for i in $(seq 1 120); do grep -q \'"kind":"stop"\' $f && break; sleep 0.25; done\n'
            b"tail -n 1 $f\n",
            cwd="/",
        )
        # part 3 (pod fix): the guard exits too, with its own stop line.
        guard_stopped = c.sh(
            b"f=/var/log/loom/compile-guard/compile-guard.jsonl\n"
            b'for i in $(seq 1 120); do grep -q \'"kind":"stop"\' $f && break; sleep 0.25; done\n'
            b"tail -n 1 $f\n",
            cwd="/",
        )
        # A pod an earlier (unfixed) bootstrap left with 0700 parents, re-keyed.
        c.sh(b"chmod 700 /opt/loom /etc/loom\n")
        boot3 = c.sh(stdin)
        _wait_for_reloads(c, 2)
        repaired = c.sh(
            b"stat -c 'mode %n %a %U' /opt/loom /etc/loom\n"
            b"echo reloads $(grep -c 'standin reloaded uid=10002' /opt/loom/proxy-venv.log)\n"
            b"grep 'reload failed' /opt/loom/proxy-venv.log | sed 's/^/reload_failed /' || true\n",
            cwd="/",
        )
        # The checks as each uid, failing: a venv the proxy uid cannot pass (a re-key with
        # the same bundle does not reinstall it), weights the engine uid cannot reach.
        c.sh(b"chmod 700 /opt/loom/proxy-venv\n")
        boot_denied = c.sh(stdin)
        c.sh(b"chmod 700 /opt/loom/hf\n")
        engine_denied = c.sh(engine_script(), path=POD_PATH)
        runs = [boot1, boot2, engine, check, boot3, repaired, boot_denied, engine_denied]
        runs += [sampler, fetched, stopped, plugin, guard, guard_stopped]
        yield Pod(
            boot1=boot1,
            boot2=boot2,
            engine=engine,
            check=_tagged(check.out),
            boot3=boot3,
            after_repair=_tagged(repaired.out),
            boot_denied=boot_denied,
            engine_denied=engine_denied,
            sampler=_tagged(sampler.out),
            plugin=_tagged(plugin.out),
            fetched=fetched,
            stopped=stopped,
            guard=_tagged(guard.out),
            guard_stopped=guard_stopped,
            outputs=[r.out + r.err for r in runs],
        )
    finally:
        c.remove()


# ---------------------------------------------------------------------------- the tests


def test_bootstrap_starts_the_proxy_as_loomproxy_then_reloads_it(pod: Pod) -> None:
    assert pod.boot1.rc == 0, pod.boot1.err
    assert re.search(r"^loom-proxy started \d+$", pod.boot1.out, re.M), pod.boot1.out
    assert pod.boot2.rc == 0, pod.boot2.err
    assert re.search(r"^loom-proxy reloaded \d+$", pod.boot2.out, re.M), pod.boot2.out
    assert pod.one("proxy_uid") == str(bootstrap.PROXY_UID)
    log = pod.check.get("proxylog", [])
    assert f"standin listening on 0.0.0.0:{PROXY_PORT} uid=10002" in log, log
    assert "standin reloaded uid=10002" in log, log
    # 0.0.0.0:8443, held by loomproxy.
    assert f"00000000:{PROXY_PORT:04X} 10002" in pod.check.get("listen", [])


def test_engine_starts_as_loomengine_and_reaches_its_weights(pod: Pod) -> None:
    assert pod.engine.rc == 0, pod.engine.out + pod.engine.err
    for name in ("weights_ready", "engine_started", "engine_healthy", "first_token"):
        assert re.search(rf"^loom-stage {name} ", pod.engine.out, re.M), name
    assert "loom-sys engine_isolation ok" in pod.engine.out.splitlines()
    assert pod.one("engine_uid") == str(bootstrap.ENGINE_UID)
    assert "engine-standin ok uid=10003 cwd=/var/lib/loom/engine-home" in pod.check.get(
        "enginelog", []
    )
    # Root's weights step ran from /, with PYTHONSAFEPATH, not from the engine's home.
    stub_lines = [x for x in pod.check.get("weightslog", []) if x.startswith("python3-stub")]
    assert stub_lines == ["python3-stub cwd=/ safepath=1"], pod.check.get("weightslog")
    listen = pod.check.get("listen", [])
    port = f"{bootstrap.ENGINE_PORT:04X}"
    assert f"0100007F:{port} 10003" in listen  # 127.0.0.1:8000, loomengine
    assert not [x for x in listen if x.startswith(f"00000000:{port}")]
    # Started under the pod's umask 077 too: the probe and the guard read engine.log as
    # loomengine.
    assert pod.modes({"mode": pod.check.get("logmode", [])}) == {
        "/var/log/loom": "755 root",
        "/var/log/loom/engine.log": "644 root",
    }, pod.check.get("logmode")


def test_modes_and_owners(pod: Pod) -> None:
    modes = pod.modes()
    expected = {
        "/etc/loom": "711 root",
        "/etc/loom/proxy": "700 loomproxy",
        "/opt/loom": "755 root",
        "/opt/loom/proxy-venv": "755 root",
        "/opt/loom/proxy-venv.log": "600 root",
        "/opt/loom/proxy-venv.pid": "600 root",
        "/opt/loom/hf": "755 root",
    }
    for f in ("server.crt", "server.key", "ca.crt", "token", "allow"):
        expected[f"/etc/loom/proxy/{f}"] = "600 loomproxy"  # C13
    assert modes == expected
    # The staging dir is gone: /etc/loom holds the proxy's directory only.
    assert pod.one("etc_loom_entries").split() == ["proxy"]


def test_each_uid_reaches_what_it_needs_and_nothing_else(pod: Pod) -> None:
    access = pod.access()
    expected = {f"proxy read_{f}": "yes" for f in bootstrap.PAYLOAD_FILES[:5]}
    expected |= {f"engine read_{f}": "no" for f in bootstrap.PAYLOAD_FILES[:5]}
    expected |= {
        "engine list_proxy_dir": "no",
        "engine list_etc_loom": "no",
        "engine proc1_environ": "no",
        "proxy proc1_environ": "no",
        "engine proxy_log": "no",
        "engine engine_log": "yes",  # the probe and the guard read it as loomengine
        "engine read_weights": "yes",
        "proxy exec_venv": "yes",
        "proxy write_venv": "no",
    }
    assert access == expected


def test_a_rekey_repairs_parents_an_earlier_bootstrap_left_0700(pod: Pod) -> None:
    assert pod.boot3.rc == 0, pod.boot3.err
    assert re.search(r"^loom-proxy reloaded \d+$", pod.boot3.out, re.M), pod.boot3.out
    assert pod.modes(pod.after_repair) == {"/opt/loom": "755 root", "/etc/loom": "711 root"}
    assert pod.after_repair.get("reloads") == ["2"], pod.after_repair
    assert "reload_failed" not in pod.after_repair


def test_the_pod_key_is_never_printed(pod: Pod) -> None:
    for text in pod.outputs:
        assert POD_KEY not in text


def test_the_checks_as_each_uid_fail_the_start_and_name_the_path(pod: Pod) -> None:
    assert pod.boot_denied.rc == 1, pod.boot_denied.out
    venv_bin = "/opt/loom/proxy-venv/bin/loom-podproxy"
    assert f"loom-error the proxy uid cannot run {venv_bin}" in pod.boot_denied.err
    assert "loom-proxy" not in pod.boot_denied.out
    assert pod.engine_denied.rc == 1, pod.engine_denied.out
    expected = "loom-error the engine uid cannot reach /opt/loom/hf (check its parents' modes)"
    assert expected in pod.engine_denied.err.splitlines()
    # Before the download: no weights step ran.
    assert "loom-stage weights_ready" not in pod.engine_denied.out


def test_the_sampler_runs_as_loomengine_niced_and_writes_a_line_a_second(pod: Pod) -> None:
    assert re.search(r"^loom-sys sampler started \d+$", pod.engine.out, re.M), pod.engine.out
    # Still running once the engine served its first token (checked by serve_engine).
    assert "loom-sys sampler_alive yes" in pod.engine.out.splitlines(), pod.engine.out
    assert pod.sampler.get("sampler_uid") == [str(bootstrap.ENGINE_UID)], pod.sampler
    assert pod.sampler.get("sampler_nice") == ["19"], pod.sampler
    assert pod.modes(pod.sampler) == {
        "/var/log/loom/podstats": "755 loomengine",
        "/var/log/loom/podstats/podstats.jsonl": "644 loomengine",
    }
    lines = [json.loads(x) for x in pod.sampler.get("line", [])]
    assert lines and lines[0]["kind"] == "start" and lines[0]["uid"] == bootstrap.ENGINE_UID
    assert lines[0]["nice"] == 19
    full = [x for x in lines if x["kind"] == "s" and x.get("gpu") and x.get("vllm")]
    assert len(full) >= 3, (lines, pod.sampler.get("samplerlog"))
    row = full[-1]
    assert row["gpu"][0]["i"] == 0 and row["gpu"][0]["reasons"] == "0x0000000000000001"
    # (The stand-in's /metrics also has the waiting and preemption counters the traffic
    # warm-up reads, part 2.)
    assert row["vllm"] == {
        "num_requests_running": 0.0,
        "num_requests_waiting": 0.0,
        "num_preemptions_total": 0.0,
        "kv_cache_usage_perc": 0.0,
    }, row["vllm"]
    assert row["cg_cpu"] is not None and "nr_throttled" in row["cg_cpu"], row
    assert [p[1] for p in row["procs"]] == ["engine-standin"], row["procs"]
    # The sampler's own cost, apart from the engine's (its session is not the engine's).
    assert row["self"]["cpu_s"] >= 0 and "smi_ticks" in row["self"], row["self"]
    # The engine's threads, with their run-queue counters (schedstat), listed when new.
    threads = [t for x in lines if x["kind"] == "s" for t in x["threads"]]
    assert any(t[2] == "engine-standin" and t[5] >= 0 for t in threads), threads[:5]


def test_the_log_fetch_brings_back_the_engine_proxy_and_sampler_files(pod: Pod) -> None:
    assert pod.fetched is not None and pod.fetched.rc == 0, pod.fetched
    kinds, ended = podlogs.parse_fetch(pod.fetched.out)
    assert ended
    assert b"engine-standin ok uid=10003" in kinds["engine"].data
    assert b"standin listening on 0.0.0.0:8443 uid=10002" in kinds["proxy"].data
    stats = kinds["podstats"].data.decode().splitlines()
    assert stats and json.loads(stats[0])["kind"] == "start"
    assert kinds["podstats"].files[0][1] is None  # no rotated .1 file yet
    assert not any(k.problems for k in kinds.values())


def test_the_warm_up_and_the_probe_run_as_loomengine_before_the_start_ends(pod: Pod) -> None:
    """Part 2 of the Cause A fix: pod_warmup.py runs for real against the stand-in, after
    the isolation checks, as loomengine; its records land in root's files."""
    out = pod.engine.out
    assert pod.engine.rc == 0, pod.engine.err
    assert (
        out.index("loom-sys engine_isolation ok")
        < out.index("loom-stage traffic_warm ")
        < out.index("loom-stage compile_probe ")
    ), out
    assert re.search(r"^loom-sys traffic_warm ok items=\d+ refused=0 ", out, re.M), out
    assert re.search(r"^loom-sys compile_probe clean rounds=28 seconds=", out, re.M), out
    modes = {v.rsplit(" ", 2)[0]: v.rsplit(" ", 2)[1:] for v in pod.check.get("warmupmode", [])}
    assert modes == {
        "/var/log/loom/warmup.jsonl": ["644", "root"],
        "/var/log/loom/warmup.log": ["644", "root"],
    }, modes
    records = [json.loads(x) for x in pod.check.get("warmuprec", [])]
    starts = [r for r in records if r["kind"] == "start"]
    assert [r["phase"] for r in starts] == ["warm", "probe"], records[:3]
    assert {r["uid"] for r in starts} == {bootstrap.ENGINE_UID}
    results = [r for r in records if r["kind"] == "result"]
    assert [(r["phase"], r["exit"]) for r in results] == [("warm", 0), ("probe", 0)], results
    [files] = [r for r in records if r["kind"] == "files" and r["phase"] == "probe"]
    assert files["offending"] == [] and files["compilers"] == [], files


def test_the_sampler_stops_when_the_engine_dies(pod: Pod) -> None:
    assert pod.stopped is not None
    last = json.loads(pod.stopped.out.strip().splitlines()[-1])
    assert last["kind"] == "stop" and last["why"] == "the engine is gone", last


# ---------------------------------------------------------------------------- pod fix part 1


def test_the_plugin_is_root_owned_readable_and_unwritable_by_loomengine(pod: Pod) -> None:
    d = "/opt/loom/vllm-plugin"
    assert pod.modes(pod.plugin) == {
        d: "755 root",
        f"{d}/loom_vllm_warmup": "755 root",
        f"{d}/loom_vllm_warmup/__init__.py": "644 root",
        f"{d}/loom_vllm_warmup-1.0.dist-info": "755 root",
        f"{d}/loom_vllm_warmup-1.0.dist-info/METADATA": "644 root",
        f"{d}/loom_vllm_warmup-1.0.dist-info/entry_points.txt": "644 root",
    }, pod.plugin
    access = dict(v.split() for v in pod.plugin.get("access", []))
    assert access == {
        "read_package": "yes",
        "read_entry_points": "yes",
        "write_dir": "no",
        "write_package_dir": "no",
        "write_dist_info": "no",
        "write_file": "no",
    }
    # The engine imported the package as loomengine, which could leave no bytecode there.
    assert pod.plugin.get("pkgentry") == ["__init__.py"], pod.plugin


def test_the_engine_finds_the_plugin_and_its_check_passes(pod: Pod) -> None:
    out = pod.engine.out.splitlines()
    assert "loom-sys engine_pythonpath /opt/loom/vllm-plugin" in out, pod.engine.out
    assert "loom-sys vllm_plugins loom_sampler_warmup" in out, pod.engine.out
    assert "loom-sys jit_warmup keys=120 seconds=1.00 num_sm=142 max_num_seqs=256 ranks=1" in out, (
        pod.engine.out
    )
    assert re.search(r"^loom-stage jit_warmup_checked ", pod.engine.out, re.M)
    plugin = "/opt/loom/vllm-plugin/loom_vllm_warmup/__init__.py"
    assert f"engine-standin plugin loom_vllm_warmup:register {plugin}" in pod.check["enginelog"], (
        pod.check.get("enginelog")
    )


# ---------------------------------------------------------------------------- part 3


def test_the_compile_guard_runs_as_loomengine_niced_and_names_a_new_file(pod: Pod) -> None:
    assert re.search(r"^loom-sys compile_guard started \d+$", pod.engine.out, re.M), pod.engine.out
    assert pod.guard.get("guard_uid") == [str(bootstrap.ENGINE_UID)], pod.guard
    assert pod.guard.get("guard_nice") == ["19"], pod.guard
    assert pod.modes(pod.guard) == {
        "/var/log/loom/compile-guard": "755 loomengine",
        "/var/log/loom/compile-guard/compile-guard.jsonl": "644 loomengine",
    }
    lines = [json.loads(x) for x in pod.guard.get("line", [])]
    assert lines and lines[0]["kind"] == "start", (lines, pod.guard.get("guardlog"))
    assert lines[0]["uid"] == bootstrap.ENGINE_UID and lines[0]["nice"] == 19
    assert lines[0]["watch"] == ["/var/lib/loom/engine-home", "/tmp"]
    # It reads engine.log as loomengine (no `unreadable` line).
    assert not [x for x in lines if x["kind"] == "unreadable"], lines
    # The engine home's (another process may write under /tmp in the container).
    files = [
        x
        for x in lines
        if x["kind"] == "sign"
        and x["sign"] == "file"
        and x["path"].startswith("/var/lib/loom/engine-home/")
    ]
    # (A walk that met the file half-written names it again once written: a set.)
    assert {x["path"] for x in files} == {
        "/var/lib/loom/engine-home/.cache/triton/AB/_standin_kernel.cubin"
    }, lines
    assert files[0]["class"] == "binary" and files[0]["kernel"] == "_standin_kernel"
    known = {x["path"] for x in lines if x["kind"] == "known"}
    assert known == {"/var/lib/loom/engine-home/.config/vllm/usage_stats.json"}, lines
    # Started after the engine's own cache probe file: that one is never a sign.
    assert not [x for x in lines if "probe" in json.dumps(x)]
    # Its baseline is the clean probe's mark: files since just before the probe's first
    # look, engine.log from the probe's end, so nothing falls between the two.
    records = [json.loads(x) for x in pod.check.get("warmuprec", [])]
    [probe] = [r for r in records if r["kind"] == "files" and r["phase"] == "probe"]
    assert lines[0]["since"] == pytest.approx(probe["guard_since"], abs=0.001), (lines[0], probe)
    assert lines[0]["log_offset"] == probe["log_end"], (lines[0], probe)


def test_the_log_fetch_brings_back_the_guards_file(pod: Pod) -> None:
    assert pod.fetched is not None and pod.fetched.rc == 0, pod.fetched
    kinds, ended = podlogs.parse_fetch(pod.fetched.out)
    assert ended
    guard = kinds["compile_guard"]
    assert guard.files[0] == ("/var/log/loom/compile-guard/compile-guard.jsonl.1", None)
    assert b"_standin_kernel.cubin" in guard.data
    assert json.loads(guard.data.decode().splitlines()[0])["kind"] == "start"
    # The traffic warm-up's record (part 2), root's file, comes back too.
    [(path, size)] = kinds["warmup"].files
    assert path == "/var/log/loom/warmup.jsonl" and size, kinds["warmup"].files
    records = [json.loads(x) for x in kinds["warmup"].data.decode().splitlines()]
    starts = [r["phase"] for r in records if r["kind"] == "start"]
    assert starts == ["warm", "probe"], records[:3]
    assert not any(k.problems for k in kinds.values())


def test_the_compile_guard_stops_when_the_engine_dies(pod: Pod) -> None:
    assert pod.guard_stopped is not None
    last = json.loads(pod.guard_stopped.out.strip().splitlines()[-1])
    assert last["kind"] == "stop" and last["why"] == "the engine is gone", last
    assert last["signs"] >= 1


def test_the_samplers_start_line_has_the_allowed_runpod_facts_only(pod: Pod) -> None:
    lines = [json.loads(x) for x in pod.sampler.get("line", [])]
    assert lines and lines[0]["kind"] == "start"
    # The container's PID 1 has RUNPOD_POD_ID and RUNPOD_API_KEY.
    assert lines[0]["pod_env"] == {"RUNPOD_POD_ID": "podrootpod0001"}
    assert POD_KEY not in json.dumps(lines)
