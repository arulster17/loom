"""M4-1 T1: the manager's trust bundle (docs/m4-1-ca-rollover-spec.md, "The new setting").

`Pki.load(ca_cert, ca_key, client_cert, client_key, ca_bundle=PATH)` (the files of
`LOOM_POOLMGR_CA_CERT`/`_KEY`, `LOOM_POOLMGR_CLIENT_CERT`/`_KEY` and
`LOOM_POOLMGR_CA_BUNDLE`): the CA file stays the one signing CA; the bundle is the
manager's own trust root (`client_ssl_context`) and what it sends as each pod's `ca.crt`
(T3). Without a bundle the manager trusts its signer alone, as in M3.

The manager refuses to start (`Pki.load` raises `ValueError`) on a bundle file that is
empty, holds anything but CERTIFICATE PEM blocks (junk, a private key, a block that is not
a certificate), holds a certificate that is not a CA (`BasicConstraints ca=True`), or lacks
the signing CA. An expired CA in the bundle is logged as a warning and loaded.

Trust is seen from handshakes (`poolmgr_m4_1_kit.handshake`, in memory): the manager's
client context against a pod's server side whose certificate one CA or the other issued.
Same-name CAs (a `secrets init` CA and a `new-ca` CA can share a common name) must work:
leaf certificates carry the issuer's key identifier.
"""

from __future__ import annotations

import logging
import ssl
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from poolmgr_m3_kit import CaFiles, write_ca
from poolmgr_m4_1_kit import handshake, pod_server_context, write_bundle

from loom_poolmgr.pki import Pki

DAY_S = 86400
POD = "podm41bundle"


def two_cas(tmp: Path, same_name: bool) -> tuple[CaFiles, CaFiles]:
    a = write_ca(tmp / "a", cn="Loom pod CA" if same_name else "Loom pod CA old")
    b = write_ca(tmp / "b", cn="Loom pod CA" if same_name else "Loom pod CA new")
    return a, b


def load(ca: CaFiles, bundle: Path | None) -> Pki:
    if bundle is None:
        return Pki.load(ca.ca_cert, ca.ca_key, ca.client_cert, ca.client_key)
    return Pki.load(ca.ca_cert, ca.ca_key, ca.client_cert, ca.client_key, ca_bundle=bundle)


def manager_reaches(tmp: Path, pki: Pki, server_ca: CaFiles, client_trust: Path) -> None:
    """The manager's client context completes a handshake with a pod whose server
    certificate `server_ca` issued and which trusts `client_trust` for clients."""
    server = pod_server_context(tmp / "pod", server_ca.ca, POD, client_trust)
    handshake(pki.client_ssl_context(), server, POD)


@pytest.mark.parametrize("same_name", [False, True], ids=["distinct-names", "same-name"])
def test_a_bundle_of_old_and_new_ca_is_the_managers_trust_root(
    tmp_path: Path, same_name: bool
) -> None:
    """Signer A, bundle {A,B}: the manager verifies pods serving A and pods serving B
    (step 2 of the rollover: pods are re-keyed from B one by one)."""
    a, b = two_cas(tmp_path, same_name)
    bundle = write_bundle(tmp_path / "ca-bundle.crt", a.ca, b.ca)
    pki = load(a, bundle)
    manager_reaches(tmp_path / "x", pki, a, a.ca_cert)
    manager_reaches(tmp_path / "y", pki, b, a.ca_cert)


def test_the_new_signer_with_the_bundle_reaches_pods_of_the_old_ca(tmp_path: Path) -> None:
    """Signer B, bundle {A,B} (step 2's manager): pods still serving A, and trusting
    {A,B} for clients, accept the manager's B client certificate and are trusted."""
    a, b = two_cas(tmp_path, same_name=True)
    bundle = write_bundle(tmp_path / "ca-bundle.crt", a.ca, b.ca)
    pki = load(b, bundle)
    manager_reaches(tmp_path / "x", pki, a, bundle)
    manager_reaches(tmp_path / "y", pki, b, bundle)


def test_without_a_bundle_the_manager_trusts_its_signer_alone(tmp_path: Path) -> None:
    """No `LOOM_POOLMGR_CA_BUNDLE`: M3's behaviour, the signing CA is the only root."""
    a, b = two_cas(tmp_path, same_name=False)
    pki = load(a, None)
    manager_reaches(tmp_path / "x", pki, a, a.ca_cert)
    with pytest.raises(ssl.SSLCertVerificationError):
        manager_reaches(tmp_path / "y", pki, b, a.ca_cert)


def test_a_bundle_of_the_signer_alone_trusts_the_signer_alone(tmp_path: Path) -> None:
    a, b = two_cas(tmp_path, same_name=False)
    pki = load(a, write_bundle(tmp_path / "ca-bundle.crt", a.ca))
    manager_reaches(tmp_path / "x", pki, a, a.ca_cert)
    with pytest.raises(ssl.SSLCertVerificationError):
        manager_reaches(tmp_path / "y", pki, b, a.ca_cert)


def bad_bundle(case: str, a: CaFiles, b: CaFiles) -> bytes:
    a_pem, b_pem = a.ca.cert_pem(), b.ca.cert_pem()
    if case == "empty":
        return b""
    if case == "blank":
        return b"\n  \n"
    if case == "junk":
        return b"this is not a certificate\n"
    if case == "junk-before-certificates":
        return b"junk line\n" + a_pem + b_pem
    if case == "junk-inside-a-certificate-block":
        return a_pem + b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    if case == "private-key-block":
        return a_pem + a.ca_key.read_bytes()
    if case == "other-pem-block":
        return a_pem + a.ca.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    if case == "non-ca-certificate":
        return a_pem + a.client_cert.read_bytes()
    if case == "signer-missing":
        return b_pem
    raise AssertionError(case)


BAD = [
    "empty",
    "blank",
    "junk",
    "junk-before-certificates",
    "junk-inside-a-certificate-block",
    "private-key-block",
    "other-pem-block",
    "non-ca-certificate",
    "signer-missing",
]


@pytest.mark.parametrize("case", BAD)
def test_a_bad_bundle_is_refused_at_start(tmp_path: Path, case: str) -> None:
    a, b = two_cas(tmp_path, same_name=False)
    path = tmp_path / "ca-bundle.crt"
    path.write_bytes(bad_bundle(case, a, b))
    with pytest.raises(ValueError):
        load(a, path)


def test_a_missing_bundle_file_is_refused(tmp_path: Path) -> None:
    a, _ = two_cas(tmp_path, same_name=False)
    with pytest.raises((ValueError, OSError)):
        load(a, tmp_path / "no-such-bundle.crt")


def test_an_expired_ca_in_the_bundle_is_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A CA that expired stays in the bundle until step 3 drops it: logged, not refused."""
    caplog.set_level(logging.WARNING)
    a = write_ca(tmp_path / "a", cn="Loom pod CA current")
    old = write_ca(
        tmp_path / "old", cn="Loom pod CA expired", days=30, now=time.time() - 60 * DAY_S
    )
    bundle = write_bundle(tmp_path / "ca-bundle.crt", a.ca, old.ca)
    pki = load(a, bundle)
    manager_reaches(tmp_path / "x", pki, a, a.ca_cert)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("expire" in r.getMessage().lower() for r in warnings), [
        r.getMessage() for r in caplog.records
    ]
