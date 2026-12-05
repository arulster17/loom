"""The fake RunPod against real RunPod REST v2 pods (docs/runpod-v2-migration-spec.md §6.2,
§9 step 7).

`runpod_v2_pods/` holds two real `GET /v2/pods/{id}` answers from the 2026-12-04 smokes,
redacted (its README says how). The vendored schema is open about what RunPod really
sends, so these tests compare shapes with the real answers instead: the fake's reads,
listings and create answers carry the same keys at every level with the same JSON types
(`runpod_contract.shape_diff`), and Loom's readers get what they need from the real pods.
A redaction guard reads every file in the directory and keeps account identifiers out
of them.
"""

from __future__ import annotations

import ipaddress
import json
import re
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import httpx
import pytest

from loom_bench.providers import runpod_contract as contract
from loom_bench.providers import runpod_reaper_lambda as rl
from loom_bench.providers.runpod import _answer_mismatch, _data_center, _positive_cost
from loom_bench.providers.runpod_api import check_pod_id, public_port, public_ssh, usd_to_micros
from loom_bench.providers.runpod_fake import (
    REAL_PODS,
    REST,
    RUNPOD_HTTP_ENTRY,
    create_response_fixture,
    real_pod,
)
from loom_bench.providers.runpod_reaper import created_at, pod_ttl

from .fakes import FakeRunpod

L40S = "NVIDIA L40S"
IMAGE = "vllm/vllm-openai@sha256:8a69ffad015f138d7170c4ddc429e230a3bc1c1719f67e14324749df200a4b90"
# The fields a create answer differs in from a read (`create_response_fixture`).
CREATE_FIELDS = {"status", "actions", "startedAt", "runtime", "ssh"}


def client(rp: FakeRunpod) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(rp.handle), base_url=REST)


def body(**kw: Any) -> dict[str, Any]:
    """A create body shaped like the bench's (§4.2)."""
    out: dict[str, Any] = {
        "name": "loom-bench-0f1e2d3c-1790000000-abc123",
        "image": IMAGE,
        "cloud": "SECURE",
        "gpu": {"id": L40S, "count": 1, "minCudaVersion": "13.0"},
        "disk": 80,
        "ports": ["22/tcp"],
        "entrypoint": ["bash", "-c"],
        "cmd": ["echo start"],
        "env": {"LOOM_MANAGED": "true", "LOOM_TTL": "1790000000"},
        "startSsh": True,
    }
    out.update(kw)
    return out


def http_last(pod: dict[str, Any]) -> dict[str, Any]:
    """`pod` with RunPod's http entry after its own ports, as run 3 of 2026-12-04 listed
    them (its pod JSON is not saved here)."""
    ports = pod["runtime"]["ports"]
    http = [p for p in ports if p["type"] == "http"]
    rest = [p for p in ports if p["type"] != "http"]
    return {**pod, "runtime": {**pod["runtime"], "ports": rest + http}}


def unmapped(pod: dict[str, Any]) -> dict[str, Any]:
    """`pod` as a listing (or a read before its ports are mapped) answers it."""
    return {**pod, "runtime": None, "ssh": {**pod["ssh"], "direct": None}}


# --- the real pods ------------------------------------------------------------------------


@pytest.mark.parametrize("name", REAL_PODS)
def test_the_real_pods_are_closed_v2_pods(name: str) -> None:
    pod = real_pod(name)
    contract.check(pod, "PodClosed", what=name)
    assert pod["status"] == "RUNNING" and pod["mounts"] == {}
    assert pod["runtime"]["ports"] and pod["ssh"]["direct"]


def test_real_pod_names_and_fresh_copies() -> None:
    a = real_pod()
    a["runtime"] = None
    assert real_pod()["runtime"] is not None
    assert real_pod("running_no_datacenter")["dataCenterId"] is None
    with pytest.raises(KeyError):
        real_pod("nope")


# The RFC 5737 documentation ranges: the only addresses a redacted fixture may hold.
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
SECRETS = re.compile(
    r"rpa_[A-Za-z0-9]|\bhf_[A-Za-z0-9]{6}|AKIA[A-Z0-9]{12}|ssh-(?:ed25519|rsa) AAAA|-----BEGIN"
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Mixed letters and digits, 12 or more: what a random account id or key looks like.
RANDOM_ID = re.compile(r"\b(?=[A-Za-z_]*\d)(?=\d*[A-Za-z])[A-Za-z0-9_]{12,}\b")
# Words of that shape in Loom's own pod_start.sh (`cmd`, `args`).
SCRIPT_WORDS = {"PROC1_ENVIRON", "X11Forwarding"}


def strings(value: Any) -> list[str]:
    """Every key and string in `value`, with `args` (a JSON string) decoded as well."""
    if isinstance(value, dict):
        out = list(value)
        for key, item in value.items():
            out += strings(json.loads(item) if key == "args" and item else item)
        return out
    if isinstance(value, list):
        return [s for item in value for s in strings(item)]
    return [value] if isinstance(value, str) else []


POD_DIR = resources.files("loom_bench.providers").joinpath("runpod_v2_pods")
POD_FILES = sorted(p.name for p in POD_DIR.iterdir() if p.name.endswith(".json"))


def test_every_pod_file_is_a_real_pod() -> None:
    """A file added to `runpod_v2_pods/` is in `REAL_PODS`, so the redaction guard below,
    which reads every `*.json` there, and the shape tests both see it."""
    assert sorted(f"{name}.json" for name in REAL_PODS) == POD_FILES


@pytest.mark.parametrize("fname", POD_FILES)
def test_the_real_pods_are_redacted(fname: str) -> None:
    """No account identifiers in any file of `runpod_v2_pods/`: documentation IPs only,
    env values `<redacted>`, fake pod ids, RunPod's example proxy suffix, nothing shaped
    like a key, an email or a random id beyond those and the (public) image digest. (A
    saved create answer, whose `ssh.direct` is null, would need the `root@` check made
    tolerant of that, not skipped.)"""
    text = POD_DIR.joinpath(fname).read_text(encoding="utf-8")
    pod = json.loads(text)
    words = "\n".join(strings(pod))
    for ip in IPV4.findall(text) + IPV4.findall(words):
        assert any(ipaddress.ip_address(ip) in net for net in DOC_NETS), ip
    assert pod["env"] and set(pod["env"].values()) == {"<redacted>"}
    assert re.fullmatch(r"podredacted\d{3}", pod["id"])
    assert pod["ssh"]["proxy"]["username"] == f"{pod['id']}-64411eb2"
    assert SECRETS.findall(text) == [] and SECRETS.findall(words) == []
    allowed_at = {f"{pod['id']}-64411eb2@ssh.runpod.io", f"root@{pod['ssh']['direct']['host']}"}
    assert set(EMAIL.findall(words)) <= allowed_at
    digest = IMAGE.rsplit(":", 1)[1]
    assert set(RANDOM_ID.findall(words)) <= {pod["id"], digest} | SCRIPT_WORDS


@pytest.mark.parametrize("name", REAL_PODS)
def test_loom_reads_what_it_needs_from_the_real_pods(name: str) -> None:
    """Every field the bench reads, from the real answers: the SSH address (past RunPod's
    own http entry, wherever it is listed), the datacenter (null in run 2), cost, gpu and
    cloud, the id, the reaper's `mounts`, `createdAt` and the name's TTL."""
    pod = real_pod(name)
    direct = pod["ssh"]["direct"]
    assert pod["runtime"]["ports"][0]["type"] == "http"  # first in both files, not always live
    assert public_ssh(pod) == (direct["host"], direct["port"])
    assert public_ssh(http_last(pod)) == (direct["host"], direct["port"])  # run 3's order
    assert public_port(pod, pod["runtime"]["ports"][0]["private"]) is None
    assert _data_center(pod) == {"running": "EU-NL-1", "running_no_datacenter": None}[name]
    assert _positive_cost(pod["cost"]) == 1.09 and usd_to_micros(pod["cost"]) == 1_090_000
    assert _answer_mismatch(pod, body()) is None
    assert check_pod_id(pod["id"]) == pod["id"]
    assert rl._mounted_volume_ids(pod) == set()
    assert created_at(pod) == rl._created_at(pod)
    assert created_at(pod) is not None and created_at(pod).date() == datetime(2026, 12, 4).date()
    match = rl.pod_name_re("loom-bench").match(pod["name"])
    assert match is not None
    ttl = datetime.fromtimestamp(int(match["ttl"]), UTC)
    assert pod_ttl(pod) == ttl  # the env's LOOM_TTL is redacted: the name's epoch counts


# --- the fake against them ----------------------------------------------------------------


def test_shape_diff_compares_keys_and_types_not_values() -> None:
    real = real_pod()
    assert contract.shape_diff(real_pod(), real) == []
    assert contract.shape_diff({**real, "name": "other", "cost": 4.36}, real) == []
    assert contract.shape_diff({**real, "cost": 1}, real) == ["$.cost: integer, real number"]
    assert contract.shape_diff({**real, "dataCenterId": None}, real) == [
        "$.dataCenterId: null, real string"
    ]
    missing = {k: v for k, v in real.items() if k != "tags"}
    assert contract.shape_diff(missing, real) == ["$.tags: missing (the real answer has it)"]
    old = {**real, "runtime": {**real["runtime"], "ports": [{"private": 22, "publicPort": 1}]}}
    assert contract.shape_diff(old, real) == [
        "$.runtime.ports[0].ip: missing (the real answer has it)",
        "$.runtime.ports[0].public: missing (the real answer has it)",
        "$.runtime.ports[0].type: missing (the real answer has it)",
        "$.runtime.ports[0].publicPort: not in the real answer",
    ]
    # `env` is a map: its names are free, its values strings.
    assert contract.shape_diff({**real, "env": {"OTHER": "x"}}, real) == []
    assert contract.shape_diff({**real, "env": {"OTHER": 1}}, real) == [
        "$.env.OTHER: integer, real string"
    ]


def test_a_read_of_a_created_pod_is_shaped_like_the_real_one() -> None:
    """A create, then a GET by id once the ports are mapped: the real answer's keys and
    types throughout, `runtime` included (cpu, gpus, memory, and RunPod's http entry,
    first by default)."""
    rp = FakeRunpod(gets_before_ssh=0)
    with client(rp) as c:
        created = c.post("/pods", json=body())
        assert created.status_code == 201, created.text
        got = c.get(f"/pods/{created.json()['id']}").json()
    assert contract.shape_diff(got, real_pod()) == []
    # Run 2 differs only where the real pods differ: its datacenter was null.
    assert contract.shape_diff(got, real_pod("running_no_datacenter")) == [
        "$.dataCenterId: string, real null"
    ]
    assert got["runtime"]["ports"][0] == RUNPOD_HTTP_ENTRY
    assert public_ssh(got) == (got["ssh"]["direct"]["host"], got["ssh"]["direct"]["port"])
    assert len(got["runtime"]["gpus"]) == 1


def test_a_read_can_list_the_http_entry_last_as_run_3_did() -> None:
    """`http_entry_last`: RunPod's entry after the pod's own ports, the order of run 3 of
    2026-12-04. The shape is the real one's and the SSH address the same."""
    rp = FakeRunpod(gets_before_ssh=0)
    rp.http_entry_last = True
    with client(rp) as c:
        pod_id = c.post("/pods", json=body()).json()["id"]
        got = c.get(f"/pods/{pod_id}").json()
    ports = got["runtime"]["ports"]
    assert ports[-1] == RUNPOD_HTTP_ENTRY and ports[0]["private"] == 22
    assert contract.shape_diff(got, http_last(real_pod())) == []
    assert public_ssh(got) == (got["ssh"]["direct"]["host"], got["ssh"]["direct"]["port"])


def test_a_read_of_an_added_pod_is_shaped_like_the_real_one() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod(env={"LOOM_MANAGED": "true"})
    rp.set_ports(pod["id"], "203.0.113.9", {22: 2222})
    with client(rp) as c:
        got = c.get(f"/pods/{pod['id']}").json()
    assert contract.shape_diff(got, real_pod()) == []


def test_four_gpus_read_four_gpu_entries() -> None:
    rp = FakeRunpod(gets_before_ssh=0)
    with client(rp) as c:
        pod_id = c.post("/pods", json=body(gpu={"id": L40S, "count": 4})).json()["id"]
        got = c.get(f"/pods/{pod_id}").json()
    assert got["runtime"]["gpus"] == [{"util": 0, "memoryUtil": 0}] * 4


def test_listings_and_unmapped_reads_are_the_real_pod_without_runtime() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod(env={"LOOM_MANAGED": "true"})
    with client(rp) as c:
        before = c.get(f"/pods/{pod['id']}").json()  # RUNNING, ports not mapped yet
        rp.set_ports(pod["id"], "203.0.113.9", {22: 2222})
        (listed,) = c.get("/pods").json()["pods"]
    want = unmapped(real_pod())
    assert contract.shape_diff(before, want) == []
    assert contract.shape_diff(listed, want) == []


def test_the_create_answer_is_the_real_pod_as_a_create_answers_it() -> None:
    """`create_response_fixture` is `real_pod()` but for the create's own fields, and the
    fake's 201 answers are shaped like it."""
    fixture, real = create_response_fixture(), real_pod()
    assert {k: v for k, v in fixture.items() if k not in CREATE_FIELDS} == {
        k: v for k, v in real.items() if k not in CREATE_FIELDS
    }
    assert fixture["ssh"]["proxy"] == real["ssh"]["proxy"]
    assert fixture["status"] == "PROVISIONING" and fixture["startedAt"] is None
    want = {**unmapped(real), "startedAt": None}
    assert contract.shape_diff(fixture, want) == []
    rp = FakeRunpod()
    with client(rp) as c:
        answer = c.post("/pods", json=body()).json()
    assert contract.shape_diff(answer, want) == []
