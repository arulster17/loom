"""`RunpodServing` on RunPod REST v2 (docs/runpod-v2-migration-spec.md D2, D4-D6, D9, D10,
§4.2, §4.3, §7.1 step 7), against the bench's `FakeRunpod`. No manager, no database: the
manager's handling of `PodInfo.refusal` is in test_poolmgr_mgr_refusals.py.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from poolmgr_fakes import deployment, serving_config, start_command, unique_model_id

from loom_bench.providers import runpod_contract as contract
from loom_bench.providers.runpod_fake import (
    GRAPHQL_PATH,
    POD_NOT_FOUND,
    REAL_PODS,
    ROUTE_MISS,
    FakeRunpod,
    Problem,
    create_response_fixture,
    real_pod,
    rest_path,
)
from loom_platform.serving import ServingConfig
from loom_poolmgr.provider import (
    GONE_STATUSES,
    CreateFailed,
    Deployment,
    Endpoints,
    NoCapacity,
    PodInfo,
    ProviderError,
    pod_name,
)
from loom_poolmgr.runpod import USER_AGENT, RunpodServing, pod_body, pod_info

CAPACITY = "There are no instances currently available"


def make(
    *, cuda: tuple[str, ...] = ("13.0",), gpu_count: int | None = None, **fake_kw: Any
) -> tuple[FakeRunpod, RunpodServing, Deployment, ServingConfig]:
    model = unique_model_id()
    config = serving_config([model], placement={"allowed_cuda_versions": list(cuda)})
    dep = deployment(config, model)
    if gpu_count is not None:
        dep = dataclasses.replace(dep, gpu_count=gpu_count)
    fake = FakeRunpod(**fake_kw)
    fake.stock = [["US-TX-3", "US-TX-4", "EUR-IS-2"]]
    fake.stock_gpu = dep.gpu_type_id
    provider = RunpodServing(
        fake.api(user_agent=USER_AGENT),
        placement=config.placement,
        network=config.network,
        start_command=start_command(),
    )
    return fake, provider, dep, config


def env_of(model: str) -> dict[str, str]:
    return {"LOOM_MANAGED": "true", "LOOM_ROLE": "serving", "LOOM_MODEL": model}


async def create(provider: RunpodServing, dep: Deployment) -> PodInfo:
    return await provider.create(dep, pod_name(dep.model_id, 1_790_000_000), env_of(dep.model_id))


def terminates(fake: FakeRunpod) -> list[str]:
    """Every terminate the fake saw: REST pod DELETEs and GraphQL podTerminates."""
    out = [
        r.url.path
        for r in fake.requests
        if r.method == "DELETE" and r.url.path.startswith(rest_path("/pods/"))
    ]
    # The create body's start script names podTerminate too (the pod's watchdog).
    out += [
        "graphql"
        for r in fake.requests
        if r.url.path == GRAPHQL_PATH and b"podTerminate" in r.content
    ]
    return out


def pod_gets(fake: FakeRunpod, pod_id: str) -> int:
    return sum(
        1 for r in fake.requests if r.method == "GET" and r.url.path == rest_path(f"/pods/{pod_id}")
    )


def v2_pod(**fields: Any) -> dict[str, Any]:
    """A v2 `Pod` (the fake's fixture), RUNNING in US-TX-3, then `fields`."""
    pod = create_response_fixture()
    pod.update(
        id="abcdefgh123456",
        name="loom-serve-qwen3-8b-1790000000-abcdef",
        status="RUNNING",
        dataCenterId="US-TX-3",
        env=env_of("qwen3-8b"),
    )
    pod.update(fields)
    return pod


def ports(ip: str, mapping: dict[int, int], kind: str = "tcp") -> dict[str, Any]:
    return {
        "uptime": 10,
        "ports": [
            {"private": p, "public": pub, "type": kind, "ip": ip} for p, pub in mapping.items()
        ],
    }


# ------------------------------------------------------------------------ the create body


def test_pod_body_is_the_v2_create_request() -> None:
    """§4.2: v2 names, one GPU type in `gpu.id`, a CUDA floor, the start script in `cmd`
    under `bash -c`, no `startSsh`, `mounts`, `queue` or any v1 key; valid against the
    vendored `CreatePodRequest`."""
    _, _, dep, config = make()
    name = pod_name(dep.model_id, 1_790_000_000)
    body = pod_body(
        dep,
        name,
        env_of(dep.model_id),
        data_center_ids=["US-TX-3", "US-TX-4"],
        placement=config.placement,
        network=config.network,
        start_command="echo start",
    )
    assert body == {
        "name": name,
        "image": dep.spec.engine.image,
        "cloud": "SECURE",
        "gpu": {"id": dep.gpu_type_id, "count": dep.gpu_count, "minCudaVersion": "13.0"},
        "disk": 80,
        "ports": ["22/tcp", "8443/tcp"],
        "entrypoint": ["bash", "-c"],
        "cmd": ["echo start"],
        "dataCenterIds": ["US-TX-3", "US-TX-4"],
        "env": env_of(dep.model_id),
    }
    contract.check(body, "CreatePodRequest")
    contract.assert_no_v1_keys(body)


def test_pod_body_sends_the_lowest_cuda_version_as_a_floor() -> None:
    """D1: the lowest listed version, numerically, as `gpu.minCudaVersion`; never
    `allowedCudaVersions` (exact in v2)."""
    _, _, dep, config = make(cuda=("13.0", "12.8"))
    body = pod_body(
        dep,
        "loom-serve-x-1790000000-abcdef",
        {},
        data_center_ids=["US-TX-3"],
        placement=config.placement,
        network=config.network,
        start_command="true",
    )
    assert body["gpu"]["minCudaVersion"] == "12.8"
    assert "allowedCudaVersions" not in body["gpu"]
    contract.check(body, "CreatePodRequest")


# ------------------------------------------------------------------------ reading a pod


def test_pod_info_reads_v2_fields() -> None:
    """§4.3: `status`, `cost`, top-level `dataCenterId`, `gpu.id` and `gpu.count`."""
    pod = v2_pod(
        cost=2.5,
        gpu={"id": "NVIDIA H100 80GB HBM3", "count": 2, "vcpuCount": 32, "memory": 124},
    )
    info = pod_info(pod)
    assert info.pod_id == "abcdefgh123456"
    assert info.name == pod["name"]
    assert info.status == "RUNNING"
    assert info.env == env_of("qwen3-8b")
    assert info.cost_per_hr_micros == 2_500_000
    assert info.data_center == "US-TX-3"
    assert (info.gpu_type_id, info.gpu_count) == ("NVIDIA H100 80GB HBM3", 2)
    assert info.refusal is None
    assert info.raw == pod


def test_pod_info_gpu_count_defaults_to_one_and_no_gpu_reads_none() -> None:
    """`gpu.count` is optional with schema default 1; no `gpu` is not a GPU pod; a count
    that is not an integer is not read as one."""
    no_count = pod_info(v2_pod(gpu={"id": "NVIDIA L40S", "vcpuCount": 16, "memory": 62}))
    assert (no_count.gpu_type_id, no_count.gpu_count) == ("NVIDIA L40S", 1)
    pod = v2_pod()
    del pod["gpu"]
    assert (pod_info(pod).gpu_type_id, pod_info(pod).gpu_count) == (None, None)
    for bad in ("2", 2.0, True, None):
        odd = pod_info(v2_pod(gpu={"id": "NVIDIA L40S", "count": bad}))
        assert odd.gpu_count is None, bad


def test_pod_info_ignores_v1_fields() -> None:
    """A v1-shaped record reads as nothing: no status, cost or datacenter from
    `desiredStatus`, `costPerHr` or `machine`."""
    info = pod_info(
        {
            "id": "abcdefgh123456",
            "name": "loom-serve-qwen3-8b-1790000000-abcdef",
            "desiredStatus": "RUNNING",
            "costPerHr": 1.09,
            "machine": {"dataCenterId": "US-TX-3", "gpuTypeId": "NVIDIA L40S"},
            "gpuTypeIds": ["NVIDIA L40S"],
            "gpuCount": 1,
        }
    )
    assert info.status == ""
    assert info.cost_per_hr_micros is None
    assert info.data_center is None
    assert (info.gpu_type_id, info.gpu_count) == (None, None)


@pytest.mark.parametrize("cost", [None, 0, 0.0, -1.0, True, False, "1.09", [1.09]])
def test_cost_that_is_not_a_positive_number_reads_none(cost: object) -> None:
    """D10: missing, null, 0, a bool or a string is no price."""
    assert pod_info(v2_pod(cost=cost)).cost_per_hr_micros is None
    pod = v2_pod()
    del pod["cost"]
    assert pod_info(pod).cost_per_hr_micros is None


def test_cost_reads_as_micros() -> None:
    assert pod_info(v2_pod(cost=1.09)).cost_per_hr_micros == 1_090_000
    assert pod_info(v2_pod(cost=3)).cost_per_hr_micros == 3_000_000


def test_error_status_is_gone() -> None:
    """D6: ERROR joins EXITED and TERMINATED; PROVISIONING and STARTING are not lost, nor
    is an unknown future status."""
    assert {"ERROR", "EXITED", "TERMINATED"} == set(GONE_STATUSES)
    for status in ("ERROR", "EXITED", "TERMINATED"):
        assert PodInfo(pod_id="abcdefgh", name="n", status=status).gone, status
    for status in ("PROVISIONING", "STARTING", "RUNNING", "PAUSED_SOMEDAY", ""):
        assert not PodInfo(pod_id="abcdefgh", name="n", status=status).gone, status


# ------------------------------------------------------------------------ endpoints


def test_endpoints_from_runtime_ports_on_one_ip() -> None:
    """D4: 22 and the proxy port from `runtime.ports` (a GET by id), on the same IP."""
    _, provider, _, _ = make()
    info = pod_info(v2_pod(runtime=ports("203.0.113.7", {22: 40022, 8443: 40443})))
    assert provider.endpoints(info) == Endpoints(ip="203.0.113.7", proxy_port=40443, ssh_port=40022)
    # `TCP` in any case is tcp (the schema has no enum).
    upper = pod_info(v2_pod(runtime=ports("203.0.113.7", {22: 40022, 8443: 40443}, "TCP")))
    assert provider.endpoints(upper) is not None


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "PROVISIONING"},
        {"status": "STARTING"},
        {"runtime": None},  # a listing record
        {"runtime": ports("203.0.113.7", {22: 40022})},  # the proxy port not mapped yet
        {"runtime": ports("203.0.113.7", {22: 40022, 8443: 40443}, "http")},
        {
            "runtime": {
                "ports": [
                    {"private": 22, "public": 40022, "type": "tcp", "ip": "203.0.113.7"},
                    {"private": 8443, "public": 40443, "type": "tcp", "ip": "203.0.113.8"},
                ]
            }
        },
        {"dataCenterId": None},  # not placed yet (v1 sometimes answered without one)
    ],
)
def test_endpoints_none_until_assigned(fields: dict[str, Any]) -> None:
    _, provider, _, _ = make()
    base: dict[str, Any] = {"runtime": ports("203.0.113.7", {22: 40022, 8443: 40443})}
    base.update(fields)
    assert provider.endpoints(pod_info(v2_pod(**base))) is None


def test_endpoints_ignore_v1_port_fields() -> None:
    _, provider, _, _ = make()
    pod = v2_pod(publicIp="203.0.113.7", portMappings={"22": 40022, "8443": 40443})
    assert provider.endpoints(pod_info(pod)) is None


def test_endpoints_refuse_a_datacenter_outside_the_prefixes() -> None:
    """D9: a RUNNING pod outside `placement.data_center_prefixes` is an error (the manager
    fails it), not "not ready"."""
    _, provider, _, _ = make()
    pod = v2_pod(dataCenterId="EUR-IS-2", runtime=ports("203.0.113.7", {22: 1, 8443: 2}))
    with pytest.raises(ProviderError, match="EUR-IS-2"):
        provider.endpoints(pod_info(pod))


def test_endpoints_refuse_a_hostname() -> None:
    """D4 and docs/phase1-contracts.md ("on RunPod, where it is an IP"): a port mapped on a
    hostname makes the pod unusable."""
    _, provider, _, _ = make()
    pod = v2_pod(runtime=ports("pod.runpod.example", {22: 40022, 8443: 40443}))
    with pytest.raises(ProviderError, match="not an IP"):
        provider.endpoints(pod_info(pod))


# ------------------------------------------------------------------- real v2 pods


@pytest.mark.parametrize("name", REAL_PODS)
def test_pod_info_reads_the_real_v2_pods(name: str) -> None:
    """The real, redacted GET answers of the 2026-12-04 smokes (`runpod_v2_pods/`)."""
    pod = real_pod(name)
    info = pod_info(pod)
    assert (info.pod_id, info.name, info.status) == (pod["id"], pod["name"], "RUNNING")
    assert info.cost_per_hr_micros == 1_090_000
    assert (info.gpu_type_id, info.gpu_count) == ("NVIDIA L40S", 1)
    assert info.data_center == {"running": "EU-NL-1", "running_no_datacenter": None}[name]
    assert set(info.env) == set(pod["env"])
    assert info.refusal is None and not info.gone


@pytest.mark.parametrize("http_last", [False, True])
def test_endpoints_of_the_real_v2_pods(http_last: bool) -> None:
    """Run 4's pod ran in EU-NL-1 (outside the US prefixes: an error); run 2's had a null
    `dataCenterId` (not placed: None). Placed in the US with the proxy port mapped next to
    the real entries, the endpoints come from the tcp ones, whether RunPod's http entry is
    listed first (runs 2 and 4 of 2026-12-04) or after the pod's own ports (run 3)."""
    _, provider, _, _ = make()
    with pytest.raises(ProviderError, match="EU-NL-1"):
        provider.endpoints(pod_info(real_pod()))
    assert provider.endpoints(pod_info(real_pod("running_no_datacenter"))) is None
    pod = real_pod()
    ip = pod["ssh"]["direct"]["host"]
    pod["dataCenterId"] = "US-TX-3"
    assert provider.endpoints(pod_info(pod)) is None  # 22 only: the proxy port not mapped
    ports = pod["runtime"]["ports"]
    ports.append({"private": 8443, "public": 40443, "type": "tcp", "ip": ip})
    if http_last:
        ports.sort(key=lambda p: p["type"] == "http")
        assert ports[-1]["type"] == "http" and ports[0]["private"] == 22
    assert provider.endpoints(pod_info(pod)) == Endpoints(
        ip=ip, proxy_port=40443, ssh_port=pod["ssh"]["direct"]["port"]
    )


# ------------------------------------------------------------------------ create


async def test_create_answers_the_provisioning_pod() -> None:
    """A 201: the pod's id, status, cost and datacenter; no refusal, nothing terminated,
    the body valid for v2 (the fake answers 422 otherwise)."""
    fake, provider, dep, _ = make()
    info = await create(provider, dep)
    assert info.pod_id in fake.pods
    assert info.status == "PROVISIONING"
    assert info.cost_per_hr_micros == 1_090_000
    assert info.data_center == "US-TX-3"
    assert (info.gpu_type_id, info.gpu_count) == (dep.gpu_type_id, dep.gpu_count)
    assert info.refusal is None
    (body,) = fake.bodies("POST", rest_path("/pods"))
    assert body["gpu"]["id"] == dep.gpu_type_id
    assert body["dataCenterIds"] == ["US-TX-3", "US-TX-4"]  # stocked, US only
    assert terminates(fake) == []
    assert pod_gets(fake, info.pod_id) == 0  # the answer had a cost: no GET


async def test_capacity_400_is_no_capacity() -> None:
    """D2: a 400 whose detail matches a capacity phrase is `NoCapacity` (no cleanup)."""
    fake, provider, dep, _ = make()
    fake.fail[("POST", rest_path("/pods"))] = [(400, CAPACITY)]
    with pytest.raises(NoCapacity, match=dep.gpu_type_id):
        await create(provider, dep)
    assert fake.bodies("GET", rest_path("/pods")) == []
    # Control: the same fake serves a list (the assertion above can fail).
    await provider.list()
    assert len(fake.bodies("GET", rest_path("/pods"))) == 1


@pytest.mark.parametrize(
    "entry",
    [
        (400, "request could not be processed"),
        (422, CAPACITY),
        (402, "insufficient balance"),
        Problem(409, "GPU concurrency limit reached", code="GPU_CONCURRENCY_EXCEEDED"),
    ],
)
async def test_other_4xx_is_a_plain_create_failure(entry: Any) -> None:
    """D2: a rule violation, 402, 409 (any code) or 422 is a hard, non-ambiguous failure;
    never capacity."""
    fake, provider, dep, _ = make()
    fake.fail[("POST", rest_path("/pods"))] = [entry]
    with pytest.raises(CreateFailed) as caught:
        await create(provider, dep)
    assert not isinstance(caught.value, NoCapacity)
    assert not caught.value.ambiguous
    if isinstance(entry, Problem):
        assert "GPU_CONCURRENCY_EXCEEDED" in str(caught.value)
    assert fake.bodies("GET", rest_path("/pods")) == []


async def test_5xx_with_capacity_text_is_ambiguous_and_cleaned_up() -> None:
    """D2: a 5xx is never capacity in v2; it may have made the pod, so the pod is found by
    name over every page of the listing and terminated."""
    fake, provider, dep, _ = make(page_size=1)
    name = pod_name(dep.model_id, 1_790_000_000)
    made = fake.add_pod(name=name, env=env_of(dep.model_id))["id"]
    fake.add_pod(name="someone-else", env={})  # newest first: the made pod is on page 2
    fake.fail[("POST", rest_path("/pods"))] = [(500, CAPACITY)]
    with pytest.raises(CreateFailed) as caught:
        await provider.create(dep, name, env_of(dep.model_id))
    assert not isinstance(caught.value, NoCapacity)
    assert caught.value.ambiguous and caught.value.cleaned == (made,)
    assert not caught.value.unusable  # transient: not counted toward crash_loop
    assert made not in fake.pods
    assert len(fake.bodies("GET", rest_path("/pods"))) == 2  # two pages


@pytest.mark.parametrize("status", [200, 204])
async def test_unusable_2xx_create_answer_is_ambiguous_and_unusable(status: int) -> None:
    """D2: any 2xx other than 201 is an error that may have made the pod: it is found by
    name and terminated, and the failure is marked `unusable` (deterministic, so the
    manager counts it)."""
    fake, provider, dep, _ = make()
    name = pod_name(dep.model_id, 1_790_000_000)
    made = fake.add_pod(name=name, env=env_of(dep.model_id))["id"]
    fake.fail[("POST", rest_path("/pods"))] = [(status, "an answer Loom cannot use")]
    with pytest.raises(CreateFailed) as caught:
        await provider.create(dep, name, env_of(dep.model_id))
    assert caught.value.ambiguous and caught.value.unusable
    assert caught.value.cleaned == (made,)
    assert made not in fake.pods


async def test_queued_create_is_ambiguous() -> None:
    """D2: a 202 (Loom never sends `queue`) is cancelled by the client and fails the
    create as ambiguous: the queued pod could still surface under the name."""
    fake, provider, dep, _ = make()
    fake.queue_creates = True
    with pytest.raises(CreateFailed) as caught:
        await create(provider, dep)
    assert caught.value.ambiguous and caught.value.unusable
    (entry,) = fake.queued.values()
    assert entry["status"] == "CANCELLED"


async def test_zero_cost_reads_the_pod_once_then_refuses() -> None:
    """D10: no positive `cost` in the answer: one GET by id; still none: the pod comes back
    with `refusal = "price_unknown"` (the manager records it, then fails it). The provider
    terminates nothing itself."""
    fake, provider, dep, _ = make(cost_per_hr=0)
    info = await create(provider, dep)
    assert info.pod_id in fake.pods
    assert info.refusal == "price_unknown"
    assert info.cost_per_hr_micros is None
    assert pod_gets(fake, info.pod_id) == 1
    assert terminates(fake) == []


async def test_cost_missing_from_the_answer_is_read_from_the_pod() -> None:
    fake, provider, dep, _ = make()
    fake.edit_create_answer = lambda answer: {**answer, "cost": 0}
    info = await create(provider, dep)
    assert pod_gets(fake, info.pod_id) == 1
    assert info.cost_per_hr_micros == 1_090_000
    assert info.refusal is None


async def test_cost_unknown_when_the_get_fails() -> None:
    fake, provider, dep, _ = make(cost_per_hr=0)
    fake.edit_create_answer = lambda answer: fake.fail.update(
        {("GET", rest_path(f"/pods/{answer['id']}")): [503, 503, 503]}
    )
    info = await create(provider, dep)
    assert info.refusal == "price_unknown"
    assert info.pod_id in fake.pods
    assert terminates(fake) == []


@pytest.mark.parametrize(
    ("edit", "expect"),
    [
        ({"gpu": {"id": "NVIDIA L40S", "count": 2, "vcpuCount": 32, "memory": 124}}, "count"),
        ({"gpu": {"id": "NVIDIA RTX A6000", "count": 1, "vcpuCount": 16, "memory": 62}}, "id"),
        ({"cloud": "COMMUNITY"}, "cloud"),
        ({"gpu": None}, "gpu"),
    ],
)
async def test_answer_not_matching_the_request_is_refused(
    edit: dict[str, Any], expect: str
) -> None:
    """D5: `gpu.id`, `gpu.count` and `cloud` must equal what was sent: `mismatch: ...`."""
    fake, provider, dep, _ = make()

    def change(answer: dict[str, Any]) -> dict[str, Any]:
        out = {**answer, **edit}
        if out.get("gpu") is None:
            out.pop("gpu", None)
        return out

    fake.edit_create_answer = change
    info = await create(provider, dep)
    assert info.refusal is not None and info.refusal.startswith("mismatch:"), info.refusal
    assert expect in info.refusal
    assert info.pod_id in fake.pods
    assert terminates(fake) == []


async def test_answer_without_a_gpu_count_reads_one() -> None:
    fake, provider, dep, _ = make()
    assert dep.gpu_count == 1

    def drop_count(answer: dict[str, Any]) -> dict[str, Any]:
        answer["gpu"].pop("count")
        return answer

    fake.edit_create_answer = drop_count
    assert (await create(provider, dep)).refusal is None


async def test_two_gpu_create_matches_its_count() -> None:
    """The control for the count check: a 2-GPU request answered with count 2."""
    fake, provider, dep, _ = make(gpu_count=2)
    info = await create(provider, dep)
    (body,) = fake.bodies("POST", rest_path("/pods"))
    assert body["gpu"]["count"] == 2
    assert info.gpu_count == 2 and info.refusal is None


async def test_placement_outside_the_prefixes_is_refused() -> None:
    """D9: the answer names a datacenter outside the US prefixes: `placement: <id>`."""
    fake, provider, dep, _ = make()
    fake.edit_create_answer = lambda answer: {**answer, "dataCenterId": "EUR-IS-2"}
    info = await create(provider, dep)
    assert info.refusal == "placement: EUR-IS-2"
    assert info.data_center == "EUR-IS-2"
    assert terminates(fake) == []


async def test_unplaced_answer_is_not_refused() -> None:
    """A null `dataCenterId` at create is not a refusal (`endpoints` waits for it)."""
    fake, provider, dep, _ = make()
    fake.edit_create_answer = lambda answer: {**answer, "dataCenterId": None}
    info = await create(provider, dep)
    assert info.refusal is None and info.data_center is None


# ------------------------------------------------------------------------ list, get, terminate


async def test_list_walks_every_page_and_keeps_serving_pods() -> None:
    fake, provider, _, _ = make(page_size=1)
    serve = fake.add_pod(name="loom-serve-qwen3-8b-1790000000-abcdef", env=env_of("qwen3-8b"))
    fake.add_pod(name="loom-bench-exp-1790003600-abcdef", env={})
    fake.add_pod(name="loom-serve-qwen3-8b-1790000001-abcdef", env=env_of("qwen3-8b"))
    listed = await provider.list()
    assert sorted(p.name for p in listed) == [
        "loom-serve-qwen3-8b-1790000000-abcdef",
        "loom-serve-qwen3-8b-1790000001-abcdef",
    ]
    (first,) = [p for p in listed if p.pod_id == serve["id"]]
    assert first.status == "RUNNING" and first.raw.get("runtime") is None
    assert len(fake.bodies("GET", rest_path("/pods"))) == 3


async def test_get_reads_ports_and_404_is_gone() -> None:
    fake, provider, _, _ = make()
    pod = fake.add_pod(name="loom-serve-qwen3-8b-1790000000-abcdef", dataCenterId="US-TX-3")
    fake.set_ports(pod["id"], "203.0.113.9", {22: 41022, 8443: 41443})
    info = await provider.get(pod["id"])
    assert info is not None
    assert provider.endpoints(info) == Endpoints("203.0.113.9", proxy_port=41443, ssh_port=41022)
    assert await provider.get("abcdefgh999999") is None
    # A route miss is not "gone" (D3).
    fake.fail[("GET", rest_path("/pods/abcdefgh999999"))] = [(404, ROUTE_MISS)]
    with pytest.raises(ProviderError):
        await provider.get("abcdefgh999999")


async def test_terminate_deletes_and_404_is_done() -> None:
    fake, provider, _, _ = make()
    pod = fake.add_pod(name="loom-serve-qwen3-8b-1790000000-abcdef")
    await provider.terminate(pod["id"])
    assert pod["id"] not in fake.pods
    fake.fail[("DELETE", rest_path("/pods/abcdefgh999999"))] = [(404, POD_NOT_FOUND)]
    await provider.terminate("abcdefgh999999")
    assert len(terminates(fake)) == 2
