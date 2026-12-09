"""Piped into the poolmgr container by `loom-m4-acceptance`'s pod items (`m4_items_pod`:
C7, C9, C12, C13, C14, C16, C18) through `PoolmgrExec.module`, never run on the driver's
side (docs/phase1-m4-spec.md §7 "Secrets"). The container holds the manager's SSH key,
the pods' pinned host keys, its client certificate, the pool hashes' pod tokens, the
RunPod key and the lease writer's credentials; this script uses them there and prints
one JSON object of what is not secret: counts, ids, times, sizes, booleans, metric names.

    python - pod-ssh          # M4_DATA {pod_id, host, port, script, timeout_s}: the script
                              # on the pod (`bash -s`, the script on stdin) -> {rc, stdout}
    python - pod-sshd         # M4_DATA {pod_id, host, port}: C14's authorized_keys and
                              # sshd_config, and a throwaway key's login (exit 255)
    python - proxy-metrics    # M4_DATA {model, pod_id}: the engine's metric names through
                              # the proxy (mTLS, the pod token from the pool hash)
    python - poolmgr-metrics  # M4_DATA [names]: the manager's own samples of those names
    python - lease-record     # M4_DATA {pod_id}: serving/leases/<pod id> (lease_until, ...)
    python - lease-prefix     # the keys under serving/leases/
                              # (both: an S3 failure is {"error": <its code>}, never its
                              # message, which names the bucket and the account id)
    python - gpu-runtime      # M4_DATA {pod_id}: RunPod GraphQL runtime.gpus (C9)
    python - pod-clock        # M4_DATA {pod_id, host, port}: the pod's clock against the
                              # box's over one SSH session (C15): theta_lo, theta_hi
    python - pod-logs         # M4_DATA {pod_id, host, port, label, timeout_s}: the pod's
                              # engine log, proxy log and sampler files into the box's pod-log
                              # archive (`loom_poolmgr.podlogs`, M4 decision D2) -> the
                              # files written (name, bytes, sha256) and the problems

The pod scripts the driver sends print only what the items record (counts, sizes,
versions, modes, epochs): their stdout comes back whole, their stderr as a short tail.
The SSH connection pins the host key the manager accepted when it bootstrapped the pod
(`StrictHostKeyChecking=yes` on its per-pod known_hosts): the driver never trusts a key
on first use. The pod token, the pool hash, keys and credentials never leave this
process. Standard library plus what the poolmgr image has (`loom_bench`, `httpx`,
`redis`, `boto3`, `pydantic`).
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

M4_DATA: Any  # defined by the driver above this text (m4_session.with_data)

LEASE_PREFIX = "serving/leases/"  # loom_poolmgr.leases.LEASE_PREFIX
TOKEN_HEADER = "X-Loom-Pod-Token"  # loom_poolmgr.health.TOKEN_HEADER
STDOUT_MAX = 512_000
STDERR_TAIL = 300
POD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?P<labels>\{[^}]*\})?\s+(?P<value>\S+)"
)
LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
SSHD_KEYS = (
    "PasswordAuthentication",
    "AllowUsers",
    "PubkeyAuthentication",
    "PermitRootLogin",
    "AuthorizedKeysFile",
    "KbdInteractiveAuthentication",
)
# C14's pod side: the authorized key blobs (public keys, compared here and never
# printed), the sshd_config lines C14 reads, and whether sshd runs with that file.
SSHD_SCRIPT = r"""
set -u
f=/root/.ssh/authorized_keys
if [ -f "$f" ]; then
  echo "keys $(grep -c . "$f" 2>/dev/null || true)"
  awk 'NF {print "keyblob " $2}' "$f" 2>/dev/null || true
else
  echo "keys missing"
fi
names='PasswordAuthentication|AllowUsers|PubkeyAuthentication|PermitRootLogin'
names="$names|AuthorizedKeysFile|KbdInteractiveAuthentication"
grep -E "^[[:space:]]*($names)[[:space:]]" /var/lib/loom/sshd_config 2>/dev/null \
  | sed 's/^[[:space:]]*/cfg /' || true
n=0
for p in /proc/[0-9]*; do
  if tr '\0' ' ' <"$p/cmdline" 2>/dev/null | grep -q '[s]shd.*-f /var/lib/loom/sshd_config'; then
    n=$((n + 1))
  fi
done
echo "sshd_procs $n"
"""


def check_pod_id(pod_id: object) -> str:
    """A pod id is also a file name here (its known_hosts): no path in it."""
    if not isinstance(pod_id, str) or not POD_ID_RE.match(pod_id):
        raise SystemExit(f"m4_pod_checks: bad pod id {pod_id!r}")
    return pod_id


def strict_argv(argv: list[str]) -> list[str]:
    """`ssh_argv` with the pinned host key required (never accept a new one)."""
    out = [
        "StrictHostKeyChecking=yes" if a == "StrictHostKeyChecking=accept-new" else a for a in argv
    ]
    if "StrictHostKeyChecking=yes" not in out:
        raise SystemExit("m4_pod_checks: ssh argv has no StrictHostKeyChecking option")
    return out


def known_hosts_of(pod_id: str) -> Path:
    """The manager's per-pod known_hosts (`SshIdentity.known_hosts`, under
    `$LOOM_POOLMGR_STATE_DIR/known_hosts`)."""
    state = os.environ.get("LOOM_POOLMGR_STATE_DIR") or ""
    if not state:
        raise SystemExit("m4_pod_checks: LOOM_POOLMGR_STATE_DIR is not set")
    return Path(state) / "known_hosts" / f"{check_pod_id(pod_id)}.known_hosts"


def manager_key() -> Path:
    key = os.environ.get("LOOM_POOLMGR_SSH_KEY") or ""
    if not key:
        raise SystemExit("m4_pod_checks: LOOM_POOLMGR_SSH_KEY is not set")
    return Path(key)


def ssh(
    data: dict[str, Any],
    script: str,
    *,
    key: Path | None = None,
    known_hosts: Path | None = None,
    timeout_s: float = 60,
    max_stdout: int = STDOUT_MAX,
) -> dict[str, Any]:
    """`script` on the pod as root (`bash -s`); exit 255 = no connection or refused. Its
    stdout is cut at `max_stdout` characters."""
    from loom_bench.providers.runpod_ssh import SshTarget, ssh_argv

    pod_id = check_pod_id(data.get("pod_id"))
    target = SshTarget(
        host=str(data["host"]),
        port=int(data["port"]),
        key_path=key or manager_key(),
        known_hosts=known_hosts or known_hosts_of(pod_id),
    )
    argv = strict_argv(ssh_argv(target))
    try:
        r = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {"rc": None, "stdout": "", "stderr_tail": f"timed out after {timeout_s:.0f} s"}
    return {
        "rc": r.returncode,
        "stdout": r.stdout[:max_stdout],
        "stderr_tail": r.stderr[-STDERR_TAIL:],
    }


def key_blob(line: str) -> str:
    """The base64 blob of an OpenSSH public key line (`type blob [comment]`)."""
    parts = line.split()
    return parts[1] if len(parts) >= 2 else ""


def sshd_summary(stdout: str, manager_blob: str) -> dict[str, Any]:
    """C14's facts from `SSHD_SCRIPT`'s output: key counts (the blobs are compared with
    the manager's here and dropped), the sshd_config values, sshd's processes."""
    blobs: list[str] = []
    config: dict[str, str] = {}
    out: dict[str, Any] = {"authorized_keys": None, "sshd_procs": None}
    for line in stdout.splitlines():
        head, _, rest = line.partition(" ")
        if head == "keys":
            out["authorized_keys"] = int(rest) if rest.isdigit() else None
        elif head == "keyblob":
            blobs.append(rest.strip())
        elif head == "cfg":
            name, _, value = rest.strip().partition(" ")
            if name in SSHD_KEYS and name not in config:  # sshd takes the first value
                config[name] = value.strip()
        elif head == "sshd_procs" and rest.strip().isdigit():
            out["sshd_procs"] = int(rest.strip())
    out["manager_key"] = bool(manager_blob) and manager_blob in blobs
    out["other_keys"] = sum(1 for b in blobs if b != manager_blob)
    out["config"] = config
    return out


def throwaway_login(data: dict[str, Any]) -> dict[str, Any]:
    """A fresh ed25519 key the pod never saw, against a copy of the pinned known_hosts:
    the login must be refused (ssh exit 255). The key is deleted with its directory."""
    tmp = Path(tempfile.mkdtemp(prefix="m4-throwaway-"))
    try:
        os.chmod(tmp, 0o700)
        key = tmp / "id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "m4-throwaway", "-f", str(key)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        known = tmp / "known_hosts"
        shutil.copyfile(known_hosts_of(str(data["pod_id"])), known)
        r = ssh(data, "true\n", key=key, known_hosts=known, timeout_s=60)
        return {"rc": r["rc"], "stderr_tail": r["stderr_tail"]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pod_sshd(data: dict[str, Any]) -> dict[str, Any]:
    r = ssh(data, SSHD_SCRIPT, timeout_s=60)
    pub = manager_key().with_name(manager_key().name + ".pub")
    blob = key_blob(pub.read_text()) if pub.is_file() else ""
    out = {"rc": r["rc"], "stderr_tail": r["stderr_tail"] if r["rc"] != 0 else ""}
    out.update(sshd_summary(r["stdout"], blob))
    tw = throwaway_login(data)
    out["throwaway_rc"] = tw["rc"]
    out["throwaway_stderr_tail"] = tw["stderr_tail"]
    return out


def metric_names(text: str) -> list[str]:
    """Every sample name and `# TYPE` family name in Prometheus text, sorted."""
    names: set[str] = set()
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            parts = line.split()
            if len(parts) >= 3:
                names.add(parts[2])
            continue
        if not line or line.startswith("#"):
            continue
        m = SAMPLE_RE.match(line)
        if m is not None:
            names.add(m.group("name"))
    return sorted(names)


def samples(text: str, names: list[str]) -> list[list[Any]]:
    """[name, labels, value] of each sample whose name is one of `names`."""
    want = set(names)
    out: list[list[Any]] = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = SAMPLE_RE.match(line)
        if m is None or m.group("name") not in want:
            continue
        try:
            value = float(m.group("value"))
        except ValueError:
            continue
        labels = dict(LABEL_RE.findall(m.group("labels") or ""))
        out.append([m.group("name"), labels, value])
    return out


def pool_replica(model: str, pod_id: str) -> dict[str, Any] | None:
    """The replica `pod_id` in `loom:pool:<model>` (it holds the pod token)."""
    import redis

    client = redis.Redis.from_url(os.environ.get("LOOM_REDIS_URL") or "redis://redis:6379/0")
    try:
        raw: Any = client.hget(f"loom:pool:{model}", "replicas")
    finally:
        client.close()
    if not raw:
        return None
    for rep in json.loads(raw):
        if isinstance(rep, dict) and rep.get("id") == pod_id:
            return rep
    return None


def client_tls() -> ssl.SSLContext:
    """The manager's client TLS (`Pki.client_ssl_context`): TLS 1.3, the trust bundle
    (else the pod CA) as the only roots, the manager's client certificate."""
    bundle = (os.environ.get("LOOM_POOLMGR_CA_BUNDLE") or "").strip()
    if bundle and not os.path.isfile(bundle):
        bundle = ""  # compose names the path whether or not a rollover wrote it
    ca = bundle or os.environ.get("LOOM_POOLMGR_CA_CERT") or ""
    cert = os.environ.get("LOOM_POOLMGR_CLIENT_CERT") or ""
    key = os.environ.get("LOOM_POOLMGR_CLIENT_KEY") or ""
    if not (ca and cert and key):
        raise SystemExit("m4_pod_checks: the manager's CA or client certificate is not set")
    ctx = ssl.create_default_context(cafile=ca)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(cert, key)
    return ctx


def proxy_metrics(data: dict[str, Any]) -> dict[str, Any]:
    import httpx

    pod_id = check_pod_id(data.get("pod_id"))
    rep = pool_replica(str(data["model"]), pod_id)
    if rep is None:
        return {"ok": False, "error": f"no replica {pod_id} in the pool of {data['model']}"}
    with httpx.Client(verify=client_tls(), timeout=20, trust_env=False) as http:
        r = http.get(
            str(rep["url"]) + "/metrics",
            headers={TOKEN_HEADER: str(rep["token"])},
            extensions={"sni_hostname": str(rep["server_name"])},
        )
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": "GET /metrics was not 200"}
    return {"ok": True, "status": 200, "names": metric_names(r.text)}


def poolmgr_metrics(names: list[str]) -> dict[str, Any]:
    import httpx

    port = int(os.environ.get("LOOM_POOLMGR_METRICS_PORT") or 9102)
    text = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=10, trust_env=False).text
    return {"samples": samples(text, list(names))}


def _s3() -> tuple[Any, str] | None:
    bucket = os.environ.get("LOOM_POOLMGR_LEASE_BUCKET") or ""
    if not bucket or not os.environ.get("AWS_SHARED_CREDENTIALS_FILE"):
        return None
    boto3 = importlib.import_module("boto3")
    return boto3.client("s3"), bucket


def s3_error(e: BaseException) -> str:
    """What a failed S3 call reports: the ClientError's code (`AccessDenied`), else the
    exception's type. Never its message: that names the bucket
    (`loom-platform-leases-<account id>`) and the caller's ARN with the account id."""
    resp = getattr(e, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        if code:
            return str(code)
    return type(e).__name__


def lease_record(data: dict[str, Any]) -> dict[str, Any]:
    """serving/leases/<pod id>. Whether it exists comes from a list of that exact key:
    the writer's ListBucket is granted on the lease prefix only (`s3:prefix`,
    infra/aws/platform/iam.tf), so a get of a missing key may answer 403 AccessDenied
    rather than 404, and "missing" and "refused" must not look alike (C15's "record gone").
    A failed call gives {"available": true, "error": <code>}."""
    pod_id = check_pod_id(data.get("pod_id"))
    s3 = _s3()
    if s3 is None:
        return {"available": False}
    client, bucket = s3
    key = LEASE_PREFIX + pod_id
    try:
        page = client.list_objects_v2(Bucket=bucket, Prefix=key)
        if not any(o.get("Key") == key for o in page.get("Contents") or []):
            return {"available": True, "exists": False}
        out = client.get_object(Bucket=bucket, Key=key)
    except Exception as e:
        if s3_error(e) == "NoSuchKey":  # deleted between the list and the get
            return {"available": True, "exists": False}
        return {"available": True, "error": s3_error(e)}
    doc = json.loads(out["Body"].read())
    modified = out.get("LastModified")
    return {
        "available": True,
        "exists": True,
        "lease_until": doc.get("lease_until"),
        "written_at": doc.get("written_at"),
        "last_modified": modified.isoformat() if modified is not None else None,
    }


def lease_prefix() -> dict[str, Any]:
    s3 = _s3()
    if s3 is None:
        return {"available": False}
    client, bucket = s3
    keys: list[str] = []
    token: str | None = None
    while True:
        kw: dict[str, Any] = {"Bucket": bucket, "Prefix": LEASE_PREFIX}
        if token:
            kw["ContinuationToken"] = token
        try:
            page = client.list_objects_v2(**kw)
        except Exception as e:  # its code only (see `s3_error`)
            return {"available": True, "error": s3_error(e)}
        keys += [str(o["Key"]) for o in page.get("Contents") or []]
        token = page.get("NextContinuationToken")
        if not page.get("IsTruncated") or not token:
            break
    return {"available": True, "keys": sorted(keys)}


GPU_RUNTIME_QUERY = (
    "query Pod($podId: String!) { pod(input: {podId: $podId}) { id runtime {"
    " uptimeInSeconds gpus { id gpuUtilPercent memoryUtilPercent } } } }"
)


def gpu_runtime(data: dict[str, Any]) -> dict[str, Any]:
    """C9's API half: `runtime.gpus[]` of the pod. Fields that do not exist (a GraphQL
    error) are reported as not available, with the error (the key is redacted)."""
    pod_id = check_pod_id(data.get("pod_id"))
    key = os.environ.get("RUNPOD_API_KEY") or ""
    if not key:
        return {"available": False, "error": "RUNPOD_API_KEY is not set"}
    from pydantic import SecretStr

    from loom_bench.providers.runpod_api import RunpodApi, RunpodApiError

    try:
        with RunpodApi(SecretStr(key), user_agent="loom-m4-acceptance") as api:
            d = api.graphql(GPU_RUNTIME_QUERY, {"podId": pod_id})
    except RunpodApiError as e:
        return {"available": False, "error": str(e)[:300]}
    runtime = (d.get("pod") or {}).get("runtime") or {}
    gpus = runtime.get("gpus")
    if not isinstance(gpus, list):
        return {"available": True, "gpus": [], "runtime": bool(runtime)}
    return {
        "available": True,
        "runtime": True,
        "gpus": [
            {
                "gpu_util_percent": g.get("gpuUtilPercent"),
                "memory_util_percent": g.get("memoryUtilPercent"),
            }
            for g in gpus
            if isinstance(g, dict)
        ],
    }


# C15's clock offset: one SSH session whose script prints the pod's clock each time it
# reads a line; the box timestamps each request (t1) and answer (t2). The pod printed at
# some box time in [t1, t2], so theta = pod - box lies in [p - t2, p - t1]; the round with
# the smallest t2 - t1 bounds it tightest.
CLOCK_SCRIPT = "while IFS= read -r _; do date +%s.%N; done\n"
CLOCK_ROUNDS = 6
CLOCK_ROUND_TIMEOUT_S = 10.0


def clock_offset(rounds: list[tuple[float, float, float]]) -> dict[str, Any]:
    """(t1, t2, p) per round (box send time, box answer time, the pod's clock, all epoch
    seconds) -> the tightest bound on theta = pod clock - box clock."""
    good = [(t1, t2, p) for t1, t2, p in rounds if t2 >= t1]
    if not good:
        return {"measured": False, "rounds": len(rounds)}
    t1, t2, p = min(good, key=lambda r: r[1] - r[0])
    return {
        "measured": True,
        "rounds": len(rounds),
        "theta_lo": round(p - t2, 6),
        "theta_hi": round(p - t1, 6),
        "rtt_ms": round((t2 - t1) * 1000, 3),
    }


def pod_clock(data: dict[str, Any]) -> dict[str, Any]:
    """`CLOCK_ROUNDS` request/answer rounds over one pinned SSH session (`bash -s` reads the
    script, then its loop reads the rest of stdin line by line)."""
    import select
    import time

    from loom_bench.providers.runpod_ssh import SshTarget, ssh_argv

    pod_id = check_pod_id(data.get("pod_id"))
    target = SshTarget(
        host=str(data["host"]),
        port=int(data["port"]),
        key_path=manager_key(),
        known_hosts=known_hosts_of(pod_id),
    )
    argv = strict_argv(ssh_argv(target))
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    assert proc.stdin is not None and proc.stdout is not None
    rounds: list[tuple[float, float, float]] = []
    error = None
    try:
        proc.stdin.write(CLOCK_SCRIPT.encode())
        proc.stdin.flush()
        buf = b""
        for _ in range(CLOCK_ROUNDS):
            t1 = time.time()
            proc.stdin.write(b"x\n")
            proc.stdin.flush()
            while b"\n" not in buf:
                ready, _, _ = select.select([proc.stdout], [], [], CLOCK_ROUND_TIMEOUT_S)
                if not ready:
                    raise TimeoutError("no answer from the pod's clock")
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    raise EOFError("the SSH session ended")
                buf += chunk
            t2 = time.time()
            line, buf = buf.split(b"\n", 1)
            rounds.append((t1, t2, float(line.decode().strip())))
    except (OSError, ValueError, TimeoutError, EOFError) as e:
        error = type(e).__name__
    finally:
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    out = clock_offset(rounds)
    if error is not None:
        out.update(measured=False, error=error)
    return out


# `pod-logs`: the fetch's whole output is read here (gzip'd, base64'd: a few MB), never
# printed; only the archived files' names, sizes and hashes leave the container.
POD_LOGS_STDOUT_MAX = 256 * 1024 * 1024
POD_LOG_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def pod_logs(data: dict[str, Any]) -> dict[str, Any]:
    """M4 decision D2 (2026-12-09): the pod's logs into the manager's pod-log archive
    (`$LOOM_POOLMGR_STATE_DIR/pod-logs`, on the box `/var/lib/loom/poolmgr/pod-logs`),
    named `<UTC time>Z-<pod id>-m4-<label><suffix>`, by the manager's own fetch script
    and archive writer (`loom_poolmgr.podlogs`), so the driver's copies and the manager's
    look alike."""
    pod_id = check_pod_id(data.get("pod_id"))
    label = str(data.get("label") or "")
    if not POD_LOG_LABEL_RE.match(label):
        raise SystemExit(f"m4_pod_checks: bad label {label!r}")
    state = os.environ.get("LOOM_POOLMGR_STATE_DIR") or ""
    if not state:
        raise SystemExit("m4_pod_checks: LOOM_POOLMGR_STATE_DIR is not set")
    podlogs = importlib.import_module("loom_poolmgr.podlogs")
    timeout_s = float(data.get("timeout_s") or 120)
    r = ssh(data, podlogs.FETCH_SCRIPT, timeout_s=timeout_s, max_stdout=POD_LOGS_STDOUT_MAX)
    out: dict[str, Any] = {"rc": r["rc"], "files": [], "problems": []}
    if r["rc"] != 0:
        out["stderr_tail"] = r["stderr_tail"]
        return out
    written, problems = podlogs.archive_fetched(
        Path(state) / "pod-logs",
        pod_id,
        r["stdout"],
        why=f"the M4 driver's copy at {label}",
        label=f"m4-{label}",
    )
    for p in written:
        body = p.read_bytes()
        out["files"].append(
            {"name": p.name, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        )
    out["problems"] = problems
    return out


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    data: Any = globals().get("M4_DATA")
    if cmd == "pod-ssh":
        out = ssh(data, str(data["script"]), timeout_s=float(data.get("timeout_s") or 60))
    elif cmd == "pod-sshd":
        out = pod_sshd(data)
    elif cmd == "proxy-metrics":
        out = proxy_metrics(data)
    elif cmd == "poolmgr-metrics":
        out = poolmgr_metrics(list(data or []))
    elif cmd == "lease-record":
        out = lease_record(data)
    elif cmd == "lease-prefix":
        out = lease_prefix()
    elif cmd == "gpu-runtime":
        out = gpu_runtime(data)
    elif cmd == "pod-clock":
        out = pod_clock(data)
    elif cmd == "pod-logs":
        out = pod_logs(data)
    else:
        raise SystemExit(f"m4_pod_checks: unknown command {cmd!r}")
    print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
