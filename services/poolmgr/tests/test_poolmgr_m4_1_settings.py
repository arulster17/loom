"""M4-1 T2: `LOOM_POOLMGR_CA_BUNDLE` (docs/m4-1-ca-rollover-spec.md, "The new setting",
"Contract changes").

- `PoolmgrSettings.poolmgr_ca_bundle`: the file's path; unset is None (the signer alone,
  as in M3: dev compose and the M2/M3 setups are unchanged).
- `docs/phase1-contracts.md` §2 documents the variable (`test_poolmgr_contracts_doc.py`
  then checks it with every other `PoolmgrSettings` field), says `LOOM_POD_CA_CERT` is
  rendered from `pod-ca` plus `pod-ca-next`, and §9 calls the pod's `ca.crt` its
  client-trust bundle.
- `loom-poolmgr run` hands the manager a `Pki` loaded with the bundle (its client context
  trusts every CA in it), and refuses to start on a bundle that lacks the signing CA.
  Driven in process through `poolmgr_m3_kit.PoolmgrRun` (Postgres and Redis).
"""

from __future__ import annotations

import re
import ssl
from pathlib import Path

import pytest
from poolmgr_m3_kit import (  # noqa: F401
    PoolmgrRun,
    poolmgr_run_fixture,
    write_ca,
)
from poolmgr_m4_1_kit import handshake, pod_server_context, write_bundle

from loom_platform.testing import pg_url  # noqa: F401
from loom_poolmgr.pki import Pki
from loom_poolmgr.settings import PoolmgrSettings

ROOT = Path(__file__).resolve().parents[3]
DOC = ROOT / "docs" / "phase1-contracts.md"
VAR = "LOOM_POOLMGR_CA_BUNDLE"
POD = "podm41settings"


def section(number: int) -> str:
    text = DOC.read_text(encoding="utf-8")
    m = re.search(rf"^## {number}\. .*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert m, f"no section {number} in {DOC.name}"
    return m.group(0)


def test_the_bundle_setting_is_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "ca-bundle.crt"
    monkeypatch.setenv(VAR, str(path))
    assert PoolmgrSettings().poolmgr_ca_bundle == path


def test_the_bundle_setting_unset_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(VAR, raising=False)
    assert PoolmgrSettings().poolmgr_ca_bundle is None


def test_the_bundle_is_not_required_outside_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    """Optional everywhere: unset means the signer alone."""
    monkeypatch.delenv(VAR, raising=False)
    problems = PoolmgrSettings(env="prod").production_problems()
    assert not [p for p in problems if VAR in p], problems


def test_contracts_section_2_documents_the_bundle_variable() -> None:
    rows = [line for line in section(2).splitlines() if VAR in line]
    assert rows, f"{VAR} is not in §2 of {DOC.name}"


def test_contracts_section_2_renders_the_gateway_bundle_from_both_secrets() -> None:
    rows = [line for line in section(2).splitlines() if "`LOOM_POD_CA_CERT`" in line]
    assert rows, f"no LOOM_POD_CA_CERT row in §2 of {DOC.name}"
    assert any("pod-ca-next" in row for row in rows), rows


def test_contracts_section_9_calls_the_pods_ca_crt_its_client_trust_bundle() -> None:
    assert "client-trust bundle" in section(9)


# ---------------------------------------------------------------- `loom-poolmgr run`


def started_pki(h: PoolmgrRun) -> Pki:
    assert h.constructed, "the manager was never built"
    pki = h.constructed[-1]["pki"]
    assert isinstance(pki, Pki)
    return pki


@pytest.mark.postgres
@pytest.mark.redis
def test_run_trusts_every_ca_in_the_bundle(
    poolmgr_run: PoolmgrRun,
    pg_url: str,  # noqa: F811
) -> None:
    h = poolmgr_run
    h.live(pg_url)
    other = write_ca(h.tmp / "ca-next", cn="Loom pod CA next")
    bundle = write_bundle(h.tmp / "ca-bundle.crt", h.ca.ca, other.ca)
    h.mp.setenv(VAR, str(bundle))
    assert h.main("run") in (0, None)
    pki = started_pki(h)
    for name, ca in (("signer", h.ca), ("next", other)):
        server = pod_server_context(h.tmp / f"pod-{name}", ca.ca, POD, bundle)
        handshake(pki.client_ssl_context(), server, POD)


@pytest.mark.postgres
@pytest.mark.redis
def test_run_without_the_bundle_trusts_the_signer_alone(
    poolmgr_run: PoolmgrRun,
    pg_url: str,  # noqa: F811
) -> None:
    h = poolmgr_run
    h.live(pg_url)
    other = write_ca(h.tmp / "ca-next", cn="Loom pod CA next")
    assert h.main("run") in (0, None)
    pki = started_pki(h)
    trust = write_bundle(h.tmp / "pod-trust.crt", h.ca.ca, other.ca)
    handshake(pki.client_ssl_context(), pod_server_context(h.tmp / "a", h.ca.ca, POD, trust), POD)
    with pytest.raises(ssl.SSLCertVerificationError):
        server = pod_server_context(h.tmp / "b", other.ca, POD, trust)
        handshake(pki.client_ssl_context(), server, POD)


@pytest.mark.postgres
@pytest.mark.redis
def test_run_refuses_a_bundle_without_the_signer(
    poolmgr_run: PoolmgrRun,
    pg_url: str,  # noqa: F811
) -> None:
    h = poolmgr_run
    h.live(pg_url)
    other = write_ca(h.tmp / "ca-next", cn="Loom pod CA next")
    h.mp.setenv(VAR, str(write_bundle(h.tmp / "ca-bundle.crt", other.ca)))
    try:
        code: object = h.main("run")
    except Exception as e:  # a refusal may surface as the exception itself
        code = f"raised {type(e).__name__}"
    assert code not in (0, None), "the manager started with a bundle that lacks its signer"
    assert h.constructed == [], "the manager was built before the bundle was checked"
