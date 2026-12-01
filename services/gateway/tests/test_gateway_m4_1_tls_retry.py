"""M4-1: the gateway retries a pod CA bundle that failed to load (docs/m4-1-ca-rollover-spec.md,
"Rendering and recreate").

M4-1 leaves the gateway's `pod-ca.crt` out of its recreate trigger: the gateway hot-reloads
the trust bundle (`TlsSource.refresh`). A load can fail while the file's signature (inode,
mtime, size) is already the new one, e.g. the file was placed before it was readable and
then chowned (which changes only its ctime). The gateway must try again at its next
check, not keep the old bundle until the file changes again; it logs the failure once.

Unit level: a `TlsSource` over a CA file alone (no client certificate), checking every
time (`gateway_cert_check_s` 0). Needs a non-root user (a mode-000 file is readable by
root).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from cryptography.x509.oid import NameOID
from gateway_m3_cert_kit import Issued, bundle, new_ca, write_atomic

from loom_gateway.routing import TlsSource
from loom_gateway.settings import GatewaySettings

pytestmark = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads a mode-000 file"
)


def source(ca: Path) -> TlsSource:
    s = SimpleNamespace(
        gateway_client_cert=None,
        gateway_client_key=None,
        pod_ca_cert=str(ca),
        gateway_cert_check_s=0,
    )
    return TlsSource(cast(GatewaySettings, s))


def trusted(src: TlsSource) -> set[str]:
    ctx = src.state[1]
    assert ctx is not None
    return {dict(x[0] for x in c["subject"])["commonName"] for c in ctx.get_ca_certs()}


def cn(ca: Issued) -> str:
    return str(ca.cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)


def failures(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "failed to load" in r.getMessage()]


def test_a_bundle_that_failed_to_load_is_retried_with_an_unchanged_signature(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    a, b = new_ca("loom-m41-retry-a"), new_ca("loom-m41-retry-b")
    path = tmp_path / "pod-ca.crt"
    path.write_bytes(bundle(a))
    src = source(path)
    assert trusted(src) == {cn(a)}
    version = src.state[0]

    caplog.set_level(logging.INFO, logger="loom_gateway.routing")
    write_atomic(path, bundle(a, b))  # step 1's {A,B}, placed before it is readable
    path.chmod(0)
    src.refresh()
    src.refresh()
    assert src.state[0] == version, "an unreadable bundle replaced the context"
    assert trusted(src) == {cn(a)}, "the old bundle was not kept"
    assert len(failures(caplog)) == 1, "the failure was not logged once"

    path.chmod(0o400)  # the chown: only the ctime changes
    src.refresh()
    assert src.state[0] == version + 1, "the gateway did not retry the bundle"
    assert trusted(src) == {cn(a), cn(b)}
    assert len(failures(caplog)) == 1
