"""M4-1 T5: the pod proxy with a client-trust bundle (docs/m4-1-ca-rollover-spec.md, "What
does not change"; docs/phase1-m2-spec.md §9).

What M4-1 relies on and does not change (nor the pinned bundle's inputs): a real
`loom-podproxy` process whose `--client-ca` file holds two CAs with the same common name
(a `secrets init` CA and a `new-ca` CA can share one) accepts client certificates from
both; after the file is rewritten with one CA and the proxy gets SIGHUP, a new connection
with a client certificate from the dropped CA is refused at TLS, the kept CA's clients
are accepted, and a keep-alive connection opened before the reload with the dropped CA's
certificate keeps working until it is closed (runbook: why a compromised key needs more
than the drop step).

The server certificate stays from the first CA throughout; clients verify it with that
CA. Passes on main: it pins the behaviour.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from podproxy_testlib import POD, Upstream, pod_ext

from loom_devstack.devcerts import Issued, issue, make_ca, write_issued

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="SIGHUP is POSIX only")

SAME_NAME = "Loom pod CA"


def pem(issued: Issued) -> bytes:
    return issued.cert.public_bytes(serialization.Encoding.PEM)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _proxy_command() -> list[str]:
    script = shutil.which("loom-podproxy", path=str(Path(sys.executable).parent))
    return [script] if script else [sys.executable, "-m", "loom_podproxy.proxy"]


class Pod:
    """A `loom-podproxy` process: server certificate from CA A, `--client-ca` = A and B."""

    def __init__(self, root: Path, upstream_port: int) -> None:
        self.dir = root / "proxy"
        self.dir.mkdir()
        self.clients = root / "clients"
        self.clients.mkdir()
        self.a = make_ca(SAME_NAME)
        self.b = make_ca(SAME_NAME)
        assert self.a.cert.subject == self.b.cert.subject
        write_issued(self.dir, "server", issue(self.a, POD, server=True), 0o600)
        for name, ca in (("a", self.a), ("b", self.b)):
            write_issued(self.clients, name, issue(ca, "loom-gateway", server=False), 0o600)
        (self.clients / "server-ca.crt").write_bytes(pem(self.a))
        self.write_client_ca(self.a, self.b)
        self.token = secrets.token_urlsafe(24)
        (self.dir / "token").write_text(self.token + "\n")
        self.port = _free_port()
        self.log_path = root / "proxy.log"
        self._log = self.log_path.open("wb")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_POD")}
        self.proc = subprocess.Popen(
            [
                *_proxy_command(),
                "--host", "127.0.0.1",
                "--port", str(self.port),
                "--upstream", f"http://127.0.0.1:{upstream_port}",
                "--cert", str(self.dir / "server.crt"),
                "--key", str(self.dir / "server.key"),
                "--client-ca", str(self.dir / "ca.crt"),
                "--token-file", str(self.dir / "token"),
                "--log-level", "info",
            ],
            stdout=self._log,
            stderr=subprocess.STDOUT,
            env=env,
        )  # fmt: skip

    def write_client_ca(self, *cas: Issued) -> None:
        tmp = self.dir / ".ca.crt.tmp"
        tmp.write_bytes(b"".join(pem(c) for c in cas))
        os.replace(tmp, self.dir / "ca.crt")

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")

    def client_ctx(self, name: str) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.clients / "server-ca.crt")
        ctx.load_cert_chain(self.clients / f"{name}.crt", self.clients / f"{name}.key")
        return ctx

    def status(self, name: str) -> int | None:
        """A new connection's status for GET /v1/models with client `name`'s certificate;
        None when it is refused at TLS or TCP."""
        try:
            with httpx.Client(verify=self.client_ctx(name), timeout=5, trust_env=False) as c:
                r = c.get(
                    f"https://127.0.0.1:{self.port}/v1/models",
                    headers={"X-Loom-Pod-Token": self.token},
                    extensions=pod_ext(),
                )
        except httpx.TransportError:
            return None
        return r.status_code

    def wait_for(self, cond: Callable[[], bool], what: str, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while not cond():
            code = self.proc.poll()
            assert code is None, f"proxy exited ({code}) waiting for {what}:\n{self.log()}"
            assert time.monotonic() < deadline, f"timed out waiting for {what}:\n{self.log()}"
            time.sleep(0.05)

    def hup(self) -> None:
        assert self.proc.poll() is None, f"proxy not running before SIGHUP:\n{self.log()}"
        os.kill(self.proc.pid, signal.SIGHUP)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self._log.close()


@pytest.fixture
def pod(tmp_path: Path, upstream: tuple[Upstream, int]) -> Iterator[Pod]:
    p = Pod(tmp_path, upstream[1])
    try:
        p.wait_for(lambda: p.status("a") == 200, "the proxy to serve")
        yield p
    finally:
        p.stop()


def test_a_two_ca_client_trust_bundle_accepts_clients_of_both(pod: Pod) -> None:
    assert pod.status("a") == 200
    assert pod.status("b") == 200


def test_a_reload_to_one_ca_refuses_the_dropped_ca_and_keeps_open_connections(
    pod: Pod,
) -> None:
    url = f"https://127.0.0.1:{pod.port}/v1/models"
    headers = {"X-Loom-Pod-Token": pod.token}
    # keepalive_expiry above the reload wait (15 s; httpx's default is 5 s), below the
    # proxy's idle_timeout_s (75 s): the pooled connection must outlive the wait.
    limits = httpx.Limits(keepalive_expiry=60)
    with httpx.Client(
        verify=pod.client_ctx("b"), timeout=10, trust_env=False, limits=limits
    ) as kept:
        first = kept.get(url, headers=headers, extensions=pod_ext())
        assert first.status_code == 200

        pod.write_client_ca(pod.a)
        pod.hup()
        pod.wait_for(lambda: pod.status("b") is None, "B's clients to be refused")
        assert pod.status("a") == 200

        # The connection B opened before the reload is still served.
        second = kept.get(url, headers=headers, extensions=pod_ext())
        assert second.status_code == 200
    assert pod.proc.poll() is None
    assert not re.search(r"\bERROR\b", pod.log()), pod.log()
