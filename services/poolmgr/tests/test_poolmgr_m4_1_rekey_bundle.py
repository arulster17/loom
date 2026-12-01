"""M4-1 T3: the pod's `ca.crt` is the manager's trust bundle (docs/m4-1-ca-rollover-spec.md,
"The new setting"; contracts §9).

The payload member `ca.crt` (`loom_poolmgr.bootstrap`, the pod proxy's `--client-ca`) is
the bundle's bytes, not the signer alone, on every path that delivers a payload: the
first bootstrap, the certificate renewal, the admin `rekey` and adoption after a restart
(all go through the manager's re-key). Without a bundle it stays the signing CA, as in M3.

The proxy loads it: once a pod has `ca.crt` = {A,B}, a client certificate from B (a CA
that never signed anything for this pod) is accepted. Pods are `poolmgr_fakes`' fake
serving pods (a real `loom-podproxy` with the delivered files); time is the fake clock.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import httpx
import pytest
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    proxy_get,
    serving_config,
    tick,
    unique_model_id,
)
from poolmgr_m3_kit import CaFiles, write_ca
from poolmgr_m4_1_kit import write_bundle

from loom_platform.serving import ServingConfig
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.pki import Pki

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

# One-day certificates renewed once less than a day minus 60 s is left: due 60 s after
# each issue (as test_poolmgr_mgr_certs.py's renewal test).
RENEW = {"server_cert_days": 1, "server_cert_renew_before_s": 86400 - 60}


def setup_cas(env: FakeServing) -> tuple[CaFiles, CaFiles, Path]:
    a = write_ca(env.root / "ca-a", cn="Loom pod CA", now=env.clock())
    b = write_ca(env.root / "ca-b", cn="Loom pod CA", now=env.clock())
    bundle = write_bundle(env.root / "pm" / "ca-bundle.crt", a.ca, b.ca)
    env.pki = Pki.load(
        a.ca_cert,
        a.ca_key,
        a.client_cert,
        a.client_key,
        ca_bundle=bundle,
    )
    return a, b, bundle


def config_for(model: str) -> ServingConfig:
    return serving_config([model], lifecycle=RENEW)


def ca_crt(pod: FakePod) -> bytes:
    return pod.payloads[-1]["ca.crt"]


async def b_client_is_accepted(env: FakeServing, b: CaFiles, pod: FakePod) -> None:
    """A client certificate from B, verifying the pod's server certificate (from A)."""
    ctx = ssl.create_default_context(cafile=str(env.root / "pm" / "ca-bundle.crt"))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(b.client_cert), str(b.client_key))
    async with httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as client:
        r = await proxy_get(client, pod.replica(), "/health")
    assert r.status_code == 200, r.text


async def test_bootstrap_delivers_the_bundle(env: FakeServing) -> None:
    _, b, bundle = setup_cas(env)
    model = unique_model_id()
    manager = env.manager(config_for(model))
    await manager.start()
    pod = await bring_up(env, manager, model)
    assert pod.bootstraps == ["started"], pod.bootstraps
    assert ca_crt(pod) == bundle.read_bytes(), "the first bootstrap sent another ca.crt"
    await b_client_is_accepted(env, b, pod)


async def test_renewal_delivers_the_bundle(env: FakeServing) -> None:
    _, b, bundle = setup_cas(env)
    model = unique_model_id()
    manager = env.manager(config_for(model))
    await manager.start()
    pod = await bring_up(env, manager, model)
    await tick(manager, env.clock, advance=90)
    assert pod.bootstraps[-1] == "reloaded", f"no renewal: {pod.bootstraps}"
    assert ca_crt(pod) == bundle.read_bytes(), "the renewal sent another ca.crt"
    await b_client_is_accepted(env, b, pod)


async def test_admin_rekey_delivers_the_bundle(env: FakeServing) -> None:
    _, b, bundle = setup_cas(env)
    model = unique_model_id()
    manager = env.manager(serving_config([model]))  # 7-day certificates: no renewal due
    await manager.start()
    pod = await bring_up(env, manager, model)
    await env.admin({"op": "rekey"})
    for _ in range(3):
        await tick(manager, env.clock, advance=1)
        if pod.bootstraps[-1] == "reloaded":
            break
    assert pod.bootstraps == ["started", "reloaded"], pod.bootstraps
    assert ca_crt(pod) == bundle.read_bytes(), "the admin rekey sent another ca.crt"
    await b_client_is_accepted(env, b, pod)


async def test_adoption_delivers_the_bundle(env: FakeServing) -> None:
    """A manager restarted with a bundle re-keys a pod the previous one (no bundle, M3's
    files) bootstrapped: the pod's `ca.crt` becomes the bundle."""
    a, b, bundle = setup_cas(env)
    model = unique_model_id()
    config = serving_config([model])
    env.pki = Pki.load(a.ca_cert, a.ca_key, a.client_cert, a.client_key)
    first = env.manager(config)
    await first.start()
    pod = await bring_up(env, first, model)
    assert ca_crt(pod) == a.ca.cert_pem(), "without a bundle ca.crt is the signer (M3)"
    await first.stop()

    env.pki = Pki.load(
        a.ca_cert,
        a.ca_key,
        a.client_cert,
        a.client_key,
        ca_bundle=bundle,
    )
    second = env.manager(config)
    await second.start()
    assert pod.bootstraps[-1] == "reloaded", pod.bootstraps
    assert ca_crt(pod) == bundle.read_bytes(), "adoption sent another ca.crt"
    assert (await env.pool(model)).routable
    await b_client_is_accepted(env, b, pod)


async def test_without_a_bundle_ca_crt_is_the_signer(env: FakeServing) -> None:
    """M3's behaviour, kept when `LOOM_POOLMGR_CA_BUNDLE` is unset."""
    a = write_ca(env.root / "ca-a", now=env.clock())
    env.pki = Pki.load(a.ca_cert, a.ca_key, a.client_cert, a.client_key)
    model = unique_model_id()
    manager = env.manager(config_for(model))
    await manager.start()
    pod = await bring_up(env, manager, model)
    assert ca_crt(pod) == a.ca.cert_pem()
    await tick(manager, env.clock, advance=90)
    assert pod.bootstraps[-1] == "reloaded", pod.bootstraps
    assert ca_crt(pod) == a.ca.cert_pem()
