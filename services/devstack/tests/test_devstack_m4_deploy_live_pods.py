"""The live-pod read a serving mode switch makes (docs/phase1-m4-spec.md §3: switch only
after `serving_pods` shows no live pod), against a real, migrated Postgres.

loom-deploy runs `deploy.LIVE_PODS_PY` with `python -c` inside the running poolmgr
container (its `LOOM_DATABASE_URL`, the app role). Here it runs with this interpreter and
the test database's URL: it prints one marked line with every row not `terminated`
(model, pod id or else pod name, state), oldest first. Skipped
without a Postgres server (`LOOM_TEST_DATABASE_URL`, else the compose one).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import uuid

import psycopg
import pytest

from loom_devstack import deploy
from loom_platform.testing import pg_url  # noqa: F401

pytestmark = pytest.mark.postgres


def insert(conn: psycopg.Connection, model: str, state: str, pod_id: str | None, age_s: int) -> str:
    name = f"loom-serve-{model}-{uuid.uuid4().hex[:8]}"
    created = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age_s)
    conn.execute(
        "INSERT INTO serving_pods (id, model_id, pod_name, pod_id, state, created_at)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (uuid.uuid4(), model, name, pod_id, state, created),
    )
    return name


def run_read(url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LOOM_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-c", deploy.LIVE_PODS_PY],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def live_line(out: str) -> list[list[str]]:
    lines = [ln for ln in out.splitlines() if ln.startswith(deploy.LIVE_PODS_MARK)]
    assert len(lines) == 1, out
    rows: list[list[str]] = json.loads(lines[0][len(deploy.LIVE_PODS_MARK) :])
    return rows


def test_the_read_lists_the_live_rows_oldest_first(pg_url: str) -> None:  # noqa: F811
    # Model ids of this test only: other tests' rows in the session database are left be.
    tag = uuid.uuid4().hex[:8]
    a, b = f"m4test-a-{tag}", f"m4test-b-{tag}"
    with psycopg.connect(pg_url, autocommit=True) as conn:
        r = run_read(pg_url)
        assert r.returncode == 0, r.stderr
        assert not [row for row in live_line(r.stdout) if tag in row[0]]
        creating = insert(conn, a, "creating", None, 30)
        insert(conn, a, "terminated", f"pod-gone-{tag}", 600)
        insert(conn, b, "ready", f"pod-live-{tag}", 300)
        r = run_read(pg_url)
    assert r.returncode == 0, r.stderr
    mine = [row for row in live_line(r.stdout) if tag in row[0]]
    assert mine == [[b, f"pod-live-{tag}", "ready"], [a, creating, "creating"]], mine
