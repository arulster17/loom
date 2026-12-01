"""The manager's S3 client uses the lease writer's key loom-deploy renders (docs/phase1-m4-spec.md
§2 P9, §9 Q2 (b)).

The poolmgr container cannot reach the instance role (IMDS hop limit 1), so in an m4 mode
loom-deploy renders `poolmgr-lease-writer` as an AWS shared credentials file in the
manager's secrets and sets `AWS_SHARED_CREDENTIALS_FILE`, `AWS_DEFAULT_REGION` and
`AWS_EC2_METADATA_DISABLED` through compose.env. This test takes exactly what loom-deploy
renders (`m4_secrets`, `serving_env`), points those variables at the file (its path on the
test machine for the container's), and has the manager's own `S3LeaseRecords` (boto3's
default credential chain, as `loom-poolmgr run` builds it) put and delete a record
against a local S3 stand-in (`AWS_ENDPOINT_URL_S3`): each request is signed with the
lease writer's access key id, for the lease bucket's region, at the record's key.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import boto3  # type: ignore[import-untyped]
import pytest
from devstack_m4_kit import ELASTIC_IP, LEASE_BUCKET, m4_store

from loom_devstack import deploy
from loom_poolmgr.leases import LeaseRecord, S3LeaseRecords


class Recorder(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list[dict[str, Any]]] = []

    def _answer(self, code: int) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        Recorder.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "host": self.headers.get("Host", ""),
                "authorization": self.headers.get("Authorization", ""),
                "body": body,
            }
        )
        self.send_response(code)
        self.send_header("ETag", '"0"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self) -> None:
        self._answer(200)

    def do_DELETE(self) -> None:
        self._answer(204)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def s3() -> Iterator[str]:
    Recorder.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_rendered_key_signs_the_managers_lease_writes(
    s3: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = m4_store()
    _, files = deploy.m4_secrets(store, "m4-8b")
    keys = {"elastic_ip": ELASTIC_IP, "lease_bucket": LEASE_BUCKET}
    env = deploy.serving_env("m4-8b", keys)
    creds = tmp_path / deploy.AWS_CREDENTIALS_FILE
    creds.write_text(files[deploy.AWS_CREDENTIALS_FILE])
    assert env["AWS_SHARED_CREDENTIALS_FILE"].endswith("/" + deploy.AWS_CREDENTIALS_FILE)

    # The container's environment: nothing from this machine's AWS setup.
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_REGION",
        "AWS_ENDPOINT_URL",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    for name in ("AWS_DEFAULT_REGION", "AWS_EC2_METADATA_DISABLED"):
        monkeypatch.setenv(name, env[name])
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", s3)
    # A new process, as `loom-poolmgr run` is: boto3.client() uses one default session
    # per process, and botocore keeps the credentials it first resolved on it, so a
    # second run of this test in the same worker would sign with the first run's key.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)

    records = S3LeaseRecords(env["LOOM_POOLMGR_LEASE_BUCKET"])
    now = dt.datetime.now(dt.UTC)
    record = LeaseRecord("pod-m4test", "loom-serve-qwen3-8b-x", "qwen3-8b", now, now)
    asyncio.run(records.put(record))
    asyncio.run(records.delete("pod-m4test"))

    key_id = json.loads(str(store["poolmgr-lease-writer"]))["access_key_id"]
    assert [r["method"] for r in Recorder.seen] == ["PUT", "DELETE"], Recorder.seen
    for r in Recorder.seen:
        auth = r["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 "), auth
        assert f"Credential={key_id}/" in auth, "not signed with the lease writer's key"
        assert "/us-east-1/s3/aws4_request" in auth, auth
        where = r["host"] + r["path"]
        assert LEASE_BUCKET in where and "serving/leases/pod-m4test" in where, where
    assert json.loads(Recorder.seen[0]["body"])["pod_id"] == "pod-m4test"
