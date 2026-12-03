"""The reaper Lambda's REST v2 rules (docs/runpod-v2-migration-spec.md D3, D7, D8, D12, §5).

- Pagination (§5, rules 1-11) through `paginate` itself and through each of the three
  listings: nothing is deleted or cancelled until every page of every listing is read and
  valid; a listing that took more than one page of pods deletes no volumes that run.
- `includeClusterPods=true`; a Loom-named cluster pod stops the whole run; attached
  volumes come from `mounts.{network,global,external}[].volumeId`, and malformed mounts on
  any pod stop the run.
- Loom-named queued pods are cancelled (dry run: only logged) and the handler raises.
- The per-endpoint 404 rule: only the endpoint's own not-found text means "already gone";
  deletes and cancels succeed only on 204; a volume 409 is kept only within 10 minutes of
  its TTL.
- `check_rest_url` and the id regex.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import httpx
import pytest

from loom_bench.providers import runpod_reaper_lambda as rl
from loom_bench.providers.runpod_reaper_lambda import (
    ListingError,
    RunpodError,
    RunpodRest,
    UnsafeToReap,
    check_rest_url,
    lambda_handler,
    paginate,
    select,
    sweep,
    volume_name,
)

from .conftest import REGION
from .fakes import FAKE_KEY, REST, FakeRunpod, Problem, rest_path
from .test_runpod_reaper_lambda import (
    FUTURE,
    NOW,
    PAST,
    PREFIX,
    api,
    deletes,
    loom_env,
    loom_pod,
    name,
    network_mounts,
    page,
    raw_json,
    reaped_ids,
)

TTL_PAST = datetime.fromtimestamp(PAST, UTC)
CLUSTER = {"id": "cluster_abc123", "rank": 0}

# (request) -> a raw (status, body) answer, or None to let the fake answer.
RequestOverride = Callable[[httpx.Request], tuple[int, bytes] | None]


def full_transport(rp: FakeRunpod, override: RequestOverride) -> rl.Transport:
    """Like test_runpod_reaper_lambda.transport, but `override` sees the whole request
    (query string included), so a test can answer one page of a walk."""

    def send(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        request = httpx.Request(method, url, headers=dict(headers))
        raw = override(request)
        if raw is not None:
            rp.requests.append(request)
            return raw
        resp = rp.handle(request)
        return resp.status_code, resp.content

    return send


def api_with(rp: FakeRunpod, override: RequestOverride) -> RunpodRest:
    return RunpodRest(FAKE_KEY, rest_url=REST, transport=full_transport(rp, override))


def loom_volume(rp: FakeRunpod, ttl: datetime, nonce: str) -> dict[str, Any]:
    return rp.add_volume(name=volume_name(PREFIX, "0123abcd", ttl, nonce))


def gets(rp: FakeRunpod, route: str) -> list[httpx.Request]:
    return [r for r in rp.requests if r.method == "GET" and r.url.path == rest_path(route)]


# --- paginate: the rules of §5 ---------------------------------------------------------------


def pager(*pages: Any) -> tuple[Callable[[str | None], Any], list[str | None]]:
    """A `fetch` that answers `pages` in order (an Exception is raised), and the cursors
    it was given."""
    seen: list[str | None] = []
    queue = list(pages)

    def fetch(cursor: str | None) -> Any:
        seen.append(cursor)
        if not queue:
            raise AssertionError("fetched past the last page")
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch, seen


def item(i: int) -> dict[str, Any]:
    return {"id": f"fakepod{i:06d}", "name": f"pod-{i}"}


GOOD_WALKS: dict[str, tuple[list[Any], int, list[str | None]]] = {
    "empty": ([page("pods", [])], 0, [None]),
    "one page": ([page("pods", [item(1), item(2)])], 2, [None]),
    "three pages": (
        [
            page("pods", [item(1)], more=True, cursor="c1"),
            page("pods", [item(2)], more=True, cursor="c2/+=?&"),
            page("pods", [item(3)]),
        ],
        3,
        [None, "c1", "c2/+=?&"],
    ),
    # No empty trailing page on an exact multiple of the limit (live, §2.2).
    "exact multiple": (
        [page("pods", [item(1), item(2)], more=True, cursor="c1"), page("pods", [item(3)])],
        3,
        [None, "c1"],
    ),
}


@pytest.mark.parametrize("case", GOOD_WALKS)
def test_paginate_walks_every_page_in_order(case: str) -> None:
    pages, count, cursors = GOOD_WALKS[case]
    fetch, seen = pager(*pages)
    items, n = paginate(fetch, "pods", what="pods")
    assert [i["id"] for i in items] == [f"fakepod{k:06d}" for k in range(1, count + 1)]
    assert n == len(pages) and seen == cursors


def _pg(**pagination: Any) -> dict[str, Any]:
    return {"pods": [item(1)], "pagination": pagination}


BAD_WALKS: dict[str, list[Any]] = {
    "1 page not an object (v1 bare list)": [[item(1)]],
    "1 page null": [None],
    "2 no key": [{"items": [item(1)], "pagination": {"hasNextPage": False, "nextCursor": None}}],
    "2 wrong key": [page("networkVolumes", [item(1)])],
    "2 key not a list": [{"pods": {"a": item(1)}, "pagination": {"hasNextPage": False}}],
    "3 item not an object": [page("pods", ["fakepod000001"])],
    "3 item without id": [page("pods", [{"name": "x"}])],
    "3 item with numeric id": [page("pods", [{"id": 7, "name": "x"}])],
    "4 no pagination": [{"pods": [item(1)]}],
    "4 pagination null": [{"pods": [item(1)], "pagination": None}],
    "4 pagination a list": [{"pods": [item(1)], "pagination": [False, None]}],
    "5 hasNextPage missing": [_pg(nextCursor=None)],
    "5 nextCursor missing": [_pg(hasNextPage=False)],
    "5 hasNextPage a string": [_pg(hasNextPage="false", nextCursor=None)],
    "5 hasNextPage an int": [_pg(hasNextPage=0, nextCursor=None)],
    "5 nextCursor an int": [_pg(hasNextPage=True, nextCursor=2)],
    "6 more with null cursor": [_pg(hasNextPage=True, nextCursor=None)],
    "6 more with empty cursor": [_pg(hasNextPage=True, nextCursor="")],
    "7 no more with a cursor": [_pg(hasNextPage=False, nextCursor="c1")],
    "8 cursor repeats": [
        page("pods", [item(1)], more=True, cursor="c1"),
        page("pods", [item(2)], more=True, cursor="c1"),
    ],
    "9 id repeats within a page": [page("pods", [item(1), item(1)])],
    "9 id repeats across pages (cursor ignored)": [
        page("pods", [item(1)], more=True, cursor="c1"),
        page("pods", [item(1)], more=True, cursor="c2"),
    ],
}


@pytest.mark.parametrize("case", BAD_WALKS)
def test_paginate_fails_closed(case: str) -> None:
    fetch, _ = pager(*BAD_WALKS[case])
    with pytest.raises(ListingError):
        paginate(fetch, "pods", what="pods")


def test_paginate_stops_past_max_pages() -> None:
    """Rule 10: a walk that would need more than `max_pages` pages fails, and the next
    page is never fetched."""
    endless = [page("pods", [item(i)], more=True, cursor=f"c{i}") for i in range(1, 4)]
    fetch, seen = pager(*endless)
    with pytest.raises(ListingError, match="3 pages"):
        paginate(fetch, "pods", what="pods", max_pages=3)
    assert seen == [None, "c1", "c2"]
    assert rl.MAX_PAGES == 50


def test_paginate_propagates_a_fetch_error_as_is() -> None:
    """Rule 11: a failed page (a 413, a 500, a transport error) is not retried."""
    boom = RunpodError("GET /pods page 2 failed (413)")
    fetch, seen = pager(page("pods", [item(1)], more=True, cursor="c1"), boom)
    with pytest.raises(RunpodError) as e:
        paginate(fetch, "pods", what="pods")
    assert e.value is boom and seen == [None, "c1"]


def test_listing_error_is_an_unsafe_to_reap() -> None:
    assert issubclass(ListingError, UnsafeToReap) and issubclass(ListingError, RuntimeError)


# --- the three listings through the client -----------------------------------------------------


def test_each_listing_sends_the_same_parameters_on_every_page() -> None:
    rp = FakeRunpod(page_size=1)
    for nonce in ("aaaaaa", "bbbbbb", "cccccc"):
        rp.add_pod(name=f"other-{nonce}")
    rp.add_pod(name="cluster-member", cluster=dict(CLUSTER))
    for i in range(3):
        rp.add_volume(name=f"vol-{i}")
        rp.add_queued_pod(name=f"queued-{i}")
    client = api(rp)

    pods, pod_pages = client.list_pods()
    volumes, vol_pages = client.list_network_volumes()
    queued, queued_pages = client.list_queued_pods()

    assert (len(pods), pod_pages) == (4, 4)  # the cluster member is listed
    assert (len(volumes), vol_pages) == (3, 3)
    assert (len(queued), queued_pages) == (3, 3)
    for route, fixed in (
        ("/pods", {"includeClusterPods": "true", "limit": "1000"}),
        ("/network-volumes", {"limit": "1000"}),
        ("/queued-pods", {"limit": "1000"}),
    ):
        requests = gets(rp, route)
        assert requests and "cursor" not in requests[0].url.params
        for r in requests:
            params = dict(r.url.params)
            params.pop("cursor", None)
            assert params == fixed, route
        assert all("cursor" in r.url.params for r in requests[1:])


@pytest.mark.parametrize("route", ["/pods", "/network-volumes", "/queued-pods"])
@pytest.mark.parametrize(
    "bad_page",
    [
        pytest.param(lambda key: (500, b'{"title":"x","status":500,"detail":"down"}'), id="500"),
        pytest.param(lambda key: (413, b'{"title":"x","status":413,"detail":"big"}'), id="413"),
        pytest.param(lambda key: (301, b""), id="301"),
        pytest.param(lambda key: raw_json([item(9)]), id="v1-bare-list"),
        pytest.param(lambda key: raw_json({key: [item(9)]}), id="no-pagination"),
        pytest.param(
            lambda key: raw_json(page(key, [{"id": "x", "name": 1}], more=False)), id="bad-item"
        ),
        pytest.param(lambda key: raw_json(page(key, [], more=True, cursor=None)), id="no-cursor"),
    ],
)
def test_a_bad_second_page_of_any_listing_deletes_and_cancels_nothing(
    route: str, bad_page: Callable[[str], tuple[int, bytes]]
) -> None:
    """Every page of every listing is read and checked before any action: a reapable pod
    and a Loom queued pod sit on page 1 of their listings, and page 2 of `route` is bad."""
    rp, expected = _two_page_fleet()
    key = {"/pods": "pods", "/network-volumes": "networkVolumes", "/queued-pods": "queuedPods"}

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        if request.url.path == rest_path(route) and "cursor" in request.url.params:
            return bad_page(key[route])
        return None

    with pytest.raises((UnsafeToReap, RunpodError)):
        sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert deletes(rp) == []
    assert expected <= set(rp.pods) | set(rp.queued)


def test_the_two_page_fleet_is_reaped_when_every_page_is_good() -> None:
    """Control for the test above: the same fleet with good second pages."""
    rp, expected = _two_page_fleet()
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == expected
    assert len(deletes(rp)) == len(expected)


def _two_page_fleet() -> tuple[FakeRunpod, set[str]]:
    """Two pages in each listing (page_size 1): two reapable pods, two foreign volumes,
    a Loom queued pod and a foreign one."""
    rp = FakeRunpod(page_size=1)
    pods = [loom_pod(rp, PAST, "aaaaaa"), loom_pod(rp, PAST, "bbbbbb")]
    rp.add_volume(name="other-1")
    rp.add_volume(name="other-2")
    rp.add_queued_pod(name="other-queued")
    queued = rp.add_queued_pod(name=name(FUTURE, "cccccc"))
    return rp, {pods[0]["id"], pods[1]["id"], queued["id"]}


def test_a_cursor_the_server_ignores_is_caught() -> None:
    """Rule 9: a server that drops the cursor serves page 1 again; nothing is deleted."""
    rp = FakeRunpod(page_size=1)
    loom_pod(rp, PAST, "aaaaaa")
    loom_pod(rp, PAST, "bbbbbb")

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        if request.url.path == rest_path("/pods") and "cursor" in request.url.params:
            params = {k: v for k, v in request.url.params.items() if k != "cursor"}
            again = httpx.Request("GET", request.url.copy_with(params=params))
            first = json.loads(rp.handle(again).content)
            first["pagination"] = {"hasNextPage": False, "nextCursor": None}
            return raw_json(first)
        return None

    with pytest.raises(ListingError, match="already listed"):
        sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert deletes(rp) == []


def test_a_cursor_is_sent_verbatim_and_never_shown_in_errors() -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    cursor = "c/+= &?#x"

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        if request.url.path != rest_path("/pods"):
            return None
        if "cursor" not in request.url.params:
            listed = json.loads(rp.handle(request).content)
            listed["pagination"] = {"hasNextPage": True, "nextCursor": cursor}
            return raw_json(listed)
        assert request.url.params["cursor"] == cursor
        return 500, b'{"title":"x","status":500,"detail":"down"}'

    with pytest.raises(RunpodError) as e:
        sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert cursor not in str(e.value) and "cursor" not in str(e.value)
    assert "page 2" in str(e.value)
    assert deletes(rp) == []


def test_a_wrong_key_fails_the_first_page_with_the_documented_text() -> None:
    """D12: the reaper labels each list call with its page, and docs/aws-setup.md and
    docs/runbook-runpod.md quote the text a wrong key gives."""
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        if request.url.path == rest_path("/pods"):
            return 401, b'{"detail":"unauthorized"}'
        return None

    with pytest.raises(RunpodError) as e:
        sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert str(e.value).startswith("GET /pods page 1 failed (401)")
    assert deletes(rp) == []


# --- multi-page pod listings delete no volumes (D8)---------------------------------------


def test_a_multi_page_pod_listing_deletes_no_volumes_but_reaps_pods(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rp = FakeRunpod(page_size=1)
    pods = [loom_pod(rp, PAST, "aaaaaa"), loom_pod(rp, PAST, "bbbbbb")]
    vol = loom_volume(rp, TTL_PAST, "cccccc")

    with caplog.at_level(logging.INFO, logger=rl.__name__):
        result = sweep(api(rp), NOW, prefix=PREFIX)

    assert reaped_ids(result) == {p["id"] for p in pods}
    assert vol["id"] in rp.volumes
    assert not any("/network-volumes/" in d for d in deletes(rp))
    assert "volume" in caplog.text and "2 pages" in caplog.text


def test_a_single_page_pod_listing_deletes_volumes() -> None:
    """Control: one pod (one page, even with page_size 1) and the volume is deleted."""
    rp = FakeRunpod(page_size=1)
    pod = loom_pod(rp, PAST, "aaaaaa")
    vol = loom_volume(rp, TTL_PAST, "cccccc")
    other = rp.add_volume(name="other")
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {pod["id"], vol["id"]}
    assert set(rp.volumes) == {other["id"]}


# --- status ---------------------------------------------------------------------------------


def test_the_v1_status_field_is_not_read() -> None:
    """A TERMINATED pod is skipped by `status`; a v1 `desiredStatus` alone means nothing."""
    pods = [
        {
            "id": "fakepod000001",
            "name": name(PAST, "aaaaaa"),
            "status": "TERMINATED",
            "env": loom_env(PAST),
            "mounts": {},
        },
        {
            "id": "fakepod000002",
            "name": name(PAST, "bbbbbb"),
            "status": "RUNNING",
            "desiredStatus": "TERMINATED",
            "env": loom_env(PAST),
            "mounts": {},
        },
    ]
    targets, _ = select(pods, [], NOW, prefix=PREFIX)
    assert [t.id for t in targets] == ["fakepod000002"]


# --- clusters -------------------------------------------------------------------------------


def test_a_loom_named_cluster_pod_stops_the_whole_run() -> None:
    rp = FakeRunpod()
    reapable = loom_pod(rp, PAST, "aaaaaa")
    loom_pod(rp, FUTURE, "bbbbbb", cluster=dict(CLUSTER))  # not even expired
    with pytest.raises(UnsafeToReap, match="cluster"):
        sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == [] and reapable["id"] in rp.pods


def test_a_serving_named_cluster_pod_stops_the_whole_run() -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    epoch = int((NOW - timedelta(hours=3)).timestamp())
    rp.add_pod(name=f"loom-serve-llama-3.1-8b-{epoch}-a1b2c3", cluster=dict(CLUSTER))
    with pytest.raises(UnsafeToReap, match="cluster"):
        sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == []


def test_a_foreign_cluster_pod_is_listed_and_keeps_its_volume() -> None:
    """Without `includeClusterPods=true` the member would be hidden and its Loom-named
    volume would look unattached."""
    rp = FakeRunpod()
    reapable = loom_pod(rp, PAST, "aaaaaa")
    vol = loom_volume(rp, TTL_PAST, "bbbbbb")
    rp.add_pod(name="their-cluster-node", cluster=dict(CLUSTER), mounts=network_mounts(vol["id"]))
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {reapable["id"]}
    assert vol["id"] in rp.volumes


# --- mounts ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mounts",
    [
        network_mounts("VOLID"),
        {"global": [{"volumeId": "VOLID"}]},
        {"external": [{"volumeId": "VOLID"}]},
        {
            "network": [
                {"volumeId": "othervol01", "path": "/a"},
                {"volumeId": "VOLID", "path": "/b"},
            ]
        },
    ],
    ids=["network", "global", "external", "second-network"],
)
def test_attached_volumes_come_from_mounts(mounts: dict[str, Any]) -> None:
    rp = FakeRunpod()
    vol = loom_volume(rp, TTL_PAST, "aaaaaa")
    free = loom_volume(rp, TTL_PAST, "bbbbbb")
    text = json.dumps(mounts).replace("VOLID", vol["id"])
    rp.add_pod(name="someone-else", mounts=json.loads(text))
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {free["id"]}
    assert vol["id"] in rp.volumes


BAD_MOUNTS: dict[str, Any] = {
    "missing": None,
    "a list": [],
    "a string": "network",
    "unknown key": {"networkVolumeId": "fakevol000001"},
    "network null": {"network": None},
    "network an object": {"network": {"volumeId": "fakevol000001"}},
    "network item a string": {"network": ["fakevol000001"]},
    "network item without volumeId": {"network": [{"path": "/x"}]},
    "network volumeId numeric": {"network": [{"volumeId": 1, "path": "/x"}]},
    "global item without volumeId": {"global": [{}]},
    "external not a list": {"external": "fakevol000001"},
    "persistent a number": {"persistent": 20},
}


@pytest.mark.parametrize("case", BAD_MOUNTS)
def test_malformed_mounts_on_any_pod_stop_the_run(case: str) -> None:
    rp = FakeRunpod()
    rp.check_responses = False
    reapable = loom_pod(rp, PAST, "aaaaaa")
    loom_volume(rp, TTL_PAST, "bbbbbb")
    foreign = rp.add_pod(name="someone-else")
    if BAD_MOUNTS[case] is None:
        del foreign["mounts"]
    else:
        foreign["mounts"] = BAD_MOUNTS[case]
    with pytest.raises(UnsafeToReap, match="mounts"):
        sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == [] and reapable["id"] in rp.pods


def test_well_formed_mounts_of_every_kind_pass() -> None:
    """Control for the table above."""
    pods = [
        {"id": "fakepod000001", "name": "a", "mounts": {}},
        {"id": "fakepod000002", "name": "b", "mounts": {"persistent": {"size": 20}}},
        {
            "id": "fakepod000003",
            "name": "c",
            "mounts": {
                "network": [{"volumeId": "fakevol000001", "path": "/n"}],
                "global": [{"volumeId": "gsbabc0001"}],
                "external": [{"volumeId": "extabc0001", "path": "/e"}],
            },
        },
    ]
    assert select(pods, [], NOW, prefix=PREFIX) == ([], 0)


# --- queued pods (D8) ---------------------------------------------------------------------


def test_loom_named_queued_pods_are_cancelled_and_reported() -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    bench = rp.add_queued_pod(name=name(FUTURE, "bbbbbb"))
    epoch = int((NOW - timedelta(minutes=5)).timestamp())
    serving = rp.add_queued_pod(name=f"loom-serve-llama-3.1-8b-{epoch}-c1c2c3")
    ignored = [
        rp.add_queued_pod(name="someone-elses-job"),
        rp.add_queued_pod(name=name(FUTURE, "dddddd"), status="DEPLOYED", podId="fakepod000077"),
        rp.add_queued_pod(name=name(FUTURE, "eeeeee"), status="CANCELLED"),
        rp.add_queued_pod(name=name(FUTURE, "ffffff"), status="EXPIRED"),
        rp.add_queued_pod(name=f"x-{name(FUTURE, '111111')}"),
    ]

    result = sweep(api(rp), NOW, prefix=PREFIX)

    assert {q["id"] for q in result["queued"]} == {bench["id"], serving["id"]}
    assert {q["kind"] for q in result["queued"]} == {"queued"}
    assert reaped_ids(result) == {pod["id"], bench["id"], serving["id"]}
    assert result["failed"] == []
    assert rp.queued[bench["id"]]["status"] == "CANCELLED"
    assert rp.queued[serving["id"]]["status"] == "CANCELLED"
    assert all(rp.queued[q["id"]]["status"] == q["status"] for q in ignored)
    cancels = [d for d in deletes(rp) if "/queued-pods/" in d]
    assert sorted(cancels) == sorted(rest_path(f"/queued-pods/{q['id']}") for q in (bench, serving))


def test_a_cancelled_queued_pod_no_longer_matches() -> None:
    rp = FakeRunpod()
    rp.add_queued_pod(name=name(FUTURE, "bbbbbb"))
    assert len(sweep(api(rp), NOW, prefix=PREFIX)["queued"]) == 1
    assert sweep(api(rp), NOW, prefix=PREFIX)["queued"] == []


def test_queued_cancels_count_toward_the_breaker() -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    loom_pod(rp, PAST, "bbbbbb")
    rp.add_queued_pod(name=name(FUTURE, "cccccc"))
    with pytest.raises(UnsafeToReap, match="max_per_run=2"):
        sweep(api(rp), NOW, prefix=PREFIX, max_per_run=2)
    assert deletes(rp) == []
    assert len(sweep(api(rp), NOW, prefix=PREFIX, max_per_run=3)["reaped"]) == 3


@pytest.mark.parametrize("bad_id", ["../x", "Q1Q2Q3Q4", "ab", "x%2fyyyy"])
def test_a_loom_queued_pod_with_a_bad_id_stops_the_run(bad_id: str) -> None:
    rp = FakeRunpod()
    reapable = loom_pod(rp, PAST, "aaaaaa")
    entry = rp.add_queued_pod(name=name(FUTURE, "bbbbbb"))
    rp.queued[bad_id] = {**rp.queued.pop(entry["id"]), "id": bad_id}
    with pytest.raises(UnsafeToReap, match="id"):
        sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == [] and reapable["id"] in rp.pods


# --- the 404 rule, 204 only, 409 (D3, D8) --------------------------------------------------


def _pod_delete_result(answer: Any) -> dict[str, Any]:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [answer]
    return sweep(api(rp), NOW, prefix=PREFIX)


def test_a_pod_delete_404_pod_not_found_is_gone() -> None:
    for detail in ("pod not found", "Pod Not Found"):  # case-insensitive, whole string
        result = _pod_delete_result((404, detail))
        assert len(result["reaped"]) == 1 and result["failed"] == []


WRONG_404S = {
    "route miss": (404, "The requested path was not found."),
    "volume text": (404, "network volume not found"),
    "queued text": (404, "queued pod not found"),
    "generic": (404, "resource not found"),
    "longer text": (404, "pod not found yet"),
}


@pytest.mark.parametrize("answer", WRONG_404S.values(), ids=WRONG_404S.keys())
def test_a_pod_delete_404_with_another_text_is_failed(answer: tuple[int, str]) -> None:
    result = _pod_delete_result(answer)
    assert result["reaped"] == [] and len(result["failed"]) == 1


@pytest.mark.parametrize(
    "raw",
    [
        (404, b'{"message":"Not Found"}'),  # API Gateway, a /v1 path
        (404, b'{"detail":"pod not found","status":"404","title":"Not Found"}'),
        (404, b'{"detail":"pod not found","title":"Not Found"}'),
        (404, b'["pod not found"]'),
        (404, b"pod not found"),
        (404, b""),
    ],
    ids=["api-gateway", "status-string", "no-status", "list", "text", "empty"],
)
def test_a_pod_delete_404_that_is_not_the_problem_body_is_failed(raw: tuple[int, bytes]) -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    path = rest_path(f"/pods/{pod['id']}")

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        return raw if (request.method, request.url.path) == ("DELETE", path) else None

    result = sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert result["reaped"] == [] and len(result["failed"]) == 1


@pytest.mark.parametrize(
    "raw",
    [(200, b""), (200, b'{"id":"x"}'), (202, b""), (201, b""), (301, b""), (302, b"")],
    ids=["200-empty", "200-body", "202", "201", "301", "302"],
)
@pytest.mark.parametrize("kind", ["pod", "volume", "queued"])
def test_a_delete_or_cancel_not_answering_204_is_failed(raw: tuple[int, bytes], kind: str) -> None:
    rp = FakeRunpod()
    if kind == "pod":
        target = loom_pod(rp, PAST, "aaaaaa")
        path = rest_path(f"/pods/{target['id']}")
    elif kind == "volume":
        target = loom_volume(rp, TTL_PAST, "aaaaaa")
        path = rest_path(f"/network-volumes/{target['id']}")
    else:
        target = rp.add_queued_pod(name=name(FUTURE, "aaaaaa"))
        path = rest_path(f"/queued-pods/{target['id']}")

    def override(request: httpx.Request) -> tuple[int, bytes] | None:
        return raw if (request.method, request.url.path) == ("DELETE", path) else None

    result = sweep(api_with(rp, override), NOW, prefix=PREFIX)
    assert [f["id"] for f in result["failed"]] == [target["id"]]
    assert target["id"] not in reaped_ids(result)


def test_a_volume_delete_404_network_volume_not_found_is_gone() -> None:
    rp = FakeRunpod()
    vol = loom_volume(rp, TTL_PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/network-volumes/{vol['id']}"))] = [
        (404, "network volume not found")
    ]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {vol["id"]} and result["failed"] == []


@pytest.mark.parametrize(
    "detail", ["pod not found", "queued pod not found", "The requested path was not found."]
)
def test_a_volume_delete_404_with_another_text_is_failed(detail: str) -> None:
    rp = FakeRunpod()
    vol = loom_volume(rp, TTL_PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/network-volumes/{vol['id']}"))] = [(404, detail)]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert result["reaped"] == [] and [f["id"] for f in result["failed"]] == [vol["id"]]


def test_a_queued_cancel_404_queued_pod_not_found_is_gone_but_still_found() -> None:
    rp = FakeRunpod()
    entry = rp.add_queued_pod(name=name(FUTURE, "aaaaaa"))
    rp.fail[("DELETE", rest_path(f"/queued-pods/{entry['id']}"))] = [(404, "queued pod not found")]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert result["failed"] == [] and reaped_ids(result) == {entry["id"]}
    assert [q["id"] for q in result["queued"]] == [entry["id"]]  # the handler still raises


@pytest.mark.parametrize(
    "detail",
    [
        "pod not found",
        "network volume not found",
        "resource not found",
        "The requested path was not found.",
    ],
)
def test_a_queued_cancel_404_with_another_text_is_failed(detail: str) -> None:
    rp = FakeRunpod()
    entry = rp.add_queued_pod(name=name(FUTURE, "aaaaaa"))
    rp.fail[("DELETE", rest_path(f"/queued-pods/{entry['id']}"))] = [(404, detail)]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert [f["id"] for f in result["failed"]] == [entry["id"]]


def test_a_pod_delete_409_is_failed() -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [(409, "cluster member")]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert [f["id"] for f in result["failed"]] == [pod["id"]] and result["reaped"] == []


def test_a_volume_409_within_ten_minutes_of_its_ttl_is_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rp = FakeRunpod()
    rp.volume_delete_status = 409
    vol = loom_volume(rp, NOW - timedelta(minutes=9), "aaaaaa")
    with caplog.at_level(logging.INFO, logger=rl.__name__):
        result = sweep(api(rp), NOW, prefix=PREFIX)
    assert result["failed"] == [] and result["reaped"] == []
    assert result["kept"] == 1 and vol["id"] in rp.volumes
    assert "less than five minutes" in caplog.text  # the detail is logged


@pytest.mark.parametrize("ago", [timedelta(minutes=10), timedelta(hours=3)])
def test_a_volume_409_past_ten_minutes_of_its_ttl_is_failed(ago: timedelta) -> None:
    rp = FakeRunpod()
    rp.volume_delete_status = 409
    vol = loom_volume(rp, NOW - ago, "aaaaaa")
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert [f["id"] for f in result["failed"]] == [vol["id"]]


def test_a_volume_delete_500_inside_the_window_is_still_failed() -> None:
    rp = FakeRunpod()
    vol = loom_volume(rp, NOW - timedelta(minutes=2), "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/network-volumes/{vol['id']}"))] = [500]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert [f["id"] for f in result["failed"]] == [vol["id"]]


def test_error_bodies_with_the_key_are_redacted_in_failed_deletes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [Problem(403, f"bad key {FAKE_KEY}")]
    with caplog.at_level(logging.INFO, logger=rl.__name__):
        result = sweep(api(rp), NOW, prefix=PREFIX)
    assert len(result["failed"]) == 1
    assert FAKE_KEY not in caplog.text and "***" in caplog.text


# --- base URL and ids (D8, D12) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://rest.runpod.io/v1",
        "https://rest.runpod.io/v2",
        "https://api.runpod.io/v1",
        "https://api.runpod.io",
        "https://api.runpod.io/",
        "https://api.runpod.io/v2/pods",
        "https://api.runpod.io/v2//",
        "https://api.runpod.io/v2?x=1",
        "ftp://api.runpod.io/v2",
        "/v2",
    ],
)
def test_check_rest_url_refuses_stale_or_wrong_urls(url: str) -> None:
    with pytest.raises(ValueError, match="v2"):
        check_rest_url(url)
    with pytest.raises(ValueError):
        RunpodRest(FAKE_KEY, rest_url=url)


@pytest.mark.parametrize(
    "url, base",
    [
        ("https://api.runpod.io/v2", "https://api.runpod.io/v2"),
        ("https://api.runpod.io/v2/", "https://api.runpod.io/v2"),
        ("http://127.0.0.1:8080/v2", "http://127.0.0.1:8080/v2"),
    ],
)
def test_check_rest_url_accepts_v2(url: str, base: str) -> None:
    assert check_rest_url(url) == base
    assert RunpodRest(FAKE_KEY, rest_url=url).rest_url == base


def test_the_default_base_url_is_v2() -> None:
    assert rl.REST_URL == "https://api.runpod.io/v2"
    assert RunpodRest(FAKE_KEY).rest_url == rl.REST_URL


@pytest.mark.parametrize(
    "value",
    ["fakepod000001", "abc123def456gh", "7h9k2m4n6p", "pod_abc123", "clz1x9k4a0000qw3h8s7d2f1g"],
)
def test_ids_that_fit_v2(value: str) -> None:
    assert rl._checked_id(value) == value


@pytest.mark.parametrize(
    "value",
    ["../x", "a/b", "A1B2C3", "ab", "x%2fyyyy", "_abcdef", "abc def", "abcdef?x", "a" * 65, ""],
)
def test_ids_that_could_change_a_path_are_refused(value: str) -> None:
    with pytest.raises(ValueError):
        rl._checked_id(value)


def test_every_call_has_the_20_second_budget() -> None:
    """§5's time budget: 20 s per call (Lambda timeout 120 s)."""
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    timeouts: list[float] = []

    def send(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        timeouts.append(timeout_s)
        resp = rp.handle(httpx.Request(method, url, headers=dict(headers)))
        return resp.status_code, resp.content

    sweep(RunpodRest(FAKE_KEY, rest_url=REST, transport=send), NOW, prefix=PREFIX)
    assert timeouts == [20.0] * 4  # three listings, one delete


# --- the handler raises on queued finds ----------------------------------------------------


@pytest.fixture
def handler_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for var in (
        "LOOM_RUNPOD_REAPER_DRY_RUN",
        "LOOM_RUNPOD_REAPER_PREFIX",
        "LOOM_RUNPOD_REAPER_MAX_PER_RUN",
        "LOOM_RUNPOD_REAPER_SERVING",
        "LOOM_RUNPOD_REAPER_LEASE_BUCKET",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_RUNPOD_KEY_SECRET_ID", "unused")
    yield


def run_handler(rp: FakeRunpod, event: dict[str, Any] | None = None) -> dict[str, Any]:
    def to_fake(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        resp = rp.handle(httpx.Request(method, url.replace(rl.REST_URL, REST)))
        return resp.status_code, resp.content

    return lambda_handler(event, None, transport=to_fake, read_key=lambda _: FAKE_KEY)


@pytest.mark.parametrize("live", [False, True], ids=["dry-run", "live"])
def test_the_handler_raises_after_acting_on_a_queued_find(
    handler_env: None, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "false" if live else "true")
    rp = FakeRunpod()
    pod = loom_pod(rp, int((datetime.now(UTC) - timedelta(minutes=5)).timestamp()), "aaaaaa")
    entry = rp.add_queued_pod(name=name(FUTURE, "bbbbbb"))
    with pytest.raises(RuntimeError, match="queued"):
        run_handler(rp)
    # Acted (live) or only logged (dry run) before raising.
    assert (pod["id"] not in rp.pods) is live
    assert (rp.queued[entry["id"]]["status"] == "CANCELLED") is live
    if live:  # cancelled now, so the next run is clean
        assert run_handler(rp)["queued"] == []


def test_the_handler_is_clean_without_queued_finds(handler_env: None) -> None:
    rp = FakeRunpod()
    rp.add_queued_pod(name="someone-elses-job")
    result = run_handler(rp)
    assert result["queued"] == [] and result["failed"] == []


def test_the_handler_names_both_failures_and_queued_finds(
    handler_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "false")
    rp = FakeRunpod()
    pod = loom_pod(rp, int((datetime.now(UTC) - timedelta(minutes=5)).timestamp()), "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [500]
    rp.add_queued_pod(name=name(FUTURE, "bbbbbb"))
    with pytest.raises(RuntimeError) as e:
        run_handler(rp)
    assert "failed to reap 1" in str(e.value) and "queued" in str(e.value)


def test_the_handler_reads_the_key_from_secrets_manager(
    handler_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged from v1, here as the v2 end-to-end: secret → three listings → result."""
    from moto import mock_aws

    with mock_aws():
        sm = boto3.client("secretsmanager", region_name=REGION)
        arn = sm.create_secret(Name="loom/k", SecretString=FAKE_KEY)["ARN"]
        monkeypatch.setenv("LOOM_RUNPOD_KEY_SECRET_ID", arn)
        rp = FakeRunpod()

        def to_fake(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
            assert headers["Authorization"] == f"Bearer {FAKE_KEY}"
            resp = rp.handle(httpx.Request(method, url.replace(rl.REST_URL, REST)))
            return resp.status_code, resp.content

        result = lambda_handler({}, None, transport=to_fake)
    assert result["dry_run"] is True and result["reaped"] == []
    assert sorted(r.url.path for r in rp.requests) == sorted(
        rest_path(r) for r in ("/pods", "/network-volumes", "/queued-pods")
    )
