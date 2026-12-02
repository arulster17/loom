"""Test helpers for the M4 TLS items (`m4_items_tls`, `m4_tls_ops`): a real
`loom_podproxy` on loopback in a thread of its own, with its log captured in the format
`loom-podproxy` writes to `/opt/loom/proxy-venv.log`, and a pod CA with the files the
poolmgr container holds. Not a test module (no `test_` prefix).

Waiting on the proxy's log is event driven (`ProxyLog.wait_for`): a handler signals each
line, so no test sleeps to synchronise.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from loom_devstack.devcerts import Issued, issue, make_ca, write_issued
from loom_podproxy.proxy import PodProxy, ProxyConfig, server_ssl_context

POD = "pod-c3test1"
TOKEN = "pod-token-never-printed-0123456789"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"  # loom_podproxy.proxy.main


@dataclass(frozen=True)
class PodCa:
    """A pod CA and the files of the poolmgr container: the CA, the trust bundle, the
    manager's client certificate, a pod's server certificate."""

    root: Path
    ca: Issued

    @property
    def ca_cert(self) -> Path:
        return self.root / "ca.crt"

    @property
    def ca_key(self) -> Path:
        return self.root / "ca.key"

    @property
    def bundle(self) -> Path:
        return self.root / "ca-bundle.crt"

    @property
    def client_cert(self) -> Path:
        return self.root / "client.crt"

    @property
    def client_key(self) -> Path:
        return self.root / "client.key"

    def server(self, pod: str = POD) -> tuple[Path, Path]:
        return self.root / f"{pod}.crt", self.root / f"{pod}.key"

    def reissue_server(self, pod: str = POD) -> None:
        write_issued(self.root, pod, issue(self.ca, pod, server=True, dns_names=(pod,)), 0o600)


def make_pod_ca(root: Path, *, other_ca_in_bundle: bool = True) -> PodCa:
    """A CA, a trust bundle holding it (and another CA, as during a rollover), the
    manager's client certificate and a server certificate for `POD`."""
    root.mkdir(parents=True, exist_ok=True)
    ca = make_ca("Loom pod CA (test)")
    write_issued(root, "ca", ca, 0o600)
    pem = ca.cert.public_bytes(serialization.Encoding.PEM)
    if other_ca_in_bundle:
        pem += make_ca("Loom pod CA next (test)").cert.public_bytes(serialization.Encoding.PEM)
    (root / "ca-bundle.crt").write_bytes(pem)
    write_issued(root, "client", issue(ca, "loom-poolmgr", server=False), 0o600)
    pod_ca = PodCa(root, ca)
    pod_ca.reissue_server()
    return pod_ca


class ProxyLog(logging.Handler):
    """`loom_podproxy`'s log as text, in the file's format, with a condition variable
    for waiting on a line."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(logging.Formatter(LOG_FORMAT))
        self.buffer = io.StringIO()
        self.cond = threading.Condition()

    def emit(self, record: logging.LogRecord) -> None:
        line = self.format(record)
        with self.cond:
            self.buffer.write(line + "\n")
            self.cond.notify_all()

    @property
    def text(self) -> str:
        with self.cond:
            return self.buffer.getvalue()

    def count(self, needle: str) -> int:
        return sum(1 for line in self.text.splitlines() if needle in line)

    def wait_for(self, needle: str, n: int = 1, timeout: float = 30) -> bool:
        with self.cond:
            return self.cond.wait_for(
                lambda: sum(1 for x in self.buffer.getvalue().splitlines() if needle in x) >= n,
                timeout=timeout,
            )


@contextmanager
def running_proxy(
    pod_ca: PodCa, *, allow: tuple[str, ...] = (), pod: str = POD
) -> Iterator[tuple[int, ProxyLog]]:
    """A `PodProxy` on 127.0.0.1 (any free port) in its own event loop thread, trusting
    the CA bundle as a pod's `ca.crt` does; `allow`: its allowlist (empty: any source).
    No engine behind it: the tests stop at the address check, TLS or the token."""
    log = ProxyLog()
    logger = logging.getLogger("loom_podproxy")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(log)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="m4-tls-proxy", daemon=True)
    thread.start()
    cert, key = pod_ca.server(pod)
    config = ProxyConfig(
        token=TOKEN,
        upstream="http://127.0.0.1:9",
        allowed_networks=tuple(ipaddress.ip_network(a) for a in allow),
    )
    proxy = PodProxy(config, server_ssl_context(cert, key, pod_ca.bundle))
    try:
        port = asyncio.run_coroutine_threadsafe(proxy.start("127.0.0.1", 0), loop).result(30)
        yield port, log
    finally:
        asyncio.run_coroutine_threadsafe(proxy.close(), loop).result(30)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=30)
        loop.close()
        logger.removeHandler(log)
        logger.setLevel(old_level)
