"""`ServingProvider` on RunPod (docs/phase1-m2-spec.md §5 "Create", §10), on RunPod's REST
API v2 (docs/runpod-v2-migration-spec.md).

`RunpodServing` wraps the bench's synchronous `RunpodApi` (`https://api.runpod.io/v2`,
built with `user_agent="loom-poolmgr"`, called through `asyncio.to_thread`). The create
body is v2's `CreatePodRequest` (§4.2 of the migration spec): one GPU type in `gpu.id`, the
CUDA floor as `gpu.minCudaVersion`, the rendered serve_start script as `cmd` under
`entrypoint: ["bash", "-c"]`, `ports: ["22/tcp", "<proxy port>/tcp"]`, no HF secret (both
checkpoints are ungated), no `startSsh` (the pod runs Loom's own sshd), no `mounts`,
`dataCenterIds` = the datacenters listing stock (`gpu_stock`, GraphQL) whose id starts with
a configured prefix, and the env the manager passes.

Create outcomes (D2): a 400 whose `detail` names capacity is `NoCapacity`; any other 4xx
is a plain `CreateFailed`; a create that fails without a clear answer (no response, a 5xx,
a 2xx Loom cannot use such as a 202 "queued") may still have made the pod, so the pods
listed under its unique name are terminated (`CreateFailed(ambiguous=True)`), as the
bench's `RunpodProvider._create` does. A pod that was made but must not be used comes back
with `PodInfo.refusal` (D5, D9, D10): no positive `cost` even after one GET
(`price_unknown`), a GPU type, GPU count or cloud other than asked (`mismatch: ...`), or a
datacenter outside the prefixes (`placement: <id>`). The provider never terminates such a
pod itself: the manager records its id and cost, then fails it. The price check
(`max_price_ratio`) and the multi-GPU cost scale rule are the manager's, on `PodInfo`.

Listings carry no ports (`runtime: null`): `endpoints()` needs a record read by id (`get`,
or the create answer). It accepts a port only on an IP address (docs/phase1-contracts.md:
on RunPod the replica host is an IP) and a pod only in a datacenter under the prefixes.

In tests the API is `FakeRunpod().api(user_agent="loom-poolmgr")`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from typing import Any

from loom_bench.providers.runpod_api import (
    TERMINATE_MUTATION,
    RunpodApi,
    RunpodApiError,
    check_pod_id,
    cuda_floor,
    public_port,
    usd_to_micros,
)
from loom_platform.serving import Network, Placement
from loom_poolmgr.provider import (
    POD_NAME_PREFIX,
    PRICE_UNKNOWN,
    CreateFailed,
    Deployment,
    Endpoints,
    NoCapacity,
    PodInfo,
    ProviderError,
)

USER_AGENT = "loom-poolmgr"
SSH_PORT = 22
CLOUD_TYPE = "SECURE"

log = logging.getLogger(__name__)


def pod_body(
    model: Deployment,
    name: str,
    env: Mapping[str, str],
    *,
    data_center_ids: list[str],
    placement: Placement,
    network: Network,
    start_command: str,
) -> dict[str, Any]:
    """The POST /v2/pods body (`CreatePodRequest`, which refuses any unknown property).
    `start_command` is the rendered serve_start script (`cmd`, run by `bash -c`: `cmd`
    keeps argv exact, where a bare `args` string would be shell-split); `env` holds no
    secret. No `mounts`: no volume besides the container disk (D5)."""
    return {
        "name": name,
        "image": model.spec.engine.image,
        "cloud": CLOUD_TYPE,
        "gpu": {
            "id": model.gpu_type_id,
            "count": model.gpu_count,
            # A floor (D1): v2's `allowedCudaVersions` matches exactly, while Loom's list
            # means "this version and newer drivers".
            "minCudaVersion": cuda_floor(placement.allowed_cuda_versions),
        },
        "disk": model.container_disk_gb,
        "ports": [f"{SSH_PORT}/tcp", f"{network.proxy_port}/tcp"],
        "entrypoint": ["bash", "-c"],
        "cmd": [start_command],
        "dataCenterIds": list(data_center_ids),
        "env": dict(env),
    }


def _micros(value: object) -> int | None:
    """RunPod's `cost` ($/h) in micros; None unless it is a positive number (a bool or a
    string is not one, D10)."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        return None
    try:
        return usd_to_micros(value)
    except (ValueError, ArithmeticError):
        return None


def _gpu(pod: Mapping[str, Any]) -> tuple[str | None, int | None]:
    """(`gpu.id`, `gpu.count`) of a pod; a missing count is the schema default 1, one that
    is not an integer reads None; no `gpu` object (not a GPU pod) reads (None, None)."""
    gpu = pod.get("gpu")
    if not isinstance(gpu, Mapping):
        return None, None
    gpu_id = gpu.get("id")
    count = gpu.get("count", 1)
    return (
        gpu_id if isinstance(gpu_id, str) and gpu_id else None,
        count if isinstance(count, int) and not isinstance(count, bool) else None,
    )


def pod_info(pod: Mapping[str, Any]) -> PodInfo:
    """A RunPod v2 pod JSON as `PodInfo` (`raw` keeps the JSON)."""
    env = pod.get("env")
    gpu_type, gpu_count = _gpu(pod)
    data_center = pod.get("dataCenterId")
    return PodInfo(
        pod_id=str(pod.get("id") or ""),
        name=str(pod.get("name") or ""),
        status=str(pod.get("status") or ""),
        env={str(k): str(v) for k, v in env.items()} if isinstance(env, Mapping) else {},
        cost_per_hr_micros=_micros(pod.get("cost")),
        gpu_type_id=gpu_type,
        gpu_count=gpu_count,
        data_center=(data_center.strip() or None) if isinstance(data_center, str) else None,
        raw=dict(pod),
    )


def _mismatch(body: Mapping[str, Any], answer: Mapping[str, Any]) -> str | None:
    """How the create answer differs from the request in `gpu.id`, `gpu.count` or `cloud`
    (D5), or None. `CreatePodRequest` would accept a body that lost `gpu.count` (RunPod
    reads 1), so the answer is checked before the pod is used."""
    want = body["gpu"]
    gpu = answer.get("gpu")
    if not isinstance(gpu, Mapping):
        return f"mismatch: the answer has no gpu (asked {want['count']} x {want['id']})"
    got_id = gpu.get("id")
    if got_id != want["id"]:
        return f"mismatch: gpu.id {got_id!r}, asked {want['id']!r}"
    got_count = gpu.get("count", 1)
    if isinstance(got_count, bool) or got_count != want["count"]:
        return f"mismatch: gpu.count {got_count!r}, asked {want['count']}"
    cloud = answer.get("cloud")
    if cloud != body["cloud"]:
        return f"mismatch: cloud {cloud!r}, asked {body['cloud']!r}"
    return None


class RunpodServing:
    """`ServingProvider` for `provider: runpod`."""

    def __init__(
        self,
        api: RunpodApi,
        *,
        placement: Placement,
        network: Network,
        start_command: str,
    ) -> None:
        self.api = api
        self.placement = placement
        self.network = network
        self.start_command = start_command

    def _allowed(self, data_center: str) -> bool:
        return any(data_center.startswith(p) for p in self.placement.data_center_prefixes)

    def _create(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """POST /v2/pods. A capacity 400 is `NoCapacity` (D2); any other 4xx a plain
        `CreateFailed`. A failure without a clear answer (no response, a 5xx, which in v2
        is never capacity, or a 2xx Loom cannot use) may still have made the pod: terminate
        any pod listed under its unique name."""
        try:
            return self.api.create_pod(body)
        except RunpodApiError as e:
            if e.no_capacity:
                raise NoCapacity(f"RunPod has no {body['gpu']['id']} free") from None
            unusable = e.status is not None and 200 <= e.status < 300
            if e.status is None or e.status >= 500 or unusable:
                cleaned: list[str] = []
                try:
                    for pod in self.api.find_pods_by_name(str(body["name"])):
                        log.warning(
                            "terminating pod %s, made by an ambiguous create", pod.get("id")
                        )
                        self._terminate(str(pod["id"]))
                        cleaned.append(str(pod["id"]))
                except (RunpodApiError, ValueError) as cleanup:
                    log.error(
                        "cleanup of the ambiguous create %s failed: %s", body["name"], cleanup
                    )
                    cleaned = []
                raise CreateFailed(
                    f"create {body['name']}: {e}",
                    ambiguous=True,
                    cleaned=tuple(cleaned),
                    unusable=unusable,
                ) from None
            raise CreateFailed(f"create {body['name']}: {e}") from None

    def _read_cost(self, info: PodInfo) -> PodInfo:
        """The create answer had no positive `cost`: read the pod once (D10). The record
        read is used when it has one; a failed or empty read keeps `info`."""
        try:
            fetched = self.api.get_pod(info.pod_id)
        except (RunpodApiError, ValueError) as e:
            log.warning("GET of the new pod %s (for its cost) failed: %s", info.pod_id, e)
            return info
        if fetched is None:
            return info
        again = pod_info(fetched)
        return again if again.pod_id == info.pod_id else info

    def _create_sync(self, model: Deployment, name: str, env: dict[str, str]) -> PodInfo:
        try:
            stocked = [dc for dc in self.api.gpu_stock(model.gpu_type_id) if self._allowed(dc)]
        except RunpodApiError as e:
            raise CreateFailed(f"RunPod availability query failed: {e}") from None
        if not stocked:
            raise NoCapacity(
                f"no {'/'.join(self.placement.data_center_prefixes)} datacenter lists "
                f"{model.gpu_type_id} in stock"
            )
        body = pod_body(
            model,
            name,
            env,
            data_center_ids=stocked,
            placement=self.placement,
            network=self.network,
            start_command=self.start_command,
        )
        pod = self._create(body)
        info = pod_info(pod)
        if not info.pod_id:
            raise CreateFailed(f"create {name}: the answer has no pod id", ambiguous=True)
        refusal = _mismatch(body, pod)
        if refusal is None and info.cost_per_hr_micros is None:
            info = self._read_cost(info)
            if info.cost_per_hr_micros is None:
                refusal = PRICE_UNKNOWN
        if refusal is None and info.data_center is not None and not self._allowed(info.data_center):
            refusal = f"placement: {info.data_center}"
        if refusal is not None:
            # Not terminated here: the manager records the pod (id, cost) first, then fails
            # it, so the attempt counts and its spend is billed.
            log.error("RunPod pod %s (%s) is refused: %s", info.pod_id, name, refusal)
            info = dataclasses.replace(info, refusal=refusal)
        return info

    async def create(self, model: Deployment, name: str, env: dict[str, str]) -> PodInfo:
        return await asyncio.to_thread(self._create_sync, model, name, env)

    async def list(self) -> list[PodInfo]:
        """The `loom-serve-*` pods of every listing page (no ports: `runtime` is null)."""
        try:
            pods = await asyncio.to_thread(self.api.list_pods)
        except RunpodApiError as e:
            raise ProviderError(f"RunPod pod listing failed: {e}") from None
        return [pod_info(p) for p in pods if str(p.get("name") or "").startswith(POD_NAME_PREFIX)]

    async def get(self, pod_id: str) -> PodInfo | None:
        try:
            pod = await asyncio.to_thread(self.api.get_pod, pod_id)
        except (RunpodApiError, ValueError) as e:
            raise ProviderError(f"GET pod {pod_id} failed: {e}") from None
        return None if pod is None else pod_info(pod)

    def _terminate(self, pod_id: str) -> None:
        check_pod_id(pod_id)
        try:
            self.api.terminate_pod(pod_id)
            return
        except RunpodApiError as e:
            log.warning("REST terminate of %s failed (%s); trying GraphQL", pod_id, e.status)
        self.api.graphql(TERMINATE_MUTATION, {"podId": pod_id})

    async def terminate(self, pod_id: str) -> None:
        try:
            await asyncio.to_thread(self._terminate, pod_id)
        except (RunpodApiError, ValueError) as e:
            raise ProviderError(f"terminate {pod_id}: {e}") from None

    def endpoints(self, pod: PodInfo) -> Endpoints | None:
        """22 and the proxy port from `runtime.ports` on one IP, once the pod is RUNNING
        and placed (D4, D9). A null `dataCenterId` is "not yet" (None); a datacenter
        outside the prefixes, or a port mapped on a hostname, raises `ProviderError`."""
        if pod.status != "RUNNING" or pod.data_center is None:
            return None
        if not self._allowed(pod.data_center):
            raise ProviderError(
                f"pod {pod.pod_id} runs in {pod.data_center}, outside "
                f"{'/'.join(self.placement.data_center_prefixes)}"
            )
        try:
            ssh = public_port(pod.raw, SSH_PORT)
            proxy = public_port(pod.raw, self.network.proxy_port)
        except RunpodApiError as e:
            raise ProviderError(f"pod {pod.pod_id}: {e}") from None
        if ssh is None or proxy is None or ssh[0] != proxy[0]:
            return None
        return Endpoints(ip=ssh[0], proxy_port=proxy[1], ssh_port=ssh[1])
