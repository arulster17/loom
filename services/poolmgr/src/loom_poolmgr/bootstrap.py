"""Bootstrapping a serving pod over SSH (docs/phase1-m2-spec.md §5 "Bootstrap", §9).

The pod exec
------------
The manager talks to a pod only through `loom_bench.providers.runpod_ssh.SshExec`:

    async def run(self, target: SshTarget, script: str, *, timeout_s: float) -> ExecResult

`script` is everything the pod's `bash -s` reads on stdin; the result is ssh's exit
status (255: could not connect), stdout and stderr. In production it is `OpenSshExec`;
the local backend has its own (it writes the delivered files directly); tests use
`loom_poolmgr.testing.FakeServingExec`. `target` is `SshTarget(host=<Endpoints.ip>,
port=<Endpoints.ssh_port>, key_path=<LOOM_POOLMGR_SSH_KEY>, known_hosts=<per pod>)`.

The kinds of call (a fake must answer each; the order is at the end):

1. **SSH probe**, until it answers: `script == SSH_PROBE` (`"echo loom-online\\n"`).
   Answer `(0, "loom-online\\n", "")` once sshd is up, `(255, "", ...)` before.
2. **serve_bootstrap**, a direct `run` (never detached), `timeout_s=BOOTSTRAP_CALL_TIMEOUT_S`.
   `script == bootstrap_stdin(rendered, files)`: the rendered `serve_bootstrap` script,
   then a line `PAYLOAD_MARKER` (`loom-payload-v1`), then base64 (76-column lines) of an
   uncompressed tar archive. `split_payload(script)` returns `(rendered script,
   {name: bytes})`. The archive holds exactly `PAYLOAD_FILES`:

   - `server.crt`: the pod's server certificate (PEM; SAN DNS = pod id, serverAuth);
   - `server.key`: its private key (PEM, PKCS#8);
   - `ca.crt`: the pod's client-trust bundle, one or more CA certificates (client
     certificates must chain to one of them): the manager's trust bundle (both CAs
     during a pod CA rollover), else the Loom pod CA;
   - `token`: the pod token (`X-Loom-Pod-Token`), one line;
   - `allow`: the proxy allowlist, one CIDR per line: `gateway_egress_cidrs`, or, when
     that is empty (allowed only for `local`/`fake`), `LOOPBACK_ALLOW`;
   - `proxy-bundle`: the pinned `loom-podproxy` bundle tarball (sha256 =
     `BUNDLE_SHA256`).

   Success: rc 0 and a stdout line `loom-proxy started <pid>` (first run) or
   `loom-proxy reloaded <pid>` (the proxy was running: files replaced, SIGHUP sent).
   A fake starts (or reloads) a real `loom-podproxy` from the files here.
3. **serve_engine**, through `run_detached` (`ctl_root=CTL_ROOT`): the launch, poll,
   stderr-tail and collect calls exactly as the bench's `FakePodExec` answers them (the
   rendered script is the body of the launch call's `<<'LOOM_RUN_EOF'` heredoc). No
   secrets. Success: rc 0; stdout carries `loom-stage <name> <epoch>` lines
   (`weights_ready`, `engine_started`, `engine_healthy`, `jit_warmup_checked` (vLLM
   only: the sampler warm-up plugin ran in every rank), `first_token`, plus
   serve_start's `image_pulled`, `sshd_ready` replayed) and `loom-sys engine_isolation ok`
   (and `loom-sys sampler started <pid>` or `loom-sys sampler none: <why>`, then
   `loom-sys sampler_alive yes` or `no: <why>`; `loom-sys vllm_plugins <names>`,
   `loom-sys engine_pythonpath <path>`, and `loom-sys jit_warmup keys=K seconds=S
   num_sm=N max_num_seqs=M ranks=R` or `loom-sys jit_warmup none: not a vLLM engine`:
   information), then, after the isolation checks, the traffic warm-up's stage
   `traffic_warm` (with `loom-sys traffic_warm ok ...`) and the compile probe's stage
   `compile_probe` (with `loom-sys compile_probe clean rounds=<n> seconds=<s>`;
   `scripts/pod_warmup.py`), then `loom-sys compile_guard started <pid>` or
   `loom-sys compile_guard none: <why>` (information); the local backend prints
   `loom-sys jit_warmup not measured: mock engine`, `loom-sys traffic_warm not
   measured: mock engine` and `loom-sys compile_probe not measured: mock engine`
   instead, and none of those stages. `start_engine` logs every `loom-sys` line of a
   start that ended (rc 0) at INFO, one manager log line per start: the pod's copy of
   stdout is deleted, so that line is where these facts are kept.
   Failure: rc 1, stderr a log tail and then `loom-error <reason>` (`EngineStartFailed`).
   The script ends by `START_TIMEOUT_S`, `ENGINE_SCRIPT_MARGIN_S` before the manager's
   bootstrap deadline.
4. **serve_lease**, a direct `run`, `timeout_s=LEASE_CALL_TIMEOUT_S`, the rendered script
   only (no payload); `script_var(script, "LEASE_EPOCH")` is the new epoch. Success: rc 0
   and `loom-lease <epoch>` on stdout. Also run every `lease_renew_every_s` after
   bootstrap.
5. **Pod logs**, only from a manager with `pod_log_archive` (the `runpod` provider), once
   before it terminates a pod it can reach: a direct `run`, `script ==
   loom_poolmgr.podlogs.FETCH_SCRIPT`, `timeout_s=POD_LOGS_TIMEOUT_S`. stdout as
   `podlogs.parse_fetch` reads it; any answer (a failure too) lets the termination go on.

**Re-key** runs serve_bootstrap again with a new payload (same bundle). Adoption after a
restart sends a new token and server certificate, then runs serve_lease; certificate
renewal sends a new certificate with the pod's current token, so the gateway's cached
pool hash stays valid across the reload. A fake must replace the files and reload its
proxy, keeping open connections.

`loom_poolmgr.scripts.script_name(script)` says which template a rendered script is;
`script_var(script, NAME)` reads one of its variables. Secrets appear only in the
serve_bootstrap payload: never in a rendered script's variables, a command line, the pod env, a log
line or Postgres.

Bootstrap order (§5): wait for RUNNING and the 22/proxy port mappings; probe SSH;
serve_lease (the first renewal: from now on the lease file exists); serve_bootstrap;
serve_engine; then, from the manager, proxy `GET /health` and a one-token
`POST /v1/completions` (`loom_poolmgr.health`); the row goes `ready`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import re
import tarfile
import textwrap
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from loom_bench.engines import engine_process_argv, launch_weights, render_launch
from loom_bench.providers import runpod_layout
from loom_bench.providers.aws_ssm import parse_markers
from loom_bench.providers.base import EngineLaunch
from loom_bench.providers.runpod_api import GRAPHQL_URL
from loom_bench.providers.runpod_ssh import (
    DEFAULT_CTL_ROOT,
    SSH_UNREACHABLE,
    RemoteCommandError,
    SshExec,
    SshTarget,
    run_detached,
)
from loom_bench.providers.weights import checkpoint_sizes, fetch_bytes
from loom_poolmgr import scripts
from loom_poolmgr.provider import Deployment

log = logging.getLogger(__name__)

SSH_PROBE = "echo loom-online\n"
PAYLOAD_MARKER = "loom-payload-v1"
PAYLOAD_FILES = ("server.crt", "server.key", "ca.crt", "token", "allow", "proxy-bundle")
CTL_ROOT = DEFAULT_CTL_ROOT
BOOTSTRAP_CALL_TIMEOUT_S = 600.0
LEASE_CALL_TIMEOUT_S = 60.0
PROBE_CALL_TIMEOUT_S = 30.0
PROMPT_TOKENS_DETAILS = "--enable-prompt-tokens-details"
# Pod fix part 1: vLLM logs each JIT compile after its warm-up with the kernel and its
# constants (`vllm/utils/jit_monitor.py`), so a compile in traffic names what the warm-up
# missed. It only logs; `--jit-monitor-mode` stays at its default, `warn` (`error` would
# raise inside the engine).
JIT_MONITOR_VERBOSE = "--jit-monitor-verbose"
# Each SSH call `run_detached` makes for serve_engine (its launch, polls and reads) may
# take this long; one that does not finish counts as a connection failure and is retried
# after a poll.
ENGINE_CALL_TIMEOUT_S = 60.0
# How far serve_engine may run past its own deadline before it exits: a /health check
# (curl --max-time 10) and its 2 s sleep, then the log tail.
ENGINE_SCRIPT_OVERRUN_S = 15
# serve_engine's own deadline (START_TIMEOUT_S) is what is left of the bootstrap when the
# manager renders it, less this, so a start that hangs fails on the pod, with its log
# tail, before the manager's deadline ends it with none (bench smoke bb8c6d53). The
# script counts from when it starts on the pod, so the margin covers a launch call that
# hangs to ENGINE_CALL_TIMEOUT_S and is retried after a poll (60 + 5 s), the script's
# ENGINE_SCRIPT_OVERRUN_S, and the poll that sees it exit (5 s and a round trip): 85 s
# and more, rounded up. A failure the script reported and the manager read after its
# deadline anyway (slower SSH) still keeps its reason (`start_engine`'s
# `deadline_errors`).
ENGINE_SCRIPT_MARGIN_S = 120
# How long one nvidia-smi call in serve_engine may take (it can hang on a broken GPU).
# PR #62 gives the bench's start_engine the same guard.
SMI_TIMEOUT_S = 120
# serve_engine's weight download stall guard, as the bench's start_engine has it
# (`loom_bench.providers.runpod`, same numbers and reasons): under
# WEIGHTS_MIN_PROGRESS_BYTES added to the weights cache within WEIGHTS_STALL_S is a stall
# (a trickle too); the download is killed and started again, at most WEIGHTS_RESTARTS
# times, before the start fails. An attempt that exits non-zero is restarted too, unless
# its error is lasting (HTTP 401, 403 or 404); attempts alternate the xet and HTTP
# transports, and hf_xet's read timeout is 30 s (its default, 300 s, outlasts the stall
# window), so each transport retries a dead connection itself first. SMI_TIMEOUT_S plus
# (1 + WEIGHTS_RESTARTS) stall windows (600 s) fit M4's serve_engine window (the pause
# before a restart after a failure counts against the next attempt's window), so a
# download stalled from its first byte fails on this guard, with its log tail, before
# the script's deadline.
WEIGHTS_STALL_S = 120
WEIGHTS_MIN_PROGRESS_BYTES = 64 * 1024 * 1024
WEIGHTS_RESTARTS = 3
# serve_engine's too-slow check, as the bench's (`loom_bench.providers.runpod`, same
# number and reasons): from its second WEIGHTS_STALL_S window on, a download whose bytes
# left (WEIGHTS_EXPECTED_BYTES: the registry row's `hf.size_bytes`) cannot finish at its
# measured rate within 5/4 of the time to START_TIMEOUT_S less this allowance (kept for
# the engine) is restarted once on the other transport, then fails the start with the
# measured and needed rates (at once, with no restart, when under WEIGHTS_STALL_S is left
# to the deadline less the allowance). M4's bootstrap_timeout_s (1200 s) needs ~84-145
# MB/s for the 70B FP8's 72.7 GB; a 6 MB/s host (EU-NL-1, 2026-12-04) now fails about
# 8 min into serve_engine (two windows, the restart, two more) instead of at its
# deadline. 60 s is under every measured engine start (8B 80-150 s, 70B 133-139 s), so
# the check errs toward letting a download run. serve_engine gets no rate floor
# (WEIGHTS_MIN_BYTES_PER_S 0): its deadline is the bootstrap's, which the check sees.
WEIGHTS_ENGINE_ALLOWANCE_S = 60
# The most of serve_engine's stderr tail the manager logs (its fail_log tails are 50 or
# 100 lines).
ENGINE_LOG_TAIL_CHARS = 20_000

# Fixed pod paths and ids (the values rendered into the scripts).
LEASE_FILE = "/run/loom/lease"
LEASE_POLL_S = 30
LOOM_ROOT = "/var/lib/loom"
STAGE_FILE = "/var/lib/loom/stages"
SSH_DIR = "/root/.ssh"
SSHD_CONFIG = "/var/lib/loom/sshd_config"
PROXY_DIR = "/etc/loom/proxy"
PROXY_VENV = "/opt/loom/proxy-venv"
ENGINE_PORT = 8000
UPSTREAM = f"127.0.0.1:{ENGINE_PORT}"
PROXY_UID = 10002
ENGINE_UID = 10003
# Loopback only: the allowlist for local/fake providers with no gateway_egress_cidrs.
LOOPBACK_ALLOW = ("127.0.0.0/8", "::1/128")


@dataclass(frozen=True)
class ProxyBundle:
    """The pinned `loom-podproxy` bundle (`loom-podproxy-bundle`, §9) and its sha256 from
    `config/serving-artifacts.lock`."""

    data: bytes
    sha256: str

    @classmethod
    def load(cls, path: Path, sha256: str) -> ProxyBundle:
        """Read `path` and check it against `sha256`."""
        data = path.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256.strip().lower():
            raise ValueError(f"{path}: sha256 {actual} does not match the lock's {sha256}")
        return cls(data, actual)

    def __repr__(self) -> str:
        return f"ProxyBundle({len(self.data)} bytes, sha256={self.sha256})"


@dataclass(frozen=True)
class PodSecrets:
    """What serve_bootstrap delivers (PEM bytes and the token). Never logged or stored."""

    server_cert: bytes
    server_key: bytes
    ca_cert: bytes
    token: str
    allow: tuple[str, ...]

    def __repr__(self) -> str:
        return "PodSecrets(<redacted>)"


def payload_files(secrets: PodSecrets, bundle: ProxyBundle) -> dict[str, bytes]:
    """The payload members (`PAYLOAD_FILES`) for one bootstrap or re-key."""
    if not secrets.allow:
        raise ValueError("an empty allowlist would refuse every connection")
    return {
        "server.crt": secrets.server_cert,
        "server.key": secrets.server_key,
        "ca.crt": secrets.ca_cert,
        "token": secrets.token.encode() + b"\n",
        "allow": "".join(f"{cidr}\n" for cidr in secrets.allow).encode(),
        "proxy-bundle": bundle.data,
    }


def encode_payload(files: Mapping[str, bytes]) -> str:
    """Base64 (76-column lines) of an uncompressed tar archive of `files`, members in
    `PAYLOAD_FILES` order, mode 0600, owner root, mtime 0."""
    if set(files) != set(PAYLOAD_FILES):
        raise ValueError(f"payload must hold exactly {PAYLOAD_FILES}, got {sorted(files)}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in PAYLOAD_FILES:
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(data))
    return "\n".join(textwrap.wrap(base64.b64encode(buf.getvalue()).decode(), 76)) + "\n"


def decode_payload(text: str) -> dict[str, bytes]:
    """`encode_payload`'s inverse."""
    raw = base64.b64decode("".join(text.split()), validate=True)
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar.getmembers():
            if not member.isfile() or "/" in member.name:
                raise ValueError(f"unexpected payload member {member.name!r}")
            f = tar.extractfile(member)
            assert f is not None
            out[member.name] = f.read()
    return out


def bootstrap_stdin(script: str, files: Mapping[str, bytes]) -> str:
    """What serve_bootstrap's `bash -s` reads: the rendered script, the marker line, the
    payload."""
    if not script.endswith("\n"):
        script += "\n"
    return f"{script}{PAYLOAD_MARKER}\n{encode_payload(files)}"


def split_payload(stdin: str) -> tuple[str, dict[str, bytes]]:
    """(rendered script, payload files) from a serve_bootstrap stdin; a stdin with no
    payload gives an empty dict."""
    marker = f"\n{PAYLOAD_MARKER}\n"
    head, sep, tail = stdin.partition(marker)
    if not sep:
        return stdin, {}
    return head + "\n", decode_payload(tail)


def ssh_target(endpoints_ip: str, ssh_port: int, key_path: Path, known_hosts: Path) -> SshTarget:
    """The `SshTarget` for a pod (no ControlMaster: calls are few and short)."""
    return SshTarget(host=endpoints_ip, port=ssh_port, key_path=key_path, known_hosts=known_hosts)


class BootstrapError(RuntimeError):
    """A bootstrap step failed (the message never holds a secret)."""


_ERROR_RE = re.compile(r"^loom-error (.*)$", re.MULTILINE)
# The end of the log tail kept in an EngineStartFailed message (the manager's failure
# column holds 500 characters, the reason first).
_TAIL_IN_MESSAGE = 300


class EngineStartFailed(BootstrapError):
    """serve_engine exited non-zero with a `loom-error` line: the message is the reason,
    then the end of the log tail before it; `stderr` holds the whole tail (no secrets:
    serve_engine carries none)."""

    def __init__(self, returncode: int | None, stdout: str, stderr: str) -> None:
        found = list(_ERROR_RE.finditer(stderr))
        if not found:
            raise ValueError("serve_engine's stderr has no loom-error line")
        last = found[-1]  # the script's own reason; earlier ones are in the log it quotes
        reason = last.group(1).strip()
        status = "timed out" if returncode is None else f"exited {returncode}"
        before = stderr[: last.start()]
        tail = " | ".join(line.strip() for line in before.splitlines() if line.strip())
        if len(tail) > _TAIL_IN_MESSAGE:
            tail = "..." + tail[-_TAIL_IN_MESSAGE:]
        message = f"serve_engine {status}: {reason}"
        super().__init__(f"{message}; log: {tail}" if tail else message)
        self.returncode = returncode
        self.reason = reason
        self.stdout = stdout
        self.stderr = stderr


def reported_failure(err: RemoteCommandError) -> EngineStartFailed | None:
    """serve_engine's failure as the script reported it (a `loom-error` line in its
    stderr tail), or None when it reported none (killed by a signal, SSH unreachable, a
    timeout with nothing said): that one stays the `RemoteCommandError` it is."""
    if _ERROR_RE.search(err.stderr) is None:
        return None
    return EngineStartFailed(err.returncode, err.stdout, err.stderr)


def bootstrap_script(bundle: ProxyBundle, *, proxy_port: int) -> str:
    """The rendered serve_bootstrap (no secrets: they follow it on stdin)."""
    return scripts.render(
        "serve_bootstrap",
        PROXY_DIR=PROXY_DIR,
        PROXY_VENV=PROXY_VENV,
        PROXY_PORT=proxy_port,
        UPSTREAM=UPSTREAM,
        BUNDLE_SHA256=bundle.sha256,
        PROXY_UID=PROXY_UID,
        ENGINE_UID=ENGINE_UID,
    )


def lease_script(lease_epoch: int) -> str:
    """The rendered serve_lease moving the pod's lease to `lease_epoch`."""
    return scripts.render("serve_lease", LEASE_FILE=LEASE_FILE, LEASE_EPOCH=int(lease_epoch))


def start_command(graphql_url: str = GRAPHQL_URL) -> str:
    """The rendered serve_start (the pod's start command, RunPod's `cmd`)."""
    return scripts.render(
        "serve_start",
        LEASE_FILE=LEASE_FILE,
        LEASE_POLL_S=LEASE_POLL_S,
        STAGE_FILE=STAGE_FILE,
        LOOM_ROOT=LOOM_ROOT,
        SSH_DIR=SSH_DIR,
        SSHD_CONFIG=SSHD_CONFIG,
        GRAPHQL_URL=graphql_url,
    )


def engine_launch(model: Deployment) -> EngineLaunch:
    """The registry row's launch with the serving config's `engine_env`."""
    launch = render_launch(model.spec)
    return launch.model_copy(update={"env": {**launch.env, **model.served.engine_env}})


def engine_script(
    model: Deployment, *, stall_s: int, ready_timeout_s: int, start_timeout_s: int
) -> str:
    """The rendered serve_engine for `model` (no secrets): the bench's launch, bound to
    loopback, plus `--enable-prompt-tokens-details` for vLLM (plan §9), the pod's 1 s
    sampler (`scripts/pod_sampler.py`), the traffic warm-up and compile probe before
    ready (`scripts/pod_warmup.py`), and the compile guard after ready
    (`scripts/pod_compile_guard.py`). For vLLM also the sampler warm-up plugin
    (`scripts/vllm_plugin/`, checked in each of the tp x pp ranks) and
    `--jit-monitor-verbose` (pod fix part 1). The script ends by `start_timeout_s` (the
    manager sets it before its own bootstrap deadline)."""
    launch = engine_launch(model)
    argv = engine_process_argv(launch, host="127.0.0.1")
    if launch.engine == "vllm" and PROMPT_TOKENS_DETAILS not in argv:
        argv.append(PROMPT_TOKENS_DETAILS)
    # Pod fix part 1: the vLLM-only flag and the ranks serve_engine expects the plugin's
    # lines from (0: not vLLM, no plugin).
    jit_warmup_ranks = 0
    if launch.engine == "vllm":
        if JIT_MONITOR_VERBOSE not in argv:
            argv.append(JIT_MONITOR_VERBOSE)
        jit_warmup_ranks = model.spec.parallelism.tp * model.spec.parallelism.pp
    fetch = launch_weights(launch)
    return scripts.render(
        "serve_engine",
        WARM=0,
        FETCH_WEIGHTS=[x for pair in fetch for x in pair],
        CACHED_WEIGHTS=[],
        WEIGHTS_DIR=runpod_layout.WEIGHTS_DIR,
        PORT=ENGINE_PORT,
        SERVED_MODEL=launch.served_model,
        READY_TIMEOUT_S=int(ready_timeout_s),
        ENGINE_STALL_S=int(stall_s),
        WEIGHTS_STALL_S=WEIGHTS_STALL_S,
        WEIGHTS_MIN_PROGRESS_BYTES=WEIGHTS_MIN_PROGRESS_BYTES,
        WEIGHTS_RESTARTS=WEIGHTS_RESTARTS,
        # The registry row's checkpoint only: a speculative draft's size is unknown, which
        # turns the check off (`fetch_bytes`).
        WEIGHTS_EXPECTED_BYTES=fetch_bytes(fetch, checkpoint_sizes([model.spec])),
        WEIGHTS_ENGINE_ALLOWANCE_S=WEIGHTS_ENGINE_ALLOWANCE_S,
        WEIGHTS_MIN_BYTES_PER_S=0,
        START_TIMEOUT_S=int(start_timeout_s),
        SMI_TIMEOUT_S=SMI_TIMEOUT_S,
        LOG_DIR=runpod_layout.LOG_DIR,
        STAGE_FILE=STAGE_FILE,
        ENGINE_ENV=[f"{k}={v}" for k, v in sorted(launch.env.items())],
        ENGINE_CMD=argv,
        ENGINE_PIDFILE=runpod_layout.ENGINE_PIDFILE,
        PROC1_ENVIRON=runpod_layout.PROC1_ENVIRON,
        SCAN_DIRS=list(runpod_layout.SECRET_SCAN_DIRS),
        ENGINE_UID=ENGINE_UID,
        PROXY_DIR=PROXY_DIR,
        SAMPLER_B64=scripts.sampler_b64(),
        PLUGIN_B64=scripts.plugin_b64(),
        JIT_WARMUP_RANKS=jit_warmup_ranks,
        # Part 2 of the Cause A fix: the traffic warm-up and compile probe before ready.
        WARMUP_B64=scripts.warmup_b64(),
        # Part 3 of the pod fix: the compile guard after ready (`scripts/pod_compile_guard.py`).
        GUARD_B64=scripts.guard_b64(),
    )


async def wait_for_ssh(
    pod_exec: SshExec,
    target: SshTarget,
    *,
    timeout_s: float,
    poll_s: float,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    check: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Probe with `SSH_PROBE` until sshd answers; `TimeoutError` after `timeout_s` (on
    `clock`). `check` runs between probes and raises when the pod is lost."""
    deadline = clock() + timeout_s
    while True:
        res = await pod_exec.run(target, SSH_PROBE, timeout_s=PROBE_CALL_TIMEOUT_S)
        if res.returncode == 0 and "loom-online" in res.stdout:
            return
        if res.returncode != SSH_UNREACHABLE:
            raise BootstrapError(f"SSH probe exited {res.returncode}")
        if check is not None:
            await check()
        if clock() >= deadline:
            raise TimeoutError(f"SSH not reachable after {timeout_s:.0f} s")
        await sleep(poll_s)


_PROXY_RE = re.compile(r"^loom-proxy (started|reloaded) (\d+)$", re.MULTILINE)


async def deliver(
    pod_exec: SshExec,
    target: SshTarget,
    secrets: PodSecrets,
    bundle: ProxyBundle,
    *,
    proxy_port: int,
) -> str:
    """Run serve_bootstrap with the payload; returns `started` or `reloaded`. Raises
    `RemoteCommandError` on a non-zero exit (stderr is the script's own, never the
    payload)."""
    stdin = bootstrap_stdin(
        bootstrap_script(bundle, proxy_port=proxy_port), payload_files(secrets, bundle)
    )
    res = await pod_exec.run(target, stdin, timeout_s=BOOTSTRAP_CALL_TIMEOUT_S)
    if res.returncode != 0:
        raise RemoteCommandError("serve_bootstrap", res.returncode, res.stdout, res.stderr)
    m = _PROXY_RE.search(res.stdout)
    if m is None:
        raise RemoteCommandError("serve_bootstrap: no proxy line", 0, res.stdout, res.stderr)
    return m.group(1)


async def start_engine(
    pod_exec: SshExec,
    target: SshTarget,
    script: str,
    *,
    timeout_s: float,
    poll_s: float,
    check_host: Callable[[], Awaitable[None]],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    deadline_errors: tuple[type[Exception], ...] = (),
    label: str = "",
) -> dict[str, float]:
    """Run the rendered serve_engine detached; returns the stage epochs it reported.

    `run_detached`'s own deadline is real time (`timeout_s`); callers on an injected clock
    enforce theirs in `check_host`, which runs every poll. A failure the script reports
    (its `loom-error` line, after a log tail) raises `EngineStartFailed`; any other
    `RemoteCommandError` passes through. `check_host`'s exception wins over the script's
    result, except one of `deadline_errors` raised once that result is read: a failure
    the script reported before the caller's deadline, and read just after it, keeps its
    reason and log (`EngineStartFailed`, from the deadline error).

    Its `loom-sys` facts (the plugin names, the engine's PYTHONPATH, the JIT warm-up's
    counts, the sampler's and the compile guard's starts) are logged at INFO, one line,
    after `label` (the caller's pod; by default the SSH target), whenever the script
    ended with rc 0: `run_detached` deletes the pod's copy of stdout, and nothing else
    keeps them."""
    try:
        stdout = await run_detached(
            pod_exec,
            target,
            script,
            what="serve_engine",
            timeout_s=timeout_s,
            poll_s=poll_s,
            check_host=check_host,
            ctl_root=CTL_ROOT,
            call_timeout_s=ENGINE_CALL_TIMEOUT_S,
            sleep=sleep,
        )
    except RemoteCommandError as e:
        failed = reported_failure(e)
        if failed is None:
            raise
        raise failed from e
    except deadline_errors as e:
        # run_detached keeps a nonzero exit it read as the cause of check_host's exception.
        result = e.__cause__
        failed = reported_failure(result) if isinstance(result, RemoteCommandError) else None
        if failed is None:
            raise
        raise failed from e
    stages, system = parse_markers(stdout)
    facts = "; ".join(f"{k} {v}" for k, v in system.items())
    log.info("%s: serve_engine facts: %s", label or f"{target.host}:{target.port}", facts)
    if system.get("engine_isolation") != "ok":
        raise BootstrapError("serve_engine did not prove the engine's isolation")
    return stages
