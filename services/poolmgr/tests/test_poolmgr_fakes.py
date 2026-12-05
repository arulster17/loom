"""The fakes the manager tests stand on (poolmgr_fakes; docs/phase1-m2-spec.md §13: "pods
whose proxy is a real loom-podproxy in front of the mock engine on localhost (real mTLS,
real /metrics)"), driven by hand through the pod exec protocol of loom_poolmgr.bootstrap.

These pass without the manager: a manager test that fails then fails on the manager.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest
from poolmgr_fakes import (
    FakeClock,
    FakeServingExec,
    FakeServingRunpod,
    ProxyStream,
    make_bundle,
    metric_value,
    proxy_client,
    proxy_complete,
    proxy_get,
    unique_model_id,
)
from poolmgr_faults import RunpodFaults

from loom_bench.providers import runpod_contract as contract
from loom_bench.providers.runpod_contract import ContractError
from loom_bench.providers.runpod_fake import REST, real_pod, rest_path
from loom_bench.providers.runpod_ssh import RemoteCommandError, SshTarget, run_detached
from loom_poolmgr import scripts
from loom_poolmgr.bootstrap import (
    CTL_ROOT,
    ENGINE_UID,
    LEASE_FILE,
    LOOPBACK_ALLOW,
    PROXY_DIR,
    PROXY_UID,
    PROXY_VENV,
    SSH_PROBE,
    UPSTREAM,
    PodSecrets,
    ProxyBundle,
    bootstrap_stdin,
    payload_files,
)
from loom_poolmgr.pki import Pki


def bootstrap_script(bundle: ProxyBundle) -> str:
    return scripts.render(
        "serve_bootstrap",
        PROXY_DIR=PROXY_DIR,
        PROXY_VENV=PROXY_VENV,
        PROXY_PORT=8443,
        UPSTREAM=UPSTREAM,
        BUNDLE_SHA256=bundle.sha256,
        PROXY_UID=PROXY_UID,
        ENGINE_UID=ENGINE_UID,
    )


def engine_script(served: str) -> str:
    values: dict[str, scripts.ScriptValue] = {
        name: "x" for name in scripts.required_vars("serve_engine")
    }
    values.update(SERVED_MODEL=served, ENGINE_STALL_S=60, ENGINE_CMD=["vllm", "serve"])
    return scripts.render("serve_engine", **values)


def lease_script(epoch: int) -> str:
    return scripts.render("serve_lease", LEASE_FILE=LEASE_FILE, LEASE_EPOCH=epoch)


def pod_secrets(pki: Pki, pod_id: str) -> PodSecrets:
    issued = pki.ca.issue_server(pod_id, days=1)
    return PodSecrets(
        server_cert=issued.cert_pem(),
        server_key=issued.key_pem(),
        ca_cert=pki.ca.cert_pem(),
        token=secrets.token_urlsafe(24),
        allow=LOOPBACK_ALLOW,
    )


def serving_body(model: str, **kw: Any) -> dict[str, Any]:
    """A v2 create body shaped like the pool manager's (docs/runpod-v2-migration-spec.md
    §4.2), written out here so these tests do not depend on `RunpodServing.pod_body`."""
    body: dict[str, Any] = {
        "name": f"loom-serve-{model}-1790000000-abcdef",
        "image": "vllm/vllm-openai@sha256:" + "0" * 64,
        "cloud": "SECURE",
        "gpu": {"id": "NVIDIA L40S", "count": 1, "minCudaVersion": "13.0"},
        "disk": 40,
        "ports": ["22/tcp", "8443/tcp"],
        "entrypoint": ["bash", "-c"],
        "cmd": ["echo serve"],
        "env": {"LOOM_MANAGED": "true", "LOOM_ROLE": "serving", "LOOM_MODEL": model},
        "dataCenterIds": ["US-TX-3", "US-TX-4"],
    }
    body.update(kw)
    return body


def mapped(pod: dict[str, Any]) -> dict[int, tuple[str, int]]:
    """private port -> (ip, public port) from a v2 pod's `runtime.ports`."""
    return {
        e["private"]: (e["ip"], e["public"])
        for e in (pod.get("runtime") or {}).get("ports") or []
        if e.get("type") == "tcp" and isinstance(e.get("public"), int)
    }


class Pod:
    """One fake pod created through the fake RunPod API, plus how to reach it."""

    def __init__(self, tmp_path: Path) -> None:
        self.clock = FakeClock()
        self.exec = FakeServingExec(tmp_path / "pods", clock=self.clock)
        self.runpod = FakeServingRunpod(self.exec, clock=self.clock)
        self.api = self.runpod.api(user_agent="loom-poolmgr")
        self.pki = Pki.generate(tmp_path / "pki")
        self.bundle = make_bundle()
        self.model = unique_model_id()

    async def create(self) -> tuple[str, SshTarget]:
        created = await asyncio.to_thread(self.api.create_pod, serving_body(self.model))
        assert created["status"] == "PROVISIONING"
        pod = await asyncio.to_thread(self.api.get_pod, created["id"])
        assert pod is not None
        ports = mapped(pod)
        assert set(ports) == {22, 8443}
        assert {ip for ip, _ in ports.values()} == {"127.0.0.1"}
        target = SshTarget(
            host="127.0.0.1",
            port=ports[22][1],
            key_path=Path("/nonexistent"),
            known_hosts=Path("/nonexistent"),
        )
        return created["id"], target

    async def bootstrap(self, target: SshTarget, s: PodSecrets) -> str:
        res = await self.exec.run(
            target,
            bootstrap_stdin(bootstrap_script(self.bundle), payload_files(s, self.bundle)),
            timeout_s=60,
        )
        assert res.returncode == 0, res.stderr
        return res.stdout

    async def engine(self, target: SshTarget, *, timeout_s: float = 20) -> str:
        async def check_host() -> None:
            return None

        return await run_detached(
            self.exec,
            target,
            engine_script(self.model),
            what="serve_engine",
            timeout_s=timeout_s,
            poll_s=0.01,
            check_host=check_host,
            ctl_root=CTL_ROOT,
            sleep=asyncio.sleep,
        )

    async def aclose(self) -> None:
        self.api.close()
        await self.exec.aclose()


@pytest.fixture
async def pod(tmp_path: Path):
    p = Pod(tmp_path)
    try:
        yield p
    finally:
        await p.aclose()
    assert not p.exec.protocol_errors, p.exec.protocol_errors


async def test_bootstrap_engine_and_mtls(pod: Pod) -> None:
    pod_id, target = await pod.create()
    assert (await pod.exec.run(target, SSH_PROBE, timeout_s=5)).stdout == "loom-online\n"
    s = pod_secrets(pod.pki, pod_id)
    assert (await pod.bootstrap(target, s)).startswith("loom-proxy started ")
    out = await pod.engine(target)
    assert "loom-stage first_token" in out
    assert "loom-sys engine_isolation ok" in out

    fake = pod.exec.pod(pod_id)
    async with proxy_client(pod.pki) as client:
        replica = fake.replica()
        assert (await proxy_get(client, replica, "/health")).status_code == 200
        assert (await proxy_get(client, replica, "/health", token="wrong")).status_code == 403
        r = await proxy_complete(client, replica, pod.model)
        assert r.status_code == 200, r.text
        metrics = (await proxy_get(client, replica, "/metrics")).text
        assert metric_value(metrics, "vllm:generation_tokens_total") >= 1


async def test_reload_keeps_open_streams_and_swaps_token_and_cert(pod: Pod) -> None:
    pod_id, target = await pod.create()
    first = pod_secrets(pod.pki, pod_id)
    await pod.bootstrap(target, first)
    await pod.engine(target)
    fake = pod.exec.pod(pod_id)
    async with proxy_client(pod.pki) as client:
        old = fake.replica()
        stream = await ProxyStream(client, old, pod.model, max_tokens=60).start()
        second = pod_secrets(pod.pki, pod_id)
        assert (await pod.bootstrap(target, second)).startswith("loom-proxy reloaded ")
        result = await stream.finish()
        assert result.complete and result.completion_tokens == 60, result
        assert (await proxy_get(client, old, "/health")).status_code == 403
        assert (await proxy_get(client, fake.replica(second.token), "/health")).status_code == 200


async def test_bad_bundle_is_refused(pod: Pod) -> None:
    pod_id, target = await pod.create()
    s = pod_secrets(pod.pki, pod_id)
    other = ProxyBundle(b"other", hashlib.sha256(b"other").hexdigest())
    files = payload_files(s, other)
    res = await pod.exec.run(
        target, bootstrap_stdin(bootstrap_script(pod.bundle), files), timeout_s=60
    )
    assert res.returncode == 1
    assert pod.exec.pod(pod_id).proxy is None


async def test_lease_offline_hang_and_terminate(pod: Pod) -> None:
    pod.exec.behaviour.offline_probes = 2
    pod.exec.behaviour.engine = "hang"
    pod_id, target = await pod.create()
    probes = [(await pod.exec.run(target, SSH_PROBE, timeout_s=5)).returncode for _ in range(3)]
    assert probes == [255, 255, 0]
    res = await pod.exec.run(target, lease_script(1790000600), timeout_s=5)
    assert (res.returncode, res.stdout) == (0, "loom-lease 1790000600\n")
    assert pod.exec.pod(pod_id).lease_epoch == 1790000600

    await pod.bootstrap(target, pod_secrets(pod.pki, pod_id))
    with pytest.raises(RemoteCommandError):
        await pod.engine(target, timeout_s=0.3)
    task = asyncio.ensure_future(pod.engine(target))
    await asyncio.sleep(0.2)
    assert not task.done()
    pod.exec.release_engine(pod_id)
    assert "first_token" in await asyncio.wait_for(task, 20)

    await asyncio.to_thread(pod.api.terminate_pod, pod_id)
    assert pod_id in pod.runpod.terminated
    await asyncio.sleep(0.2)
    assert (await pod.exec.run(target, SSH_PROBE, timeout_s=5)).returncode == 255
    async with proxy_client(pod.pki) as client:
        with pytest.raises(Exception):  # noqa: B017 - connection refused, any transport error
            await proxy_get(client, pod.exec.pod(pod_id).replica(), "/health")


async def test_engine_fault_injection(pod: Pod) -> None:
    pod_id, target = await pod.create()
    await pod.bootstrap(target, pod_secrets(pod.pki, pod_id))
    await pod.engine(target)
    fake = pod.exec.pod(pod_id)
    assert fake.engine is not None
    async with proxy_client(pod.pki) as client:
        replica = fake.replica()
        fake.engine.set_healthy(False)
        assert (await proxy_get(client, replica, "/health")).status_code == 503
        fake.engine.set_healthy(True)
        assert (await proxy_get(client, replica, "/health")).status_code == 200

        stream = await ProxyStream(client, replica, pod.model, max_tokens=500).start()
        fake.engine.stall()
        await asyncio.sleep(0.1)
        first = (await proxy_get(client, replica, "/metrics")).text
        await asyncio.sleep(0.3)
        second = (await proxy_get(client, replica, "/metrics")).text
        assert metric_value(second, "vllm:num_requests_running") >= 1
        assert metric_value(first, "vllm:generation_tokens_total") == metric_value(
            second, "vllm:generation_tokens_total"
        )
        fake.engine.kill()
        result = await stream.finish()
        assert not result.complete
        await asyncio.sleep(0.2)
        assert (await proxy_get(client, replica, "/health")).status_code == 503


async def test_fake_clock_sleep_waits_for_advance() -> None:
    clock = FakeClock(start=1000.0)
    task = asyncio.ensure_future(clock.sleep(10))
    await asyncio.sleep(0.01)
    assert not task.done() and clock.next_deadline() == 1010.0
    clock.advance(9)
    await asyncio.sleep(0.01)
    assert not task.done()
    clock.advance(1)
    await asyncio.wait_for(task, 1)


# --- FakeServingRunpod and RunpodFaults speak RunPod REST v2 -------------------------------
# (docs/runpod-v2-migration-spec.md D14, §6.2): every answer passes FakeRunpod's contract
# check (closed v2 schemas, no v1 keys), and the helpers the manager tests assert with
# (`creates()`, `terminate_requests()`) see real requests, so a negative assertion built on
# them can fail.


@pytest.fixture
def serving(tmp_path: Path) -> FakeServingRunpod:
    clock = FakeClock()
    return FakeServingRunpod(FakeServingExec(tmp_path / "pods", clock=clock), clock=clock)


def http(rp: FakeServingRunpod) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(rp.handle), base_url=REST)


def test_serving_create_list_and_get_are_v2(serving: FakeServingRunpod) -> None:
    model = unique_model_id()
    with http(serving) as c:
        r = c.post("/pods", json=serving_body(model))
        assert r.status_code == 201, r.text
        created = r.json()
        contract.check(created, "PodClosed")
        assert created["status"] == "PROVISIONING" and created["dataCenterId"] == "US-TX-3"
        listed = c.get("/pods", params={"includeClusterPods": "true", "limit": "1000"}).json()
        contract.check(listed, "ListPodsResponseClosed")
        (pod,) = listed["pods"]
        assert pod["status"] == "RUNNING"
        assert pod["runtime"] is None and pod["ssh"]["direct"] is None
        got = c.get(f"/pods/{created['id']}").json()
    contract.check(got, "PodClosed")
    ports = mapped(got)
    assert set(ports) == {22, 8443} and {ip for ip, _ in ports.values()} == {"127.0.0.1"}
    assert got["ssh"]["direct"]["port"] == ports[22][1]
    assert serving.creates() == [serving_body(model)]  # the positive sibling of `== []`
    assert serving.of(model) == [created["id"]]
    assert serving.contract_errors == []


def test_serving_answers_are_shaped_like_a_real_v2_pod(serving: FakeServingRunpod) -> None:
    """The real, redacted GET answer of the 2026-12-04 smoke (`real_pod()`): the serving
    pod's read has its keys and JSON types at every level (its `runtime` with cpu, gpus,
    memory and RunPod's http entry, first by default); the listing and the create answer are it
    without `runtime` and `ssh.direct` (and the create answer without `startedAt`)."""
    real = real_pod()
    unmapped = {**real, "runtime": None, "ssh": {**real["ssh"], "direct": None}}
    with http(serving) as c:
        created = c.post("/pods", json=serving_body(unique_model_id())).json()
        (listed,) = c.get("/pods").json()["pods"]
        got = c.get(f"/pods/{created['id']}").json()
    assert contract.shape_diff(got, real) == []
    assert got["runtime"]["ports"][0]["type"] == "http" and set(mapped(got)) == {22, 8443}
    assert contract.shape_diff(listed, unmapped) == []
    assert contract.shape_diff(created, {**unmapped, "startedAt": None}) == []


def test_a_v1_serving_body_is_refused_and_creates_no_pod(serving: FakeServingRunpod) -> None:
    v1 = {
        "name": "loom-serve-x-1790000000-abcdef",
        "imageName": "vllm/vllm-openai",
        "gpuTypeIds": ["NVIDIA L40S"],
        "gpuCount": 1,
        "dockerStartCmd": ["echo"],
    }
    with http(serving) as c:
        r = c.post("/pods", json=v1)
    assert r.status_code == 422 and r.headers["content-type"] == "application/problem+json"
    assert serving.pods == {} and len(serving.creates()) == 1


def test_mapping_delay_counts_gets_by_id_not_listings(serving: FakeServingRunpod) -> None:
    serving.mapping_delay = 2
    with http(serving) as c:
        pod_id = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        for _ in range(3):
            c.get("/pods")
        assert mapped(c.get(f"/pods/{pod_id}").json()) == {}
        assert set(mapped(c.get(f"/pods/{pod_id}").json())) == {22, 8443}


def test_set_status_is_the_v2_status(serving: FakeServingRunpod) -> None:
    with http(serving) as c:
        pod_id = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        serving.set_status(pod_id, "EXITED")
        got = c.get(f"/pods/{pod_id}").json()
    assert got["status"] == "EXITED" and got["runtime"] is None


def test_terminate_requests_count_rest_deletes_and_graphql(serving: FakeServingRunpod) -> None:
    with http(serving) as c:
        first = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        second = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        assert serving.terminate_requests(first) == 0
        r = c.delete(f"/pods/{first}")
        assert (r.status_code, r.content) == (204, b"")
        r = c.post(
            "https://api.runpod.test/graphql",
            json={
                "query": "mutation T($podId: String!) { podTerminate(input: {podId: $podId}) }",
                "variables": {"podId": second},
            },
        )
        assert r.status_code == 200
    assert serving.terminate_requests(first) == 1 and serving.terminate_requests(second) == 1
    assert serving.terminated == [first, second]
    assert not serving.has(first) and not serving.has(second)


def test_terminate_fails_answers_problem_json(serving: FakeServingRunpod) -> None:
    serving.terminate_fails = True
    with http(serving) as c:
        pod_id = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        r = c.delete(f"/pods/{pod_id}")
        assert r.status_code == 500 and r.headers["content-type"] == "application/problem+json"
        contract.check(r.json(), "ErrorResponseClosed")
    assert serving.has(pod_id) and serving.terminate_requests(pod_id) == 1


def test_an_ambiguous_create_makes_the_pod_and_answers_an_error(
    serving: FakeServingRunpod,
) -> None:
    serving.ambiguous = [502]
    with http(serving) as c:
        r = c.post("/pods", json=serving_body(unique_model_id()))
    assert r.status_code == 502 and r.headers["content-type"] == "application/problem+json"
    assert len(serving.pods) == 1


def test_injected_create_failures_use_rest_path_keys(serving: FakeServingRunpod) -> None:
    serving.fail[("POST", rest_path("/pods"))] = [
        (400, "There are no instances currently available")
    ]
    with http(serving) as c:
        r = c.post("/pods", json=serving_body(unique_model_id()))
        assert r.status_code == 400
        assert r.json()["detail"] == "There are no instances currently available"
    assert serving.pods == {}
    with pytest.raises(ValueError):
        serving.fail[("POST", "/v1/pods")] = [500]


def test_runpod_faults_hide_pods_in_the_v2_envelope(serving: FakeServingRunpod) -> None:
    faults = RunpodFaults(serving)
    faults.lag = 1
    with http(serving) as c:
        pod_id = c.post("/pods", json=serving_body(unique_model_id())).json()["id"]
        first = c.get("/pods").json()
        assert first["pods"] == [] and first["pagination"]["hasNextPage"] is False
        assert [p["id"] for p in c.get("/pods").json()["pods"]] == [pod_id]
        assert c.get(f"/pods/{pod_id}").status_code == 200
        faults.listing_fails = True
        r = c.get("/pods")
        assert r.status_code == 503 and r.headers["content-type"] == "application/problem+json"
    assert faults.listings == 2
    assert serving.contract_errors == []


def test_a_serving_answer_with_a_v1_key_fails_the_contract(serving: FakeServingRunpod) -> None:
    serving.add_pod(name="other", desiredStatus="RUNNING")
    with http(serving) as c, pytest.raises(ContractError, match="desiredStatus"):
        c.get("/pods")
