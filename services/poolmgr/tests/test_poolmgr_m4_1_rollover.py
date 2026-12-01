"""M4-1 T4: a pod CA rollover end to end with no request failing for a trust reason
(docs/m4-1-ca-rollover-spec.md, "Rollover sequence", "Why no request fails for trust").

The parties are real where trust is decided:
- pods: `poolmgr_fakes`' fake serving pods, each a real `loom-podproxy` (mTLS with the
  files the manager delivered over the fake SSH, reloaded as on SIGHUP);
- the manager: a real `PoolManager` on the fakes; a deploy's recreate is `stop()` plus
  `start()` of a new manager with a new `Pki` (new CA files, in a directory of their own)
  over the same fakes. Pods survive a stop (`test_poolmgr_mgr_restart.py`), so what the
  new manager does to them is adoption;
- the gateway: its real `TlsSource` (`loom_gateway.routing`), reading the bundle file the
  test writes (as `loom-deploy` renders `pod-ca.crt`) and the `loom-gateway.pem` the
  manager writes into its gateway certificate directory, with a check interval of 1 ms
  so it reloads on the next request after a file changed. Requests are `GET /health`
  through each live pod's proxy with the pod's current token, each on a new connection
  made with the gateway's current TLS context.

Each step, in the order a deploy runs it: the gateway's bundle file changes (render plus
hot reload) and requests go to every pod; the old manager, still running, creates one pod
and renews the certificates of the others (pods it handles between render and its
recreate); requests again; the manager restarts with the step's files (signer, bundle,
client certificate); requests with the gateway's context as it was (before it sees a new
client certificate); then, once the gateway has reloaded, requests again. Every request,
through every step, must answer 200: a TLS failure or any other status is recorded with
its step and the pod.

The A/B states (spec table): 0 normal (A, {A}); 1 add (A, {A,B}); 2 switch (B, {A,B});
3 drop (B, {B}); and the rollbacks 2->1 (A, {A,B}) and 1->0 (A, {A}). After the switch
the new manager's own health checks pass on every pod; after the drop a pod refuses a
client certificate from the dropped CA. Both CAs have the same common name (a `secrets
init` CA and an M3 `new-ca` CA do): leaf certificates name their issuer by key id.

Time is the fake clock; the gateway's reload is awaited by its context's version, not by
sleeping. Linux only: the manager writes the gateway's certificate with POSIX calls.
"""

from __future__ import annotations

import os
import ssl
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    bring_up,
    env_fixture,  # noqa: F401
    proxy_get,
    serving_config,
    tick,
    unique_model_id,
    wait_until,
)
from poolmgr_m3_kit import CaFiles, check_gateway_cert, write_ca
from poolmgr_m4_1_kit import bundle_bytes, pem_ders, write_bundle

from loom_gateway.routing import TlsSource
from loom_gateway.settings import GatewaySettings
from loom_platform.serving import ServingConfig
from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr.manager import PoolManager
from loom_poolmgr.pki import GATEWAY_CERT_FILE, Pki

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.redis,
    pytest.mark.skipif(sys.platform == "win32", reason="the manager's gateway file is POSIX"),
]

# One-day pod certificates renewed 60 s after each issue: `renew()` moves the clock past
# that, so the old manager renews every ready pod's certificate.
RENEW = {"server_cert_days": 1, "server_cert_renew_before_s": 86400 - 60}
RENEW_DUE_S = 90
# The gateway's check interval (seconds): it reloads on the next request after a change.
CHECK_S = 0.001


@dataclass
class State:
    name: str
    signer: CaFiles
    bundle: tuple[CaFiles, ...]  # the manager's (and the pods') trust bundle
    gateway: tuple[CaFiles, ...]  # the gateway's LOOM_POD_CA_CERT


@dataclass
class Rollover:
    env: FakeServing
    a: CaFiles
    b: CaFiles
    models: list[str]
    gw_dir: Path
    gw_bundle: Path
    manager: PoolManager | None = None
    source: TlsSource | None = None
    state: State | None = None
    generation: int = 0
    failures: list[str] = field(default_factory=list)
    requests: int = 0
    unused: list[str] = field(default_factory=list)  # models with no pod yet

    # ------------------------------------------------------------ files

    def write_gateway_bundle(self, cas: Sequence[CaFiles]) -> None:
        """Render the gateway's `pod-ca.crt` (renamed into place, as `loom-deploy` writes)."""
        tmp = self.gw_bundle.with_name(".pod-ca.crt.tmp")
        tmp.write_bytes(bundle_bytes(*(c.ca for c in cas)))
        os.replace(tmp, self.gw_bundle)

    def manager_pki(self, state: State) -> tuple[Pki, Path]:
        """The step's CA files for the manager, in a directory of their own (the old
        manager keeps what it loaded)."""
        self.generation += 1
        d = self.env.root / f"poolmgr-{self.generation}"
        bundle = write_bundle(d / "ca-bundle.crt", *(c.ca for c in state.bundle))
        s = state.signer
        pki = Pki.load(s.ca_cert, s.ca_key, s.client_cert, s.client_key, ca_bundle=bundle)
        return pki, bundle

    @property
    def gateway_pem(self) -> Path:
        return self.gw_dir / GATEWAY_CERT_FILE

    def pem_identity(self) -> tuple[int, int] | None:
        try:
            st = self.gateway_pem.stat()
        except FileNotFoundError:
            return None
        return (st.st_ino, st.st_mtime_ns)

    # ------------------------------------------------------------ the gateway

    def tls(self) -> TlsSource:
        if self.source is None:
            settings = GatewaySettings(
                gateway_client_cert=str(self.gateway_pem),
                gateway_client_key=str(self.gateway_pem),
                pod_ca_cert=str(self.gw_bundle),
                gateway_cert_check_s=CHECK_S,
            )
            self.source = TlsSource(settings)
        return self.source

    async def gateway_reloads(self, before: int) -> None:
        """Wait until the gateway has built a new context (version past `before`)."""
        source = self.tls()

        def reloaded() -> bool:
            source.refresh()
            return source.state[0] > before and source.state[1] is not None

        await wait_until(reloaded, timeout_s=10)

    async def send(self, label: str, *, refresh: bool = True) -> None:
        """`GET /health` to every live pod through the gateway's current context."""
        source = self.tls()
        if refresh:
            source.refresh()
        ctx = source.state[1]
        pods = self.env.pods.live()
        assert pods, f"{label}: no live pod"
        if ctx is None:
            self.failures.append(f"{label}: the gateway has no TLS context")
            return
        for pod in pods:
            self.requests += 1
            try:
                async with httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as c:
                    r = await proxy_get(c, pod.replica(), "/health")
            except httpx.TransportError as e:
                self.failures.append(f"{label}: {pod.pod_id}: {type(e).__name__}: {e}")
                continue
            if r.status_code != 200:
                self.failures.append(f"{label}: {pod.pod_id}: HTTP {r.status_code} {r.text}")

    def check(self, label: str) -> None:
        assert not self.failures, f"{label}: requests failed:\n" + "\n".join(self.failures)

    # ------------------------------------------------------------ the manager

    def config(self) -> ServingConfig:
        return serving_config(self.models, lifecycle=RENEW)

    async def start(self, state: State) -> None:
        pki, _ = self.manager_pki(state)
        self.env.pki = pki
        self.manager = self.env.manager(self.config(), gateway_cert_dir=self.gw_dir)
        await self.manager.start()
        self.state = state

    async def create_one(self) -> FakePod:
        assert self.manager is not None
        model = self.unused.pop(0)
        return await bring_up(self.env, self.manager, model)

    async def renew(self) -> list[FakePod]:
        """Move the clock past every pod's renewal time; the running manager renews."""
        assert self.manager is not None
        before = {p.pod_id: len(p.payloads) for p in self.env.pods.live()}
        await tick(self.manager, self.env.clock, advance=RENEW_DUE_S)
        renewed = [p for p in self.env.pods.live() if len(p.payloads) > before.get(p.pod_id, 0)]
        assert renewed, "the running manager renewed no certificate"
        return renewed

    # ------------------------------------------------------------ one step

    async def begin(self, state: State) -> None:
        """Step 0: the gateway's bundle, a manager, one pod, the gateway's TLS context."""
        self.write_gateway_bundle(state.gateway)
        await self.start(state)
        check_gateway_cert(self.gateway_pem, state.signer.ca.cert)
        pod = await self.create_one()
        self.assert_delivered(pod, state, "step 0")
        await self.gateway_reloads(-1)
        await self.send("step 0")
        self.check("step 0")

    async def step(self, new: State) -> None:
        old = self.state
        assert old is not None and self.manager is not None
        # Render: the gateway hot-reloads its new bundle.
        version = self.tls().state[0]
        self.write_gateway_bundle(new.gateway)
        await self.gateway_reloads(version)
        await self.send(f"{new.name}: after render")
        # The old manager still runs: a new pod, renewals, with what it loaded.
        pod = await self.create_one()
        self.assert_delivered(pod, old, f"{new.name}: a pod the old manager created")
        for p in await self.renew():
            self.assert_delivered(p, old, f"{new.name}: a renewal by the old manager")
        await self.send(f"{new.name}: old manager's pods")
        # The recreate: adoption re-keys every pod with the new files.
        version = self.tls().state[0]
        pem_before = self.pem_identity()
        await self.manager.stop()
        await self.start(new)
        for p in self.env.pods.live():
            assert p.bootstraps[-1] == "reloaded", (new.name, p.pod_id, p.bootstraps)
            self.assert_delivered(p, new, f"{new.name}: adoption")
        for model in {p.model for p in self.env.pods.live()}:
            assert (await self.env.pool(model)).routable, (new.name, model)
        await self.send(f"{new.name}: after the restart, before the gateway reloads", refresh=False)
        check_gateway_cert(self.gateway_pem, new.signer.ca.cert)
        if self.pem_identity() != pem_before:
            await self.gateway_reloads(version)
        await self.send(f"{new.name}: after the restart")
        self.check(new.name)

    def assert_delivered(self, pod: FakePod, state: State, label: str) -> None:
        """The pod's last payload: `ca.crt` the state's bundle, the server certificate
        from the state's signer."""
        payload = pod.payloads[-1]
        want = sorted(pem_ders(bundle_bytes(*(c.ca for c in state.bundle))))
        assert sorted(pem_ders(payload["ca.crt"])) == want, f"{label}: {pod.pod_id}: ca.crt"
        server = x509.load_pem_x509_certificate(payload["server.crt"])
        server.verify_directly_issued_by(state.signer.ca.cert)

    async def health_checks_pass(self, label: str) -> None:
        """A few reconcile ticks (past `proxy_health_failures` health checks): every pod
        stays ready and routable."""
        assert self.manager is not None
        pods = self.env.pods.live()
        ids = {p.pod_id for p in pods}
        for _ in range(5):
            await tick(self.manager, self.env.clock, advance=5)
        assert {p.pod_id for p in self.env.pods.live()} == ids, f"{label}: pods were replaced"
        rows = {row["pod_id"]: row["state"] for row in await self.env.rows()}
        for pod_id in ids:
            assert rows.get(pod_id) == "ready", (label, pod_id, rows.get(pod_id))
        for model in {p.model for p in pods}:
            pool = await self.env.pool(model)
            assert pool.routable and len(pool.replicas) == 1, (label, model, pool)

    async def refused(self, client: CaFiles, server_ca: CaFiles) -> None:
        """A client certificate from `client`'s CA is refused by every pod (TLS)."""
        for pod in self.env.pods.live():
            ctx = ssl.create_default_context(cafile=str(server_ca.ca_cert))
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.load_cert_chain(str(client.client_cert), str(client.client_key))
            with pytest.raises(httpx.TransportError):
                async with httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as c:
                    await proxy_get(c, pod.replica(), "/health")

    async def accepted(self, client: CaFiles, server_ca: CaFiles) -> None:
        for pod in self.env.pods.live():
            ctx = ssl.create_default_context(cafile=str(server_ca.ca_cert))
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.load_cert_chain(str(client.client_cert), str(client.client_key))
            async with httpx.AsyncClient(verify=ctx, timeout=10, trust_env=False) as c:
                r = await proxy_get(c, pod.replica(), "/health")
            assert r.status_code == 200, (pod.pod_id, r.status_code)


def rollover(env: FakeServing, n_models: int) -> Rollover:
    a = write_ca(env.root / "ca-a", cn="Loom pod CA", now=env.clock())
    b = write_ca(env.root / "ca-b", cn="Loom pod CA", now=env.clock())
    gw_dir = env.root / "gateway-cert"
    gw_dir.mkdir()
    gw_bundle = env.root / "gateway" / "pod-ca.crt"
    gw_bundle.parent.mkdir()
    models = [unique_model_id() for _ in range(n_models)]
    return Rollover(env, a, b, models, gw_dir, gw_bundle, unused=list(models))


def states(r: Rollover) -> dict[str, State]:
    a, b = r.a, r.b
    return {
        "0": State("step 0 (normal)", a, (a,), (a,)),
        "1": State("step 1 (add)", a, (a, b), (a, b)),
        "2": State("step 2 (switch)", b, (a, b), (a, b)),
        "3": State("step 3 (drop)", b, (b,), (b,)),
        "2->1": State("rollback 2->1", a, (a, b), (a, b)),
        "1->0": State("rollback 1->0", a, (a,), (a,)),
    }


async def test_steps_0_to_3_without_a_trust_failure(env: FakeServing) -> None:
    r = rollover(env, n_models=4)
    s = states(r)
    await r.begin(s["0"])
    await r.step(s["1"])
    await r.step(s["2"])
    await r.health_checks_pass("after the switch")
    await r.send("after the switch's health checks")
    await r.step(s["3"])
    r.check("the whole rollover")
    assert r.requests >= 20, r.requests
    await r.refused(client=r.a, server_ca=r.b)
    await r.accepted(client=r.b, server_ca=r.b)


async def test_rollbacks_2_to_1_and_1_to_0_without_a_trust_failure(env: FakeServing) -> None:
    r = rollover(env, n_models=5)
    s = states(r)
    await r.begin(s["0"])
    await r.step(s["1"])
    await r.step(s["2"])
    await r.step(s["2->1"])
    await r.health_checks_pass("after the rollback to step 1")
    await r.step(s["1->0"])
    r.check("the whole rollback")
    await r.refused(client=r.b, server_ca=r.a)
    await r.accepted(client=r.a, server_ca=r.a)
