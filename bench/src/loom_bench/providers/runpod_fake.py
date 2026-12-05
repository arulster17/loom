"""An in-memory RunPod for tests, importable by any package (the bench's RunPod tests and
the pool manager's, docs/phase1-m2-spec.md §10). Never used outside tests: it serves a
`RunpodApi` through `httpx.MockTransport` and makes no network calls.

It models RunPod's REST API v2 (`https://api.runpod.io/v2`, docs/runpod-v2-migration-spec.md
§2, D14) plus the GraphQL operations Loom still uses:

- Routing is by path, not host (REST and GraphQL share one host in v2): `/graphql` is
  GraphQL, `/v2/...` is REST. A v1 path (`/v1/...`) answers 404 `{"message":"Not Found"}`
  as live; a `/v2/...` path ending in `/` answers 301, as live (Loom never follows it).
- Lists (`GET /v2/pods`, `/v2/network-volumes`, `/v2/queued-pods`) are wrapped
  (`{"pods": [...], "pagination": {"nextCursor", "hasNextPage"}}`), newest first, and
  honour `limit` (1..1000, default 1000) and `cursor` (opaque; valid only for the route
  and parameters that issued it; a bad one is 422). `page_size` forces small pages.
  Unknown parameters are ignored; `filters` must be JSON. Pods added with `cluster=...`
  are hidden unless `includeClusterPods=true`.
- Listed pods carry `runtime: null` and `ssh.direct: null`; `GET /v2/pods/{id}` fills
  both for a RUNNING pod once RunPod "assigned" its ports (`gets_before_ssh` GETs by id,
  or `set_ports`). Until then a RUNNING pod answers `runtime: null`, as live.
  `runtime_gap(id, n)` makes the next `n` GETs by id of a mapped RUNNING pod answer
  `runtime: null` again (or only the ports in `keep`), then the same ports: a model of
  smoke 57733138 (spec D4 "Runtime gaps"), where a pod that had served had no usable
  22/tcp for about 30 s; that run did not log the responses, so whether `runtime` was
  null, the status RUNNING, or the ports the same afterwards is not known.
- Pods are built from a real, redacted v2 pod (`real_pod()`, `runpod_v2_pods/`), and a GET
  by id of a mapped pod answers `runtime` as live: `uptime`, `cpu`, `gpus[]` (one per
  GPU), `memory` and `ports[]`, the latter with RunPod's own `http` entry (private
  19123, on an internal address) that live pods list although Loom asks for 22/tcp only.
  Its place in `ports[]` varies live (runs 2 and 4 of 2026-12-04 listed it first, run 3
  after 22/tcp): the fake lists it first, or last with `http_entry_last`.
- `POST /v2/pods` checks the body against the vendored `CreatePodRequest` (422 with
  `errors`, as v2; `validate_creates=False` turns that off) and answers 201 with a
  `PROVISIONING` pod built from the body; the stored pod is RUNNING from then on.
  `queue_creates` answers 202 with a `QueuedPod` instead (Loom never asks for that).
- `DELETE /v2/pods/{id}` answers 204; an unknown id 404 `pod not found`; a cluster member
  409. Volumes and queued pods likewise (`network volume not found`, `queued pod not
  found`); an unknown `/v2` route 404 `The requested path was not found.`.
- Every REST error is `application/problem+json` `{title, status, detail, errors?,
  code?}`. `fail[(method, path)]` queues injected answers (a status, `(status, detail)`
  or a `Problem`), served before routing; its keys and `bodies()` refuse a path outside
  `/v2/...` and `/graphql` (use `rest_path("/pods")`).
- `POST /v2/pods/{id}/action` (stop, start, restart) and any path containing `/stop`
  raise `AssertionError`: Loom never stops a pod (stopped pods bill for disk); terminate
  is `DELETE`.
- GraphQL: `podTerminate` and `dataCenters` (the `stock` script). Any other document,
  and `dataCenters` while `stock` is None, is HTTP 400 `GRAPHQL_VALIDATION_FAILED`, as
  live; a `"error"` stock entry is an execution error (200 with `errors`).
- Every REST response is checked against the vendored, closed schemas and for v1 keys
  (`runpod_contract`); a violation is recorded in `contract_errors` and raises
  `ContractError`. `check_responses=False` turns that off for a test that serves a bad
  record on purpose.
"""

from __future__ import annotations

import base64
import copy
import itertools
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from importlib import resources
from typing import Any

import httpx
from pydantic import SecretStr

from loom_bench.providers import runpod_contract
from loom_bench.providers.runpod_api import RunpodApi

FAKE_KEY = "rpa_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE"
REST = "https://api.runpod.test/v2"
GRAPHQL = "https://api.runpod.test/graphql"
REST_PATH = "/v2"
GRAPHQL_PATH = "/graphql"

# v2 limits (spec §2.1, §2.2).
MAX_CREATE_BYTES = 102_400
MAX_LIMIT = 1000

PROBLEM_JSON = "application/problem+json"
ROUTE_MISS = "The requested path was not found."
POD_NOT_FOUND = "pod not found"
VOLUME_NOT_FOUND = "network volume not found"
QUEUED_NOT_FOUND = "queued pod not found"
CLUSTER_CONFLICT = "Pod belongs to a cluster and cannot be terminated via the pod endpoints."
VOLUME_TOO_YOUNG = "The volume was created less than five minutes ago; retry later."
RUNNING_ACTIONS = ["stop", "restart", "terminate"]
PROVISIONING_ACTIONS = ["start", "terminate"]
_ACTION_RE = re.compile(rf"^{REST_PATH}/pods/[^/]+/action$")
# RunPod's own port: every mapped pod of the 2026-12-04 smokes listed it in
# `runtime.ports`, on an internal address (`runpod_v2_pods/`), but not always in the same
# place (runs 2 and 4 first, run 3 after 22/tcp). Not a port Loom reads.
RUNPOD_HTTP_ENTRY = {"private": 19123, "public": 60341, "type": "http", "ip": "198.51.100.1"}


def rest_path(path: str) -> str:
    """The full URL path of a REST route: `rest_path("/pods")` is `/v2/pods`. Tests use it
    for `fail` keys and `bodies()` so they never spell the version."""
    if not path.startswith("/"):
        raise ValueError(f"a REST route starts with '/': {path!r}")
    return REST_PATH + path


def _check_path(path: str) -> None:
    if path == GRAPHQL_PATH or path.startswith(REST_PATH + "/"):
        return
    raise ValueError(
        f"{path!r} is not a path the fake serves: use rest_path('/pods') or {GRAPHQL_PATH!r}"
    )


REAL_PODS = ("running", "running_no_datacenter")


def real_pod(name: str = "running") -> dict[str, Any]:
    """A real `GET /v2/pods/{id}` answer of a RUNNING pod with mapped ports, saved during
    the 2026-12-04 smokes and redacted (`runpod_v2_pods/README.md`): `running` (run 4,
    EU-NL-1) or `running_no_datacenter` (run 2, `dataCenterId` null). A fresh copy."""
    if name not in REAL_PODS:
        raise KeyError(f"no real pod {name!r}: one of {', '.join(REAL_PODS)}")
    path = resources.files("loom_bench.providers").joinpath("runpod_v2_pods", f"{name}.json")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def create_response_fixture() -> dict[str, Any]:
    """A v2 `POST /v2/pods` 201 answer (`Pod`): the real pod `real_pod()` as a create
    answers it. No real create answer was saved, so the fields a create answer differs in
    follow RunPod's 201 example: `status` PROVISIONING, `actions` start and terminate, and
    `startedAt`, `runtime` and `ssh.direct` null. Everything else (keys, types, `mounts:
    {}`) is the real pod's."""
    pod = real_pod()
    pod.update(
        status="PROVISIONING", actions=list(PROVISIONING_ACTIONS), startedAt=None, runtime=None
    )
    pod["ssh"]["direct"] = None
    return pod


@dataclass(frozen=True)
class Problem:
    """An injected error answer (`fail` entry): a problem+json body with these fields,
    and extra response headers (e.g. `Retry-After`)."""

    status: int
    detail: str = "injected"
    errors: list[str] | None = None
    code: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)


FailEntry = int | tuple[int, str] | Problem


def problem_body(
    status: int, detail: str, *, errors: list[str] | None = None, code: str | None = None
) -> dict[str, Any]:
    try:
        title = HTTPStatus(status).phrase
    except ValueError:
        title = "Error"
    body: dict[str, Any] = {"title": title, "status": status, "detail": detail}
    if errors is not None:
        body["errors"] = list(errors)
    if code is not None:
        body["code"] = code
    return body


def problem(
    status: int,
    detail: str,
    *,
    errors: list[str] | None = None,
    code: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """A v2 error answer: `application/problem+json`."""
    return httpx.Response(
        status,
        content=json.dumps(problem_body(status, detail, errors=errors, code=code)).encode(),
        headers={"content-type": PROBLEM_JSON, **(headers or {})},
    )


def injected(entry: FailEntry, *, graphql: bool = False) -> httpx.Response:
    """An injected answer (a `fail` entry): problem+json, or a GraphQL `errors` body on
    `/graphql`. Marked as injected, so the contract check skips it unless it is an error."""
    if isinstance(entry, Problem):
        p = entry
    elif isinstance(entry, tuple):
        p = Problem(entry[0], entry[1])
    else:
        p = Problem(entry)
    if graphql:
        response = httpx.Response(
            p.status, json={"errors": [{"message": p.detail}]}, headers=dict(p.headers)
        )
    else:
        response = problem(p.status, p.detail, errors=p.errors, code=p.code, headers=p.headers)
    response.extensions["loom_fake_injected"] = True
    return response


class FailMap(dict[tuple[str, str], list[FailEntry]]):
    """`fail`: (method, full path) -> queued injected answers. Refuses a path the fake
    does not serve, so a stale `/v1/...` key fails loudly instead of matching nothing."""

    def __setitem__(self, key: tuple[str, str], value: list[FailEntry]) -> None:
        _check_path(key[1])
        super().__setitem__(key, value)

    def setdefault(  # type: ignore[override]
        self, key: tuple[str, str], default: list[FailEntry]
    ) -> list[FailEntry]:
        _check_path(key[1])
        return super().setdefault(key, default)

    def update(self, *args: Any, **kw: Any) -> None:
        for key, value in dict(*args, **kw).items():
            self[key] = value


class FakeRunpod:
    """In-memory RunPod (REST v2 + GraphQL) behind `httpx.MockTransport`; see the module
    docstring for what it serves.

    Knobs: `cost_per_hr` (each pod's `cost`), `gets_before_ssh` (GETs by id before a pod's
    ports appear; None: never, unless `set_ports`), `page_size` (forces small list pages),
    `fail`, `rest_delete_status` (pod DELETE answers this status, as for a pod-scoped key),
    `volume_delete_status` (volume DELETE answers this, e.g. 409), `stock`/`stock_gpu`
    (GraphQL availability), `data_center_id` (a created pod's datacenter when the body
    names none), `validate_creates`, `queue_creates`, `edit_create_answer` (edits each 201
    answer, not the stored pod), `check_responses`, `http_entry_last` (a read lists
    RunPod's `http` entry after the pod's own ports, as run 3 of 2026-12-04 did, instead of
    first); and `runtime_gap` (GETs by id of a ready pod that answer `runtime: null`).
    """

    def __init__(
        self,
        *,
        cost_per_hr: float = 1.09,
        gets_before_ssh: int | None = None,
        page_size: int | None = None,
    ) -> None:
        self.pods: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}
        self.queued: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.fail: FailMap = FailMap()
        self.rest_delete_status: int | None = None
        self.volume_delete_status: int | None = None
        # GraphQL `dataCenters` availability, one entry per query (the last repeats): the
        # datacenter ids listing the GPU as available, or "error" for a failed query.
        # None: the query is not understood (HTTP 400, as an unknown document is live).
        self.stock: list[list[str] | str] | None = None
        self.stock_gpu = "NVIDIA L40S"
        self.stock_queries = 0
        self.cost_per_hr = cost_per_hr
        self.created_at = "2026-10-06T07:03:35.426Z"
        self.data_center_id: str | None = "EUR-IS-2"
        # GETs by id of a pod before RunPod assigns its public ports (None: never).
        self.gets_before_ssh = gets_before_ssh
        self.page_size = page_size
        self.validate_creates = True
        self.queue_creates = False
        self.edit_create_answer: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
        self.check_responses = True
        self.http_entry_last = False
        self.contract_errors: list[str] = []
        self._gets: dict[str, int] = {}
        self._ports: dict[str, tuple[str, dict[int, int]]] = {}
        self._gaps: dict[str, tuple[int, frozenset[int]]] = {}  # pod -> (GETs left, kept)
        self._cursors: dict[str, tuple[tuple[Any, ...], int]] = {}
        self._cursor_ids = itertools.count(1)
        self._ids = (f"fakepod{n:06d}" for n in itertools.count(1))
        self._volume_ids = (f"fakevol{n:06d}" for n in itertools.count(1))
        self._queued_ids = (f"clzfakequeued{n:06d}" for n in itertools.count(1))

    def api(self, **kw: Any) -> RunpodApi:
        return RunpodApi(
            SecretStr(FAKE_KEY),
            rest_url=REST,
            graphql_url=GRAPHQL,
            transport=httpx.MockTransport(self.handle),
            sleep=lambda s: None,
            **kw,
        )

    # --- state ------------------------------------------------------------------------

    def _pod_template(self) -> dict[str, Any]:
        """A fresh pod record to fill in; a subclass may change its shape."""
        return create_response_fixture()

    def _running(self, pod: dict[str, Any], pod_id: str) -> None:
        pod.update(
            id=pod_id,
            status="RUNNING",
            actions=list(RUNNING_ACTIONS),
            createdAt=self.created_at,
            startedAt=self.created_at,
            cost=self.cost_per_hr,
            runtime=None,
        )
        ssh = pod.get("ssh")
        if isinstance(ssh, dict):
            ssh["direct"] = None
            if isinstance(ssh.get("proxy"), dict):
                user = f"{pod_id}-64411eb2"
                ssh["proxy"].update(username=user, command=f"ssh {user}@ssh.runpod.io")

    def add_pod(self, **fields: Any) -> dict[str, Any]:
        """A RUNNING v2 pod (the create fixture, `env={}`), then `fields` on top. A pod
        with `cluster={...}` is a cluster member (hidden from listings by default)."""
        pod = self._pod_template()
        pod_id = next(self._ids)
        self._running(pod, pod_id)
        pod["env"] = {}
        pod.update(fields)
        self.pods[pod["id"]] = pod
        return pod

    def add_volume(self, **fields: Any) -> dict[str, Any]:
        """A network volume shaped like `GET /v2/network-volumes` items."""
        vol: dict[str, Any] = {
            "id": next(self._volume_ids),
            "name": "volume",
            "size": 250,
            "dataCenter": "US-MO-1",
            "type": "STANDARD",
        }
        vol.update(fields)
        self.volumes[vol["id"]] = vol
        return vol

    def add_queued_pod(self, **fields: Any) -> dict[str, Any]:
        """A `QueuedPod` (status QUEUED unless `fields` say otherwise)."""
        entry: dict[str, Any] = {
            "id": next(self._queued_ids),
            "status": "QUEUED",
            "podId": None,
            "failureReason": None,
            "name": "queued",
            "image": "runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404",
            "templateId": None,
            "gpu": {"id": "NVIDIA L40S", "count": 1},
            "cloud": "SECURE",
            "dataCenterIds": [],
            "queue": {
                "startsAt": None,
                "expiresAt": "2026-11-05T07:03:35Z",
                "allowedHours": None,
                "notifyEmail": None,
            },
            "createdAt": self.created_at,
            "resolvedAt": None,
        }
        entry.update(fields)
        self.queued[entry["id"]] = entry
        return entry

    def set_ports(
        self, pod_id: str, ip: str | None, ports: Mapping[int, int] | None = None
    ) -> None:
        """RunPod assigned `pod_id` these public ports (private -> public) on `ip`, served
        by `GET /v2/pods/{id}` while the pod is RUNNING; `ip=None` takes them away."""
        if ip is None:
            self._ports.pop(pod_id, None)
        else:
            self._ports[pod_id] = (ip, dict(ports or {}))

    def runtime_gap(self, pod_id: str, gets: int, *, keep: tuple[int, ...] = ()) -> None:
        """The next `gets` GETs by id of `pod_id`, while it is RUNNING with mapped ports,
        answer `runtime: null` and `ssh.direct: null` (with `keep`, `runtime.ports` lists
        only those private ports); the mapping is kept, so the same ports come back
        afterwards. `gets=0` ends a gap. Modelled on smoke 57733138 (2026-12-04), whose
        responses were not logged (spec D4 "Runtime gaps")."""
        if gets > 0:
            self._gaps[pod_id] = (gets, frozenset(keep))
        else:
            self._gaps.pop(pod_id, None)

    def bodies(self, method: str, path: str) -> list[Any]:
        """JSON bodies (None when empty) of the recorded requests to `path` (full path, e.g.
        `rest_path("/pods")` or "/graphql"; the query string is not part of it)."""
        _check_path(path)
        return [
            json.loads(r.content) if r.content else None
            for r in self.requests
            if r.method == method and r.url.path == path
        ]

    # --- transport --------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        """The `httpx.MockTransport` handler: answer, then check the answer."""
        response = self.respond(request)
        self.check_response(request, response)
        return response

    def respond(self, request: httpx.Request) -> httpx.Response:
        """Record `request` and answer it (unchecked)."""
        self.requests.append(request)
        path = request.url.path
        if "/stop" in path or _ACTION_RE.match(path):
            raise AssertionError(
                f"Loom must never stop, start or restart a pod: {request.method} {path}"
            )
        queued = self.fail.get((request.method, path))
        if queued:
            return injected(queued.pop(0), graphql=path == GRAPHQL_PATH)
        if path == GRAPHQL_PATH:
            return self._graphql(json.loads(request.content))
        if not path.startswith(REST_PATH + "/"):
            # What API Gateway answers for a path outside /v2 (e.g. /v1/pods), live.
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/"):
            return httpx.Response(
                301,
                content=b'<a href="' + path.rstrip("/").encode() + b'">Moved Permanently</a>.\n',
                headers={"content-type": "text/html; charset=utf-8", "location": path.rstrip("/")},
            )
        return self._rest(request, path.removeprefix(REST_PATH))

    def _rest(self, request: httpx.Request, rest: str) -> httpx.Response:
        method = request.method
        parts = rest.strip("/").split("/")
        if parts == ["pods"]:
            if method == "POST":
                return self._create(request)
            if method == "GET":
                return self._list_pods(request)
        elif len(parts) == 2 and parts[0] == "pods":
            if method == "GET":
                return self._get_pod(parts[1])
            if method == "DELETE":
                return self._delete_pod(parts[1])
        elif parts == ["network-volumes"] and method == "GET":
            return self._page(request, "networkVolumes", list(self.volumes.values()), filters=True)
        elif len(parts) == 2 and parts[0] == "network-volumes":
            if method == "GET":
                vol = self.volumes.get(parts[1])
                return httpx.Response(200, json=vol) if vol else problem(404, VOLUME_NOT_FOUND)
            if method == "DELETE":
                return self._delete_volume(parts[1])
        elif parts == ["queued-pods"] and method == "GET":
            return self._page(request, "queuedPods", list(self.queued.values()), filters=False)
        elif len(parts) == 2 and parts[0] == "queued-pods":
            entry = self.queued.get(parts[1])
            if entry is None and method in ("GET", "DELETE"):
                return problem(404, QUEUED_NOT_FOUND)
            if method == "GET":
                return httpx.Response(200, json=entry)
            if method == "DELETE":
                assert entry is not None
                if entry["status"] == "QUEUED":
                    entry.update(status="CANCELLED", resolvedAt=None)
                return httpx.Response(204)
        return problem(404, ROUTE_MISS)

    # --- pods -------------------------------------------------------------------------

    def _list_pods(self, request: httpx.Request) -> httpx.Response:
        raw = request.url.params.get("includeClusterPods")
        if raw not in (None, "true", "false"):
            return problem(
                422,
                "Request validation failed.",
                errors=[f"$.includeClusterPods: Value '{raw}' is not a valid boolean"],
            )
        include = raw == "true"
        pods = [p for p in self.pods.values() if include or not p.get("cluster")]
        return self._page(request, "pods", [self._listed(p) for p in pods], filters=True)

    def _listed(self, pod: dict[str, Any]) -> dict[str, Any]:
        """A pod as `GET /v2/pods` lists it: no runtime, no direct SSH (spec §2.2)."""
        out = copy.deepcopy(pod)
        out["runtime"] = None
        if isinstance(out.get("ssh"), dict):
            out["ssh"]["direct"] = None
        return out

    def _get_pod(self, pod_id: str) -> httpx.Response:
        pod = self.pods.get(pod_id)
        if pod is None:
            return problem(404, POD_NOT_FOUND)
        self._assign_ssh(pod)
        return httpx.Response(200, json=self._detailed(pod))

    def _assign_ssh(self, pod: dict[str, Any]) -> None:
        """Counts GETs by id; after `gets_before_ssh` of them RunPod has mapped the pod's
        22/tcp (and every other `N/tcp` in its `ports`) to public ports on one IP."""
        if pod["id"] in self._ports or self.gets_before_ssh is None:
            return
        n = self._gets[pod["id"]] = self._gets.get(pod["id"], 0) + 1
        if n > self.gets_before_ssh:
            index = list(self.pods).index(pod["id"]) + 1
            private = {22}
            for spec in pod.get("ports") or []:
                port, _, kind = str(spec).partition("/")
                if kind == "tcp" and port.isdigit():
                    private.add(int(port))
            mapping = {
                p: (28800 + index if p == 22 else 30000 + index * 10 + k)
                for k, p in enumerate(sorted(private))
            }
            self._ports[pod["id"]] = (f"203.0.113.{(index - 1) % 254 + 1}", mapping)

    def _runtime_ports(self, pod_id: str) -> tuple[str, dict[int, int]] | None:
        """(ip, private -> public) of a pod's mapped ports; None while unmapped."""
        return self._ports.get(pod_id)

    def _detailed(self, pod: dict[str, Any]) -> dict[str, Any]:
        """A pod as `GET /v2/pods/{id}` answers it: runtime and direct SSH while RUNNING."""
        out = copy.deepcopy(pod)
        if out.get("status") != "RUNNING":
            out["runtime"] = None
            if isinstance(out.get("ssh"), dict):
                out["ssh"]["direct"] = None
            return out
        if out.get("runtime") is not None:
            return out  # a test set it by hand
        mapped = self._runtime_ports(pod["id"])
        gap = self._gaps.get(pod["id"]) if mapped is not None else None
        if mapped is not None and gap is not None:
            left, keep = gap
            if left > 1:
                self._gaps[pod["id"]] = (left - 1, keep)
            else:
                del self._gaps[pod["id"]]
            kept = {p: pub for p, pub in mapped[1].items() if p in keep}
            mapped = (mapped[0], kept) if kept else None
        direct: dict[str, Any] | None = None
        if mapped is None:
            # Live: a RUNNING pod without mapped ports answers `runtime: null`.
            out["runtime"] = None
            if isinstance(out.get("ssh"), dict):
                out["ssh"]["direct"] = None
            return out
        ip, mapping = mapped
        ports = [
            {"private": p, "public": pub, "type": "tcp", "ip": ip}
            for p, pub in sorted(mapping.items())
        ]
        if gap is None:
            ports.insert(len(ports) if self.http_entry_last else 0, dict(RUNPOD_HTTP_ENTRY))
        if 22 in mapping:
            direct = {
                "host": ip,
                "port": mapping[22],
                "username": "root",
                "command": f"ssh root@{ip} -p {mapping[22]}",
            }
        gpu = out.get("gpu")
        count = gpu.get("count", 1) if isinstance(gpu, dict) else 0
        out["runtime"] = {
            "uptime": 0,
            "cpu": {"util": 0},
            "gpus": [{"util": 0, "memoryUtil": 0} for _ in range(count)],
            "memory": {"util": 0},
            "ports": ports,
        }
        if isinstance(out.get("ssh"), dict):
            out["ssh"]["direct"] = direct
        return out

    def _delete_pod(self, pod_id: str) -> httpx.Response:
        if self.rest_delete_status is not None:
            return problem(self.rest_delete_status, "access denied")
        pod = self.pods.get(pod_id)
        if pod is None:
            return problem(404, POD_NOT_FOUND)
        if pod.get("cluster"):
            return problem(409, CLUSTER_CONFLICT)
        del self.pods[pod_id]
        self._ports.pop(pod_id, None)
        self._gaps.pop(pod_id, None)
        return httpx.Response(204)

    def _delete_volume(self, volume_id: str) -> httpx.Response:
        if volume_id not in self.volumes:
            return problem(404, VOLUME_NOT_FOUND)
        if self.volume_delete_status is not None:
            detail = VOLUME_TOO_YOUNG if self.volume_delete_status == 409 else "injected"
            return problem(self.volume_delete_status, detail)
        del self.volumes[volume_id]
        return httpx.Response(204)

    # --- create -----------------------------------------------------------------------

    def _create(self, request: httpx.Request) -> httpx.Response:
        raw = request.content
        if len(raw) > MAX_CREATE_BYTES:
            return problem(413, f"request body is over {MAX_CREATE_BYTES} bytes")
        try:
            body = json.loads(raw)
        except ValueError:
            return problem(400, "request body is not valid JSON")
        if not isinstance(body, dict):
            return problem(422, "Request validation failed.", errors=["$: got non-object"])
        if self.validate_creates:
            errs = runpod_contract.errors(body, "CreatePodRequest")
            if errs:
                return problem(422, "Request validation failed.", errors=errs)
            rule = _handler_rule(body)
            if rule:
                return problem(400, rule)
        if self.queue_creates:
            entry = self.add_queued_pod(
                name=body.get("name", ""),
                image=body.get("image"),
                gpu=_base_gpu(body.get("gpu")),
                cloud=body.get("cloud", "SECURE"),
                dataCenterIds=list(body.get("dataCenterIds") or []),
            )
            return httpx.Response(
                202, json=entry, headers={"location": rest_path(f"/queued-pods/{entry['id']}")}
            )
        pod = self._pod_from(body)
        self.pods[pod["id"]] = pod
        answer = copy.deepcopy(pod)
        answer.update(status="PROVISIONING", actions=list(PROVISIONING_ACTIONS), startedAt=None)
        if self.edit_create_answer is not None:
            answer = self.edit_create_answer(answer) or answer
        return httpx.Response(201, json=answer)

    def _pod_from(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """The pod a create makes: the template, then what the body asked for."""
        pod = self._pod_template()
        self._running(pod, next(self._ids))
        dcs = body.get("dataCenterIds") or []
        pod.update(
            name=body.get("name", ""),
            image=body.get("image", ""),
            args=body.get("args", ""),
            disk=body.get("disk", pod.get("disk", 20)),
            ports=list(body.get("ports") or []),
            env=dict(body.get("env") or {}),
            registry=None,
            mounts=copy.deepcopy(body.get("mounts") or {}),
            cloud=body.get("cloud", "SECURE"),
            dataCenterId=dcs[0] if dcs else self.data_center_id,
            template=body.get("templateId"),
            locked=False,
            globalNetworking={"enabled": bool(body.get("globalNetworking", False))},
        )
        for key in ("entrypoint", "cmd"):
            if key in body:
                pod[key] = list(body[key])
            else:
                pod.pop(key, None)
        gpu, cpu = body.get("gpu"), body.get("cpu")
        if isinstance(gpu, Mapping):
            count = gpu.get("count", 1)
            pod["gpu"] = {
                "id": gpu.get("id"),
                "count": count,
                "vcpuCount": 16 * count,
                "memory": 62 * count,
            }
            pod.pop("cpu", None)
        elif isinstance(cpu, Mapping):
            vcpus = cpu.get("vcpuCount", 2)
            pod["cpu"] = {"id": cpu.get("id"), "vcpuCount": vcpus, "memory": 4 * vcpus}
            pod.pop("gpu", None)
            pod["cudaVersion"] = None
        return pod

    # --- lists ------------------------------------------------------------------------

    def _page(
        self, request: httpx.Request, key: str, items: list[dict[str, Any]], *, filters: bool
    ) -> httpx.Response:
        """One page of `items` (insertion order; served newest first) under `key`."""
        params = request.url.params
        raw_limit = params.get("limit")
        limit = MAX_LIMIT
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except ValueError:
                return problem(
                    422,
                    "Request validation failed.",
                    errors=[f"$: Value '{raw_limit}' is not a valid integer"],
                )
            if limit < 1:
                return problem(
                    422, "Request validation failed.", errors=[f"$: minimum: got {limit}, want 1"]
                )
            if limit > MAX_LIMIT:
                return problem(
                    422,
                    "Request validation failed.",
                    errors=[f"$: maximum: got {limit:,}, want {MAX_LIMIT:,}"],
                )
        if filters and params.get("filters") is not None:
            try:
                json.loads(params["filters"])
            except ValueError:
                return problem(
                    422,
                    "Request validation failed.",
                    errors=[f"$: Value '{params['filters']}' is not valid JSON"],
                )
        signature = (
            request.url.path,
            tuple(sorted((k, v) for k, v in params.multi_items() if k != "cursor")),
        )
        offset = 0
        cursor = params.get("cursor")
        if cursor is not None:
            issued = self._cursors.get(cursor)
            if issued is None or issued[0] != signature:
                if key == "pods":
                    return problem(422, "Invalid pagination cursor")
                return problem(
                    422,
                    "Request validation failed.",
                    errors=["$.cursor: is not a cursor issued by this operation"],
                )
            offset = issued[1]
        size = min(limit, self.page_size) if self.page_size else limit
        newest_first = list(reversed(items))
        page = newest_first[offset : offset + size]
        more = offset + size < len(newest_first)
        next_cursor = None
        if more:
            next_cursor = base64.b64encode(
                f"loom-fake-cursor:{next(self._cursor_ids)}?>".encode()
            ).decode()
            self._cursors[next_cursor] = (signature, offset + size)
        return httpx.Response(
            200,
            json={key: page, "pagination": {"nextCursor": next_cursor, "hasNextPage": more}},
        )

    # --- contract ---------------------------------------------------------------------

    def check_response(self, request: httpx.Request, response: httpx.Response) -> None:
        """Check a REST answer against the vendored, closed v2 schemas and for v1 keys.
        GraphQL, off-`/v2` paths, redirects and injected non-error answers are skipped."""
        if not self.check_responses:
            return
        problems = response_problems(request, response)
        if problems:
            message = f"{request.method} {request.url.path} -> {response.status_code}: {problems}"
            self.contract_errors.append(message)
            raise runpod_contract.ContractError(
                "fake RunPod answer breaks the v2 contract: " + message
            )

    # --- GraphQL ----------------------------------------------------------------------

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        query = body.get("query", "")
        if "podTerminate" in query:
            pod_id = str((body.get("variables") or {}).get("podId"))
            self.pods.pop(pod_id, None)
            self._ports.pop(pod_id, None)
            self._gaps.pop(pod_id, None)
            return httpx.Response(200, json={"data": {"podTerminate": None}})
        if "dataCenters" in query and self.stock is not None:
            self.stock_queries += 1
            entry = self.stock.pop(0) if len(self.stock) > 1 else self.stock[0]
            if entry == "error":
                return httpx.Response(200, json={"errors": [{"message": "upstream timeout"}]})
            all_dcs = ["US-TX-3", "US-TX-4", "OC-AU-1", "EUR-IS-2", "EU-NL-1"]
            centers = [
                {
                    "id": dc,
                    "gpuAvailability": [
                        {
                            "gpuTypeId": self.stock_gpu,
                            "stockStatus": "Low" if dc in entry else None,
                            "available": dc in entry,
                        },
                        {
                            "gpuTypeId": "NVIDIA H100 80GB HBM3",
                            "stockStatus": "High",
                            "available": True,
                        },
                    ],
                }
                for dc in all_dcs
            ]
            return httpx.Response(200, json={"data": {"dataCenters": centers}})
        return graphql_validation_error("Cannot query field: the fake does not know this document")


def graphql_validation_error(message: str) -> httpx.Response:
    """What GraphQL answers live for a document that fails validation: HTTP 400."""
    return httpx.Response(
        400,
        json={
            "errors": [{"message": message, "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]
        },
    )


def _handler_rule(body: Mapping[str, Any]) -> str | None:
    """The cross-field rules v2 enforces past the schema (a 400)."""
    if ("gpu" in body) == ("cpu" in body):
        return "exactly one of gpu or cpu must be set"
    gpu = body.get("gpu") or {}
    if gpu.get("allowedCudaVersions") and gpu.get("minCudaVersion"):
        return "gpu.allowedCudaVersions and gpu.minCudaVersion cannot be combined"
    return None


def _base_gpu(gpu: Any) -> dict[str, Any]:
    if not isinstance(gpu, Mapping):
        return {"id": "", "count": 1}
    return {"id": gpu.get("id", ""), "count": gpu.get("count", 1)}


# (method, route pattern, status) -> the closed schema the answer must match.
_RESPONSE_SCHEMAS: tuple[tuple[str, re.Pattern[str], int, str | None], ...] = tuple(
    (method, re.compile(pattern), status, schema)
    for method, pattern, status, schema in (
        ("GET", r"^/pods$", 200, "ListPodsResponseClosed"),
        ("POST", r"^/pods$", 201, "PodClosed"),
        ("POST", r"^/pods$", 202, "QueuedPodClosed"),
        ("GET", r"^/pods/[^/]+$", 200, "PodClosed"),
        ("DELETE", r"^/pods/[^/]+$", 204, None),
        ("GET", r"^/network-volumes$", 200, "ListNetworkVolumesResponseClosed"),
        ("GET", r"^/network-volumes/[^/]+$", 200, "NetworkVolumeClosed"),
        ("DELETE", r"^/network-volumes/[^/]+$", 204, None),
        ("GET", r"^/queued-pods$", 200, "ListQueuedPodsResponseClosed"),
        ("GET", r"^/queued-pods/[^/]+$", 200, "QueuedPodClosed"),
        ("DELETE", r"^/queued-pods/[^/]+$", 204, None),
    )
)


def response_problems(request: httpx.Request, response: httpx.Response) -> list[str]:
    """Why a fake REST answer breaks the v2 contract (empty when it does not)."""
    path = request.url.path
    if not path.startswith(REST_PATH + "/") or path.endswith("/"):
        return []  # GraphQL, an off-/v2 path (API Gateway's 404) or the trailing-slash 301
    status = response.status_code
    injected = bool(response.extensions.get("loom_fake_injected"))
    if 300 <= status < 400 or (injected and status < 400):
        return []
    route = path.removeprefix(REST_PATH)
    try:
        body = json.loads(response.content) if response.content else None
    except ValueError:
        return [f"body is not JSON: {response.content[:200]!r}"]
    if status >= 400:
        out: list[str] = []
        if response.headers.get("content-type", "").split(";")[0] != PROBLEM_JSON:
            out.append(f"content-type {response.headers.get('content-type')!r}, not {PROBLEM_JSON}")
        name = (
            "ConflictResponseClosed"
            if (request.method, route, status) == ("POST", "/pods", 409)
            else "ErrorResponseClosed"
        )
        out += runpod_contract.errors(body, name)
        if isinstance(body, dict) and body.get("status") != status:
            out.append(f"problem status {body.get('status')!r} is not the HTTP status")
        return out
    for method, pattern, expected, schema in _RESPONSE_SCHEMAS:
        if method == request.method and pattern.match(route) and expected == status:
            if schema is None:
                return [] if not response.content else ["a 204 answer has a body"]
            out = runpod_contract.errors(body, schema)
            out += [f"v1 key {k}" for k in runpod_contract.v1_keys(body)]
            if schema == "ListPodsResponseClosed" and isinstance(body, dict):
                for i, pod in enumerate(body.get("pods") or []):
                    if not isinstance(pod, dict):
                        continue
                    if pod.get("runtime") is not None:
                        out.append(f"$.pods[{i}].runtime is not null in a listing")
                    ssh = pod.get("ssh")
                    if isinstance(ssh, dict) and ssh.get("direct") is not None:
                        out.append(f"$.pods[{i}].ssh.direct is not null in a listing")
            return out
    return [f"unexpected {status} for {request.method} {route}"]
