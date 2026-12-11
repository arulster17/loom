"""RunpodProvider against FakeRunpod (REST/GraphQL), moto S3 and FakePodExec (SSH)."""

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import boto3
import httpx
import pytest
from pydantic import ValidationError

from loom_bench.engines import engine_process_argv, render_launch
from loom_bench.experiment import EXPERIMENTS_DIR, RunpodProviderSpec, expand, load_experiment
from loom_bench.jobs import (
    EvalJob,
    EvalJobResult,
    EvalTaskResult,
    LoadJob,
    LoadJobResult,
    TokenizerSpec,
)
from loom_bench.prices import load_prices
from loom_bench.providers import runpod as runpod_mod
from loom_bench.providers.base import EngineStartFailed, HostLost, HostRequest
from loom_bench.providers.runpod import (
    GONE_STATES,
    MAX_START_CMD_BYTES,
    RunpodProvider,
    RunpodSettings,
    check_url,
    load_runpod_settings,
)
from loom_bench.providers.runpod_api import REST_URL, RunpodApiError
from loom_bench.providers.runpod_ssh import RemoteCommandError, SshTarget
from loom_bench.providers.weights import checkpoint_sizes, fetch_bytes
from loom_bench.quality.sanity import SanityResult
from loom_bench.quality.suite import Suite
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.records import LoadMode, Market
from loom_bench.registry import load_registry
from loom_bench.runner import _host_request
from loom_bench.workloads import load_profile
from loom_bench.workloads.profiles import ChatDatasetProfile

from .conftest import BUCKET, REGION
from .fakes import (
    FakePodExec,
    FakeRunpod,
    Problem,
    engine_stdout,
    ok,
    placement_stdout,
    rest_path,
    script_array,
    script_pairs,
    script_var,
)

VLLM = "vllm/vllm-openai@sha256:8a69ffad015f138d7170c4ddc429e230a3bc1c1719f67e14324749df200a4b90"
QWEN = load_registry().get("qwen3-8b")
FP8_REPO, FP8_REV = "RedHatAI/Qwen3-8B-FP8-dynamic", "05233ce1e0565b5fdc9cfa000ab840152ed30c70"
SGLANG = "lmsysorg/sglang@sha256:b1259f3ea3275f66237c498ea388919729018bc9f01c3d638391e06e2cf3f469"
# 80 GB of container disk at $0.10/GB-month over 730 h = 10_958.9 micros/h.
DISK_80 = Fraction(100_000 * 80, 730)
L40S_X1 = 1_090_000


async def no_sleep(s: float) -> None:
    await asyncio.sleep(0)


def locked(extra: str) -> str:
    return f"pkg-{extra or 'base'}==1.0 --hash=sha256:{'0' * 64}\n"


@pytest.fixture
def s3(moto_aws: None) -> Any:
    client = boto3.client("s3", region_name=REGION)
    client.create_bucket(Bucket=BUCKET)
    return client


@pytest.fixture
def fake() -> FakeRunpod:
    return FakeRunpod(gets_before_ssh=0)


def settings(**kw: Any) -> RunpodSettings:
    return RunpodSettings(bucket=BUCKET, owner="arul", poll_interval_s=0.01, **kw)


def provider(
    fake: FakeRunpod,
    s3: Any,
    tmp_path: Path,
    *,
    ssh: FakePodExec | None = None,
    spec: RunpodProviderSpec | None = None,
    **kw: Any,
) -> RunpodProvider:
    return RunpodProvider(
        kw.pop("settings", None) or settings(),
        spec=spec or RunpodProviderSpec(kind="runpod"),
        api=fake.api(),
        prices=load_prices(),
        s3=s3,
        ssh=ssh or FakePodExec(),
        requirements=locked,
        sleep=kw.pop("sleep", no_sleep),
        ssh_dir=tmp_path / "ssh",
        **kw,
    )


def request(**kw: Any) -> HostRequest:
    base: dict[str, Any] = {
        "cloud": "runpod",
        "region": "secure",
        "instance_type": "l40s-x1",
        "market": Market.ON_DEMAND,
        "gpus": 1,
        "disk_gb": 80,
        "image": VLLM,
        "ttl_s": 2400,
        "tags": {"loom:experiment": "0f1e2d3c-aaaa-bbbb-cccc-000000000001", "team": "bench"},
    }
    return HostRequest(**{**base, **kw})


def vllm_launch() -> Any:
    return render_launch(load_registry().get("qwen3-8b"))


# --- provisioning ---------------------------------------------------------------------


async def test_the_shipped_70b_spec_renders_a_4x_l40s_tp4_pod(fake, s3, tmp_path) -> None:
    """The Llama 3.3 70B RunPod spec end to end through expansion, the runner's host
    request and the provider: 4x L40S Secure, 250 GB of container disk, CUDA 13.0, and
    vLLM at tensor parallel 4 with the llama3_json tool parser on loopback."""
    exp = load_experiment(EXPERIMENTS_DIR / "llama-3.3-70b-tp4-runpod.yaml")
    (cell,) = expand(exp, load_registry())
    req = _host_request(exp, cell, uuid.UUID("0f1e2d3c-aaaa-bbbb-cccc-000000000001"))
    assert isinstance(exp.provider, RunpodProviderSpec)
    fake.cost_per_hr = 4.36  # per pod (4x L40S), as prices.yaml lists it
    await provider(fake, s3, tmp_path, spec=exp.provider).provision(req)

    (body,) = fake.bodies("POST", rest_path("/pods"))
    # v2 (D1, D5): one GPU type, its count, and the CUDA floor; no mounts.
    assert body["gpu"] == {"id": "NVIDIA L40S", "count": 4, "minCudaVersion": "13.0"}
    assert body["disk"] == 250 and "mounts" not in body
    assert body["image"] == VLLM
    weights_gb = load_registry().get("llama-3.3-70b-instruct").hf.size_bytes / 1e9
    assert weights_gb + 35 <= body["disk"]  # the planner's headroom rule

    argv = engine_process_argv(cell.launch, host="127.0.0.1")
    assert argv[argv.index("--tensor-parallel-size") + 1] == "4"
    assert argv[argv.index("--tool-call-parser") + 1] == "llama3_json"
    assert "--enable-auto-tool-choice" in argv
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    # The EAGLE3 draft is declared in the config (hashed) and staged with the weights,
    # since the engine runs offline.
    spec = json.loads(argv[argv.index("--speculative-config") + 1])
    assert spec["method"] == "eagle3" and spec["num_speculative_tokens"] == 3
    p = provider(fake, s3, tmp_path, spec=exp.provider)
    weights = p.weights.plan("pod", cell.launch, warm=False)
    script = p.engine_script(cell.launch, warm=False, weights=weights)
    assert script_pairs(script, "FETCH_WEIGHTS") == [
        (cell.spec.hf.repo, cell.spec.hf.revision),
        (spec["model"], spec["revision"]),
    ]
    assert script_array(script, "CACHED_WEIGHTS") == []


async def test_pod_body_is_secure_on_demand_with_safety_rails(fake, s3, tmp_path) -> None:
    before = datetime.now(UTC)
    host = await provider(fake, s3, tmp_path).provision(request())

    (body,) = fake.bodies("POST", rest_path("/pods"))
    # The v2 create body, field by field (spec §4.2): nothing else, so no v1 key
    # (interruptible, computeType, volumeInGb, ...), no mounts, queue or template.
    assert set(body) == {
        "name",
        "image",
        "cloud",
        "gpu",
        "disk",
        "ports",
        "entrypoint",
        "cmd",
        "env",
        "startSsh",
    }
    assert body["cloud"] == "SECURE"
    assert body["gpu"] == {"id": "NVIDIA L40S", "count": 1, "minCudaVersion": "13.0"}
    assert body["disk"] == 80
    assert body["ports"] == ["22/tcp"]
    assert body["image"] == VLLM
    assert body["entrypoint"] == ["bash", "-c"]
    assert body["startSsh"] is True  # authorize_account_key is on by default

    ttl = int(host.ttl_at.timestamp())
    assert host.ttl_at - host.launched_at == timedelta(seconds=2400)
    assert host.launched_at >= before
    assert re.fullmatch(rf"loom-bench-0f1e2d3c-{ttl}-[0-9a-f]{{6}}", body["name"])
    (start,) = body["cmd"]
    assert f"TTL_EPOCH={ttl}" in start
    assert len(start.encode()) <= MAX_START_CMD_BYTES
    assert host.info["tags"]["loom:pod-name"] == body["name"]
    assert host.info["tags"]["team"] == "bench"
    assert host.info["gpu_type_id"] == "NVIDIA L40S"


async def test_start_ssh_is_sent_only_with_authorize_account_key(fake, s3, tmp_path) -> None:
    # v2 injects the account's registered key (PUBLIC_KEY) only when asked (D5).
    p = provider(fake, s3, tmp_path, settings=settings(authorize_account_key=False))
    await p.provision(request())
    (body,) = fake.bodies("POST", rest_path("/pods"))
    assert "startSsh" not in body
    assert script_var(body["cmd"][0], "AUTHORIZE_ACCOUNT_KEY") == "0"


async def test_pod_env_holds_only_the_secret_reference_loom_values_and_a_public_key(
    fake, s3, tmp_path
) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    (body,) = fake.bodies("POST", rest_path("/pods"))
    env = body["env"]
    assert env["HF_TOKEN"] == "{{ RUNPOD_SECRET_hf_token }}"
    assert env["LOOM_MANAGED"] == "true"
    assert env["LOOM_TTL"] == str(int(host.ttl_at.timestamp()))
    assert env["LOOM_SSH_PUBKEY"].startswith("ssh-ed25519 ")
    assert env["LOOM_SSH_PUBKEY"] == p._keypair()[1]
    assert set(env) - {"HF_TOKEN"} <= {k for k in env if k.startswith("LOOM_")}
    # The public key is random base64, so it may contain "aws" or "http" by chance:
    # check every other value, and the key's own shape above.
    checked = {k: v for k, v in env.items() if k != "LOOM_SSH_PUBKEY"}
    assert "aws" not in json.dumps(checked).lower()
    assert not [k for k in env if "aws" in k.lower()]
    assert "RUNPOD_SECRET_aws" not in json.dumps(body)
    for value in checked.values():
        assert "http" not in value
    start = body["cmd"][0]
    assert "X-Amz" not in start and "RUNPOD_SECRET" not in start


async def test_ssh_key_stays_in_the_ssh_dir(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    await p.provision(request())
    key, pub = p._keypair()
    assert key.parent.parent == tmp_path / "ssh"
    assert oct((tmp_path / "ssh").stat().st_mode & 0o777) == "0o700"
    assert pub in (key.with_suffix(".pub")).read_text()


async def test_accrual_is_the_api_price_and_disk_and_as_run_is_observed(fake, s3, tmp_path) -> None:
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.hourly_micros == L40S_X1 + 10_959  # disk rounded up
    assert host.as_run_micros == round(L40S_X1 + DISK_80)  # 1_100_958.9 -> half up
    basis = host.price_basis
    assert basis is not None
    assert basis.source == "observed_api"
    assert basis.market is Market.ON_DEMAND
    assert basis.availability_zone == "EUR-IS-2"
    assert basis.storage_gb == 80
    assert basis.observed_at == host.launched_at
    assert host.info["accrual_basis"]["api_micros_per_hour"] == L40S_X1


@pytest.mark.parametrize(
    ("cost", "accrued", "as_run"),
    [(1.2, 1_200_000, 1_200_000), (0.99, L40S_X1, 990_000)],
)
async def test_accrual_uses_the_higher_of_api_and_prices_yaml(
    s3, tmp_path, cost, accrued, as_run
) -> None:
    fake = FakeRunpod(cost_per_hr=cost, gets_before_ssh=0)
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.hourly_micros == accrued + 10_959
    assert host.as_run_micros == round(as_run + DISK_80)


def edit_answer(fake: FakeRunpod, **fields: Any) -> None:
    """Every create answer (the 201 body, not the stored pod) gets `fields`; a value of
    `DROP` removes the key."""

    def edit(answer: dict[str, Any]) -> dict[str, Any]:
        for k, v in fields.items():
            if v is DROP:
                answer.pop(k, None)
            else:
                answer[k] = v
        return answer

    fake.edit_create_answer = edit


DROP = object()


@pytest.mark.parametrize("bad", [0, None, "1.09", True, -1.0, DROP])
async def test_a_pod_without_a_positive_cost_is_refused(s3, tmp_path, bad) -> None:
    """D10: `cost` is required by v2's schema, so a missing or unusable one means the
    answer is not what Loom understands; with it the price guard would be off. The pod
    is read once more, then refused and terminated (v1 fell back to prices.yaml)."""
    fake = FakeRunpod(gets_before_ssh=0)
    fake.check_responses = False  # the answers break the schema on purpose
    edit_answer(fake, cost=bad)
    original = fake._running

    def running(pod: dict[str, Any], pod_id: str) -> None:
        original(pod, pod_id)
        if bad is DROP:
            pod.pop("cost")
        else:
            pod["cost"] = bad

    fake._running = running  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="cost"):
        await provider(fake, s3, tmp_path).provision(request())
    assert fake.pods == {}  # terminated
    assert len(fake.bodies("DELETE", rest_path("/pods/fakepod000001"))) == 1
    assert len(fake.bodies("GET", rest_path("/pods/fakepod000001"))) == 1  # read once more


async def test_a_create_answer_without_cost_is_read_once_more(fake, s3, tmp_path) -> None:
    fake.check_responses = False
    edit_answer(fake, cost=DROP)  # the stored pod has its cost
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.hourly_micros == L40S_X1 + 10_959
    assert host.price_basis is not None and host.price_basis.source == "observed_api"
    assert len(fake.bodies("GET", rest_path(f"/pods/{host.host_id}"))) == 1
    assert host.host_id in fake.pods


async def test_a_failed_read_of_the_cost_refuses_the_pod(fake, s3, tmp_path) -> None:
    def edit(answer: dict[str, Any]) -> dict[str, Any]:
        answer["cost"] = 0
        fake.fail[("GET", rest_path(f"/pods/{answer['id']}"))] = [500] * 3
        return answer

    fake.edit_create_answer = edit
    with pytest.raises(RuntimeError, match="cost"):
        await provider(fake, s3, tmp_path).provision(request())
    assert fake.pods == {}


async def test_price_far_above_prices_yaml_terminates_the_pod(s3, tmp_path) -> None:
    fake = FakeRunpod(cost_per_hr=1.5, gets_before_ssh=0)  # > 1.09 x 1.25
    with pytest.raises(RuntimeError, match=r"above prices\.yaml"):
        await provider(fake, s3, tmp_path).provision(request())
    assert fake.pods == {}


L40S_X4 = 4_360_000


@pytest.mark.parametrize(("cost", "refused"), [(1.09, True), (4.36, False), (4.5, False)])
async def test_a_multi_gpu_pod_priced_per_gpu_is_refused(s3, tmp_path, cost, refused) -> None:
    """D10: v2's `cost` is assumed per pod (all GPUs), unverified for multi-GPU pods. A
    per-GPU reading would halve the spend count and blind the ratio guard, so a 4x pod
    whose cost x 4 is under 1.5 x the listed per-pod price is refused."""
    fake = FakeRunpod(cost_per_hr=cost, gets_before_ssh=0)
    p = provider(fake, s3, tmp_path)
    req = request(instance_type="l40s-x4", gpus=4)
    if refused:
        with pytest.raises(RuntimeError, match="per GPU"):
            await p.provision(req)
        assert fake.pods == {}
        # Its estimate is at the listed per-pod price; the event says it can be low if
        # RunPod bills the cost per GPU (cost x 4), without changing the rule.
        (refusal,) = [e for e in p.take_events() if e["kind"] == "pod_refused"]
        assert refusal["reason"] == "per_gpu_price"
        assert refusal["per_gpu_times_count_micros"] == 4 * round(cost * 1e6)
        assert "can be low" in refusal["estimate_note"]
    else:
        host = await p.provision(req)
        assert host.hourly_micros == max(round(cost * 1e6), L40S_X4) + 10_959
        assert host.host_id in fake.pods


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        ({"gpu": {"id": "NVIDIA L40", "count": 1, "vcpuCount": 16, "memory": 62}}, "gpu"),
        ({"gpu": {"id": "NVIDIA L40S", "count": 2, "vcpuCount": 32, "memory": 124}}, "gpu"),
        ({"gpu": DROP}, "gpu"),
        ({"cloud": "COMMUNITY"}, "cloud"),
    ],
)
async def test_a_create_answer_unlike_the_request_is_refused(
    fake, s3, tmp_path, fields, match
) -> None:
    """D5: the answer's gpu.id, gpu.count and cloud must equal what was sent."""
    edit_answer(fake, **fields)
    with pytest.raises(RuntimeError, match=match):
        await provider(fake, s3, tmp_path).provision(request())
    assert fake.pods == {}


async def test_a_dropped_gpu_count_reads_as_one(fake, s3, tmp_path) -> None:
    """`gpu.count` is optional with default 1 in v2: fine for a 1-GPU request, a
    mismatch for a 4-GPU one (a body bug that dropped the count would buy one GPU)."""
    edit_answer(fake, gpu={"id": "NVIDIA L40S", "vcpuCount": 16, "memory": 62})
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.host_id in fake.pods
    fake2 = FakeRunpod(cost_per_hr=4.36, gets_before_ssh=0)
    edit_answer(fake2, gpu={"id": "NVIDIA L40S", "vcpuCount": 64, "memory": 248})
    with pytest.raises(RuntimeError, match="gpu"):
        await provider(fake2, s3, tmp_path / "x4").provision(
            request(instance_type="l40s-x4", gpus=4)
        )
    assert fake2.pods == {}


async def test_a_pod_created_by_a_failed_request_is_terminated(fake, s3, tmp_path) -> None:
    """The answer to a create that went through is lost: the pod is found by its unique
    name through every page of the listing (others were created meanwhile, so it is not
    on the first page) and terminated."""
    fake.page_size = 2
    handle = fake.handle

    def drop_after_create(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            for _ in range(3):
                fake.add_pod(name="someone-else")
            raise httpx.ReadTimeout("connection lost", request=req)
        return resp

    fake.handle = drop_after_create  # type: ignore[method-assign]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RunpodApiError):
        await p.provision(request())
    assert {p["name"] for p in fake.pods.values()} == {"someone-else"}
    assert len(fake.pods) == 3
    assert len(fake.bodies("GET", rest_path("/pods"))) == 2  # both pages


async def test_a_server_error_on_create_is_cleaned_up_not_waited_out(fake, s3, tmp_path) -> None:
    """D2: a 5xx is never capacity in v2 (and may hide a created pod): the run fails at
    once after looking the pod up by name."""
    made: list[str] = []

    def create_then_fail(answer: dict[str, Any]) -> dict[str, Any]:
        made.append(answer["id"])
        return answer

    fake.edit_create_answer = create_then_fail
    handle = fake.handle

    def five_hundred(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            detail = "There are no instances currently available"
            return httpx.Response(
                503, json={"title": "Service Unavailable", "status": 503, "detail": detail}
            )
        return resp

    fake.handle = five_hundred  # type: ignore[method-assign]
    t = FakeTime()
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    with pytest.raises(RunpodApiError, match="503"):
        await p.provision(request())
    assert t.slept == []
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1
    assert len(made) == 1 and fake.pods == {}  # the pod it made anyway is gone


async def test_a_refused_create_is_not_retried(fake, s3, tmp_path) -> None:
    # A rule violation is a 400 too, without a capacity text: never waited out (D2).
    fake.fail[("POST", rest_path("/pods"))] = [(400, "request could not be processed")]
    t = FakeTime()
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    with pytest.raises(RunpodApiError, match="400"):
        await p.provision(request())
    assert t.slept == []
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1
    assert fake.bodies("GET", rest_path("/pods")) == []


@pytest.mark.parametrize(
    "entry",
    [
        Problem(409, "GPU concurrency limit reached", code="GPU_CONCURRENCY_EXCEEDED"),
        (402, "insufficient balance"),
        (403, "no access to this pool"),
        (422, "Request validation failed."),
    ],
)
async def test_hard_create_errors_fail_at_once(fake, s3, tmp_path, entry) -> None:
    fake.fail[("POST", rest_path("/pods"))] = [entry]
    t = FakeTime()
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    with pytest.raises(RunpodApiError):
        await p.provision(request())
    assert t.slept == [] and len(fake.bodies("POST", rest_path("/pods"))) == 1


async def test_a_queued_create_is_cancelled_and_fails(fake, s3, tmp_path) -> None:
    """D2: Loom never sends `queue`, so a 202 is an error: the queued pod is cancelled
    and any pod already made under the name is terminated."""
    fake.queue_creates = True
    with pytest.raises(RunpodApiError, match="202"):
        await provider(fake, s3, tmp_path).provision(request())
    (entry,) = fake.queued.values()
    assert entry["status"] == "CANCELLED"
    assert len(fake.bodies("DELETE", rest_path(f"/queued-pods/{entry['id']}"))) == 1
    assert len(fake.bodies("GET", rest_path("/pods"))) == 1  # looked up by name
    assert fake.pods == {}


async def test_a_created_pod_whose_answer_has_no_id_is_terminated(fake, s3, tmp_path) -> None:
    """D2: RunPod accepted the create (201), so a pod exists, but the answer is not one
    Loom can use: the error must not leave the pod running unaccounted."""
    fake.check_responses = False  # the answer breaks the schema on purpose
    edit_answer(fake, id=DROP)
    with pytest.raises(RunpodApiError, match="no pod id"):
        await provider(fake, s3, tmp_path).provision(request())
    assert len(fake.bodies("GET", rest_path("/pods"))) == 1  # looked up by name
    assert fake.pods == {}


async def test_a_create_answered_with_another_2xx_is_terminated(fake, s3, tmp_path) -> None:
    """D2: any 2xx but 201 is an error; the create went through, so the pod is found by
    name and terminated before the error is raised."""
    fake.check_responses = False
    handle = fake.handle

    def two_hundred(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            assert resp.status_code == 201
            return httpx.Response(200, content=resp.content, headers=resp.headers)
        return resp

    fake.handle = two_hundred  # type: ignore[method-assign]
    with pytest.raises(RunpodApiError, match="200"):
        await provider(fake, s3, tmp_path).provision(request())
    assert len(fake.bodies("GET", rest_path("/pods"))) == 1  # looked up by name
    assert fake.pods == {}


# v2 answers a capacity refusal with 400 and a human-readable detail (D2); the text is
# v1's, which RunPod returned in quality run 53f38c7b when L40S stock ran out.
NO_STOCK = (400, "create pod: There are no instances currently available")


class FakeTime:
    """A clock that `sleep` advances, so waits cost no wall time."""

    def __init__(self) -> None:
        self.now = datetime(2026, 10, 7, 16, 55, tzinfo=UTC)
        self.slept: list[float] = []

    def clock(self) -> datetime:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += timedelta(seconds=s)


async def test_a_create_refused_for_lack_of_stock_is_retried_with_backoff(
    fake, s3, tmp_path
) -> None:
    fake.fail[("POST", rest_path("/pods"))] = [NO_STOCK, NO_STOCK]
    t = FakeTime()
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request())

    bodies = fake.bodies("POST", rest_path("/pods"))
    assert len(bodies) == 3
    assert t.slept == [30.0, 60.0]
    assert host.host_id in fake.pods
    # Each attempt gets a fresh name and TTL, so the wait never shortens the pod's life.
    assert len({b["name"] for b in bodies}) == 3
    ttl = {b["env"]["LOOM_TTL"] for b in bodies}
    assert len(ttl) == 3
    # A refusal made nothing, so nothing was looked up or terminated.
    assert fake.bodies("GET", rest_path("/pods")) == []


async def test_the_stock_wait_gives_up_after_capacity_wait_s(fake, s3, tmp_path) -> None:
    fake.fail[("POST", rest_path("/pods"))] = [NO_STOCK] * 20
    t = FakeTime()
    p = provider(
        fake, s3, tmp_path, clock=t.clock, sleep=t.sleep, settings=settings(capacity_wait_s=100)
    )
    with pytest.raises(RunpodApiError, match="no instances currently available"):
        await p.provision(request())
    assert t.slept == [30.0, 60.0, 10.0]
    assert len(fake.bodies("POST", rest_path("/pods"))) == 4
    assert fake.pods == {}


async def test_no_stock_wait_when_capacity_wait_s_is_zero(fake, s3, tmp_path) -> None:
    fake.fail[("POST", rest_path("/pods"))] = [NO_STOCK]
    t = FakeTime()
    p = provider(
        fake, s3, tmp_path, clock=t.clock, sleep=t.sleep, settings=settings(capacity_wait_s=0)
    )
    with pytest.raises(RunpodApiError, match="400"):
        await p.provision(request())
    assert t.slept == []


@pytest.mark.parametrize(
    ("path", "status", "detail", "expected"),
    [
        ("/pods", 400, "create pod: There are no instances currently available", True),
        ("/pods", 400, "Not enough free GPUs on the host machine", True),
        ("/pods", 400, "request could not be processed", False),
        ("/pods", 500, "There are no instances currently available", False),
        ("/pods/abc123", 400, "There are no instances currently available", False),
    ],
)
def test_no_capacity_matches_only_stock_refusals_of_a_create(
    path: str, status: int, detail: str, expected: bool
) -> None:
    body = json.dumps({"title": "Bad Request", "status": status, "detail": detail})
    assert RunpodApiError("POST", path, status, body).no_capacity is expected


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"cloud": "aws"}, "cloud 'runpod'"),
        ({"region": "community"}, "cloud type"),
        ({"market": Market.SPOT}, "on_demand"),
        ({"image": None}, "pinned"),
        ({"image": "vllm/vllm-openai:v0.30.0"}, "pinned"),
        ({"disk_gb": 0}, "container disk"),
        ({"ttl_s": 9 * 3600}, "ttl_s"),
        ({"gpus": 4}, "priced for 1 GPUs"),
        ({"tags": {}}, "loom:experiment"),
        ({"tags": {"loom:experiment": "e1", "loom:pod-name": "x"}}, "set by the provider"),
    ],
)
async def test_provision_rejects_bad_requests(fake, s3, tmp_path, kw, match) -> None:
    with pytest.raises(ValueError, match=match):
        await provider(fake, s3, tmp_path).provision(request(**kw))
    assert fake.pods == {}
    assert fake.bodies("POST", rest_path("/pods")) == []


async def test_spec_fields_reach_the_pod_body(fake, s3, tmp_path) -> None:
    spec = RunpodProviderSpec(
        kind="runpod",
        gpu_type_id="NVIDIA L40",
        allowed_cuda_versions=["13.0", "12.8"],
        data_center_ids=["EUR-IS-2"],
    )
    await provider(fake, s3, tmp_path, spec=spec).provision(request())
    (body,) = fake.bodies("POST", rest_path("/pods"))
    # The lowest listed version is the floor; v2's exact-match list is never sent (D1).
    assert body["gpu"] == {"id": "NVIDIA L40", "count": 1, "minCudaVersion": "12.8"}
    assert body["dataCenterIds"] == ["EUR-IS-2"]


# --- host state and teardown -----------------------------------------------------------


@pytest.mark.parametrize("status", ["EXITED", "TERMINATED", "ERROR", None])
async def test_check_host_raises_host_lost(fake, s3, tmp_path, status) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    if status is None:
        fake.pods.clear()
    else:
        fake.pods[host.host_id]["status"] = status
    with pytest.raises(HostLost) as e:
        await p.check_host(host)
    assert e.value.host_id == host.host_id
    assert e.value.state == (status or "not-found").lower()
    assert e.value.reason_message is None  # v2 has no lastStatusChange


@pytest.mark.parametrize("status", ["PROVISIONING", "STARTING", "RUNNING", "SOMETHING_NEW"])
async def test_check_host_keeps_a_pod_that_is_not_gone(fake, s3, tmp_path, status) -> None:
    # D6: only TERMINATED, EXITED and ERROR are lost; an unknown status waits it out.
    assert status not in GONE_STATES
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    fake.pods[host.host_id]["status"] = status
    fake.check_responses = status != "SOMETHING_NEW"  # not in v2's enum
    pod = await p.check_host(host)
    assert pod["status"] == status


def test_gone_states_are_v2s() -> None:
    assert frozenset({"TERMINATED", "EXITED", "ERROR"}) == GONE_STATES


async def test_the_engine_start_waits_for_running(fake, s3, tmp_path) -> None:
    """A created pod is PROVISIONING, then STARTING: the start waits for RUNNING."""
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    fake.pods[host.host_id]["status"] = "PROVISIONING"
    polls: list[str] = []

    async def advance(s: float) -> None:
        polls.append(fake.pods[host.host_id]["status"])
        nxt = {"PROVISIONING": "STARTING", "STARTING": "RUNNING"}
        fake.pods[host.host_id]["status"] = nxt.get(polls[-1], "RUNNING")
        await asyncio.sleep(0)

    p.sleep = advance
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert polls[:2] == ["PROVISIONING", "STARTING"]
    assert ep.system["pod_id"] == host.host_id


async def test_teardown_terminates_and_is_idempotent(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    await p.teardown(host)
    await p.teardown(host)
    assert fake.pods == {}
    # Terminate is DELETE (the second answered 404 "pod not found": already gone); a pod
    # is never stopped (the fake raises on /stop and /action too).
    assert len(fake.bodies("DELETE", rest_path(f"/pods/{host.host_id}"))) == 2
    assert not any("/stop" in r.url.path or "/action" in r.url.path for r in fake.requests)


async def test_teardown_falls_back_to_graphql_when_rest_refuses(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    fake.rest_delete_status = 403
    await p.teardown(host)
    assert fake.pods == {}


async def test_reap_terminates_expired_managed_pods_only(fake, s3, tmp_path) -> None:
    past = int((datetime.now(UTC) - timedelta(minutes=5)).timestamp())
    expired = fake.add_pod(name=f"loom-bench-e-{past}-abc123", env={"LOOM_MANAGED": "true"})
    foreign = fake.add_pod(name=f"loom-bench-e-{past}-def456", env={})
    p = provider(fake, s3, tmp_path)
    assert await p.reap(datetime.now(UTC)) == [expired["id"]]
    assert set(fake.pods) == {foreign["id"]}


# --- engine ------------------------------------------------------------------------


async def test_data_center_falls_back_to_the_pod_when_the_api_omits_it(fake, s3, tmp_path) -> None:
    # v2's dataCenterId is "string or null": the pod's injected RUNPOD_DC_ID (reported by
    # start_engine) fills a null one in.
    ssh = FakePodExec(
        {"start_engine": lambda t, s: ok(engine_stdout() + "loom-sys data_center EU-RO-1\n")}
    )
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    host.info["data_center"] = None
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert ep.system["data_center"] == "EU-RO-1"
    assert "data_center_location" not in ep.system


async def test_a_null_data_center_at_create_is_recorded_as_none(fake, s3, tmp_path) -> None:
    # D9: v2 has no machine.location to fall back on (v1's "location:SE" zone is gone).
    edit_answer(fake, dataCenterId=None)
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.info["data_center"] is None
    assert "data_center_location" not in host.info
    assert host.price_basis is not None and host.price_basis.availability_zone is None


async def test_the_apis_data_center_beats_the_pods_dc_id(fake, s3, tmp_path) -> None:
    ssh = FakePodExec(
        {"start_engine": lambda t, s: ok(engine_stdout() + "loom-sys data_center EU-SE-1\n")}
    )
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert ep.system["data_center"] == "EUR-IS-2"
    assert "data_center_location" not in ep.system


async def test_a_known_data_center_is_recorded_as_is(fake, s3, tmp_path) -> None:
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.info["data_center"] == "EUR-IS-2"
    assert "data_center_location" not in host.info
    assert host.price_basis.availability_zone == "EUR-IS-2"


PINNED = RunpodProviderSpec(kind="runpod", data_center_ids=["EUR-IS-2", "EU-NL-1"])


async def test_a_pod_placed_outside_the_specs_data_centers_is_refused(fake, s3, tmp_path) -> None:
    """D9: v2's dataCenterIds may be only a preference; the spec's own list restricts."""
    edit_answer(fake, dataCenterId="US-TX-3")
    with pytest.raises(RuntimeError, match="US-TX-3"):
        await provider(fake, s3, tmp_path, spec=PINNED).provision(request())
    assert fake.pods == {}


async def test_a_pod_inside_the_specs_data_centers_is_kept(fake, s3, tmp_path) -> None:
    edit_answer(fake, dataCenterId="EU-NL-1")
    host = await provider(fake, s3, tmp_path, spec=PINNED).provision(request())
    assert host.info["data_center"] == "EU-NL-1" and host.host_id in fake.pods


async def test_a_pod_running_outside_the_specs_data_centers_fails(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = "US-TX-3"
    with pytest.raises(RuntimeError, match="US-TX-3"):
        await p.start_engine(host, vllm_launch(), warm=False)
    assert host.host_id not in fake.pods  # terminated at once, before the run's teardown


async def test_a_null_data_center_at_running_is_read_in_the_pod_not_waited_for(
    fake, s3, tmp_path
) -> None:
    # Until 2026-12-10 a pinned pod with a null dataCenterId at RUNNING waited out the
    # 900 s ready timeout, then failed. Now its own RUNPOD_DC_ID decides at once, before
    # any weight download; unset, the placement is unknown and the pod is terminated.
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    with pytest.raises(RuntimeError, match="no RUNPOD_DC_ID"):
        await p.start_engine(host, vllm_launch(), warm=False)
    assert [name for _, name, _ in ssh.launched] == ["read_placement"]
    assert host.host_id not in fake.pods


async def test_a_null_data_center_at_running_is_placed_by_the_pod(fake, s3, tmp_path) -> None:
    ssh = FakePodExec({"read_placement": lambda t, s: ok(placement_stdout("EU-NL-1"))})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert [name for _, name, _ in ssh.launched] == ["read_placement", "start_engine"]
    assert ep.system["data_center"] == "EU-NL-1"
    assert ep.system["data_center_checked_in_pod"] == "EU-NL-1"


async def test_a_stock_steered_pod_placed_elsewhere_is_only_logged(
    fake, s3, tmp_path, caplog
) -> None:
    # Stock steering only aims (D9): outside the stocked list is a warning, not a refusal.
    edit_answer(fake, dataCenterId="US-TX-4")
    p = provider(fake, s3, tmp_path)
    with caplog.at_level(logging.WARNING, logger="loom_bench.providers.runpod"):
        host = await asyncio.to_thread(p._provision, request(), ["US-TX-3"])
    assert host.host_id in fake.pods and host.info["data_center"] == "US-TX-4"
    assert "US-TX-4" in caplog.text and "US-TX-3" in caplog.text


async def test_cold_start_waits_for_ssh_and_reports_stages_and_system(fake, s3, tmp_path) -> None:
    fake.gets_before_ssh = 2
    ssh = FakePodExec(offline=2)
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    ep = await p.start_engine(host, vllm_launch(), warm=False)

    assert ssh.probes == 3
    assert ep.base_url == "http://127.0.0.1:8000/v1"
    assert ep.metrics_url == "http://127.0.0.1:8000/metrics"
    assert not ep.warm
    stages = ep.start_stages
    for name in (
        "pod_created",
        "pod_running",
        "ssh_online",
        "image_pulled",
        "sshd_ready",
        "weights_ready",
        "engine_started",
        "engine_healthy",
        "first_token",
    ):
        assert name in stages, name
    assert list(stages)[-1] == "first_token"
    assert list(stages.values()) == sorted(stages.values())
    assert ep.system["gpus"] == ["NVIDIA L40S"]
    assert ep.system["gpu_count"] == 1
    assert ep.system["driver_version"] == "580.159.03"
    assert ep.system["cuda_version"] == "13.0"
    assert ep.system["job_isolation"] == "ok"
    assert ep.system["pod_id"] == host.host_id
    assert ep.system["data_center"] == "EUR-IS-2"
    assert ep.system["instance_type"] == "l40s-x1"
    assert "gpu_name" not in ep.system

    target, _, script = ssh.launched[0]
    assert (target.host, target.port) == ("203.0.113.1", 28801)
    assert target.key_path == p._keypair()[0]
    assert script_var(script, "WARM") == "0"
    assert "--host 127.0.0.1" in script
    assert "0.0.0.0" not in script
    assert "RUNPOD_SECRET" not in script


async def test_engine_start_without_the_isolation_marker_fails(fake, s3, tmp_path) -> None:
    ssh = FakePodExec({"start_engine": lambda t, s: ok(engine_stdout(isolation=False))})
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    with pytest.raises(RuntimeError, match="job isolation"):
        await p.start_engine(host, vllm_launch(), warm=False)


async def test_failed_engine_start_raises_with_its_stderr(fake, s3, tmp_path) -> None:
    ssh = FakePodExec({"start_engine": lambda t, s: (1, "", "loom-error engine process exited")})
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    with pytest.raises(RuntimeError, match="engine process exited"):
        await p.start_engine(host, vllm_launch(), warm=False)


async def test_failed_engine_start_keeps_what_the_script_reported(fake, s3, tmp_path) -> None:
    # 874110b6 hung at NCCL init: the topology printed before the engine is the evidence.
    reported = (
        "loom-sys gpu_count 4\n"
        "loom-sys gpu_topology GPU0:X,SYS;GPU1:SYS,X\n"
        "loom-stage image_pulled 1000.0\n"
        "loom-stage weights_ready 1300.0\n"
    )
    stalled = "loom-error engine stalled: no output for 600s before it was healthy"
    ssh = FakePodExec({"start_engine": lambda t, s: (1, reported, stalled)})
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    with pytest.raises(EngineStartFailed, match="engine stalled") as e:
        await p.start_engine(host, vllm_launch(), warm=False)
    assert e.value.system["gpu_topology"] == "GPU0:X,SYS;GPU1:SYS,X"
    assert e.value.system["pod_id"] == host.host_id
    assert {"pod_created", "pod_running", "ssh_online", "weights_ready"} <= set(e.value.stages)
    assert isinstance(e.value.__cause__, RemoteCommandError)


async def test_engine_stall_window_reaches_the_start_script(fake, s3, tmp_path) -> None:
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    (script,) = ssh.scripts("start_engine")
    assert script_var(script, "ENGINE_STALL_S") == "600"
    assert script_var(script, "SMI_TIMEOUT_S") == str(runpod_mod.SMI_TIMEOUT_S)
    assert script_var(script, "WEIGHTS_STALL_S") == str(runpod_mod.WEIGHTS_STALL_S)
    assert script_var(script, "WEIGHTS_MIN_PROGRESS_BYTES") == str(
        runpod_mod.WEIGHTS_MIN_PROGRESS_BYTES
    )
    assert script_var(script, "WEIGHTS_RESTARTS") == str(runpod_mod.WEIGHTS_RESTARTS)


async def test_the_weights_size_reaches_the_start_script(fake, s3, tmp_path) -> None:
    # The too-slow check's WEIGHTS_EXPECTED_BYTES: the registry's size of what this start
    # fetches (the cold start's BF16, a warm restart's FP8), 0 when it fetches nothing.
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    await p.stop_engine(host)
    await p.start_engine(host, fp8_launch(), warm=True)
    await p.stop_engine(host)
    await p.start_engine(host, vllm_launch(), warm=True)
    cold, fp8, back = ssh.scripts("start_engine")
    fp8_size = load_registry().get("qwen3-8b-fp8").hf.size_bytes
    assert script_var(cold, "WEIGHTS_EXPECTED_BYTES") == str(QWEN.hf.size_bytes)
    assert script_var(fp8, "WEIGHTS_EXPECTED_BYTES") == str(fp8_size)
    assert script_var(back, "WEIGHTS_EXPECTED_BYTES") == "0"
    assert script_var(cold, "WEIGHTS_ENGINE_ALLOWANCE_S") == str(
        runpod_mod.WEIGHTS_ENGINE_ALLOWANCE_S
    )
    assert script_var(cold, "WEIGHTS_MIN_BYTES_PER_S") == "0"  # no floor by default


async def test_the_specs_weights_floor_reaches_every_start(fake, s3, tmp_path) -> None:
    # `weights_min_bytes_per_s` (the FP8 smoke's): the cold start's and the warm FP8
    # fetch's too-slow check both get it.
    ssh = FakePodExec()
    spec = RunpodProviderSpec(kind="runpod", weights_min_bytes_per_s=30_000_000)
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=spec)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    await p.stop_engine(host)
    await p.start_engine(host, fp8_launch(), warm=True)
    cold, fp8 = ssh.scripts("start_engine")
    assert script_var(cold, "WEIGHTS_MIN_BYTES_PER_S") == "30000000"
    assert script_var(fp8, "WEIGHTS_MIN_BYTES_PER_S") == "30000000"
    with pytest.raises(ValidationError):
        RunpodProviderSpec(kind="runpod", weights_min_bytes_per_s=0)


async def test_a_checkpoint_of_unknown_size_turns_the_check_off(fake, s3, tmp_path) -> None:
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh, weight_sizes={})
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    (script,) = ssh.scripts("start_engine")
    assert script_pairs(script, "FETCH_WEIGHTS") == [(QWEN.hf.repo, QWEN.hf.revision)]
    assert script_var(script, "WEIGHTS_EXPECTED_BYTES") == "0"


def test_fetch_bytes_sums_known_sizes_and_is_0_when_one_is_unknown() -> None:
    a, b = ("o/a", "1" * 40), ("o/b", "2" * 40)
    sizes = {a: 10, b: 32}
    assert fetch_bytes([a, b], sizes) == 42
    assert fetch_bytes([a, ("o/draft", "3" * 40)], sizes) == 0
    assert fetch_bytes([], sizes) == 0
    with pytest.raises(ValueError, match="not a positive number of bytes"):
        fetch_bytes([a], {a: 0})
    sizes = checkpoint_sizes(load_registry().models)
    assert sizes[(QWEN.hf.repo, QWEN.hf.revision)] == QWEN.hf.size_bytes


def record_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The `timeout_s` of every `run_detached` the provider makes."""
    seen: list[float] = []
    real = runpod_mod.run_detached

    async def recording(*a: Any, timeout_s: float, **kw: Any) -> str:
        seen.append(timeout_s)
        return await real(*a, timeout_s=timeout_s, **kw)

    monkeypatch.setattr(runpod_mod, "run_detached", recording)
    return seen


async def test_the_engine_start_ends_before_the_pods_ttl(fake, s3, tmp_path, monkeypatch) -> None:
    # bb8c6d53: a 60 min TTL, and a cold start allowed 1800 s ready + 3600 s download.
    # It hung, polled until the TTL watchdog terminated the pod and failed as HostLost
    # with no pod-side log. The start now times out (with its stderr tail) before the TTL,
    # leaving time to collect logs and tear down; the script's own deadline comes first.
    seen = record_timeouts(monkeypatch)
    ssh = FakePodExec()
    t = FakeTime()
    p = provider(fake, s3, tmp_path, ssh=ssh, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request(ttl_s=3600))
    t.now += timedelta(seconds=400)  # pod running and sshd up
    await p.start_engine(host, vllm_launch(), warm=False)
    (script,) = ssh.scripts("start_engine")
    budget = 3600 - 400 - runpod_mod.START_TTL_MARGIN_S
    assert seen == [budget]
    assert budget < 1800 + runpod_mod.DOWNLOAD_ALLOWANCE_S
    assert script_var(script, "START_TIMEOUT_S") == str(budget - runpod_mod.START_SCRIPT_MARGIN_S)


async def test_a_start_far_from_its_ttl_keeps_its_full_allowance(
    fake, s3, tmp_path, monkeypatch
) -> None:
    seen = record_timeouts(monkeypatch)
    ssh = FakePodExec()
    t = FakeTime()
    p = provider(fake, s3, tmp_path, ssh=ssh, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request(ttl_s=8 * 3600))
    await p.start_engine(host, vllm_launch(), warm=False)
    full = 1800 + runpod_mod.DOWNLOAD_ALLOWANCE_S
    # The script gets the whole allowance; the runner waits the margin longer, so the
    # script's own deadline still fires first (with its log tail).
    assert seen == [full + runpod_mod.START_SCRIPT_MARGIN_S]
    (script,) = ssh.scripts("start_engine")
    assert script_var(script, "START_TIMEOUT_S") == str(full)


async def test_a_warm_restart_keeps_its_full_ready_timeout(fake, s3, tmp_path, monkeypatch) -> None:
    # No fetch: the allowance is the ready timeout alone, and the script's deadline is
    # not cut below it (an engine healthy just before ready_timeout_s still passes).
    seen = record_timeouts(monkeypatch)
    ssh = FakePodExec()
    t = FakeTime()
    p = provider(fake, s3, tmp_path, ssh=ssh, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request(ttl_s=8 * 3600))
    await p.start_engine(host, vllm_launch(), warm=False)
    await p.start_engine(host, vllm_launch(), warm=True)
    _, warm_script = ssh.scripts("start_engine")
    assert script_array(warm_script, "FETCH_WEIGHTS") == []
    assert script_var(warm_script, "START_TIMEOUT_S") == "1800"
    assert seen[-1] == 1800 + runpod_mod.START_SCRIPT_MARGIN_S


async def test_a_start_the_runner_times_out_keeps_what_the_script_printed(
    fake, s3, tmp_path, monkeypatch
) -> None:
    # The script's own deadline should end a start first. If the runner's timeout fires
    # anyway (the script itself wedged), the host facts and stages it printed so far are
    # kept in engine_start_failed: bb8c6d53 kept none.
    real = runpod_mod.run_detached

    async def quick(*a: Any, timeout_s: float, **kw: Any) -> str:
        return await real(*a, timeout_s=0.01, **kw)

    monkeypatch.setattr(runpod_mod, "run_detached", quick)
    printed = (
        "loom-sys gpus NVIDIA L40S\n"
        "loom-sys gpu_topology GPU0:X\n"
        "loom-stage image_pulled 1000.0\n"
        "loom-stage sshd_ready 1001.5\n"
    )
    ssh = FakePodExec({"start_engine": lambda t, s: (None, printed, "Fetching 5 files\n")})
    t = FakeTime()
    p = provider(fake, s3, tmp_path, ssh=ssh, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request())
    with pytest.raises(EngineStartFailed, match="timed out: Fetching 5 files") as e:
        await p.start_engine(host, vllm_launch(), warm=False)
    assert e.value.system["gpus"] == "NVIDIA L40S"
    assert e.value.system["gpu_topology"] == "GPU0:X"
    assert e.value.system["pod_id"] == host.host_id
    assert {"pod_created", "ssh_online", "image_pulled", "sshd_ready"} <= set(e.value.stages)
    assert len(ssh.killed) == 1  # the hung script's process group


async def test_an_engine_start_too_close_to_its_ttl_fails_before_it_runs(
    fake, s3, tmp_path
) -> None:
    ssh = FakePodExec()
    t = FakeTime()
    p = provider(fake, s3, tmp_path, ssh=ssh, clock=t.clock, sleep=t.sleep)
    host = await p.provision(request(ttl_s=3600))
    t.now = host.ttl_at - timedelta(seconds=runpod_mod.START_TTL_MARGIN_S + 30)
    with pytest.raises(EngineStartFailed, match="TTL") as e:
        await p.start_engine(host, vllm_launch(), warm=False)
    assert ssh.scripts("start_engine") == []
    assert e.value.system["pod_id"] == host.host_id


async def test_a_pod_serves_only_its_own_image(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request(image=SGLANG))
    with pytest.raises(ValueError, match="one engine image"):
        await p.start_engine(host, vllm_launch(), warm=False)


async def test_warm_start_and_stop(fake, s3, tmp_path) -> None:
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    probes = ssh.probes
    await p.stop_engine(host)
    ep = await p.start_engine(host, vllm_launch(), warm=True)
    assert ep.warm and ssh.probes == probes
    assert [name for _, name, _ in ssh.launched] == ["start_engine", "stop_engine", "start_engine"]
    warm = ssh.scripts("start_engine")[1]
    assert script_var(warm, "WARM") == "1"
    assert "pod_created" not in ep.start_stages
    # Its checkpoint is on the pod already: checked offline, nothing downloaded.
    assert script_array(warm, "FETCH_WEIGHTS") == []
    assert script_pairs(warm, "CACHED_WEIGHTS") == [(QWEN.hf.repo, QWEN.hf.revision)]


def fp8_launch():
    """Qwen3-8B from another checkpoint: the FP8 smokes' variant."""
    hf = QWEN.hf.model_copy(update={"repo": FP8_REPO, "revision": FP8_REV})
    return render_launch(QWEN.model_copy(update={"hf": hf}))


async def test_a_warm_start_onto_another_checkpoint_downloads_it(fake, s3, tmp_path) -> None:
    # runpod-smoke-h100 (4e50b5a5, $1.18): after the BF16 cell, the warm restart onto
    # the FP8 cell checked RedHatAI/Qwen3-8B-FP8-dynamic offline only, and the pod had
    # never downloaded it: "weights ... are not cached".
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    await p.stop_engine(host)
    await p.start_engine(host, fp8_launch(), warm=True)
    await p.stop_engine(host)
    await p.start_engine(host, vllm_launch(), warm=True)
    cold, fp8, back = ssh.scripts("start_engine")
    bf16 = (QWEN.hf.repo, QWEN.hf.revision)
    assert script_pairs(cold, "FETCH_WEIGHTS") == [bf16]
    assert script_pairs(fp8, "FETCH_WEIGHTS") == [(FP8_REPO, FP8_REV)]
    assert script_array(fp8, "CACHED_WEIGHTS") == []
    assert script_array(back, "FETCH_WEIGHTS") == []
    assert script_pairs(back, "CACHED_WEIGHTS") == [bf16]
    assert p.weights.held(host.host_id) == {bf16, (FP8_REPO, FP8_REV)}
    await p.teardown(host)
    assert p.weights.held(host.host_id) == frozenset()


async def test_a_failed_download_is_fetched_again(fake, s3, tmp_path) -> None:
    calls = []

    def start(target: SshTarget, script: str) -> Any:
        calls.append(script)
        if len(calls) == 2:  # the FP8 download fails before weights_ready
            return (1, "loom-sys gpus NVIDIA L40S\n", "loom-error weight download failed")
        return ok(engine_stdout())

    ssh = FakePodExec({"start_engine": start})
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    with pytest.raises(EngineStartFailed, match="weight download failed"):
        await p.start_engine(host, fp8_launch(), warm=True)
    await p.start_engine(host, fp8_launch(), warm=True)
    assert script_pairs(calls[2], "FETCH_WEIGHTS") == [(FP8_REPO, FP8_REV)]


async def test_lost_pod_during_a_command_raises_host_lost(fake, s3, tmp_path) -> None:
    async def vanish(target: SshTarget, script: str) -> Any:
        fake.pods.clear()
        return (1, "", "connection closed")

    p = provider(fake, s3, tmp_path, ssh=FakePodExec({"stop_engine": vanish}))
    host = await p.provision(request())
    fake.set_ports(host.host_id, "203.0.113.9", {22: 2222})
    with pytest.raises(HostLost):
        await p.stop_engine(host)


# --- jobs --------------------------------------------------------------------------


def load_job(**kw: Any) -> LoadJob:
    base: dict[str, Any] = {
        "run_id": "run-7",
        "base_url": "http://127.0.0.1:8000/v1",
        "metrics_url": "http://127.0.0.1:8000/metrics",
        "engine": "vllm",
        "served_model": "qwen3-8b",
        "workload": {"kind": "fixed", "input_len": 128, "output_len": 128},
        "tokenizer": TokenizerSpec(kind="simple"),
        "mode": LoadMode.CLOSED_LOOP,
        "load_value": 8,
        "duration_s": 60,
        "sample_gpu": True,
    }
    return LoadJob(**{**base, **kw})


def s3_key(url: str) -> str:
    return unquote(urlparse(url).path).lstrip("/").removeprefix(f"{BUCKET}/")


def pod_writes(s3: Any, result_json: str, *, gpu_csv: bool = True) -> Any:
    """A run_job handler that uploads results where the script's PUT URLs point."""

    def handler(target: SshTarget, script: str) -> Any:
        s3.put_object(Bucket=BUCKET, Key=s3_key(script_var(script, "RESULT_URL")), Body=result_json)
        if gpu_csv:
            key = s3_key(script_var(script, "GPU_CSV_URL"))
            s3.put_object(Bucket=BUCKET, Key=key, Body=b"2026/10/06, 0, 97, 1, 2, 300\n")
        return ok("loom-sys job_isolation ok\nloom-job-done\n")

    return handler


def load_result() -> LoadJobResult:
    return LoadJobResult(
        run_id="run-7",
        mode=LoadMode.CLOSED_LOOP,
        load_value=8,
        t_measure_start_s=0,
        t_measure_end_s=60,
        records=[],
        started_at="2026-10-06T00:00:00Z",
        finished_at="2026-10-06T00:01:00Z",
    )


async def test_run_job_round_trip_through_s3(fake, s3, tmp_path) -> None:
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes")
    ssh = FakePodExec({"run_job": pod_writes(s3, load_result().model_dump_json())})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    job = load_job()
    got = await p.run_job(host, job)

    assert got.run_id == "run-7"
    assert got.nvidia_smi_csv == "2026/10/06, 0, 97, 1, 2, 300\n"
    prefix = f"runs/{host.request.tags['loom:experiment']}/run-7/"
    stored = s3.get_object(Bucket=BUCKET, Key=prefix + "job.json")["Body"].read()
    assert LoadJob.model_validate_json(stored) == job
    assert s3.get_object(Bucket=BUCKET, Key=prefix + wheel.name)["Body"].read() == b"wheel-bytes"

    (script,) = ssh.scripts("run_job")
    for var in ("JOB_URL", "WHEEL_URL", "REQS_URL", "RESULT_URL", "GPU_CSV_URL"):
        url = script_var(script, var)
        assert url.startswith("https://") and "Signature" in url, var
    assert script_var(script, "SAMPLE_GPU") == "1"
    assert script_var(script, "REQS_SHA256") == hashlib.sha256(locked("").encode()).hexdigest()
    assert script_var(script, "WHEEL_SHA256") == hashlib.sha256(b"wheel-bytes").hexdigest()
    assert script_var(script, "PYTHON_SHA256") == p.settings.client_python_sha256
    assert script_var(script, "JOB_UID") == "10001"
    # The URLs never reach the pod's API-visible definition.
    pod = json.dumps(fake.pods[host.host_id])
    assert "Signature" not in pod and "amazonaws" not in pod


async def test_run_job_reads_the_tokenizer_from_the_pod_snapshot(fake, s3, tmp_path) -> None:
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    spec = load_registry().get("qwen3-8b")
    ssh = FakePodExec({"run_job": pod_writes(s3, load_result().model_dump_json())})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    tok = TokenizerSpec(kind="hf", repo=spec.hf.repo, revision=spec.hf.revision)
    await p.run_job(host, load_job(tokenizer=tok))
    prefix = f"runs/{host.request.tags['loom:experiment']}/run-7/"
    stored = LoadJob.model_validate_json(
        s3.get_object(Bucket=BUCKET, Key=prefix + "job.json")["Body"].read()
    )
    cache = "/opt/loom/hf/hub/models--Qwen--Qwen3-8B"
    assert stored.tokenizer is not None
    assert stored.tokenizer.local_dir == f"{cache}/snapshots/{spec.hf.revision}"
    (script,) = ssh.scripts("run_job")
    assert script_var(script, "MODEL_CACHE_DIR") == cache
    assert script_var(script, "MODEL_REVISION") == spec.hf.revision


async def test_run_job_reads_a_dataset_from_the_pods_pinned_copy(fake, s3, tmp_path) -> None:
    # The laptop's ${LOOM_DATA_DIR} path does not exist in the pod: the job reads the
    # pinned file run_job.sh downloads (and checks) under DATA_DIR/<sha256>/.
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    profile = load_profile("chat-sharegpt")
    assert isinstance(profile, ChatDatasetProfile) and profile.download is not None
    dl = profile.download
    ssh = FakePodExec({"run_job": pod_writes(s3, load_result().model_dump_json())})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    job = load_job(workload=profile.model_dump(mode="json"))
    await p.run_job(host, job)
    prefix = f"runs/{host.request.tags['loom:experiment']}/run-7/"
    stored = LoadJob.model_validate_json(
        s3.get_object(Bucket=BUCKET, Key=prefix + "job.json")["Body"].read()
    )
    pod_path = f"/opt/loom/data/{dl.sha256}/ShareGPT_V3_unfiltered_cleaned_split.json"
    assert stored.workload == {**job.workload, "path": pod_path}
    (script,) = ssh.scripts("run_job")
    assert script_var(script, "DATA_URL") == (
        "https://huggingface.co/datasets/anon8231489123/ShareGPT_Vicuna_unfiltered/resolve/"
        f"{dl.revision}/ShareGPT_V3_unfiltered_cleaned_split.json"
    )
    assert script_var(script, "DATA_SHA256") == dl.sha256
    assert script_var(script, "DATA_PATH") == pod_path


async def test_jobs_without_a_dataset_fetch_nothing(fake, s3, tmp_path) -> None:
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    ssh = FakePodExec({"run_job": pod_writes(s3, load_result().model_dump_json())})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    job = load_job()
    await p.run_job(host, job)
    (script,) = ssh.scripts("run_job")
    for var in ("DATA_URL", "DATA_SHA256", "DATA_PATH"):
        assert script_var(script, var) == "", var


async def test_job_without_the_isolation_marker_fails(fake, s3, tmp_path) -> None:
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    ssh = FakePodExec({"run_job": lambda t, s: ok("loom-job-done\n")})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    with pytest.raises(RuntimeError, match="isolation"):
        await p.run_job(host, load_job(sample_gpu=False))


async def test_run_job_needs_a_wheel_and_a_safe_run_id(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    with pytest.raises(ValueError, match="no bench wheel"):
        await p.run_job(host, load_job())
    p.wheel_path = tmp_path / "w.whl"
    p.wheel_path.write_bytes(b"w")
    with pytest.raises(ValueError, match="run_id"):
        await p.run_job(host, load_job(run_id="../x"))


async def test_unsafe_presigned_urls_are_rejected(fake, s3, tmp_path) -> None:
    class QuotingS3:
        def __getattr__(self, name: str) -> Any:
            return getattr(s3, name)

        def generate_presigned_url(self, *a: Any, **k: Any) -> str:
            return 'https://b.s3.amazonaws.com/k?X-Amz-Signature=1"; rm -rf /'

    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    p = provider(fake, s3, tmp_path, wheel_path=wheel)
    p.s3 = QuotingS3()
    host = await p.provision(request())
    with pytest.raises(ValueError, match="quote"):
        await p.run_job(host, load_job())


@pytest.mark.parametrize(
    "url",
    [
        "http://b.s3.amazonaws.com/k",
        'https://b/k"',
        "https://b/k\\x",
        "https://b/k\nurl = evil",
    ],
)
def test_check_url_rejects_what_would_break_a_curl_config(url: str) -> None:
    with pytest.raises(ValueError):
        check_url(url)


async def test_run_eval_round_trip_through_s3(fake, s3, tmp_path) -> None:
    wheel = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"w")
    suite = Suite.model_validate(
        {
            "suite": "s",
            "model": "qwen3-8b",
            "tasks": [{"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 3}}],
        }
    )
    job = EvalJob(
        run_id="eval-1",
        base_url="http://127.0.0.1:8000/v1",
        served_model="qwen3-8b",
        suite=suite,
        tokenizer=TokenizerSpec(kind="simple"),
    )
    result = EvalJobResult(
        run_id="eval-1",
        suite="s",
        model="qwen3-8b",
        tasks={
            "arithmetic": EvalTaskResult(
                kind="toy_arithmetic",
                version="1",
                items=[ItemResult(item_id="a", score=1.0, content_hash="h")],
                seconds=1.0,
            )
        },
        sanity=SanityResult(n=1, counts={"empty": 0}),
        started_at="2026-10-06T00:00:00+00:00",
        finished_at="2026-10-06T00:01:00+00:00",
    )
    ssh = FakePodExec({"run_job": pod_writes(s3, result.model_dump_json(), gpu_csv=False)})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel)
    host = await p.provision(request())
    got = await p.run_eval(host, job)
    assert got == result
    (script,) = ssh.scripts("run_job")
    assert "BENCH_CMD=(quality job)" in script
    assert script_var(script, "SAMPLE_GPU") == "0"


# --- settings ------------------------------------------------------------------------


def test_settings_from_yaml_then_env(tmp_path: Path) -> None:
    path = tmp_path / "runpod.yaml"
    path.write_text("bucket: loom-bench-x\nowner: arul\nmax_ttl_s: 3600\n")
    s = load_runpod_settings(path, env={"LOOM_RUNPOD_MAX_TTL_S": "7200"})
    assert s.bucket == "loom-bench-x" and s.owner == "arul"
    assert s.max_ttl_s == 7200
    assert s.hf_secret_name == "hf_token"
    s2 = load_runpod_settings(env={"LOOM_RUNPOD_CONFIG": str(path)})
    assert s2.max_ttl_s == 3600


@pytest.mark.parametrize(
    "kw",
    [
        {"hf_secret_name": "aws_access_key_id"},
        {"hf_secret_name": "AWS_SECRET"},
        {"hf_secret_name": "hf token"},
        {"graphql_url": "http://api.runpod.io/graphql"},
        {"rest_url": "https://rest.runpod.io/v1"},
        {"rest_url": "https://api.runpod.io/v1"},
        {"rest_url": "https://api.runpod.io/v2/pods"},
        {"rest_url": "http://api.runpod.io/v2"},
        {"name_prefix": "Loom Bench"},
        {"max_price_ratio": "0.9"},
    ],
)
def test_settings_reject_unsafe_values(kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(**kw)


@pytest.mark.parametrize("stale", ["https://rest.runpod.io/v1", "https://api.runpod.io/v1"])
def test_a_stale_rest_url_fails_at_settings_load(stale: str) -> None:
    """D12: rest.runpod.io died about 2026-11-15; a leftover LOOM_RUNPOD_REST_URL or
    config `rest_url:` must fail at load, not on the first call."""
    env = {"LOOM_RUNPOD_BUCKET": BUCKET, "LOOM_RUNPOD_OWNER": "arul"}
    assert load_runpod_settings(env=env).rest_url == REST_URL == "https://api.runpod.io/v2"
    with pytest.raises(ValidationError, match="rest_url"):
        load_runpod_settings(env={**env, "LOOM_RUNPOD_REST_URL": stale})
    trailing = load_runpod_settings(env={**env, "LOOM_RUNPOD_REST_URL": REST_URL + "/"})
    assert trailing.rest_url == REST_URL  # paths are joined as rest_url + "/pods"


def test_bench_run_refuses_a_stale_rest_url_before_reading_the_key(monkeypatch, tmp_path) -> None:
    from loom_bench.providers import make_provider, runpod_api

    def no_key(*a: Any, **kw: Any) -> None:
        raise AssertionError("the key was read before the settings were checked")

    monkeypatch.setattr(runpod_api, "load_runpod_api_key", no_key)
    monkeypatch.delenv("LOOM_RUNPOD_CONFIG", raising=False)
    monkeypatch.setenv("LOOM_RUNPOD_BUCKET", BUCKET)
    monkeypatch.setenv("LOOM_RUNPOD_OWNER", "arul")
    monkeypatch.setenv("LOOM_RUNPOD_REST_URL", "https://rest.runpod.io/v1")
    with pytest.raises(ValidationError, match="rest_url"):
        make_provider(RunpodProviderSpec(kind="runpod"), prices=load_prices(), work_dir=tmp_path)


def test_start_command_is_rendered_from_settings(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path, settings=settings(authorize_account_key=False))
    script = p.start_command(datetime(2026, 10, 6, tzinfo=UTC))
    assert script_var(script, "AUTHORIZE_ACCOUNT_KEY") == "0"
    assert script_var(script, "GRAPHQL_URL") == "https://api.runpod.io/graphql"
    assert script_var(script, "TTL_EPOCH") == str(
        int(datetime(2026, 10, 6, tzinfo=UTC).timestamp())
    )
