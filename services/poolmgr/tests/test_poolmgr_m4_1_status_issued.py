"""M4-1 T9: what the operator reads during a rollover (docs/m4-1-ca-rollover-spec.md, "The
new setting", "Gates").

- `loom-poolmgr status`: each ready pod's certificate line also says when it was issued
  (`issued <time>Z`: notBefore plus `pki.BACKDATE`), so the gates can check that every pod
  was re-keyed after the new manager started; a line names the trust bundle
  (`trust bundle: 2 CAs, rollover in progress` while it holds more than the signer).
- `loom-poolmgr new-ca` names the CA `Loom pod CA <YYYY-MM-DD>` (UTC), so `status` tells
  the old and the new CA apart.

`status` runs as from a shell (`cli.main` in a thread) against the test's database and
Redis while a manager on `poolmgr_fakes` runs, as `test_poolmgr_m3_status_issuer.py` does.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.x509.oid import NameOID
from poolmgr_fakes import (
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    serving_config,
    unique_model_id,
)
from poolmgr_m3_kit import (  # noqa: F401
    CaFiles,
    PoolmgrRun,
    model_keys_fixture,
    poolmgr_run_fixture,
    write_ca,
)
from poolmgr_m4_1_kit import write_bundle

from loom_platform.serving import ServingConfig
from loom_platform.testing import DEFAULT_REDIS, REDIS_ENV, pg_url, redis_client  # noqa: F401
from loom_poolmgr import cli
from loom_poolmgr.pki import BACKDATE, Pki


def cli_exit(*argv: str) -> int | str | None:
    try:
        cli.main(list(argv))
    except SystemExit as e:
        return e.code
    return 0


def status_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: ServingConfig,
    database_url: str,
    ca: CaFiles,
    bundle: Path | None,
) -> None:
    for var in list(os.environ):
        if var.startswith("LOOM_POOLMGR_") or var == "LOOM_SERVING_YAML":
            monkeypatch.delenv(var, raising=False)
    path = tmp_path / "serving.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    monkeypatch.setenv("LOOM_POOLMGR_SERVING_YAML", str(path))
    monkeypatch.setenv("LOOM_ENV", "dev")
    monkeypatch.setenv("LOOM_DATABASE_URL", database_url)
    monkeypatch.setenv("LOOM_REDIS_URL", os.environ.get(REDIS_ENV) or DEFAULT_REDIS)
    monkeypatch.setenv("LOOM_POOLMGR_CA_CERT", str(ca.ca_cert))
    monkeypatch.setenv("LOOM_POOLMGR_CA_KEY", str(ca.ca_key))
    monkeypatch.setenv("LOOM_POOLMGR_CLIENT_CERT", str(ca.client_cert))
    monkeypatch.setenv("LOOM_POOLMGR_CLIENT_KEY", str(ca.client_key))
    if bundle is not None:
        monkeypatch.setenv("LOOM_POOLMGR_CA_BUNDLE", str(bundle))


def issued_at(pem: bytes) -> dt.datetime:
    return x509.load_pem_x509_certificate(pem).not_valid_before_utc + BACKDATE


async def run_status(
    env: FakeServing,
    model_keys: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    with_next: bool,
) -> tuple[str, list[dt.datetime], list[str]]:
    """A manager (signer A, bundle {A,B} or {A}) with two ready pods; `status`'s output,
    each pod's issue time, the pod ids."""
    a = write_ca(env.root / "ca-a", cn="Loom pod CA 2026-01-01", now=env.clock())
    b = write_ca(env.root / "ca-b", cn="Loom pod CA 2026-11-30", now=env.clock())
    bundle = write_bundle(env.root / "ca-bundle.crt", a.ca, *([b.ca] if with_next else []))
    env.pki = Pki.load(a.ca_cert, a.ca_key, a.client_cert, a.client_key, ca_bundle=bundle)
    m1, m2 = unique_model_id(), unique_model_id()
    model_keys += [m1, m2]
    config = serving_config([m1, m2])
    manager = env.manager(config)
    await manager.start()
    pods = [await bring_up(env, manager, m1), await bring_up(env, manager, m2)]
    status_env(monkeypatch, tmp_path, config, env.database_url, a, bundle)
    capsys.readouterr()
    code = await asyncio.to_thread(cli_exit, "status")
    out = capsys.readouterr().out
    assert code in (0, None), f"loom-poolmgr status exited {code}\n{out}"
    times = [issued_at(p.payloads[-1]["server.crt"]) for p in pods]
    return out, times, [p.pod_id for p in pods]


def issued_pattern(when: dt.datetime) -> re.Pattern[str]:
    return re.compile(rf"issued {when:%Y-%m-%d}[ T]{when:%H:%M}(:\d\d(\.\d+)?)?Z")


@pytest.mark.postgres
@pytest.mark.redis
async def test_status_shows_when_each_pods_certificate_was_issued(
    env: FakeServing,
    model_keys: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, times, ids = await run_status(
        env, model_keys, monkeypatch, tmp_path, capsys, with_next=False
    )
    lines = out.splitlines()
    for pod_id, when in zip(ids, times, strict=True):
        start = next(i for i, line in enumerate(lines) if pod_id in line)
        part = "\n".join(lines[start : start + 3])
        assert issued_pattern(when).search(part), (
            f"no `issued {when:%Y-%m-%d %H:%M}Z` for {pod_id}:\n{part}\n--- whole output\n{out}"
        )
    assert "rollover in progress" not in out, out


@pytest.mark.postgres
@pytest.mark.redis
async def test_status_names_the_trust_bundle_during_a_rollover(
    env: FakeServing,
    model_keys: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, _, _ = await run_status(env, model_keys, monkeypatch, tmp_path, capsys, with_next=True)
    lines = [line for line in out.splitlines() if "trust bundle" in line]
    assert lines, f"no trust bundle line:\n{out}"
    assert any("2 CAs" in line and "rollover in progress" in line for line in lines), lines


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_new_ca_names_the_ca_with_its_date(poolmgr_run: PoolmgrRun, env_name: str) -> None:
    h = poolmgr_run
    if env_name == "prod":
        h.prod()
    days = {f"{dt.datetime.now(dt.UTC):%Y-%m-%d}"}
    out = h.tmp / "new"
    assert h.main("new-ca", "--out", str(out)) in (0, None)
    days.add(f"{dt.datetime.now(dt.UTC):%Y-%m-%d}")
    cas = []
    for p in out.rglob("*"):
        if not p.is_file() or b"BEGIN CERTIFICATE" not in p.read_bytes():
            continue
        cert = x509.load_pem_x509_certificate(p.read_bytes())
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        if bc.ca:
            cas.append(cert)
    assert len(cas) == 1, cas
    (cn,) = cas[0].subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    assert cn.value in {f"Loom pod CA {d}" for d in days}, cn.value
