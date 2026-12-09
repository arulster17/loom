"""`m4_pod_ops`, the script `loom-m4-acceptance` pipes into the poolmgr container
(docs/phase1-m4-spec.md §3's fallback, §4 C0, §7 "Secrets"), run here as the container
runs it (`python -` with `M4_DATA` in the program text) against fakes: `list-pods` and
`terminate` through the real `RunpodApi` served by `FakeRunpod` (bench's in-memory RunPod,
REST v2, behind `httpx.MockTransport`; docs/runpod-v2-migration-spec.md D6, §6.2), and
`lease-check` against a fake boto3. No network, no RunPod, no AWS; the key never reaches
stdout.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from loom_bench.providers import runpod_api
from loom_bench.providers.runpod_fake import (
    CLUSTER_CONFLICT,
    FAKE_KEY,
    GRAPHQL,
    GRAPHQL_PATH,
    REST,
    ROUTE_MISS,
    FakeRunpod,
    problem,
    rest_path,
)
from loom_devstack.m4_session import with_data

SOURCE = (Path(__file__).parents[1] / "src/loom_devstack/m4_pod_ops.py").read_text(encoding="utf-8")
WRITER = "arn:aws:iam::123456789012:user/loom-poolmgr-lease-writer"
CREDS = "/run/loom/secrets/poolmgr/aws-credentials"


def run_ops(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    data: Any = None,
) -> str:
    """The piped program, executed in this interpreter as `python - <argv>`."""
    monkeypatch.setattr(sys, "argv", ["-", *argv])
    program = with_data(SOURCE, data)
    capsys.readouterr()
    exec(compile(program, "<m4_pod_ops>", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out


@pytest.fixture
def runpod(monkeypatch: pytest.MonkeyPatch) -> FakeRunpod:
    """`RunpodApi` as `m4_pod_ops._api()` builds it (the key from `RUNPOD_API_KEY`), wired
    to a `FakeRunpod`."""
    fake = FakeRunpod()
    real = runpod_api.RunpodApi
    seen: dict[str, Any] = {}

    def api(key: Any, **kw: Any) -> runpod_api.RunpodApi:
        seen["key"] = key.get_secret_value()
        seen["user_agent"] = kw.get("user_agent")
        return real(
            key,
            rest_url=REST,
            graphql_url=GRAPHQL,
            transport=httpx.MockTransport(fake.handle),
            sleep=lambda s: None,
            **kw,
        )

    monkeypatch.setattr(runpod_api, "RunpodApi", api)
    monkeypatch.setenv("RUNPOD_API_KEY", FAKE_KEY)
    fake.seen = seen  # type: ignore[attr-defined]
    return fake


def test_list_pods_prints_ids_names_and_status_only(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """v2 pods carry `status` (no `desiredStatus`): the script prints it under the key
    `desiredStatus`, which the driver and the M4 reports keep (spec D6). v2 lists newest
    first; nothing is filtered (TERMINATED, EXITED and ERROR pods included)."""
    a = runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123", status="RUNNING")
    b = runpod.add_pod(name="loom-serve-qwen3-8b-1764590100-def456", status="TERMINATED")
    c = runpod.add_pod(name="someone-else", status="EXITED")
    d = runpod.add_pod(name="loom-serve-llama-70b-1764590200-0a1b2c", status="ERROR")
    out = run_ops(monkeypatch, capsys, ["list-pods"])
    assert json.loads(out) == [
        {"id": d["id"], "name": d["name"], "desiredStatus": "ERROR"},
        {"id": c["id"], "name": c["name"], "desiredStatus": "EXITED"},
        {"id": b["id"], "name": b["name"], "desiredStatus": "TERMINATED"},
        {"id": a["id"], "name": a["name"], "desiredStatus": "RUNNING"},
    ]
    assert FAKE_KEY not in out
    assert runpod.seen == {"key": FAKE_KEY, "user_agent": "loom-m4-acceptance"}  # type: ignore[attr-defined]
    (req,) = runpod.requests
    assert req.method == "GET" and req.url.path == rest_path("/pods")
    assert dict(req.url.params) == {"includeClusterPods": "true", "limit": "1000"}
    assert runpod.contract_errors == []


def test_list_pods_follows_every_page(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A listing over several pages prints every pod (C0, C15 and C18 read the whole
    account): the client follows `nextCursor` until `hasNextPage` is false."""
    runpod.page_size = 2
    pods = [runpod.add_pod(name=f"loom-serve-qwen3-8b-17645900{n}0-abc12{n}") for n in range(5)]
    out = run_ops(monkeypatch, capsys, ["list-pods"])
    assert [p["id"] for p in json.loads(out)] == [p["id"] for p in reversed(pods)]
    assert all(p["desiredStatus"] == "RUNNING" for p in json.loads(out))
    assert [(r.method, r.url.path) for r in runpod.requests] == [("GET", rest_path("/pods"))] * 3
    cursors = [r.url.params.get("cursor") for r in runpod.requests]
    assert cursors[0] is None and all(cursors[1:])
    assert all(r.url.params["includeClusterPods"] == "true" for r in runpod.requests)


def test_list_pods_prints_nothing_when_a_page_fails(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed later page fails the command (the driver records the error): never a
    partial list, which C18 would read as "these are all the pods"."""
    runpod.page_size = 1
    runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123")
    runpod.add_pod(name="loom-serve-qwen3-8b-1764590100-def456")
    respond = runpod.respond

    def stale_cursor(request: httpx.Request) -> httpx.Response:
        if "cursor" in request.url.params:
            runpod.requests.append(request)
            return problem(422, "Invalid pagination cursor")
        return respond(request)

    runpod.respond = stale_cursor  # type: ignore[method-assign]
    with pytest.raises(runpod_api.RunpodApiError, match="Invalid pagination cursor"):
        run_ops(monkeypatch, capsys, ["list-pods"])
    assert capsys.readouterr().out == ""
    assert len(runpod.requests) == 2


def test_terminate_deletes_the_pod_through_runpod_api(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pod = runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123", status="RUNNING")
    out = run_ops(monkeypatch, capsys, ["terminate", pod["id"]])
    assert json.loads(out) == {"terminated": pod["id"]}
    assert pod["id"] not in runpod.pods
    assert [(r.method, r.url.path) for r in runpod.requests] == [
        ("DELETE", rest_path(f"/pods/{pod['id']}"))
    ]
    # Terminating a pod that is already gone is fine (the fallback may race the manager):
    # v2 answers 404 `pod not found`.
    assert json.loads(run_ops(monkeypatch, capsys, ["terminate", pod["id"]])) == {
        "terminated": pod["id"]
    }
    assert [(r.method, r.url.path) for r in runpod.requests] == [
        ("DELETE", rest_path(f"/pods/{pod['id']}"))
    ] * 2


def test_terminate_falls_back_to_graphql_when_rest_refuses_the_key(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pod = runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123")
    runpod.rest_delete_status = 403
    out = run_ops(monkeypatch, capsys, ["terminate", pod["id"]])
    assert json.loads(out) == {"terminated": pod["id"]}
    assert pod["id"] not in runpod.pods
    assert [(r.method, r.url.path) for r in runpod.requests] == [
        ("DELETE", rest_path(f"/pods/{pod['id']}")),
        ("POST", GRAPHQL_PATH),
    ]
    assert "podTerminate" in runpod.bodies("POST", GRAPHQL_PATH)[0]["query"]


@pytest.mark.parametrize("why", ["route-miss", "cluster"])
def test_terminate_fails_when_the_pod_is_not_gone(
    runpod: FakeRunpod,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    why: str,
) -> None:
    """Only the pod endpoint's own 404 (`pod not found`) means "already gone": a route
    miss (a wrong base URL) or a 409 (a cluster member) fails the command, so the driver
    records it instead of reporting a terminate that did not happen."""
    if why == "cluster":
        pod = runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123", cluster={"id": "c1"})
        said = CLUSTER_CONFLICT
    else:
        pod = runpod.add_pod(name="loom-serve-qwen3-8b-1764590000-abc123")
        runpod.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [(404, ROUTE_MISS)]
        said = ROUTE_MISS
    with pytest.raises(runpod_api.RunpodApiError, match=said):
        run_ops(monkeypatch, capsys, ["terminate", pod["id"]])
    assert capsys.readouterr().out == ""
    assert pod["id"] in runpod.pods
    assert [(r.method, r.url.path) for r in runpod.requests] == [
        ("DELETE", rest_path(f"/pods/{pod['id']}"))
    ]


def test_the_pod_ops_refuse_without_the_key(
    runpod: FakeRunpod, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RUNPOD_API_KEY")
    with pytest.raises(SystemExit, match="RUNPOD_API_KEY is not set"):
        run_ops(monkeypatch, capsys, ["list-pods"])
    assert runpod.requests == []


# ---------------------------------------------------------------------------- lease-check


ACCOUNT = "123456789012"
# What botocore's messages hold: the caller's ARN and the bucket, both with the account id.
DENIED = (
    f"An error occurred (AccessDenied) when calling the PutObject operation: User:"
    f" arn:aws:iam::{ACCOUNT}:user/loom-poolmgr-lease-writer is not authorized to perform:"
    f" s3:PutObject on resource: arn:aws:s3:::loom-platform-leases-{ACCOUNT}/x"
)


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(DENIED.replace("AccessDenied", code))
        self.response = {"Error": {"Code": code, "Message": DENIED}}


class BotoCoreError(Exception):
    pass


class EndpointConnectionError(BotoCoreError):
    def __init__(self) -> None:
        super().__init__(
            f'Could not connect to the endpoint URL: "https://loom-platform-leases-{ACCOUNT}'
            '.s3.amazonaws.com/serving/leases/m4-check"'
        )


class FakeS3:
    def __init__(
        self,
        *,
        outside: str = "AccessDenied",
        fail: dict[str, str] | None = None,
        raise_: dict[Any, Callable[[], Exception]] | None = None,
    ):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.outside = outside
        self.fail = fail or {}
        self.raise_ = raise_ or {}

    def _maybe_fail(self, op: str, key: str) -> None:
        self.calls.append((op, key))
        if (op, key) in self.raise_:
            raise self.raise_[(op, key)]()
        if op in self.raise_:
            raise self.raise_[op]()
        if op in self.fail:
            raise ClientError(self.fail[op])
        if not key.startswith("serving/leases/") and op == "put" and self.outside != "ok":
            raise ClientError(self.outside)

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> dict[str, Any]:
        assert Bucket == "loom-leases"
        self._maybe_fail("put", Key)
        self.objects[Key] = Body
        return {}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        self._maybe_fail("get", Key)
        body = self.objects[Key]
        return {"Body": types.SimpleNamespace(read=lambda: body)}

    def delete_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        self._maybe_fail("delete", Key)
        self.objects.pop(Key, None)
        return {}

    def list_objects_v2(self, Bucket: str, Prefix: str) -> dict[str, Any]:
        self._maybe_fail("list", Prefix)
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}


def fake_boto3(monkeypatch: pytest.MonkeyPatch, s3: FakeS3, arn: str = WRITER) -> None:
    class Session:
        def get_credentials(self) -> Any:
            return types.SimpleNamespace(method="shared-credentials-file")

        def client(self, name: str) -> Any:
            if name == "sts":
                return types.SimpleNamespace(get_caller_identity=lambda: {"Arn": arn})
            assert name == "s3"
            return s3

    boto3 = types.ModuleType("boto3")
    boto3.session = types.SimpleNamespace(Session=Session)  # type: ignore[attr-defined]
    exc = types.ModuleType("botocore.exceptions")
    exc.ClientError = ClientError  # type: ignore[attr-defined]
    exc.BotoCoreError = BotoCoreError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exc)


@pytest.fixture
def lease_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", CREDS)
    monkeypatch.setenv("LOOM_POOLMGR_LEASE_BUCKET", "loom-leases")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def test_lease_check_passes_as_the_writer(
    lease_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    s3 = FakeS3()
    fake_boto3(monkeypatch, s3)
    doc = json.loads(run_ops(monkeypatch, capsys, ["lease-check"]))
    assert doc["problems"] == [] and doc["caller"] == "user/loom-poolmgr-lease-writer"
    assert "123456789012" not in json.dumps(doc) and "arn:" not in json.dumps(doc)
    assert doc["steps"] == {
        "put": "ok",
        "list": "ok",
        "get": "ok",
        "delete": "ok",
        "delete_again": "ok",
        "put_outside": "AccessDenied",
    }
    assert s3.calls == [
        ("put", "serving/leases/m4-check"),
        ("list", "serving/leases/m4-check"),
        ("get", "serving/leases/m4-check"),
        ("delete", "serving/leases/m4-check"),
        ("delete", "serving/leases/m4-check"),
        ("put", "m4-check-outside"),
    ]
    assert s3.objects == {}


@pytest.mark.parametrize(
    ("setup", "why"),
    [
        ({"arn": "arn:aws:sts::1:assumed-role/loom-platform/i-0abc"}, "not the IAM user"),
        # The writer's name as the resource part of an STS ARN is not the IAM user.
        ({"arn": "arn:aws:sts::1:user/loom-poolmgr-lease-writer"}, "not the IAM user"),
        ({"fail": {"get": "AccessDenied"}}, "get of serving/leases/m4-check: AccessDenied"),
        ({"outside": "ok"}, "can put outside serving/leases/"),
        ({"env": ("AWS_EC2_METADATA_DISABLED", "false")}, "AWS_EC2_METADATA_DISABLED"),
        ({"env": ("AWS_ACCESS_KEY_ID", "AKIA")}, "AWS_ACCESS_KEY_ID is set"),
    ],
)
def test_lease_check_reports_each_problem(
    lease_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup: dict[str, Any],
    why: str,
) -> None:
    """The instance role keeps M3's lease rights, so only the caller's ARN proves the
    writer's key is in use (infra/aws/platform/README.md). The output never holds the
    account id."""
    s3 = FakeS3(outside=setup.get("outside", "AccessDenied"), fail=setup.get("fail"))
    fake_boto3(monkeypatch, s3, setup.get("arn", WRITER))
    if "env" in setup:
        monkeypatch.setenv(*setup["env"])
    out = run_ops(monkeypatch, capsys, ["lease-check"])
    doc = json.loads(out)
    assert any(why in p for p in doc["problems"]), doc
    assert "123456789012" not in out and "::1:" not in out
    if setup.get("outside") == "ok":
        assert "m4-check-outside" not in s3.objects  # deleted again


# Factories, not instances: an instance raised here would keep its traceback (and with it
# the check's frames and fakes) alive in the pytest mark for the rest of the process
# (issues #74, #86). The ids stay raise_0..raise_3 (each value is a dict).
@pytest.mark.parametrize(
    ("raise_", "step", "said"),
    [
        (
            {"put": partial(ClientError, "AccessDenied")},
            "put",
            "put of serving/leases/m4-check: AccessDenied",
        ),
        (
            {"list": partial(ClientError, "AccessDenied")},
            "list",
            "list of serving/leases/m4-check: AccessDenied",
        ),
        (
            {"get": EndpointConnectionError},
            "get",
            "get of serving/leases/m4-check: EndpointConnectionError",
        ),
        (
            {("put", "m4-check-outside"): EndpointConnectionError},
            "put_outside",
            "answered EndpointConnectionError, not AccessDenied",
        ),
    ],
)
def test_lease_check_never_prints_the_account_id_of_a_failed_call(
    lease_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raise_: dict[Any, Callable[[], Exception]],
    step: str,
    said: str,
) -> None:
    """A botocore message names the writer's ARN or the bucket
    (`loom-platform-leases-<account id>`): the check prints the error code or the
    exception's type, and a BotoCoreError (no response) is caught like a ClientError."""
    s3 = FakeS3(raise_=raise_)
    fake_boto3(monkeypatch, s3)
    out = run_ops(monkeypatch, capsys, ["lease-check"])
    doc = json.loads(out)
    assert any(said in p for p in doc["problems"]), doc
    assert doc["steps"][step] != "ok"
    assert ACCOUNT not in out and "arn:" not in out and "leases-" not in out


def test_lease_check_refuses_a_list_that_does_not_show_the_key(
    lease_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """lease-record and C18 list under the prefix (the writer's ListBucket has an
    `s3:prefix` condition): a list that does not show the key just put fails the check."""
    s3 = FakeS3()
    s3.list_objects_v2 = lambda Bucket, Prefix: {}  # type: ignore[method-assign]
    fake_boto3(monkeypatch, s3)
    doc = json.loads(run_ops(monkeypatch, capsys, ["lease-check"]))
    assert doc["problems"] == ["list of serving/leases/m4-check: LookupError"]
