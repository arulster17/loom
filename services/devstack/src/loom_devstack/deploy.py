"""loom-deploy: the production deploy on the box (docs/phase1-m3-spec.md §6.3, §6.6, §6.12).

    loom-deploy secrets init              generate the secrets Loom makes (once; never overwrites)
    loom-deploy ses-smtp-password         derive the SES SMTP password from an IAM access key
    loom-deploy apply --release <sha>     fetch the release, render secrets, migrate, update
                [--only SVC] [--force-ca-switch]
                [--serving m3|m4-8b|m4-70b] [--force-serving-switch]
    loom-deploy status                    the current release and the compose services
    loom-deploy rollback                  apply the previous release
    loom-deploy acceptance --p4-release <sha> [-- <loom-m3-acceptance options>]
    loom-deploy acceptance --driver m4 -- <loom-m4-acceptance arguments>

This is one module that uses **only the standard library** (a test enforces it), so it runs
on the box with the host's Python 3.12 and no packages: `python3.12 -S loom-deploy.py <command>`
(the release bundle carries a copy; it also runs on the system Python 3.9) or
`python -S -m loom_devstack.deploy`. It calls the `aws` CLI, `docker compose`, `openssl`
and `chown`; it imports nothing from its own package.

Every box path is under `LOOM_DEPLOY_ROOT` (unset on the box): `<root>/run/loom/` (rendered
secrets and env files; must be a tmpfs) and `<root>/var/lib/loom/` (the release record, the
deploy log, the extracted releases, the data volumes). The compose project is
`LOOM_DEPLOY_PROJECT` (default `loom`), always passed as `-p`. Exit codes: 0 done, 2 refused
(the reason on stderr, nothing changed), 1 any other failure.

The serving mode (M4, docs/phase1-m4-spec.md §2 P10): `--serving` picks the serving file
and the variables the gateway and the manager run with: `m3`, the mock backend (M3's state,
the default before any mode is recorded), or `m4-8b` / `m4-70b`, real RunPod pods of one
model. Omitted, an apply keeps the mode `release.json` records. A switch is refused while
`serving_pods` shows a live pod.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets as pysecrets
import shutil
import ssl
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # TypeGuard is Python 3.10+; the box's system python3 is 3.9
    from typing import TypeGuard

SITE_PARAMETER = "/loom/platform/site"
SECRET_PREFIX = "loom/platform/"
RDS_CA_PATH = "/etc/loom/rds-ca.pem"
DATABASE = "loom_platform"
APP_USER = "loom_app"
DEFAULT_REGION = "us-east-1"
ACME_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"

# §6.6 step 4: the update order. `redis` only when its image changed, or a full apply finds
# the apply-in-progress marker.
ORDER = ("redis", "billing", "gateway", "poolmgr", "web", "caddy", "prometheus", "grafana")
# §6.12: the compose.env variable of each Loom image, by manifest key.
IMAGE_VARS = {
    "LOOM_IMAGE_GATEWAY": "gateway",
    "LOOM_IMAGE_BILLING": "billing",
    "LOOM_IMAGE_WEB": "web",
    "LOOM_IMAGE_POOLMGR": "poolmgr",
    "LOOM_IMAGE_DEVSTACK": "migrate",
    "LOOM_IMAGE_CADDY": "caddy",
}
# §6.12: the uid each image runs as (the owner of its rendered secrets).
UIDS = {
    "gateway": 10001,
    "billing": 10001,
    "web": 1001,
    "poolmgr": 0,
    "migrate": 0,
    "acceptance": 0,
    "redis": 999,
    "grafana": 472,
}
# §6.12: the volume directories under <root>/var/lib/loom and their owner.
VOLUMES = {
    "redis": 999,
    "gateway-spool": 10001,
    "caddy": 0,
    "poolmgr": 0,
    "prometheus": 65534,
    "gateway-cert": 10001,
}
ENV_SERVICES = ("caddy", "web", "gateway", "billing", "poolmgr", "migrate", "acceptance")
REDIS_CLIENTS = ("gateway", "billing", "poolmgr", "web", "acceptance")
SITE_STRINGS = (
    "domain",
    "brand_name",
    "ops_email",
    "releases_bucket",
    "db_host",
    "db_master_secret_arn",
)
# The pool manager's name for the gateway's client certificate file (loom_poolmgr.pki).
GATEWAY_CERT_FILE = "loom-gateway.pem"
SHA = re.compile(r"[0-9a-f]{40}")
ECR_REGISTRY = re.compile(r"^(\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com)/")
DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", re.I)
HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+$")
HEALTH_FORMAT = "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}"
STARTED_FORMAT = "{{.State.StartedAt}}"

# M4 (docs/phase1-m4-spec.md §2 P10, §3): the serving modes. Each is the release's
# `serving.<mode>.yaml` and a set of variables, rendered together.
SERVING_MODES = ("m3", "m4-8b", "m4-70b")
DEFAULT_SERVING = "m3"  # a box with no recorded mode runs M3's
# The slot an m4 template has for the box's address (`gateway_egress_cidrs`).
ELASTIC_IP_SLOT = "__LOOM_ELASTIC_IP__"
# <root>/run/loom/serving, mounted read-only at /etc/loom/serving into gateway and poolmgr.
SERVING_DIR_IN_CONTAINER = "/etc/loom/serving"
SERVING_FILE = "serving.yaml"
PROXY_BUNDLE_FILE = "podproxy-bundle.tar"
# The manager's M4 secret files, in its secrets directory (P7, P9).
POOLMGR_SECRETS_IN_CONTAINER = "/run/loom/secrets/poolmgr"
SSH_KEY_FILE = "id_ed25519"  # the manager reads `<key>.pub` next to it (SshIdentity.load)
AWS_CREDENTIALS_FILE = "aws-credentials"
# Serving mode m3: the mock backend (provider local, the pods inside the poolmgr
# container), reached over the compose network (compose.prod.yml's fixed subnet).
MOCK_ENV = {
    "LOOM_POOLMGR_MOCK_BACKEND": "true",
    "LOOM_POOLMGR_LOCAL_HOST": "poolmgr",
    "LOOM_POOLMGR_ALLOW_CIDRS": "10.214.0.0/24",
}
# Every variable compose.prod.yml takes from compose.env by name (`NAME:`, no value): set
# in a container only when compose.env sets it. Compose prefers its own environment to the
# env file, so `Compose` runs it without these names.
SERVING_ENV = (
    "LOOM_CLOUD",
    *MOCK_ENV,
    "LOOM_POOLMGR_LEASE_BUCKET",
    "LOOM_POOLMGR_PROXY_BUNDLE",
    "LOOM_POOLMGR_SSH_KEY",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_DEFAULT_REGION",
    "AWS_EC2_METADATA_DISABLED",
)
S3_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
AWS_KEY_ID = re.compile(r"^[A-Z0-9]{16,128}$")
# M4's driver (docs/phase1-m4-spec.md §7): its subcommands and phases, as `--driver m4` reads
# the words after `--`.
M4_COMMANDS = (
    "plan", "rehearse", "run", "teardown-money", "teardown", "verdict", "c18-look", "probe",
)  # fmt: skip
M4_PHASES = ("8b", "70b")
# `probe` (loom_devstack.m4_probe): one 8B pod, a diagnostic run with no verdict, in serving
# mode m4-8b only; its report is `m4-probe-<UTC>.json`, never a session's.
M4_PROBE_MODE = "m4-8b"
# `c18-look --phase P` (C18's later console look, spec §4 C18, §9 Q16 and Q17): the report
# it completes, the teardown's too; `--kind late` (M4's late re-read) the teardown's only.
M4_LOOK_PHASES = ("8b", "70b", "teardown")
M4_LOOK_KINDS = ("look", "late")
# A prepared request set's file name (P13): `manifest.json`, `chat-sharegpt-8b.jsonl`, ...
REQUEST_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Refused(Exception):
    """The apply (or acceptance) is refused: exit 2, nothing changed."""


class DeployError(Exception):
    """Any other failure: exit 1."""


# ---------------------------------------------------------------------------- environment


class Paths:
    """The box paths, under LOOM_DEPLOY_ROOT (unset on the box)."""

    def __init__(self) -> None:
        raw = os.environ.get("LOOM_DEPLOY_ROOT", "")
        self.root_text = raw
        self.root = Path(raw) if raw else Path("/")
        self.run_loom = self.root / "run" / "loom"
        self.var_lib = self.root / "var" / "lib" / "loom"
        self.release_json = self.var_lib / "release.json"
        self.apply_marker = self.var_lib / "apply-in-progress.json"
        self.deploy_log = self.var_lib / "deploy.log"
        self.acceptance = self.var_lib / "acceptance"
        self.compose_env = self.run_loom / "compose.env"


def region() -> str:
    return os.environ.get("AWS_REGION") or DEFAULT_REGION


def project() -> str:
    return os.environ.get("LOOM_DEPLOY_PROJECT") or "loom"


def health_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("LOOM_DEPLOY_HEALTH_TIMEOUT_S", "300")))
    except ValueError:
        return 300.0


def now() -> str:
    # dt.UTC is Python 3.11+; the box's system python3 is 3.9
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")  # noqa: UP017


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def run_cmd(
    cmd: Sequence[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    inherit: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a tool. Nothing secret is ever an argument; secrets go in `input_text`. A failure
    names the tool and its first words only, with the tail of its stderr (never its input).
    `env`: the tool's whole environment (default: this process's)."""
    try:
        r = subprocess.run(
            list(cmd),
            input=input_text if input_text is not None else ("" if not inherit else None),
            capture_output=not inherit,
            text=True,
            cwd=cwd,
            env=env,
        )
    except OSError as e:
        raise DeployError(f"{cmd[0]}: cannot run: {e}") from None
    if check and r.returncode != 0:
        words = " ".join(w for w in cmd[1:4] if not w.startswith("-"))
        tail = (r.stderr or "").strip()[-400:] if not inherit else ""
        raise DeployError(f"{cmd[0]} {words} failed (exit {r.returncode}) {tail}".strip())
    return r


def aws(
    *args: str, input_text: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return run_cmd(
        ["aws", *args, "--region", region(), "--no-cli-pager"], input_text=input_text, check=check
    )


# ---------------------------------------------------------------------------- the deploy log


class DeployLog:
    """`<root>/var/lib/loom/deploy.log`: JSON Lines, appended and printed (§6.12)."""

    def __init__(self, paths: Paths, release: str) -> None:
        self.paths, self.release = paths, release

    def record(self, step: str, status: str, **extra: Any) -> None:
        rec: dict[str, Any] = {"ts": now(), "release": self.release, "step": step, "status": status}
        for key in ("service", "only", "detail"):
            if key in extra and (extra[key] is not None or key == "only"):
                rec[key] = extra[key]
        line = json.dumps(rec)
        self.paths.var_lib.mkdir(parents=True, exist_ok=True)
        with open(self.paths.deploy_log, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(line, flush=True)


# ---------------------------------------------------------------------------- checks


def mount_fstype(path: Path) -> str | None:
    """The filesystem type of the mount that holds `path` (or its nearest existing parent),
    from /proc/self/mountinfo; None when it cannot be read."""
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    real = os.path.realpath(p)
    best, fstype = "", None
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields = left.split()
        if not sep or len(fields) < 5 or not right.split():
            continue
        point = fields[4].replace("\\040", " ")
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(best):
            best, fstype = point, right.split()[0]
    return fstype


def check_tmpfs(paths: Paths) -> None:
    kind = mount_fstype(paths.run_loom)
    if kind != "tmpfs":
        raise Refused(
            f"{paths.run_loom} is not on a tmpfs (filesystem: {kind or 'unknown'}): rendered "
            "secrets must never reach a disk"
        )


def check_database_url(url: str) -> None:
    """D10 (§6.4): a database URL must name `sslmode=verify-full` and the RDS CA file."""
    u = urllib.parse.urlsplit(url)
    if not (
        u.scheme == "postgres" or u.scheme == "postgresql" or u.scheme.startswith("postgresql+")
    ):
        raise Refused("a database URL is not a postgresql:// URL")
    query = urllib.parse.parse_qs(u.query, keep_blank_values=True)
    if query.get("sslmode") != ["verify-full"]:
        raise Refused("a database URL lacks sslmode=verify-full (D10)")
    if query.get("sslrootcert") != [RDS_CA_PATH]:
        raise Refused(f"a database URL lacks sslrootcert={RDS_CA_PATH} (D10)")


def validate_site(doc: Any) -> dict[str, Any]:
    """§6.11, §6.12: every key present and non-empty, and sane (the domain and the name end
    up in host names and a mail sender)."""
    if not isinstance(doc, dict):
        raise Refused(f"the site parameter {SITE_PARAMETER} is not a JSON object")
    problems: list[str] = []
    for key in SITE_STRINGS:
        value = doc.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"`{key}` is missing or empty")
    port = doc.get("db_port")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        problems.append("`db_port` is missing or not a port number")
    if not problems:
        if not DOMAIN.match(doc["domain"]):
            problems.append("`domain` is not a plain domain name")
        name = doc["brand_name"]
        # The name is the display name of EMAIL_FROM (`<name> <no-reply@<domain>>`), so it
        # holds none of the characters RFC 5322 treats as special there.
        if (
            len(name) > 64
            or any(c in name for c in '"<>\\,;:@()[]')
            or any(ord(c) < 32 for c in name)
        ):
            problems.append(
                "`brand_name` is longer than 64 characters or holds a control character or "
                'one of , ; : @ ( ) [ ] < > " \\'
            )
        if not EMAIL.match(doc["ops_email"]):
            problems.append("`ops_email` is not an email address")
        if not HOST.match(doc["db_host"]):
            problems.append("`db_host` is not a host name")
    if problems:
        raise Refused(f"the site parameter {SITE_PARAMETER}: " + "; ".join(problems))
    # The URLs apply renders from it must pass D10.
    check_database_url(db_url(APP_USER, "x", doc["db_host"], doc["db_port"]))
    return doc


# ---------------------------------------------------------------------------- plan_steps


def _running(current: dict[str, Any] | None) -> dict[str, str]:
    """The release each service runs: `current["running"]` (loom-deploy's own record), else
    every service runs `current["sha"]`."""
    if not current:
        return {}
    running = current.get("running")
    if isinstance(running, dict):
        return {str(k): str(v) for k, v in running.items()}
    return dict.fromkeys(ORDER, str(current.get("sha")))


def _image(manifest: dict[str, Any] | None, service: str) -> Any:
    return ((manifest or {}).get("images") or {}).get(service)


def plan_steps(
    current: dict[str, Any] | None,
    target: dict[str, Any],
    only: Collection[str] | None = None,
) -> list[tuple[str, ...]]:
    """The apply's steps, a pure function (§6.6): `("migrate",)`, then `("up", <service>)` in
    the P4 order (redis only if its image changed; with `only`, exactly those services).
    Raises `Refused` naming the gateway when the poolmgr would run another release than
    the gateway (P4). `current` is the running release's manifest (None before the first
    deploy), optionally with `running`: the release of each service."""
    if only is None:
        names = [
            s
            for s in ORDER
            if s != "redis" or current is None or _image(current, s) != _image(target, s)
        ]
    else:
        wanted = set(only)
        unknown = sorted(wanted - set(ORDER))
        if unknown:
            raise Refused(f"unknown service(s) in --only: {', '.join(unknown)}")
        names = [s for s in ORDER if s in wanted]
    sha = str(target["sha"])
    running = _running(current)
    gateway = sha if "gateway" in names else running.get("gateway")
    poolmgr = sha if "poolmgr" in names else running.get("poolmgr")
    if "poolmgr" in names and poolmgr != gateway:
        runs = f"release {str(gateway)[:12]}" if gateway else "nothing"
        raise Refused(
            f"P4: poolmgr would run release {sha[:12]} while the gateway runs {runs}; the "
            "gateway must be updated first (include gateway in --only, or apply the "
            "gateway's release before the poolmgr's)"
        )
    return [("migrate",), *(("up", s) for s in names)]


# ---------------------------------------------------------------------------- AWS reads


def secret_id(name: str) -> str:
    return SECRET_PREFIX + name


def get_secret(secret: str) -> str | None:
    """A secret's value, None when the container has no value (or does not exist)."""
    r = aws("secretsmanager", "get-secret-value", "--secret-id", secret, check=False)
    if r.returncode != 0:
        if "ResourceNotFoundException" in (r.stderr or ""):
            return None
        raise DeployError(f"aws secretsmanager get-secret-value failed: {r.stderr.strip()[-300:]}")
    try:
        value = json.loads(r.stdout)["SecretString"]
    except (ValueError, KeyError, TypeError):
        raise DeployError("aws secretsmanager get-secret-value: no SecretString") from None
    return str(value)


def has_value(name: str) -> bool:
    return bool(_has_value(name, missing_ok=False))


def _has_value(name: str, *, missing_ok: bool) -> bool | None:
    r = aws("secretsmanager", "describe-secret", "--secret-id", secret_id(name), check=False)
    if r.returncode != 0:
        if missing_ok and "ResourceNotFoundException" in (r.stderr or ""):
            return None
        raise DeployError(
            f"secret {secret_id(name)} cannot be read (is the Terraform applied?): "
            f"{(r.stderr or '').strip()[-300:]}"
        )
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        raise DeployError("aws secretsmanager describe-secret: not JSON") from None
    return bool(doc.get("VersionIdsToStages"))


def put_secret(name: str, value: str) -> None:
    aws(
        "secretsmanager",
        "put-secret-value",
        "--secret-id",
        secret_id(name),
        "--secret-string",
        "file:///dev/stdin",
        input_text=value,
    )


def read_site() -> dict[str, Any]:
    r = aws("ssm", "get-parameter", "--name", SITE_PARAMETER)
    try:
        return json.loads(json.loads(r.stdout)["Parameter"]["Value"])  # type: ignore[no-any-return]
    except (ValueError, KeyError, TypeError):
        raise DeployError(f"{SITE_PARAMETER} is not a JSON document") from None


# ---------------------------------------------------------------------------- secrets init


def _crypto_dir() -> Path:
    base = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
    d = Path(tempfile.mkdtemp(prefix="loom-pki-", dir=base))
    d.chmod(0o700)
    return d


def _openssl(work: Path, *args: str) -> None:
    run_cmd(["openssl", *args], cwd=work)


def _genkey(work: Path, name: str) -> None:
    _openssl(
        work, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", name
    )
    (work / name).chmod(0o600)


def make_ca(cn: str, days: int) -> tuple[str, str]:
    """A self-signed EC P-256 CA (path length 0): (certificate PEM, private key PEM)."""
    work = _crypto_dir()
    try:
        _genkey(work, "ca.key")
        _openssl(
            work, "req", "-x509", "-new", "-key", "ca.key", "-sha256", "-days", str(days),
            "-subj", f"/O=Loom/CN={cn}",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash",
            "-out", "ca.crt",
        )  # fmt: skip
        return (work / "ca.crt").read_text(), (work / "ca.key").read_text()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def issue_cert(
    ca_crt: str, ca_key: str, cn: str, *, server: bool, dns: Sequence[str], days: int
) -> tuple[str, str]:
    """A leaf signed by the CA: (certificate PEM, private key PEM); serverAuth with the
    given names, or clientAuth."""
    work = _crypto_dir()
    try:
        for name, text in (("ca.crt", ca_crt), ("ca.key", ca_key)):
            p = work / name
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
        _genkey(work, "leaf.key")
        _openssl(
            work, "req", "-new", "-key", "leaf.key", "-subj", f"/O=Loom/CN={cn}", "-out", "leaf.csr"
        )
        ext = [
            "basicConstraints=critical,CA:FALSE",
            "keyUsage=critical,digitalSignature",
            f"extendedKeyUsage={'serverAuth' if server else 'clientAuth'}",
            "subjectKeyIdentifier=hash",
            "authorityKeyIdentifier=keyid",
        ]
        if dns:
            ext.append("subjectAltName=" + ",".join(f"DNS:{d}" for d in dns))
        (work / "ext.cnf").write_text("\n".join(ext) + "\n")
        _openssl(
            work, "x509", "-req", "-in", "leaf.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", str(days), "-sha256", "-extfile", "ext.cnf",
            "-out", "leaf.crt",
        )  # fmt: skip
        return (work / "leaf.crt").read_text(), (work / "leaf.key").read_text()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def token() -> str:
    return pysecrets.token_urlsafe(32)


# RFC 8410 DER prefixes of an ed25519 key as `openssl pkey -outform DER` writes it: the
# PKCS#8 private key (version 0, the 32-byte seed in an OCTET STRING) and the
# SubjectPublicKeyInfo (the 32-byte public key in a BIT STRING).
ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")
ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
OPENSSH_MAGIC = b"openssh-key-v1\0"
_OPENSSH_BLOCK = re.compile(
    r"-----BEGIN OPENSSH PRIVATE KEY-----(.*?)-----END OPENSSH PRIVATE KEY-----", re.S
)


def _ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def make_ssh_key(comment: str = "loom-poolmgr") -> tuple[str, str]:
    """A new ed25519 SSH key (M4 P7, the manager's key for serving pods): (the private key
    in OpenSSH's format, unencrypted; the public key line). openssl makes the key, as it
    makes the CAs; the OpenSSH encoding (OpenSSH's PROTOCOL.key) is written here, so the
    box needs neither ssh-keygen nor a package."""
    work = _crypto_dir()
    try:
        _openssl(work, "genpkey", "-algorithm", "ed25519", "-out", "ssh.pem")
        (work / "ssh.pem").chmod(0o600)
        _openssl(work, "pkey", "-in", "ssh.pem", "-outform", "DER", "-out", "ssh.der")
        _openssl(
            work, "pkey", "-in", "ssh.pem", "-pubout", "-outform", "DER", "-out", "ssh.pub.der"
        )
        private_der = (work / "ssh.der").read_bytes()
        public_der = (work / "ssh.pub.der").read_bytes()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not (
        len(private_der) == len(ED25519_PKCS8_PREFIX) + 32
        and private_der.startswith(ED25519_PKCS8_PREFIX)
        and len(public_der) == len(ED25519_SPKI_PREFIX) + 32
        and public_der.startswith(ED25519_SPKI_PREFIX)
    ):
        raise DeployError("openssl did not write an ed25519 key in the expected DER form")
    seed, public = private_der[-32:], public_der[-32:]
    key_type = b"ssh-ed25519"
    public_blob = _ssh_string(key_type) + _ssh_string(public)
    check = os.urandom(4)
    body = check + check + public_blob + _ssh_string(seed + public) + _ssh_string(comment.encode())
    pad = 1
    while len(body) % 8:
        body += bytes([pad])
        pad += 1
    blob = (
        OPENSSH_MAGIC
        + _ssh_string(b"none")  # cipher
        + _ssh_string(b"none")  # kdf
        + _ssh_string(b"")  # kdf options
        + struct.pack(">I", 1)
        + _ssh_string(public_blob)
        + _ssh_string(body)
    )
    text = base64.b64encode(blob).decode()
    lines = [text[i : i + 70] for i in range(0, len(text), 70)]
    private_pem = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        + "\n".join(lines)
        + "\n-----END OPENSSH PRIVATE KEY-----\n"
    )
    public_line = f"ssh-ed25519 {base64.b64encode(public_blob).decode()} {comment}"
    return private_pem, public_line


def openssh_public_blob(private_pem: str) -> bytes | None:
    """The public key blob an unencrypted OpenSSH private key holds; None when the text is
    not one (or is encrypted: the manager has no passphrase)."""
    m = _OPENSSH_BLOCK.search(private_pem)
    if not m:
        return None
    try:
        blob = base64.b64decode("".join(m.group(1).split()), validate=True)
    except ValueError:
        return None
    if not blob.startswith(OPENSSH_MAGIC):
        return None
    pos = len(OPENSSH_MAGIC)
    fields: list[bytes] = []
    for n in range(5):  # cipher, kdf, kdf options, the key count, the first public key
        if pos + 4 > len(blob):
            return None
        (size,) = struct.unpack(">I", blob[pos : pos + 4])
        pos += 4
        if n == 3:
            if size != 1:
                return None
            continue
        if pos + size > len(blob):
            return None
        fields.append(blob[pos : pos + size])
        pos += size
    cipher, kdf, _, public = fields
    if cipher != b"none" or kdf != b"none":
        return None
    return public


def has_value_if_exists(name: str) -> bool | None:
    """`has_value`, or None when the container does not exist (the M4 containers, before
    the Terraform that adds them is applied)."""
    return _has_value(name, missing_ok=True)


def cmd_secrets_init() -> int:
    """§6.3: generate and store the values Loom makes, without echoing them; never overwrite a
    secret that has a value; never touch the user's (stripe, ses-smtp) or `serving-runpod-key`.
    M4 (P7): also the manager's SSH key, `poolmgr-ssh`, once: a running pod authorizes the
    key it was created with, so adoption after a restart needs the same key."""
    generated = (
        "internal-token",
        "app-db-password",
        "auth",
        "redis",
        "pod-ca",
        "poolmgr-client",
        "grafana",
    )
    present = {name: has_value(name) for name in generated}
    new: dict[str, str] = {}
    if not present["internal-token"]:
        new["internal-token"] = token()
    if not present["app-db-password"]:
        new["app-db-password"] = token()
    if not present["auth"]:
        new["auth"] = json.dumps({"auth_secret": pysecrets.token_urlsafe(48)})
    if not present["redis"]:
        ca_crt, ca_key = make_ca("Loom Redis CA", 3650)
        crt, key = issue_cert(
            ca_crt, ca_key, "redis", server=True, dns=["redis", "localhost"], days=3650
        )
        new["redis"] = json.dumps(
            {
                "password": pysecrets.token_urlsafe(32),
                "ca_crt": ca_crt,
                "server_crt": crt,
                "server_key": key,
            }
        )
    pod_ca: dict[str, str] | None = None
    if not present["pod-ca"]:
        crt, key = make_ca("Loom pod CA", 730)
        pod_ca = {"crt": crt, "key": key}
        new["pod-ca"] = json.dumps(pod_ca)
    if not present["poolmgr-client"]:
        if pod_ca is None:
            existing = get_secret(secret_id("pod-ca"))
            try:
                pod_ca = json.loads(existing or "")
                assert pod_ca and pod_ca["crt"] and pod_ca["key"]
            except (ValueError, KeyError, AssertionError, TypeError):
                raise DeployError(
                    "secret pod-ca has no crt and key to sign the client certificate"
                ) from None
        crt, key = issue_cert(
            pod_ca["crt"],
            pod_ca["key"],
            "loom-poolmgr",
            server=False,
            dns=["loom-poolmgr"],
            days=700,
        )
        new["poolmgr-client"] = json.dumps({"crt": crt, "key": key})
    if not present["grafana"]:
        new["grafana"] = json.dumps({"admin_password": pysecrets.token_urlsafe(24)})
    # M4 (P7). Never regenerated: running pods authorize the key they were created with.
    ssh_present = has_value_if_exists("poolmgr-ssh")
    if ssh_present is False:
        private_key, public_key = make_ssh_key()
        new["poolmgr-ssh"] = json.dumps({"private_key": private_key, "public_key": public_key})
    for name in (*generated, "poolmgr-ssh"):
        if name in new:
            put_secret(name, new[name])
            print(f"secrets init: generated {secret_id(name)}")
        elif name == "poolmgr-ssh" and ssh_present is None:
            print(
                f"secrets init: {secret_id(name)} does not exist (the M4 Terraform is not "
                "applied yet), skipped"
            )
        else:
            print(f"secrets init: {secret_id(name)} already has a value, left as it is")
    return 0


def ses_smtp_password(secret_access_key: str, for_region: str) -> str:
    """AWS's documented derivation (SES developer guide, "Obtaining Amazon SES SMTP
    credentials"): the SigV4 key chain with the date 11111111 over SendRawEmail, version 4."""

    def sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    sig = sign(("AWS4" + secret_access_key).encode(), "11111111")
    for part in (for_region, "ses", "aws4_request", "SendRawEmail"):
        sig = sign(sig, part)
    return base64.b64encode(bytes([0x04]) + sig).decode()


def cmd_ses_smtp_password() -> int:
    """Reads `aws iam create-access-key`'s JSON on stdin (never a command-line argument),
    stores {"username", "password"} in loom/platform/ses-smtp; prints neither."""
    try:
        key = json.loads(sys.stdin.read())["AccessKey"]
        key_id, secret = key["AccessKeyId"], key["SecretAccessKey"]
        if not (isinstance(key_id, str) and key_id and isinstance(secret, str) and secret):
            raise ValueError("empty")
    except (ValueError, KeyError, TypeError):
        raise DeployError(
            "stdin is not `aws iam create-access-key` output (AccessKey.AccessKeyId and "
            "SecretAccessKey)"
        ) from None
    put_secret(
        "ses-smtp",
        json.dumps({"username": key_id, "password": ses_smtp_password(secret, region())}),
    )
    print("ses-smtp-password: stored loom/platform/ses-smtp")
    return 0


# ---------------------------------------------------------------------------- the release


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def s3_get(bucket: str, key: str, dest: Path) -> None:
    aws("s3", "cp", f"s3://{bucket}/{key}", str(dest))


def fetch_release(site: dict[str, Any], sha: str, work: Path, paths: Paths) -> dict[str, Any]:
    """§6.12: the manifest `releases/<sha>.json`, the compose file and the bundle it names,
    both sha256s checked, the bundle extracted to `<root>/var/lib/loom/releases/<sha>/`
    (and its compose.prod.yml checked to be the named one). Returns the manifest."""
    bucket = site["releases_bucket"]
    mpath = work / "manifest.json"
    s3_get(bucket, f"releases/{sha}.json", mpath)
    try:
        manifest = json.loads(mpath.read_text())
    except ValueError:
        raise DeployError(f"releases/{sha}.json is not JSON") from None
    if not isinstance(manifest, dict) or manifest.get("sha") != sha:
        raise DeployError(f"releases/{sha}.json does not describe release {sha}")
    images = manifest.get("images")
    if not isinstance(images, dict) or not all(isinstance(v, str) and v for v in images.values()):
        raise DeployError("the manifest's images are not all non-empty strings")
    missing = [s for s in IMAGE_VARS.values() if not images.get(s)]
    if missing:
        raise DeployError(f"the manifest names no image for {', '.join(missing)}")
    files: dict[str, Path] = {}
    for what in ("compose", "bundle"):
        entry = manifest.get(what)
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("sha256"), str)
        ):
            raise DeployError(f"the manifest has no {what} path and sha256")
        rel = entry["path"]
        if rel.startswith("/") or ".." in Path(rel).parts:
            raise DeployError(f"the manifest's {what} path {rel!r} is not a release key")
        dest = work / what
        s3_get(bucket, rel, dest)
        if sha256_of(dest) != entry["sha256"]:
            raise DeployError(f"the {what} file does not match the manifest's sha256")
        files[what] = dest
    target = paths.var_lib / "releases" / sha
    target.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(files["bundle"], "r:gz") as tar:
            if hasattr(tarfile, "data_filter"):  # 3.12, and the 3.9.17+ / 3.10.12+ backports
                tar.extractall(target, filter="data")
            else:  # an older 3.9: the same rule by hand, regular files and directories only
                members = tar.getmembers()
                for member in members:
                    parts = Path(member.name).parts
                    if (
                        member.name.startswith("/")
                        or ".." in parts
                        or not (member.isfile() or member.isdir())
                    ):
                        raise DeployError(f"the bundle holds an unsafe member {member.name!r}")
                    member.mode &= ~0o7000  # no setuid, setgid or sticky bit (the data filter)
                    # never apply the archive's owner: tarfile chowns only when running as
                    # root, so blank it to root (the running user), as the data filter does
                    member.uid = member.gid = 0
                    member.uname = member.gname = ""
                tar.extractall(target, members=members)
    except DeployError:
        raise
    except (tarfile.TarError, OSError) as e:
        raise DeployError(f"the bundle does not extract: {e}") from None
    extracted = target / "compose.prod.yml"
    if not extracted.is_file() or sha256_of(extracted) != manifest["compose"]["sha256"]:
        raise DeployError("the bundle's compose.prod.yml is not the one the manifest names")
    return manifest  # type: ignore[no-any-return]


def load_release(paths: Paths) -> dict[str, Any] | None:
    try:
        doc = json.loads(paths.release_json.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def current_view(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    """`release.json` as plan_steps' `current`: the release's manifest and who runs what."""
    if not rec or not isinstance(rec.get("manifest"), dict):
        return None
    return {**rec["manifest"], "sha": rec.get("release"), "running": rec.get("services") or {}}


def read_marker(paths: Paths) -> dict[str, Any] | None:
    """The apply-in-progress marker (§6.6, §6.12): None when nothing exists at its path, `{}`
    when something does but it cannot be read as a marker (that still counts as set)."""
    if not os.path.lexists(paths.apply_marker):
        return None
    try:
        doc = json.loads(paths.apply_marker.read_text())
    except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
        return {}
    if not isinstance(doc, dict):
        return {}
    release, only = doc.get("release"), doc.get("only")
    if not isinstance(release, str) or not SHA.fullmatch(release):
        return {}
    if only is not None and not (
        isinstance(only, list) and all(isinstance(s, str) and s in ORDER for s in only)
    ):
        return {}
    if not isinstance(doc.get("started_at"), str):
        return {}
    return doc


def recorded(rec: dict[str, Any] | None) -> str | None:
    """`release.json`'s release when it is a 40-hex sha."""
    value = str((rec or {}).get("release"))
    return value if SHA.fullmatch(value) else None


def full_apply_hint(marker: dict[str, Any], rec: dict[str, Any] | None) -> str:
    """The full apply to run; never reads the marker's `only` (it must not name the gateway)."""
    shas: list[str] = []
    for sha in (recorded(rec), marker.get("release")):
        if isinstance(sha, str) and sha not in shas:
            shas.append(sha)
    if not shas:
        return "run a full apply of the release you were applying"
    commands = " or ".join(f"`loom-deploy apply --release {s}`" for s in shas)
    return f"run a full apply first: {commands}"


def marker_reason(
    paths: Paths, marker: dict[str, Any], rec: dict[str, Any] | None, what: str
) -> str:
    unreadable = " and cannot be read" if not marker else ""
    return (
        f"{paths.apply_marker} exists{unreadable}: an apply did not finish, so which release "
        f"each service runs is not known; {what} is refused until a full apply succeeds; "
        + full_apply_hint(marker, rec)
    )


def write_marker(
    paths: Paths,
    sha: str,
    only: list[str] | None,
    pod_ca_pending: list[dict[str, Any]],
    serving: str = DEFAULT_SERVING,
) -> None:
    """§6.12: written before the first `up`, removed by the record step. M4-1:
    `pod_ca_pending` is the pod CA material (as `release.json`'s `pod_ca`) of every manager
    an unfinished apply may have brought up since the record. M4: `serving`, the mode the
    unfinished apply may have brought the gateway and the manager up in."""
    doc = {
        "release": sha,
        "only": only,
        "started_at": now(),
        "pod_ca_pending": pod_ca_pending,
        "serving": serving,
    }
    try:
        write_file(paths.apply_marker, json.dumps(doc) + "\n", 0o644)
    except OSError as e:
        with contextlib.suppress(OSError):
            paths.apply_marker.with_name(".apply-in-progress.json.tmp").unlink()
        raise DeployError(f"cannot write {paths.apply_marker}: {e}") from None


# ---------------------------------------------------------------------------- rendering


def quote_env(value: str) -> str:
    """One `KEY=value` value for a compose env file: literal (no `$` interpolation)."""
    if "\n" in value or "\r" in value or "\0" in value:
        raise DeployError("an environment value holds a newline")
    if "'" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$") + '"'


def env_text(values: dict[str, str]) -> str:
    return "".join(f"{k}={quote_env(v)}\n" for k, v in values.items())


def write_file(path: Path, data: str | bytes, mode: int, owner: int | None = None) -> None:
    """Replace `path` atomically with `data` at `mode` (no moment with another mode) and,
    with `owner`, owned by that uid before it is placed (a file a running service may
    re-read at any moment, `HOT_RELOADED`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        raw = data if isinstance(data, bytes) else data.encode()
        view = memoryview(raw)
        while view:  # os.write may write less than asked (a large file)
            view = view[os.write(fd, view) :]
        if owner is not None:
            try:
                os.fchown(fd, owner, owner)
            except PermissionError:  # not root (a test box): the chown tool, as for the rest
                chown(f"{owner}:{owner}", tmp)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def same_file(path: Path, data: str | bytes, mode: int) -> bool:
    """`path` already holds `data` at `mode`."""
    raw = data if isinstance(data, bytes) else data.encode()
    try:
        st = path.lstat()
        return (
            stat.S_ISREG(st.st_mode)
            and stat.S_IMODE(st.st_mode) == mode
            and (path.read_bytes() == raw)
        )
    except OSError:
        return False


def chown(owner: str, path: Path, *, recursive: bool = False) -> None:
    run_cmd(["chown", *(["-R"] if recursive else []), owner, str(path)])


def dir_digest(d: Path, skip: Collection[str] = ()) -> str:
    h = hashlib.sha256()
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.is_file() and p.name not in skip:
                h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def db_url(user: str, password: str, host: str, port: int) -> str:
    q = urllib.parse.quote
    return (
        f"postgresql://{q(user, safe='')}:{q(password, safe='')}@{host}:{port}/{DATABASE}"
        f"?sslmode=verify-full&sslrootcert={RDS_CA_PATH}"
    )


def redis_url(password: str, service: str) -> str:
    return (
        f"rediss://:{urllib.parse.quote(password, safe='')}@redis:6379/0"
        f"?ssl_ca_certs=/run/loom/secrets/{service}/redis-ca.crt"
    )


def json_secret(store: dict[str, str | None], name: str, *keys: str) -> dict[str, str]:
    raw = store.get(name)
    if not raw:
        raise DeployError(f"secret {secret_id(name)} has no value")
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise DeployError(f"secret {secret_id(name)} is not a JSON object")
    missing = [k for k in keys if not isinstance(doc.get(k), str) or not doc[k]]
    if missing:
        raise DeployError(f"secret {secret_id(name)} lacks {', '.join(missing)}")
    return {k: str(v) for k, v in doc.items() if isinstance(v, str)}


def plain_secret(store: dict[str, str | None], name: str) -> str:
    raw = store.get(name)
    if not raw:
        raise DeployError(f"secret {secret_id(name)} has no value")
    with contextlib.suppress(ValueError):
        doc = json.loads(raw)
        if isinstance(doc, dict) and len(doc) == 1:
            raw = str(next(iter(doc.values())))
    return raw.rstrip("\r\n")


# ---------------------------------------------------------------------------- serving modes
#
# M4 (docs/phase1-m4-spec.md §2 P6-P10, §3). `m3`: the release's serving.m3.yaml as it is
# and MOCK_ENV. `m4-8b`, `m4-70b`: the release's serving.<mode>.yaml with the Elastic IP
# in its slot, the pod proxy bundle the manifest names (P8), the manager's RunPod key (P6),
# SSH key (P7) and lease writer's credentials (P9), and LOOM_CLOUD=runpod on the gateway.


def recorded_serving(rec: dict[str, Any] | None) -> str | None:
    """The serving mode `release.json` records: None before the first deploy; m3 for a
    release recorded before M4 (no `serving`)."""
    if not rec:
        return None
    value = rec.get("serving")
    return value if isinstance(value, str) else DEFAULT_SERVING


def choose_serving(
    serving: str | None, rec: dict[str, Any] | None, only: Collection[str] | None
) -> str:
    """The apply's mode: `--serving`, else the recorded one, else m3. A switch is a full
    apply: the gateway and the manager take the serving file and the variables together."""
    current = recorded_serving(rec)
    mode = serving or current or DEFAULT_SERVING
    if mode not in SERVING_MODES:
        raise Refused(
            f"release.json records the serving mode {mode!r}, which this loom-deploy does not "
            f"know: pass --serving ({', '.join(SERVING_MODES)})"
        )
    if only is not None and current is not None and mode != current:
        raise Refused(
            f"--only cannot switch the serving mode ({current} to {mode}): a switch is a full "
            "apply (the gateway and the poolmgr change together)"
        )
    return mode


def serving_site(site: dict[str, Any], mode: str) -> dict[str, str]:
    """The site keys an m4 mode needs (site.tf, M4): `elastic_ip`, a public IPv4 address,
    and `lease_bucket`, an S3 bucket name. m3 needs neither."""
    if mode == "m3":
        return {}
    problems: list[str] = []
    ip = site.get("elastic_ip")
    addr: ipaddress.IPv4Address | None = None
    if isinstance(ip, str):
        with contextlib.suppress(ValueError):
            addr = ipaddress.IPv4Address(ip)
    if addr is None or not addr.is_global:
        problems.append("`elastic_ip` is missing or not a public IPv4 address")
    bucket = site.get("lease_bucket")
    if not isinstance(bucket, str) or not S3_BUCKET.match(bucket) or ".." in bucket:
        problems.append("`lease_bucket` is missing or not an S3 bucket name")
    if problems:
        raise Refused(
            f"the serving mode {mode} needs the M4 site keys (infra/aws/platform site.tf): "
            f"the site parameter {SITE_PARAMETER}: " + "; ".join(problems)
        )
    return {"elastic_ip": str(addr), "lease_bucket": str(bucket)}


def serving_env(mode: str, keys: dict[str, str]) -> dict[str, str]:
    """compose.env's serving variables (`SERVING_ENV`) for `mode`; the names left out are
    not set in any container."""
    if mode == "m3":
        return dict(MOCK_ENV)
    return {
        "LOOM_CLOUD": "runpod",
        "LOOM_POOLMGR_LEASE_BUCKET": keys["lease_bucket"],
        "LOOM_POOLMGR_PROXY_BUNDLE": f"{SERVING_DIR_IN_CONTAINER}/{PROXY_BUNDLE_FILE}",
        "LOOM_POOLMGR_SSH_KEY": f"{POOLMGR_SECRETS_IN_CONTAINER}/{SSH_KEY_FILE}",
        "AWS_SHARED_CREDENTIALS_FILE": f"{POOLMGR_SECRETS_IN_CONTAINER}/{AWS_CREDENTIALS_FILE}",
        "AWS_DEFAULT_REGION": region(),
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def serving_files(
    paths: Paths, manifest: dict[str, Any], mode: str, keys: dict[str, str]
) -> dict[str, bytes]:
    """The serving directory's files for `mode`, from the extracted release: `serving.yaml`
    (serving.m3.yaml as it is; an m4 template with the Elastic IP in its one slot) and, in
    m4, the pod proxy bundle the manifest's `podproxy_bundle` names (P8), checked against
    its sha256 (the images workflow checked that against config/serving-artifacts.lock,
    and the manager checks it again at start). Refused when the release lacks one."""
    sha = str(manifest["sha"])
    release = paths.var_lib / "releases" / sha
    name = f"serving.{mode}.yaml"
    try:
        raw = (release / name).read_bytes()
        text = raw.decode()  # as it is: no newline translation
    except (OSError, ValueError):
        raise Refused(f"release {sha[:12]} has no {name} (serving mode {mode})") from None
    if mode == "m3":
        return {SERVING_FILE: raw}
    if text.count(ELASTIC_IP_SLOT) != 1:
        raise Refused(
            f"{name} of release {sha[:12]} does not name {ELASTIC_IP_SLOT} exactly once "
            "(the gateway_egress_cidrs slot for the Elastic IP)"
        )
    files = {SERVING_FILE: text.replace(ELASTIC_IP_SLOT, keys["elastic_ip"]).encode()}
    entry = manifest.get("podproxy_bundle")
    if not (
        isinstance(entry, dict)
        and isinstance(entry.get("path"), str)
        and isinstance(entry.get("sha256"), str)
    ):
        raise Refused(
            f"release {sha[:12]} carries no pod proxy bundle (no podproxy_bundle in its "
            f"manifest, P8): the serving mode {mode} needs a release built by the M4 images "
            "workflow"
        )
    rel = entry["path"]
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise Refused(f"the manifest's podproxy_bundle path {rel!r} is not a release path")
    try:
        data = (release / rel).read_bytes()
    except OSError:
        raise Refused(f"release {sha[:12]} has no pod proxy bundle at {rel}") from None
    if sha256_hex(data) != entry["sha256"].lower():
        raise Refused(f"the pod proxy bundle {rel} does not match the manifest's sha256")
    files[PROXY_BUNDLE_FILE] = data
    return files


def acceptance_requests(paths: Paths, manifest: dict[str, Any]) -> dict[str, bytes]:
    """M4's prepared request sets (docs/phase1-m4-spec.md §2 P13), from the extracted
    release: the manifest's `acceptance_requests` is `{"path": <directory in the bundle>,
    "files": {<file name>: <sha256>}}` (the images workflow builds them with
    `loom-m4-requests build`, its `manifest.json` among the files), each file checked
    against its sha256. Empty when the release carries none (an M3 release). Refused when
    the entry is malformed, a file is missing or its sha256 differs."""
    entry = manifest.get("acceptance_requests")
    if entry is None:
        return {}
    sha = str(manifest["sha"])
    files = entry.get("files") if isinstance(entry, dict) else None
    rel = entry.get("path") if isinstance(entry, dict) else None
    if not (
        isinstance(rel, str)
        and rel
        and isinstance(files, dict)
        and files
        and all(isinstance(v, str) for v in files.values())
    ):
        raise Refused("the manifest's acceptance_requests is not {path, files: {name: sha256}}")
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise Refused(f"the manifest's acceptance_requests path {rel!r} is not a release path")
    out: dict[str, bytes] = {}
    for name, digest in sorted(files.items()):
        if not REQUEST_FILE.fullmatch(name):
            raise Refused(f"the manifest's acceptance_requests names a bad file {name!r}")
        try:
            data = (paths.var_lib / "releases" / sha / rel / name).read_bytes()
        except OSError:
            raise Refused(f"release {sha[:12]} has no request set file {rel}/{name}") from None
        if sha256_hex(data) != digest.lower():
            raise Refused(f"the request set file {rel}/{name} does not match its sha256")
        out[name] = data
    return out


def write_acceptance_requests(paths: Paths, files: dict[str, bytes]) -> None:
    """`<root>/var/lib/loom/acceptance/requests/` (mounted into `acceptance`, read by
    loom-m4-acceptance) holds exactly `files` (0644): written beside it, then swapped in.
    No files (a release without request sets): the directory is removed."""
    target = paths.acceptance / "requests"
    fresh = paths.acceptance / "requests.new"
    old = paths.acceptance / "requests.old"
    paths.acceptance.mkdir(parents=True, exist_ok=True)
    for d in (fresh, old):
        if d.exists():
            shutil.rmtree(d)
    if files:
        fresh.mkdir(mode=0o755)
        for name, data in files.items():
            write_file(fresh / name, data, 0o644)
        fresh.chmod(0o755)
    if target.exists():
        target.rename(old)
    if files:
        fresh.rename(target)
    if old.exists():
        shutil.rmtree(old)


# Where each M4 secret comes from, for a refusal that names what to do (never a value).
M4_SECRET_HINTS = {
    "poolmgr-runpod-key": "the manager's RunPod API key for the serving account, put by "
    "the operator (P6)",
    "poolmgr-ssh": "the manager's SSH key: run `loom-deploy secrets init` (P7)",
    "poolmgr-lease-writer": "the access key of the IAM user loom-poolmgr-lease-writer, put "
    "by the operator (P9; infra/aws/platform/README.md)",
}


def m4_secrets(store: dict[str, str | None], mode: str) -> tuple[dict[str, str], dict[str, str]]:
    """The manager's M4 values: (poolmgr.env additions, poolmgr secret files). Refused,
    naming the secret and never its value, when one is missing or malformed."""
    for name, hint in M4_SECRET_HINTS.items():
        if not store.get(name):
            raise Refused(f"the serving mode {mode} needs secret {secret_id(name)}: {hint}")
    key = plain_secret(store, "poolmgr-runpod-key")
    if not key or any(c.isspace() for c in key):
        raise Refused(f"secret {secret_id('poolmgr-runpod-key')} is not one RunPod API key")
    try:
        ssh = json_secret(store, "poolmgr-ssh", "private_key", "public_key")
        lease = json_secret(store, "poolmgr-lease-writer", "access_key_id", "secret_access_key")
    except DeployError as e:
        raise Refused(str(e)) from None
    public = ssh["public_key"].strip().split()
    try:
        public_blob = base64.b64decode(public[1], validate=True) if len(public) >= 2 else b""
    except ValueError:
        public_blob = b""
    if public[:1] != ["ssh-ed25519"] or openssh_public_blob(ssh["private_key"]) != public_blob:
        raise Refused(
            f"secret {secret_id('poolmgr-ssh')}: private_key is not an unencrypted OpenSSH "
            "key whose public key is public_key (an ed25519 key, as secrets init makes)"
        )
    key_id, secret = lease["access_key_id"], lease["secret_access_key"]
    if not AWS_KEY_ID.match(key_id) or len(secret) < 16 or any(c.isspace() for c in secret):
        raise Refused(
            f"secret {secret_id('poolmgr-lease-writer')}: access_key_id or secret_access_key "
            "is not an AWS access key"
        )
    files = {
        SSH_KEY_FILE: ssh["private_key"].rstrip("\n") + "\n",
        SSH_KEY_FILE + ".pub": ssh["public_key"].strip() + "\n",
        AWS_CREDENTIALS_FILE: (
            f"[default]\naws_access_key_id = {key_id}\naws_secret_access_key = {secret}\n"
        ),
    }
    return {"RUNPOD_API_KEY": key}, files


# ---------------------------------------------------------------------------- the pod CA bundle
#
# M4-1 (docs/m4-1-ca-rollover-spec.md): the gateway (`pod-ca.crt`), the manager
# (`ca-bundle.crt`) and, through the manager, every pod trust one bundle: `pod-ca`'s
# certificate plus `pod-ca-next`'s (the other CA during a rollover; empty otherwise).

_CERT_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", re.S)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pem_ders(text: str, name: str) -> list[bytes]:
    """The DER of each CERTIFICATE block in `text`, in order. Refused (naming the secret,
    never its value): text outside the blocks (a pasted key, junk) or a block that is not
    base64."""
    ders: list[bytes] = []
    pos = 0
    for m in _CERT_BLOCK.finditer(text):
        if text[pos : m.start()].strip():
            break
        try:
            ders.append(base64.b64decode("".join(m.group(1).split()), validate=True))
        except ValueError:  # binascii.Error
            raise Refused(f"secret {secret_id(name)}: a CERTIFICATE block is not base64") from None
        pos = m.end()
    if text[pos:].strip():
        raise Refused(
            f"secret {secret_id(name)}: text outside CERTIFICATE blocks (certificates only; "
            "never a key)"
        )
    return ders


def _ca_store(ders: Sequence[bytes], name: str) -> ssl.SSLContext:
    """The certificates loaded as trust roots (in memory): each must be a certificate
    (OpenSSL parses the DER) and count as a CA (X509_check_ca). The stricter v3
    BasicConstraints check needs openssl (`check_ca_material`)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ctx.load_verify_locations(cadata=b"".join(ders))
    except (ssl.SSLError, ValueError):
        raise Refused(
            f"secret {secret_id(name)}: a CERTIFICATE block is not a certificate"
        ) from None
    if ctx.cert_store_stats()["x509_ca"] != len(set(ders)):
        raise Refused(f"secret {secret_id(name)}: a certificate is not a CA certificate")
    return ctx


def ca_infos(ders: Sequence[bytes]) -> dict[bytes, dict[str, Any]]:
    """Each certificate's decoded fields (`subject`, `notAfter`, ...), by DER."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if ders:
        ctx.load_verify_locations(cadata=b"".join(ders))
    # The same store, in the same order (zip's strict= is 3.10+; the box may run 3.9).
    decoded = ctx.get_ca_certs()
    return {der: decoded[n] for n, der in enumerate(ctx.get_ca_certs(binary_form=True))}


def ca_name(info: dict[str, Any]) -> str:
    for rdn in info.get("subject", ()):
        for key, value in rdn:
            if key == "commonName":
                return str(value)
    return "(no common name)"


def _warn_expired(ders: Sequence[bytes], name: str) -> None:
    for info in ca_infos(ders).values():
        not_after = info.get("notAfter")
        if not_after and ssl.cert_time_to_seconds(not_after) <= time.time():
            say(
                f"warning: secret {secret_id(name)}: the CA {ca_name(info)!r} expired "
                f"({not_after}); it stays trusted until a later step drops it"
            )


def check_signer_left(signer: bytes, manager_starts: bool) -> None:
    """The manager refuses to start when its signing CA has `server_cert_renew_before_s`
    or less left (`Manager.start`; `SIGNER_MIN_LEFT_S`). An apply that brings the poolmgr
    up refuses such a `pod-ca` (it would leave the box without a manager mid-deploy),
    `--force-ca-switch` included; one that does not (`--only` without the poolmgr) warns."""
    info = ca_infos([signer]).get(signer, {})
    not_after = info.get("notAfter")
    if not not_after:
        return
    left = ssl.cert_time_to_seconds(not_after) - time.time()
    if left > SIGNER_MIN_LEFT_S:
        return
    state = "expired" if left <= 0 else f"has {left / 86400:.1f} days left"
    text = (
        f"secret {secret_id('pod-ca')}: the signing CA {ca_name(info)!r} {state} "
        f"({not_after}); the manager refuses to start with 2 days or less left "
        "(server_cert_renew_before_s): put a new CA (docs/runbook-pod-ca.md)"
    )
    if manager_starts:
        raise Refused(text)
    say(f"warning: {text}")


def ca_bundle(pod_ca_crt: str, pod_ca_next_raw: str | None) -> str:
    """The trust bundle (M4-1): `pod-ca`'s `crt` (exactly one CA certificate) plus the
    `crt` of `pod-ca-next` (`pod_ca_next_raw`: the raw value; None, `{}` or a blank `crt`
    is empty), each certificate once (by DER), sorted by sha256 of the DER, each re-encoded
    as PEM. So the switch (A,B becoming B,A) renders the same bytes. Anything else is
    `Refused`, naming the secret and never its value; an expired CA in `pod-ca-next` is
    a warning."""
    own = pem_ders(pod_ca_crt, "pod-ca")
    if len(own) != 1:
        raise Refused(
            f"secret {secret_id('pod-ca')}: crt must hold exactly one CA certificate, not "
            f"{len(own)}"
        )
    _ca_store(own, "pod-ca")
    extra: list[bytes] = []
    if pod_ca_next_raw is not None:
        nxt = secret_id("pod-ca-next")
        try:
            doc = json.loads(pod_ca_next_raw)
        except ValueError:
            raise Refused(f'secret {nxt} is not JSON (want {{"crt": "<PEM>"}})') from None
        if not isinstance(doc, dict):
            raise Refused(f'secret {nxt} is not a JSON object (want {{"crt": "<PEM>"}})')
        if set(doc) - {"crt"}:
            raise Refused(f"secret {nxt} may hold only `crt` (CA certificates, never a key)")
        crt = doc.get("crt", "")
        if not isinstance(crt, str):
            raise Refused(f"secret {nxt}: crt is not a string")
        if crt.strip():
            extra = pem_ders(crt, "pod-ca-next")
            _ca_store(extra, "pod-ca-next")
    _warn_expired(extra, "pod-ca-next")  # the signer's lifetime: `check_signer_left`
    unique = sorted(set(own + extra), key=sha256_hex)
    return "".join(ssl.DER_cert_to_PEM_cert(d) for d in unique)


def _put(work: Path, name: str, text: str) -> Path:
    path = work / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


def _pubkey(work: Path, *args: str) -> str:
    r = run_cmd(["openssl", *args], check=False, cwd=work)
    return r.stdout.strip() if r.returncode == 0 else ""


def check_ca_material(
    work: Path,
    bundle: Sequence[bytes],
    signer: bytes,
    pod_ca: dict[str, str],
    client: dict[str, str],
) -> None:
    """With openssl in `work` (a tmpfs directory the caller removes): every bundle
    certificate is a v3 CA (BasicConstraints CA:TRUE; X509_check_ca also counts v1 and
    keyUsage-only certificates), `pod-ca`'s key is its certificate's, `poolmgr-client`'s
    key is its certificate's, and that certificate is a client certificate `pod-ca`
    signed. Without these the manager would exit at start, mid-deploy."""
    infos = ca_infos(bundle)
    for n, der in enumerate(bundle):
        f = _put(work, f"bundle-{n}.crt", ssl.DER_cert_to_PEM_cert(der)).name
        r = run_cmd(
            ["openssl", "x509", "-noout", "-ext", "basicConstraints", "-in", f],
            check=False,
            cwd=work,
        )
        if r.returncode != 0 or "CA:TRUE" not in r.stdout:
            which = "pod-ca" if der == signer else "pod-ca-next"
            raise Refused(
                f"secret {secret_id(which)}: {ca_name(infos.get(der, {}))!r} is not a CA "
                "certificate (no BasicConstraints CA:TRUE)"
            )
    for name, doc in (("pod-ca", pod_ca), ("poolmgr-client", client)):
        crt = _put(work, f"{name}.crt", doc["crt"]).name
        key = _put(work, f"{name}.key", doc["key"]).name
        from_key = _pubkey(work, "pkey", "-in", key, "-pubout")
        from_crt = _pubkey(work, "x509", "-in", crt, "-noout", "-pubkey")
        if not from_key or from_key != from_crt:
            raise Refused(f"secret {secret_id(name)}: key is not the private key of crt")
    r = run_cmd(
        [
            "openssl",
            "verify",
            "-purpose",
            "sslclient",
            "-CAfile",
            "pod-ca.crt",
            "poolmgr-client.crt",
        ],
        check=False,
        cwd=work,
    )
    if r.returncode != 0:
        raise Refused(
            f"secret {secret_id('poolmgr-client')}: crt is not a client certificate signed by "
            f"{secret_id('pod-ca')}'s CA (put the client certificate `new-ca` issued with that CA)"
        )


def read_secrets(site: dict[str, Any], mode: str = DEFAULT_SERVING) -> dict[str, str | None]:
    """The secrets the render needs; the manager's M4 ones only in an m4 mode (m3 never
    reads them, so M3's box needs no M4 container)."""
    names: tuple[str, ...] = (
        "stripe",
        "auth",
        "internal-token",
        "app-db-password",
        "redis",
        "pod-ca",
        "poolmgr-client",
        "pod-ca-next",  # M4-1: no value (None) in normal operation
        "ses-smtp",
        "grafana",
    )
    if mode != "m3":
        names += tuple(M4_SECRET_HINTS)
    store: dict[str, str | None] = {n: get_secret(secret_id(n)) for n in names}
    store["master"] = get_secret(site["db_master_secret_arn"])
    return store


def build_render(
    paths: Paths,
    site: dict[str, Any],
    manifest: dict[str, Any],
    store: dict[str, str | None],
    mode: str = DEFAULT_SERVING,
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """(compose.env values, env files by service, secret files by service), all in memory,
    for the serving mode `mode` (its variables in compose.env; in m4, the manager's M4
    secrets)."""
    domain, name = site["domain"], site["brand_name"]
    master = json_secret(store, "master", "username", "password")
    app_pw = plain_secret(store, "app-db-password")
    token_value = plain_secret(store, "internal-token")
    stripe = json_secret(store, "stripe", "secret_key", "webhook_secret")
    auth = json_secret(store, "auth", "auth_secret")
    redis = json_secret(store, "redis", "password", "ca_crt", "server_crt", "server_key")
    pod_ca = json_secret(store, "pod-ca", "crt", "key")
    client = json_secret(store, "poolmgr-client", "crt", "key")
    ses = json_secret(store, "ses-smtp", "username", "password")
    grafana = json_secret(store, "grafana", "admin_password")

    host, port = site["db_host"], site["db_port"]
    app_url = db_url(APP_USER, app_pw, host, port)
    owner_url = db_url(master["username"], master["password"], host, port)
    for url in (app_url, owner_url):
        check_database_url(url)
    rpw = redis["password"]
    q = urllib.parse.quote

    compose_env = {"LOOM_DEPLOY_ROOT": paths.root_text}
    for var, svc in IMAGE_VARS.items():
        compose_env[var] = manifest["images"][svc]
    compose_env.update(serving_env(mode, serving_site(site, mode)))

    caddy_env = {"LOOM_DOMAIN": domain, "LOOM_CADDY_TLS": site["ops_email"]}
    if os.environ.get("LOOM_DEPLOY_ACME_STAGING", "").lower() in ("1", "true", "yes"):
        caddy_env["LOOM_ACME_CA"] = ACME_STAGING
    web_env = {
        "LOOM_BRAND_NAME": name,
        "AUTH_URL": f"https://{domain}",
        "LOOM_PUBLIC_API_URL": f"https://api.{domain}/v1",
        "EMAIL_FROM": f"{name} <no-reply@{domain}>",
        "AUTH_SECRET": auth["auth_secret"],
        "EMAIL_SERVER": (
            f"smtps://{q(ses['username'], safe='')}:{q(ses['password'], safe='')}"
            f"@email-smtp.{region()}.amazonaws.com:465"
        ),
        "DATABASE_URL": app_url,
        "LOOM_DATABASE_URL": app_url,
        "LOOM_REDIS_URL": redis_url(rpw, "web"),
        "LOOM_INTERNAL_TOKEN": token_value,
    }
    if auth.get("google_id") and auth.get("google_secret"):
        web_env["AUTH_GOOGLE_ID"] = auth["google_id"]
        web_env["AUTH_GOOGLE_SECRET"] = auth["google_secret"]
    envs = {
        "caddy": caddy_env,
        "web": web_env,
        "gateway": {
            "LOOM_DATABASE_URL": app_url,
            "LOOM_REDIS_URL": redis_url(rpw, "gateway"),
            "LOOM_CORS_ORIGINS": f"https://{domain}",
        },
        "billing": {
            "LOOM_DATABASE_URL": app_url,
            "LOOM_REDIS_URL": redis_url(rpw, "billing"),
            "LOOM_BILLING_INTERNAL_TOKEN": token_value,
            "STRIPE_SECRET_KEY": stripe["secret_key"],
            "STRIPE_WEBHOOK_SECRET": stripe["webhook_secret"],
            "LOOM_BRAND_NAME": name,
        },
        "poolmgr": {
            "LOOM_DATABASE_URL": app_url,
            "LOOM_REDIS_URL": redis_url(rpw, "poolmgr"),
        },
        "migrate": {"LOOM_DATABASE_URL": owner_url, "LOOM_APP_DATABASE_PASSWORD": app_pw},
        "acceptance": {
            "LOOM_ACCEPT_DATABASE_URL": app_url,
            "LOOM_ACCEPT_REDIS_URL": redis_url(rpw, "acceptance"),
        },
    }
    # M4-1: the gateway and the manager trust the bundle; the manager signs with pod-ca.
    bundle = ca_bundle(pod_ca["crt"], store.get("pod-ca-next"))
    ca = redis["ca_crt"]
    secret_files: dict[str, dict[str, str]] = {svc: {"redis-ca.crt": ca} for svc in REDIS_CLIENTS}
    secret_files["gateway"]["pod-ca.crt"] = bundle
    secret_files["poolmgr"].update(
        {
            "ca.crt": pod_ca["crt"],
            "ca.key": pod_ca["key"],
            "ca-bundle.crt": bundle,
            "client.crt": client["crt"],
            "client.key": client["key"],
            # M1's overhead probe (loom-m3-acceptance m3-d runs it in this container) takes
            # `ca.crt`, `gateway.crt` and `gateway.key` from /certs; the manager's client
            # certificate is signed by the same CA, which is all a pod proxy checks.
            "gateway.crt": client["crt"],
            "gateway.key": client["key"],
        }
    )
    if mode != "m3":
        m4_env, m4_files = m4_secrets(store, mode)
        envs["poolmgr"].update(m4_env)
        secret_files["poolmgr"].update(m4_files)
    secret_files["acceptance"]["webhook_secret"] = stripe["webhook_secret"]
    secret_files["redis"] = {
        "ca.crt": ca,
        "server.crt": redis["server_crt"],
        "server.key": redis["server_key"],
        "requirepass.conf": f"requirepass {rpw}\n",
    }
    secret_files["grafana"] = {"admin_password": grafana["admin_password"]}
    return compose_env, envs, secret_files


def bootstrap_gateway_cert(paths: Paths, ca_crt: str, ca_key: str) -> None:
    """Gives the gateway a client certificate before the manager's first issue: the manager,
    which issues and rotates it (§7), starts only after the gateway is healthy (P4). Written
    only when the file is missing (never replacing the manager's), as the manager writes it
    (`loom-gateway.pem`, key then certificate in one PEM, 0400, owned by the gateway's uid,
    atomic rename), signed by the current pod CA for 7 days, so the manager's start check
    accepts it and rotates it on its 24 h schedule. A failure is a warning, not an error."""
    path = paths.var_lib / "gateway-cert" / GATEWAY_CERT_FILE
    if path.exists():
        return
    try:
        crt, key = issue_cert(ca_crt, ca_key, "loom-gateway", server=False, dns=[], days=7)
    except DeployError as e:
        say(f"warning: no initial gateway client certificate ({e}); the gateway will not start")
        return
    # Its own temp name (never the manager's `.loom-gateway.pem.tmp`), complete and owned
    # before it is placed, and placed with a hard link, which fails if the manager's file
    # appeared meanwhile (an existing file is never replaced).
    uid = UIDS["gateway"]
    tmp = path.with_name(f".loom-gateway-bootstrap-{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    try:
        try:
            os.write(fd, (key + crt).encode())
            try:
                os.fchown(fd, uid, uid)
            except PermissionError:  # not root (a test box): the chown tool, as for the rest
                chown(f"{uid}:{uid}", tmp)
            os.fsync(fd)
        finally:
            os.close(fd)
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


# The gateway's LOOM_GATEWAY_CERT_CHECK_S (compose.prod.yml keeps its default): it re-reads
# its client certificate at least this often. The drop step waits for twice that.
GATEWAY_CERT_CHECK_S = 60
# config/serving.yaml lifecycle.server_cert_renew_before_s (a test keeps them equal): the
# manager refuses to start when its signing CA has this long or less left.
SIGNER_MIN_LEFT_S = 172800
# Files a service hot-reloads: a change to them alone does not recreate it (M4-1: the
# gateway re-reads its trust bundle, so no rollover step restarts it). `write_render`
# places them owned by the service's uid (never unreadable to it) and leaves them as they
# are when unchanged, so their mtime is when they last changed (the switch guard's clock).
HOT_RELOADED = {"gateway": frozenset({"pod-ca.crt"})}


class Rendered:
    """What `apply` renders, built and checked in memory before anything is written."""

    def __init__(
        self,
        compose_env: dict[str, str],
        envs: dict[str, dict[str, str]],
        secret_files: dict[str, dict[str, str]],
        serving: str = DEFAULT_SERVING,
        serving_files: dict[str, bytes] | None = None,
    ) -> None:
        self.compose_env, self.envs, self.secret_files = compose_env, envs, secret_files
        # M4: the mode and the serving directory's files (`serving_files`).
        self.serving = serving
        self.serving_files = serving_files or {}
        poolmgr = secret_files["poolmgr"]
        self.bundle = pem_ders(poolmgr["ca-bundle.crt"], "pod-ca-next")
        (self.signer,) = pem_ders(poolmgr["ca.crt"], "pod-ca")
        self.client = pem_ders(poolmgr["client.crt"], "poolmgr-client")

    def pod_ca_record(self) -> dict[str, Any]:
        """`release.json`'s `pod_ca`: what the poolmgr is brought up with (sha256 of DER)."""
        return {
            "signer": sha256_hex(self.signer),
            "bundle": [sha256_hex(d) for d in self.bundle],
            "client": sha256_hex(self.client[0]) if self.client else None,
        }


def prepare_render(
    paths: Paths, site: dict[str, Any], manifest: dict[str, Any], mode: str = DEFAULT_SERVING
) -> Rendered:
    """Read the secrets with the instance role and build what `write_render` writes, with
    the pod CA checks (M4-1): the bundle (pure, `ca_bundle`), then the CAs and key pairs
    with openssl in a tmpfs directory removed afterwards; and the serving mode's files
    (M4, `serving_files`). Writes nothing under the root."""
    keys = serving_site(site, mode)  # before any secret is read
    files = serving_files(paths, manifest, mode, keys)
    store = read_secrets(site, mode)
    rendered = Rendered(*build_render(paths, site, manifest, store, mode), mode, files)
    pod_ca = json_secret(store, "pod-ca", "crt", "key")
    client = json_secret(store, "poolmgr-client", "crt", "key")
    work = _crypto_dir()
    try:
        check_ca_material(work, rendered.bundle, rendered.signer, pod_ca, client)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return rendered


def _is_pod_ca(value: Any) -> TypeGuard[dict[str, Any]]:
    """A `pod_ca` record: `signer` a string, `bundle` a list of strings."""
    return (
        isinstance(value, dict)
        and isinstance(value.get("signer"), str)
        and isinstance(value.get("bundle"), list)
        and all(isinstance(x, str) for x in value["bundle"])
    )


def pending_pod_cas(marker: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The pod CA material of every manager a failed apply may have brought up since the
    record (the marker's `pod_ca_pending`; M4-1). A marker that cannot be read, or one
    from before M4-1, gives none: the record alone guards then."""
    if marker is None:
        return []
    if not marker:
        say(
            "warning: the apply-in-progress marker cannot be read: the pod CA guards check "
            "against release.json's pod_ca alone"
        )
        return []
    value = marker.get("pod_ca_pending")
    if value is None:  # a marker from before M4-1
        return []
    entries = [x for x in value if _is_pod_ca(x)] if isinstance(value, list) else []
    if not isinstance(value, list) or len(entries) != len(value):
        say(
            "warning: the apply-in-progress marker's pod_ca_pending cannot be read in full: "
            "the pod CA guards check against release.json's pod_ca and the readable entries"
        )
    return entries


def recorded_pod_ca(paths: Paths, rec: dict[str, Any] | None) -> dict[str, Any] | None:
    """The pod CA the poolmgr was last brought up with: `release.json`'s `pod_ca`. A box
    upgraded from M3 has none: the rendered poolmgr `ca.crt` stands for the signer and the
    bundle (and `client.crt` for the client). None on a first deploy."""
    value = (rec or {}).get("pod_ca")
    if _is_pod_ca(value):
        return value
    rendered = rendered_pod_ca(paths)
    if rendered is None:
        return None
    return {**rendered, "bundle": [rendered["signer"]]}


def rendered_pod_ca(paths: Paths) -> dict[str, Any] | None:
    """The pod CA material rendered for the poolmgr (as `release.json`'s `pod_ca`): what
    a manager Docker restarts (`restart: unless-stopped`) loads, even when the apply that
    rendered it failed before the manager's update. `ca-bundle.crt` missing or unreadable
    (rendered by M3): the signer alone. None when there is no readable `ca.crt` (nothing
    rendered since boot: /run/loom is a tmpfs)."""
    d = paths.run_loom / "secrets" / "poolmgr"
    try:
        signer = pem_ders((d / "ca.crt").read_text(), "pod-ca")
    except (OSError, ValueError, Refused):
        return None
    if len(signer) != 1:
        return None
    bundle = [sha256_hex(signer[0])]
    with contextlib.suppress(OSError, ValueError, Refused):
        bundle = [sha256_hex(x) for x in pem_ders((d / "ca-bundle.crt").read_text(), "pod-ca-next")]
    client: str | None = None
    with contextlib.suppress(OSError, ValueError, Refused):
        ders = pem_ders((d / "client.crt").read_text(), "poolmgr-client")
        client = sha256_hex(ders[0]) if ders else None
    return {"signer": sha256_hex(signer[0]), "bundle": bundle, "client": client}


def _file_ders(path: Path) -> list[bytes]:
    """The certificates in a rendered or written PEM file; none when unreadable."""
    try:
        text = path.read_text()
    except (OSError, ValueError):
        return []
    out: list[bytes] = []
    for m in _CERT_BLOCK.finditer(text):
        with contextlib.suppress(ValueError):
            out.append(base64.b64decode("".join(m.group(1).split()), validate=True))
    return out


def _gateway_cert_ok(paths: Paths, bundle: Sequence[bytes]) -> str | None:
    """None when the gateway's client certificate (`loom-gateway.pem`, the manager's) is
    issued by a CA in `bundle` and older than 2 x LOOM_GATEWAY_CERT_CHECK_S (the gateway
    has loaded it); else why not."""
    path = paths.var_lib / "gateway-cert" / GATEWAY_CERT_FILE
    certs = _file_ders(path)
    if not certs:
        return f"{path} holds no certificate"
    work = _crypto_dir()
    try:
        _put(work, "bundle.crt", "".join(ssl.DER_cert_to_PEM_cert(d) for d in bundle))
        _put(work, "gateway.crt", ssl.DER_cert_to_PEM_cert(certs[0]))
        r = run_cmd(
            ["openssl", "verify", "-purpose", "sslclient", "-CAfile", "bundle.crt", "gateway.crt"],
            check=False,
            cwd=work,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if r.returncode != 0:
        return f"{path} is not issued by a CA in the new bundle (the manager has not reissued it)"
    try:
        age = time.time() - path.stat().st_mtime
    except OSError as e:
        return f"{path}: {e}"
    wait = 2 * GATEWAY_CERT_CHECK_S
    if age < wait:
        return (
            f"{path} was written {age:.0f} s ago; the gateway may not have loaded it yet "
            f"(wait {wait} s)"
        )
    return None


def _gateway_bundle_ok(paths: Paths, signer: str) -> str | None:
    """None when the gateway's rendered `pod-ca.crt` holds the CA `signer` (sha256 of its
    DER) and is older than 2 x LOOM_GATEWAY_CERT_CHECK_S (the gateway has loaded it; the
    file is rewritten only when it changes, `HOT_RELOADED`), or is missing (nothing
    rendered since boot: /run/loom is a tmpfs, and the gateway loads this render's bundle
    when it starts); else why not."""
    path = paths.run_loom / "secrets" / "gateway" / "pod-ca.crt"
    try:
        st = path.stat()
    except FileNotFoundError:
        say(f"note: no {path} (nothing rendered since boot): the recorded bundle alone guards")
        return None
    except OSError as e:
        return f"{path}: {e}"
    if signer not in {sha256_hex(d) for d in _file_ders(path)}:
        return f"{path} does not hold it: put its certificate in pod-ca-next and apply first"
    age = time.time() - st.st_mtime
    wait = 2 * GATEWAY_CERT_CHECK_S
    if age < wait:
        return (
            f"{path} was written {age:.0f} s ago; the gateway may not have loaded it yet "
            f"(wait {wait} s)"
        )
    return None


def check_pod_ca_guards(
    paths: Paths,
    recorded_ca: dict[str, Any] | None,
    pending: Sequence[dict[str, Any]],
    new: dict[str, Any],
    bundle: Sequence[bytes],
    only: Collection[str] | None,
    force: bool,
) -> None:
    """M4-1's order of a CA rollover (docs/runbook-pod-ca.md): refuse a step that would
    make the gateway, the manager or a pod meet a certificate it does not trust. The
    running manager has the recorded CA material (`recorded_pod_ca`; None and no `pending`:
    a first deploy) or that of a manager an unfinished apply brought up since
    (`pending`, `pending_pod_cas`): the step must be legal from each. `--force-ca-switch`
    lifts the switch and drop guards, never the `--only` one."""
    olds: list[tuple[dict[str, Any], bool]] = []
    for old, unfinished in [(recorded_ca, False), *((x, True) for x in pending)]:
        if old is not None and old not in [o for o, _ in olds]:
            olds.append((old, unfinished))
    changed = any(_ca_changed(old, new) for old, _ in olds)
    if changed and only is not None and "poolmgr" not in only:
        raise Refused(
            "the poolmgr's CA material (pod-ca, pod-ca-next, poolmgr-client) changed: include "
            "poolmgr in --only (a later restart of the manager would pick it up unannounced)"
        )
    if force:
        if changed:
            say("warning: --force-ca-switch: the CA rollover guards are lifted")
        return
    for old, unfinished in olds:
        try:
            _check_step(paths, old, new, bundle)
        except Refused as e:
            if not unfinished:
                raise
            raise Refused(
                f"{e}; the manager may run the CA material of an apply that did not finish "
                "(apply-in-progress.json's pod_ca_pending, or the files it rendered in "
                "/run/loom/secrets/poolmgr), not release.json's: finish or roll back that "
                "step first"
            ) from None


def _ca_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    return bool(
        new["signer"] != old["signer"]
        or set(new["bundle"]) != set(old["bundle"])
        or (old.get("client") is not None and new["client"] != old.get("client"))
    )


def _check_step(
    paths: Paths, old: dict[str, Any], new: dict[str, Any], bundle: Sequence[bytes]
) -> None:
    """The switch and drop guards for the step from `old` to `new`."""
    if new["signer"] != old["signer"]:
        if new["signer"] not in old["bundle"]:
            raise Refused(
                "pod-ca is a new CA that the manager and the pods do not trust yet: put its "
                "certificate in pod-ca-next and apply first (docs/runbook-pod-ca.md, step 1); "
                "for a compromised key see --force-ca-switch"
            )
        problem = _gateway_bundle_ok(paths, new["signer"])
        if problem:
            raise Refused(
                f"pod-ca is a new CA that the gateway may not trust yet: {problem} "
                "(docs/runbook-pod-ca.md, step 1); for a compromised key see --force-ca-switch"
            )
    if old["signer"] not in new["bundle"]:
        raise Refused(
            "the new bundle drops the CA the manager signs pods with now: during a switch, "
            "pod-ca-next must hold the previous pod-ca's certificate (docs/runbook-pod-ca.md, "
            "step 2)"
        )
    if set(old["bundle"]) - set(new["bundle"]):
        problem = _gateway_cert_ok(paths, bundle)
        if problem:
            raise Refused(
                f"the new bundle drops a CA, but the gateway's client certificate is not ready: "
                f"{problem} (docs/runbook-pod-ca.md, step 3)"
            )


def print_bundle(rendered: Rendered) -> None:
    """The rendered bundle, one line per CA (the signer marked), and a warning while it
    holds more than the signer."""
    infos = ca_infos(rendered.bundle)
    say(
        f"pod CA trust bundle ({len(rendered.bundle)} CA(s); the gateway's pod-ca.crt, the "
        "poolmgr's ca-bundle.crt):"
    )
    for der in rendered.bundle:
        info = infos.get(der, {})
        mark = "  signer" if der == rendered.signer else ""
        say(
            f"  {ca_name(info)}  sha256 {sha256_hex(der)[:16]}  expires "
            f"{info.get('notAfter', '?')}{mark}"
        )
    if len(rendered.bundle) > 1:
        say(
            "warning: CA rollover in progress: the bundle holds more than the signing CA; "
            "finish it with the next step of docs/runbook-pod-ca.md"
        )


def _serving_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.split("=", 1)[0] in SERVING_ENV]


def serving_changed(paths: Paths, rendered: Rendered) -> bool:
    """The serving directory or compose.env's serving variables would change: the gateway
    and the manager must be recreated (compose keeps a running container whose mounted
    file changed)."""
    d = paths.run_loom / "serving"
    on_disk: dict[str, bytes] = {}
    with contextlib.suppress(OSError):
        for p in d.iterdir():
            on_disk[p.name] = p.read_bytes() if p.is_file() else b"\0(not a file)"
    if on_disk != rendered.serving_files:
        return True
    try:
        old = paths.compose_env.read_text()
    except (OSError, ValueError):
        return True
    return _serving_lines(old) != _serving_lines(env_text(rendered.compose_env))


def write_serving(paths: Paths, rendered: Rendered) -> None:
    """<root>/run/loom/serving (M4, P10): the mode's files, world-readable (the gateway
    runs as 10001; nothing in it is secret), each rewritten only when it changed; anything
    else there removed (the bundle when switching to m3, a directory Docker made for a
    missing mount source after a reboot)."""
    d = paths.run_loom / "serving"
    if d.is_symlink() or (d.exists() and not d.is_dir()):
        d.unlink()
    d.mkdir(exist_ok=True)
    d.chmod(0o755)
    for stale in list(d.iterdir()):
        if stale.name in rendered.serving_files and stale.is_file() and not stale.is_symlink():
            continue
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
        else:
            stale.unlink()
    for name, data in rendered.serving_files.items():
        if not same_file(d / name, data, 0o444):
            write_file(d / name, data, 0o444)


def write_render(paths: Paths, rendered: Rendered) -> set[str]:
    """§6.3, §6.12: write everything the compose file reads under <root>/run/loom (env
    files 0400, secret directories 0500 with 0400 files owned by the service's uid, the
    serving directory), and create the volume directories. Returns the services whose
    secret files changed (they are recreated even with an unchanged image), leaving out
    files a service hot-reloads (`HOT_RELOADED`: owned by the service before they are
    placed, left as they are when unchanged), and gateway and poolmgr when the serving
    files or variables changed (M4)."""
    compose_env, envs, secret_files = rendered.compose_env, rendered.envs, rendered.secret_files
    run = paths.run_loom
    run.mkdir(parents=True, exist_ok=True)
    changed: set[str] = set()
    if serving_changed(paths, rendered):
        changed |= {"gateway", "poolmgr"}  # they read the serving file only at start
    write_serving(paths, rendered)
    (run / "env").mkdir(exist_ok=True)
    (run / "env").chmod(0o700)
    write_file(paths.compose_env, env_text(compose_env), 0o400)
    for svc, values in envs.items():
        write_file(run / "env" / f"{svc}.env", env_text(values), 0o400)
    (run / "secrets").mkdir(exist_ok=True)
    for svc, files in secret_files.items():
        d = run / "secrets" / svc
        skip = HOT_RELOADED.get(svc, frozenset())
        before = dir_digest(d, skip)
        d.mkdir(exist_ok=True)
        d.chmod(0o700)
        for stale in list(d.iterdir()):
            if stale.name in files:
                continue
            if stale.is_dir():
                shutil.rmtree(stale)
            else:
                stale.unlink()
        for fname, text in files.items():
            if fname not in skip:
                write_file(d / fname, text, 0o400)
            elif not same_file(d / fname, text, 0o400):
                write_file(d / fname, text, 0o400, owner=UIDS[svc])
        owner = f"{UIDS[svc]}:{UIDS[svc]}"
        chown(owner, d, recursive=True)
        d.chmod(0o500)
        if before != dir_digest(d, skip):
            changed.add(svc)
    for sub, uid in VOLUMES.items():
        v = paths.var_lib / sub
        v.mkdir(parents=True, exist_ok=True)
        chown(f"{uid}:{uid}", v)
    paths.acceptance.mkdir(parents=True, exist_ok=True)
    paths.deploy_log.touch(exist_ok=True)
    bootstrap_gateway_cert(
        paths, secret_files["poolmgr"]["ca.crt"], secret_files["poolmgr"]["ca.key"]
    )
    return changed


# ---------------------------------------------------------------------------- docker compose


class Compose:
    """`docker compose` for the release: always `-p <project>`, the release's file (and
    LOOM_DEPLOY_COMPOSE_OVERRIDE, tests only), compose.env, run from the release directory,
    without the serving variables (`SERVING_ENV`) in its environment: compose.env alone
    sets them."""

    def __init__(self, paths: Paths, sha: str) -> None:
        self.dir = paths.var_lib / "releases" / sha
        files = [self.dir / "compose.prod.yml"]
        override = os.environ.get("LOOM_DEPLOY_COMPOSE_OVERRIDE")
        if override:
            files.append(Path(override))
        self.base = ["docker", "compose", "-p", project()]
        for f in files:
            self.base += ["-f", str(f)]
        self.base += ["--env-file", str(paths.compose_env)]
        self.env = {k: v for k, v in os.environ.items() if k not in SERVING_ENV}

    def run(
        self, *args: str, check: bool = True, inherit: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return run_cmd(
            [*self.base, *args], check=check, inherit=inherit, cwd=self.dir, env=self.env
        )

    def container(self, service: str) -> str | None:
        r = self.run("ps", "-q", service, check=False)
        ids = r.stdout.split() if r.returncode == 0 else []
        return ids[0] if ids else None

    def status(self, service: str) -> str:
        cid = self.container(service)
        if not cid:
            return ""
        r = run_cmd(["docker", "inspect", "-f", HEALTH_FORMAT, cid], check=False)
        return r.stdout.strip() if r.returncode == 0 else ""

    def started_at(self, service: str) -> str | None:
        cid = self.container(service)
        if not cid:
            return None
        r = run_cmd(["docker", "inspect", "-f", STARTED_FORMAT, cid], check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    def wait_healthy(self, service: str, timeout: float) -> None:
        """Healthy (or running, for a service without a healthcheck) within `timeout`."""
        deadline = time.monotonic() + timeout
        last = ""
        while True:
            last = self.status(service)
            if last in ("healthy", "running"):
                return
            if last in ("exited", "dead"):
                raise DeployError(f"{service} is {last}")
            if time.monotonic() >= deadline:
                raise DeployError(
                    f"{service} not healthy after {timeout:.0f} s (last: {last or 'no container'})"
                )
            time.sleep(1)


def ecr_login(manifest: dict[str, Any]) -> None:
    """`docker login` once per ECR registry the images name; the password on stdin."""
    registries = sorted(
        {m.group(1) for v in manifest["images"].values() if (m := ECR_REGISTRY.match(str(v)))}
    )
    for registry in registries:
        password = aws("ecr", "get-login-password").stdout.strip()
        run_cmd(
            ["docker", "login", "--username", "AWS", "--password-stdin", registry],
            input_text=password,
        )


# ---------------------------------------------------------------------------- apply


def parse_only(values: Sequence[str] | None) -> list[str] | None:
    if not values:
        return None
    names = [s.strip() for v in values for s in v.split(",") if s.strip()]
    if not names:  # `--only ""` is not "all" and not "nothing": like m3-acceptance, refuse it
        raise Refused("--only names no service")
    return names


# Run inside the running poolmgr container (its LOOM_DATABASE_URL, the app role, which
# reads serving_pods): the live rows, on one marked line. No secret is in it.
LIVE_PODS_MARK = "loom-live-pods "
LIVE_PODS_PY = (
    "import json, os, psycopg\n"
    "from loom_platform.db import libpq_url\n"
    "with psycopg.connect(libpq_url(os.environ['LOOM_DATABASE_URL'])) as c:\n"
    '    rows = c.execute("SELECT model_id, coalesce(pod_id, pod_name), state FROM '
    "serving_pods WHERE state <> 'terminated' ORDER BY created_at\").fetchall()\n"
    f"print({LIVE_PODS_MARK!r} + json.dumps([[str(x) for x in r] for r in rows]))\n"
)


def live_pods(paths: Paths, rec: dict[str, Any]) -> list[list[str]]:
    """`serving_pods` rows not terminated (model, pod, state), read through the running
    poolmgr (the current release's compose). Refused when that cannot be done."""
    sha = recorded(rec)
    how = (
        "check `loom-poolmgr status` in the poolmgr container by hand and pass "
        "--force-serving-switch, or bring the poolmgr up in its current mode first "
        f"(`loom-deploy apply --release {sha or '<the current release>'}`)"
    )
    if sha is None:
        raise Refused(f"cannot check serving_pods for live pods: no release recorded; {how}")
    r = Compose(paths, sha).run("exec", "-T", "poolmgr", "python", "-c", LIVE_PODS_PY, check=False)
    for line in reversed((r.stdout or "").splitlines()):
        if line.startswith(LIVE_PODS_MARK):
            try:
                rows = json.loads(line[len(LIVE_PODS_MARK) :])
            except ValueError:
                break
            if isinstance(rows, list) and all(
                isinstance(x, list) and all(isinstance(v, str) for v in x) for x in rows
            ):
                return rows
            break
    tail = (r.stderr or "").strip()[-300:]
    raise Refused(
        "cannot check serving_pods for live pods through the running poolmgr (docker "
        f"compose exec exited {r.returncode}{': ' + tail if tail else ''}); {how}"
    )


def check_serving_switch(
    paths: Paths,
    rec: dict[str, Any],
    marker: dict[str, Any] | None,
    mode: str,
    force: bool,
) -> None:
    """Spec §3: a mode switch only after `serving_pods` shows no live pod (a pod of one
    mode must never meet a manager of another). The box may run release.json's mode or an
    unfinished apply's (the marker's `serving`). A marker that cannot be read, or one from
    before M4, names none: the record alone guards then, as for the pod CA guards.
    `force` (--force-serving-switch) lets the switch go on only when serving_pods cannot be
    read; live rows refuse it all the same."""
    olds = {recorded_serving(rec)}
    if marker:
        value = marker.get("serving")
        if isinstance(value, str):
            olds.add(value)
    elif marker is not None:
        say(
            "warning: the apply-in-progress marker cannot be read: the serving mode switch "
            "check goes by release.json's mode alone"
        )
    olds.discard(None)
    if olds <= {mode}:
        return
    try:
        live = live_pods(paths, rec)
    except Refused as e:
        if not force:
            raise
        # The operator checked `loom-poolmgr status` by hand: the override covers only a
        # read that cannot be made, never rows the read shows.
        say(
            f"warning: --force-serving-switch: switching to the serving mode {mode} without "
            f"checking serving_pods for live pods ({e})"
        )
        return
    if live:
        listed = ", ".join(" ".join(row) for row in live)
        raise Refused(
            f"switching the serving mode to {mode} while serving_pods shows {len(live)} live "
            f"pod(s): {listed}; stop each model first (`loom-poolmgr stop <model>` in the "
            "poolmgr container) and wait until `loom-poolmgr status` shows none"
        )


def write_release(
    paths: Paths,
    manifest: dict[str, Any],
    previous: dict[str, Any] | None,
    names: Iterable[str],
    full: bool,
    pod_ca: dict[str, Any] | None = None,
    serving: str | None = None,
) -> None:
    """`release.json`: the current release (a full apply's; an `--only` apply keeps it), the
    one before it (for rollback), the release each service runs, the release's manifest,
    (M4-1) `pod_ca`, the pod CA the poolmgr was brought up with: `pod_ca` when given (the
    apply brought the poolmgr up), else the one recorded before, and (M4) `serving`, the
    serving mode: `serving` when given, else the one recorded before."""
    sha = manifest["sha"]
    old = previous or {}
    services = dict(old.get("services") or {})
    services.update(dict.fromkeys(ORDER if full else names, sha))
    if full or not old:
        release, release_manifest = sha, manifest
        before = old.get("release") if old.get("release") != sha else old.get("previous")
    else:
        release, release_manifest, before = old["release"], old["manifest"], old.get("previous")
    rec = {
        "release": release,
        "previous": before,
        "services": services,
        "applied_at": now(),
        "manifest": release_manifest,
    }
    kept = pod_ca if pod_ca is not None else old.get("pod_ca")
    if kept is not None:
        rec["pod_ca"] = kept
    mode = serving if serving is not None else old.get("serving")
    if mode is not None:
        rec["serving"] = mode
    write_file(paths.release_json, json.dumps(rec, indent=2) + "\n", 0o644)


def apply_release(
    sha: str,
    only: list[str] | None,
    *,
    force_ca_switch: bool = False,
    serving: str | None = None,
    force_serving_switch: bool = False,
) -> int:
    """`loom-deploy apply` (§6.6, §6.12). Returns the exit code. `force_ca_switch` lifts the
    pod CA rollover guards (M4-1; a compromised key). `serving` is the serving mode (M4;
    None: the recorded one, else m3); `force_serving_switch` lets a switch go on when
    serving_pods cannot be read (the operator checked `loom-poolmgr status` by hand). A
    switch reads serving_pods twice: before anything is written, and again after the pull
    and the migration, just before the first service is updated."""
    paths = Paths()
    log = DeployLog(paths, sha)
    try:
        check_tmpfs(paths)
        site = validate_site(read_site())
        pending = read_marker(paths)
        if only is not None:
            if pending is not None:
                raise Refused(
                    marker_reason(paths, pending, load_release(paths), "every apply --only")
                )
            # P4 needs only the release's sha, not its manifest: refuse before any fetch,
            # extract or write (§6.12: a refused apply logs one record and changes nothing).
            plan_steps(current_view(load_release(paths)), {"sha": sha}, only)
        # M4 (P10): the mode, its site keys, and a switch only with no live pod.
        before = load_release(paths)
        mode = choose_serving(serving, before, only)
        serving_site(site, mode)
        if before is not None:
            check_serving_switch(paths, before, pending, mode, force_serving_switch)
    except Refused as e:
        log.record("apply", "refused", detail=str(e))
        say(f"refused: {e}")
        return 2
    except (DeployError, OSError) as e:
        log.record("apply", "failed", detail=str(e))
        say(f"failed: {e}")
        return 1
    log.record("apply", "start", only=only)
    say(f"serving mode {mode}")
    step = "manifest"
    try:
        log.record("manifest", "start")
        with tempfile.TemporaryDirectory(prefix="loom-deploy-") as tmp:
            manifest = fetch_release(site, sha, Path(tmp), paths)
        log.record("manifest", "ok")

        previous = load_release(paths)
        try:
            steps = plan_steps(current_view(previous), manifest, only)
        except Refused as e:
            log.record("apply", "refused", detail=str(e))
            say(f"refused: {e}")
            return 2

        step = "render"
        log.record("render", "start")
        rendered = prepare_render(paths, site, manifest, mode)
        if (
            only is not None
            and not {"gateway", "poolmgr"} <= set(only)
            and paths.compose_env.exists()
            and serving_changed(paths, rendered)
        ):
            raise Refused(
                "the serving file or the serving variables changed (a new release's "
                "template, or the site keys): include gateway and poolmgr in --only, or run "
                "a full apply"
            )
        pod_ca_pending = pending_pod_cas(pending)
        recorded_ca = recorded_pod_ca(paths, previous)  # before the render replaces the files
        # An apply that rendered and failed before the marker (pull, migrate) leaves its
        # files, and Docker restarts a crashed manager on them: unfinished too (M4-1).
        on_disk = rendered_pod_ca(paths)
        if on_disk is not None and on_disk != recorded_ca and on_disk not in pod_ca_pending:
            pod_ca_pending.append(on_disk)
        new_ca = rendered.pod_ca_record()
        check_pod_ca_guards(
            paths,
            recorded_ca,
            pod_ca_pending,
            new_ca,
            rendered.bundle,
            only,
            force_ca_switch,
        )
        check_signer_left(rendered.signer, ("up", "poolmgr") in steps)
        # M4 P13: the release's request sets, placed by a full apply (an `--only` apply
        # keeps the current release's).
        requests = acceptance_requests(paths, manifest) if only is None else None
        print_bundle(rendered)
        changed = write_render(paths, rendered)
        if requests is not None:
            write_acceptance_requests(paths, requests)
        log.record("render", "ok")

        compose = Compose(paths, sha)
        step = "pull"
        log.record("pull", "start")
        ecr_login(manifest)
        compose.run("--profile", "migrate", "--profile", "acceptance", "pull")
        log.record("pull", "ok")

        step = "migrate"
        log.record("migrate", "start")
        r = compose.run("run", "--rm", "-T", "migrate", check=False, inherit=True)
        if r.returncode != 0:
            raise DeployError(f"loom-migrate exited {r.returncode}")
        log.record("migrate", "ok")

        if before is not None:
            # The old mode's gateway and manager served through the fetch, the pull and the
            # migration: a wake then may have started a pod. Read again, as late as can be;
            # what is left is the gateway's recreate and health wait (runbook §13).
            try:
                check_serving_switch(paths, before, pending, mode, force_serving_switch)
            except Refused as e:
                old = recorded_serving(before)
                raise DeployError(
                    f"{e} (read again after the pull and the migration). This apply has "
                    f"rendered the {mode} files under /run/loom while the gateway and the "
                    f"poolmgr still run {old}: stop the pods and run this apply again, or "
                    f"put {old}'s files back with `loom-deploy apply --release "
                    f"{recorded(before) or '<the current release>'} --serving {old}`"
                ) from None

        names = [s[1] for s in steps if s[0] == "up"]
        forced = set(changed)
        # The manager may run other CA material than this render: compose keeps a running
        # container whose bind-mounted files changed, and an earlier apply may have
        # rendered these files and failed before the manager's update. Recreate it, so
        # the record only ever names material a manager was started with (M4-1).
        if "poolmgr" in names and any(
            _ca_changed(old, new_ca) for old in [recorded_ca, *pod_ca_pending] if old is not None
        ):
            forced.add("poolmgr")
        # A same-release apply after a reboot (the secret files were gone) must bring every
        # service back: a redis that is not healthy, or whose secret files changed, is
        # recreated too.
        if (
            only is None
            and "redis" not in names
            and (compose.status("redis") not in ("healthy", "running") or "redis" in changed)
        ):
            names.insert(0, "redis")
            forced.add("redis")
        elif only is None and "redis" not in names and pending is not None:
            names.insert(0, "redis")  # an unfinished apply may have changed Redis's image
        timeout = health_timeout()
        step = "update"
        if "poolmgr" in names and new_ca not in pod_ca_pending:
            # Before `up` can recreate the manager: if the apply fails after that, the next
            # one checks its step against this manager too (M4-1).
            pod_ca_pending.append(new_ca)
        write_marker(paths, sha, only, pod_ca_pending, mode)
        for svc in names:
            log.record("update", "start", service=svc)
            try:
                cmd = [
                    "up",
                    "-d",
                    "--no-deps",
                    *(["--force-recreate"] if svc in forced else []),
                    svc,
                ]
                compose.run(*cmd)
                compose.wait_healthy(svc, timeout)
            except DeployError as e:
                log.record("update", "failed", service=svc, detail=str(e))
                raise
            log.record("update", "ok", service=svc)
            if svc == "poolmgr":
                # The rollover's gates: every pod re-keyed after this (runbook-pod-ca.md).
                say(f"poolmgr started at {compose.started_at('poolmgr') or 'unknown'} (StartedAt)")

        step = "record"
        log.record("record", "start")
        pod_ca = new_ca if "poolmgr" in names else None
        write_release(
            paths, manifest, previous, names, full=only is None, pod_ca=pod_ca, serving=mode
        )
        paths.apply_marker.unlink(missing_ok=True)
        log.record("record", "ok")
    except (DeployError, OSError) as e:  # OSError: render's mkdir/chmod/write, the record
        if step in ("manifest", "render", "pull", "migrate", "record"):
            log.record(step, "failed", detail=str(e))
        log.record("apply", "failed", detail=str(e))
        say(f"failed: {e}")
        return 1
    except Refused as e:  # a check inside a step (D10, the pod CA): nothing was written yet
        log.record("apply", "refused", detail=str(e))
        say(f"refused: {e}")
        return 2
    log.record("apply", "ok")
    return 0


def cmd_rollback() -> int:
    paths = Paths()
    rec = load_release(paths)
    previous = rec.get("previous") if rec else None
    if not isinstance(previous, str) or not SHA.fullmatch(previous):
        say("refused: no previous release recorded (release.json)")
        return 2
    return apply_release(previous, None)  # in the recorded serving mode


def cmd_status() -> int:
    paths = Paths()
    rec = load_release(paths)
    marker = read_marker(paths)
    if marker is not None:
        refused = "apply --only and acceptance are refused until a full apply succeeds"
        if not marker:
            print(f"{paths.apply_marker} cannot be read; {refused}")
        else:
            only = marker.get("only")
            print(
                f"{paths.apply_marker}: apply in progress or failed: release {marker['release']} "
                f"(recorded: {recorded(rec) or 'none'}), started {marker['started_at']}, "
                f"only {','.join(only) if only else 'all'}; {refused}"
            )
    if not rec:
        print("no release recorded")
        return 0
    print(f"release {rec.get('release')} (previous {rec.get('previous')})")
    print(f"serving mode {recorded_serving(rec)}")
    for svc, sha in sorted((rec.get("services") or {}).items()):
        print(f"  {svc}: {sha}")
    pod_ca = rec.get("pod_ca")
    if isinstance(pod_ca, dict):
        bundle = pod_ca.get("bundle") or []
        print(
            f"pod CA (the poolmgr's last apply): signer {str(pod_ca.get('signer'))[:16]}, "
            f"bundle {', '.join(str(b)[:16] for b in bundle)}, client "
            f"{str(pod_ca.get('client'))[:16]}"
            + ("; CA rollover in progress" if len(bundle) > 1 else "")
        )
    compose = Compose(paths, str(rec.get("release")))
    r = compose.run("ps", check=False)
    print(r.stdout)
    return 0


# ---------------------------------------------------------------------------- acceptance


def selected(extra: Sequence[str], item: str) -> bool:
    """Whether `loom-m3-acceptance` runs `item` (§6.12 "Item selection"): the LAST `--only`
    (`--only X` or `--only=X`, comma-separated, spaces ignored) names the list, else every
    box item; `--external` runs only m3-h, so never m3-p."""
    if "--external" in extra:
        return item == "m3-h"
    value: str | None = None
    skip = False
    for i, word in enumerate(extra):
        if skip:
            skip = False
            continue
        if word == "--only" and i + 1 < len(extra):
            value = extra[i + 1]
            skip = True
        elif word.startswith("--only="):
            value = word.split("=", 1)[1]
    if value is None:
        return item != "m3-h"
    return item in [s.strip() for s in value.split(",")]


def help_word(extra: Sequence[str]) -> str | None:
    """The first word after `--` that `loom-m3-acceptance`'s argparse reads as help: `--help`,
    or `-h...` (a group of short options starting with `h`)."""
    for word in extra:
        if word == "--help" or word.startswith("-h"):
            return word
    return None


def check_p4_refusal(
    paths: Paths, compose: Compose, current: str, p4_release: str
) -> dict[str, Any]:
    """m3-p's host half: `apply --only poolmgr --release <p4-release>` exits 2 naming the
    gateway, and the poolmgr container is not recreated."""
    if p4_release == current:
        return {
            "ok": False,
            "detail": "--p4-release is the current release: apply --only poolmgr is not refused",
        }
    # The apply's own pre-fetch plan (apply_release): if it would not refuse, running the
    # apply would really fetch, migrate and recreate the poolmgr. Do not run it.
    try:
        plan_steps(current_view(load_release(paths)), {"sha": p4_release}, ["poolmgr"])
    except Refused:
        pass
    else:
        return {
            "ok": False,
            "detail": (
                f"the gateway already runs {p4_release[:12]}: apply --only poolmgr would not "
                "be refused; not run"
            ),
        }
    before = compose.started_at("poolmgr")
    code = apply_release(p4_release, ["poolmgr"])
    after = compose.started_at("poolmgr")
    last = ""
    with contextlib.suppress(OSError):
        lines = paths.deploy_log.read_text().splitlines()
        last = lines[-1] if lines else ""
    if code != 2:
        return {"ok": False, "detail": f"apply --only poolmgr exited {code}, not 2"}
    if "gateway" not in last.lower():
        return {"ok": False, "detail": "the refusal does not name the gateway"}
    if before != after:
        return {"ok": False, "detail": "the poolmgr container was recreated"}
    return {"ok": True, "detail": "refused, naming the gateway; poolmgr not recreated"}


def cmd_acceptance(p4_release: str, extra: list[str]) -> int:
    paths = Paths()
    word = help_word(extra)
    if word is not None:
        say(
            f"refused: {word!r} after -- would make loom-m3-acceptance print its help and run "
            "nothing; its options are in `loom-m3-acceptance --help`, e.g. `uv run "
            "loom-m3-acceptance --help` in a checkout of the release"
        )
        return 2
    try:
        check_tmpfs(paths)
    except Refused as e:
        say(f"refused: {e}")
        return 2
    rec = load_release(paths)
    marker = read_marker(paths)
    if marker is not None:
        say(f"refused: {marker_reason(paths, marker, rec, 'acceptance')}")
        return 2
    if not rec or not SHA.fullmatch(str(rec.get("release"))):
        say("failed: no current release recorded (release.json): apply one first")
        return 1
    mode = recorded_serving(rec)
    if mode != "m3":
        # docs/phase1-m4-spec.md §3: from the switch on, nothing else calls a model.
        say(
            f"refused: the box runs the serving mode {mode}: loom-m3-acceptance calls both "
            "models and would wake a paid RunPod pod; apply --serving m3 first"
        )
        return 2
    current = str(rec["release"])
    site = validate_site(read_site())
    compose = Compose(paths, current)
    cmd = [
        "--profile", "acceptance", "run", "--rm", "-T", "acceptance", "loom-m3-acceptance",
        "--domain", site["domain"],
        "--release", current,
        "--json", "/var/lib/loom/acceptance/report.json",
        "--deploy-log", "/var/lib/loom/deploy.log",
        "--admin-email", site["ops_email"],
        "--webhook-secret-file", "/run/loom/secrets/acceptance/webhook_secret",
        *extra,
    ]  # fmt: skip
    paths.acceptance.mkdir(parents=True, exist_ok=True)
    r = compose.run(*cmd, check=False, inherit=True)
    host: dict[str, Any] = {}
    if selected(extra, "m3-p"):
        host["m3-p"] = check_p4_refusal(paths, compose, current, p4_release)
    else:
        host["m3-p"] = {"ok": None, "detail": "not selected"}  # never true: it did not run
    write_file(paths.acceptance / "host.json", json.dumps(host, indent=2) + "\n", 0o644)
    for item, res in host.items():
        label = "SKIP" if res["ok"] is None else ("PASS" if res["ok"] else "FAIL")
        say(f"{item}: {label}: {res['detail']}")
    ok = r.returncode == 0 and all(v["ok"] is not False for v in host.values())
    return 0 if ok else 1


# M4's driver on the box: `docker stop`'s wait before it kills the container. §3 gives the
# driver up to 630 s on SIGTERM (stop the model, wait for no live pod, then terminate the
# pod); compose.prod.yml's `acceptance` sets `stop_grace_period: 12m`, which `compose run`
# carries into the container's StopTimeout, and the hints name the same wait explicitly.
M4_STOP_TIMEOUT_S = 720
# The options `--driver m4` sets on loom-m4-acceptance itself (refused after `--`).
M4_SET_OPTIONS = ("--json", "--release", "--domain", "--elastic-ip")
# The driver's options for the dev stack, never the box's (refused after `--`): `--local`
# (the dev compose stack; it also moves the one-driver lock), `--acceptance-dir` (moves
# m4-start.json and the lock: M4-to-date would restart at 0) and `--gateway-url` (the box's
# sessions go through the public URL, the path the paid runs use; §3 step 1).
M4_LOCAL_OPTIONS = ("--local", "--acceptance-dir", "--gateway-url")
M4_ITEM = re.compile(r"^[a-z0-9]{1,16}$")


class M4Args:
    """What `--driver m4` reads from loom-m4-acceptance's arguments (the words after `--`):
    the subcommand, the phase (`run` and `plan`) and the `--only` items (lower case)."""

    def __init__(
        self, command: str, phase: str | None, only: list[str] | None, kind: str = "look"
    ) -> None:
        self.command = command
        self.phase = phase
        self.only = only
        self.kind = kind

    def report(self, now: dt.datetime | None = None) -> str:
        """The report's file name (docs/phase1-m4-spec.md §7): `run --phase P` writes
        `m4-P.json`, `plan --phase P` `m4-plan-P.json`, `rehearse`, `teardown` and
        `verdict` `m4-<command>.json`; an `--only` run adds `-only-<items>`, so a partial
        rerun never lands on the full session's report. `c18-look --phase P` writes the
        record of one look, `m4-c18-look-P.json` (`m4-c18-look-teardown-late.json` for
        `--kind late`; it rewrites `m4-P.json` itself, which is therefore never moved
        aside). `teardown-money` writes `m4-teardown-money.json`. `probe` writes
        `m4-probe-<UTC>.json` (`now`, default the current time), a new name each run."""
        if self.command == "probe":
            when = now or dt.datetime.now(dt.timezone.utc)  # noqa: UP017 (the box's 3.9)
            return f"m4-probe-{when.strftime('%Y%m%dT%H%M%SZ')}.json"
        if self.command == "run":
            stem = f"m4-{self.phase}"
        elif self.command == "plan":
            stem = f"m4-plan-{self.phase}"
        elif self.command == "c18-look":
            stem = f"m4-c18-look-{self.phase}" + ("-late" if self.kind == "late" else "")
        else:
            stem = f"m4-{self.command}"
        if self.only:
            stem += "-only-" + "-".join(self.only)
        return stem + ".json"


def m4_args(extra: Sequence[str]) -> M4Args:
    """Read `extra` (see `M4Args`). Refused: no subcommand or an unknown one, a `run`/`plan`
    without `--phase 8b|70b`, `--external` (the laptop's mode, never through the box), an
    option `--driver m4` sets itself (`M4_SET_OPTIONS`), a dev-stack option
    (`M4_LOCAL_OPTIONS`), and an `--only` item that is not a
    plain item name (it goes into the report's file name)."""
    command: str | None = None
    phase: str | None = None
    only: str | None = None
    kind: str | None = None
    skip = False
    for i, word in enumerate(extra):
        if skip:
            skip = False
            continue
        if word == "--external":
            raise Refused(
                "--external is loom-m4-acceptance's laptop mode (C3): run it on the laptop, "
                "not through loom-deploy"
            )
        for opt in M4_SET_OPTIONS:
            if word == opt or word.startswith(opt + "="):
                raise Refused(
                    f"loom-deploy sets {opt} itself (--json /var/lib/loom/acceptance/m4-<phase>"
                    ".json; --release, --domain and --elastic-ip from release.json and the "
                    "site parameter): leave it out after --"
                )
        for opt in M4_LOCAL_OPTIONS:
            if word == opt or word.startswith(opt + "="):
                raise Refused(
                    f"{opt} is for a rehearsal on the dev stack, never on the box: the box's "
                    "sessions keep the acceptance directory (m4-start.json, the one-driver "
                    "lock) and go through the public URL (docs/phase1-m4-spec.md §3)"
                )
        if word in ("--phase", "--only", "--kind") and i + 1 < len(extra):
            if word == "--phase":
                phase = extra[i + 1]
            elif word == "--kind":
                kind = extra[i + 1]
            else:
                only = extra[i + 1]
            skip = True
        elif word.startswith("--phase="):
            phase = word.split("=", 1)[1]
        elif word.startswith("--only="):
            only = word.split("=", 1)[1]
        elif word.startswith("--kind="):
            kind = word.split("=", 1)[1]
        elif command is None and not word.startswith("-"):
            command = word
    if command not in M4_COMMANDS:
        raise Refused(
            f"give loom-m4-acceptance's subcommand after -- ({', '.join(M4_COMMANDS)}), e.g. "
            "`loom-deploy acceptance --driver m4 -- run --phase 8b ...`"
        )
    items: list[str] | None = None
    if only is not None:
        items = [s.strip().lower() for s in only.split(",") if s.strip()]
        bad = [s for s in items if not M4_ITEM.match(s)]
        if bad or not items:
            raise Refused(f"--only takes item names such as c1,c19 after --, not {only!r}")
    if command == "probe":
        # The 8B only (its serving mode decides): no --phase, no --only, no --kind.
        if phase is not None or items is not None or kind is not None:
            raise Refused(
                "probe takes no --phase, --only or --kind after -- (it runs the 8B, in serving"
                " mode m4-8b; skip its steps with --skip-*)"
            )
        return M4Args(command, None, None)
    if command in ("run", "plan"):
        if phase not in M4_PHASES:
            raise Refused(f"{command} needs --phase {'|'.join(M4_PHASES)} after --")
        return M4Args(command, phase, items)
    if command == "c18-look":
        if phase not in M4_LOOK_PHASES or items:
            raise Refused(f"c18-look needs --phase {'|'.join(M4_LOOK_PHASES)} after --, no --only")
        if kind is None:
            kind = "look"
        if kind not in M4_LOOK_KINDS or (kind == "late" and phase != "teardown"):
            raise Refused(
                "c18-look takes --kind look, or --kind late with --phase teardown (M4's late"
                " re-read)"
            )
        return M4Args(command, phase, None, kind)
    if kind is not None:
        raise Refused("--kind is c18-look's option only")
    return M4Args(command, None, items)


def m4_mode_refusal(command: str, phase: str | None, mode: str | None) -> str | None:
    """Why `loom-deploy acceptance --driver m4` refuses `command` in serving mode `mode`
    (None: it runs). `rehearse` only in m3 (the mock backend, free), `run --phase P` only in
    m4-P, `teardown-money` only in an M4 mode (C18's money step reads the balance with the
    manager's RunPod key, which only the M4 modes hold; spec §9 Q17); `probe` only in
    m4-8b (`M4_PROBE_MODE`: one 8B pod); `plan`, `teardown`, `verdict` and `c18-look` in
    any mode (the teardown checks the mode m3 itself)."""
    if command == "probe":
        if mode == M4_PROBE_MODE:
            return None
        return (
            f"loom-m4-acceptance probe runs in the serving mode {M4_PROBE_MODE}, the box runs"
            f" {mode}: apply --serving {M4_PROBE_MODE} first"
        )
    if command == "teardown-money":
        modes = tuple(f"m4-{p}" for p in M4_PHASES)
        if mode in modes:
            return None
        return (
            f"loom-m4-acceptance teardown-money runs in an M4 mode ({', '.join(modes)}), before"
            f" the switch to m3; the box runs {mode} (docs/phase1-m4-spec.md §9 Q17)"
        )
    need = {"rehearse": "m3", "run": f"m4-{phase}"}.get(command)
    if need is not None and mode != need:
        return (
            f"loom-m4-acceptance {command}{f' --phase {phase}' if phase else ''} runs "
            f"in the serving mode {need}, the box runs {mode}: apply --serving {need} first "
            "(docs/phase1-m4-spec.md §3)"
        )
    return None


def m4_driver_args(extra: Sequence[str], report: str, site_args: Sequence[str]) -> list[str]:
    """loom-m4-acceptance's arguments on the box: the operator's (after `--`), then the
    report (`--json`) and `m4_site_args`'. The driver's parser takes the options `--driver
    m4` sets after any subcommand's own (test_devstack_m4_driver_deploy_args.py)."""
    return [*extra, "--json", f"/var/lib/loom/acceptance/{report}", *site_args]


def m4_container() -> str:
    """The detached driver's container name: one per compose project."""
    return f"{project()}-m4-acceptance"


def container_status(name: str) -> str | None:
    """`docker inspect`'s `.State.Status` of the container `name`, None when there is none."""
    r = run_cmd(["docker", "inspect", "-f", "{{.State.Status}}", name], check=False)
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def m4_site_args(rec: dict[str, Any], mode: str) -> list[str]:
    """`--release`, `--domain` and `--elastic-ip` for loom-m4-acceptance (§7, its C0): the
    current release, the site's domain and, when the site has one, its `elastic_ip` (a public
    IPv4 address; required in an m4 mode, where the apply required it too)."""
    site = validate_site(read_site())
    out = ["--release", str(rec["release"]), "--domain", site["domain"]]
    if mode != "m3":
        out += ["--elastic-ip", serving_site(site, mode)["elastic_ip"]]
        return out
    ip = site.get("elastic_ip")
    addr: ipaddress.IPv4Address | None = None
    if isinstance(ip, str):
        with contextlib.suppress(ValueError):
            addr = ipaddress.IPv4Address(ip)
    if addr is not None and addr.is_global:
        out += ["--elastic-ip", str(addr)]
    return out


def move_aside(path: Path) -> Path | None:
    """An earlier report at `path` renamed to `<stem>.<its mtime, UTC>.json` (with `-<n>`
    when that name is taken), so a new session never overwrites it. None: nothing there."""
    if not path.exists():
        return None
    # dt.UTC is Python 3.11+; the box's system python3 is 3.9
    when = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)  # noqa: UP017
    base = f"{path.stem}.{when.strftime('%Y%m%dT%H%M%SZ')}"
    dest = path.with_name(base + path.suffix)
    n = 1
    while dest.exists():
        dest = path.with_name(f"{base}-{n}{path.suffix}")
        n += 1
    os.replace(path, dest)
    return dest


def cmd_acceptance_m4(extra: list[str]) -> int:
    """`loom-deploy acceptance --driver m4 -- <loom-m4-acceptance arguments>` (docs/phase1-m4-
    spec.md §2 P12, §7): the driver in the `acceptance` service, started **detached** as
    container `<project>-m4-acceptance`, then its log followed. A dropped SSM session (or
    Ctrl-C) ends only the follow: the driver keeps running and `docker logs -f <container>`
    follows it again; `docker stop -t 720 <container>` stops it (SIGTERM: it stops the model
    first and may take 630 s, §3). Its arguments go through as given, then `--json
    /var/lib/loom/acceptance/<report>` (`M4Args.report`), `--release`, `--domain` and
    `--elastic-ip` (`m4_site_args`); `release.json` is copied into the acceptance directory
    (0644) for the driver's C0. None of M3's options, no m3-p. An earlier report of the same
    name is moved aside first (`move_aside`). Refused (exit 2) while another driver's
    container runs, and for a phase the serving mode does not serve (`m4_mode_refusal`:
    `rehearse` only in mode m3, `run --phase P` only in mode m4-P, `teardown-money` only in
    an M4 mode, `probe` only in mode m4-8b; `plan`, `teardown`, `verdict` and `c18-look` in
    any mode). Exits with the
    driver's exit code (1: an item failed or a stop; 3: its plan refused; 4: incomplete, an
    item NOT RUN, PENDING or missing, which never passes; `teardown` in mode m4 exits 1 by
    design), 1 when it did not start or its code cannot be read."""
    paths = Paths()
    word = help_word(extra)
    if word is not None:
        say(
            f"refused: {word!r} after -- would make loom-m4-acceptance print its help and run "
            "nothing; its options are in `loom-m4-acceptance --help`, e.g. `uv run "
            "loom-m4-acceptance --help` in a checkout of the release"
        )
        return 2
    try:
        args = m4_args(extra)
        check_tmpfs(paths)
    except Refused as e:
        say(f"refused: {e}")
        return 2
    command, phase = args.command, args.phase
    rec = load_release(paths)
    marker = read_marker(paths)
    if marker is not None:
        say(f"refused: {marker_reason(paths, marker, rec, 'acceptance')}")
        return 2
    if not rec or not SHA.fullmatch(str(rec.get("release"))):
        say("failed: no current release recorded (release.json): apply one first")
        return 1
    mode = recorded_serving(rec)
    why = m4_mode_refusal(command, phase, mode)
    if why is not None:
        say(f"refused: {why}")
        return 2
    try:
        site_args = m4_site_args(rec, mode or DEFAULT_SERVING)
    except Refused as e:
        say(f"refused: {e}")
        return 2
    name = m4_container()
    stop = f"docker stop -t {M4_STOP_TIMEOUT_S} {name}"
    status = container_status(name)
    if status is not None and status not in ("created", "exited", "dead"):
        say(
            f"refused: container {name} is {status}: a driver is still running; follow it "
            f"with `docker logs -f {name}`, or stop it with `{stop}` (it stops the model "
            "first: let it take its time)"
        )
        return 2
    if status is not None:  # an earlier driver's, ended (its report is on disk) or never started
        run_cmd(["docker", "rm", "-f", name], check=False)
    report = args.report()
    compose = Compose(paths, str(rec["release"]))
    paths.acceptance.mkdir(parents=True, exist_ok=True)
    write_file(paths.acceptance / "release.json", paths.release_json.read_bytes(), 0o644)
    moved = move_aside(paths.acceptance / report)
    if moved is not None:
        say(f"moved the earlier report {report} to {moved.name}")
    cmd = [
        "--profile", "acceptance", "run", "-d", "--name", name, "acceptance",
        "loom-m4-acceptance", *m4_driver_args(extra, report, site_args),
    ]  # fmt: skip
    r = compose.run(*cmd, check=False)
    if r.returncode != 0:
        # A container compose created but could not start stays `created`: remove it, or it
        # blocks the next run.
        run_cmd(["docker", "rm", "-f", name], check=False)
        tail = (r.stderr or "").strip()[-400:]
        say(f"failed: the acceptance container did not start (exit {r.returncode}) {tail}")
        return 1
    say(
        f"loom-m4-acceptance runs detached in container {name} (report "
        f"/var/lib/loom/acceptance/{report}). A dropped session ends only this log: follow "
        f"it again with `docker logs -f {name}`; `{stop}` stops the driver (it stops the "
        "model first, up to 630 s)"
    )
    try:
        run_cmd(["docker", "logs", "-f", name], check=False, inherit=True)
    except KeyboardInterrupt:
        say(f"stopped following; the driver keeps running in {name}")
        return 130
    w = run_cmd(["docker", "wait", name], check=False)
    try:
        code = int(w.stdout.strip())
    except ValueError:
        say(f"failed: cannot read the exit code of {name} (docker wait exited {w.returncode})")
        return 1
    run_cmd(["docker", "rm", name], check=False)
    say(f"loom-m4-acceptance exited {code}")
    return code


# ---------------------------------------------------------------------------- the command line


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loom-deploy",
        description="Loom's production deploy on the box (docs/phase1-m3-spec.md §6).",
    )
    sub = p.add_subparsers(dest="command", required=True)
    secrets_p = sub.add_parser("secrets", help="manage the secrets Loom makes")
    ssub = secrets_p.add_subparsers(dest="secrets_command", required=True)
    ssub.add_parser("init", help="generate the secrets Loom makes (never overwrites a value)")
    sub.add_parser(
        "ses-smtp-password",
        help="derive the SES SMTP password from `aws iam create-access-key` JSON on stdin",
    )
    ap = sub.add_parser("apply", help="deploy a release (the P4 order)")
    ap.add_argument("--release", required=True, help="the release's git sha (40 hex)")
    ap.add_argument(
        "--only", action="append", metavar="SERVICE", help="update only these services (repeatable)"
    )
    ap.add_argument(
        "--force-ca-switch",
        action="store_true",
        help="lift the pod CA rollover guards (a compromised CA key: pods fail until re-keyed; "
        "docs/runbook-pod-ca.md)",
    )
    ap.add_argument(
        "--serving",
        choices=SERVING_MODES,
        default=None,
        help="the serving mode: m3 (the mock backend), m4-8b or m4-70b (RunPod, one model; "
        "docs/phase1-m4-spec.md §2 P10); default: the mode release.json records, else m3",
    )
    ap.add_argument(
        "--force-serving-switch",
        action="store_true",
        help="switch the serving mode when serving_pods cannot be read (only after checking "
        "`loom-poolmgr status` by hand); live pods the read shows still refuse the switch",
    )
    sub.add_parser("status", help="the current release and the compose services")
    sub.add_parser("rollback", help="apply the previous release")
    cp = sub.add_parser(
        "acceptance",
        help="run loom-m3-acceptance on the box, then m3-p's host-side refusal; or, with "
        "--driver m4, loom-m4-acceptance detached",
        description="loom-deploy acceptance --p4-release <sha> [-- <loom-m3-acceptance "
        "options>] | loom-deploy acceptance --driver m4 -- <loom-m4-acceptance arguments>",
    )
    cp.add_argument(
        "--driver",
        choices=("m3", "m4"),
        default="m3",
        help="m3 (default): loom-m3-acceptance and m3-p; m4: loom-m4-acceptance, detached, "
        "its report /var/lib/loom/acceptance/m4-<phase>.json (docs/phase1-m4-spec.md §7)",
    )
    cp.add_argument(
        "--p4-release",
        help="m3 only, required there: any release but the current one (m3-p's refusal)",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in args_list:
        i = args_list.index("--")
        args_list, extra = args_list[:i], args_list[i + 1 :]
    args = parser().parse_args(args_list)
    if extra and args.command != "acceptance":
        parser().error("`--` options are for `acceptance`")
    try:
        if args.command == "secrets":
            return cmd_secrets_init()
        if args.command == "ses-smtp-password":
            return cmd_ses_smtp_password()
        if args.command == "apply":
            if not SHA.fullmatch(args.release):
                parser().error("--release must be a 40-character git sha")
            return apply_release(
                args.release,
                parse_only(args.only),
                force_ca_switch=args.force_ca_switch,
                serving=args.serving,
                force_serving_switch=args.force_serving_switch,
            )
        if args.command == "status":
            return cmd_status()
        if args.command == "rollback":
            return cmd_rollback()
        if args.command == "acceptance":
            if args.driver == "m4":
                if args.p4_release is not None:
                    parser().error(
                        "--p4-release is m3-p's, the m3 driver's; --driver m4 takes only "
                        "loom-m4-acceptance's arguments, after --"
                    )
                return cmd_acceptance_m4(extra)
            if args.p4_release is None:
                parser().error("the following arguments are required: --p4-release")
            if not SHA.fullmatch(args.p4_release):
                parser().error("--p4-release must be a 40-character git sha")
            return cmd_acceptance(args.p4_release, extra)
    except Refused as e:
        say(f"refused: {e}")
        return 2
    except DeployError as e:
        say(f"failed: {e}")
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
