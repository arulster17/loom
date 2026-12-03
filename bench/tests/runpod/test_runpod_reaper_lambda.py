"""The scheduled RunPod reaper Lambda against FakeRunpod (through its stdlib transport).

FakeRunpod speaks REST v2 (docs/runpod-v2-migration-spec.md): wrapped, paginated
listings, `status`, `mounts`, problem+json errors. Paths are built with `rest_path`, never
spelled with a version. The v2-only rules (pagination, queued pods, clusters, mounts, the
per-endpoint 404 rule, volume 409) are in test_runpod_reaper_lambda_v2.py."""

import ast
import http.server
import json
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest

from loom_bench.providers import runpod_reaper_lambda as rl
from loom_bench.providers.runpod_reaper_lambda import (
    RunpodError,
    RunpodRest,
    UnsafeToReap,
    lambda_handler,
    pod_name_re,
    select,
    sweep,
    urllib_transport,
    volume_name,
)

from .conftest import BUCKET, REGION
from .fakes import FAKE_KEY, REST, FakeRunpod, rest_path

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
PAST = int((NOW - timedelta(minutes=5)).timestamp())
FUTURE = int((NOW + timedelta(hours=2)).timestamp())
PREFIX = "loom-bench"
ANCIENT = "2026-01-01T00:00:00Z"

Override = Callable[[str, str], tuple[int, bytes] | None]


def transport(rp: FakeRunpod, override: Override | None = None) -> rl.Transport:
    """The Lambda's transport, served by FakeRunpod; `override(method, path)` may answer
    first with a raw (status, body)."""

    def send(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        assert headers["Authorization"] == f"Bearer {FAKE_KEY}"
        request = httpx.Request(method, url, headers=dict(headers))
        if override is not None:
            raw = override(method, request.url.path)
            if raw is not None:
                rp.requests.append(request)
                return raw
        resp = rp.handle(request)
        return resp.status_code, resp.content

    return send


def api(rp: FakeRunpod, override: Override | None = None) -> RunpodRest:
    return RunpodRest(FAKE_KEY, rest_url=REST, transport=transport(rp, override))


def name(ttl: int, nonce: str = "a1b2c3", experiment: str = "0123abcd") -> str:
    return f"{PREFIX}-{experiment}-{ttl}-{nonce}"


def loom_env(ttl: int | None) -> dict[str, str]:
    env = {"LOOM_MANAGED": "true", "LOOM_EXPERIMENT": "0123abcd-x", "LOOM_OWNER": "arul"}
    if ttl is not None:
        env["LOOM_TTL"] = str(ttl)
    return env


def loom_pod(rp: FakeRunpod, ttl: int, nonce: str, **kw: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"name": name(ttl, nonce), "env": loom_env(ttl)}
    return rp.add_pod(**{**fields, **kw})


def deletes(rp: FakeRunpod) -> list[str]:
    return [r.url.path for r in rp.requests if r.method == "DELETE"]


def test_deletes_sees_a_live_delete() -> None:
    """The positive sibling of every `deletes(rp) == []` below (spec §7.3)."""
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == [rest_path(f"/pods/{pod['id']}")]


def reaped_ids(result: dict[str, Any]) -> set[str]:
    return {r["id"] for r in result["reaped"]}


# --- which pods ----------------------------------------------------------------------


def test_expired_loom_pod_is_reaped_and_unexpired_kept() -> None:
    rp = FakeRunpod()
    expired = loom_pod(rp, PAST, "aaaaaa")
    no_env_ttl = loom_pod(rp, PAST, "bbbbbb", env=loom_env(None))  # TTL from the name
    exited = loom_pod(rp, PAST, "cccccc", status="EXITED")
    errored = loom_pod(rp, PAST, "999999", status="ERROR")  # v2: ERROR is reapable
    live = loom_pod(rp, FUTURE, "dddddd")
    live_exited = loom_pod(rp, FUTURE, "eeeeee", status="EXITED")
    live_errored = loom_pod(rp, FUTURE, "888888", status="ERROR")
    gone = loom_pod(rp, PAST, "ffffff", status="TERMINATED")

    result = sweep(api(rp), NOW, prefix=PREFIX)

    assert reaped_ids(result) == {expired["id"], no_env_ttl["id"], exited["id"], errored["id"]}
    assert result["failed"] == [] and result["dry_run"] is False
    assert result["kept"] == 3
    assert set(rp.pods) == {live["id"], live_exited["id"], live_errored["id"], gone["id"]}
    assert {r["name"] for r in result["reaped"]} == {
        expired["name"],
        no_env_ttl["name"],
        exited["name"],
        errored["name"],
    }
    assert {r["ttl"] for r in result["reaped"]} == {datetime.fromtimestamp(PAST, UTC).isoformat()}


def test_pods_that_are_not_loom_managed_are_never_touched() -> None:
    rp = FakeRunpod()
    rp.check_responses = False  # one env value below is not a string, on purpose
    reapable = loom_pod(rp, PAST, "aaaaaa")
    foreign = [
        # The user's other project, however old and whatever its env says.
        rp.add_pod(name="my-other-project", env={}, createdAt=ANCIENT),
        rp.add_pod(name="other-1", env=loom_env(PAST), createdAt=ANCIENT),
        rp.add_pod(name=f"x-{name(PAST, 'bbbbbb')}", env=loom_env(PAST)),
        # Loom's prefix but not the runner's exact name format.
        rp.add_pod(name=f"{PREFIX}-x", env=loom_env(PAST), createdAt=ANCIENT),
        rp.add_pod(name=f"{PREFIX}mark-0123abcd-{PAST}-cccccc", env=loom_env(PAST)),
        rp.add_pod(name=f"{PREFIX}-0123abcd-{PAST}-dddddd-x", env=loom_env(PAST)),
        rp.add_pod(name=f"{PREFIX}-0123abcd-{PAST}-DDDDDD", env=loom_env(PAST)),
        rp.add_pod(name=name(PAST, "eeeeee").upper(), env=loom_env(PAST)),
        # The exact format, but not marked managed.
        rp.add_pod(name=name(PAST, "ffffff"), env={}),
        rp.add_pod(name=name(PAST, "111111"), env={"LOOM_MANAGED": "false"}),
        rp.add_pod(name=name(PAST, "222222"), env={"LOOM_MANAGED": "TRUE"}),
        # Managed, but the env TTL disagrees with the name: ambiguous, kept.
        rp.add_pod(name=name(PAST, "333333"), env=loom_env(FUTURE)),
        rp.add_pod(name=name(PAST, "444444"), env={**loom_env(None), "LOOM_TTL": PAST}),
        # A volume-style name on a pod.
        rp.add_pod(name=f"{PREFIX}-vol-0123abcd-{PAST}-555555", env=loom_env(PAST)),
    ]

    result = sweep(api(rp), NOW, prefix=PREFIX)

    assert reaped_ids(result) == {reapable["id"]}
    assert deletes(rp) == [rest_path(f"/pods/{reapable['id']}")]
    assert all(p["id"] in rp.pods for p in foreign)


def test_a_custom_prefix_matches_only_its_own_pods() -> None:
    rp = FakeRunpod()
    default = loom_pod(rp, PAST, "aaaaaa")
    custom = rp.add_pod(name=f"loom-ci-0123abcd-{PAST}-bbbbbb", env=loom_env(PAST))
    assert reaped_ids(sweep(api(rp), NOW, prefix="loom-ci")) == {custom["id"]}
    assert default["id"] in rp.pods


@pytest.mark.parametrize("prefix", ["", "-", "Loom", "a/b", "loom.*", "x" * 65])
def test_unsafe_prefixes_are_refused(prefix: str) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    with pytest.raises(ValueError, match="prefix"):
        sweep(api(rp), NOW, prefix=prefix)
    assert deletes(rp) == []


async def test_pods_the_provider_creates_match_and_expire_at_their_ttl(tmp_path: Path) -> None:
    """Contract with RunpodProvider: the name and env it sets are what the reaper reads."""
    from moto import mock_aws

    from .test_runpod_provider import provider, request

    rp = FakeRunpod(gets_before_ssh=0)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        host = await provider(rp, s3, tmp_path).provision(request())
    (pod,) = rp.pods.values()
    assert pod_name_re(PREFIX).match(pod["name"])

    # What the reaper reads is the v2 listing of that pod, not the stored record.
    listed, pages = api(rp).list_pods()
    assert pages == 1 and [p["id"] for p in listed] == [host.host_id]
    before = host.ttl_at - timedelta(seconds=1)
    after = host.ttl_at + timedelta(seconds=1)
    assert select(listed, [], before, prefix=PREFIX) == ([], 1)
    targets, _ = select(listed, [], after, prefix=PREFIX)
    assert [t.id for t in targets] == [host.host_id]


# --- network volumes -------------------------------------------------------------------


def test_expired_loom_volumes_are_deleted_and_nothing_else() -> None:
    rp = FakeRunpod()
    ttl_past = datetime.fromtimestamp(PAST, UTC)
    expired = rp.add_volume(name=volume_name(PREFIX, "0123abcd-e", ttl_past, "aaaaaa"))
    fresh = rp.add_volume(
        name=volume_name(PREFIX, "0123abcd", datetime.fromtimestamp(FUTURE, UTC), "bbbbbb")
    )
    attached = rp.add_volume(name=volume_name(PREFIX, "0123abcd", ttl_past, "cccccc"))
    nested = rp.add_volume(name=volume_name(PREFIX, "0123abcd", ttl_past, "dddddd"))
    rp.add_pod(name="someone-else", env={}, mounts=network_mounts(attached["id"]))
    rp.add_pod(
        name="someone-else-2",
        env={},
        mounts={"global": [{"volumeId": "gsbother0001"}], **network_mounts(nested["id"])},
    )
    foreign = [
        rp.add_volume(name="my-other-project-weights"),
        rp.add_volume(name=f"{PREFIX}-cache"),
        rp.add_volume(name=name(PAST, "eeeeee")),  # a pod-style name on a volume
        rp.add_volume(name=f"{PREFIX}-vol-0123abcd-{PAST}-ffffff-old"),
    ]

    result = sweep(api(rp), NOW, prefix=PREFIX)

    assert result["reaped"] == [
        {
            "kind": "volume",
            "id": expired["id"],
            "name": expired["name"],
            "ttl": ttl_past.isoformat(),
        }
    ]
    assert deletes(rp) == [rest_path(f"/network-volumes/{expired['id']}")]
    assert set(rp.volumes) == {fresh["id"], attached["id"], nested["id"]} | {
        v["id"] for v in foreign
    }


def test_volume_name_round_trips_and_refuses_bad_parts() -> None:
    ttl = datetime.fromtimestamp(FUTURE, UTC)
    assert volume_name(PREFIX, "0123abcd-long", ttl, "a1b2c3") == (
        f"{PREFIX}-vol-0123abcd-{FUTURE}-a1b2c3"
    )
    with pytest.raises(ValueError):
        volume_name(PREFIX, "0123abcd", ttl, "NOTHEX")
    with pytest.raises(ValueError):
        volume_name(PREFIX, "/etc", ttl, "a1b2c3")


# --- fail closed --------------------------------------------------------------------------


def raw_json(value: Any) -> tuple[int, bytes]:
    return 200, json.dumps(value).encode()


def page(key: str, items: list[Any], *, more: bool = False, cursor: str | None = None) -> Any:
    """One v2 list page (`pods`, `networkVolumes` or `queuedPods`)."""
    return {key: items, "pagination": {"hasNextPage": more, "nextCursor": cursor}}


def network_mounts(*volume_ids: str) -> dict[str, Any]:
    return {"network": [{"volumeId": v, "path": f"/mnt/{v}"} for v in volume_ids]}


def bad_pod(**fields: Any) -> dict[str, Any]:
    """A listed pod that is well formed unless `fields` say otherwise."""
    return {
        "id": "fakepod000099",
        "name": name(PAST, "999999"),
        "status": "RUNNING",
        "env": loom_env(PAST),
        "mounts": {},
        **fields,
    }


# Pod listings that must reap nothing. Each list-valued case arrives in a v2 envelope next
# to the real, reapable pod, so a check that skipped the bad element would still reap.
MALFORMED_PODS: dict[str, tuple[int, bytes] | list[Any]] = {
    "v1 bare list": (0, b"v1"),  # filled in below: the real pod, unwrapped as v1 sent it
    "null": raw_json(None),
    "empty body": (200, b""),
    "not json": (200, b"<html>maintenance</html>"),
    "string element": ["fakepod000001"],
    "element without name": [{"id": "fakepod000009", "mounts": {}}],
    "element without id": [{"name": "x", "mounts": {}}],
    "element with null name": [{"id": "fakepod000009", "name": None, "mounts": {}}],
    "element with numeric id": [{"id": 9, "name": "x", "mounts": {}}],
    "loom pod without env": [bad_pod(env=None)],
    "loom pod with env list": [bad_pod(env=["LOOM_MANAGED=true"])],
    "loom pod with odd id": [bad_pod(id="../pods")],
    "loom pod with upper-case id": [bad_pod(id="FAKEPOD00009")],
    "foreign pod without mounts": [{"id": "fakepod000009", "name": "other", "env": {}}],
    "foreign pod with null mounts": [{"id": "fakepod000009", "name": "x", "mounts": None}],
    "loom pod with a cluster block": [bad_pod(cluster={"id": "cluster_abc123", "rank": 0})],
}


@pytest.mark.parametrize("case", MALFORMED_PODS, ids=MALFORMED_PODS.keys())
def test_a_malformed_pod_listing_reaps_nothing(case: str) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    rp.add_volume(name=volume_name(PREFIX, "0123abcd", datetime.fromtimestamp(PAST, UTC), "bbbbbb"))
    real = [dict(p, runtime=None) for p in rp.pods.values()]
    bad = MALFORMED_PODS[case]
    if case == "v1 bare list":
        raw = raw_json(real)
    elif isinstance(bad, list):
        raw = raw_json(page("pods", [*real, *bad]))
    else:
        raw = bad

    def override(method: str, path: str) -> tuple[int, bytes] | None:
        return raw if (method, path) == ("GET", rest_path("/pods")) else None

    with pytest.raises((UnsafeToReap, RunpodError)):
        sweep(api(rp, override), NOW, prefix=PREFIX)
    assert deletes(rp) == []


def test_the_malformed_pod_cases_reap_when_well_formed() -> None:
    """Control for the table above: the same fleet served as a good v2 page is reaped."""
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    real = [dict(p, runtime=None) for p in rp.pods.values()]

    def override(method: str, path: str) -> tuple[int, bytes] | None:
        if (method, path) == ("GET", rest_path("/pods")):
            return raw_json(page("pods", real))
        return None

    assert reaped_ids(sweep(api(rp, override), NOW, prefix=PREFIX)) == {pod["id"]}


MALFORMED_VOLUMES: dict[str, tuple[int, bytes]] = {
    "v1 bare list": raw_json([]),
    "v1 key": raw_json({"volumes": [], "pagination": {"hasNextPage": False, "nextCursor": None}}),
    "no pagination": raw_json({"networkVolumes": []}),
    "element without name": raw_json(page("networkVolumes", [{"id": "fakevol000009"}])),
    "loom volume with odd id": raw_json(
        page("networkVolumes", [{"id": "x/y", "name": f"{PREFIX}-vol-0123abcd-{PAST}-999999"}])
    ),
}


@pytest.mark.parametrize("raw", MALFORMED_VOLUMES.values(), ids=MALFORMED_VOLUMES.keys())
def test_a_malformed_volume_listing_reaps_no_pods_either(raw: tuple[int, bytes]) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")

    def override(method: str, path: str) -> tuple[int, bytes] | None:
        return raw if (method, path) == ("GET", rest_path("/network-volumes")) else None

    with pytest.raises(UnsafeToReap):
        sweep(api(rp, override), NOW, prefix=PREFIX)
    assert deletes(rp) == []


MALFORMED_QUEUED: dict[str, tuple[int, bytes]] = {
    "v1-style bare list": raw_json([]),
    "no pagination": raw_json({"queuedPods": []}),
    "element without name": raw_json(
        page("queuedPods", [{"id": "clzqueued0000009", "status": "QUEUED"}])
    ),
    "loom queued pod with odd id": raw_json(
        page("queuedPods", [{"id": "q/1", "name": name(FUTURE, "999999"), "status": "QUEUED"}])
    ),
}


@pytest.mark.parametrize("raw", MALFORMED_QUEUED.values(), ids=MALFORMED_QUEUED.keys())
def test_a_malformed_queued_listing_reaps_no_pods_either(raw: tuple[int, bytes]) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")

    def override(method: str, path: str) -> tuple[int, bytes] | None:
        return raw if (method, path) == ("GET", rest_path("/queued-pods")) else None

    with pytest.raises(UnsafeToReap):
        sweep(api(rp, override), NOW, prefix=PREFIX)
    assert deletes(rp) == []


def test_more_targets_than_the_breaker_allows_reaps_nothing() -> None:
    rp = FakeRunpod()
    for i in range(4):
        loom_pod(rp, PAST, f"aaaaa{i}")
    with pytest.raises(UnsafeToReap, match="max_per_run=3"):
        sweep(api(rp), NOW, prefix=PREFIX, max_per_run=3)
    assert deletes(rp) == []
    assert len(sweep(api(rp), NOW, prefix=PREFIX, max_per_run=4)["reaped"]) == 4


def test_select_refuses_a_naive_now() -> None:
    with pytest.raises(ValueError, match="timezone"):
        select([], [], datetime(2026, 10, 10), prefix=PREFIX)


# --- dry run --------------------------------------------------------------------------------


def test_dry_run_lists_what_it_would_reap_and_deletes_nothing() -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    vol = rp.add_volume(
        name=volume_name(PREFIX, "0123abcd", datetime.fromtimestamp(PAST, UTC), "bbbbbb")
    )
    queued = rp.add_queued_pod(name=name(FUTURE, "cccccc"))
    result = sweep(api(rp), NOW, prefix=PREFIX, dry_run=True)
    assert result["dry_run"] is True
    assert reaped_ids(result) == {pod["id"], vol["id"], queued["id"]}
    assert [q["id"] for q in result["queued"]] == [queued["id"]]
    assert {r.method for r in rp.requests} == {"GET"}
    assert pod["id"] in rp.pods and vol["id"] in rp.volumes
    assert rp.queued[queued["id"]]["status"] == "QUEUED"
    # The same fleet, live: every kind is acted on (the positive sibling).
    live = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(live) == {pod["id"], vol["id"], queued["id"]}
    assert {r.method for r in rp.requests} == {"GET", "DELETE"}


# --- API errors -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "route, status",
    [
        ("/pods", 500),
        ("/pods", 401),
        ("/pods", 413),  # response too large: never retried with a smaller limit
        ("/network-volumes", 503),
        ("/queued-pods", 403),
    ],
)
def test_a_failed_listing_reaps_nothing(route: str, status: int) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("GET", rest_path(route))] = [status]
    with pytest.raises(RunpodError, match=str(status)):
        sweep(api(rp), NOW, prefix=PREFIX)
    assert deletes(rp) == []


def test_transport_errors_reap_nothing_and_never_show_the_key() -> None:
    def broken(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        raise TimeoutError(f"timed out sending {headers['Authorization']}")

    with pytest.raises(RunpodError) as e:
        sweep(RunpodRest(FAKE_KEY, rest_url=REST, transport=broken), NOW, prefix=PREFIX)
    assert FAKE_KEY not in str(e.value) and "***" in str(e.value)


def test_error_bodies_are_redacted() -> None:
    rp = FakeRunpod()

    def override(method: str, path: str) -> tuple[int, bytes] | None:
        return 403, f"bad key {FAKE_KEY}".encode()

    with pytest.raises(RunpodError) as e:
        sweep(api(rp, override), NOW, prefix=PREFIX)
    assert FAKE_KEY not in str(e.value)


def test_one_failed_delete_does_not_stop_the_rest() -> None:
    rp = FakeRunpod()
    first = loom_pod(rp, PAST, "aaaaaa")
    second = loom_pod(rp, PAST, "bbbbbb")
    rp.fail[("DELETE", rest_path(f"/pods/{first['id']}"))] = [500]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {second["id"]}
    assert [f["id"] for f in result["failed"]] == [first["id"]]
    assert first["id"] in rp.pods


def test_a_pod_already_gone_counts_as_reaped() -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [(404, "pod not found")]
    result = sweep(api(rp), NOW, prefix=PREFIX)
    assert reaped_ids(result) == {pod["id"]} and result["failed"] == []


def test_redirects_are_not_followed() -> None:
    """A redirect would carry the Authorization header to another host."""
    seen: list[tuple[str, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v2"
        client = RunpodRest(FAKE_KEY, rest_url=url, transport=urllib_transport, timeout_s=5)
        with pytest.raises(RunpodError, match="302"):
            client.list_pods()
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("/v2/pods?includeClusterPods=true&limit=1000", f"Bearer {FAKE_KEY}")]


# --- the Lambda handler --------------------------------------------------------------------


@pytest.fixture
def handler_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    from moto import mock_aws

    with mock_aws():
        sm = boto3.client("secretsmanager", region_name=REGION)
        arn = sm.create_secret(Name="loom/runpod-reaper-api-key", SecretString=FAKE_KEY + "\n")[
            "ARN"
        ]
        monkeypatch.setenv("LOOM_RUNPOD_KEY_SECRET_ID", arn)
        for var in (
            "LOOM_RUNPOD_REAPER_DRY_RUN",
            "LOOM_RUNPOD_REAPER_PREFIX",
            "LOOM_RUNPOD_REAPER_MAX_PER_RUN",
        ):
            monkeypatch.delenv(var, raising=False)
        yield arn


def run_handler(rp: FakeRunpod, event: dict[str, Any] | None) -> dict[str, Any]:
    send = transport(rp)

    def to_fake(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        return send(method, url.replace(rl.REST_URL, REST), headers, timeout_s)

    return lambda_handler(event, None, transport=to_fake)


def test_handler_defaults_to_dry_run(handler_env: str) -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    result = run_handler(rp, None)
    assert result["dry_run"] is True and reaped_ids(result) == {pod["id"]}
    assert pod["id"] in rp.pods


def test_handler_reaps_when_live_and_an_invoke_can_only_ask_for_a_dry_run(
    handler_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "true")
    assert run_handler(rp, {"dry_run": False})["dry_run"] is True
    assert run_handler(rp, {"dry_run": "false"})["dry_run"] is True
    assert pod["id"] in rp.pods

    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "false")
    assert run_handler(rp, {"dry_run": True})["dry_run"] is True
    assert pod["id"] in rp.pods
    result = run_handler(rp, {})
    assert result["dry_run"] is False and reaped_ids(result) == {pod["id"]}
    assert pod["id"] not in rp.pods


def test_handler_takes_prefix_and_breaker_from_env(
    handler_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    loom_pod(rp, PAST, "bbbbbb")
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_MAX_PER_RUN", "1")
    with pytest.raises(UnsafeToReap):
        run_handler(rp, {})
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_MAX_PER_RUN", "10")
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_PREFIX", "loom-other")
    assert run_handler(rp, {})["reaped"] == []
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_PREFIX", "")
    with pytest.raises(ValueError, match="prefix"):
        run_handler(rp, {})


def test_handler_raises_when_a_delete_failed(
    handler_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rp = FakeRunpod()
    pod = loom_pod(rp, PAST, "aaaaaa")
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [500]
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "false")
    with pytest.raises(RuntimeError, match="failed to reap 1"):
        run_handler(rp, {})


def test_handler_without_a_secret_value_reaps_nothing(
    handler_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Terraform creates the secret empty; until the key is put, runs fail and reap nothing."""
    boto3.client("secretsmanager", region_name=REGION).create_secret(Name="loom/empty")
    monkeypatch.setenv("LOOM_RUNPOD_KEY_SECRET_ID", "loom/empty")
    rp = FakeRunpod()
    loom_pod(rp, PAST, "aaaaaa")
    with pytest.raises(Exception, match=r"AWSCURRENT|ResourceNotFound|holds no"):
        run_handler(rp, {})
    assert rp.requests == []


def test_module_imports_only_stdlib_and_boto3() -> None:
    tree = ast.parse(Path(rl.__file__).read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    stdlib = {"__future__", "json", "logging", "os", "re", "urllib", "collections"}
    assert names <= stdlib | {"dataclasses", "datetime", "typing", "boto3"}
