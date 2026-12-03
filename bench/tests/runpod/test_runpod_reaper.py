import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from loom_bench.providers.runpod_api import REST_URL, RunpodApiError
from loom_bench.providers.runpod_reaper import ReapFailed, created_at, is_managed, pod_ttl, reap

from .fakes import FakeRunpod, rest_path

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
PAST = int((NOW - timedelta(minutes=5)).timestamp())
FUTURE = int((NOW + timedelta(hours=2)).timestamp())
PREFIX = "loom-bench"


def managed_env(ttl: int | None = None) -> dict[str, str]:
    env = {"LOOM_MANAGED": "true"}
    if ttl is not None:
        env["LOOM_TTL"] = str(ttl)
    return env


def name(ttl: int = FUTURE, nonce: str = "a1b2c3") -> str:
    return f"{PREFIX}-0123abcd-{ttl}-{nonce}"


def test_managed_needs_both_prefix_and_env() -> None:
    assert is_managed({"name": name(), "env": managed_env()}, PREFIX)
    assert not is_managed({"name": name(), "env": {}}, PREFIX)
    assert not is_managed({"name": name(), "env": {"LOOM_MANAGED": "false"}}, PREFIX)
    assert not is_managed({"name": "someone-else", "env": managed_env()}, PREFIX)
    assert not is_managed({"name": "loom-benchmark-x", "env": managed_env()}, PREFIX)
    assert not is_managed({"name": name(), "env": None}, PREFIX)


def test_ttl_from_env_then_name() -> None:
    assert pod_ttl({"name": name(FUTURE), "env": managed_env(PAST)}) == datetime.fromtimestamp(
        PAST, UTC
    )
    assert pod_ttl({"name": name(FUTURE), "env": managed_env()}) == datetime.fromtimestamp(
        FUTURE, UTC
    )
    assert pod_ttl({"name": "loom-bench-x", "env": {"LOOM_TTL": "soon"}}) is None


def test_created_at_parses_runpod_format() -> None:
    # v2 writes RFC 3339, with optional milliseconds; v1's format is still read.
    assert created_at({"createdAt": "2026-06-01T12:00:00Z"}) == datetime(
        2026, 6, 1, 12, 0, tzinfo=UTC
    )
    assert created_at({"createdAt": "2026-10-06T07:03:35.426Z"}) == datetime(
        2026, 10, 6, 7, 3, 35, 426000, tzinfo=UTC
    )
    assert created_at({"createdAt": "2026-10-06 07:03:35.426 +0000 UTC"}) == datetime(
        2026, 10, 6, 7, 3, 35, 426000, tzinfo=UTC
    )
    assert created_at({"createdAt": "2026-10-06T07:03:35+00:00"}) == datetime(
        2026, 10, 6, 7, 3, 35, tzinfo=UTC
    )
    assert created_at({"createdAt": "yesterday"}) is None
    assert created_at({}) is None


def fleet(rp: FakeRunpod) -> dict[str, Any]:
    old = "2026-10-04T07:00:00.000Z"
    return {
        "expired_env": rp.add_pod(name=name(FUTURE, "aaaaaa"), env=managed_env(PAST)),
        "expired_name": rp.add_pod(name=name(PAST, "bbbbbb"), env=managed_env()),
        "live": rp.add_pod(name=name(FUTURE, "cccccc"), env=managed_env(FUTURE)),
        "exited": rp.add_pod(name=name(FUTURE, "dddddd"), env=managed_env(FUTURE), status="EXITED"),
        "errored": rp.add_pod(name=name(FUTURE, "gggggg"), env=managed_env(FUTURE), status="ERROR"),
        "old_no_ttl": rp.add_pod(name=f"{PREFIX}-x", env=managed_env(), createdAt=old),
        "young_no_ttl": rp.add_pod(
            name=f"{PREFIX}-y", env=managed_env(), createdAt="2026-10-06T11:00:00.000Z"
        ),
        "unknown_age": rp.add_pod(name=f"{PREFIX}-z", env=managed_env(), createdAt="?"),
        "foreign_same_prefix": rp.add_pod(name=name(PAST, "eeeeee"), env={}, createdAt=old),
        "foreign_env": rp.add_pod(name="other-1", env=managed_env(PAST), createdAt=old),
        "terminated": rp.add_pod(
            name=name(PAST, "ffffff"), env=managed_env(PAST), status="TERMINATED"
        ),
    }


def test_reap_terminates_only_expired_managed_pods() -> None:
    rp = FakeRunpod()
    pods = fleet(rp)
    reaped = reap(rp.api(), NOW, prefix=PREFIX)
    # EXITED and ERROR (D6) are reaped before their TTL; TERMINATED is skipped.
    expected = ["expired_env", "expired_name", "exited", "errored", "old_no_ttl", "unknown_age"]
    assert sorted(reaped) == sorted(pods[k]["id"] for k in expected)
    left = {k for k, p in pods.items() if p["id"] in rp.pods}
    assert left == {"live", "young_no_ttl", "foreign_same_prefix", "foreign_env", "terminated"}


def test_dry_run_changes_nothing() -> None:
    rp = FakeRunpod()
    pods = fleet(rp)
    reaped = reap(rp.api(), NOW, prefix=PREFIX, dry_run=True)
    assert len(reaped) == 6
    assert len(rp.pods) == len(pods)
    assert rp.requests and all(r.method == "GET" for r in rp.requests)
    assert not rp.bodies("POST", "/graphql")  # no podTerminate fallback either


def test_reap_walks_every_page_of_the_listing() -> None:
    rp = FakeRunpod(page_size=3)
    pods = fleet(rp)
    reaped = reap(rp.api(), NOW, prefix=PREFIX)
    assert len(reaped) == 6
    assert len(rp.bodies("GET", rest_path("/pods"))) == -(-len(pods) // 3)
    # ... and the live run did delete them (the dry run's "only GETs" can fail).
    assert sum(r.method == "DELETE" for r in rp.requests) == 6


def test_a_malformed_listing_page_reaps_nothing() -> None:
    rp = FakeRunpod(page_size=3)
    fleet(rp)
    handle = rp.handle
    calls = 0

    def second_page_fails(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        if req.method == "GET" and req.url.path == rest_path("/pods"):
            calls += 1
            if calls == 2:
                return httpx.Response(200, json={"pods": [], "pagination": None})
        return handle(req)

    rp.handle = second_page_fails  # type: ignore[method-assign]
    with pytest.raises(RunpodApiError, match="pagination"):
        reap(rp.api(), NOW, prefix=PREFIX)
    assert not any(r.method == "DELETE" for r in rp.requests)


def test_max_age_applies_without_ttl() -> None:
    rp = FakeRunpod()
    pod = rp.add_pod(
        name=f"{PREFIX}-y", env=managed_env(), createdAt="2026-10-06 11:00:00.000 +0000 UTC"
    )
    assert reap(rp.api(), NOW, prefix=PREFIX, max_age=timedelta(minutes=30)) == [pod["id"]]


def test_one_failure_does_not_stop_the_rest() -> None:
    """Every pod is tried; a failed terminate is then raised, never passed over in
    silence (the caller would take the still-running pod for gone)."""
    rp = FakeRunpod()
    first = rp.add_pod(name=name(PAST, "aaaaaa"), env=managed_env())
    second = rp.add_pod(name=name(PAST, "bbbbbb"), env=managed_env())
    rp.fail[("DELETE", rest_path(f"/pods/{first['id']}"))] = [(400, "injected")]
    with pytest.raises(ReapFailed, match=first["id"]) as e:
        reap(rp.api(), NOW, prefix=PREFIX)
    assert e.value.reaped == [second["id"]]
    assert e.value.failed == [first["id"]]
    assert first["id"] in rp.pods
    assert second["id"] not in rp.pods


def test_a_terminate_that_fails_after_retries_is_raised() -> None:
    """A 5xx left after the client's retries ends like any other failure: raised once
    all pods were tried."""
    rp = FakeRunpod()
    pod = rp.add_pod(name=name(PAST, "aaaaaa"), env=managed_env())
    rp.fail[("DELETE", rest_path(f"/pods/{pod['id']}"))] = [(503, "unavailable")] * 10
    with pytest.raises(ReapFailed) as e:
        reap(rp.api(), NOW, prefix=PREFIX)
    assert e.value.reaped == [] and e.value.failed == [pod["id"]]
    assert pod["id"] in rp.pods


def test_reap_refuses_unsafe_arguments() -> None:
    rp = FakeRunpod()
    with pytest.raises(ValueError, match="timezone"):
        reap(rp.api(), datetime(2026, 10, 6), prefix=PREFIX)
    with pytest.raises(ValueError, match="prefix"):
        reap(rp.api(), NOW, prefix="")


def test_bench_reap_warns_on_bad_settings_and_uses_the_v2_default(monkeypatch, caplog) -> None:
    """D12, spec §10 item 18: `bench reap` falls back to the settings' defaults when they
    do not load; it now says why, so a stale `rest_url` is not hidden."""
    from loom_bench import cli

    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_TESTTESTTESTTESTTESTTESTTEST")
    monkeypatch.delenv("LOOM_RUNPOD_CONFIG", raising=False)
    monkeypatch.setenv("LOOM_RUNPOD_BUCKET", "loom-bench-test")
    monkeypatch.setenv("LOOM_RUNPOD_OWNER", "arul")
    monkeypatch.setenv("LOOM_RUNPOD_REST_URL", "https://rest.runpod.io/v1")
    with caplog.at_level(logging.WARNING, logger="loom_bench.cli"):
        got = cli._runpod_reaper()
    assert got is not None
    api, prefix = got
    assert api.rest_url == REST_URL and prefix == PREFIX  # type: ignore[attr-defined]
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "rest_url" in record.getMessage()
    assert "rpa_TEST" not in caplog.text


def test_bench_reap_with_good_settings_does_not_warn(monkeypatch, caplog) -> None:
    from loom_bench import cli

    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_TESTTESTTESTTESTTESTTESTTEST")
    monkeypatch.delenv("LOOM_RUNPOD_CONFIG", raising=False)
    monkeypatch.delenv("LOOM_RUNPOD_REST_URL", raising=False)
    monkeypatch.setenv("LOOM_RUNPOD_BUCKET", "loom-bench-test")
    monkeypatch.setenv("LOOM_RUNPOD_OWNER", "arul")
    monkeypatch.setenv("LOOM_RUNPOD_NAME_PREFIX", "loom-x")
    with caplog.at_level(logging.WARNING, logger="loom_bench.cli"):
        got = cli._runpod_reaper()
    assert got is not None and got[1] == "loom-x"
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
