"""`m4_tls_ops`, the script C1, C2, C3 and C17 pipe into the poolmgr container
(docs/phase1-m4-spec.md §4, §7 "Secrets"), against a real `loom_podproxy` on loopback:
the certificate a pod shows (C1), C2's three refusals and the log lines they leave, C3's
signing profile, and the proxy-log scan that returns counts and times, never text.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from devstack_m4_tls_kit import POD, TOKEN, make_pod_ca, running_proxy

from loom_devstack import m4_tls_ops as ops
from loom_devstack.m4_acceptance import check_csr
from loom_devstack.m4_items_tls import make_key_and_csr, probe_tls
from loom_devstack.m4_session import with_data

NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)


def test_peer_shows_the_pod_id_as_san_and_refuses_another_name(tmp_path: Path) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    with running_proxy(pki) as (port, _log):
        got = ops.peer(
            "127.0.0.1",
            port,
            POD,
            trust=pki.bundle,
            cert=pki.client_cert,
            key=pki.client_key,
        )
    assert got["san"] == [POD]
    assert got["tls_version"] == "TLSv1.3"
    assert got["wrong_name_refused"] is True
    assert "SSLCertVerificationError" in got["wrong_name_error"]
    server = x509.load_pem_x509_certificate(pki.server()[0].read_bytes())
    assert got["serial"] == format(server.serial_number, "x")
    assert dt.datetime.fromisoformat(got["not_before"]) == server.not_valid_before_utc


def test_c2_probes_get_no_response_without_our_certificate_and_403_without_token(
    tmp_path: Path,
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    with running_proxy(pki, allow=("127.0.0.0/8",)) as (port, log):
        got = ops.c2_probes(
            "127.0.0.1", port, POD, trust=pki.bundle, cert=pki.client_cert, key=pki.client_key
        )
        assert log.wait_for("TLS handshake with 127.0.0.1 failed", 2)
        assert log.wait_for("GET /health -> 403")
        text = log.text
    for case in ("no_cert", "throwaway_ca"):
        assert got[case]["handshake"] is True  # TLS 1.3: the client's side completes first
        assert got[case]["response_bytes"] == 0, got[case]
        assert got[case]["http_status"] is None
        assert got[case]["end"] is not None
    assert got["no_token"]["http_status"] == 403
    assert got["no_token"]["response_bytes"] > 0
    scan = ops.scan_log(
        text,
        {"failed": "TLS handshake with 127.0.0.1 failed", "refused": ops.refused_line("127.0.0.1")},
    )
    assert scan["counts"] == {"failed": 2, "refused": 0}
    assert len(scan["times"]["failed"]) == 2
    assert TOKEN not in text


def test_the_signed_certificate_has_the_client_profile_and_15_minutes(tmp_path: Path) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    csr = make_key_and_csr(tmp_path / "laptop")
    assert check_csr(csr)["key"] == "EC P-256"  # C0's check passes on it
    got = ops.sign_csr(
        csr,
        ca_cert_pem=pki.ca_cert.read_bytes(),
        ca_key_pem=pki.ca_key.read_bytes(),
        trust_pem=pki.bundle.read_bytes(),
        now=NOW,
    )
    cert = x509.load_der_x509_certificate(base64.b64decode(got["cert_b64"]))
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == ops.C3_CN
    assert cert.issuer == pki.ca.cert.subject
    assert cert.not_valid_before_utc == NOW - dt.timedelta(seconds=60)
    assert cert.not_valid_after_utc == NOW + dt.timedelta(minutes=15)
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    cert.verify_directly_issued_by(pki.ca.cert)
    laptop_key = serialization.load_pem_private_key(
        (tmp_path / "laptop" / "c3-probe.key").read_bytes(), password=None
    )
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    assert cert.public_key().public_bytes(
        serialization.Encoding.DER, spki
    ) == laptop_key.public_key().public_bytes(serialization.Encoding.DER, spki)
    assert got["serial"] == format(cert.serial_number, "x")
    assert got["chains"] is True and got["ca_in_trust"] is True and got["trust_count"] == 2
    assert got["spki_sha256"] == check_csr(csr)["spki_sha256"]


def test_signing_ignores_the_csrs_subject_and_extensions(tmp_path: Path) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loom-gateway")]))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(POD)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    b64 = base64.b64encode(csr.public_bytes(serialization.Encoding.PEM)).decode()
    got = ops.sign_csr(
        b64,
        ca_cert_pem=pki.ca_cert.read_bytes(),
        ca_key_pem=pki.ca_key.read_bytes(),
        trust_pem=pki.bundle.read_bytes(),
    )
    cert = x509.load_der_x509_certificate(base64.b64decode(got["cert_b64"]))
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == ops.C3_CN
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)


def test_signing_refuses_a_forged_csr_another_curve_and_a_ca_outside_the_bundle(
    tmp_path: Path,
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    files = {
        "ca_cert_pem": pki.ca_cert.read_bytes(),
        "ca_key_pem": pki.ca_key.read_bytes(),
        "trust_pem": pki.bundle.read_bytes(),
    }
    p384 = ec.generate_private_key(ec.SECP384R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "x")]))
        .sign(p384, hashes.SHA256())
    )
    with pytest.raises(ops.OpsError, match="P-256"):
        ops.sign_csr(
            base64.b64encode(csr.public_bytes(serialization.Encoding.DER)).decode(), **files
        )
    good = bytearray(base64.b64decode(make_key_and_csr(tmp_path / "laptop")))
    good[-5] ^= 0x01  # the signature no longer verifies
    with pytest.raises((ops.OpsError, ValueError)):
        ops.sign_csr(base64.b64encode(bytes(good)).decode(), **files)
    # A bundle without the signing CA: the certificate is issued, but flagged.
    other = make_pod_ca(tmp_path / "other")
    got = ops.sign_csr(
        make_key_and_csr(tmp_path / "laptop2"),
        **(files | {"trust_pem": other.ca_cert.read_bytes()}),
    )
    assert got["ca_in_trust"] is False


def test_a_signed_certificate_is_a_client_certificate_a_pod_accepts(tmp_path: Path) -> None:
    """What the 15 minutes expose (spec §4): from an allowed address the proxy accepts
    the certificate in TLS, and the request then needs the pod token (403)."""
    pki = make_pod_ca(tmp_path / "pki")
    laptop = tmp_path / "laptop"
    csr = make_key_and_csr(laptop)
    got = ops.sign_csr(
        csr,
        ca_cert_pem=pki.ca_cert.read_bytes(),
        ca_key_pem=pki.ca_key.read_bytes(),
        trust_pem=pki.bundle.read_bytes(),
    )
    cert_path = laptop / "c3-probe.crt"
    cert_path.write_bytes(
        x509.load_der_x509_certificate(base64.b64decode(got["cert_b64"])).public_bytes(
            serialization.Encoding.PEM
        )
    )
    with running_proxy(pki) as (port, log):
        out = ops.tls_request(
            "127.0.0.1",
            port,
            POD,
            ops.client_context(pki.bundle, cert_path, laptop / "c3-probe.key"),
        )
        assert log.wait_for("GET /health -> 403")
    assert out["http_status"] == 403
    assert log.count("TLS handshake with") == 0


def test_a_refused_address_gets_zero_bytes_and_one_refused_line(tmp_path: Path) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    laptop = tmp_path / "laptop"
    csr = make_key_and_csr(laptop)
    got = ops.sign_csr(
        csr,
        ca_cert_pem=pki.ca_cert.read_bytes(),
        ca_key_pem=pki.ca_key.read_bytes(),
        trust_pem=pki.bundle.read_bytes(),
    )
    cert_path = laptop / "c3-probe.crt"
    cert_path.write_bytes(
        x509.load_der_x509_certificate(base64.b64decode(got["cert_b64"])).public_bytes(
            serialization.Encoding.PEM
        )
    )
    with running_proxy(pki, allow=("192.0.2.0/24",)) as (port, log):
        out = probe_tls("127.0.0.1", port, POD, cert_path, laptop / "c3-probe.key")
        assert log.wait_for(ops.refused_line("127.0.0.1"))
        text = log.text
    assert out["tcp_connected"] is True
    assert out["bytes_received"] == 0
    assert out["server_hello"] is False and out["handshake_completed"] is False
    scan = ops.scan_log(
        text,
        {"refused": ops.refused_line("127.0.0.1"), "handshake": "TLS handshake with 127.0.0.1 "},
        ip="127.0.0.1",
    )
    assert scan["counts"] == {"refused": 1, "handshake": 0}
    assert scan["ip_other"] == 0
    assert len(scan["times"]["refused"]) == 1


def test_scan_log_counts_times_and_other_mentions_without_text() -> None:
    text = (
        "2026-12-07 12:00:01,250 WARNING loom_podproxy refused connection from 203.0.113.9:"
        " source address not allowed\n"
        "2026-12-07 12:00:02,000 WARNING loom_podproxy refused connection from 203.0.113.90:"
        " source address not allowed\n"
        "2026-12-07 12:00:03,000 INFO loom_podproxy 203.0.113.9 POST /v1/chat/completions"
        " -> 200 10B 1.0ms\n"
        "Traceback line without a time mentioning nothing\n"
        "2026-12-07 12:00:04,000 WARNING loom_podproxy TLS handshake with 203.0.113.9 failed: x\n"
    )
    got = ops.scan_log(
        text,
        {
            "refused": ops.refused_line("203.0.113.9"),
            "handshake": "TLS handshake with 203.0.113.9 ",
        },
        ip="203.0.113.9",
    )
    assert got["counts"] == {"refused": 1, "handshake": 1}
    assert got["times"]["refused"] == ["2026-12-07T12:00:01.250000+00:00"]
    assert got["ip_other"] == 2  # the request line and the handshake line, not .90
    assert "POST" not in json.dumps(got)


def test_proxy_state_reads_from_the_offset_and_survives_rotation() -> None:
    raw = (
        b"pid=4242\nalive=1\nsize=300\n---log---\n"
        b"2026-12-07 12:00:05,000 INFO loom_podproxy reloaded certificate, key, client CA,"
        b" token and allowlist (allowed sources: 44.212.10.20/32)\n"
    )
    log_len = len(raw.partition(b"---log---\n")[2])
    got = ops.parse_proxy_state(raw, 200, {"reloaded": "reloaded certificate"}, None)
    assert got["pid"] == 4242 and got["alive"] is True and got["size"] == 300
    assert got["offset"] == 200 + log_len and got["rotated"] is False
    assert got["counts"] == {"reloaded": 1}
    rotated = ops.parse_proxy_state(raw, 5000, {"reloaded": "reloaded certificate"}, None)
    assert rotated["rotated"] is True and rotated["offset"] == log_len
    first = ops.parse_proxy_state(b"pid=\nalive=0\nsize=77\n---log---\n", None, {}, None)
    assert first == {"pid": None, "alive": False, "size": 77, "offset": 77}
    script = ops.proxy_state_script(123)
    assert "off=123" in script and ops.PROXY_LOG in script and ops.PROXY_PID in script
    assert "off=-1" in ops.proxy_state_script(None)


def test_the_script_runs_piped_with_its_data_and_prints_one_json_line(tmp_path: Path) -> None:
    """As `PoolmgrExec.module` runs it: `python -` with the program on stdin and the
    arguments in `M4_DATA`; the pod CA from the container's variables."""
    pki = make_pod_ca(tmp_path / "pki")
    csr = make_key_and_csr(tmp_path / "laptop")
    source = Path(ops.__file__).read_text(encoding="utf-8")
    program = with_data(source, {"csr": csr, "minutes": 15})
    env = os.environ | {
        "LOOM_POOLMGR_CA_CERT": str(pki.ca_cert),
        "LOOM_POOLMGR_CA_KEY": str(pki.ca_key),
        "LOOM_POOLMGR_CA_BUNDLE": str(pki.bundle),
    }
    r = subprocess.run(
        [sys.executable, "-", "tls-sign-csr"],
        input=program,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert len(lines) == 1
    doc = json.loads(lines[0])
    assert doc["chains"] is True and doc["ca_in_trust"] is True
    assert "PRIVATE KEY" not in r.stdout + r.stderr
    bad = subprocess.run(
        [sys.executable, "-", "tls-sign-csr"],
        input=with_data(source, {"csr": base64.b64encode(b"junk").decode()}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert bad.returncode != 0 and bad.stdout == ""
    unknown = subprocess.run(
        [sys.executable, "-", "nope"],
        input=with_data(source, {}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert unknown.returncode == 1 and "unknown command" in unknown.stderr
