"""Piped into the poolmgr container by `loom-m4-acceptance`'s TLS items (C1, C2, C3, C17;
`m4_items_tls.py`), never run on the driver's side (docs/phase1-m4-spec.md §7
"Secrets"). The container holds the pod CA's key, the manager's client certificate and
SSH key; this script uses them there and prints one JSON line of what is not secret:
counts, ids, serials, times, sizes. Never log text, a key, a token or the pool hash.

    python - tls-peer          # C1, C17: the pod proxy's certificate (SAN, serial, validity)
    python - tls-c2            # C2: no client certificate, a throwaway CA's, no pod token
    python - tls-sign-csr      # C3: sign the laptop's CSR with the pod CA (15 min)
    python - tls-proxy-state   # C2, C3, C17: the proxy's pid and its log since an offset

The arguments come in `M4_DATA` (defined by the driver at the top of the program text, so
nothing travels in argv): `host`, `port` (the proxy's public address), `server_name`
(the pod id), `ssh_port`, `offset`, `patterns`, `ip`, `csr`, `minutes`.

Files, as `loom_poolmgr.settings` names them: `LOOM_POOLMGR_CA_CERT` / `_KEY` (the pod
CA), `LOOM_POOLMGR_CA_BUNDLE` (the trust bundle: what each pod's `ca.crt` holds, else the
CA alone), `LOOM_POOLMGR_CLIENT_CERT` / `_KEY` (the manager's client certificate),
`LOOM_POOLMGR_SSH_KEY` and the per-pod `known_hosts` under `LOOM_POOLMGR_STATE_DIR`.
Without the CA variables (dev), the manager's generated `<state>/pki` files.

Standard library plus `cryptography` and `loom_bench`'s `ssh_argv`, which the poolmgr
image has (the manager uses them). The functions take their inputs as arguments, so the
tests run them against a real `loom_podproxy` on loopback.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

M4_DATA: Any  # defined by the driver above this text (m4_session.with_data)

PROXY_LOG = "/opt/loom/proxy-venv.log"  # serve_bootstrap.sh: the proxy's stdout and stderr
PROXY_PID = "/opt/loom/proxy-venv.pid"  # serve_bootstrap.sh:132
C3_CN = "loom-m4-c3-probe"  # spec §4, "C3's throwaway certificate"
C3_MINUTES = 15
C3_BACKDATE = dt.timedelta(seconds=60)
TIMEOUT_S = 15.0
MAX_TIMES = 20  # times reported per pattern
# The proxy's log format (`loom_podproxy.proxy.main`): "%(asctime)s %(levelname)s ...",
# asctime "2026-12-07 12:00:05,123" in the pod's local time (UTC in RunPod's containers).
LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) ")
POD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class OpsError(Exception):
    """A refusal or failure: its message on stderr, exit status 1."""


# ---------------------------------------------------------------------------- files


def _env(name: str) -> str | None:
    value = (os.environ.get(name) or "").strip()
    return value or None


def _state_dir() -> Path:
    state = _env("LOOM_POOLMGR_STATE_DIR")
    if state is None:
        raise OpsError("LOOM_POOLMGR_STATE_DIR is not set in the poolmgr container")
    return Path(state)


def ca_files() -> tuple[Path, Path, Path]:
    """(CA certificate, CA key, trust bundle) of the manager."""
    cert, key = _env("LOOM_POOLMGR_CA_CERT"), _env("LOOM_POOLMGR_CA_KEY")
    if cert and key:
        bundle = _env("LOOM_POOLMGR_CA_BUNDLE") or cert
        return Path(cert), Path(key), Path(bundle)
    pki = _state_dir() / "pki"  # dev: `Pki.generate(state / "pki")`
    return pki / "ca.crt", pki / "ca.key", pki / "ca.crt"


def client_files() -> tuple[Path, Path, Path]:
    """(client certificate, client key, trust bundle) the manager talks to pods with."""
    cert, key = _env("LOOM_POOLMGR_CLIENT_CERT"), _env("LOOM_POOLMGR_CLIENT_KEY")
    _, _, trust = ca_files()
    if cert and key:
        return Path(cert), Path(key), trust
    pki = _state_dir() / "pki"
    return pki / "loom-poolmgr.crt", pki / "loom-poolmgr.key", trust


# ---------------------------------------------------------------------------- TLS


def client_context(
    trust: Path | None, cert: Path | None = None, key: Path | None = None
) -> ssl.SSLContext:
    """TLS 1.3, ALPN http/1.1 (as the gateway). With `trust`: verify the server against
    it, hostname included; without: no server check (C2's throwaway-CA case still
    verifies, only a probe that must not reach TLS goes without)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    if trust is None:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx.load_verify_locations(cafile=str(trust))
    if cert is not None and key is not None:
        ctx.load_cert_chain(str(cert), str(key))
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat()


def cert_facts(der: bytes) -> dict[str, Any]:
    """Public facts of a certificate: SAN DNS names, serial, validity, CN."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    cert = x509.load_der_x509_certificate(der)
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = list(san.get_values_for_type(x509.DNSName))
    except x509.ExtensionNotFound:
        names = []
    cns = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return {
        "san": names,
        "cn": str(cns[0].value) if cns else None,
        "serial": format(cert.serial_number, "x"),
        "not_before": _iso(cert.not_valid_before_utc),
        "not_after": _iso(cert.not_valid_after_utc),
    }


def _short(e: BaseException) -> str:
    """An error's kind, never its text beyond OpenSSL's reason code."""
    if isinstance(e, ssl.SSLError) and getattr(e, "reason", None):
        return f"{type(e).__name__}: {e.reason}"
    return type(e).__name__


def peer(
    host: str,
    port: int,
    server_name: str,
    *,
    trust: Path,
    cert: Path,
    key: Path,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    """C1 and C17: a TLS connection with SNI = the pod id, verified against the trust
    bundle with the manager's client certificate, and the certificate the proxy shows;
    then one expecting another name, which must fail verification."""
    ctx = client_context(trust, cert, key)
    with (
        socket.create_connection((host, port), timeout=timeout) as raw,
        ctx.wrap_socket(raw, server_hostname=server_name) as tls,
    ):
        der = tls.getpeercert(binary_form=True)
        version = tls.version()
    if der is None:
        raise OpsError("the proxy showed no certificate")
    out = cert_facts(der) | {"tls_version": version}
    wrong = f"not-{server_name}"
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            ctx.wrap_socket(raw, server_hostname=wrong),
        ):
            out["wrong_name_refused"] = False
            out["wrong_name_error"] = None
    except ssl.SSLCertVerificationError as e:
        out["wrong_name_refused"] = True
        out["wrong_name_error"] = _short(e)
    return out


def _http_get(server_name: str) -> bytes:
    """GET /health without a pod token: C2's third case is exactly its absence (the
    proxy answers 403 before routing, `proxy.py:373-375`)."""
    return (f"GET /health HTTP/1.1\r\nHost: {server_name}\r\nConnection: close\r\n\r\n").encode()


def _status(data: bytes) -> int | None:
    m = re.match(rb"HTTP/1\.[01] (\d{3}) ", data)
    return int(m.group(1)) if m else None


def tls_request(
    host: str, port: int, server_name: str, ctx: ssl.SSLContext, timeout: float = TIMEOUT_S
) -> dict[str, Any]:
    """Connect, handshake, send `GET /health` without a pod token, read until EOF or the
    alert. TLS 1.3 checks the client certificate after the client's Finished, so the
    client's handshake completes first and the refusal shows up on the read (spec §4,
    C2). Returns the bytes of HTTP response read, its status and how it ended."""
    out: dict[str, Any] = {
        "handshake": False,
        "response_bytes": 0,
        "http_status": None,
        "end": None,
    }
    data = b""
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            ctx.wrap_socket(raw, server_hostname=server_name) as tls,
        ):
            out["handshake"] = True
            tls.sendall(_http_get(server_name))
            while True:
                chunk = tls.recv(65536)
                if not chunk:
                    out["end"] = "eof"
                    break
                data += chunk
    except (ssl.SSLError, OSError) as e:
        out["end"] = _short(e)
    out["response_bytes"] = len(data)
    out["http_status"] = _status(data)
    return out


def throwaway_client(directory: Path) -> tuple[Path, Path]:
    """A client certificate (clientAuth) from a CA made here and now, which no pod
    trusts; written 0600 into `directory`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = dt.datetime.now(dt.UTC)

    def name(cn: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = name("loom-m4-c2 throwaway CA")
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name("loom-m4-c2-throwaway"))
        .issuer_name(ca)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(minutes=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path = directory / "throwaway.crt", directory / "throwaway.key"
    _write_private(
        key_path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def c2_probes(
    host: str,
    port: int,
    server_name: str,
    *,
    trust: Path,
    cert: Path,
    key: Path,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    """C2's three cases, from the poolmgr container (the EIP passes the allowlist):
    no client certificate; a certificate from a throwaway CA; the manager's valid client
    certificate but no `X-Loom-Pod-Token`. Each verifies the server (the pod id)."""
    out: dict[str, Any] = {}
    out["no_cert"] = tls_request(host, port, server_name, client_context(trust), timeout)
    tmp = Path(tempfile.mkdtemp(prefix="loom-m4-c2-"))
    try:
        rogue_cert, rogue_key = throwaway_client(tmp)
        out["throwaway_ca"] = tls_request(
            host, port, server_name, client_context(trust, rogue_cert, rogue_key), timeout
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out["no_token"] = tls_request(
        host, port, server_name, client_context(trust, cert, key), timeout
    )
    return out


# ---------------------------------------------------------------------------- C3's signing


def sign_csr(
    csr_b64: str,
    *,
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    trust_pem: bytes,
    now: dt.datetime | None = None,
    minutes: float = C3_MINUTES,
) -> dict[str, Any]:
    """Spec §4, "C3's throwaway certificate": verify the CSR's self-signature (EC P-256
    only), issue a certificate for its public key alone with the client profile of
    `CertificateAuthority._issue` (`CA:false`, `digitalSignature`, `clientAuth`, no SAN),
    CN `loom-m4-c3-probe`, notBefore = now - 60 s, notAfter = now + 15 min (never past the
    CA's); the CSR's subject and extensions are ignored. Check that the certificate is
    directly issued by the CA and that the CA is in the trust bundle (what a pod's
    `ca.crt` holds). Writes nothing; returns the certificate (base64 DER) and its facts."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    try:
        raw = base64.b64decode(csr_b64.strip(), validate=True)
        csr = (
            x509.load_pem_x509_csr(raw)
            if raw.lstrip().startswith(b"-----BEGIN")
            else x509.load_der_x509_csr(raw)
        )
    except ValueError as e:  # binascii.Error is a ValueError
        raise OpsError(f"the CSR does not parse: {type(e).__name__}") from None
    if not csr.is_signature_valid:
        raise OpsError("the CSR's self-signature does not verify")
    public = csr.public_key()
    if not isinstance(public, ec.EllipticCurvePublicKey) or public.curve.name != "secp256r1":
        raise OpsError("the CSR's key is not EC P-256")
    ca = x509.load_pem_x509_certificate(ca_cert_pem)
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise OpsError("the pod CA's key is not an EC key")
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    if ca.public_key().public_bytes(
        serialization.Encoding.DER, spki
    ) != ca_key.public_key().public_bytes(serialization.Encoding.DER, spki):
        raise OpsError("the pod CA's key does not match its certificate")
    start = now or dt.datetime.now(dt.UTC)
    not_after = min(start + dt.timedelta(minutes=minutes), ca.not_valid_after_utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Loom"),
                    x509.NameAttribute(NameOID.COMMON_NAME, C3_CN),
                ]
            )
        )
        .issuer_name(ca.subject)
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(start - C3_BACKDATE)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert.verify_directly_issued_by(ca)  # raises if not
    trusted = {
        c.public_bytes(serialization.Encoding.DER)
        for c in x509.load_pem_x509_certificates(trust_pem)
    }
    der = cert.public_bytes(serialization.Encoding.DER)
    spki_der = public.public_bytes(serialization.Encoding.DER, spki)
    return {
        "cert_b64": base64.b64encode(der).decode(),
        "serial": format(cert.serial_number, "x"),
        "not_before": _iso(cert.not_valid_before_utc),
        "not_after": _iso(cert.not_valid_after_utc),
        "signed_at": _iso(start),
        "spki_sha256": hashlib.sha256(spki_der).hexdigest(),
        "issuer_serial": format(ca.serial_number, "x"),
        "chains": True,
        "ca_in_trust": ca.public_bytes(serialization.Encoding.DER) in trusted,
        "trust_count": len(trusted),
    }


# ---------------------------------------------------------------------------- the proxy's log


def log_time(line: str) -> str | None:
    """The ISO time (UTC) of a proxy log line, or None for a continuation line."""
    m = LOG_TIME.match(line)
    if not m:
        return None
    t = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(
        microsecond=int(m.group(2)) * 1000, tzinfo=dt.UTC
    )
    return t.isoformat()


def _mentions(ip: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![0-9A-Za-z.:]){re.escape(ip)}(?![0-9A-Za-z.])")


def refused_line(ip: str) -> str:
    """The proxy's refusal before TLS (`proxy.py:240`)."""
    return f"refused connection from {ip}: source address not allowed"


def scan_log(text: str, patterns: dict[str, str], ip: str | None = None) -> dict[str, Any]:
    """Counts and times of the lines holding each pattern (a plain substring); with
    `ip`, also `ip_other`: lines that mention that address other than its refusal before
    TLS (C3: any such line means the probe got further). Never returns line text."""
    counts = dict.fromkeys(patterns, 0)
    times: dict[str, list[str]] = {name: [] for name in patterns}
    other = 0
    mention = _mentions(ip) if ip else None
    refused = refused_line(ip) if ip else None
    for line in text.splitlines():
        for name, pattern in patterns.items():
            if pattern in line:
                counts[name] += 1
                t = log_time(line)
                if t is not None and len(times[name]) < MAX_TIMES:
                    times[name].append(t)
        if mention is not None and refused is not None and refused not in line:
            other += 1 if mention.search(line) else 0
    out: dict[str, Any] = {"counts": counts, "times": times}
    if ip:
        out["ip_other"] = other
    return out


def ssh_run(host: str, port: int, pod_id: str, script: str, timeout: float = 60) -> bytes:
    """`bash -s` on the pod over SSH with the manager's key and the pod's own
    known_hosts (the manager's, `SshIdentity.known_hosts`)."""
    from loom_bench.providers.runpod_ssh import SshTarget, ssh_argv

    key = _env("LOOM_POOLMGR_SSH_KEY")
    if key is None:
        raise OpsError("LOOM_POOLMGR_SSH_KEY is not set in the poolmgr container")
    if not POD_ID.match(pod_id):
        raise OpsError(f"not a pod id: {pod_id!r}")
    known = _state_dir() / "known_hosts" / f"{pod_id}.known_hosts"
    target = SshTarget(host=host, port=port, key_path=Path(key), known_hosts=known)
    r = subprocess.run(
        ssh_argv(target), input=script.encode(), capture_output=True, timeout=timeout
    )
    if r.returncode != 0:
        raise OpsError(f"ssh to pod {pod_id} exited {r.returncode}")
    return r.stdout


def proxy_state_script(offset: int | None) -> str:
    """The remote half of `tls-proxy-state`: the pid file, whether that process lives,
    the log's size and, with an offset, the log from it (all of it when the log is
    shorter: rotated or truncated). Its output stays in this container."""
    off = -1 if offset is None else int(offset)
    return (
        "set -u\n"
        f"f={PROXY_LOG}; p={PROXY_PID}; off={off}\n"
        'pid=$(cat "$p" 2>/dev/null | tr -cd 0-9)\n'
        'echo "pid=$pid"\n'
        'if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then echo alive=1; else echo alive=0; fi\n'
        'size=$(stat -c %s "$f" 2>/dev/null || echo -1)\n'
        'echo "size=$size"\n'
        "echo ---log---\n"
        'if [ "$off" -ge 0 ] && [ "$size" -ge 0 ]; then\n'
        '  if [ "$size" -lt "$off" ]; then cat "$f"; else tail -c +$((off + 1)) "$f"; fi\n'
        "fi\n"
    )


def parse_proxy_state(
    raw: bytes, offset: int | None, patterns: dict[str, str], ip: str | None
) -> dict[str, Any]:
    head, sep, log = raw.partition(b"---log---\n")
    if not sep:
        raise OpsError("the pod's answer has no log marker")
    fields: dict[str, str] = {}
    for line in head.decode(errors="replace").splitlines():
        name, _, value = line.partition("=")
        fields[name.strip()] = value.strip()
    pid = fields.get("pid") or ""
    size = int(fields.get("size") or -1)
    out: dict[str, Any] = {
        "pid": int(pid) if pid.isdigit() else None,
        "alive": fields.get("alive") == "1",
        "size": size,
    }
    if offset is None:
        out["offset"] = max(size, 0)
        return out
    rotated = 0 <= size < offset
    out["rotated"] = rotated
    out["offset"] = (0 if rotated else offset) + len(log)
    out |= scan_log(log.decode(errors="replace"), patterns, ip)
    return out


# ---------------------------------------------------------------------------- main


def _data() -> dict[str, Any]:
    data = globals().get("M4_DATA")
    if not isinstance(data, dict):
        raise OpsError("M4_DATA is missing")
    return data


def _host(value: Any) -> str:
    text = str(value)
    try:
        ipaddress.ip_address(text)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9.-]+", text):
            raise OpsError(f"not a host: {text!r}") from None
    return text


def run(cmd: str, data: dict[str, Any]) -> dict[str, Any]:
    if cmd == "tls-peer":
        cert, key, trust = client_files()
        return peer(
            _host(data["host"]),
            int(data["port"]),
            str(data["server_name"]),
            trust=trust,
            cert=cert,
            key=key,
        )
    if cmd == "tls-c2":
        cert, key, trust = client_files()
        return c2_probes(
            _host(data["host"]),
            int(data["port"]),
            str(data["server_name"]),
            trust=trust,
            cert=cert,
            key=key,
        )
    if cmd == "tls-sign-csr":
        ca_cert, ca_key, trust = ca_files()
        return sign_csr(
            str(data["csr"]),
            ca_cert_pem=ca_cert.read_bytes(),
            ca_key_pem=ca_key.read_bytes(),
            trust_pem=trust.read_bytes(),
            minutes=float(data.get("minutes") or C3_MINUTES),
        )
    if cmd == "tls-proxy-state":
        offset = data.get("offset")
        offset = None if offset is None else int(offset)
        patterns = {str(k): str(v) for k, v in (data.get("patterns") or {}).items()}
        ip = data.get("ip")
        raw = ssh_run(
            _host(data["host"]),
            int(data["ssh_port"]),
            str(data["pod_id"]),
            proxy_state_script(offset),
        )
        return parse_proxy_state(raw, offset, patterns, str(ip) if ip else None)
    raise OpsError(f"m4_tls_ops: unknown command {cmd!r}")


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    try:
        out = run(cmd, _data())
    except OpsError as e:  # its text is ours: no secret, no log text
        print(f"m4_tls_ops {cmd}: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
