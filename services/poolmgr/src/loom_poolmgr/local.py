"""The `local` backend (docs/phase1-m2-spec.md §9): pods as subprocess pairs, for compose.

Each "pod" is the bench mock engine (`python -m loom_bench.mock`) on a loopback port plus
a real `loom-podproxy` in front of it, with the certificate, token and allowlist the
manager delivers, both subprocesses of the manager. `LocalServing` is the
`ServingProvider`; `LocalServing.exec` is the matching `SshExec`, which answers the pod
exec protocol of `loom_poolmgr.bootstrap` without SSH: it writes the delivered files
into the pod's directory and starts (or SIGHUPs) the proxy, starts the engine for
serve_engine, and records serve_lease's epoch. The create, health, drain, idle and pool
hash code in the manager is the same as for RunPod. The backend holds each pod's proxy and
engine ports from `create` until the pod is dropped (`_reserve`).

`cold_start_s` (`LOOM_POOLMGR_LOCAL_COLD_START_S`) delays a pod's `RUNNING` status, as
an image pull would. `no_capacity` makes every create raise `NoCapacity` (the
acceptance's switch, set from outside by `loom-poolmgr local-capacity off`). The proxies
listen on `bind` and are advertised at `host` (in compose: `0.0.0.0` and the poolmgr
service's name, with CIDRs inside the compose network's fixed subnet added to their
allowlist by `LOOM_POOLMGR_ALLOW_CIDRS`).

Needs the bench's `mock` extra (FastAPI, uvicorn) installed next to the manager.

A pod's `proxy.log` outlives the pod (acceptance B20, docs/runbook-pod-ca.md "With the
mock backend"): `terminate` (the manager's drain or replacement, and `aclose` on the
manager's shutdown) stops the proxy, appends the manager's own last line
(`ARCHIVED_MARK`) and moves the file to `log_archive` as
`<UTC time>-<pod id>-proxy.log`, before it deletes the pod's directory. Its `engine.log`
goes the same way, the same moment, as `<UTC time>-<pod id>-engine.log` ended by
`ENGINE_ARCHIVED_MARK` (M4 decision D2, 2026-12-09: a pod's engine log is kept as its
proxy log is). `aclose` stops all pods at once, so the shutdown fits compose's
`stop_grace_period` (60 s on the box). A manager killed before that (SIGKILL) leaves pod
directories behind: the next manager, once it holds its lock, archives their logs ended
by `LEFTOVER_MARK` (`ENGINE_LEFTOVER_MARK`) instead (`archive_leftovers`), kept but not
known to be complete. A file that cannot be archived keeps its directory. The archive
keeps, per kind, the newest `ARCHIVE_KEEP_FILES` files within `ARCHIVE_KEEP_BYTES` (the
newest file always; `loom_poolmgr.podlogs`). In compose the archive is
`$LOOM_POOLMGR_STATE_DIR/pod-logs`, on the box `/var/lib/loom/poolmgr/pod-logs` (a host
directory: it survives the manager container's recreate).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import itertools
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from loom_bench.providers.runpod_ssh import SSH_UNREACHABLE, ExecResult, SshTarget
from loom_poolmgr import scripts
from loom_poolmgr.bootstrap import PAYLOAD_FILES, SSH_PROBE, split_payload
from loom_poolmgr.podlogs import (
    ARCHIVE_KEEP_BYTES,
    ARCHIVE_KEEP_FILES,
    ENGINE_SUFFIX,
    PROXY_SUFFIX,
    log_stamp,
    prune_archive,
)
from loom_poolmgr.provider import (
    POD_NAME_RE,
    Deployment,
    Endpoints,
    NoCapacity,
    PodInfo,
)

log = logging.getLogger(__name__)

_PROXY_FILES = ("server.crt", "server.key", "ca.crt", "token", "allow")
# The proxy log archive (module docstring). The mark ends every archived file: written by
# the manager after the proxy exited, so every line the proxy wrote comes before it.
ARCHIVED_MARK = "proxy stopped; log archived by the manager"
# A pod directory left by a killed manager (`LocalServing.archive_leftovers`): kept, but
# its proxy was never stopped by the manager, so the file is not known to be complete.
LEFTOVER_MARK = "found at the manager's start; the manager did not stop this proxy"
# The engine's log, the same way (M4 decision D2, 2026-12-09).
ENGINE_ARCHIVED_MARK = "engine stopped; log archived by the manager"
ENGINE_LEFTOVER_MARK = "found at the manager's start; the manager did not stop this engine"
ARCHIVE_SUFFIX = PROXY_SUFFIX
__all__ = [
    "ARCHIVED_MARK",
    "ARCHIVE_KEEP_BYTES",
    "ARCHIVE_KEEP_FILES",
    "ARCHIVE_SUFFIX",
    "ENGINE_ARCHIVED_MARK",
    "ENGINE_LEFTOVER_MARK",
    "ENGINE_SUFFIX",
    "LEFTOVER_MARK",
    "LocalPodExec",
    "LocalServing",
    "prune_archive",
]
_HEREDOC_START = "<<'LOOM_RUN_EOF'\n"
_HEREDOC_END = "\nLOOM_RUN_EOF\n"


def _reserve(bind: str) -> socket.socket:
    """A port for a pod's proxy or engine, held from `create` until the pod is dropped
    (`_LocalPod.release_ports`): a socket bound to (`bind`, 0) without SO_REUSEADDR, so
    the kernel never picks a port another socket holds, then marked SO_REUSEADDR, never
    listening. The port number is its `getsockname()`.

    A port picked by `bind(0)` and released before the process binds it is free in the
    ephemeral range until then: any `bind(0)` or outgoing connection on the machine can
    take it meanwhile (issue #45). Held, it cannot: on Linux, `bind(0)` and `connect()`
    never return a port a bound socket holds, and a socket without SO_REUSEADDR cannot bind
    it. The pod's processes set SO_REUSEADDR before their bind, so they bind and listen
    beside the hold: the proxy (`loom_podproxy.proxy.PodProxy.start`) and the mock engine
    (uvicorn's `loop.create_server(host=..., port=...)`, whose `reuse_address` defaults to
    on for POSIX). The proxy and the engine of one pod hold their ports at the same time,
    so the two never get the same port, and the engine's port stays held while it is
    stopped and started again (the control script's `kill -KILL`, then a new launch).

    The bind-beside rules are Linux's (checked on CI by
    services/platform_common/tests/test_platform_m3_held_port.py, R3, R4, R6 and R7);
    Windows gives SO_REUSEADDR another meaning. The local backend runs in compose (Linux).
    The socket is not inherited by the pod's subprocesses (Python's sockets are
    non-inheritable)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((bind, 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except BaseException:
        sock.close()
        raise
    return sock


@dataclass
class _Job:
    """serve_engine, launched: the engine process and when it was started."""

    started: float
    stdout: str = ""
    rc: int | None = None


@dataclass
class _LocalPod:
    pod_id: str
    name: str
    env: dict[str, str]
    created_at: float
    ssh_port: int  # a key for the exec, not a real port
    proxy_port: int
    engine_port: int
    dir: Path
    proxy: subprocess.Popen[bytes] | None = None
    engine: subprocess.Popen[bytes] | None = None
    jobs: dict[str, _Job] = field(default_factory=dict)
    lease_epoch: int | None = None
    # The reservations (`_reserve`) that hold `proxy_port` and `engine_port` from
    # `create` until the pod is dropped; None for a pod made without them (tests).
    proxy_hold: socket.socket | None = None
    engine_hold: socket.socket | None = None

    def release_ports(self) -> None:
        """Close both reservations (idempotent): once the pod's processes are stopped, on
        every path that drops the pod."""
        for hold in (self.proxy_hold, self.engine_hold):
            if hold is not None:
                hold.close()


class LocalServing:
    """`provider: local` (compose, §9): each pod is a mock engine on a loopback port plus
    a `loom-podproxy` with a certificate the manager issued, as subprocesses of the
    manager. `cold_start_s` (LOOM_POOLMGR_LOCAL_COLD_START_S) delays the pod's RUNNING
    status. `no_capacity` makes every create raise `NoCapacity` (the acceptance's switch).
    Its pod exec (`exec`) writes the delivered files directly instead of using SSH."""

    def __init__(
        self,
        *,
        cold_start_s: float,
        clock: Callable[[], float] = time.time,
        root: Path | None = None,
        log_archive: Path | None = None,
        host: str = "127.0.0.1",
        bind: str = "127.0.0.1",
        python: str = sys.executable,
    ) -> None:
        self.cold_start_s = cold_start_s
        self.clock = clock
        self.no_capacity = False
        self.root = root or Path(tempfile.mkdtemp(prefix="loom-local-pods-"))
        # Where terminated pods' proxy logs go (module docstring); beside the pods.
        self.log_archive = log_archive or self.root.with_name(self.root.name + "-proxy-logs")
        self.host = host
        self.bind = bind
        self.python = python
        self.pods: dict[str, _LocalPod] = {}
        self._ssh_ports = itertools.count(30001)
        self.exec = LocalPodExec(self)

    def _status(self, pod: _LocalPod) -> str:
        return "RUNNING" if self.clock() >= pod.created_at + self.cold_start_s else "CREATED"

    def _info(self, pod: _LocalPod) -> PodInfo:
        return PodInfo(
            pod_id=pod.pod_id,
            name=pod.name,
            status=self._status(pod),
            env=dict(pod.env),
            cost_per_hr_micros=None,
            data_center="local",
            raw={"id": pod.pod_id, "name": pod.name},
        )

    async def create(self, model: Deployment, name: str, env: dict[str, str]) -> PodInfo:
        if self.no_capacity:
            raise NoCapacity("local backend: no capacity (switched off)")
        if not POD_NAME_RE.match(name):
            raise ValueError(f"not a serving pod name: {name!r}")
        pod_id = f"local{secrets.token_hex(6)}"
        created_at = self.clock()
        ssh_port = next(self._ssh_ports)
        # Both ports stay held until the pod is dropped (`_reserve`); a create that fails
        # after reserving closes what it reserved.
        with contextlib.ExitStack() as undo:
            proxy_hold = _reserve(self.bind)
            undo.callback(proxy_hold.close)
            engine_hold = _reserve("127.0.0.1")
            undo.callback(engine_hold.close)
            pod = _LocalPod(
                pod_id=pod_id,
                name=name,
                env=dict(env),
                created_at=created_at,
                ssh_port=ssh_port,
                proxy_port=int(proxy_hold.getsockname()[1]),
                engine_port=int(engine_hold.getsockname()[1]),
                dir=self.root / pod_id,
                proxy_hold=proxy_hold,
                engine_hold=engine_hold,
            )
            pod.dir.mkdir(parents=True, mode=0o700)
            self.pods[pod_id] = pod
            undo.pop_all()  # the pod keeps both until `terminate`
        log.info("local pod %s (%s) created", pod_id, name)
        return self._info(pod)

    async def list(self) -> list[PodInfo]:
        return [self._info(p) for p in self.pods.values()]

    async def get(self, pod_id: str) -> PodInfo | None:
        pod = self.pods.get(pod_id)
        return None if pod is None else self._info(pod)

    async def terminate(self, pod_id: str) -> None:
        pod = self.pods.pop(pod_id, None)
        if pod is None:
            return
        # The proxy and the engine stop together: shutdown time stays one stop's.
        procs = [p for p in (pod.proxy, pod.engine) if p is not None]
        try:
            await asyncio.to_thread(_stop_all, procs)
        finally:
            pod.release_ports()  # the pod is dropped: its ports are no longer held
        archived = await asyncio.to_thread(self._archive_logs, pod)
        if archived:
            shutil.rmtree(pod.dir, ignore_errors=True)
        log.info("local pod %s terminated", pod_id)

    def _archive_logs(self, pod: _LocalPod) -> bool:
        """Move the stopped pod's `proxy.log` and `engine.log` into the archive, each
        ended by the manager's mark. False (the directory is kept) when either could not
        be."""
        rc = None if pod.proxy is None else pod.proxy.returncode
        last = f"pod {pod.pod_id} ({pod.name}): proxy exit code {rc}; {ARCHIVED_MARK}"
        proxy = self._archive(pod.dir, pod.pod_id, last)
        rc = None if pod.engine is None else pod.engine.returncode
        last = f"pod {pod.pod_id} ({pod.name}): engine exit code {rc}; {ENGINE_ARCHIVED_MARK}"
        engine = self._archive(pod.dir, pod.pod_id, last, kind="engine")
        return proxy and engine

    def archive_leftovers(self) -> int:
        """Archive the `proxy.log` and `engine.log` of every pod directory this instance
        does not know (a directory holding either):
        pods of a manager killed before its shutdown archived them (compose's SIGKILL
        after `stop_grace_period`). Their proxies died with that manager's container,
        never stopped by it, so the file ends with `LEFTOVER_MARK`, never
        `ARCHIVED_MARK`: kept, not known to be complete. Call it once the manager holds
        its lock (another manager's live pods are never touched); synchronous on purpose,
        so no `create` runs in between. Returns the number archived."""
        try:
            dirs = sorted(d for d in self.root.iterdir() if d.is_dir())
        except OSError:
            return 0  # no pods directory yet
        done = 0
        for d in dirs:
            if d.name in self.pods:
                continue
            # Either log: a directory an earlier pass half archived (its proxy.log moved,
            # its engine.log not) is finished here, never left behind.
            if not ((d / "proxy.log").exists() or (d / "engine.log").exists()):
                continue
            proxy = self._archive(d, d.name, f"pod {d.name}: {LEFTOVER_MARK}")
            engine = self._archive(
                d, d.name, f"pod {d.name}: {ENGINE_LEFTOVER_MARK}", kind="engine"
            )
            if proxy and engine:
                shutil.rmtree(d, ignore_errors=True)
                done += 1
        return done

    def _archive(self, pod_dir: Path, pod_id: str, last: str, *, kind: str = "proxy") -> bool:
        """Append `last` (the manager's line) to `pod_dir`'s `<kind>.log` (`proxy`,
        `engine`) and move it into the archive. False (the directory is kept) when it
        could not be."""
        src = pod_dir / f"{kind}.log"
        suffix = ENGINE_SUFFIX if kind == "engine" else PROXY_SUFFIX
        if not src.exists():
            return True  # never bootstrapped: no proxy (engine) ran
        now = dt.datetime.now(dt.UTC)
        try:
            self.log_archive.mkdir(parents=True, mode=0o700, exist_ok=True)
            with src.open("rb+") as f:
                f.seek(0, os.SEEK_END)
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        f.write(b"\n")  # a line the proxy did not finish
                f.write(f"{log_stamp(now)} INFO {__name__} {last}\n".encode())
                f.flush()
                os.fsync(f.fileno())
            dest = self.log_archive / f"{now:%Y%m%dT%H%M%S}Z-{pod_id}{suffix}"
            shutil.move(src, dest)  # a rename on one file system
            dest.chmod(0o600)
        except OSError as e:
            log.warning(
                "local pod %s: %s.log not archived (%s); its directory %s is kept",
                pod_id,
                kind,
                e,
                pod_dir,
            )
            return False
        prune_archive(self.log_archive, keep=dest, suffix=suffix)
        log.info("local pod %s: %s log archived to %s", pod_id, kind, dest)
        return True

    def endpoints(self, pod: PodInfo) -> Endpoints | None:
        found = self.pods.get(pod.pod_id)
        if found is None or self._status(found) != "RUNNING":
            return None
        return Endpoints(ip=self.host, proxy_port=found.proxy_port, ssh_port=found.ssh_port)

    async def aclose(self) -> None:
        """Terminate every pod (the manager's own shutdown leaves them; compose does
        not keep them across a restart anyway). All at once: the manager's shutdown must
        archive every pod's log within compose's `stop_grace_period`, however many pods
        there are."""
        ids = list(self.pods)
        results = await asyncio.gather(*(self.terminate(i) for i in ids), return_exceptions=True)
        for pod_id, res in zip(ids, results, strict=True):
            if isinstance(res, BaseException):
                log.warning("local pod %s: not terminated cleanly: %r", pod_id, res)


def _stop(proc: subprocess.Popen[bytes]) -> None:
    _stop_all([proc])


def _stop_all(procs: list[subprocess.Popen[bytes]], grace_s: float = 5.0) -> None:
    """SIGTERM every process, give them `grace_s` together, then SIGKILL the rest."""
    running = [p for p in procs if p.poll() is None]
    for p in running:
        with contextlib.suppress(ProcessLookupError):
            p.terminate()
    deadline = time.monotonic() + grace_s
    for p in running:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            p.wait(5)


def _var(script: str, name: str) -> str:
    try:
        value = scripts.script_var(script, name)
    except KeyError:
        return ""
    return value if isinstance(value, str) else " ".join(value)


class LocalPodExec:
    """`SshExec` for `LocalServing` pods (the protocol in `loom_poolmgr.bootstrap`)."""

    def __init__(self, serving: LocalServing) -> None:
        self.serving = serving

    def _pod(self, target: SshTarget) -> _LocalPod | None:
        for pod in self.serving.pods.values():
            if pod.ssh_port == target.port:
                return pod
        return None

    async def run(self, target: SshTarget, script: str, *, timeout_s: float) -> ExecResult:
        pod = self._pod(target)
        if pod is None or self.serving._status(pod) != "RUNNING":
            return ExecResult(SSH_UNREACHABLE, "", "local pod: not running\n")
        if script == SSH_PROBE:
            return ExecResult(0, "loom-online\n", "")
        if script.startswith("set -eu\n") or script.startswith("d=") or script.startswith("tail "):
            return await self._control(pod, script)
        head, files = split_payload(script)
        try:
            name = scripts.script_name(head)
        except ValueError:
            return ExecResult(2, "", "local pod: unexpected script\n")
        if name == "serve_lease":
            epoch = _var(head, "LEASE_EPOCH")
            if not epoch.isdigit():
                return ExecResult(1, "", "fail: LEASE_EPOCH is not an epoch\n")
            pod.lease_epoch = int(epoch)
            (pod.dir / "lease").write_text(epoch + "\n")
            return ExecResult(0, f"loom-lease {epoch}\n", "")
        if name == "serve_bootstrap":
            return await asyncio.to_thread(self._bootstrap, pod, head, files)
        return ExecResult(2, "", f"local pod: {name} is not run directly\n")

    def _bootstrap(self, pod: _LocalPod, script: str, files: dict[str, bytes]) -> ExecResult:
        if set(files) != set(PAYLOAD_FILES) or not all(files.values()):
            return ExecResult(1, "", "fail: the payload is incomplete\n")
        if hashlib.sha256(files["proxy-bundle"]).hexdigest() != _var(script, "BUNDLE_SHA256"):
            return ExecResult(1, "", "fail: the proxy bundle does not match BUNDLE_SHA256\n")
        proxy_dir = pod.dir / "proxy"
        proxy_dir.mkdir(mode=0o700, exist_ok=True)
        for name in _PROXY_FILES:
            tmp = proxy_dir / f".{name}.new"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(files[name])
            tmp.replace(proxy_dir / name)
        if pod.proxy is not None and pod.proxy.poll() is None:
            os.kill(pod.proxy.pid, signal.SIGHUP)
            return ExecResult(0, f"loom-proxy reloaded {pod.proxy.pid}\n", "")
        log_file = (pod.dir / "proxy.log").open("ab")
        pod.proxy = subprocess.Popen(
            [
                self.serving.python,
                "-m",
                "loom_podproxy.proxy",
                "--host",
                self.serving.bind,
                "--port",
                str(pod.proxy_port),
                "--upstream",
                f"http://127.0.0.1:{pod.engine_port}",
                "--cert",
                str(proxy_dir / "server.crt"),
                "--key",
                str(proxy_dir / "server.key"),
                "--client-ca",
                str(proxy_dir / "ca.crt"),
                "--token-file",
                str(proxy_dir / "token"),
                "--allow-ip-file",
                str(proxy_dir / "allow"),
            ],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        log_file.close()
        time.sleep(1.0)
        if pod.proxy.poll() is not None:
            return ExecResult(1, "", "fail: the proxy exited at start\n")
        return ExecResult(0, f"loom-proxy started {pod.proxy.pid}\n", "")

    async def _control(self, pod: _LocalPod, script: str) -> ExecResult:
        tail = re.match(r"^tail -c \d+ (\S+)/stderr", script)
        if tail:
            job = pod.jobs.get(tail.group(1))
            if job is None or job.rc in (None, 0):
                return ExecResult(0, "", "")
            return ExecResult(0, _tail(pod.dir / "engine.log"), "")
        m = re.search(r"^d=(\S+)$", script, re.MULTILINE)
        if m is None:
            return ExecResult(2, "", "local pod: unexpected control script\n")
        ctl = m.group(1)
        if "loom-launched" in script:
            body = script.split(_HEREDOC_START, 1)[1].rsplit(_HEREDOC_END, 1)[0]
            pod.jobs[ctl] = self._start_engine(pod, body)
            return ExecResult(0, "loom-launched\n", "")
        job = pod.jobs.get(ctl)
        if "loom-running" in script:
            if job is None:
                return ExecResult(0, "loom-rc 1\n", "")
            if job.rc is None:
                await self._poll_engine(pod, job)
            return ExecResult(0, "loom-running\n" if job.rc is None else f"loom-rc {job.rc}\n", "")
        if "kill -KILL" in script:
            if pod.engine is not None:
                await asyncio.to_thread(_stop, pod.engine)
            pod.jobs.pop(ctl, None)
            return ExecResult(0, "", "")
        pod.jobs.pop(ctl, None)
        return ExecResult(0, "" if job is None else job.stdout, "")

    def _start_engine(self, pod: _LocalPod, body: str) -> _Job:
        served = _var(body, "SERVED_MODEL")
        models = list(dict.fromkeys(m for m in (served, pod.env.get("LOOM_MODEL", "")) if m))
        argv = [self.serving.python, "-m", "loom_bench.mock", "--host", "127.0.0.1"]
        argv += ["--port", str(pod.engine_port), "--log-level", "warning"]
        for model in models:
            argv += ["--model", model]
        log_file = (pod.dir / "engine.log").open("ab")
        pod.engine = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        log_file.close()
        return _Job(started=time.time())

    async def _poll_engine(self, pod: _LocalPod, job: _Job) -> None:
        if pod.engine is None or pod.engine.poll() is not None:
            job.rc = 1
            return
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                r = await client.get(f"http://127.0.0.1:{pod.engine_port}/health")
        except httpx.HTTPError:
            return
        if r.status_code != 200:
            return
        now = time.time()
        lines = [
            f"loom-stage image_pulled {pod.created_at + self.serving.cold_start_s}",
            f"loom-stage sshd_ready {pod.created_at + self.serving.cold_start_s}",
            f"loom-stage weights_ready {job.started}",
            f"loom-stage engine_started {job.started}",
            f"loom-stage engine_healthy {now}",
            f"loom-stage first_token {now}",
            "loom-sys engine_isolation ok",
            # Pod fix part 1: the mock has no vLLM, so the sampler warm-up plugin's check
            # is not made and its stage (`jit_warmup_checked`) is never claimed.
            "loom-sys jit_warmup not measured: mock engine",
            # Part 2 of the Cause A fix: the mock engine compiles nothing, so the pod's
            # traffic warm-up and compile probe are not run here and never reported as
            # passed (no `traffic_warm` or `compile_probe` stage).
            "loom-sys traffic_warm not measured: mock engine",
            "loom-sys compile_probe not measured: mock engine",
        ]
        job.stdout = "\n".join(lines) + "\n"
        job.rc = 0


def _tail(path: Path, limit: int = 4000) -> str:
    with contextlib.suppress(OSError):
        return path.read_bytes()[-limit:].decode(errors="replace")
    return ""
