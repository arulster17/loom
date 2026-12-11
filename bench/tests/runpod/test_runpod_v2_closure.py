"""What closing the RunPod REST v2 migration needs from the bench, and a pinned pod's
placement (docs/runpod-v2-migration-spec.md §9 step 7; the M4 70B preflight's free
items F1-F3, 2026-12-10), against FakeRunpod and FakePodExec.

F1: every create answer's `id`, `status`, `cost`, `gpu`, `cloud`, `dataCenterId` and
`mounts` are recorded exactly as answered (`Host.info`, the price basis every run's
provenance carries, and a `pod_create_answer` event), and every terminate's answer (the
DELETE's status, a 404 `pod not found` taken as already gone, a GraphQL fallback).
F2: a pinned pod whose API `dataCenterId` is null at RUNNING is placed by its own
`RUNPOD_DC_ID`, read before any weight download; outside the list or unknown, it is
terminated. F3: a pod placed outside the list is terminated and the provision fails (no
other pod is created), recorded as an event with its life and price."""

import copy
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest
from sqlalchemy import select

from loom_bench.budget import BudgetGuard
from loom_bench.experiment import RunpodProviderSpec
from loom_bench.money import cost_for_seconds
from loom_bench.prices import PriceBook
from loom_bench.provenance import GitInfo, PriceBasis, Provenance, to_jsonable
from loom_bench.providers.aws_ssm import render_script
from loom_bench.providers.runpod import (
    CREATE_ANSWER_KEYS,
    TEMPLATE_DIR,
    VOLUME_EXCLUDED,
    PodMisplaced,
    PodRefused,
)
from loom_bench.providers.runpod_api import RunpodApiError
from loom_bench.records import Market
from loom_bench.store import repo
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchSpend

from .conftest import BUCKET, REGION
from .fakes import FakePodExec, FakeRunpod, ok, placement_stdout, rest_path
from .test_runpod_provider import DROP, FakeTime, provider, request, settings, vllm_launch

PINNED = RunpodProviderSpec(kind="runpod", data_center_ids=["EUR-IS-2", "EU-NL-1"])
STORED_RUNS = Path(__file__).parent / "fixtures" / "reproduce_7a8237d0" / "runs.json"


@pytest.fixture
def s3(moto_aws: None) -> Any:
    client = boto3.client("s3", region_name=REGION)
    client.create_bucket(Bucket=BUCKET)
    return client


@pytest.fixture
def fake() -> FakeRunpod:
    return FakeRunpod(gets_before_ssh=0)


def kinds(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e["kind"] == kind]


def capture_answers(fake: FakeRunpod, *edits: dict[str, Any]) -> list[dict[str, Any]]:
    """Each 201 answer as sent, after the n-th create's `edits[n]` (the last repeats);
    a value of DROP removes the key."""
    sent: list[dict[str, Any]] = []

    def edit(answer: dict[str, Any]) -> dict[str, Any]:
        for k, v in (edits[min(len(sent), len(edits) - 1)] if edits else {}).items():
            if v is DROP:
                answer.pop(k, None)
            else:
                answer[k] = v
        sent.append(copy.deepcopy(answer))
        return answer

    fake.edit_create_answer = edit
    return sent


# --- F1: the create answer ---------------------------------------------------------------


async def test_the_create_answer_is_recorded_exactly_as_answered(fake, s3, tmp_path) -> None:
    sent = capture_answers(fake)
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    (answer,) = sent
    expected = {k: answer[k] for k in CREATE_ANSWER_KEYS}
    assert host.info["create_answer"] == expected
    assert host.price_basis is not None and host.price_basis.create_answer == expected
    # Not rewritten: the answer said PROVISIONING, although the pod has run since.
    assert expected["status"] == "PROVISIONING" and fake.pods[host.host_id]["status"] == "RUNNING"
    assert expected["mounts"] == {} and expected["cost"] == 1.09
    (event,) = kinds(p.take_events(), "pod_create_answer")
    assert event["pod"] == host.host_id and event["answer"] == expected
    assert "env" not in event["answer"]  # Loom's own values and the secret's reference
    assert p.take_events() == []  # taken once


async def test_a_null_or_missing_key_stays_as_answered(fake, s3, tmp_path) -> None:
    fake.check_responses = False  # a create answer without mounts breaks v2's schema
    capture_answers(fake, {"dataCenterId": None, "mounts": DROP})
    host = await provider(fake, s3, tmp_path).provision(request())
    answer = host.info["create_answer"]
    assert answer["dataCenterId"] is None
    assert "mounts" not in answer


async def test_a_cost_read_on_a_second_get_is_not_written_into_the_answer(
    fake, s3, tmp_path
) -> None:
    fake.check_responses = False
    capture_answers(fake, {"cost": DROP})
    host = await provider(fake, s3, tmp_path).provision(request())
    assert "cost" not in host.info["create_answer"]  # the GET's price is not the answer's
    assert host.info["accrual_basis"]["api_cost_per_hr"] == "1.09"


@pytest.mark.parametrize(
    "persistent", [{"size": 20, "mountPath": "/workspace"}, "fakevol000001", 20]
)
async def test_a_persistent_volume_in_the_answer_is_refused(fake, s3, tmp_path, persistent) -> None:
    # Loom asks for no volume; one would bill apart from `cost` (spec §9 step 7, "stop and
    # decide"). The pod is terminated before any use, and the provision fails.
    fake.check_responses = False
    capture_answers(fake, {"mounts": {"persistent": persistent}})
    p = provider(fake, s3, tmp_path, settings=settings(capacity_wait_s=0))
    with pytest.raises(RuntimeError, match="persistent volume"):
        await p.provision(request())
    assert fake.pods == {}
    events = p.take_events()
    (created,) = kinds(events, "pod_create_answer")
    assert created["answer"]["mounts"] == {"persistent": persistent}
    (terminated,) = kinds(events, "pod_terminated")
    assert terminated["reason"] == "refused at create" and terminated["delete_status"] == 204


async def test_mounts_without_a_persistent_volume_are_kept(fake, s3, tmp_path) -> None:
    fake.check_responses = False
    capture_answers(fake, {"mounts": {"persistent": None}})
    host = await provider(fake, s3, tmp_path).provision(request())
    assert host.host_id in fake.pods
    assert host.info["create_answer"]["mounts"] == {"persistent": None}


# --- F1: the terminate answer ------------------------------------------------------------


async def test_teardown_records_the_deletes_status_and_an_already_gone_404(
    fake, s3, tmp_path
) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    p.take_events()
    await p.teardown(host)
    await p.teardown(host)
    first, second = kinds(p.take_events(), "pod_terminated")
    assert first == {
        "kind": "pod_terminated",
        "observed_at": first["observed_at"],
        "pod": host.host_id,
        "reason": "teardown",
        "delete_status": 204,
        "already_gone": False,
        "graphql_fallback": False,
    }
    assert (second["delete_status"], second["already_gone"]) == (404, True)


async def test_a_graphql_fallback_is_recorded_with_the_rest_refusal(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    fake.rest_delete_status = 403
    p.take_events()
    await p.teardown(host)
    (event,) = kinds(p.take_events(), "pod_terminated")
    assert (event["delete_status"], event["already_gone"], event["graphql_fallback"]) == (
        403,
        False,
        True,
    )
    assert fake.pods == {}


async def test_a_terminate_that_fails_is_recorded_and_raised(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    fake.rest_delete_status = 500
    p.take_events()
    with pytest.raises(Exception, match="500"):
        await p.teardown(host)
    (event,) = kinds(p.take_events(), "pod_terminate_failed")
    assert event["pod"] == host.host_id and "500" in event["error"]


def test_the_deletes_status_is_logged(fake, caplog) -> None:
    pod = fake.add_pod()
    with fake.api() as api, caplog.at_level(logging.INFO, "loom_bench.providers.runpod_api"):
        assert api.delete_pod_status(pod["id"]) == 204
        answer = api.terminate_pod_answer(pod["id"])
    assert (answer.delete_status, answer.already_gone) == (404, True)
    assert f"DELETE /pods/{pod['id']} answered 204" in caplog.text
    assert "answered 404 'pod not found': taken as already gone" in caplog.text


# --- F1: stored results ------------------------------------------------------------------


def test_stored_results_without_the_answer_load_and_keep_their_shape() -> None:
    # Real stored provenance (the 7a8237d0 sweep, Secure L40S, 2026-10-09): it loads, has
    # no answer, and dumps back to the same record (so its digest does not move).
    runs = json.loads(STORED_RUNS.read_text(encoding="utf-8"))
    assert runs
    for run in runs:
        stored = run["provenance"]
        prov = Provenance.model_validate(stored)
        assert prov.price_basis is not None and prov.price_basis.create_answer is None
        assert to_jsonable(prov.price_basis) == stored["price_basis"]
        assert "create_answer" not in to_jsonable(prov)["price_basis"]


def test_a_record_with_the_answer_round_trips() -> None:
    answer = {"id": "fakepod000001", "status": "PROVISIONING", "dataCenterId": None, "mounts": {}}
    basis = PriceBasis(market=Market.ON_DEMAND, source="observed_api", create_answer=answer)
    dumped = to_jsonable(basis)
    assert dumped["create_answer"] == answer
    assert PriceBasis.model_validate(dumped) == basis
    assert "create_answer" not in to_jsonable(PriceBasis(market=Market.LOCAL, source="experiment"))


# --- F3: a pod placed outside the list is terminated and fails the provision --------------


async def test_a_misplaced_pod_is_terminated_and_fails_the_provision(fake, s3, tmp_path) -> None:
    # D9: no second pod, even with stock moving between allowed datacenters and the whole
    # `capacity_wait_s` left. A misplaced pod is billed and the budget guard never sees it,
    # so another create would be a money decision (the owner's), not the bench's.
    t = FakeTime()
    delete = fake._delete_pod

    def delete_after_12_s(pod_id: str) -> Any:
        t.now += timedelta(seconds=12)  # the pod lived 12 s
        return delete(pod_id)

    fake._delete_pod = delete_after_12_s  # type: ignore[method-assign]
    fake.stock = [["EU-NL-1"], ["EUR-IS-2"], ["EU-NL-1"], ["EUR-IS-2"]]
    sent = capture_answers(fake, {"dataCenterId": "US-TX-3"})  # every pod, every time
    p = provider(fake, s3, tmp_path, spec=PINNED, clock=t.clock, sleep=t.sleep)
    assert p.settings.capacity_wait_s > 0
    with pytest.raises(PodMisplaced, match="US-TX-3"):
        await p.provision(request())

    assert len(fake.bodies("POST", rest_path("/pods"))) == 1 == len(sent)
    assert t.slept == []  # no wait for stock
    assert fake.pods == {}
    events = p.take_events()
    (created,) = kinds(events, "pod_create_answer")
    assert created["pod"] == sent[0]["id"]
    (terminated,) = kinds(events, "pod_terminated")
    assert (terminated["pod"], terminated["reason"]) == (
        sent[0]["id"],
        "placed outside data_center_ids",
    )
    (misplaced,) = kinds(events, "pod_misplaced")
    assert misplaced == {
        "kind": "pod_misplaced",
        "observed_at": misplaced["observed_at"],
        "pod": sent[0]["id"],
        "data_center": "US-TX-3",
        "allowed": ["EUR-IS-2", "EU-NL-1"],
        "source": "create_answer",
        "lived_s": 12.0,
        "cost": 1.09,
        "est_cost_micros": cost_for_seconds(1_090_000, 12),
    }


async def test_a_misplacement_after_a_stock_refusal_also_fails_the_provision(
    fake, s3, tmp_path
) -> None:
    # The stock wait still retries a refused create; the pod it then gets, placed outside
    # the list, ends the provision like any other.
    t = FakeTime()
    fake.fail[("POST", rest_path("/pods"))] = [(400, "There are no instances currently available")]
    fake.stock = [["EUR-IS-2"], ["EU-NL-1"], ["EUR-IS-2"]]
    capture_answers(fake, {"dataCenterId": "US-TX-3"})
    p = provider(fake, s3, tmp_path, spec=PINNED, clock=t.clock, sleep=t.sleep)
    with pytest.raises(PodMisplaced, match="US-TX-3"):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 2  # the refused one, then one pod
    events = p.take_events()
    assert len(kinds(events, "pod_create_answer")) == 1 == len(kinds(events, "pod_misplaced"))
    assert fake.pods == {}


# --- F2: a null dataCenterId at RUNNING ----------------------------------------------------


async def test_a_pod_side_datacenter_outside_the_list_is_terminated_before_any_download(
    fake, s3, tmp_path
) -> None:
    ssh = FakePodExec({"read_placement": lambda t, s: ok(placement_stdout("US-TX-3"))})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    p.take_events()
    with pytest.raises(PodMisplaced, match="US-TX-3"):
        await p.start_engine(host, vllm_launch(), warm=False)
    assert [name for _, name, _ in ssh.launched] == ["read_placement"]  # no start, no weights
    assert host.host_id not in fake.pods
    events = p.take_events()
    (misplaced,) = kinds(events, "pod_misplaced")
    assert (misplaced["data_center"], misplaced["source"]) == ("US-TX-3", "pod_side")
    assert misplaced["cost"] == 1.09
    (terminated,) = kinds(events, "pod_terminated")
    assert terminated["reason"] == "placed outside data_center_ids"


@pytest.mark.parametrize(
    "result",
    [
        (1, "", "loom-error /proc/1/environ: Permission denied"),  # the read failed
        (0, "loom-sys data_center EU-NL-1\n", ""),  # no done marker: not a whole read
        (0, placement_stdout(None), ""),  # RUNPOD_DC_ID not set
    ],
)
async def test_a_placement_that_cannot_be_read_is_never_inside_the_list(
    fake, s3, tmp_path, result
) -> None:
    ssh = FakePodExec({"read_placement": lambda t, s: result})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    p.take_events()
    with pytest.raises(PodMisplaced):
        await p.start_engine(host, vllm_launch(), warm=False)
    assert host.host_id not in fake.pods
    (misplaced,) = kinds(p.take_events(), "pod_misplaced")
    assert misplaced["data_center"] is None and misplaced["source"] == "pod_side"


async def test_a_misplacement_whose_terminate_fails_is_still_recorded(fake, s3, tmp_path) -> None:
    ssh = FakePodExec({"read_placement": lambda t, s: ok(placement_stdout("US-TX-3"))})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    fake.rest_delete_status = 500
    p.take_events()
    with pytest.raises(Exception, match="500"):
        await p.start_engine(host, vllm_launch(), warm=False)
    events = p.take_events()
    assert len(kinds(events, "pod_terminate_failed")) == 1
    (refused,) = kinds(events, "pod_refused")
    assert (refused["terminated"], refused["reason"]) == (False, "misplaced")
    (misplaced,) = kinds(events, "pod_misplaced")
    assert (misplaced["pod"], misplaced["data_center"]) == (host.host_id, "US-TX-3")


@pytest.mark.parametrize(
    ("spec", "dc"),
    [(RunpodProviderSpec(kind="runpod"), None), (PINNED, "EUR-IS-2")],
    ids=["unpinned-null", "pinned-known"],
)
async def test_the_pod_is_read_only_when_the_pin_needs_it(fake, s3, tmp_path, spec, dc) -> None:
    # Unpinned with a null dataCenterId, and pinned with the API's own: no pod-side read.
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=spec)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = dc
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert [name for _, name, _ in ssh.launched] == ["start_engine"]
    assert "data_center_checked_in_pod" not in ep.system


async def test_a_warm_restart_does_not_read_the_placement_again(fake, s3, tmp_path) -> None:
    ssh = FakePodExec({"read_placement": lambda t, s: ok(placement_stdout("EUR-IS-2"))})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    await p.start_engine(host, vllm_launch(), warm=False)
    await p.stop_engine(host)
    await p.start_engine(host, vllm_launch(), warm=True)
    names = [name for _, name, _ in ssh.launched]
    assert names == ["read_placement", "start_engine", "stop_engine", "start_engine"]


# --- the pod-side script itself (Linux: it reads a NUL-separated environ file) -------------


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs Linux bash"
)
@pytest.mark.parametrize(
    ("dc", "line"),
    [
        ("US-NC-1", "loom-sys data_center US-NC-1\n"),
        (None, ""),
        ("US NC;touch x", ""),  # not a plain id: unknown
        ("", ""),
    ],
)
def test_read_placement_prints_only_runpod_dc_id(tmp_path, dc, line) -> None:
    env = [b"PATH=/usr/bin", b"HF_TOKEN=hf_secretsecret", b"RUNPOD_API_KEY=rpa_secret"]
    if dc is not None:
        env.insert(1, b"RUNPOD_DC_ID=" + dc.encode())
    environ = tmp_path / "environ"
    environ.write_bytes(b"\0".join(env) + b"\0")
    script = render_script("read_placement", template_dir=TEMPLATE_DIR, PROC1_ENVIRON=str(environ))
    out = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    assert out.stdout == line + "loom-placement-done\n"
    assert "secret" not in out.stdout + out.stderr
    assert not (tmp_path / "x").exists()


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs Linux bash"
)
def test_read_placement_fails_when_the_environ_cannot_be_read(tmp_path) -> None:
    script = render_script(
        "read_placement", template_dir=TEMPLATE_DIR, PROC1_ENVIRON=str(tmp_path / "missing")
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode != 0 and "loom-placement-done" not in out.stdout


# --- refused pods: recorded with their money (the owner, 2026-12-11) -----------------------
#
# "Yes, count refused pods' money in the bench's spend." A pod refused at create never
# becomes a host, so its `pod_refused` event carries `accrued_micros`, which the runner
# adds to the bench's spend. It is priced as a host on that pod would be accrued: the
# larger of the API cost and prices.yaml, plus the container disk, times its life.


def host_rate(p: Any, api_usd_per_h: float) -> int:
    listed = p.prices.instance_price(
        "runpod", "secure", "l40s-x1", Market.ON_DEMAND, allow_unverified=True
    ).per_hour
    return max(round(api_usd_per_h * 1_000_000), listed) + p._disk_micros(80)


def lives_12_s(fake: FakeRunpod, t: FakeTime) -> None:
    delete = fake._delete_pod

    def delete_after_12_s(pod_id: str) -> Any:
        t.now += timedelta(seconds=12)
        return delete(pod_id)

    fake._delete_pod = delete_after_12_s  # type: ignore[method-assign]


@pytest.mark.parametrize(
    ("edit", "spec", "reason", "api"),
    [
        (
            {"mounts": {"persistent": {"size": 20, "mountPath": "/workspace"}}},
            None,
            "persistent_volume",
            1.09,
        ),
        ({"dataCenterId": "US-TX-3"}, PINNED, "misplaced", 1.09),
        ({"cost": 9.99}, None, "price_above_ratio", 9.99),
        ({"cloud": "COMMUNITY"}, None, "not_asked_for", 1.09),
    ],
    ids=["persistent-volume", "misplaced", "price-guard", "not-asked-for"],
)
async def test_each_refusal_at_create_records_its_money_once(
    fake, s3, tmp_path, edit, spec, reason, api
) -> None:
    fake.check_responses = False
    t = FakeTime()
    lives_12_s(fake, t)
    capture_answers(fake, edit)
    p = provider(
        fake,
        s3,
        tmp_path,
        spec=spec,
        clock=t.clock,
        sleep=t.sleep,
        settings=settings(capacity_wait_s=0),
    )
    with pytest.raises(RuntimeError):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1  # no automatic retry
    assert fake.pods == {}
    (refused,) = kinds(p.take_events(), "pod_refused")
    rate = host_rate(p, api)
    assert (refused["stage"], refused["reason"], refused["terminated"]) == ("create", reason, True)
    assert (refused["lived_s"], refused["hourly_micros"]) == (12.0, rate)
    assert refused["accrued_micros"] == cost_for_seconds(rate, 12) > 0
    assert refused["accrued_by"] == "refusal"


def priced_only_by_the_get(fake: FakeRunpod, usd: float) -> None:
    """The create answer has no `cost`; the follow-up GET of the pod reads `usd`."""

    def edit(answer: dict[str, Any]) -> dict[str, Any]:
        fake.pods[answer["id"]]["cost"] = usd
        answer.pop("cost", None)
        return answer

    fake.edit_create_answer = edit


def one_refusal_spent(tmp_path: Path, refused: dict[str, Any], clock: Any) -> list[BenchSpend]:
    """The bench_spend rows a `pod_refused` event makes, as the runner adds it."""
    db = f"sqlite:///{tmp_path / 'loom.db'}"
    upgrade(db)
    with session_scope(db) as s:
        exp_id = repo.create_experiment(
            s,
            name="runpod",
            spec={"provider": {"kind": "runpod"}},
            git=GitInfo(),
            budget_micros=None,
        ).id
    guard = BudgetGuard(
        db_url=db,
        experiment_id=exp_id,
        cap_micros=100_000_000,
        overall_cap_micros=150_000_000,
        carried_over_micros=0,
        billable=True,
        interval_s=1.0,
        clock=clock,
    )
    guard.add_refused({k: v for k, v in refused.items() if k != "kind"})
    with session_scope(db) as s:
        rows = list(s.scalars(select(BenchSpend).where(BenchSpend.experiment_id == exp_id)))
        s.expunge_all()
        return rows


async def test_a_price_read_by_the_get_is_the_price_the_refusal_accrues(fake, s3, tmp_path) -> None:
    # The create answer has no cost; the follow-up GET reads 9.99 $/h, above the price
    # guard. The pod is accrued at the price that was judged (9.99), not at prices.yaml's.
    fake.check_responses = False
    t = FakeTime()
    lives_12_s(fake, t)
    priced_only_by_the_get(fake, 9.99)
    p = provider(
        fake, s3, tmp_path, clock=t.clock, sleep=t.sleep, settings=settings(capacity_wait_s=0)
    )
    with pytest.raises(PodRefused, match=r"above prices\.yaml"):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1  # exactly one create
    assert fake.pods == {}
    events = p.take_events()
    (created,) = kinds(events, "pod_create_answer")
    assert "cost" not in created["answer"]  # F1: the answer stays as RunPod sent it
    (refused,) = kinds(events, "pod_refused")
    rate = host_rate(p, 9.99)
    assert rate > host_rate(p, 0)  # 9.99 $/h is above the listed price
    assert (refused["stage"], refused["reason"], refused["read_cost"]) == (
        "create",
        "price_above_ratio",
        9.99,
    )
    assert (refused["lived_s"], refused["hourly_micros"]) == (12.0, rate)
    assert refused["accrued_micros"] == cost_for_seconds(rate, 12) > 0
    (row,) = one_refusal_spent(tmp_path, refused, t.clock)
    assert (row.resource_id, row.amount_micros) == (refused["pod"], refused["accrued_micros"])
    assert row.basis["hourly_micros"] == rate


async def test_a_pod_whose_host_cannot_be_built_is_terminated_and_accrued(
    fake, s3, tmp_path, monkeypatch
) -> None:
    # The pod passed every check, then building its host failed: it exists and bills,
    # so it is terminated and accrued like a refused pod, never left running.
    def no_storage_price(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("no storage price")

    monkeypatch.setattr(PriceBook, "with_storage", no_storage_price)
    t = FakeTime()
    lives_12_s(fake, t)
    p = provider(
        fake, s3, tmp_path, clock=t.clock, sleep=t.sleep, settings=settings(capacity_wait_s=0)
    )
    with pytest.raises(KeyError, match="no storage price"):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1 and fake.pods == {}
    events = p.take_events()
    (terminated,) = kinds(events, "pod_terminated")
    assert terminated["reason"] == "refused at create"
    (refused,) = kinds(events, "pod_refused")
    rate = host_rate(p, 1.09)
    assert (refused["stage"], refused["reason"], refused["terminated"]) == ("create", "error", True)
    assert (refused["lived_s"], refused["hourly_micros"]) == (12.0, rate)
    assert refused["accrued_micros"] == cost_for_seconds(rate, 12) > 0


async def test_a_persistent_volume_refusal_names_the_volume(fake, s3, tmp_path) -> None:
    fake.check_responses = False
    volume = {"size": 20, "mountPath": "/workspace"}
    capture_answers(fake, {"mounts": {"persistent": volume}})
    p = provider(fake, s3, tmp_path, settings=settings(capacity_wait_s=0))
    with pytest.raises(RuntimeError, match=r"persistent volume .*'size': 20") as e:
        await p.provision(request())
    events = p.take_events()
    (refused,) = kinds(events, "pod_refused")
    assert refused["volume"] == volume and refused["reason"] == "persistent_volume"
    assert "'size': 20" in refused["error"] and refused["pod"] == e.value.pod_id  # type: ignore[attr-defined]
    assert refused["accrued_micros"] > 0  # the pod's cost is recorded
    # ... without the volume's own charge, which bills apart: the record says so.
    assert refused["excludes"] == VOLUME_EXCLUDED == "persistent volume charge"


async def test_only_a_volume_refusal_says_its_estimate_leaves_something_out(
    fake, s3, tmp_path
) -> None:
    fake.check_responses = False
    capture_answers(fake, {"dataCenterId": "US-TX-3"})
    p = provider(fake, s3, tmp_path, spec=PINNED, settings=settings(capacity_wait_s=0))
    with pytest.raises(PodMisplaced):
        await p.provision(request())
    (refused,) = kinds(p.take_events(), "pod_refused")
    assert "excludes" not in refused


async def test_a_refusal_whose_terminate_fails_is_still_recorded(fake, s3, tmp_path) -> None:
    fake.check_responses = False
    capture_answers(fake, {"mounts": {"persistent": "fakevol000001"}})
    fake.rest_delete_status = 500
    p = provider(fake, s3, tmp_path, settings=settings(capacity_wait_s=0))
    with pytest.raises(Exception, match="500"):
        await p.provision(request())
    events = p.take_events()
    (refused,) = kinds(events, "pod_refused")
    assert refused["terminated"] is False and refused["reason"] == "persistent_volume"
    assert len(kinds(events, "pod_terminate_failed")) == 1


async def test_a_refusal_at_start_is_left_to_the_hosts_own_accrual(fake, s3, tmp_path) -> None:
    # Never a second count: the host's spend rows already run until its teardown.
    ssh = FakePodExec({"read_placement": lambda t, s: ok(placement_stdout("US-TX-3"))})
    p = provider(fake, s3, tmp_path, ssh=ssh, spec=PINNED)
    host = await p.provision(request())
    fake.pods[host.host_id]["dataCenterId"] = None
    p.take_events()
    with pytest.raises(PodMisplaced):
        await p.start_engine(host, vllm_launch(), warm=False)
    (refused,) = kinds(p.take_events(), "pod_refused")
    assert (refused["stage"], refused["reason"], refused["data_center"]) == (
        "start",
        "misplaced",
        "US-TX-3",
    )
    assert refused["accrued_micros"] is None and refused["accrued_by"] == "host"
    assert refused["hourly_micros"] == host.hourly_micros


async def test_a_pod_that_is_used_records_no_refusal(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path)
    host = await p.provision(request())
    await p.teardown(host)
    assert kinds(p.take_events(), "pod_refused") == []


def made_anyway(fake: FakeRunpod, status: int) -> list[str]:
    """POST /pods makes the pod, then answers `status` (a 5xx, or a 2xx Loom cannot use):
    the ids of the pods it made."""
    made: list[str] = []

    def record(answer: dict[str, Any]) -> dict[str, Any]:
        made.append(answer["id"])
        return answer

    fake.edit_create_answer = record
    fake.check_responses = False
    handle = fake.handle

    def answer(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            if status >= 500:
                return httpx.Response(status, json={"title": "error", "status": status})
            return httpx.Response(status, content=resp.content, headers=resp.headers)
        return resp

    fake.handle = answer  # type: ignore[method-assign]
    return made


@pytest.mark.parametrize("status", [503, 200])
async def test_a_pod_a_failed_create_made_is_refused_and_accrued(
    fake, s3, tmp_path, status
) -> None:
    # The create failed, but RunPod made the pod: it is found by name and terminated
    # before any use. It was billed, so it is a refused pod like any other: one
    # `pod_refused`, its money accrued once, and no other create.
    made = made_anyway(fake, status)
    t = FakeTime()
    lives_12_s(fake, t)
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    with pytest.raises(RunpodApiError, match=str(status)):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1 and fake.pods == {}
    events = p.take_events()
    (refused,) = kinds(events, "pod_refused")
    (pod,) = made
    rate = host_rate(p, 1.09)
    assert (refused["pod"], refused["stage"], refused["reason"]) == (pod, "create", "create_failed")
    assert (refused["create_status"], refused["terminated"]) == (status, True)
    assert (refused["lived_s"], refused["hourly_micros"]) == (12.0, rate)
    assert refused["accrued_micros"] == cost_for_seconds(rate, 12) > 0
    assert refused["accrued_by"] == "refusal" and "excludes" not in refused
    (terminated,) = kinds(events, "pod_terminated")
    assert terminated["reason"] == "create failed; found by name"


def the_unknown_create(fake: FakeRunpod, events: list[dict[str, Any]]) -> dict[str, Any]:
    """The one `pod_create_unknown` of a provision whose single create failed: no pod
    refused or terminated, and the event names the create's pod by its name."""
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1  # one create, no retry
    assert kinds(events, "pod_refused") == [] and kinds(events, "pod_terminated") == []
    (unknown,) = kinds(events, "pod_create_unknown")
    (body,) = fake.bodies("POST", rest_path("/pods"))
    assert unknown["pod"] == unknown["name"] == body["name"] and unknown["pod_id"] is None
    assert (unknown["stage"], unknown["reason"]) == ("create", "create_unknown")
    assert (unknown["create_status"], unknown["terminated"]) == (503, None)
    assert "503" in unknown["create_error"] and "not known" in unknown["error"]
    assert (unknown["accrued_micros"], unknown["accrued_by"]) == (0, "unknown")
    assert unknown["money_note"] == "unknown pod: RunPod's billing is the record"
    return unknown


async def test_a_failed_create_whose_search_finds_no_pod_is_an_unknown_create(
    fake, s3, tmp_path
) -> None:
    # The create answered 503 and the list shows no pod of its name. RunPod's list may
    # lag a create, so a billed pod may still exist: whether one does is not known.
    fake.fail[("POST", rest_path("/pods"))] = [(503, "service unavailable")]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RunpodApiError, match="503"):
        await p.provision(request())
    assert fake.pods == {}
    unknown = the_unknown_create(fake, p.take_events())
    assert (unknown["search_error"], unknown["search_found"]) == (None, 0)
    assert "found no pod" in unknown["error"]


async def test_a_failed_create_whose_search_fails_is_an_unknown_create(fake, s3, tmp_path) -> None:
    # The create answered 503 and the search by name (GET /pods) raised too.
    fake.fail[("POST", rest_path("/pods"))] = [(503, "service unavailable")]
    fake.fail[("GET", rest_path("/pods"))] = [(403, "forbidden")]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RunpodApiError, match="403"):
        await p.provision(request())
    unknown = the_unknown_create(fake, p.take_events())
    assert "403" in unknown["search_error"] and unknown["search_found"] is None
    assert "search by name failed" in unknown["error"]


async def test_an_answer_that_does_not_decode_is_searched_for_like_no_answer(
    fake, s3, tmp_path
) -> None:
    # The review of d884ea4: an httpx error after the create was sent that is not a
    # transport error (here the answer's body does not decode) skipped the search, the
    # record and the hold. It is now no usable answer, like a lost one.
    made: list[str] = []
    fake.edit_create_answer = lambda answer: made.append(answer["id"]) or answer
    handle = fake.handle

    def undecodable(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            raise httpx.DecodingError("broken content encoding", request=req)
        return resp

    fake.handle = undecodable  # type: ignore[method-assign]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RunpodApiError):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1 and fake.pods == {}
    (refused,) = kinds(p.take_events(), "pod_refused")
    assert (refused["pod"], refused["reason"], refused["terminated"]) == (
        made[0],
        "create_failed",
        True,
    )
    assert refused["create_status"] is None


async def test_any_other_error_after_the_create_is_searched_for_like_no_answer(
    fake, s3, tmp_path
) -> None:
    # Any error out of the create that is not a RunpodApiError (here one the client did
    # not foresee, raised after RunPod made the pod) is taken as no usable answer: the pod
    # is found by name, terminated and recorded, and the original error is raised.
    made: list[str] = []
    fake.edit_create_answer = lambda answer: made.append(answer["id"]) or answer
    handle = fake.handle

    def broken(req: httpx.Request) -> httpx.Response:
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            raise RuntimeError("not foreseen")
        return resp

    fake.handle = broken  # type: ignore[method-assign]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RuntimeError, match="not foreseen"):
        await p.provision(request())
    assert len(fake.bodies("POST", rest_path("/pods"))) == 1 and fake.pods == {}
    (refused,) = kinds(p.take_events(), "pod_refused")
    assert (refused["pod"], refused["reason"], refused["terminated"]) == (
        made[0],
        "create_failed",
        True,
    )
    assert refused["create_status"] is None


async def test_every_pod_a_failed_create_made_is_recorded_when_a_terminate_fails(
    fake, s3, tmp_path
) -> None:
    # The review of d884ea4: two pods carry the create's name and the first terminate
    # raises. The second is still terminated, and both are recorded (the first as not
    # terminated, which the driver refuses for the owner).
    made: list[str] = []
    refused_delete: list[str] = []  # the first pod the bench tries to terminate

    def two(answer: dict[str, Any]) -> dict[str, Any]:
        made.append(answer["id"])
        made.append(fake.add_pod(name=answer["name"])["id"])
        return answer

    fake.edit_create_answer = two
    fake.check_responses = False
    handle = fake.handle

    def answer(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            pod_id = req.url.path.rsplit("/", 1)[-1]
            if not refused_delete or refused_delete == [pod_id]:
                refused_delete[:] = [pod_id]
                return httpx.Response(400, json={"title": "bad request", "status": 400})
        resp = handle(req)
        if req.method == "POST" and req.url.path == rest_path("/pods"):
            return httpx.Response(503, json={"title": "error", "status": 503})
        return resp

    fake.handle = answer  # type: ignore[method-assign]
    t = FakeTime()
    p = provider(fake, s3, tmp_path, clock=t.clock, sleep=t.sleep)
    with pytest.raises(RunpodApiError, match="400"):
        await p.provision(request())
    (first,) = refused_delete
    (second,) = set(made) - {first}
    assert set(fake.pods) == {first}  # the second pod is gone
    events = p.take_events()
    refused = {r["pod"]: r["terminated"] for r in kinds(events, "pod_refused")}
    assert refused == {first: False, second: True}


async def test_a_create_refused_with_a_4xx_is_not_an_unknown_create(fake, s3, tmp_path) -> None:
    # A clear refusal (4xx) made no pod: nothing to search for, nothing held.
    fake.fail[("POST", rest_path("/pods"))] = [(400, "bad request")]
    p = provider(fake, s3, tmp_path)
    with pytest.raises(RunpodApiError, match="400"):
        await p.provision(request())
    events = p.take_events()
    assert kinds(events, "pod_create_unknown") == [] and kinds(events, "pod_refused") == []
