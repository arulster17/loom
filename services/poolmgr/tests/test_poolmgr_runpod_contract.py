"""The pool manager's create body against RunPod's v2 `CreatePodRequest`, for both M4
models as deployed (docs/runpod-v2-migration-spec.md D14, §6.2): the committed
`deploy/serving.m4-*.yaml`, the registry and bench/prices.yaml, the real start script.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom_bench.prices import load_prices
from loom_bench.providers import runpod_contract as contract
from loom_bench.providers.runpod_api import MAX_CREATE_BODY_BYTES
from loom_bench.registry import REPO_ROOT, load_registry
from loom_platform.serving import ServingConfig, load_serving
from loom_poolmgr.bootstrap import start_command
from loom_poolmgr.manager import build_deployments
from loom_poolmgr.provider import pod_name
from loom_poolmgr.runpod import pod_body

M4_CONFIGS = ["deploy/serving.m4-8b.yaml", "deploy/serving.m4-70b.yaml"]
# The deploy fills this slot with the box's Elastic IP; any address will do here.
ELASTIC_IP_SLOT = "__LOOM_ELASTIC_IP__"


def m4_config(path: str, tmp_path: Path) -> ServingConfig:
    text = (REPO_ROOT / path).read_text().replace(ELASTIC_IP_SLOT, "198.51.100.7")
    filled = tmp_path / Path(path).name
    filled.write_text(text)
    return load_serving(filled, registry=load_registry())


@pytest.mark.parametrize("path", M4_CONFIGS)
def test_m4_create_body_is_a_valid_v2_request(path: str, tmp_path: Path) -> None:
    config = m4_config(path, tmp_path)
    deployments = build_deployments(config, load_registry(), load_prices())
    assert deployments, path
    for model_id, dep in deployments.items():
        body = pod_body(
            dep,
            pod_name(model_id, 1_790_000_000),
            {
                "LOOM_MANAGED": "true",
                "LOOM_ROLE": "serving",
                "LOOM_MODEL": model_id,
                "LOOM_LEASE_EPOCH": "1790001200",
                "LOOM_SSH_PUBKEY": "ssh-ed25519 " + "A" * 68 + " loom-poolmgr",
            },
            data_center_ids=["US-TX-3", "US-KS-2"],
            placement=config.placement,
            network=config.network,
            start_command=start_command(),
        )
        contract.check(body, "CreatePodRequest", what=f"{path} {model_id}")
        contract.assert_no_v1_keys(body)
        assert body["gpu"] == {
            "id": dep.gpu_type_id,
            "count": dep.gpu_count,
            "minCudaVersion": "13.0",
        }
        assert body["ports"] == ["22/tcp", f"{config.network.proxy_port}/tcp"]
        assert "startSsh" not in body and "mounts" not in body and "queue" not in body
        size = len(json.dumps(body, separators=(",", ":")).encode())
        assert size < MAX_CREATE_BODY_BYTES // 4, size


def test_the_70b_asks_for_two_gpus(tmp_path: Path) -> None:
    """The multi-GPU body the scale rule (D10) guards: `gpu.count` 2, never dropped."""
    config = m4_config("deploy/serving.m4-70b.yaml", tmp_path)
    (dep,) = build_deployments(config, load_registry(), load_prices()).values()
    body = pod_body(
        dep,
        pod_name(dep.model_id, 1_790_000_000),
        {},
        data_center_ids=["US-TX-3"],
        placement=config.placement,
        network=config.network,
        start_command="true",
    )
    assert body["gpu"]["count"] == 2


def test_a_v1_body_is_refused() -> None:
    """The validator bites: the old v1 body shape is not a `CreatePodRequest`."""
    v1 = {
        "name": "loom-serve-x-1790000000-abcdef",
        "imageName": "vllm/vllm-openai:latest",
        "cloudType": "SECURE",
        "computeType": "GPU",
        "interruptible": False,
        "gpuTypeIds": ["NVIDIA L40S"],
        "gpuCount": 1,
        "allowedCudaVersions": ["13.0"],
        "containerDiskInGb": 80,
        "volumeInGb": 0,
        "dockerStartCmd": ["true"],
    }
    assert not contract.is_valid(v1, "CreatePodRequest")
