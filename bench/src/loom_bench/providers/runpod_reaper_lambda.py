"""Scheduled TTL reaper for Loom's RunPod pods and network volumes (AWS Lambda).

It speaks RunPod's REST API v2 (`https://api.runpod.io/v2`, docs/runpod-v2-migration-spec.md).
The RunPod account is shared with work that is not Loom's, so this reaper is stricter
than `bench reap` (`runpod_reaper`) and acts on a resource only when all of these hold:

- Pod: its name is exactly the runner's `{prefix}-{experiment[:8]}-{ttl_epoch}-{nonce}`
  (`RunpodProvider.pod_name`), its env has `LOOM_MANAGED=true`, its env `LOOM_TTL`, when
  present, equals the epoch in the name, and that TTL has passed. There is no fallback: no
  age rule, no `EXITED` or `ERROR` rule (both are reaped by their TTL; only `TERMINATED`
  is skipped). A Loom-looking pod without a readable TTL is kept and logged.
- Network volume: its name is exactly `{prefix}-vol-{experiment[:8]}-{ttl_epoch}-{nonce}`
  (`volume_name`), its TTL has passed, and no listed pod mounts it (the union of every
  pod's `mounts.network[]`, `mounts.global[]` and `mounts.external[]` `volumeId`). Loom
  creates no volumes today; any it creates later must be named by `volume_name` to be
  reaped. A volume DELETE answering 409 within 10 minutes of the volume's TTL is RunPod's
  "created less than five minutes ago" rule: kept and logged; later it is a failure.
- Serving pod (the second backstop behind the pod's own lease watchdog, phase1-m2-spec.md
  §6; only with `LOOM_RUNPOD_REAPER_SERVING=true` and `LOOM_RUNPOD_REAPER_LEASE_BUCKET`):
  its name is exactly `loom-serve-{model}-{created_epoch}-{nonce}`, its env has
  `LOOM_MANAGED=true` and `LOOM_ROLE=serving`, it is older than 2 hours (by its name's
  epoch and, when the listing has one, RunPod's `createdAt`; only a missing `createdAt`
  falls back to the name alone, and one that cannot be parsed keeps the pod), and its S3
  lease record `serving/leases/{pod_id}` is missing or was written (`written_at`, never
  `lease_until`) more than 2 hours ago. A record that cannot be parsed keeps the pod.
- Queued pod (`GET /v2/queued-pods`): status `QUEUED` and a bench TTL name or a serving
  name. Loom never queues, so such an entry is a surprise: it is cancelled
  (`DELETE /v2/queued-pods/{id}`; a dry run only logs it) and the run raises afterwards.

The TTL rules (pods and volumes) never match a `loom-serve-` name, whatever the prefix,
and the serving rule matches nothing but its own exact name.

Listings: pods with `includeClusterPods=true`, volumes and queued pods, each with
`limit=1000` and every page followed by its `nextCursor` (`paginate`, which fails closed on
any oddity, spec §5). Nothing is deleted or cancelled until all three listings (every
page), every lease record the serving rule needs, and the `max_per_run` breaker have
passed. When the pod listing took more than one page, no volume is deleted that run (a pod
deleted during the walk could hide a mount); pods and queued cancels still proceed.

It fails closed: when a listing fails or returns anything but the expected shape, or any
pod lacks a well-formed `mounts`, or a Loom-named pod is a cluster member (it cannot be
deleted through the pod endpoints), or a Loom-named resource lacks the fields the rules
need or has an unexpected id, or reading a lease record fails for any reason but a missing
key (a missing bucket included), or more than `max_per_run` resources qualify over all
rules, nothing is reaped and the run raises (visible as a Lambda error). After acting, a
delete or cancel that answered anything but 204 (other than the endpoint's own not-found
404: `pod not found`, `network volume not found`, `queued pod not found`) or any Loom-named
queued pod found makes the run raise. Pod env values are never logged.

Time budget: each call has 20 s (`RunpodRest(timeout_s=...)`) and nothing is retried (the
next run is the retry); the Lambda's own timeout is 120 s. A run that is too slow ends as a
Lambda timeout, which is an error: during the listings nothing has been deleted, during the
deletes the next run finishes the rest.

The key is a RunPod API key read from Secrets Manager on each run. This file imports only
the standard library (and boto3 in the handler, and for S3 only when the serving rule is
on) so Terraform can zip it alone; `check_rest_url` and `paginate` live here for that
reason.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

REST_URL = "https://api.runpod.io/v2"
REST_PATH = "/v2"
MANAGED_ENV = "LOOM_MANAGED"
TTL_ENV = "LOOM_TTL"
DEFAULT_PREFIX = "loom-bench"
DEFAULT_MAX_PER_RUN = 10
DEFAULT_TIMEOUT_S = 20.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
# Every list page asks for the most v2 allows; a walk stops past MAX_PAGES pages (§5).
LIST_LIMIT = 1000
MAX_PAGES = 50
_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# Pod, volume and queued-pod ids (spec D8): fits the live 14-character id, the spec's
# examples (`7h9k2m4n6p`, `pod_abc123`) and cuid-like queued ids; refuses anything that
# could change a URL path (`/`, `.`, `%`, `?`, `#`, whitespace, upper case).
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{5,63}\Z")
# The tail every Loom resource name ends with: `-{experiment[:8]}-{ttl_epoch}-{nonce}`.
_TAIL = r"-(?P<experiment>[A-Za-z0-9][A-Za-z0-9._-]{0,7})-(?P<ttl>\d{10})-(?P<nonce>[0-9a-f]{6})$"

# The 404 `detail` each endpoint gives for its own missing resource (live, spec D3). Only
# that text, on that endpoint, means "already gone"; any other 404 is a failure.
POD_NOT_FOUND = "pod not found"
VOLUME_NOT_FOUND = "network volume not found"
QUEUED_NOT_FOUND = "queued pod not found"
# A volume DELETE 409 is RunPod's "created less than five minutes ago" only this soon after
# the volume's TTL (a volume is created before its TTL); later it is a failure (D8).
VOLUME_CONFLICT_WINDOW = timedelta(minutes=10)
MOUNT_KEYS = frozenset({"persistent", "network", "global", "external"})
_VOLUME_MOUNT_KEYS = ("network", "global", "external")
QUEUED_STATUS = "QUEUED"

# The serving rule (phase1-m2-spec.md §6). `\Z`, not `$`: `$` also matches before a
# trailing newline.
ROLE_ENV = "LOOM_ROLE"
SERVING_PREFIX = "loom-serve-"
SERVING_NAME_RE = re.compile(r"^loom-serve-[a-z0-9.-]+-(?P<created>\d{10})-[0-9a-f]{6}\Z")
SERVING_MIN_AGE = timedelta(hours=2)
LEASE_STALE_AFTER = timedelta(hours=2)
LEASE_KEY = "serving/leases/{pod_id}"

# pod id -> the lease record's bytes, or None when there is no record. Raises on any other
# failure to read (which fails the run closed).
LeaseReader = Callable[[str], bytes | None]

log = logging.getLogger(__name__)

# (method, url, headers, timeout_s) -> (HTTP status, body)
Transport = Callable[[str, str, Mapping[str, str], float], tuple[int, bytes]]


class UnsafeToReap(RuntimeError):
    """The listings could not be trusted, so nothing was reaped."""


class ListingError(UnsafeToReap):
    """A paginated listing that cannot be trusted to be complete (spec §5)."""


class RunpodError(RuntimeError):
    """A failed RunPod call: `status` is the HTTP status (None without an answer),
    `detail` the problem+json `detail` when there is one. Never carries the key."""

    def __init__(self, message: str, *, status: int | None = None, detail: str | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


def check_rest_url(url: str) -> str:
    """`url` without one trailing `/`, if it is a RunPod REST v2 base URL; else ValueError.

    Refuses the dead `rest.runpod.io` host and any URL whose path is not `/v2` (spec D12),
    so a stale base URL fails before any request. Defined here (Terraform zips this file
    alone) and imported by `runpod_api`, so the bench client and the reapers share it.
    """
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    if (
        parts.scheme not in ("https", "http")
        or not host
        or host == "rest.runpod.io"
        or path != REST_PATH
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            f"not a RunPod REST v2 base URL: {url!r} (use {REST_URL}; rest.runpod.io and "
            "/v1 are gone)"
        )
    return url[:-1] if url.endswith("/") else url


def paginate(
    fetch: Callable[[str | None], Any],
    key: str,
    *,
    what: str,
    max_pages: int = MAX_PAGES,
) -> tuple[list[Mapping[str, Any]], int]:
    """Every item of a v2 list, in order, and the number of pages; or `ListingError`.

    `fetch(cursor)` performs one GET with the caller's fixed parameters, plus `cursor` when
    not None, and returns the parsed JSON or raises (propagated as is, never retried with a
    smaller `limit`: a 413 "response too large" fails the walk). Fails closed (spec §5) on:
    a page that is not an object; `key` missing or not a list; an item that is not an
    object with a string `id`; `pagination` missing or not an object; `hasNextPage` not a
    bool or `nextCursor` neither null nor a string (both required); a next page without a
    cursor; no next page but a cursor; a cursor already sent; an id seen before anywhere in
    the walk (also catches a server that ignored the cursor); more than `max_pages` pages.
    Messages name the page, never a cursor.
    """
    items: list[Mapping[str, Any]] = []
    ids: set[str] = set()
    sent: set[str] = set()
    cursor: str | None = None
    pages = 0
    while True:
        if pages >= max_pages:
            raise ListingError(f"{what}: more than {max_pages} pages")
        data = fetch(cursor)
        pages += 1
        where = f"{what} page {pages}"
        if not isinstance(data, Mapping):
            raise ListingError(f"{where}: not a JSON object")
        batch = data.get(key)
        if not isinstance(batch, list):
            raise ListingError(f"{where}: no {key!r} list")
        for i, element in enumerate(batch):
            if not isinstance(element, Mapping) or not isinstance(element.get("id"), str):
                raise ListingError(f"{where}: item {i} is not an object with a string id")
            if element["id"] in ids:
                raise ListingError(f"{where}: id {element['id']!r} was already listed")
            ids.add(element["id"])
        items.extend(batch)
        pagination = data.get("pagination")
        if not isinstance(pagination, Mapping):
            raise ListingError(f"{where}: no pagination object")
        if "hasNextPage" not in pagination or "nextCursor" not in pagination:
            raise ListingError(f"{where}: pagination lacks hasNextPage or nextCursor")
        more, next_cursor = pagination["hasNextPage"], pagination["nextCursor"]
        if not isinstance(more, bool):
            raise ListingError(f"{where}: hasNextPage is not a bool")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise ListingError(f"{where}: nextCursor is neither null nor a string")
        if not more:
            if next_cursor is not None:
                raise ListingError(f"{where}: no next page but a nextCursor")
            return items, pages
        if not next_cursor:
            raise ListingError(f"{where}: a next page but no nextCursor")
        if next_cursor in sent:
            raise ListingError(f"{where}: nextCursor repeats one already sent")
        sent.add(next_cursor)
        cursor = next_cursor


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the Authorization header elsewhere."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(
    method: str, url: str, headers: Mapping[str, str], timeout_s: float
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, headers=dict(headers))
    try:
        with _OPENER.open(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as e:
        return int(e.code), e.read(MAX_RESPONSE_BYTES)


def _problem_detail(body: bytes) -> str | None:
    """The `detail` of a problem+json body, or None."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if isinstance(parsed, Mapping) and isinstance(parsed.get("detail"), str):
        return str(parsed["detail"])
    return None


def _is_not_found(body: bytes, expected: str) -> bool:
    """A 404 body that is a JSON object with `status` 404 and exactly `expected` as its
    `detail` (case-insensitive, whole string): the endpoint's own "already gone"."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    if not isinstance(parsed, Mapping):
        return False
    status, detail = parsed.get("status"), parsed.get("detail")
    return (
        type(status) is int
        and status == 404
        and isinstance(detail, str)
        and detail.casefold() == expected.casefold()
    )


class RunpodRest:
    """The six REST calls the reaper makes: three listings, two deletes and a cancel.
    Not retried: the next run retries. Redirects are never followed."""

    def __init__(
        self,
        api_key: str,
        *,
        rest_url: str = REST_URL,
        transport: Transport = urllib_transport,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        if not api_key:
            raise ValueError("empty RunPod API key")
        self.rest_url = check_rest_url(rest_url)
        self._key = api_key
        self._transport = transport
        self._timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"RunpodRest(rest_url={self.rest_url!r})"

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        ok: int = 200,
        gone: str | None = None,
        label: str | None = None,
    ) -> tuple[bool, Any]:
        """(already gone, parsed JSON or None). `path` is relative to the base and never
        ends in `/`; `params` go into the query string, which never appears in an error
        (`label` names the call instead, e.g. "GET /pods page 2"). Any status but `ok`
        raises, except a 404 whose body is the endpoint's own not-found text `gone`."""
        label = label or f"{method} {path}"
        url = self.rest_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Accept": "application/json",
            "User-Agent": "loom-runpod-reaper",
        }
        try:
            status, body = self._transport(method, url, headers, self._timeout_s)
        except Exception as e:
            text = self._redact(repr(e)).replace(url, self.rest_url + path)
            raise RunpodError(f"{label}: {text}") from None
        if status == 404 and gone is not None and _is_not_found(body, gone):
            return True, None
        if status != ok:
            detail = _problem_detail(body)
            shown = self._redact(body[:300].decode("utf-8", "replace"))
            raise RunpodError(
                f"{label} failed ({status}): {shown}",
                status=status,
                detail=self._redact(detail) if detail is not None else None,
            )
        if ok == 204:
            return False, None
        try:
            return False, json.loads(body)
        except ValueError:
            raise RunpodError(f"{label}: response is not JSON", status=status) from None

    def _redact(self, text: str) -> str:
        return text.replace(self._key, "***")

    def _list(
        self, path: str, key: str, params: Mapping[str, str]
    ) -> tuple[list[Mapping[str, Any]], int]:
        pages = 0

        def fetch(cursor: str | None) -> Any:
            nonlocal pages
            pages += 1
            query = dict(params) if cursor is None else {**params, "cursor": cursor}
            return self._call("GET", path, params=query, label=f"GET {path} page {pages}")[1]

        return paginate(fetch, key, what=f"GET {path}")

    def list_pods(self) -> tuple[list[Mapping[str, Any]], int]:
        """Every pod, cluster members included (they may mount a Loom volume)."""
        return self._list("/pods", "pods", {"includeClusterPods": "true", "limit": str(LIST_LIMIT)})

    def list_network_volumes(self) -> tuple[list[Mapping[str, Any]], int]:
        return self._list("/network-volumes", "networkVolumes", {"limit": str(LIST_LIMIT)})

    def list_queued_pods(self) -> tuple[list[Mapping[str, Any]], int]:
        return self._list("/queued-pods", "queuedPods", {"limit": str(LIST_LIMIT)})

    def delete_pod(self, pod_id: str) -> bool:
        """True when the pod was already gone (404 `pod not found`)."""
        path = f"/pods/{_checked_id(pod_id)}"
        return self._call("DELETE", path, ok=204, gone=POD_NOT_FOUND)[0]

    def delete_network_volume(self, volume_id: str) -> bool:
        """True when the volume was already gone (404 `network volume not found`)."""
        path = f"/network-volumes/{_checked_id(volume_id)}"
        return self._call("DELETE", path, ok=204, gone=VOLUME_NOT_FOUND)[0]

    def cancel_queued_pod(self, queued_id: str) -> bool:
        """True when the entry was already gone (404 `queued pod not found`); a cancel of
        an entry that already resolved answers 204."""
        path = f"/queued-pods/{_checked_id(queued_id)}"
        return self._call("DELETE", path, ok=204, gone=QUEUED_NOT_FOUND)[0]


def _checked_id(value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(f"not a RunPod id: {value!r}")
    return value


def _check_prefix(prefix: str) -> str:
    if not _PREFIX_RE.match(prefix):
        raise ValueError(f"unsafe name prefix {prefix!r}")
    return prefix


def pod_name_re(prefix: str) -> re.Pattern[str]:
    return re.compile("^" + re.escape(_check_prefix(prefix)) + _TAIL)


def volume_name_re(prefix: str) -> re.Pattern[str]:
    return re.compile("^" + re.escape(_check_prefix(prefix)) + "-vol" + _TAIL)


def volume_name(prefix: str, experiment: str, ttl_at: datetime, nonce: str) -> str:
    """The name a Loom network volume must carry for this reaper to delete it."""
    name = f"{prefix}-vol-{experiment[:8]}-{int(ttl_at.timestamp())}-{nonce}"
    if not volume_name_re(prefix).match(name):
        raise ValueError(f"not a valid Loom volume name: {name!r}")
    return name


@dataclass(frozen=True)
class Target:
    kind: str  # "pod", "volume" or "queued"
    id: str
    name: str
    ttl: datetime

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "id": self.id, "name": self.name, "ttl": self.ttl.isoformat()}


def _records(listing: Any, what: str) -> list[Mapping[str, Any]]:
    """Every element a dict with a string `id` and `name`, or UnsafeToReap."""
    if not isinstance(listing, list):
        raise UnsafeToReap(f"{what} listing is {type(listing).__name__}, not a list")
    for i, element in enumerate(listing):
        if not isinstance(element, Mapping):
            raise UnsafeToReap(f"{what}[{i}] is {type(element).__name__}, not an object")
        if not isinstance(element.get("id"), str) or not isinstance(element.get("name"), str):
            raise UnsafeToReap(f"{what}[{i}] has no string id and name")
    return listing


def _ttl(match: re.Match[str]) -> datetime:
    return datetime.fromtimestamp(int(match.group("ttl")), UTC)


def _is_loom_name(name: str, bench_re: re.Pattern[str]) -> bool:
    return bool(bench_re.match(name) or SERVING_NAME_RE.match(name))


def _mounted_volume_ids(pod: Mapping[str, Any]) -> set[str]:
    """The volume ids `pod` mounts, or UnsafeToReap when its `mounts` is not exactly what
    v2 defines: an object with keys among persistent/network/global/external, the last
    three lists of objects with a string `volumeId`, `persistent` an object."""
    mounts = pod.get("mounts")
    where = f"pod {pod['id']} ({pod['name']})"
    if not isinstance(mounts, Mapping):
        raise UnsafeToReap(f"{where} has no mounts object")
    unknown = set(mounts) - MOUNT_KEYS
    if unknown:
        raise UnsafeToReap(f"{where} has unknown mounts keys {sorted(unknown)}")
    if "persistent" in mounts and not isinstance(mounts["persistent"], Mapping):
        raise UnsafeToReap(f"{where} has a mounts.persistent that is not an object")
    ids: set[str] = set()
    for key in _VOLUME_MOUNT_KEYS:
        if key not in mounts:
            continue
        entries = mounts[key]
        if not isinstance(entries, list):
            raise UnsafeToReap(f"{where} has a mounts.{key} that is not a list")
        for entry in entries:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("volumeId"), str):
                raise UnsafeToReap(f"{where} has a mounts.{key} entry without a volumeId")
            ids.add(entry["volumeId"])
    return ids


def _check_pods(pods: list[Mapping[str, Any]], prefix: str) -> set[str]:
    """The ids of every volume any listed pod mounts. Raises UnsafeToReap on a pod whose
    `mounts` is malformed, and on a Loom-named pod that is a cluster member: Loom creates
    no clusters, and a member cannot be deleted through the pod endpoints (409)."""
    bench_re = pod_name_re(prefix)
    attached: set[str] = set()
    for pod in pods:
        attached |= _mounted_volume_ids(pod)
        if pod.get("cluster") is not None and _is_loom_name(pod["name"], bench_re):
            raise UnsafeToReap(f"Loom-named pod {pod['name']} is a cluster member")
    return attached


def _expired_pods(
    pods: list[Mapping[str, Any]], now: datetime, prefix: str
) -> tuple[list[Target], int]:
    name_re = pod_name_re(prefix)
    targets: list[Target] = []
    kept = 0
    for pod in pods:
        if pod["name"].startswith(SERVING_PREFIX):
            continue  # serving pods carry no TTL; only the serving rule may reap them
        m = name_re.match(pod["name"])
        if m is None or pod.get("status") == "TERMINATED":
            continue
        env = pod.get("env")
        if not isinstance(env, Mapping):
            raise UnsafeToReap(f"pod {pod['name']} has no env object")
        if not _ID_RE.match(pod["id"]):
            raise UnsafeToReap(f"pod {pod['name']} has an unexpected id")
        if env.get(MANAGED_ENV) != "true":
            log.warning(
                "kept %s (%s): Loom-style name without %s=true", pod["id"], pod["name"], MANAGED_ENV
            )
            kept += 1
            continue
        ttl = _ttl(m)
        env_ttl = env.get(TTL_ENV)
        if env_ttl is not None and env_ttl != m.group("ttl"):
            log.warning("kept %s (%s): %s disagrees with the name", pod["id"], pod["name"], TTL_ENV)
            kept += 1
            continue
        if ttl >= now:
            kept += 1
            continue
        targets.append(Target("pod", pod["id"], pod["name"], ttl))
    return targets, kept


def _created_at(pod: Mapping[str, Any]) -> datetime | None:
    """`createdAt` as v2 writes it (RFC 3339, `2026-06-01T12:00:00Z`, optional fraction);
    v1's `2026-10-06 07:03:35.426 +0000 UTC` is still read. None when it cannot be placed
    in time (unparseable, or without an offset)."""
    raw = str(pod.get("createdAt") or "").removesuffix(" UTC").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f %z", "%Y-%m-%d %H:%M:%S %z"):
        try:
            return datetime.strptime(raw, fmt).astimezone(UTC)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _lease_written_at(raw: bytes, pod_id: str) -> datetime | None:
    """The record's `written_at`, or None when the record cannot be trusted."""
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, Mapping):
        return None
    if record.get("pod_id", pod_id) != pod_id:
        return None
    written = record.get("written_at")
    if not isinstance(written, str):
        return None
    try:
        at = datetime.fromisoformat(written)
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo else None


def _stale_serving_pods(
    pods: list[Mapping[str, Any]], now: datetime, read_lease: LeaseReader
) -> tuple[list[Target], int]:
    """Serving pods past 2 hours with a missing or stale lease record (§6)."""
    targets: list[Target] = []
    kept = 0
    for pod in pods:
        m = SERVING_NAME_RE.match(pod["name"])
        if m is None or pod.get("status") == "TERMINATED":
            continue
        env = pod.get("env")
        if not isinstance(env, Mapping):
            raise UnsafeToReap(f"pod {pod['name']} has no env object")
        if not _ID_RE.match(pod["id"]):
            raise UnsafeToReap(f"pod {pod['name']} has an unexpected id")
        if env.get(MANAGED_ENV) != "true" or env.get(ROLE_ENV) != "serving":
            log.warning(
                "kept %s (%s): serving name without %s=true and %s=serving",
                pod["id"],
                pod["name"],
                MANAGED_ENV,
                ROLE_ENV,
            )
            kept += 1
            continue
        # The younger of the two ages: the name's epoch and RunPod's own createdAt. Only a
        # missing createdAt falls back to the name; one that cannot be parsed keeps the pod.
        created = datetime.fromtimestamp(int(m.group("created")), UTC)
        if pod.get("createdAt") is not None:
            listed = _created_at(pod)
            if listed is None:
                log.warning("kept %s (%s): createdAt cannot be parsed", pod["id"], pod["name"])
                kept += 1
                continue
            created = max(created, listed)
        if now - created <= SERVING_MIN_AGE:
            kept += 1
            continue
        raw = read_lease(pod["id"])
        if raw is not None:
            written = _lease_written_at(raw, pod["id"])
            if written is None:
                log.warning("kept %s (%s): lease record cannot be parsed", pod["id"], pod["name"])
                kept += 1
                continue
            if now - written <= LEASE_STALE_AFTER:
                kept += 1
                continue
        why = "no lease record" if raw is None else "stale lease record"
        log.info("serving pod %s (%s) qualifies: %s", pod["id"], pod["name"], why)
        targets.append(Target("pod", pod["id"], pod["name"], created + SERVING_MIN_AGE))
    return targets, kept


def _expired_volumes(
    volumes: list[Mapping[str, Any]],
    attached: set[str],
    now: datetime,
    prefix: str,
) -> tuple[list[Target], int]:
    name_re = volume_name_re(prefix)
    targets: list[Target] = []
    kept = 0
    for vol in volumes:
        if vol["name"].startswith(SERVING_PREFIX):
            continue  # whatever the prefix: the TTL rule never matches a serving name
        m = name_re.match(vol["name"])
        if m is None:
            continue
        if not _ID_RE.match(vol["id"]):
            raise UnsafeToReap(f"volume {vol['name']} has an unexpected id")
        ttl = _ttl(m)
        if ttl >= now:
            kept += 1
            continue
        if vol["id"] in attached:
            log.warning("kept volume %s (%s): attached to a pod", vol["id"], vol["name"])
            kept += 1
            continue
        targets.append(Target("volume", vol["id"], vol["name"], ttl))
    return targets, kept


def _queued_targets(queued: list[Mapping[str, Any]], prefix: str) -> list[Target]:
    """Loom-named entries still waiting (`QUEUED`). Loom never queues, so each is a
    surprise to cancel whatever its TTL; other statuses are records only (a `DEPLOYED`
    entry's pod is in the pod listing under the same name)."""
    bench_re = pod_name_re(prefix)
    targets: list[Target] = []
    for entry in queued:
        if entry.get("status") != QUEUED_STATUS:
            continue
        bench = bench_re.match(entry["name"])
        serving = SERVING_NAME_RE.match(entry["name"])
        if bench is not None:
            when = _ttl(bench)
        elif serving is not None:
            when = datetime.fromtimestamp(int(serving.group("created")), UTC)
        else:
            continue
        if not _ID_RE.match(entry["id"]):
            raise UnsafeToReap(f"queued pod {entry['name']} has an unexpected id")
        log.warning(
            "Loom-named queued pod %s (%s): Loom never queues; cancelling it",
            entry["id"],
            entry["name"],
        )
        targets.append(Target("queued", entry["id"], entry["name"], when))
    return targets


def select(
    pods_listing: Any,
    volumes_listing: Any,
    now: datetime,
    *,
    prefix: str,
    queued_listing: Any = None,
    max_per_run: int = DEFAULT_MAX_PER_RUN,
    read_lease: LeaseReader | None = None,
    delete_volumes: bool = True,
) -> tuple[list[Target], int]:
    """(resources to reap or cancel, Loom resources kept). Raises UnsafeToReap on any
    surprise, and whatever `read_lease` raises. The serving rule runs only with a
    `read_lease`. With `delete_volumes` False, expired volumes are still checked but kept
    (logged) and do not count toward `max_per_run`."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    pods = _records(pods_listing, "pods")
    volumes = _records(volumes_listing, "network volumes")
    queued = _records([] if queued_listing is None else queued_listing, "queued pods")
    attached = _check_pods(pods, prefix)
    pod_targets, pods_kept = _expired_pods(pods, now, prefix)
    vol_targets, vols_kept = _expired_volumes(volumes, attached, now, prefix)
    queued_targets = _queued_targets(queued, prefix)
    if not delete_volumes and vol_targets:
        log.warning("kept %d expired volumes: no volume deletes this run", len(vol_targets))
        vols_kept += len(vol_targets)
        vol_targets = []
    serving_targets: list[Target] = []
    serving_kept = 0
    if read_lease is not None:
        serving_targets, serving_kept = _stale_serving_pods(pods, now, read_lease)
    targets = pod_targets + serving_targets + queued_targets + vol_targets
    if len(targets) > max_per_run:
        raise UnsafeToReap(f"{len(targets)} resources qualify, above max_per_run={max_per_run}")
    return targets, pods_kept + serving_kept + vols_kept


def _act(api: RunpodRest, target: Target) -> bool:
    """Delete or cancel `target`; True when it was already gone."""
    if target.kind == "pod":
        return api.delete_pod(target.id)
    if target.kind == "volume":
        return api.delete_network_volume(target.id)
    if target.kind == "queued":
        return api.cancel_queued_pod(target.id)
    raise ValueError(f"unknown target kind {target.kind!r}")


def sweep(
    api: RunpodRest,
    now: datetime,
    *,
    prefix: str = DEFAULT_PREFIX,
    dry_run: bool = False,
    max_per_run: int = DEFAULT_MAX_PER_RUN,
    read_lease: LeaseReader | None = None,
) -> dict[str, Any]:
    """List, decide, then act on one resource per call so one failure cannot block the
    rest. All three listings (every page), and every lease record the serving rule needs,
    are read and checked before anything is deleted or cancelled. `queued` in the result
    lists the Loom-named queued pods found (acted on or not); the handler raises on them."""
    pods, pod_pages = api.list_pods()
    volumes, volume_pages = api.list_network_volumes()
    queued, queued_pages = api.list_queued_pods()
    delete_volumes = pod_pages <= 1
    if not delete_volumes:
        log.warning("pod listing took %d pages: no volume deletes this run", pod_pages)
    targets, kept = select(
        pods,
        volumes,
        now,
        prefix=prefix,
        queued_listing=queued,
        max_per_run=max_per_run,
        read_lease=read_lease,
        delete_volumes=delete_volumes,
    )
    reaped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    for t in targets:
        if not dry_run:
            try:
                gone = _act(api, t)
            except RunpodError as e:
                if t.kind == "volume" and e.status == 409 and now - t.ttl < VOLUME_CONFLICT_WINDOW:
                    log.warning(
                        "kept volume %s (%s): delete answered 409 within %s of its TTL: %s",
                        t.id,
                        t.name,
                        VOLUME_CONFLICT_WINDOW,
                        e.detail,
                    )
                    kept += 1
                    continue
                log.error("reaping %s %s (%s) failed: %s", t.kind, t.id, t.name, e)
                failed.append(t.as_dict())
                continue
            except Exception as e:
                log.error("reaping %s %s (%s) failed: %s", t.kind, t.id, t.name, e)
                failed.append(t.as_dict())
                continue
            if gone:
                log.info("%s %s (%s) was already gone", t.kind, t.id, t.name)
        log.info("reaped %s %s (%s, ttl %s) dry_run=%s", t.kind, t.id, t.name, t.ttl, dry_run)
        reaped.append(t.as_dict())
    found = [t.as_dict() for t in targets if t.kind == "queued"]
    log.info(
        "%d pods (%d pages), %d volumes (%d pages) and %d queued pods (%d pages) listed; "
        "%d Loom-named queued pods; %d Loom-named resources kept",
        len(pods),
        pod_pages,
        len(volumes),
        volume_pages,
        len(queued),
        queued_pages,
        len(found),
        kept,
    )
    return {
        "dry_run": dry_run,
        "reaped": reaped,
        "failed": failed,
        "kept": kept,
        "queued": found,
        "pages": {"pods": pod_pages, "volumes": volume_pages, "queued": queued_pages},
    }


def _read_key(secret_id: str) -> str:
    import boto3  # type: ignore[import-untyped]

    value = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)
    key = str(value.get("SecretString") or "").strip()
    if not key:
        raise RuntimeError(f"secret {secret_id} holds no RunPod API key")
    return key


def s3_lease_reader(bucket: str) -> LeaseReader:
    """Reads `serving/leases/{pod_id}` from `bucket`. Only a missing key means "no record";
    every other error (a missing bucket, access denied, throttling) propagates. The role
    needs `s3:ListBucket`, or S3 answers 403 for a missing key and every run fails closed."""
    import boto3  # type: ignore[import-untyped]

    client = boto3.client("s3")
    no_such_key = client.exceptions.NoSuchKey

    def read(pod_id: str) -> bytes | None:
        try:
            response = client.get_object(Bucket=bucket, Key=LEASE_KEY.format(pod_id=pod_id))
        except no_such_key:
            return None
        body: bytes = response["Body"].read(MAX_RESPONSE_BYTES)
        return body

    return read


def _serving_rule_on() -> bool:
    value = os.environ.get("LOOM_RUNPOD_REAPER_SERVING", "")
    if value not in ("", "true", "false"):
        raise ValueError(f"LOOM_RUNPOD_REAPER_SERVING must be true or false, not {value!r}")
    return value == "true"


def _run_problems(result: Mapping[str, Any]) -> Iterable[str]:
    if result["failed"]:
        yield f"failed to reap {len(result['failed'])}: {result['failed']}"
    if result["queued"]:
        acted = "only logged (dry run)" if result["dry_run"] else "cancelled"
        yield (
            f"found {len(result['queued'])} Loom-named queued pods, {acted}; Loom never "
            f"queues: {result['queued']}"
        )


def lambda_handler(
    event: dict[str, Any] | None,
    context: Any,
    *,
    transport: Transport = urllib_transport,
    read_key: Callable[[str], str] = _read_key,
) -> dict[str, Any]:
    """An invoke can ask for a dry run (`{"dry_run": true}`), never force a live one.
    Raises after acting when a delete or cancel failed or a Loom-named queued pod was found."""
    logging.getLogger().setLevel(logging.INFO)
    event = event or {}
    dry_run = os.environ.get("LOOM_RUNPOD_REAPER_DRY_RUN", "true") != "false" or event.get(
        "dry_run"
    ) in (True, "true")
    prefix = _check_prefix(os.environ.get("LOOM_RUNPOD_REAPER_PREFIX", DEFAULT_PREFIX))
    max_per_run = int(os.environ.get("LOOM_RUNPOD_REAPER_MAX_PER_RUN", DEFAULT_MAX_PER_RUN))
    read_lease: LeaseReader | None = None
    if _serving_rule_on():
        bucket = os.environ.get("LOOM_RUNPOD_REAPER_LEASE_BUCKET", "").strip()
        if not bucket:
            raise RuntimeError(
                "LOOM_RUNPOD_REAPER_SERVING=true needs LOOM_RUNPOD_REAPER_LEASE_BUCKET; "
                "nothing was reaped"
            )
        read_lease = s3_lease_reader(bucket)
    api = RunpodRest(read_key(os.environ["LOOM_RUNPOD_KEY_SECRET_ID"]), transport=transport)
    result = sweep(
        api,
        datetime.now(UTC),
        prefix=prefix,
        dry_run=dry_run,
        max_per_run=max_per_run,
        read_lease=read_lease,
    )
    problems = list(_run_problems(result))
    if problems:
        raise RuntimeError("; ".join(problems))
    return result
