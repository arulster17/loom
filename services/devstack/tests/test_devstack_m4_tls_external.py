"""C3's laptop side, `loom-m4-acceptance --external` (docs/phase1-m4-spec.md §4 C3, §7,
§8): `--c3-prepare` makes a key that never leaves the directory and prints a CSR C0
accepts; the probe checks the certificate, gets zero bytes from a pod that refuses its
address, and deletes the key and certificate whatever the result. Against a real
`loom_podproxy` on loopback.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from devstack_m4_tls_kit import POD, PodCa, make_pod_ca, running_proxy

from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_items_tls as tls
from loom_devstack import m4_tls_ops as ops

LAPTOP_IP = "203.0.113.77"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "public_ipv4", lambda: LAPTOP_IP)


def prepare(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, str, str]:
    d = tmp_path / "c3"
    args = m4.external_parser().parse_args(["--external", "--c3-prepare", "--c3-dir", str(d)])
    assert tls.external_prepare(args) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    csr = lines[lines.index("C3 CSR (public, one base64 line):") + 1]
    return d, csr, out


def sign(pki: PodCa, csr: str) -> dict[str, object]:
    return ops.sign_csr(
        csr,
        ca_cert_pem=pki.ca_cert.read_bytes(),
        ca_key_pem=pki.ca_key.read_bytes(),
        trust_pem=pki.bundle.read_bytes(),
    )


def probe_args(d: Path, port: int, cert_b64: str) -> argparse.Namespace:
    return m4.external_parser().parse_args(
        [
            "--external",
            "--c3-dir",
            str(d),
            "--pod",
            f"127.0.0.1:{port}",
            "--server-name",
            POD,
            "--client-cert",
            cert_b64,
        ]
    )


def last_json(out: str) -> dict[str, object]:
    doc = json.loads(out.strip().splitlines()[-1])
    assert isinstance(doc, dict)
    return doc


def test_prepare_prints_ip_and_a_csr_and_keeps_the_key_private(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    d, csr, out = prepare(tmp_path, capsys)
    assert f"C3 laptop public IPv4: {LAPTOP_IP}" in out
    assert f"--other-ip {LAPTOP_IP} --c3-csr {csr}" in out
    assert m4.check_csr(csr)["key"] == "EC P-256"
    key = d / tls.LAPTOP_KEY
    assert key.is_file()
    assert "PRIVATE KEY" not in out
    pem = key.read_bytes()
    assert pem.decode() not in out
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    # A second prepare makes a fresh key (each session needs its own).
    _, csr2, _ = prepare(tmp_path, capsys)
    assert csr2 != csr and key.read_bytes() != pem


def test_prepare_without_a_public_ip_makes_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail() -> str:
        raise OSError("offline")

    monkeypatch.setattr(tls, "public_ipv4", fail)
    d = tmp_path / "c3"
    args = m4.external_parser().parse_args(["--external", "--c3-prepare", "--c3-dir", str(d)])
    assert tls.external_prepare(args) == 2
    assert not (d / tls.LAPTOP_KEY).exists()
    assert "public IPv4" in capsys.readouterr().err


def test_probe_of_a_refusing_pod_passes_and_deletes_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    d, csr, _ = prepare(tmp_path, capsys)
    signed = sign(pki, csr)
    with running_proxy(pki, allow=("192.0.2.0/24",)) as (port, log):
        code = tls.external_probe(probe_args(d, port, str(signed["cert_b64"])))
        assert log.wait_for(ops.refused_line("127.0.0.1"))
        text = log.text
    report = last_json(capsys.readouterr().out)
    assert code == 0, report
    assert report["pass"] is True
    assert report["tcp_connected"] is True and report["bytes_received"] == 0
    assert report["server_hello"] is False and report["handshake_completed"] is False
    assert report["key_matches"] is True and report["valid_at_probe"] is True
    assert report["serial"] == signed["serial"]
    assert report["laptop_ip"] == LAPTOP_IP
    assert report["key_deleted"] is True and report["cert_deleted"] is True
    assert not (d / tls.LAPTOP_KEY).exists() and not (d / tls.LAPTOP_CERT).exists()
    assert "TLS handshake with" not in text
    # The box's check of this report passes.
    nb = tls.parse_time(str(signed["not_before"]))
    na = tls.parse_time(str(signed["not_after"]))
    assert tls.check_laptop(report, ip=LAPTOP_IP, serial=str(signed["serial"]), nb=nb, na=na) == []


def test_a_probe_without_its_public_ip_does_not_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The box checks the report's address against --other-ip: a probe that could not
    read its own address does not pass (the old probe dropped the error)."""
    pki = make_pod_ca(tmp_path / "pki")
    d, csr, _ = prepare(tmp_path, capsys)
    signed = sign(pki, csr)

    def fail() -> str:
        raise OSError("offline")

    monkeypatch.setattr(tls, "public_ipv4", fail)
    with running_proxy(pki, allow=("192.0.2.0/24",)) as (port, log):
        code = tls.external_probe(probe_args(d, port, str(signed["cert_b64"])))
        assert log.wait_for(ops.refused_line("127.0.0.1"))
    report = last_json(capsys.readouterr().out)
    assert code == 1 and report["pass"] is False
    assert report["laptop_ip"] is None and report["ip_error"] == "OSError"
    assert report["key_deleted"] is True


def test_probe_that_completes_a_handshake_fails_and_still_deletes_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    d, csr, _ = prepare(tmp_path, capsys)
    signed = sign(pki, csr)
    with running_proxy(pki) as (port, log):  # no allowlist: the address check is missing
        code = tls.external_probe(probe_args(d, port, str(signed["cert_b64"])))
        assert log.wait_for("GET /health -> 403")
    report = last_json(capsys.readouterr().out)
    assert code == 1
    assert report["pass"] is False
    assert report["handshake_completed"] is True and report["server_hello"] is True
    assert isinstance(report["bytes_received"], int) and report["bytes_received"] > 0
    assert isinstance(report["http_response_bytes"], int) and report["http_response_bytes"] > 0
    assert report["key_deleted"] is True and not (d / tls.LAPTOP_KEY).exists()
    nb = tls.parse_time(str(signed["not_before"]))
    na = tls.parse_time(str(signed["not_after"]))
    fails = tls.check_laptop(report, ip=LAPTOP_IP, serial=str(signed["serial"]), nb=nb, na=na)
    assert any("ServerHello" in f for f in fails) and any("handshake" in f for f in fails)


def test_a_certificate_for_another_key_is_not_probed_and_the_key_is_deleted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    other_csr = tls.make_key_and_csr(tmp_path / "other")
    signed = sign(pki, other_csr)
    d, _, _ = prepare(tmp_path, capsys)
    code = tls.external_probe(probe_args(d, 9, str(signed["cert_b64"])))
    report = last_json(capsys.readouterr().out)
    assert code == 1 and report["pass"] is False
    assert report["key_matches"] is False
    assert report["probe_time"] is None and "tcp_connected" not in report
    assert report["key_deleted"] is True and not (d / tls.LAPTOP_KEY).exists()


def test_an_expired_certificate_is_not_probed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pki = make_pod_ca(tmp_path / "pki")
    d, csr, _ = prepare(tmp_path, capsys)
    signed = sign(pki, csr)
    cert = x509.load_der_x509_certificate(base64.b64decode(str(signed["cert_b64"])))
    later = cert.not_valid_after_utc.replace(microsecond=0) + (
        cert.not_valid_after_utc - cert.not_valid_before_utc
    )
    pem_b64 = base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode()
    code = tls.external_probe(probe_args(d, 9, pem_b64), now=later)
    report = last_json(capsys.readouterr().out)
    assert code == 1 and report["valid_at_probe"] is False and report["probe_time"] is None
    assert report["key_deleted"] is True


def test_bad_input_exits_2_and_deletes_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    d, _, _ = prepare(tmp_path, capsys)
    code = tls.external_probe(probe_args(d, 9, "not base64 !!"))
    report = last_json(capsys.readouterr().out)
    assert code == 2 and "client-cert" in str(report["error"])
    assert report["key_deleted"] is True and not (d / tls.LAPTOP_KEY).exists()
    # No key at all (prepare not run, or the probe already ran).
    code = tls.external_probe(probe_args(d, 9, "AAAA"))
    assert code == 2
