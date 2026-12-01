"""The scripts C10 and C19 pipe into the poolmgr container (docs/phase1-m4-spec.md §7
"Secrets"), run here in-process against a local mTLS server standing in for a pod's proxy:
the pod's certificate next to the signing and trusted CAs (C19), and the engine's
histograms through the proxy with the pod token in a header (C10). Each prints only what
is not secret.
"""

from __future__ import annotations

import contextlib
import json
import socket
import ssl
import threading
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization

from loom_devstack import devcerts
from loom_devstack import m4_items_load as load
from loom_devstack.m4_session import with_data

TOKEN = "podtoken-scriptsecret"
METRICS = (
    "# HELP vllm:time_to_first_token_seconds x\n"
    'vllm:time_to_first_token_seconds_bucket{le="0.5"} 3\n'
    "vllm:time_to_first_token_seconds_count 3\n"
    "vllm:e2e_request_latency_seconds_sum 9.5\n"
    "vllm:num_requests_running 1\n"
    "python_info 1\n"
)


def pem(issued: devcerts.Issued, out: Path, stem: str) -> tuple[Path, Path]:
    crt, key = out / f"{stem}.crt", out / f"{stem}.key"
    crt.write_bytes(issued.cert.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(
        issued.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return crt, key


class Pod:
    """A one-connection mTLS server on 127.0.0.1: TLS 1.3, a server certificate for
    `pod1` from the new CA, client certificates from either CA; it answers one HTTP
    request with `METRICS` when asked, and records the SNI and the request head."""

    def __init__(self, tmp: Path, *, http: bool) -> None:
        self.old, self.new = (
            devcerts.make_ca("Loom pod CA old"),
            devcerts.make_ca("Loom pod CA new"),
        )
        server = devcerts.issue(self.new, "pod1", server=True, dns_names=("pod1",))
        client = devcerts.issue(self.old, "loom-poolmgr", server=False)
        self.old_crt, _ = pem(self.old, tmp, "old")
        self.new_crt, _ = pem(self.new, tmp, "new")
        self.bundle = tmp / "bundle.crt"
        self.bundle.write_bytes(self.old_crt.read_bytes() + self.new_crt.read_bytes())
        s_crt, s_key = pem(server, tmp, "server")
        self.client_crt, self.client_key = pem(client, tmp, "client")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(s_crt, s_key)
        ctx.load_verify_locations(self.bundle)
        ctx.verify_mode = ssl.CERT_REQUIRED
        self.sni: list[str | None] = []
        ctx.sni_callback = lambda sock, name, c: self.sni.append(name)
        self.ctx = ctx
        self.http = http
        self.head = b""
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        self.srv.settimeout(20)
        conn, _ = self.srv.accept()
        if not self.http:
            # The client closes right after its side of the handshake, which can end the
            # server's side with an abort (Windows) or an EOF: only the client's view counts.
            with contextlib.suppress(OSError), self.ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
            return
        with self.ctx.wrap_socket(conn, server_side=True) as tls:
            while b"\r\n\r\n" not in self.head:
                self.head += tls.recv(4096)
            body = METRICS.encode()
            tls.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )

    def close(self) -> None:
        self.thread.join(timeout=20)
        self.srv.close()


def run_script(src: str, data: dict[str, Any]) -> list[str]:
    out: list[str] = []
    program = with_data(src, data)
    exec(compile(program, "piped", "exec"), {"print": out.append, "__name__": "piped"})
    return out


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    def set_env(pod: Pod, signer: Path) -> None:
        monkeypatch.setenv("LOOM_POOLMGR_CA_CERT", str(signer))
        monkeypatch.setenv("LOOM_POOLMGR_CA_BUNDLE", str(pod.bundle))
        monkeypatch.setenv("LOOM_POOLMGR_CLIENT_CERT", str(pod.client_crt))
        monkeypatch.setenv("LOOM_POOLMGR_CLIENT_KEY", str(pod.client_key))

    return set_env


def test_pod_cert_script_reports_issuer_signer_and_trust(tmp_path: Path, env: Any) -> None:
    pod = Pod(tmp_path, http=False)
    env(pod, pod.new_crt)
    try:
        out = run_script(
            load.POD_CERT_SRC, {"host": "127.0.0.1", "port": pod.port, "server_name": "pod1"}
        )
    finally:
        pod.close()
    doc = json.loads(out[-1])
    assert doc["issuer"] == doc["signer"] == "CN=Loom pod CA new,O=Loom dev"
    assert doc["trusted"] == ["CN=Loom pod CA new,O=Loom dev", "CN=Loom pod CA old,O=Loom dev"]
    assert int(doc["serial"], 16) > 0 and doc["not_before"].startswith("20")
    assert pod.sni == ["pod1"]


def test_engine_metrics_script_keeps_only_the_engine_histograms(tmp_path: Path, env: Any) -> None:
    pod = Pod(tmp_path, http=True)
    env(pod, pod.old_crt)
    try:
        out = run_script(
            load.ENGINE_METRICS_SRC,
            {"url": f"https://127.0.0.1:{pod.port}", "server_name": "pod1", "token": TOKEN},
        )
    finally:
        pod.close()
    printed = "\n".join(out)
    assert printed.splitlines() == [
        'vllm:time_to_first_token_seconds_bucket{le="0.5"} 3',
        "vllm:time_to_first_token_seconds_count 3",
        "vllm:e2e_request_latency_seconds_sum 9.5",
    ]
    assert TOKEN not in printed
    head = pod.head.decode().lower()
    assert head.startswith("get /metrics ") and f"x-loom-pod-token: {TOKEN}".lower() in head
    assert pod.sni == ["pod1"]
