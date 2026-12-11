"""RunPod REST (v2) and GraphQL client, and loading the account API key.

The account key comes from `RUNPOD_API_KEY`, falling back to the macOS Keychain
(service `RUNPOD_API_KEY`). It is held as a `SecretStr`, sent only in the
`Authorization: Bearer` header (never a URL parameter), and redacted from every error.

Pods are created, read, listed and deleted through REST v2 (`https://api.runpod.io/v2`,
docs/runpod-v2-migration-spec.md). `check_rest_url` refuses any other base path (a stale
`rest.runpod.io/v1` setting fails at construction, D12). Every status outside 2xx raises
`RunpodApiError` (redirects are never followed), and each call accepts only its own
success status: create 201, get and list 200, delete and queued-pod cancel 204 (D3). A 404
counts as "already gone" only with the endpoint's own problem+json `detail` (`pod not
found`, `queued pod not found`); a route miss or any other 404 is an error. Lists are
wrapped and paginated: `paginate` walks every page and fails closed on any oddity (§5).
Idempotent calls retry 429 and 5xx (honouring a capped `Retry-After`, D11); a create is
retried only on 429 (D2). A create refused with 400 and a capacity `detail` is
`no_capacity` (D2); a 5xx never is. Ports and IPs come from `runtime.ports`, which RunPod
fills only on `GET /v2/pods/{id}` (D4).

Terminating goes through REST `DELETE /v2/pods/{id}` and falls back to GraphQL
`podTerminate` on 401/403, which is also the only route the pod-scoped key RunPod injects
into a pod may use. Pods are never stopped: a stopped pod keeps billing for its disk.
`terminate_pod_answer` says what the terminate got back (the DELETE's status, whether a
404 `pod not found` was taken as already gone, whether GraphQL was used), and every
DELETE's answer is logged: closing the v2 migration needs the DELETE's 204 seen
(docs/runpod-v2-migration-spec.md §9 step 7). Stock (`gpu_stock`) stays on GraphQL (D13).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from types import TracebackType
from typing import Any, Self

import httpx
from pydantic import SecretStr

from loom_bench.money import Micros

# One copy of the base-URL check and the pagination walk (D7, D12): the reaper Lambda's
# file is zipped alone by Terraform, so they live there (stdlib only) and are imported here.
from loom_bench.providers.runpod_reaper_lambda import (
    ListingError,
    check_rest_url,
    paginate,
)

REST_URL = "https://api.runpod.io/v2"
GRAPHQL_URL = "https://api.runpod.io/graphql"
KEY_ENV = "RUNPOD_API_KEY"
KEYCHAIN_SERVICE = "RUNPOD_API_KEY"
# Pod, volume and queued-pod ids (D8): fits the live 14-character id, the spec's examples
# (`7h9k2m4n6p`, `pod_abc123`) and cuid-like queued ids, and refuses anything that could
# change a URL path (`/`, `.`, `%`, `?`, `#`, whitespace, upper case).
POD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{5,63}$")
# `POST /v2/pods` answers 413 above this many bytes (D2); refused before sending.
MAX_CREATE_BODY_BYTES = 102_400
# Every list page asks for the most v2 allows; `paginate` stops at its MAX_PAGES (§5).
LIST_LIMIT = 1000
# Idempotent requests are retried on these statuses and on transport errors.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# A create is retried only on 429: rate limiting happens before any deployment (D2).
CREATE_RETRY_STATUSES = frozenset({429})
RETRIES = 3
RETRY_AFTER_CAP_S = 30.0
# Each parsed problem field shown in an error message is cut to this many characters.
MESSAGE_FIELD_CAP = 2000
TERMINATE_MUTATION = "mutation Terminate($podId: String!) { podTerminate(input: {podId: $podId}) }"
# The 404 `detail` each endpoint gives for its own missing resource (live, D3).
POD_NOT_FOUND = "pod not found"
QUEUED_POD_NOT_FOUND = "queued pod not found"

log = logging.getLogger(__name__)


def _cap(text: str) -> str:
    return text[:MESSAGE_FIELD_CAP]


def _problem_fields(raw: str) -> tuple[bool, str | None, list[str] | None, str | None]:
    """(is a JSON object, `detail`, `errors`, `code`) of an error body: v2's
    problem+json, or GraphQL's `{"errors": [{"message": ...}]}`."""
    try:
        body = json.loads(raw)
    except ValueError:
        return False, None, None, None
    if not isinstance(body, dict):
        return False, None, None, None
    detail = body.get("detail") if isinstance(body.get("detail"), str) else None
    errors: list[str] | None = None
    if isinstance(body.get("errors"), list):
        errors = []
        for e in body["errors"]:
            if isinstance(e, str):
                errors.append(e)
            elif isinstance(e, dict) and isinstance(e.get("message"), str):
                errors.append(e["message"])
            else:
                errors.append(json.dumps(e))
    code = body.get("code") if isinstance(body.get("code"), str) else None
    return True, detail, errors, code


class RunpodApiError(RuntimeError):
    """A failed RunPod call. `detail` is the raw (redacted) body or reason; a problem+json
    body's `detail`, `errors` and `code` are parsed into `problem_detail`, `errors` and
    `code`, and the message is built from them (each cut to 2000 characters). `path` is
    relative to the REST base (`/pods`), or `graphql`; never a query string."""

    def __init__(self, method: str, path: str, status: int | None, detail: str) -> None:
        is_object, problem_detail, errors, code = _problem_fields(detail)
        parts: list[str] = []
        if problem_detail:
            parts.append(_cap(problem_detail))
        if errors:
            parts.append("errors: " + _cap("; ".join(errors)))
        if code:
            parts.append("code " + _cap(code))
        text = " | ".join(parts) if parts else detail[:500]
        super().__init__(f"RunPod {method} {path} failed ({status or 'no response'}): {text}")
        self.method = method
        self.path = path
        self.status = status
        self.detail = detail
        self.problem_detail = problem_detail
        self.errors = errors
        self.code = code
        self._json_object = is_object

    @property
    def no_capacity(self) -> bool:
        """RunPod refused to create a pod because no matching GPU is free right now (D2).

        v2 answers a capacity refusal with 400 and a human-readable `detail` only (no code),
        the same status as a rule violation, so match the detail narrowly. A 5xx is never
        capacity: it may hide a created pod, which the caller must find and terminate.
        """
        if self.method != "POST" or self.path != "/pods" or self.status != 400:
            return False
        text = self.problem_detail if self._json_object else self.detail
        return text is not None and _NO_CAPACITY.search(text) is not None


# RunPod's create-pod refusals when the requested GPU is out of stock: v1's phrases, the
# create operation's "could not be placed", and plain capacity phrases. Narrow on purpose:
# a missed refusal fails loudly with its detail; a rule violation read as capacity would be
# waited out silently. The spec's generic "request could not be processed" must not match.
_NO_CAPACITY = re.compile(
    r"no instances currently available|not enough free gpus|no longer any instances"
    r"|could not be placed|no capacity|insufficient capacity|out of capacity",
    re.IGNORECASE,
)


def _keychain_lookup() -> str | None:
    """The key from the macOS login Keychain, or None (also off macOS)."""
    if sys.platform != "darwin" or shutil.which("security") is None:
        return None
    user = os.environ.get("USER", "")
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-a", user, "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = proc.stdout.strip()
    return value if proc.returncode == 0 and value else None


def load_runpod_api_key(
    env: Mapping[str, str] | None = None,
    *,
    keychain: Callable[[], str | None] | None = None,
) -> SecretStr | None:
    """The account API key from `env` (default `os.environ`), then the Keychain."""
    env = os.environ if env is None else env
    value = env.get(KEY_ENV, "").strip()
    if not value:
        value = ((keychain or _keychain_lookup)() or "").strip()
    return SecretStr(value) if value else None


def usd_to_micros(value: float | int | str | Decimal) -> Micros:
    """A dollar amount from the API (e.g. a pod's `cost`, 1.09 USD/h) in micros, rounded up.

    Parsed through `str` so 1.09 is exactly 1_090_000, not a binary-float neighbour.
    """
    micros = (Decimal(str(value)) * 1_000_000).to_integral_value(rounding=ROUND_CEILING)
    if micros < 0:
        raise ValueError(f"negative amount {value!r}")
    return int(micros)


def check_pod_id(pod_id: str) -> str:
    """`pod_id` if it is a RunPod id safe to put in a URL path (pods, volumes and queued
    pods share the rule, D8); else ValueError."""
    if not isinstance(pod_id, str) or not POD_ID_RE.fullmatch(pod_id):
        raise ValueError(f"not a RunPod id: {pod_id!r}")
    return pod_id


_CUDA_RE = re.compile(r"^(\d+)\.(\d+)$")


def cuda_floor(versions: Iterable[str]) -> str:
    """The lowest of `versions` (`"13.0"`, `"12.8"`, ...) compared as (major, minor)
    integers, so `12.9` < `12.10`. Sent as `gpu.minCudaVersion` (D1): v2's
    `allowedCudaVersions` matches exactly, while Loom's list means "this and newer"."""
    parsed: list[tuple[int, int, str]] = []
    for v in versions:
        m = _CUDA_RE.fullmatch(v) if isinstance(v, str) else None
        if m is None:
            raise ValueError(f"not a CUDA version (major.minor): {v!r}")
        parsed.append((int(m.group(1)), int(m.group(2)), v))
    if not parsed:
        raise ValueError("no CUDA versions")
    return min(parsed)[2]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def public_port(pod: Mapping[str, Any], port: int) -> tuple[str, int] | None:
    """(public IP, port) RunPod mapped to the pod's `port`/tcp, or None until it has.

    Reads `runtime.ports[]` (D4), which v2 fills only on `GET /v2/pods/{id}` of a RUNNING
    pod (listings carry `runtime: null`): the first entry with `private == port`, `type`
    tcp (any case), an integer `public` and a string `ip`. An entry missing any of these
    does not match. A matching entry whose `ip` is not an IP address raises
    `RunpodApiError`: the pod is unusable (Loom records and dials IPs). `ssh.direct` is
    not read ("Hostname or IP"), so 22 and the proxy port come from one source.
    """
    runtime = pod.get("runtime")
    ports = runtime.get("ports") if isinstance(runtime, Mapping) else None
    if not isinstance(ports, list):
        return None
    for entry in ports:
        if not isinstance(entry, Mapping):
            continue
        kind, public, ip = entry.get("type"), entry.get("public"), entry.get("ip")
        if (
            not _is_int(entry.get("private"))
            or entry["private"] != port
            or not isinstance(kind, str)
            or kind.lower() != "tcp"
            or not isinstance(public, int)
            or isinstance(public, bool)
            or not isinstance(ip, str)
        ):
            continue
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            pod_id = pod.get("id")
            where = (
                f"/pods/{pod_id}"
                if isinstance(pod_id, str) and POD_ID_RE.fullmatch(pod_id)
                else "/pods/{id}"
            )
            raise RunpodApiError(
                "GET", where, 200, f"port {port}/tcp is mapped on {ip!r}, not an IP address"
            ) from None
        return ip, public
    return None


def public_ssh(pod: Mapping[str, Any]) -> tuple[str, int] | None:
    """(public IP, port) mapped to the pod's 22/tcp, or None until RunPod assigns them."""
    return public_port(pod, 22)


@dataclass(frozen=True)
class TerminateAnswer:
    """What one terminate got back. `delete_status`: the REST `DELETE /pods/{id}`'s HTTP
    status (204; 404 only with the endpoint's own `pod not found`, then `already_gone`;
    401 or 403 when REST refused the key, then `graphql_fallback`: GraphQL `podTerminate`
    answered without errors)."""

    delete_status: int
    already_gone: bool = False
    graphql_fallback: bool = False

    def record(self) -> dict[str, Any]:
        return {
            "delete_status": self.delete_status,
            "already_gone": self.already_gone,
            "graphql_fallback": self.graphql_fallback,
        }


def _retry_after(response: httpx.Response) -> float | None:
    """`Retry-After` in whole seconds, capped (D11); None when missing or not an integer."""
    value = response.headers.get("retry-after", "").strip()
    if not value.isascii() or not value.isdigit():
        return None
    return min(float(int(value)), RETRY_AFTER_CAP_S)


def _gone(response: httpx.Response, detail: str) -> bool:
    """A 404 whose body is the endpoint's own problem+json for a missing resource (D3):
    a JSON object with `status` 404 and exactly this `detail`, any case."""
    if response.status_code != 404:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return (
        isinstance(body, dict)
        and body.get("status") == 404
        and isinstance(body.get("detail"), str)
        and body["detail"].casefold() == detail.casefold()
    )


class RunpodApi:
    """Synchronous client; async callers wrap calls in `asyncio.to_thread`."""

    def __init__(
        self,
        api_key: SecretStr,
        *,
        rest_url: str = REST_URL,
        graphql_url: str = GRAPHQL_URL,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        user_agent: str = "loom-bench",
    ) -> None:
        if not api_key.get_secret_value():
            raise ValueError("empty RunPod API key")
        self.rest_url = check_rest_url(rest_url)
        self._key = api_key
        self.graphql_url = graphql_url
        self._sleep = sleep
        self._client = httpx.Client(
            headers={
                "Authorization": f"Bearer {api_key.get_secret_value()}",
                "User-Agent": user_agent,
            },
            transport=transport,
            timeout=timeout_s,
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"RunpodApi(rest_url={self.rest_url!r}, graphql_url={self.graphql_url!r})"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _redact(self, text: str) -> str:
        key = self._key.get_secret_value()
        return text.replace(key, "***") if key else text

    def _send(
        self,
        method: str,
        url: str,
        path: str,
        *,
        content: bytes | None = None,
        params: Mapping[str, str] | None = None,
        retry_statuses: frozenset[int] = frozenset(),
        retry_transport: bool = False,
        gone: str | None = None,
    ) -> httpx.Response | None:
        """One call, with retries: the 2xx response, None for a 404 whose problem `detail`
        is `gone` (the endpoint's own not-found), or `RunpodApiError` for anything else
        (3xx included: redirects are never followed). Retried statuses wait `Retry-After`
        when it is an integer (capped), else `2**attempt` s. `path` (relative, no query)
        is what errors show."""
        attempts = RETRIES if (retry_statuses or retry_transport) else 1
        headers = {"Content-Type": "application/json"} if content is not None else None
        for attempt in range(1, attempts + 1):
            try:
                resp = self._client.request(
                    method, url, content=content, params=params, headers=headers
                )
            except httpx.RequestError as e:
                # Any error once the request has started (a transport error, or one after
                # it was sent, such as a response body that does not decode): no usable
                # answer, so for a create a pod may exist (status None: `RunpodProvider.
                # _create` searches by name, records and holds; the review of d884ea4).
                if not retry_transport or attempt == attempts:
                    raise RunpodApiError(method, path, None, self._redact(repr(e))) from None
                self._sleep(2.0**attempt)
                continue
            if resp.status_code in retry_statuses and attempt < attempts:
                wait = _retry_after(resp)
                self._sleep(2.0**attempt if wait is None else wait)
                continue
            if gone is not None and _gone(resp, gone):
                return None
            if not 200 <= resp.status_code < 300:
                raise RunpodApiError(method, path, resp.status_code, self._redact(resp.text))
            return resp
        raise AssertionError("unreachable")

    def _rest(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        retry: bool,
        gone: str | None = None,
    ) -> httpx.Response | None:
        """A REST call on `rest_url + path` (`path` never ends in `/`). `retry`: an
        idempotent call, retried on RETRY_STATUSES and transport errors."""
        content = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        return self._send(
            method,
            self.rest_url + path,
            path,
            content=content,
            params=params,
            retry_statuses=RETRY_STATUSES if retry else frozenset(),
            retry_transport=retry,
            gone=gone,
        )

    def _expect(self, resp: httpx.Response, method: str, path: str, status: int) -> httpx.Response:
        if resp.status_code != status:
            raise RunpodApiError(
                method,
                path,
                resp.status_code,
                self._redact(f"expected {status}, got {resp.status_code}: {resp.text[:500]}"),
            )
        return resp

    def _json_object(self, resp: httpx.Response, method: str, path: str) -> dict[str, Any]:
        try:
            out = resp.json()
        except ValueError:
            out = None
        if not isinstance(out, dict):
            raise RunpodApiError(method, path, resp.status_code, "response is not a JSON object")
        return out

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The `data` of a GraphQL call. GraphQL `errors` raise, whether in a 200 (an
        execution error) or an HTTP 400 (a validation error, as GraphQL answers live); so
        does any other non-2xx. Not retried."""
        body: dict[str, Any] = {"query": query}
        if variables:
            body["variables"] = dict(variables)
        resp = self._send("POST", self.graphql_url, "graphql", content=json.dumps(body).encode())
        assert resp is not None
        try:
            out = resp.json()
        except ValueError:
            out = None
        if not isinstance(out, dict):
            raise RunpodApiError("POST", "graphql", resp.status_code, "non-JSON response")
        if out.get("errors"):
            errors = out["errors"] if isinstance(out["errors"], list) else [out["errors"]]
            messages = "; ".join(
                str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors
            )
            raise RunpodApiError("POST", "graphql", resp.status_code, self._redact(messages))
        data = out.get("data")
        return data if isinstance(data, dict) else {}

    def gpu_stock(self, gpu_type_id: str) -> list[str]:
        """The Secure Cloud datacenters that list `gpu_type_id` as available right now,
        best-stocked first (High, Medium, Low).

        This is the per-datacenter signal that matched what pod creates got on 2026-11-02:
        `gpuTypes.lowestPrice.stockStatus` kept saying "Low" for L40S through 11 h of
        refused creates, while `dataCenters.gpuAvailability` showed no datacenter with
        stock. A malformed answer raises `RunpodApiError`, so callers can fall back.
        """
        data = self.graphql(
            "query { dataCenters { id gpuAvailability { gpuTypeId stockStatus available } } }"
        )
        centers = data.get("dataCenters")
        if not isinstance(centers, list):
            raise RunpodApiError("POST", "graphql", 200, "dataCenters is not a list")
        rank = {"High": 0, "Medium": 1, "Low": 2}
        stocked: list[tuple[int, str]] = []
        for dc in centers:
            if not isinstance(dc, Mapping) or not isinstance(dc.get("id"), str):
                raise RunpodApiError("POST", "graphql", 200, "a datacenter has no id")
            for gpu in dc.get("gpuAvailability") or ():
                if (
                    isinstance(gpu, Mapping)
                    and gpu.get("gpuTypeId") == gpu_type_id
                    and gpu.get("available") is True
                ):
                    stocked.append((rank.get(str(gpu.get("stockStatus")), 3), dc["id"]))
                    break
        # Stable: datacenters of the same stock level keep RunPod's listing order.
        return [dc for _, dc in sorted(stocked, key=lambda s: s[0])]

    def create_pod(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """POST /pods; the 201 answer (the pod, `PROVISIONING`).

        Retried only on 429 (nothing was deployed). Any other failure is not retried: a
        5xx or a lost answer may still have created the pod, so the caller finds it by
        name and terminates it (see `find_pods_by_name`). A 400 is logged whole at
        WARNING (the first real capacity text shows there; `no_capacity`, D2). A 202
        (queued: Loom never sends `queue`) cancels the queued pod, best effort, and
        raises; so does any other 2xx. A body over the 102,400-byte limit is refused
        before sending.
        """
        content = json.dumps(dict(body), separators=(",", ":")).encode()
        if len(content) > MAX_CREATE_BODY_BYTES:
            raise RunpodApiError(
                "POST",
                "/pods",
                413,
                f"create body is {len(content)} bytes, over RunPod's {MAX_CREATE_BODY_BYTES}",
            )
        try:
            resp = self._send(
                "POST",
                self.rest_url + "/pods",
                "/pods",
                content=content,
                retry_statuses=CREATE_RETRY_STATUSES,
            )
        except RunpodApiError as e:
            if e.status == 400:
                log.warning(
                    "RunPod refused a create (400, no_capacity=%s): detail=%r errors=%r",
                    e.no_capacity,
                    e.problem_detail if e.problem_detail is not None else e.detail,
                    e.errors,
                )
            raise
        assert resp is not None
        if resp.status_code == 202:
            self._queued_create(resp)
        self._expect(resp, "POST", "/pods", 201)
        out = self._json_object(resp, "POST", "/pods")
        if not isinstance(out.get("id"), str) or not out["id"]:
            raise RunpodApiError("POST", "/pods", 201, "response has no pod id")
        return out

    def _queued_create(self, resp: httpx.Response) -> None:
        """A create answered 202 (queued): cancel the queued pod if its id is readable,
        then raise. The reapers are the backstop for an entry that remains."""
        try:
            entry = resp.json()
        except ValueError:
            entry = None
        queued_id = entry.get("id") if isinstance(entry, dict) else None
        outcome = "no readable queued pod id; not cancelled"
        if isinstance(queued_id, str):
            try:
                self.cancel_queued_pod(queued_id)
                outcome = f"queued pod {queued_id} cancelled"
            except (RunpodApiError, ValueError) as e:
                outcome = f"queued pod {queued_id!r} not cancelled: {e}"
                log.error("cancelling queued pod %r failed: %s", queued_id, e)
        raise RunpodApiError(
            "POST", "/pods", 202, f"RunPod queued the create, which Loom never asks for; {outcome}"
        )

    def get_pod(self, pod_id: str) -> dict[str, Any] | None:
        """GET /pods/{id} (200 with the pod, ports in `runtime.ports`); None only for the
        endpoint's own 404 `pod not found`."""
        path = f"/pods/{check_pod_id(pod_id)}"
        resp = self._rest("GET", path, retry=True, gone=POD_NOT_FOUND)
        if resp is None:
            return None
        return self._json_object(self._expect(resp, "GET", path, 200), "GET", path)

    def list_pods(self) -> list[dict[str, Any]]:
        """Every pod on the account, cluster members included, from every page of
        `GET /pods` (newest first). Any oddity in any page raises `RunpodApiError` (§5):
        a partial list is never returned. Each record has `runtime: null` (no ports)."""

        def fetch(cursor: str | None) -> Any:
            params = {"includeClusterPods": "true", "limit": str(LIST_LIMIT)}
            if cursor is not None:
                params["cursor"] = cursor
            resp = self._rest("GET", "/pods", params=params, retry=True)
            assert resp is not None
            self._expect(resp, "GET", "/pods", 200)
            try:
                return resp.json()
            except ValueError:
                raise RunpodApiError("GET", "/pods", 200, "response is not JSON") from None

        try:
            pods, pages = paginate(fetch, "pods", what="pods")
        except ListingError as e:
            raise RunpodApiError("GET", "/pods", 200, str(e)) from None
        log.debug("listed %d RunPod pods in %d page(s)", len(pods), pages)
        return [dict(p) for p in pods]

    def find_pods_by_name(self, name: str) -> list[dict[str, Any]]:
        """Pods named `name` (v2 has no name filter: filtered here, over every page)."""
        return [p for p in self.list_pods() if p.get("name") == name]

    def delete_pod(self, pod_id: str) -> None:
        """DELETE /pods/{id} (terminate): done on 204, or when the endpoint answers 404
        `pod not found` (already gone). Anything else raises, 2xx and 3xx included."""
        self.delete_pod_status(pod_id)

    def delete_pod_status(self, pod_id: str) -> int:
        """`delete_pod`, returning the status it was done on: 204, or 404 when the
        endpoint's own `pod not found` was taken as already gone. Logged either way."""
        path = f"/pods/{check_pod_id(pod_id)}"
        resp = self._rest("DELETE", path, retry=True, gone=POD_NOT_FOUND)
        if resp is None:
            log.info("RunPod DELETE %s answered 404 %r: taken as already gone", path, POD_NOT_FOUND)
            return 404
        self._expect(resp, "DELETE", path, 204)
        log.info("RunPod DELETE %s answered %d", path, resp.status_code)
        return resp.status_code

    def cancel_queued_pod(self, queued_id: str) -> None:
        """DELETE /queued-pods/{id}: done on 204 (also for an entry already resolved), or
        when the endpoint answers 404 `queued pod not found` (the account no longer holds
        it). Anything else raises."""
        path = f"/queued-pods/{check_pod_id(queued_id)}"
        resp = self._rest("DELETE", path, retry=True, gone=QUEUED_POD_NOT_FOUND)
        if resp is not None:
            self._expect(resp, "DELETE", path, 204)

    def terminate_pod(self, pod_id: str) -> None:
        """Terminate via REST, falling back to GraphQL `podTerminate` when REST
        refuses the key (401/403, as it does for pod-scoped keys)."""
        self.terminate_pod_answer(pod_id)

    def terminate_pod_answer(self, pod_id: str) -> TerminateAnswer:
        """`terminate_pod`, returning what it got back (`TerminateAnswer`)."""
        try:
            status = self.delete_pod_status(pod_id)
        except RunpodApiError as e:
            if e.status is None or e.status not in (401, 403):
                raise
            log.info("REST delete of %s refused (%s); using GraphQL podTerminate", pod_id, e.status)
            self.graphql(TERMINATE_MUTATION, {"podId": check_pod_id(pod_id)})
            return TerminateAnswer(delete_status=e.status, graphql_fallback=True)
        return TerminateAnswer(delete_status=status, already_gone=status == 404)
