"""The fake RunPod and Loom's create bodies against RunPod's REST v2 contract
(docs/runpod-v2-migration-spec.md D14, §6.2, §7.1 steps 1-2).

The contract is `runpod_openapi_v2.json`, a subset of RunPod's OpenAPI document vendored by
`scripts/vendor_runpod_openapi.py`, with closed copies of the open response schemas. The
fake checks every REST answer it sends against those (and for v1 keys) and every create
body it receives against `CreatePodRequest`; these tests prove both checks bite, pin the
fake's v2 behaviour, and check the bodies Loom really sends.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest

from loom_bench.experiment import RunpodProviderSpec, load_experiment
from loom_bench.providers import runpod_contract as contract
from loom_bench.providers.runpod_contract import ContractError
from loom_bench.providers.runpod_fake import MAX_CREATE_BYTES, REST

from .conftest import BUCKET, REGION
from .fakes import FakeRunpod, Problem, create_response_fixture, rest_path
from .test_runpod_provider import provider, request
from .test_runpod_provider import settings as provider_settings

ROOT = Path(__file__).resolve().parents[3]
SHA256 = "ee63b7d169e48cfdd7bc7caf28c0c595c07bea8e9507c73cea67cbee6aa8f180"
L40S = "NVIDIA L40S"
IMAGE = "vllm/vllm-openai@sha256:8a69ffad015f138d7170c4ddc429e230a3bc1c1719f67e14324749df200a4b90"


def client(rp: FakeRunpod) -> httpx.Client:
    """A plain httpx client on the fake (not `RunpodApi`: these tests pin the fake)."""
    return httpx.Client(transport=httpx.MockTransport(rp.handle), base_url=REST)


def good_body(**kw: Any) -> dict[str, Any]:
    """A create body as the v2 client sends it (§4.2)."""
    body: dict[str, Any] = {
        "name": "loom-bench-0f1e2d3c-1790000000-abc123",
        "image": IMAGE,
        "cloud": "SECURE",
        "gpu": {"id": L40S, "count": 1, "minCudaVersion": "13.0"},
        "disk": 80,
        "ports": ["22/tcp"],
        "entrypoint": ["bash", "-c"],
        "cmd": ["echo start"],
        "env": {"LOOM_MANAGED": "true", "LOOM_TTL": "1790000000"},
    }
    body.update(kw)
    return body


def v1_body() -> dict[str, Any]:
    return {
        "name": "loom-bench-0f1e2d3c-1790000000-abc123",
        "imageName": IMAGE,
        "cloudType": "SECURE",
        "computeType": "GPU",
        "interruptible": False,
        "gpuTypeIds": [L40S],
        "gpuCount": 1,
        "allowedCudaVersions": ["13.0"],
        "containerDiskInGb": 80,
        "volumeInGb": 0,
        "ports": ["22/tcp"],
        "dockerEntrypoint": ["bash", "-c"],
        "dockerStartCmd": ["echo start"],
        "env": {"LOOM_MANAGED": "true"},
    }


def walk(c: httpx.Client, route: str, key: str, **params: str) -> Iterator[dict[str, Any]]:
    """Every page of a v2 list, following `nextCursor` verbatim."""
    cursor: str | None = None
    while True:
        q = dict(params) if cursor is None else {**params, "cursor": cursor}
        r = c.get(route, params=q)
        assert r.status_code == 200, r.text
        page = r.json()
        yield page
        if not page["pagination"]["hasNextPage"]:
            assert page["pagination"]["nextCursor"] is None
            return
        cursor = page["pagination"]["nextCursor"]
        assert cursor


def assert_problem(r: httpx.Response, status: int, detail: str | None = None) -> dict[str, Any]:
    assert r.status_code == status, r.text
    assert r.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = r.json()
    contract.check(body, "ErrorResponseClosed")
    assert body["status"] == status
    if detail is not None:
        assert body["detail"] == detail
    return body


# --- the vendored subset ------------------------------------------------------------------


def test_the_subset_records_where_it_came_from() -> None:
    src = contract.source()
    assert src["sha256"] == SHA256
    assert src["version"] == "2.0.0"
    assert src["url"] == "https://api.runpod.io/v2/openapi.json"
    assert src["fetched"] == "2026-12-03"
    names = set(contract.schema_names())
    assert set(src["roots"]) <= names
    assert {
        "PodClosed",
        "ListPodsResponseClosed",
        "ListNetworkVolumesResponseClosed",
        "ListQueuedPodsResponseClosed",
        "NetworkVolumeClosed",
        "QueuedPodClosed",
        "ErrorResponseClosed",
        "ConflictResponseClosed",
    } <= names


def _vendor_script() -> Any:
    path = ROOT / "scripts" / "vendor_runpod_openapi.py"
    spec = importlib.util.spec_from_file_location("vendor_runpod_openapi", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("vendor_runpod_openapi", module)
    spec.loader.exec_module(module)
    return module


def test_the_vendor_script_keeps_the_ref_closure_and_closes_the_responses() -> None:
    script = _vendor_script()
    schemas = {
        "A": {"properties": {"b": {"$ref": "#/components/schemas/B"}}},
        "B": {"items": {"$ref": "#/components/schemas/C"}},
        "C": {"type": "string"},
        "Unused": {"type": "integer"},
    }
    assert script.closure(schemas, ("A",)) == ["A", "B", "C"]
    # Every closed copy points at schemas the subset holds.
    held = set(contract.schema_names())
    for name, schema in script.closed_copies().items():
        assert name in held
        assert schema["unevaluatedProperties"] is False
        refs = script._refs(schema)
        assert schema["$ref"] in refs and len(refs) == 1 + sum(
            len(script._refs(v)) for v in schema.get("properties", {}).values()
        )
        assert {r.removeprefix("#/components/schemas/") for r in refs} <= held
    # The pod's nested objects are closed too, not only its top level.
    pod = script.closed_copies()["PodClosed"]["properties"]
    assert set(pod) == {"runtime", "gpu", "cpu", "ssh", "globalNetworking"}
    runtime = script.closed_copies()["PodRuntimeClosed"]["properties"]
    assert runtime["ports"]["items"]["$ref"].endswith("/PodRuntimePortClosed")


def test_the_subset_on_disk_is_what_the_script_writes_for_its_roots() -> None:
    """The file holds exactly the closure of the script's roots plus its closed copies:
    a hand edit (or a stale file after a change to the script) shows here."""
    script = _vendor_script()
    schemas = contract.subset()["components"]["schemas"]
    originals = {k: v for k, v in schemas.items() if k not in script.closed_copies()}
    assert script.closure(originals) == list(originals)
    assert {k: schemas[k] for k in script.closed_copies()} == script.closed_copies()


# --- the checks bite ----------------------------------------------------------------------


def test_the_create_fixture_is_a_closed_v2_pod_without_a_volume() -> None:
    pod = create_response_fixture()
    contract.check(pod, "PodClosed")
    assert pod["status"] == "PROVISIONING"
    assert pod["mounts"] == {}  # no persistent volume (spec D5)
    assert pod["runtime"] is None and pod["ssh"]["direct"] is None


def test_a_v1_create_body_is_refused_by_the_schema() -> None:
    errors = contract.errors(v1_body(), "CreatePodRequest")
    assert any("'image' is a required property" in e for e in errors), errors
    assert any("imageName" in e and "gpuTypeIds" in e for e in errors), errors
    assert contract.errors(good_body(), "CreatePodRequest") == []


def test_v1_keys_pass_the_open_pod_schema_but_not_the_closed_one() -> None:
    pod = {**create_response_fixture(), "desiredStatus": "RUNNING"}
    assert contract.is_valid(pod, "Pod")  # the gap: `Pod` is open
    assert not contract.is_valid(pod, "PodClosed")
    with pytest.raises(ContractError, match="desiredStatus"):
        contract.assert_no_v1_keys(pod)
    nested = {"pods": [{"machine": {"dataCenterId": "x"}}]}
    assert contract.v1_keys(nested) == ["$.pods[0].machine"]


def test_v1_shapes_are_refused() -> None:
    assert not contract.is_valid([], "ListPodsResponse")
    assert not contract.is_valid({"error": "pod not found", "status": 404}, "ErrorResponse")
    vol = {"id": "fakevol000001", "name": "v", "size": 250, "dataCenterId": "US-MO-1"}
    assert not contract.is_valid(vol, "NetworkVolumeClosed")


def test_a_fake_answer_carrying_a_v1_key_raises_and_is_recorded() -> None:
    rp = FakeRunpod()
    rp.add_pod(desiredStatus="RUNNING")
    with client(rp) as c, pytest.raises(ContractError, match="desiredStatus"):
        c.get("/pods")
    assert len(rp.contract_errors) == 1 and "desiredStatus" in rp.contract_errors[0]


# Port data in an older shape (GraphQL's `runtime`: `uptimeInSeconds`, `ports[]` with
# `privatePort`/`publicPort`/`isIpPublic`), next to v2's own names.
OLD_RUNTIME = {
    "uptimeInSeconds": 5,
    "ports": [
        {
            "ip": "203.0.113.7",
            "isIpPublic": True,
            "privatePort": 22,
            "publicPort": 2222,
            "type": "tcp",
        }
    ],
}
SSH_PROXY = {
    "host": "ssh.runpod.io",
    "port": 22,
    "username": "u-64411eb2",
    "command": "ssh u-64411eb2@ssh.runpod.io",
}
NESTED_UNKNOWN_KEYS = [
    pytest.param("runtime", OLD_RUNTIME, "uptimeInSeconds", id="runtime"),
    pytest.param(
        "runtime",
        {"uptime": 5, "ports": [{"private": 22, "public": 2222, "type": "tcp", "privatePort": 22}]},
        "privatePort",
        id="runtime.ports[]",
    ),
    pytest.param(
        "runtime",
        {"uptime": 5, "ports": [], "gpus": [{"util": 1, "memoryUtilPercent": 2}]},
        "memoryUtilPercent",
        id="runtime.gpus[]",
    ),
    pytest.param(
        "runtime",
        {"uptime": 5, "ports": [], "cpu": {"util": 1, "percent": 1}},
        "percent",
        id="runtime.cpu",
    ),
    pytest.param(
        "gpu",
        {"id": "NVIDIA L40S", "count": 1, "vcpuCount": 16, "memory": 62, "gpuTypeId": "x"},
        "gpuTypeId",
        id="gpu",
    ),
    pytest.param(
        "ssh",
        {"proxy": {**SSH_PROXY, "sshCommand": "x"}, "direct": None},
        "sshCommand",
        id="ssh.proxy",
    ),
    pytest.param("ssh", {"proxy": None, "direct": None, "publicIp": "x"}, "publicIp", id="ssh"),
    pytest.param(
        "globalNetworking",
        {"enabled": False, "isEnabled": False},
        "isEnabled",
        id="globalNetworking",
    ),
]


@pytest.mark.parametrize(("field", "value", "key"), NESTED_UNKNOWN_KEYS)
def test_unknown_keys_nested_in_a_pod_pass_the_open_schema_but_not_the_closed_one(
    field: str, value: dict[str, Any], key: str
) -> None:
    pod = {**create_response_fixture(), "status": "RUNNING", field: value}
    assert contract.is_valid(pod, "Pod")  # the gap: RunPod's nested schemas are open
    errors = contract.errors(pod, "PodClosed")
    assert any(key in e for e in errors), errors
    listing = {"pods": [pod], "pagination": {"hasNextPage": False, "nextCursor": None}}
    assert any(key in e for e in contract.errors(listing, "ListPodsResponseClosed"))


def test_the_closed_nested_copies_still_take_every_v2_field() -> None:
    pod = {
        **create_response_fixture(),
        "status": "RUNNING",
        "runtime": {
            "uptime": 5,
            "gpus": [{"util": 94, "memoryUtil": 78}],
            "cpu": {"util": 45},
            "memory": {"util": 12},
            "ports": [{"private": 22, "public": 2222, "type": "tcp", "ip": "203.0.113.7"}],
        },
        "ssh": {
            "proxy": SSH_PROXY,
            "direct": {"host": "203.0.113.7", "port": 2222, "username": "root", "command": "ssh"},
        },
        "globalNetworking": {
            "enabled": True,
            "ip": "10.65.1.42",
            "internalDns": "podredacted01.runpod.internal",
        },
    }
    assert contract.errors(pod, "PodClosed") == []
    cpu_pod = {k: v for k, v in pod.items() if k != "gpu"}
    cpu_pod["cpu"] = {"id": "cpu5c", "vcpuCount": 4, "memory": 16}
    assert contract.errors(cpu_pod, "PodClosed") == []
    cpu_pod["cpu"] = {**cpu_pod["cpu"], "flavor": "cpu5c"}
    assert any("flavor" in e for e in contract.errors(cpu_pod, "PodClosed"))


def test_a_fake_answer_with_an_old_shaped_runtime_raises_and_is_recorded() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod(runtime=OLD_RUNTIME)
    with client(rp) as c, pytest.raises(ContractError, match="privatePort"):
        c.get(f"/pods/{pod['id']}")
    assert len(rp.contract_errors) == 1 and "uptimeInSeconds" in rp.contract_errors[0]


def test_a_fake_listing_with_extra_gpu_keys_raises() -> None:
    rp = FakeRunpod()
    gpu = {"id": "NVIDIA L40S", "count": 1, "vcpuCount": 16, "memory": 62, "displayName": "L40S"}
    rp.add_pod(gpu=gpu)
    with client(rp) as c, pytest.raises(ContractError, match="displayName"):
        c.get("/pods")
    assert len(rp.contract_errors) == 1


def test_response_checks_can_be_switched_off_for_a_bad_record_on_purpose() -> None:
    rp = FakeRunpod()
    rp.check_responses = False
    rp.add_pod(cost=None)
    with client(rp) as c:
        assert c.get("/pods").json()["pods"][0]["cost"] is None
    assert rp.contract_errors == []


# --- lists and pagination -----------------------------------------------------------------


def test_a_listing_is_one_wrapped_page_without_runtime() -> None:
    rp = FakeRunpod(gets_before_ssh=0)
    pods = [rp.add_pod(name=f"p{i}") for i in range(3)]
    with client(rp) as c:
        c.get(f"/pods/{pods[0]['id']}")  # ports assigned: still null in the listing
        body = c.get("/pods").json()
    contract.check(body, "ListPodsResponseClosed")
    assert body["pagination"] == {"nextCursor": None, "hasNextPage": False}
    assert [p["id"] for p in body["pods"]] == [p["id"] for p in reversed(pods)]  # newest first
    for pod in body["pods"]:
        assert pod["runtime"] is None and pod["ssh"]["direct"] is None


def test_page_size_forces_pages_and_the_walk_sees_every_pod_once() -> None:
    rp = FakeRunpod(page_size=2)
    pods = [rp.add_pod(name=f"p{i}") for i in range(5)]
    with client(rp) as c:
        pages = list(walk(c, "/pods", "pods", limit="1000", includeClusterPods="true"))
    assert [len(p["pods"]) for p in pages] == [2, 2, 1]
    for page in pages:
        contract.check(page, "ListPodsResponseClosed")
    seen = [p["id"] for page in pages for p in page["pods"]]
    assert seen == [p["id"] for p in reversed(pods)]


def test_an_exact_multiple_has_no_empty_trailing_page() -> None:
    rp = FakeRunpod(page_size=2)
    for i in range(4):
        rp.add_pod(name=f"p{i}")
    with client(rp) as c:
        pages = list(walk(c, "/pods", "pods"))
    assert [len(p["pods"]) for p in pages] == [2, 2]


def test_limit_is_honoured_and_checked() -> None:
    rp = FakeRunpod()
    for i in range(3):
        rp.add_pod(name=f"p{i}")
    with client(rp) as c:
        pages = list(walk(c, "/pods", "pods", limit="1"))
        assert [len(p["pods"]) for p in pages] == [1, 1, 1]
        body = assert_problem(c.get("/pods", params={"limit": "0"}), 422)
        assert body["errors"] == ["$: minimum: got 0, want 1"]
        body = assert_problem(c.get("/pods", params={"limit": "1001"}), 422)
        assert body["errors"] == ["$: maximum: got 1,001, want 1,000"]
        assert_problem(c.get("/pods", params={"limit": "x"}), 422)
        assert_problem(c.get("/pods", params={"filters": "notjson"}), 422)


def test_bad_foreign_or_reparametrised_cursors_are_422() -> None:
    rp = FakeRunpod(page_size=1)
    for i in range(2):
        rp.add_pod(name=f"p{i}")
        rp.add_volume(name=f"v{i}")
    with client(rp) as c:
        cursor = c.get("/pods", params={"limit": "1000"}).json()["pagination"]["nextCursor"]
        vol_cursor = c.get("/network-volumes").json()["pagination"]["nextCursor"]
        assert c.get("/pods", params={"limit": "1000", "cursor": cursor}).status_code == 200
        assert_problem(
            c.get("/pods", params={"cursor": "garbage"}), 422, "Invalid pagination cursor"
        )
        assert_problem(c.get("/pods", params={"limit": "1000", "cursor": vol_cursor}), 422)
        # The same cursor with other parameters than the ones that issued it.
        assert_problem(c.get("/pods", params={"limit": "5", "cursor": cursor}), 422)
        body = assert_problem(c.get("/network-volumes", params={"cursor": cursor}), 422)
        assert body["errors"] == ["$.cursor: is not a cursor issued by this operation"]


def test_unknown_parameters_are_ignored() -> None:
    rp = FakeRunpod()
    rp.add_pod(name="a")
    rp.add_pod(name="b")
    with client(rp) as c:
        assert len(c.get("/pods", params={"name": "zzz", "foo": "bar"}).json()["pods"]) == 2


def test_cluster_members_are_listed_only_on_request() -> None:
    rp = FakeRunpod()
    plain = rp.add_pod(name="plain")
    member = rp.add_pod(name="member", cluster={"id": "clu1", "rank": 0})
    with client(rp) as c:
        default = [p["id"] for p in c.get("/pods").json()["pods"]]
        assert default == [plain["id"]]
        assert [
            p["id"] for p in c.get("/pods", params={"includeClusterPods": "false"}).json()["pods"]
        ] == [plain["id"]]
        listed = c.get("/pods", params={"includeClusterPods": "true"}).json()
        contract.check(listed, "ListPodsResponseClosed")
        assert {p["id"] for p in listed["pods"]} == {plain["id"], member["id"]}
        assert_problem(c.delete(f"/pods/{member['id']}"), 409)
    assert member["id"] in rp.pods


def test_volume_and_queued_listings_are_wrapped_and_paginated() -> None:
    rp = FakeRunpod(page_size=2)
    vols = [rp.add_volume(name=f"v{i}") for i in range(3)]
    queued = [rp.add_queued_pod(name=f"q{i}") for i in range(3)]
    with client(rp) as c:
        vpages = list(walk(c, "/network-volumes", "networkVolumes", limit="1000"))
        qpages = list(walk(c, "/queued-pods", "queuedPods", limit="1000"))
    for page in vpages:
        contract.check(page, "ListNetworkVolumesResponseClosed")
    for page in qpages:
        contract.check(page, "ListQueuedPodsResponseClosed")
    assert [v["id"] for p in vpages for v in p["networkVolumes"]] == [
        v["id"] for v in reversed(vols)
    ]
    assert [q["id"] for p in qpages for q in p["queuedPods"]] == [q["id"] for q in reversed(queued)]


def test_empty_listings() -> None:
    with client(FakeRunpod()) as c:
        for route, key in (
            ("/pods", "pods"),
            ("/network-volumes", "networkVolumes"),
            ("/queued-pods", "queuedPods"),
        ):
            assert c.get(route).json() == {
                key: [],
                "pagination": {"nextCursor": None, "hasNextPage": False},
            }


# --- GET by id ----------------------------------------------------------------------------


def _public(pod: dict[str, Any], private: int) -> tuple[str, int] | None:
    for entry in (pod.get("runtime") or {}).get("ports") or []:
        if entry.get("private") == private and entry.get("type") == "tcp":
            return entry["ip"], entry["public"]
    return None


def test_get_by_id_fills_runtime_ports_after_gets_before_ssh() -> None:
    rp = FakeRunpod(gets_before_ssh=1)
    pod = rp.add_pod(ports=["22/tcp", "8443/tcp", "8888/http"])
    with client(rp) as c:
        first = c.get(f"/pods/{pod['id']}").json()
        contract.check(first, "PodClosed")
        assert _public(first, 22) is None and first["ssh"]["direct"] is None
        second = c.get(f"/pods/{pod['id']}").json()
    contract.check(second, "PodClosed")
    ssh, proxy = _public(second, 22), _public(second, 8443)
    assert ssh is not None and proxy is not None
    assert ssh[0] == proxy[0] == "203.0.113.1"  # one IP for both ports
    assert second["ssh"]["direct"]["host"] == ssh[0] and second["ssh"]["direct"]["port"] == ssh[1]
    assert _public(second, 8888) is None  # http ports are not mapped


def test_without_gets_before_ssh_ports_appear_only_by_hand() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    with client(rp) as c:
        assert _public(c.get(f"/pods/{pod['id']}").json(), 22) is None
        rp.set_ports(pod["id"], "203.0.113.9", {22: 2222})
        assert _public(c.get(f"/pods/{pod['id']}").json(), 22) == ("203.0.113.9", 2222)
        rp.pods[pod["id"]]["status"] = "EXITED"
        exited = c.get(f"/pods/{pod['id']}").json()
        assert exited["runtime"] is None and exited["ssh"]["direct"] is None
        rp.set_ports(pod["id"], None)


def test_a_running_pod_without_ports_answers_runtime_null() -> None:
    """Live (docs/runpod-v2-migration-spec.md D4): a RUNNING pod whose ports are not
    mapped yet answers `runtime: null` and `ssh.direct: null` to a GET by id."""
    rp = FakeRunpod()
    pod = rp.add_pod(ports=["22/tcp"])
    with client(rp) as c:
        got = c.get(f"/pods/{pod['id']}").json()
    contract.check(got, "PodClosed")
    assert got["status"] == "RUNNING"
    assert got["runtime"] is None and got["ssh"]["direct"] is None


def test_runtime_gap_drops_runtime_for_n_gets_then_the_same_ports_return() -> None:
    """Smoke 57733138 (2026-12-04): a pod that had served had no usable 22/tcp for about
    30 s (responses not logged). `runtime_gap` models it as `runtime: null` on a RUNNING
    pod for the next N GETs, then the same ports."""
    rp = FakeRunpod(gets_before_ssh=0)
    pod = rp.add_pod(ports=["22/tcp", "8443/tcp"])
    with client(rp) as c:
        before = c.get(f"/pods/{pod['id']}").json()
        ssh = _public(before, 22)
        assert ssh is not None
        rp.runtime_gap(pod["id"], 2)
        gap = [c.get(f"/pods/{pod['id']}").json() for _ in range(2)]
        after = c.get(f"/pods/{pod['id']}").json()
    for got in gap:
        contract.check(got, "PodClosed")
        assert got["status"] == "RUNNING"
        assert got["runtime"] is None and got["ssh"]["direct"] is None
    contract.check(after, "PodClosed")
    assert _public(after, 22) == ssh and _public(after, 8443) == _public(before, 8443)
    assert after["ssh"]["direct"]["port"] == ssh[1]


def test_runtime_gap_can_keep_some_ports() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod(ports=["22/tcp", "8443/tcp"])
    rp.set_ports(pod["id"], "203.0.113.9", {22: 2222, 8443: 2443})
    rp.runtime_gap(pod["id"], 1, keep=(22,))
    with client(rp) as c:
        gap = c.get(f"/pods/{pod['id']}").json()
        after = c.get(f"/pods/{pod['id']}").json()
    contract.check(gap, "PodClosed")
    assert _public(gap, 22) == ("203.0.113.9", 2222) and _public(gap, 8443) is None
    assert _public(after, 8443) == ("203.0.113.9", 2443)


def test_unknown_ids_and_routes_give_the_live_404_texts() -> None:
    with client(FakeRunpod()) as c:
        assert_problem(c.get("/pods/fakepod999999"), 404, "pod not found")
        assert_problem(c.delete("/pods/fakepod999999"), 404, "pod not found")
        assert_problem(c.delete("/network-volumes/fakevol999999"), 404, "network volume not found")
        assert_problem(c.get("/queued-pods/zz9madeup0001"), 404, "queued pod not found")
        assert_problem(c.delete("/queued-pods/zz9madeup0001"), 404, "queued pod not found")
        assert_problem(c.get("/networkvolumes"), 404, "The requested path was not found.")
        v1 = c.get("https://api.runpod.test/v1/pods")
        assert v1.status_code == 404 and v1.json() == {"message": "Not Found"}
        moved = c.get("/pods/")
        assert moved.status_code == 301 and moved.headers["location"] == "/v2/pods"


# --- create -------------------------------------------------------------------------------


def test_a_create_answers_201_with_a_provisioning_pod_built_from_the_body() -> None:
    rp = FakeRunpod(cost_per_hr=4.36)
    body = good_body(gpu={"id": L40S, "count": 4, "minCudaVersion": "13.0"}, disk=250)
    body["dataCenterIds"] = ["US-TX-3", "US-TX-4"]
    with client(rp) as c:
        r = c.post("/pods", json=body)
    assert r.status_code == 201, r.text
    pod = r.json()
    contract.check(pod, "PodClosed")
    assert pod["status"] == "PROVISIONING"
    assert pod["image"] == IMAGE and pod["disk"] == 250 and pod["cloud"] == "SECURE"
    assert pod["gpu"]["id"] == L40S and pod["gpu"]["count"] == 4
    assert pod["cost"] == 4.36
    assert pod["dataCenterId"] == "US-TX-3"
    assert pod["mounts"] == {}
    assert pod["entrypoint"] == ["bash", "-c"] and pod["cmd"] == ["echo start"]
    assert pod["env"] == body["env"] and pod["ports"] == ["22/tcp"]
    assert pod["runtime"] is None
    assert rp.pods[pod["id"]]["status"] == "RUNNING"
    assert rp.bodies("POST", rest_path("/pods")) == [body]


def test_a_create_without_datacenters_lands_in_the_default_one() -> None:
    rp = FakeRunpod()
    rp.data_center_id = None
    with client(rp) as c:
        assert c.post("/pods", json=good_body()).json()["dataCenterId"] is None


def test_a_v1_create_body_is_422_and_creates_nothing() -> None:
    rp = FakeRunpod()
    with client(rp) as c:
        body = assert_problem(c.post("/pods", json=v1_body()), 422, "Request validation failed.")
    assert body["errors"] and any("imageName" in e for e in body["errors"])
    assert rp.pods == {}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (
            good_body(gpu={"id": L40S, "allowedCudaVersions": ["13.0"], "minCudaVersion": "13.0"}),
            400,
        ),
        ({k: v for k, v in good_body().items() if k != "gpu"}, 400),
        (good_body(gpu={"id": L40S, "count": 0}), 422),
        (good_body(queue={"bogus": 1}), 422),
        (good_body(interruptible=False), 422),
    ],
    ids=["allowed-and-min-cuda", "no-gpu-or-cpu", "zero-gpus", "bad-queue", "v1-key"],
)
def test_create_rules_past_and_within_the_schema(body: dict[str, Any], status: int) -> None:
    rp = FakeRunpod()
    with client(rp) as c:
        assert_problem(c.post("/pods", json=body), status)
    assert rp.pods == {}


def test_create_validation_can_be_switched_off() -> None:
    rp = FakeRunpod()
    rp.validate_creates = False
    with client(rp) as c:
        r = c.post("/pods", json={"name": "x", "gpu": {"id": L40S}})
    assert r.status_code == 201
    assert r.json()["gpu"]["count"] == 1


def test_a_body_over_the_size_cap_is_413() -> None:
    rp = FakeRunpod()
    big = good_body(cmd=["x" * MAX_CREATE_BYTES])
    with client(rp) as c:
        assert_problem(c.post("/pods", json=big), 413)
    assert rp.pods == {}


def test_queue_creates_answers_202_with_a_queued_pod_and_no_pod() -> None:
    rp = FakeRunpod()
    rp.queue_creates = True
    with client(rp) as c:
        r = c.post("/pods", json=good_body())
        assert r.status_code == 202
        entry = r.json()
        contract.check(entry, "QueuedPodClosed")
        assert entry["status"] == "QUEUED" and entry["name"] == good_body()["name"]
        assert rp.pods == {}
        assert c.delete(f"/queued-pods/{entry['id']}").status_code == 204
        again = c.get(f"/queued-pods/{entry['id']}").json()
    assert again["status"] == "CANCELLED" and again["resolvedAt"] is None


def test_edit_create_answer_changes_only_the_answer() -> None:
    rp = FakeRunpod()
    rp.check_responses = False

    def drop_cost(answer: dict[str, Any]) -> dict[str, Any]:
        del answer["cost"]
        return answer

    rp.edit_create_answer = drop_cost
    with client(rp) as c:
        pod = c.post("/pods", json=good_body()).json()
    assert "cost" not in pod and rp.pods[pod["id"]]["cost"] == 1.09


# --- delete, volumes, injected errors -----------------------------------------------------


def test_deletes_answer_204_without_a_body() -> None:
    rp = FakeRunpod()
    pod, vol = rp.add_pod(), rp.add_volume()
    with client(rp) as c:
        r = c.delete(f"/pods/{pod['id']}")
        assert (r.status_code, r.content) == (204, b"")
        r = c.delete(f"/network-volumes/{vol['id']}")
        assert (r.status_code, r.content) == (204, b"")
    assert rp.pods == {} and rp.volumes == {}


def test_delete_refusals() -> None:
    rp = FakeRunpod()
    pod, vol = rp.add_pod(), rp.add_volume()
    rp.rest_delete_status = 403
    rp.volume_delete_status = 409
    with client(rp) as c:
        assert_problem(c.delete(f"/pods/{pod['id']}"), 403)
        assert_problem(c.delete(f"/network-volumes/{vol['id']}"), 409)
    assert pod["id"] in rp.pods and vol["id"] in rp.volumes


def test_injected_failures_are_problem_json() -> None:
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [
        (400, "There are no instances currently available"),
        Problem(409, "concurrency", code="GPU_CONCURRENCY_EXCEEDED"),
        Problem(429, "slow down", headers={"Retry-After": "12"}),
        503,
    ]
    with client(rp) as c:
        assert_problem(
            c.post("/pods", json=good_body()), 400, "There are no instances currently available"
        )
        r = c.post("/pods", json=good_body())
        assert r.status_code == 409 and r.json()["code"] == "GPU_CONCURRENCY_EXCEEDED"
        contract.check(r.json(), "ConflictResponseClosed")
        r = c.post("/pods", json=good_body())
        assert r.status_code == 429 and r.headers["retry-after"] == "12"
        assert_problem(c.post("/pods", json=good_body()), 503)
        assert c.post("/pods", json=good_body()).status_code == 201
    assert len(rp.bodies("POST", rest_path("/pods"))) == 5


@pytest.mark.parametrize("path", ["/v1/pods", "/pods", "/v1/networkvolumes", "pods"])
def test_fail_and_bodies_refuse_paths_the_fake_does_not_serve(path: str) -> None:
    rp = FakeRunpod()
    with pytest.raises(ValueError):
        rp.fail[("POST", path)] = [500]
    with pytest.raises(ValueError):
        rp.fail.update({("POST", path): [500]})
    with pytest.raises(ValueError):
        rp.bodies("POST", path)
    assert rp.bodies("POST", "/graphql") == []


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/pods/fakepod000001/action", {"action": "stop"}),
        ("POST", "/pods/fakepod000001/action", {"action": "terminate"}),
        ("POST", "/pods/fakepod000001/stop", None),
    ],
)
def test_stop_start_restart_and_action_routes_fail_the_test(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    rp = FakeRunpod()
    rp.add_pod()
    with client(rp) as c, pytest.raises(AssertionError, match="never stop"):
        c.request(method, path, json=body)


# --- GraphQL --------------------------------------------------------------------------------


def test_graphql_routes_by_path_and_answers_validation_errors_with_400() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    with client(rp) as c:
        r = c.post("https://api.runpod.test/graphql", json={"query": "query { myself { id } }"})
        assert r.status_code == 400
        assert r.json()["errors"][0]["extensions"]["code"] == "GRAPHQL_VALIDATION_FAILED"
        r = c.post(
            "https://api.runpod.test/graphql",
            json={"query": "query { dataCenters { id } }"},
        )
        assert r.status_code == 400  # stock is None: not understood
        rp.stock = ["error", ["US-TX-3"]]
        r = c.post(
            "https://api.runpod.test/graphql", json={"query": "query { dataCenters { id } }"}
        )
        assert r.status_code == 200 and r.json()["errors"]
        r = c.post(
            "https://api.runpod.test/graphql", json={"query": "query { dataCenters { id } }"}
        )
        assert r.status_code == 200 and r.json()["data"]["dataCenters"]
        r = c.post(
            "https://api.runpod.test/graphql",
            json={
                "query": "mutation T($podId: String!) { podTerminate(input: {podId: $podId}) }",
                "variables": {"podId": pod["id"]},
            },
        )
        assert r.status_code == 200
    assert rp.pods == {}


# --- Loom's create bodies (§4.2) ----------------------------------------------------------
#
# These check the body the bench provider really builds. They fail until the provider
# moves to v2 (docs/runpod-v2-migration-spec.md §6.1); they are not marked xfail.

EXPERIMENTS = ROOT / "bench" / "experiments"


@pytest.fixture
def s3(moto_aws: None) -> Any:
    client = boto3.client("s3", region_name=REGION)
    client.create_bucket(Bucket=BUCKET)
    return client


V2_BODY_KEYS = {"name", "image", "cloud", "gpu", "disk", "ports", "entrypoint", "cmd", "env"}


def bench_body(p: Any, req: Any, **kw: Any) -> dict[str, Any]:
    ttl_at = datetime(2026, 12, 3, 12, 0, tzinfo=UTC) + timedelta(hours=1)
    body: dict[str, Any] = p.pod_body(
        req,
        name=p.pod_name("0f1e2d3c-aaaa-bbbb-cccc-000000000001", ttl_at),
        experiment="0f1e2d3c-aaaa-bbbb-cccc-000000000001",
        ttl_at=ttl_at,
        pubkey="ssh-ed25519 AAAAfake loom",
        **kw,
    )
    return body


def assert_v2_body(
    body: dict[str, Any], *, gpus: int, start_ssh: bool, dcs: list[str] | None
) -> None:
    contract.check(body, "CreatePodRequest", what="bench create body")
    expected = (
        V2_BODY_KEYS
        | ({"startSsh"} if start_ssh else set())
        | ({"dataCenterIds"} if dcs else set())
    )
    assert set(body) == expected
    assert body["cloud"] == "SECURE"
    assert body["gpu"] == {"id": L40S, "count": gpus, "minCudaVersion": "13.0"}
    assert body["entrypoint"] == ["bash", "-c"]
    (script,) = body["cmd"]
    assert script.startswith("#!") or "TTL_EPOCH=" in script
    assert body.get("startSsh", False) is start_ssh
    assert body.get("dataCenterIds") == dcs
    assert len(json.dumps(body).encode()) < MAX_CREATE_BYTES


def test_the_bench_default_body_is_a_v2_create_request(s3: Any, tmp_path: Path) -> None:
    p = provider(FakeRunpod(), s3, tmp_path)
    body = bench_body(p, request())
    assert_v2_body(body, gpus=1, start_ssh=True, dcs=None)
    assert body["image"] == IMAGE and body["disk"] == 80 and body["ports"] == ["22/tcp"]


def test_the_bench_body_restricted_to_the_specs_datacenters(s3: Any, tmp_path: Path) -> None:
    spec = RunpodProviderSpec(kind="runpod", data_center_ids=["US-TX-3", "US-TX-4"])
    p = provider(FakeRunpod(), s3, tmp_path, spec=spec)
    assert_v2_body(bench_body(p, request()), gpus=1, start_ssh=True, dcs=["US-TX-3", "US-TX-4"])
    steered = bench_body(p, request(), data_centers=["US-TX-4"])
    assert_v2_body(steered, gpus=1, start_ssh=True, dcs=["US-TX-4"])


def test_the_bench_body_without_the_account_key_sends_no_start_ssh(s3: Any, tmp_path: Path) -> None:
    p = provider(
        FakeRunpod(), s3, tmp_path, settings=provider_settings(authorize_account_key=False)
    )
    assert_v2_body(bench_body(p, request()), gpus=1, start_ssh=False, dcs=None)


def test_the_shipped_70b_body_is_a_4x_l40s_v2_create_request(s3: Any, tmp_path: Path) -> None:
    exp = load_experiment(EXPERIMENTS / "llama-3.3-70b-tp4-runpod.yaml")
    assert isinstance(exp.provider, RunpodProviderSpec)
    p = provider(FakeRunpod(), s3, tmp_path, spec=exp.provider)
    body = bench_body(p, request(instance_type="l40s-x4", gpus=4, disk_gb=250))
    assert_v2_body(body, gpus=4, start_ssh=True, dcs=None)
    assert body["disk"] == 250


# --- "good" fixtures of other test files ------------------------------------------------------


def test_the_reaper_tests_good_pods_and_volumes_are_v2() -> None:
    """The pods and volumes the reaper tests build as "good" records are v2 records: the
    fake serves them (and checks each answer) without a contract error."""
    from .test_runpod_reaper_lambda import loom_pod
    from .test_runpod_reaper_serving import OLD, bench_pod, serving_pod

    rp = FakeRunpod()
    loom_pod(rp, 1790000000, "aaaaaa")
    serving_pod(rp, OLD, "bbbbbb")
    bench_pod(rp, datetime.now(UTC) + timedelta(hours=1), "cccccc")
    rp.add_volume(name="loom-bench-vol-0123abcd-1790000000-dddddd")
    with client(rp) as c:
        pods = c.get("/pods", params={"includeClusterPods": "true", "limit": "1000"}).json()
        contract.check(pods, "ListPodsResponseClosed")
        for pod in pods["pods"]:
            contract.check(c.get(f"/pods/{pod['id']}").json(), "PodClosed")
        contract.check(c.get("/network-volumes").json(), "ListNetworkVolumesResponseClosed")
    assert rp.contract_errors == []
