"""Helpers for the M4-1 pool manager tests (docs/m4-1-ca-rollover-spec.md): trust-bundle
files and in-memory TLS handshakes. Not a test module (no `test_` prefix).

- `bundle_bytes(*certs)`: a bundle as `loom-deploy` renders it (spec "The bundle"): each
  certificate once, sorted by sha256 of its DER, each as PEM.
- `write_bundle(path, *certs)`: that bundle in a file (as `ca-bundle.crt` on the box).
- `handshake(client, server, name)`: a TLS 1.3 handshake between two contexts over memory
  BIOs, no sockets and no timing: returns when both sides finished, raises the
  `ssl.SSLError` either side raised (a server certificate the client does not trust, a
  client certificate the server refuses).
- `pod_server_context(...)`: a pod proxy's server side (its own certificate, a required
  client certificate trusted by the given CA file), as `loom_podproxy.proxy` builds it.
"""

from __future__ import annotations

import hashlib
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from loom_poolmgr.pki import CertificateAuthority, IssuedCert

Cert = x509.Certificate | CertificateAuthority


def _cert(c: Cert) -> x509.Certificate:
    return c.cert if isinstance(c, CertificateAuthority) else c


def der(c: Cert) -> bytes:
    return _cert(c).public_bytes(serialization.Encoding.DER)


def bundle_bytes(*certs: Cert) -> bytes:
    """Each certificate once (by DER), sorted by sha256(DER), each as PEM."""
    unique = {der(c): _cert(c) for c in certs}
    ordered = sorted(unique, key=lambda d: hashlib.sha256(d).hexdigest())
    return b"".join(unique[d].public_bytes(serialization.Encoding.PEM) for d in ordered)


def write_bundle(path: Path, *certs: Cert) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bundle_bytes(*certs))
    return path


def pem_ders(data: bytes) -> list[bytes]:
    """The DER of each certificate in a PEM file's bytes, in order."""
    return [
        c.public_bytes(serialization.Encoding.DER) for c in x509.load_pem_x509_certificates(data)
    ]


def write_issued_files(directory: Path, stem: str, issued: IssuedCert) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    crt, key = directory / f"{stem}.crt", directory / f"{stem}.key"
    crt.write_bytes(issued.cert_pem())
    key.write_bytes(issued.key_pem())
    return crt, key


def pod_server_context(
    directory: Path, issuer: CertificateAuthority, pod_id: str, client_trust: Path
) -> ssl.SSLContext:
    """A pod proxy's server context: a server certificate for `pod_id` from `issuer`,
    TLS 1.3, a client certificate required and verified against `client_trust`."""
    crt, key = write_issued_files(directory, pod_id, issuer.issue_server(pod_id, days=7))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    ctx.load_cert_chain(str(crt), str(key))
    ctx.load_verify_locations(cafile=str(client_trust))
    return ctx


def handshake(client: ssl.SSLContext, server: ssl.SSLContext, server_name: str) -> None:
    """Run a TLS handshake between `client` and `server` in memory; raise what fails."""
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    c = client.wrap_bio(c_in, c_out, server_hostname=server_name)
    s = server.wrap_bio(s_in, s_out, server_side=True)
    done = {"client": False, "server": False}
    for _ in range(64):
        for side, obj in (("client", c), ("server", s)):
            if done[side]:
                continue
            try:
                obj.do_handshake()
                done[side] = True
            except ssl.SSLWantReadError:
                pass
        moved = c_out.pending + s_out.pending
        s_in.write(c_out.read())
        c_in.write(s_out.read())
        if all(done.values()) and not moved:
            return
    raise AssertionError(f"the handshake did not finish: {done}")
