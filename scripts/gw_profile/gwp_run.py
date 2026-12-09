"""Profile the gateway under C10's load shape (measurement only; nothing here ships, and
nothing here is a test). Runs on a Linux CI runner; see .github/workflows/gw-profile.yml.

    python gwp_run.py prepare --dir D
    python gwp_run.py run --dir D --out OUT --setting pinned --pg-url URL --redis-port 6379 \\
        [--pin] [--spy PATH] [--burn 0.25] [--netem-ms 17] [--scale 2] \\
        [--gateway-python PY] [--side base|candidate] [--order N] [--code-sha SHA]

`prepare` writes the throwaway certificates: the pod CA, the pod's server certificate and
token and the gateway's client certificate (`loom_devstack.devcerts`), and Redis' TLS
certificate and password (`<D>/redis`, for deploy/redis.conf, as on the box).

`run`, one setting:

1. a fresh database (migrated), an org with credit and an API key with high limits;
2. the pod: the stand-in engine (`gwp_engine.py`, the session's first-token times, one
   global decode step) behind the real pod proxy (`gwp_podproxy.py`), mTLS; with
   `--netem-ms`, `tc netem` delays the pod proxy's port on loopback each way, so the
   gateway-to-pod round trip is about the session's (34 ms p50);
3. the gateway (`gwp_gateway.py`: `python -m loom_gateway` plus a 100 ms event-loop lag
   recorder and a GC recorder in its process), TLS to Redis, the pool hash pointing at
   the pod;
4. the box's other load: the metrics scrapers (`gwp_side.py scrape`) and, with
   `--burn`, a CPU burner (`gwp_side.py burn`);
5. the gateway path, then the direct path, each one `gwp_client.py` process (a short
   unloaded baseline, then the shape at its arrival times); with `--spy`, py-spy samples
   the gateway (100 Hz, `--nonblocking`, threads, idle frames off, raw format) for the
   gateway path's measured window;
6. `/proc` every second: per-CPU times, the gateway's process and per-thread CPU.

`--gateway-python` runs the gateway (only the gateway) with another interpreter, the
python of another checkout's virtual environment: that is how `gwp_ab.py` measures a base
and a candidate gateway with the same harness, pod, clients and data stores. Everything
else (this script, the pod, the clients, the side processes) runs with this interpreter.
Each run starts with an empty Redis (FLUSHALL), its own database (`--pg-url` names it)
and no `tc` rule left on loopback.

With `--pin`, the box's processes (gateway, client, Redis (its container is started
pinned by the workflow), scrapers, burner) run on CPUs 0-1, as the box's 2 vCPUs, and
the pod, Postgres (RDS on the box), py-spy and this script on CPUs 2-3.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import ipaddress
import json
import os
import platform
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any

import httpx
import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from redis.asyncio import Redis

from loom_devstack.devcerts import ensure_dev_certs
from loom_devstack.mockpod import healthcheck
from loom_platform.ledger import approve_org
from loom_platform.migrate import create_database, upgrade
from loom_platform.pool import PoolState, Replica, set_pool
from loom_platform.testing import create_api_key, create_org, create_user
from loom_platform.testing_ports import reserved_port

HERE = Path(__file__).resolve().parent
SHAPE = HERE / "shape_c10_8b_rep2.json"
POD = "mock-pod-1"
MODEL = "qwen3-8b"
LIMITS = {"rpm_limit": 100_000, "tpm_limit": 100_000_000, "concurrency_limit": 1000}
CREDIT_MICROS = 1_000_000_000
BOX_CPUS = "0,1"
POD_CPUS = "2,3"
BASELINE_REQUESTS = 30
BASELINE_BUDGET_S = 90.0
SPY_RATE_HZ = 100
READY_TIMEOUT_S = 60.0
STOP_TIMEOUT_S = 40.0


# ------------------------------------------------------------------------------ prepare


def _redis_certs(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gwp-redis-ca")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (d / "ca.crt").write_bytes(ca.public_bytes(pem))
    (d / "server.crt").write_bytes(cert.public_bytes(pem))
    (d / "server.key").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    password = secrets.token_hex(16)
    (d / "requirepass.conf").write_text(f"requirepass {password}\n")
    (d / "password").write_text(password)
    for f in d.iterdir():  # the redis container's user reads them; throwaway files
        f.chmod(0o644)


def prepare(d: Path) -> None:
    ensure_dev_certs(d / "certs", (POD,), key_mode=0o644)
    _redis_certs(d / "redis")
    print(f"prepared {d}")


# ------------------------------------------------------------------------------ run


async def make_tenant(pg_url: str) -> str:
    conn = await psycopg.AsyncConnection.connect(pg_url)
    try:
        admin = await create_user(conn, role="admin")
        org = await create_org(conn, owner=admin)
        await approve_org(conn, org, admin, CREDIT_MICROS)
        key_id, key = await create_api_key(conn, org)
        for table, row in (("api_keys", key_id), ("orgs", org)):
            for col, v in LIMITS.items():
                await conn.execute(
                    f"UPDATE {table} SET {col} = %s WHERE id = %s",  # type: ignore[arg-type]
                    (v, row),
                )
        await conn.commit()
    finally:
        await conn.close()
    return key.plaintext


async def point_pool(redis_url: str, proxy_port: int, token: str) -> None:
    redis = Redis.from_url(redis_url)
    try:
        await redis.flushall()  # each run starts from the same empty Redis
        replica = Replica(
            id=POD, url=f"https://127.0.0.1:{proxy_port}", server_name=POD, token=token
        )
        await set_pool(redis, PoolState(MODEL, "ready", 0, (replica,)))
    finally:
        await redis.aclose()


def wait_until(check: Any, what: str, timeout_s: float = READY_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        if time.monotonic() > deadline:
            raise SystemExit(f"{what} not ready within {timeout_s:g} s")
        time.sleep(0.25)


def http_ok(url: str) -> bool:
    try:
        return httpx.get(url, timeout=2, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


class Procs:
    """Child processes, each with its log file; taskset when pinned."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.children: list[tuple[str, subprocess.Popen[bytes], IO[bytes]]] = []

    def start(
        self, name: str, argv: list[str], cpus: str | None, env: dict[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        log = open(self.out / f"{name}.log", "wb")  # noqa: SIM115 (closed in stop)
        full = (["taskset", "-c", cpus] if cpus else []) + argv
        proc = subprocess.Popen(full, stdout=log, stderr=subprocess.STDOUT, env=env)
        self.children.append((name, proc, log))
        return proc

    def stop(self, name: str) -> int | None:
        for n, proc, log in self.children:
            if n != name:
                continue
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(STOP_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            log.close()
            return proc.returncode
        return None


def _ticks(path: str) -> list[int] | None:
    try:
        fields = Path(path).read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return [int(fields[11]), int(fields[12])]  # utime, stime (fields 14 and 15)


def _family(pid: int) -> list[int]:
    """The gateway's process and its children (more than one process only when the
    gateway forks workers: the measurement of candidate (ii) on PR "candidate
    (measurement): loop"); one process otherwise, as before."""
    try:
        kids = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except OSError:
        kids = []
    return [pid, *(int(k) for k in kids)]


class ProcSampler(threading.Thread):
    """Every second: /proc/stat per CPU, the gateway's utime/stime and its threads' (the
    sum over the gateway's process and its children, when it has any)."""

    def __init__(self, path: Path, pid: int) -> None:
        super().__init__(daemon=True)
        self.path = path
        self.pid = pid
        self.halt = threading.Event()

    def run(self) -> None:
        with open(self.path, "a") as f:
            while not self.halt.is_set():
                cpus = {}
                for line in Path("/proc/stat").read_text().splitlines():
                    if line.startswith("cpu") and line[3:4].isdigit():
                        name, *vals = line.split()
                        cpus[name] = [int(v) for v in vals[:8]]
                threads = {}
                family = _family(self.pid)
                gw: list[int] | None = [0, 0]
                for pid in family:
                    ticks = _ticks(f"/proc/{pid}/stat")
                    if ticks is None or gw is None:
                        gw = None
                    else:
                        gw = [gw[0] + ticks[0], gw[1] + ticks[1]]
                    task_dir = Path(f"/proc/{pid}/task")
                    if task_dir.is_dir():
                        for t in task_dir.iterdir():
                            try:
                                comm = (t / "comm").read_text().strip()
                            except OSError:
                                continue
                            threads[t.name] = [comm, _ticks(str(t / "stat"))]
                f.write(
                    json.dumps(
                        {
                            "t": round(time.time(), 3),
                            "cpus": cpus,
                            "gw": gw,
                            "gw_pids": family,
                            "threads": threads,
                        }
                    )
                    + "\n"
                )
                f.flush()
                self.halt.wait(1.0)


def netem(port: int, ms: float) -> str:
    """Delay the pod proxy's port on loopback by `ms` each way; returns what happened."""
    cmds = [
        ["tc", "qdisc", "add", "dev", "lo", "root", "handle", "1:", "prio", "bands", "4"],
        ["tc", "qdisc", "add", "dev", "lo", "parent", "1:4", "handle", "40:", "netem",
         "delay", f"{ms}ms", "limit", "100000"],
        *(
            ["tc", "filter", "add", "dev", "lo", "protocol", "ip", "parent", "1:0", "prio",
             "1", "u32", "match", "ip", direction, str(port), "0xffff", "flowid", "1:4"]
            for direction in ("dport", "sport")
        ),
    ]  # fmt: skip
    for cmd in cmds:
        r = subprocess.run(["sudo", "-n", *cmd], capture_output=True, text=True)
        if r.returncode != 0:
            return f"failed: {' '.join(cmd)}: {r.stderr.strip()[:200]}"
    return f"applied: {ms} ms each way on port {port}"


def netem_off() -> None:
    subprocess.run(["sudo", "-n", "tc", "qdisc", "del", "dev", "lo", "root"], capture_output=True)


def gateway_identity(py: str) -> dict[str, Any]:
    """Which loom_gateway the gateway's interpreter imports, and from where."""
    code = (
        "import json, sys, importlib.metadata as m, loom_gateway, loom_platform\n"
        "def v(d):\n"
        "    try:\n"
        "        return m.version(d)\n"
        "    except m.PackageNotFoundError:\n"
        "        return None\n"
        "print(json.dumps({'python': sys.version, 'loom_gateway': loom_gateway.__file__,\n"
        "    'loom_platform': loom_platform.__file__, 'versions': {d: v(d) for d in (\n"
        "    'loom-gateway', 'loom-platform', 'httpx', 'httpcore', 'h11', 'anyio', 'uvicorn',\n"
        "    'starlette', 'fastapi', 'uvloop', 'httptools', 'orjson')}}))\n"
    )
    r = subprocess.run([py, "-c", code], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"gateway interpreter {py} cannot import the gateway: {r.stderr[-500:]}")
    info: dict[str, Any] = json.loads(r.stdout)
    return info


def run(args: argparse.Namespace) -> None:
    d: Path = args.dir
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    box = BOX_CPUS if args.pin else None
    podc = POD_CPUS if args.pin else None
    if args.pin:
        os.sched_setaffinity(0, {int(c) for c in POD_CPUS.split(",")})
    certs = d / "certs"
    token = (certs / f"{POD}.token").read_text().strip()
    password = (d / "redis" / "password").read_text().strip()
    redis_url = f"rediss://:{password}@127.0.0.1:{args.redis_port}/0?ssl_ca_certs={d}/redis/ca.crt"
    pg_url = args.pg_url
    create_database(pg_url)
    upgrade(pg_url)
    api_key = asyncio.run(make_tenant(pg_url))

    engine_port, proxy_port, gw_port, gw_metrics = (reserved_port() for _ in range(4))
    shape = json.loads(SHAPE.read_text())
    gw_py = args.gateway_python or sys.executable
    meta: dict[str, Any] = {
        "setting": args.setting,
        "side": args.side,
        "order": args.order,
        "code_sha": args.code_sha,
        "gateway_python": gw_py,
        "gateway_identity": gateway_identity(gw_py),
        "pg_url_db": pg_url.rsplit("/", 1)[-1],
        "pin": args.pin,
        "box_cpus": box,
        "pod_cpus": podc,
        "burn": args.burn,
        "scale": args.scale,
        "spy": bool(args.spy),
        "machine": platform.machine(),
        "nproc": os.cpu_count(),
        "python": sys.version,
        "kernel": platform.release(),
        "step_ms": shape["step_ms_median_tpot"],
        "phases": {},
    }
    cpuinfo = Path("/proc/cpuinfo").read_text() if Path("/proc/cpuinfo").exists() else ""
    meta["cpu_model"] = sorted(
        {ln.split(":", 1)[1].strip() for ln in cpuinfo.splitlines() if ":" in ln
         and ln.split(":", 1)[0].strip() in ("model name", "CPU part", "CPU implementer")}
    )  # fmt: skip
    if args.spy:
        v = subprocess.run([args.spy, "--version"], capture_output=True, text=True)
        meta["py_spy"] = v.stdout.strip()
    if args.netem_ms:
        netem_off()  # a rule left by an earlier run would make `add` fail
    meta["netem"] = netem(proxy_port, args.netem_ms) if args.netem_ms else "off"

    procs = Procs(out)
    py = sys.executable
    sampler: ProcSampler | None = None
    try:
        procs.start(
            "engine",
            [py, str(HERE / "gwp_engine.py"), "--port", str(engine_port), "--step-ms",
             str(shape["step_ms_median_tpot"]), "--log", str(out / "engine.jsonl")],
            podc,
        )  # fmt: skip
        procs.start(
            "podproxy",
            [py, str(HERE / "gwp_podproxy.py"), "--certs", str(certs), "--pod", POD,
             "--port", str(proxy_port), "--engine-port", str(engine_port)],
            podc,
        )  # fmt: skip
        wait_until(
            lambda: healthcheck(proxy_port, engine_port, pod_id=POD, certs=certs) == 0, "pod"
        )
        asyncio.run(point_pool(redis_url, proxy_port, token))
        env = {
            **os.environ,
            "LOOM_ENV": "dev",
            "LOOM_DATABASE_URL": pg_url,
            "LOOM_REDIS_URL": redis_url,
            "LOOM_GATEWAY_HOST": "127.0.0.1",
            "LOOM_GATEWAY_PORT": str(gw_port),
            "LOOM_GATEWAY_METRICS_PORT": str(gw_metrics),
            "LOOM_GATEWAY_CLIENT_CERT": str(certs / "gateway.crt"),
            "LOOM_GATEWAY_CLIENT_KEY": str(certs / "gateway.key"),
            "LOOM_POD_CA_CERT": str(certs / "ca.crt"),
            "LOOM_SETTLE_SPOOL_PATH": str(d / f"spool-{args.setting}-{out.name}.jsonl"),
            "LOOM_LOG_LEVEL": "INFO",
            "GWP_LAG_LOG": str(out / "gateway-lag.txt"),
            # Candidate (ii) of PR "candidate (measurement): loop": two gateway processes
            # on one port. A gateway without that measurement code ignores it.
            "GWP_GATEWAY_WORKERS": "2",
        }
        gateway = procs.start("gateway", [gw_py, str(HERE / "gwp_gateway.py")], box, env)
        wait_until(lambda: http_ok(f"http://127.0.0.1:{gw_port}/ready"), "gateway")
        meta["gateway_pid"] = gateway.pid
        sampler = ProcSampler(out / "proc.jsonl", gateway.pid)
        sampler.start()
        procs.start(
            "scraper",
            [py, str(HERE / "gwp_side.py"), "scrape", "--url",
             f"http://127.0.0.1:{gw_metrics}/metrics", "--out", str(out / "scrapes.jsonl")],
            box,
        )  # fmt: skip
        if args.burn:
            procs.start(
                "burner", [py, str(HERE / "gwp_side.py"), "burn", "--fraction", str(args.burn)], box
            )
        for path in ("gateway", "direct"):
            meta["phases"][path] = run_path(args, procs, path, box, podc, {
                "gw_port": gw_port, "proxy_port": proxy_port, "api_key": api_key,
                "certs": certs, "token": token, "gateway_pid": gateway.pid,
                "shape": shape, "out": out,
            })  # fmt: skip
    finally:
        if sampler is not None:
            sampler.halt.set()
            sampler.join(5)
        codes = {}
        for name in ("burner", "scraper", "gateway", "podproxy", "engine"):
            codes[name] = procs.stop(name)
        meta["exit_codes"] = codes
        if args.netem_ms:
            netem_off()
        (out / "meta.json").write_text(json.dumps(meta, indent=1, default=str))


def run_path(
    args: argparse.Namespace,
    procs: Procs,
    path: str,
    box: str | None,
    podc: str | None,
    c: dict[str, Any],
) -> dict[str, Any]:
    out: Path = c["out"]
    shape = c["shape"]
    py = sys.executable
    load_at = time.time() + BASELINE_BUDGET_S
    argv = [py, str(HERE / "gwp_client.py"), "--path", path, "--shape", str(SHAPE),
            "--out", str(out / f"client-{path}.json"), "--load-at", str(load_at),
            "--baseline", str(BASELINE_REQUESTS), "--scale", str(args.scale)]  # fmt: skip
    if path == "gateway":
        argv += ["--url", f"http://127.0.0.1:{c['gw_port']}", "--api-key", c["api_key"]]
    else:
        argv += ["--url", f"https://127.0.0.1:{c['proxy_port']}", "--certs", str(c["certs"]),
                 "--server-name", POD, "--token", c["token"]]  # fmt: skip
    phase: dict[str, Any] = {"start": time.time(), "load_at": load_at}
    client = procs.start(f"client-{path}", argv, box)
    window_s = float(shape["duration_s"]) - float(shape["warmup_s"])
    spy_at = load_at + float(shape["warmup_s"])
    spy: subprocess.Popen[bytes] | None = None
    limit = load_at + float(shape["duration_s"]) + float(shape["drain_timeout_s"]) + 120
    while client.poll() is None:
        if args.spy and path == "gateway" and spy is None and time.time() >= spy_at:
            spy = procs.start(
                "py-spy",
                ["sudo", "-n", args.spy, "record", "--pid", str(c["gateway_pid"]),
                 "--subprocesses",
                 "--rate", str(SPY_RATE_HZ), "--nonblocking", "--threads", "--format", "raw",
                 "--duration", str(int(window_s)), "-o", str(out / "gateway-spy.raw.txt")],
                podc,
            )  # fmt: skip
            phase["spy_start"] = time.time()
        if time.time() > limit:
            client.kill()
            phase["killed"] = True
        time.sleep(0.2)
    phase["client_exit"] = client.returncode
    phase["end"] = time.time()
    if spy is not None:
        try:
            spy.wait(window_s + 60)
        except subprocess.TimeoutExpired:
            spy.kill()
        phase["spy_exit"] = spy.returncode
    return phase


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prepare")
    pr.add_argument("--dir", type=Path, required=True)
    r = sub.add_parser("run")
    r.add_argument("--dir", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--setting", required=True)
    r.add_argument("--pg-url", required=True)
    r.add_argument("--redis-port", type=int, default=6379)
    r.add_argument("--pin", action="store_true")
    r.add_argument("--spy", help="path of the py-spy binary (run with sudo)")
    r.add_argument("--burn", type=float, default=0.0)
    r.add_argument("--netem-ms", type=float, default=0.0)
    r.add_argument("--scale", type=int, default=1, help="k times C10's request rate")
    r.add_argument("--gateway-python", help="interpreter for the gateway (default: this one)")
    r.add_argument("--side", help="A/B: base or candidate (recorded only)")
    r.add_argument("--order", type=int, help="A/B: position in the job's run order (recorded)")
    r.add_argument("--code-sha", help="A/B: the gateway checkout's commit (recorded)")
    args = p.parse_args()
    if args.cmd == "prepare":
        prepare(args.dir)
    else:
        run(args)


if __name__ == "__main__":
    main()
