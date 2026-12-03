"""`RunpodApi` against RunPod REST v2 (docs/runpod-v2-migration-spec.md §6.1, §7.1 step 4):
the base URL check (D12), pagination and its fail-closed rules (§5), each call's own success
status and the per-endpoint 404 rule (D3), create statuses and capacity refusals (D2),
`Retry-After` (D11), ports from `runtime.ports` (D4), ids (D8) and the CUDA floor (D1)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from loom_bench.providers import runpod_api
from loom_bench.providers.runpod_api import (
    MAX_CREATE_BODY_BYTES,
    REST_URL,
    ListingError,
    RunpodApi,
    RunpodApiError,
    check_pod_id,
    check_rest_url,
    cuda_floor,
    paginate,
    public_port,
    public_ssh,
)
from loom_bench.providers.runpod_fake import (
    POD_NOT_FOUND,
    QUEUED_NOT_FOUND,
    ROUTE_MISS,
    VOLUME_NOT_FOUND,
    problem_body,
)

from .fakes import FAKE_KEY, GRAPHQL, REST, FakeRunpod, Problem, rest_path

L40S = "NVIDIA L40S"
IMAGE = "vllm/vllm-openai@sha256:8a69ffad015f138d7170c4ddc429e230a3bc1c1719f67e14324749df200a4b90"


def body(**kw: Any) -> dict[str, Any]:
    """A minimal valid v2 create body (the fake checks every create against
    `CreatePodRequest`)."""
    out: dict[str, Any] = {
        "name": "loom-bench-x",
        "image": IMAGE,
        "cloud": "SECURE",
        "gpu": {"id": L40S, "count": 1, "minCudaVersion": "13.0"},
        "env": {"LOOM_MANAGED": "true"},
    }
    out.update(kw)
    return out


class Sleeps(list[float]):
    def __call__(self, s: float) -> None:
        self.append(s)


def fake_api(rp: FakeRunpod, sleeps: Sleeps) -> RunpodApi:
    """`rp.api()` with its sleeps recorded."""
    return RunpodApi(
        SecretStr(FAKE_KEY),
        rest_url=REST,
        graphql_url=GRAPHQL,
        transport=httpx.MockTransport(rp.handle),
        sleep=sleeps,
    )


class Scripted:
    """A transport answering a fixed sequence of responses (the last repeats), recording
    each request."""

    def __init__(self, *responses: httpx.Response | Callable[[], httpx.Response]) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        n = min(len(self.requests), len(self.responses)) - 1
        r = self.responses[n]
        return r() if callable(r) else r

    def api(self, sleeps: Sleeps | None = None) -> RunpodApi:
        return RunpodApi(
            SecretStr(FAKE_KEY),
            rest_url=REST,
            graphql_url=GRAPHQL,
            transport=httpx.MockTransport(self),
            sleep=sleeps if sleeps is not None else Sleeps(),
        )


def problem(status: int, detail: str, **kw: Any) -> httpx.Response:
    return httpx.Response(
        status,
        content=json.dumps(problem_body(status, detail, **kw)).encode(),
        headers={"content-type": "application/problem+json"},
    )


def redirect(status: int) -> httpx.Response:
    return httpx.Response(
        status, text="<a href='/v2/pods'>Moved</a>", headers={"location": f"{REST}/pods"}
    )


API_GATEWAY_404 = httpx.Response(404, json={"message": "Not Found"})


# --- base URL (D12) -----------------------------------------------------------------


def test_default_rest_url_is_v2_without_a_trailing_slash() -> None:
    assert REST_URL == "https://api.runpod.io/v2"
    api = RunpodApi(SecretStr(FAKE_KEY))
    assert api.rest_url == "https://api.runpod.io/v2"


@pytest.mark.parametrize(
    "url",
    [
        "https://rest.runpod.io/v1",
        "https://rest.runpod.io/v2",
        "https://REST.runpod.io/v2",
        "https://api.runpod.io/v1",
        "https://api.runpod.io/v2/pods",
        "https://api.runpod.io/v2//",
        "https://api.runpod.io",
        "https://api.runpod.io/",
        "api.runpod.io/v2",
        "https://api.runpod.io/v2?x=1",
        "https://api.runpod.io/v2#x",
        "",
    ],
)
def test_check_rest_url_refuses_stale_or_odd_urls(url: str) -> None:
    with pytest.raises(ValueError):
        check_rest_url(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://api.runpod.io/v2", "https://api.runpod.io/v2"),
        ("https://api.runpod.io/v2/", "https://api.runpod.io/v2"),
        (REST, REST),
    ],
)
def test_check_rest_url_accepts_v2(url: str, expected: str) -> None:
    assert check_rest_url(url) == expected


def test_a_stale_rest_url_is_refused_before_any_request() -> None:
    t = Scripted(httpx.Response(200, json={"pods": [], "pagination": {}}))
    for stale in ("https://rest.runpod.io/v1", "https://api.runpod.io/v1"):
        with pytest.raises(ValueError):
            RunpodApi(SecretStr(FAKE_KEY), rest_url=stale, transport=httpx.MockTransport(t))
    assert t.requests == []


# --- request shape ------------------------------------------------------------------


def test_list_sends_v2_paths_and_parameters_without_a_trailing_slash() -> None:
    rp = FakeRunpod()
    rp.add_pod()
    rp.api().list_pods()
    (req,) = rp.requests
    assert req.url.path == rest_path("/pods")
    assert dict(req.url.params) == {"includeClusterPods": "true", "limit": "1000"}
    assert req.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in str(req.url)


def test_list_includes_cluster_pods() -> None:
    rp = FakeRunpod()
    plain = rp.add_pod()
    member = rp.add_pod(cluster={"id": "cluster_abc123", "rank": 1})
    assert {p["id"] for p in rp.api().list_pods()} == {plain["id"], member["id"]}


def test_redirects_are_never_followed() -> None:
    t = Scripted(redirect(301), httpx.Response(200, json={"id": "abcdef1"}))
    with pytest.raises(RunpodApiError):
        t.api().get_pod("abcdef1")
    assert len(t.requests) == 1


# --- pagination (§5) ----------------------------------------------------------------


def pod(pod_id: str) -> dict[str, Any]:
    return {"id": pod_id, "name": f"n-{pod_id}"}


def page(ids: list[str], more: Any, cursor: Any, *, key: str = "pods") -> dict[str, Any]:
    return {key: [pod(i) for i in ids], "pagination": {"hasNextPage": more, "nextCursor": cursor}}


GOOD_WALKS: dict[str, list[Any]] = {
    "empty": [page([], False, None)],
    "one page": [page(["aaaaaa1", "aaaaaa2"], False, None)],
    "three pages": [
        page(["aaaaaa1", "aaaaaa2"], True, "c1"),
        page(["aaaaaa3", "aaaaaa4"], True, "c2"),
        page(["aaaaaa5"], False, None),
    ],
    "exact multiple": [
        page(["aaaaaa1", "aaaaaa2"], True, "c1"),
        page(["aaaaaa3", "aaaaaa4"], False, None),
    ],
}

# Each §5 rule (1-10) broken on page 2 of an otherwise good walk (rule 1 on page 1 too).
BAD_WALKS: dict[str, list[Any]] = {
    "1 page not an object": [[pod("aaaaaa1")]],
    "1 page 2 not an object": [page(["aaaaaa1"], True, "c1"), "nope"],
    "2 key missing": [page(["aaaaaa1"], True, "c1"), {"pagination": page([], False, None)}],
    "2 key not a list": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": {"id": "aaaaaa2"}, "pagination": {"hasNextPage": False, "nextCursor": None}},
    ],
    "2 wrong key": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], False, None, key="items")],
    "3 item not an object": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": ["aaaaaa2"], "pagination": {"hasNextPage": False, "nextCursor": None}},
    ],
    "3 item without id": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": [{"name": "x"}], "pagination": {"hasNextPage": False, "nextCursor": None}},
    ],
    "3 item id not a string": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": [{"id": 7}], "pagination": {"hasNextPage": False, "nextCursor": None}},
    ],
    "4 pagination missing": [page(["aaaaaa1"], True, "c1"), {"pods": [pod("aaaaaa2")]}],
    "4 pagination not an object": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": [pod("aaaaaa2")], "pagination": None},
    ],
    "5 hasNextPage missing": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": [pod("aaaaaa2")], "pagination": {"nextCursor": None}},
    ],
    "5 hasNextPage not a bool": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], "false", None)],
    "5 hasNextPage 0": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], 0, None)],
    "5 nextCursor missing": [
        page(["aaaaaa1"], True, "c1"),
        {"pods": [pod("aaaaaa2")], "pagination": {"hasNextPage": False}},
    ],
    "5 nextCursor not a string": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], True, 3)],
    "6 more but cursor null": [page(["aaaaaa1"], True, None)],
    "6 more but cursor empty": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], True, "")],
    "7 done but cursor set": [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], False, "c2")],
    "8 cursor repeats": [
        page(["aaaaaa1"], True, "c1"),
        page(["aaaaaa2"], True, "c2"),
        page(["aaaaaa3"], True, "c1"),
    ],
    "9 id repeats (cursor ignored)": [
        page(["aaaaaa1", "aaaaaa2"], True, "c1"),
        page(["aaaaaa1", "aaaaaa2"], True, "c2"),
    ],
    "9 id repeats in one page": [page(["aaaaaa1", "aaaaaa1"], False, None)],
}


def scripted_fetch(pages: list[Any]) -> tuple[Callable[[str | None], Any], list[str | None]]:
    sent: list[str | None] = []

    def fetch(cursor: str | None) -> Any:
        sent.append(cursor)
        return pages[len(sent) - 1]

    return fetch, sent


@pytest.mark.parametrize("name", list(GOOD_WALKS))
def test_paginate_walks_every_page_in_order(name: str) -> None:
    pages = GOOD_WALKS[name]
    fetch, sent = scripted_fetch(pages)
    items, n = paginate(fetch, "pods", what="pods")
    expected = [item for p in pages for item in p["pods"]]
    assert items == expected
    assert n == len(pages)
    assert sent == [None] + [p["pagination"]["nextCursor"] for p in pages[:-1]]


@pytest.mark.parametrize("name", list(BAD_WALKS))
def test_paginate_fails_closed(name: str) -> None:
    fetch, _ = scripted_fetch(BAD_WALKS[name])
    with pytest.raises(ListingError) as e:
        paginate(fetch, "pods", what="pods")
    assert isinstance(e.value, RuntimeError)
    assert "c1" not in str(e.value) and "c2" not in str(e.value)  # cursors never shown


def test_paginate_stops_past_max_pages() -> None:
    def fetch(cursor: str | None) -> Any:
        n = 0 if cursor is None else int(cursor)
        return page([f"pod{n:06d}"], True, str(n + 1))

    with pytest.raises(ListingError, match="3 pages"):
        paginate(fetch, "pods", what="pods", max_pages=3)
    # Exactly max_pages pages is fine.
    pages = [page(["aaaaaa1"], True, "c1"), page(["aaaaaa2"], True, "c2"), page([], False, None)]
    fetch2, _ = scripted_fetch(pages)
    assert paginate(fetch2, "pods", what="pods", max_pages=3)[1] == 3


def test_paginate_propagates_fetch_errors() -> None:
    def fetch(cursor: str | None) -> Any:
        if cursor is None:
            return page(["aaaaaa1"], True, "c1")
        raise RunpodApiError("GET", "/pods", 413, "response too large")

    with pytest.raises(RunpodApiError) as e:
        paginate(fetch, "pods", what="pods")
    assert e.value.status == 413


def listing(*pages: Any) -> Scripted:
    return Scripted(*(httpx.Response(200, json=p) for p in pages))


@pytest.mark.parametrize("name", list(GOOD_WALKS))
def test_list_pods_follows_every_page_with_the_same_parameters(name: str) -> None:
    pages = GOOD_WALKS[name]
    t = listing(*pages)
    out = t.api().list_pods()
    assert out == [item for p in pages for item in p["pods"]]
    assert len(t.requests) == len(pages)
    for i, req in enumerate(t.requests):
        params = dict(req.url.params)
        assert req.url.path == rest_path("/pods")
        cursor = params.pop("cursor", None)
        assert params == {"includeClusterPods": "true", "limit": "1000"}
        assert cursor == (None if i == 0 else pages[i - 1]["pagination"]["nextCursor"])


@pytest.mark.parametrize("name", list(BAD_WALKS))
def test_list_pods_fails_closed(name: str) -> None:
    t = listing(*BAD_WALKS[name])
    with pytest.raises(RunpodApiError) as e:
        t.api().list_pods()
    assert (e.value.method, e.value.path, e.value.status) == ("GET", "/pods", 200)
    assert "c1" not in str(e.value) and "c2" not in str(e.value)


def test_list_pods_passes_the_cursor_verbatim() -> None:
    odd = "a+b/c=d&e?f%20"
    t = listing(page(["aaaaaa1"], True, odd), page(["aaaaaa2"], False, None))
    t.api().list_pods()
    assert t.requests[1].url.params["cursor"] == odd


@pytest.mark.parametrize(
    "answer",
    [
        problem(413, "response too large; request fewer items and retry"),
        problem(422, "Invalid pagination cursor"),
        problem(404, ROUTE_MISS),
        redirect(301),
        httpx.Response(204),
        httpx.Response(200, text="not json"),
    ],
)
def test_a_failing_page_two_fails_the_listing(answer: httpx.Response) -> None:
    t = Scripted(httpx.Response(200, json=page(["aaaaaa1"], True, "c1")), answer)
    with pytest.raises(RunpodApiError) as e:
        t.api().list_pods()
    assert "c1" not in str(e.value)
    # Never retried with a smaller limit.
    assert {r.url.params["limit"] for r in t.requests} == {"1000"}


def test_list_pods_on_the_fake_walks_small_pages_newest_first() -> None:
    rp = FakeRunpod(page_size=2)
    pods = [rp.add_pod() for _ in range(5)]
    out = rp.api().list_pods()
    assert [p["id"] for p in out] == [p["id"] for p in reversed(pods)]
    assert len(rp.requests) == 3
    rp4 = FakeRunpod(page_size=2)
    for _ in range(4):
        rp4.add_pod()
    assert len(rp4.api().list_pods()) == 4
    assert len(rp4.requests) == 2  # no empty trailing page on an exact multiple


def test_find_pods_by_name_searches_every_page() -> None:
    rp = FakeRunpod(page_size=1)
    target = rp.add_pod(name="loom-bench-target")
    for _ in range(3):
        rp.add_pod(name="other")
    (found,) = rp.api().find_pods_by_name("loom-bench-target")
    assert found["id"] == target["id"]
    assert len(rp.requests) == 4  # the target is the oldest: on the last page


# --- the per-endpoint 404 rule and success statuses (D3) ------------------------------


GONE_POD = [POD_NOT_FOUND, "Pod Not Found", "POD NOT FOUND"]
NOT_GONE_POD = [
    ROUTE_MISS,
    "resource not found",
    VOLUME_NOT_FOUND,
    QUEUED_NOT_FOUND,
    "pod not found.",
    " pod not found",
    "injected",
]


@pytest.mark.parametrize("detail", GONE_POD)
def test_get_and_delete_read_pod_not_found_as_gone(detail: str) -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    rp.fail[("GET", rest_path(f"/pods/{pod['id']}"))] = [(404, detail)]
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [(404, detail)]
    assert rp.api().get_pod(pod["id"]) is None
    assert rp.api().delete_pod(pod["id"]) is None


@pytest.mark.parametrize("detail", NOT_GONE_POD)
def test_other_404s_on_a_pod_path_are_errors(detail: str) -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    path = rest_path(f"/pods/{pod['id']}")
    rp.fail[("GET", path)] = [(404, detail)]
    rp.fail[("DELETE", path)] = [(404, detail)]
    with pytest.raises(RunpodApiError) as e:
        rp.api().get_pod(pod["id"])
    assert e.value.status == 404
    with pytest.raises(RunpodApiError) as e:
        rp.api().delete_pod(pod["id"])
    assert e.value.status == 404
    assert pod["id"] in rp.pods


@pytest.mark.parametrize(
    "answer",
    [
        API_GATEWAY_404,
        httpx.Response(404, json={"detail": POD_NOT_FOUND}),  # no status
        httpx.Response(404, json={"detail": POD_NOT_FOUND, "status": 400}),
        httpx.Response(404, json=[{"detail": POD_NOT_FOUND, "status": 404}]),
        httpx.Response(404, text=POD_NOT_FOUND),
        httpx.Response(404),
    ],
)
def test_a_404_without_the_endpoints_problem_body_is_an_error(answer: httpx.Response) -> None:
    for call in ("get_pod", "delete_pod"):
        t = Scripted(answer)
        with pytest.raises(RunpodApiError) as e:
            getattr(t.api(), call)("abcdef1")
        assert e.value.status == 404


def test_an_unknown_pod_on_the_fake_is_gone() -> None:
    rp = FakeRunpod()
    assert rp.api().get_pod("nosuchpod1") is None
    assert rp.api().delete_pod("nosuchpod1") is None


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_errors_on_get_delete_and_list(status: int) -> None:
    for call, args in (("get_pod", ("abcdef1",)), ("delete_pod", ("abcdef1",)), ("list_pods", ())):
        t = Scripted(redirect(status))
        with pytest.raises(RunpodApiError) as e:
            getattr(t.api(), call)(*args)
        assert e.value.status == status
        assert len(t.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"id": "abcdef1"}),
        httpx.Response(200),
        httpx.Response(202),
        httpx.Response(201, json={}),
    ],
)
def test_delete_succeeds_only_on_204(answer: httpx.Response) -> None:
    t = Scripted(answer)
    with pytest.raises(RunpodApiError) as e:
        t.api().delete_pod("abcdef1")
    assert e.value.status == answer.status_code


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(204),
        httpx.Response(201, json={"id": "abcdef1"}),
        httpx.Response(200, json=[{"id": "abcdef1"}]),
        httpx.Response(200, json="abcdef1"),
        httpx.Response(200, text="not json"),
    ],
)
def test_get_succeeds_only_on_200_with_an_object(answer: httpx.Response) -> None:
    t = Scripted(answer)
    with pytest.raises(RunpodApiError):
        t.api().get_pod("abcdef1")


def test_cancel_queued_pod() -> None:
    rp = FakeRunpod()
    entry = rp.add_queued_pod(name="loom-bench-x")
    rp.api().cancel_queued_pod(entry["id"])
    assert entry["status"] == "CANCELLED"
    (req,) = rp.requests
    assert (req.method, req.url.path) == ("DELETE", rest_path(f"/queued-pods/{entry['id']}"))
    # Already gone: the endpoint's own 404.
    assert rp.api().cancel_queued_pod("clznosuchentry01") is None


@pytest.mark.parametrize("detail", [ROUTE_MISS, POD_NOT_FOUND, "resource not found", "injected"])
def test_other_404s_on_a_queued_cancel_are_errors(detail: str) -> None:
    rp = FakeRunpod()
    entry = rp.add_queued_pod()
    rp.fail[("DELETE", rest_path(f"/queued-pods/{entry['id']}"))] = [(404, detail)]
    with pytest.raises(RunpodApiError) as e:
        rp.api().cancel_queued_pod(entry["id"])
    assert e.value.status == 404


@pytest.mark.parametrize("answer", [httpx.Response(200, json={}), redirect(301), API_GATEWAY_404])
def test_cancel_succeeds_only_on_204(answer: httpx.Response) -> None:
    t = Scripted(answer)
    with pytest.raises(RunpodApiError):
        t.api().cancel_queued_pod("clz1x9k4a0000qw3h8s7d2f1g")


# --- create (D2) --------------------------------------------------------------------


def test_create_answers_201_with_the_pod() -> None:
    rp = FakeRunpod()
    out = rp.api().create_pod(body())
    assert out["status"] == "PROVISIONING"
    assert out["id"] in rp.pods
    assert rp.bodies("POST", rest_path("/pods")) == [body()]


def test_a_202_queued_create_is_cancelled_and_raises() -> None:
    rp = FakeRunpod()
    rp.queue_creates = True
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert e.value.status == 202
    (entry,) = rp.queued.values()
    assert entry["status"] == "CANCELLED"
    assert [r.method for r in rp.requests] == ["POST", "DELETE"]
    assert rp.requests[1].url.path == rest_path(f"/queued-pods/{entry['id']}")


def test_a_202_whose_cancel_fails_still_raises_the_202() -> None:
    rp = FakeRunpod()
    rp.queue_creates = True
    rp.fail[("DELETE", rest_path("/queued-pods/clzfakequeued000001"))] = [500, 500, 500]
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert e.value.status == 202
    assert "clzfakequeued000001" in str(e.value)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"id": "abcdef1", "name": "x"}),
        httpx.Response(204),
        httpx.Response(201, json={"name": "x"}),
        httpx.Response(201, json=[{"id": "abcdef1"}]),
        httpx.Response(201, text="nope"),
        redirect(302),
    ],
)
def test_create_succeeds_only_on_201_with_a_pod(answer: httpx.Response) -> None:
    t = Scripted(answer)
    with pytest.raises(RunpodApiError) as e:
        t.api().create_pod(body())
    assert (e.value.method, e.value.path) == ("POST", "/pods")
    assert len(t.requests) == 1


def test_a_create_body_over_the_limit_is_refused_before_sending() -> None:
    rp = FakeRunpod()
    big = body(cmd=["x" * MAX_CREATE_BODY_BYTES])
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(big)
    assert e.value.status == 413
    assert rp.requests == []
    # Just under the limit goes through.
    small = body()
    pad = MAX_CREATE_BODY_BYTES - len(json.dumps(small, separators=(",", ":"))) - 20
    rp.api().create_pod(body(cmd=["y" * pad]))
    assert len(rp.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_create_is_not_retried_on_5xx(status: int) -> None:
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [status]
    sleeps = Sleeps()
    with pytest.raises(RunpodApiError) as e:
        fake_api(rp, sleeps).create_pod(body())
    assert e.value.status == status
    assert not e.value.no_capacity
    assert len(rp.bodies("POST", rest_path("/pods"))) == 1
    assert sleeps == []


def test_create_is_not_retried_on_a_transport_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return boom(request)

    api = RunpodApi(SecretStr(FAKE_KEY), rest_url=REST, transport=httpx.MockTransport(handler))
    with pytest.raises(RunpodApiError) as e:
        api.create_pod(body())
    assert e.value.status is None
    assert len(sent) == 1


def test_create_is_retried_on_429_after_retry_after() -> None:
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [
        Problem(429, "rate limited", headers={"Retry-After": "7"})
    ]
    sleeps = Sleeps()
    out = fake_api(rp, sleeps).create_pod(body())
    assert out["id"] in rp.pods
    assert len(rp.bodies("POST", rest_path("/pods"))) == 2
    assert sleeps == [7.0]


def test_create_gives_up_after_three_429s() -> None:
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [Problem(429, "rate limited")] * 5
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert e.value.status == 429
    assert len(rp.bodies("POST", rest_path("/pods"))) == 3
    assert rp.pods == {}


@pytest.mark.parametrize("status", [400, 402, 403, 409, 413, 422])
def test_hard_create_errors_are_not_retried(status: int) -> None:
    rp = FakeRunpod()
    code = "GPU_CONCURRENCY_EXCEEDED" if status == 409 else None
    rp.fail[("POST", rest_path("/pods"))] = [Problem(status, "nope", code=code)]
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert e.value.status == status
    assert len(rp.requests) == 1


def test_a_v1_body_is_refused_by_v2() -> None:
    rp = FakeRunpod()
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod({"name": "x", "imageName": IMAGE, "gpuTypeIds": [L40S]})
    assert e.value.status == 422
    assert e.value.errors  # the validation errors are parsed out


# --- capacity refusals (D2) -----------------------------------------------------------


CAPACITY_TEXTS = [
    "There are no instances currently available",
    "Not enough free GPUs on the host machine",
    "There are no longer any instances available with the requested specifications",
    "this GPU and data center combination could not be placed",
    "No capacity for NVIDIA L40S",
    "insufficient capacity",
    "Out of capacity, retry later",
]


def capacity_error(status: int, detail: str, *, path: str = "/pods", method: str = "POST") -> Any:
    raw = json.dumps(problem_body(status, detail))
    return RunpodApiError(method, path, status, raw)


@pytest.mark.parametrize("text", CAPACITY_TEXTS)
def test_no_capacity_is_a_400_on_create_with_a_capacity_detail(text: str) -> None:
    assert capacity_error(400, text).no_capacity
    for status in (500, 502, 503, 409, 422, 402, 403):
        assert not capacity_error(status, text).no_capacity, status
    assert not capacity_error(400, text, path="/pods/abcdef1").no_capacity
    assert not capacity_error(400, text, method="GET").no_capacity


@pytest.mark.parametrize(
    "detail",
    [
        "request could not be processed",
        "gpu.allowedCudaVersions and gpu.minCudaVersion cannot be combined",
        "Request validation failed.",
        "",
    ],
)
def test_other_400s_are_not_capacity(detail: str) -> None:
    assert not capacity_error(400, detail).no_capacity


def test_capacity_reads_the_problem_detail_not_other_fields() -> None:
    raw = json.dumps(
        problem_body(400, "Request validation failed.", errors=["no capacity"], code="no capacity")
    )
    assert not RunpodApiError("POST", "/pods", 400, raw).no_capacity


def test_a_capacity_400_from_the_fake_is_no_capacity_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [(400, CAPACITY_TEXTS[0])]
    caplog.set_level(logging.WARNING, logger=runpod_api.__name__)
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert e.value.no_capacity
    assert e.value.problem_detail == CAPACITY_TEXTS[0]
    assert CAPACITY_TEXTS[0] in caplog.text
    assert len(rp.requests) == 1


def test_every_400_on_create_is_logged_whole(caplog: pytest.LogCaptureFixture) -> None:
    long = "rule: " + "z" * 5000
    rp = FakeRunpod()
    rp.fail[("POST", rest_path("/pods"))] = [Problem(400, long, errors=["$.gpu: bad"])]
    caplog.set_level(logging.WARNING, logger=runpod_api.__name__)
    with pytest.raises(RunpodApiError) as e:
        rp.api().create_pod(body())
    assert not e.value.no_capacity
    assert long in caplog.text and "$.gpu: bad" in caplog.text
    assert len(str(e.value)) < 3000  # the message caps each field


# --- error messages ------------------------------------------------------------------


def test_error_message_is_built_from_the_problem_fields() -> None:
    raw = json.dumps(
        problem_body(
            409,
            "account GPU concurrency limit reached",
            errors=["a", "b"],
            code="GPU_CONCURRENCY_EXCEEDED",
        )
    )
    e = RunpodApiError("POST", "/pods", 409, raw)
    assert str(e).startswith("RunPod POST /pods failed (409): ")
    assert "account GPU concurrency limit reached" in str(e)
    assert "GPU_CONCURRENCY_EXCEEDED" in str(e) and "a; b" in str(e)
    assert (e.problem_detail, e.errors, e.code) == (
        "account GPU concurrency limit reached",
        ["a", "b"],
        "GPU_CONCURRENCY_EXCEEDED",
    )
    assert e.detail == raw


def test_error_fields_are_capped_at_2000_characters() -> None:
    raw = json.dumps(problem_body(400, "d" * 9000, errors=["e" * 9000], code="c" * 9000))
    message = str(RunpodApiError("POST", "/pods", 400, raw))
    assert message.count("d") <= 2000 + 20
    assert message.count("e") <= 2000 + 20
    assert "d" * 2000 in message and "d" * 2001 not in message


def test_a_non_problem_body_is_shown_raw() -> None:
    e = RunpodApiError("GET", "/pods", 404, '{"message":"Not Found"}')
    assert '{"message":"Not Found"}' in str(e)
    assert e.problem_detail is None


def test_the_key_is_redacted_from_problem_bodies() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        auth = request.headers["Authorization"]
        return problem(401, f"bad token {auth}", errors=[auth], code=auth)

    api = RunpodApi(SecretStr(FAKE_KEY), rest_url=REST, transport=httpx.MockTransport(echo))
    with pytest.raises(RunpodApiError) as e:
        api.get_pod("abcdef1")
    for text in (str(e.value), e.value.detail, repr(e.value.errors), str(e.value.code)):
        assert FAKE_KEY not in text
    assert "***" in str(e.value)


def test_a_graphql_validation_400_raises_with_its_message() -> None:
    rp = FakeRunpod()
    with pytest.raises(RunpodApiError) as e:
        rp.api().graphql("query { myself { id } }")
    assert e.value.status == 400
    assert "Cannot query field" in str(e.value)


def test_a_graphql_execution_error_raises() -> None:
    rp = FakeRunpod()
    rp.stock = ["error"]
    with pytest.raises(RunpodApiError, match="upstream timeout"):
        rp.api().gpu_stock(L40S)


# --- Retry-After (D11) ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "slept"),
    [
        ({"Retry-After": "12"}, 12.0),
        ({"Retry-After": "0"}, 0.0),
        ({"Retry-After": "120"}, 30.0),
        ({"Retry-After": "junk"}, 2.0),
        ({"Retry-After": "1.5"}, 2.0),
        ({"Retry-After": "-3"}, 2.0),
        ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 2.0),
        ({}, 2.0),
    ],
)
def test_retry_after_is_honoured_and_capped(header: dict[str, str], slept: float) -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    rp.fail[("GET", rest_path(f"/pods/{pod['id']}"))] = [Problem(429, "slow down", headers=header)]
    sleeps = Sleeps()
    assert fake_api(rp, sleeps).get_pod(pod["id"]) is not None
    assert sleeps == [slept]


def test_retry_after_also_applies_to_5xx_on_idempotent_calls() -> None:
    rp = FakeRunpod()
    rp.add_pod()
    rp.fail[("GET", rest_path("/pods"))] = [
        Problem(503, "busy", headers={"Retry-After": "5"}),
        Problem(502, "busy"),
    ]
    sleeps = Sleeps()
    assert len(fake_api(rp, sleeps).list_pods()) == 1
    assert sleeps == [5.0, 4.0]


def test_a_persistent_429_ends_as_a_hard_error() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [
        Problem(429, "hourly limit", headers={"Retry-After": "3600"})
    ] * 3
    sleeps = Sleeps()
    with pytest.raises(RunpodApiError) as e:
        fake_api(rp, sleeps).delete_pod(pod["id"])
    assert e.value.status == 429
    assert sleeps == [30.0, 30.0]
    assert pod["id"] in rp.pods


# --- terminate ----------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
def test_terminate_falls_back_to_graphql_on_401_and_403(status: int) -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    rp.rest_delete_status = status
    rp.api().terminate_pod(pod["id"])
    assert pod["id"] not in rp.pods
    (gq,) = rp.bodies("POST", "/graphql")
    assert gq["query"] == runpod_api.TERMINATE_MUTATION
    assert "podTerminate(input: {podId: $podId})" in gq["query"]
    assert gq["variables"] == {"podId": pod["id"]}


@pytest.mark.parametrize(
    "entry", [(404, ROUTE_MISS), (404, VOLUME_NOT_FOUND), 409, 500, (400, "nope")]
)
def test_terminate_reraises_other_rest_errors(entry: Any) -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [entry] * 3
    with pytest.raises(RunpodApiError):
        rp.api().terminate_pod(pod["id"])
    assert rp.bodies("POST", "/graphql") == []
    assert pod["id"] in rp.pods


def test_terminate_of_a_gone_pod_is_done() -> None:
    rp = FakeRunpod()
    rp.api().terminate_pod("nosuchpod1")
    assert rp.bodies("POST", "/graphql") == []
    assert [r.method for r in rp.requests] == ["DELETE"]


# --- ports (D4) -----------------------------------------------------------------------


def with_ports(*entries: Any) -> dict[str, Any]:
    return {"id": "abcdef1", "runtime": {"uptime": 3, "ports": list(entries)}}


def tcp(private: int, public: Any = 28813, ip: Any = "203.0.113.7", **kw: Any) -> dict[str, Any]:
    entry = {"private": private, "public": public, "type": "tcp", "ip": ip}
    entry.update(kw)
    return entry


@pytest.mark.parametrize(
    ("pod", "expected"),
    [
        (with_ports(tcp(22)), ("203.0.113.7", 28813)),
        (with_ports(tcp(22, type="TCP")), ("203.0.113.7", 28813)),
        (with_ports(tcp(22, ip="2001:db8::7")), ("2001:db8::7", 28813)),
        (with_ports(tcp(8443, 30001), tcp(22)), ("203.0.113.7", 28813)),
        (with_ports(tcp(22, type="http"), tcp(22, 40000)), ("203.0.113.7", 40000)),
        (with_ports(tcp(22, public=None), tcp(22, 40001)), ("203.0.113.7", 40001)),
        (with_ports(tcp(22, type="http")), None),
        (with_ports(tcp(22, public=None)), None),
        (with_ports(tcp(22, public="28813")), None),
        (with_ports(tcp(22, public=True)), None),
        (with_ports(tcp(22, ip=None)), None),
        (with_ports(tcp(23)), None),
        (with_ports({"private": 22, "public": 28813, "ip": "203.0.113.7"}), None),
        (with_ports({"private": 22, "type": "tcp", "ip": "203.0.113.7"}), None),
        (with_ports({"public": 28813, "type": "tcp", "ip": "203.0.113.7"}), None),
        (with_ports({"private": 22, "public": 28813, "type": "tcp"}), None),
        (with_ports("22/tcp"), None),
        (with_ports(), None),
        ({"id": "abcdef1", "runtime": None}, None),
        ({"id": "abcdef1", "runtime": {"ports": None}}, None),
        ({"id": "abcdef1"}, None),
        # v1 fields are not read any more.
        ({"publicIp": "203.0.113.7", "portMappings": {"22": 28813}}, None),
    ],
)
def test_public_ssh_reads_runtime_ports(pod: dict[str, Any], expected: Any) -> None:
    assert public_ssh(pod) == expected


def test_ssh_direct_is_not_read() -> None:
    pod = {
        "id": "abcdef1",
        "runtime": {"ports": []},
        "ssh": {"direct": {"host": "203.0.113.7", "port": 28813}},
    }
    assert public_ssh(pod) is None


def test_a_hostname_where_an_ip_belongs_is_an_error() -> None:
    with pytest.raises(RunpodApiError, match="not an IP"):
        public_ssh(with_ports(tcp(22, ip="pod.example.runpod.net")))
    with pytest.raises(RunpodApiError):
        public_port(with_ports(tcp(8443, ip="")), 8443)


def test_two_ports_on_the_same_ip() -> None:
    pod = with_ports(tcp(22, 28813), tcp(8443, 30011))
    assert public_port(pod, 22) == ("203.0.113.7", 28813)
    assert public_port(pod, 8443) == ("203.0.113.7", 30011)
    assert public_port(pod, 9000) is None


def test_ports_from_the_fake_appear_only_on_get_by_id() -> None:
    rp = FakeRunpod(gets_before_ssh=1)
    pod = rp.add_pod(ports=["22/tcp", "8443/tcp"])
    api = rp.api()
    (listed,) = api.list_pods()
    assert public_ssh(listed) is None
    first = api.get_pod(pod["id"])
    assert first is not None and public_ssh(first) is None
    second = api.get_pod(pod["id"])
    assert second is not None
    ssh = public_ssh(second)
    proxy = public_port(second, 8443)
    assert ssh is not None and proxy is not None
    assert ssh[0] == proxy[0]


# --- ids (D8) and the CUDA floor (D1) -------------------------------------------------


@pytest.mark.parametrize(
    "good",
    ["9dhapj2120z6su", "7h9k2m4n6p", "pod_abc123", "clz1x9k4a0000qw3h8s7d2f1g", "a" * 64],
)
def test_pod_ids_that_fit(good: str) -> None:
    assert check_pod_id(good) == good


@pytest.mark.parametrize(
    "bad",
    [
        "../x",
        "a/b",
        "abcdef/ghi",
        "A1B2C3",
        "ab",
        "abcde",
        "x%2f",
        "x%2fabcdef",
        "abc.def",
        "abc def",
        "abcdef?x",
        "abcdef#x",
        "_abcdef",
        "abc-def",
        "",
        "a" * 65,
        "abcdef\n",
    ],
)
def test_pod_ids_that_could_change_a_path_are_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        check_pod_id(bad)


def test_bad_ids_are_refused_before_any_request() -> None:
    rp = FakeRunpod()
    api = rp.api()
    for call in (api.get_pod, api.delete_pod, api.terminate_pod, api.cancel_queued_pod):
        with pytest.raises(ValueError):
            call("../pods")
    assert rp.requests == []


@pytest.mark.parametrize(
    ("versions", "floor"),
    [
        (["13.0"], "13.0"),
        (["13.0", "12.8"], "12.8"),
        (["12.10", "12.9"], "12.9"),
        (["12.9", "12.10", "13.0"], "12.9"),
        (("12.4",), "12.4"),
    ],
)
def test_cuda_floor_is_the_lowest_version_numerically(versions: Any, floor: str) -> None:
    assert cuda_floor(versions) == floor


@pytest.mark.parametrize("bad", [[], ["13"], ["13.0.1"], ["v13.0"], ["13.x"], [""]])
def test_cuda_floor_refuses_bad_input(bad: list[str]) -> None:
    with pytest.raises(ValueError):
        cuda_floor(bad)


# --- listing records -------------------------------------------------------------------


def test_list_pods_returns_the_listed_records() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod()
    (listed,) = rp.api().list_pods()
    assert listed["id"] == pod["id"]
    assert listed["status"] == "RUNNING"
    assert listed["runtime"] is None
