"""A pod whose `GET /v2/pods/{id}` has no public 22/tcp for a while after it was ready
(docs/runpod-v2-migration-spec.md D4, "Runtime gaps").

Smoke 57733138 (main 6b7128b, 2026-12-04): the vLLM pod had served many jobs when, for
about 30 s, every GET by id answered a status that was not gone without a usable 22/tcp
in `runtime.ports` (the responses were not logged: `runtime` null or the entry missing,
RUNNING or not); 9 load jobs in a row failed with "no public SSH address yet", then jobs
worked again on the same pod. The provider now keeps the address it last saw for a pod
and dials it while a pod that is not gone has none. The fakes model the gap as
`runtime: null`.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws
from sqlalchemy import select

from loom_bench.budget import load_budget
from loom_bench.jobs import EvalJob, EvalJobResult, EvalTaskResult, TokenizerSpec
from loom_bench.prices import load_prices
from loom_bench.providers import runpod_api
from loom_bench.providers.base import HostLost
from loom_bench.providers.runpod import RunpodProvider, RunpodSettings
from loom_bench.providers.runpod_api import public_ssh
from loom_bench.providers.runpod_ssh import ExecResult, RemoteCommandError, SshTarget
from loom_bench.quality.sanity import SanityResult
from loom_bench.quality.suite import Suite
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.registry import load_registry
from loom_bench.runner import RunnerContext, run_experiment
from loom_bench.store.db import session_scope, upgrade
from loom_bench.store.models import BenchRun

from .conftest import BUCKET, REGION
from .fakes import FakePodExec, FakeRunpod, rest_path
from .test_runpod_e2e import SUITE, PodSim, runpod_experiment, write_yaml
from .test_runpod_provider import (
    load_job,
    load_result,
    pod_writes,
    provider,
    request,
    settings,
    vllm_launch,
)

LOG = "loom_bench.providers.runpod"
FOREVER = 1_000_000  # GETs: the gap outlasts the test


@pytest.fixture
def s3(moto_aws: None) -> Any:
    client = boto3.client("s3", region_name=REGION)
    client.create_bucket(Bucket=BUCKET)
    return client


@pytest.fixture
def fake() -> FakeRunpod:
    return FakeRunpod(gets_before_ssh=0)


def wheel(tmp_path: Path) -> Path:
    path = tmp_path / "loom_bench-0.1.0-py3-none-any.whl"
    path.write_bytes(b"wheel-bytes")
    return path


def jobs_exec(s3: Any) -> FakePodExec:
    return FakePodExec({"run_job": pod_writes(s3, load_result().model_dump_json())})


def readiness_address(fake: FakeRunpod, host_id: str) -> tuple[str, int]:
    """The pod's SSH address as a GET by id answers it now (before any gap)."""
    addr = public_ssh(fake.api().get_pod(host_id) or {})
    assert addr is not None
    return addr


def dialled(ssh: FakePodExec, template: str) -> list[tuple[str, int]]:
    return [(t.host, t.port) for t, name, _ in ssh.launched if name == template]


def in_gap(fake: FakeRunpod, host_id: str) -> bool:
    """The pod's GET by id answers RUNNING with no SSH address (this read counts as one
    GET of the gap)."""
    pod = fake.api().get_pod(host_id)
    return pod is not None and pod["status"] == "RUNNING" and public_ssh(pod) is None


async def started(p: RunpodProvider) -> Any:
    host = await p.provision(request())
    await p.start_engine(host, vllm_launch(), warm=False)
    return host


async def test_jobs_keep_running_through_a_runtime_gap(fake, s3, tmp_path, caplog) -> None:
    """The 57733138 regression, modelled as GETs that answer `runtime: null` (pod still
    RUNNING) after readiness: every job in the gap dials the address seen before it and
    succeeds."""
    ssh = jobs_exec(s3)
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel(tmp_path))
    host = await started(p)
    known = readiness_address(fake, host.host_id)
    fake.runtime_gap(host.host_id, FOREVER)

    caplog.set_level(logging.WARNING, logger=LOG)
    for n in range(3):
        got = await p.run_job(host, load_job(run_id=f"run-{n}"))
        assert got.nvidia_smi_csv  # the job's results came back
    assert in_gap(fake, host.host_id), "the gap ended early: this test is moot"
    assert dialled(ssh, "run_job") == [known] * 3
    gap_logs = [r for r in caplog.records if "no public 22/tcp" in r.getMessage()]
    assert len(gap_logs) == 1, "a gap is logged once when it starts, not on every read"
    assert gap_logs[0].levelno == logging.WARNING
    assert host.host_id in gap_logs[0].getMessage()
    assert f"{known[0]}:{known[1]}" in gap_logs[0].getMessage()


async def test_the_end_of_a_gap_is_logged_once(fake, s3, tmp_path, caplog) -> None:
    ssh = jobs_exec(s3)
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel(tmp_path))
    host = await started(p)
    known = readiness_address(fake, host.host_id)
    caplog.set_level(logging.INFO, logger=LOG)
    fake.runtime_gap(host.host_id, 1)  # the next job's first GET
    await p.run_job(host, load_job(run_id="run-1"))
    await p.run_job(host, load_job(run_id="run-2"))
    await p.run_job(host, load_job(run_id="run-3"))
    assert dialled(ssh, "run_job") == [known] * 3
    messages = [r.getMessage() for r in caplog.records]
    assert sum("no public 22/tcp" in m for m in messages) == 1
    assert sum("runtime is back" in m for m in messages) == 1


async def test_engine_stop_and_warm_start_survive_a_gap(fake, s3, tmp_path) -> None:
    """Outside a job, a gap used to fail the whole experiment: `stop_engine`'s and
    `start_engine`'s RuntimeError is not caught by the runner's cell loop."""
    ssh = FakePodExec()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await started(p)
    known = readiness_address(fake, host.host_id)
    fake.runtime_gap(host.host_id, FOREVER)
    await p.stop_engine(host)
    ep = await p.start_engine(host, vllm_launch(), warm=True)
    assert ep.warm
    assert in_gap(fake, host.host_id)
    assert [(t.host, t.port) for t, _, _ in ssh.launched] == [known] * 3


async def test_a_gap_right_after_a_cold_start_is_survived(fake, s3, tmp_path) -> None:
    """The engine start re-reads the pod after the SSH probe; a gap there (between
    readiness and the start script) dials the readiness address."""
    ssh = FakePodExec()

    async def probe_then_gap(target: SshTarget, script: str, *, timeout_s: float) -> ExecResult:
        if script == "echo loom-online\n":
            fake.runtime_gap(target.known_hosts.name.removeprefix("known_hosts-"), FOREVER)
        return await FakePodExec.run(ssh, target, script, timeout_s=timeout_s)

    ssh.run = probe_then_gap  # type: ignore[method-assign]
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await p.provision(request())
    ep = await p.start_engine(host, vllm_launch(), warm=False)
    assert ep.system["pod_id"] == host.host_id
    assert in_gap(fake, host.host_id)
    fake.runtime_gap(host.host_id, 0)
    assert dialled(ssh, "start_engine") == [readiness_address(fake, host.host_id)]


async def test_an_eval_runs_through_a_gap(fake, s3, tmp_path) -> None:
    """A gap at the start of a quality pass used to fail the cell's whole suite (and, for
    the baseline, block every candidate's gate)."""
    suite = Suite.model_validate(
        {
            "suite": "s",
            "model": "qwen3-8b",
            "tasks": [{"name": "arithmetic", "kind": "toy_arithmetic", "params": {"n": 3}}],
        }
    )
    job = EvalJob(
        run_id="eval-1",
        base_url="http://127.0.0.1:8000/v1",
        served_model="qwen3-8b",
        suite=suite,
        tokenizer=TokenizerSpec(kind="simple"),
    )
    result = EvalJobResult(
        run_id="eval-1",
        suite="s",
        model="qwen3-8b",
        tasks={
            "arithmetic": EvalTaskResult(
                kind="toy_arithmetic",
                version="1",
                items=[ItemResult(item_id="a", score=1.0, content_hash="h")],
                seconds=1.0,
            )
        },
        sanity=SanityResult(n=1, counts={"empty": 0}),
        started_at="2026-10-06T00:00:00+00:00",
        finished_at="2026-10-06T00:01:00+00:00",
    )
    ssh = FakePodExec({"run_job": pod_writes(s3, result.model_dump_json(), gpu_csv=False)})
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel(tmp_path))
    host = await started(p)
    fake.runtime_gap(host.host_id, FOREVER)
    assert await p.run_eval(host, job) == result


async def test_a_moved_address_is_used_and_logged(fake, s3, tmp_path, caplog) -> None:
    """Fresh runtime wins: a pod that answers another ip:port is dialled there."""
    ssh = jobs_exec(s3)
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel(tmp_path))
    host = await started(p)
    known = readiness_address(fake, host.host_id)
    fake.set_ports(host.host_id, "203.0.113.50", {22: 2999})
    caplog.set_level(logging.WARNING, logger=LOG)
    await p.run_job(host, load_job())
    assert dialled(ssh, "run_job") == [("203.0.113.50", 2999)]
    (moved,) = [r for r in caplog.records if "moved" in r.getMessage()]
    assert moved.levelno == logging.WARNING
    assert f"{known[0]}:{known[1]}" in moved.getMessage()
    assert "203.0.113.50:2999" in moved.getMessage()
    # And a gap after the move falls back to the new address.
    fake.runtime_gap(host.host_id, FOREVER)
    await p.run_job(host, load_job(run_id="run-8"))
    assert dialled(ssh, "run_job") == [("203.0.113.50", 2999)] * 2


async def test_a_pod_never_seen_with_an_address_still_fails(s3, tmp_path) -> None:
    """No remembered address (this provider never saw one): the error is as before."""
    fake = FakeRunpod()  # ports never appear
    p = provider(fake, s3, tmp_path, ssh=jobs_exec(s3), wheel_path=wheel(tmp_path))
    host = await p.provision(request())
    with pytest.raises(RuntimeError, match="no public SSH address yet"):
        await p.run_job(host, load_job())


async def test_startup_without_an_address_still_waits_out_the_ready_timeout(s3, tmp_path) -> None:
    """A pod that is RUNNING but never had runtime (startup) is not ready: the cold start
    polls until `pod_ready_timeout_s`, as before."""

    async def nap(s: float) -> None:
        await asyncio.sleep(0.05)

    fake = FakeRunpod()
    p = provider(fake, s3, tmp_path, sleep=nap, settings=settings(pod_ready_timeout_s=1))
    host = await p.provision(request())
    with pytest.raises(TimeoutError, match="no public SSH address"):
        await p.start_engine(host, vllm_launch(), warm=False)
    assert len(fake.bodies("GET", rest_path(f"/pods/{host.host_id}"))) > 2


@pytest.mark.parametrize("status", ["STARTING", "PROVISIONING"])
async def test_a_gap_on_a_pod_that_is_not_gone_uses_the_remembered_address(
    fake, s3, tmp_path, caplog, status
) -> None:
    """57733138 did not log the gap's status, only that it was not gone (`check_host`
    let it through): any status that is not gone dials the remembered address, so the
    fix does not rest on the gap having been RUNNING."""
    ssh = jobs_exec(s3)
    p = provider(fake, s3, tmp_path, ssh=ssh, wheel_path=wheel(tmp_path))
    host = await started(p)
    known = readiness_address(fake, host.host_id)
    fake.pods[host.host_id]["status"] = status
    assert public_ssh(fake.api().get_pod(host.host_id) or {}) is None
    caplog.set_level(logging.WARNING, logger=LOG)
    await p.run_job(host, load_job())
    assert dialled(ssh, "run_job") == [known]
    gap_logs = [r.getMessage() for r in caplog.records if "no public 22/tcp" in r.getMessage()]
    assert len(gap_logs) == 1 and status in gap_logs[0]


async def test_a_gap_does_not_hide_a_lost_pod(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path, ssh=jobs_exec(s3), wheel_path=wheel(tmp_path))
    host = await started(p)
    fake.runtime_gap(host.host_id, FOREVER)
    fake.pods[host.host_id]["status"] = "EXITED"
    with pytest.raises(HostLost):
        await p.run_job(host, load_job())


class DeadSsh(FakePodExec):
    """sshd is gone: every call fails like an unreachable host (exit 255)."""

    def __init__(self) -> None:
        super().__init__()
        self.dead = False
        self.unreachable = 0

    async def run(self, target: SshTarget, script: str, *, timeout_s: float) -> ExecResult:
        if self.dead:
            self.unreachable += 1
            return ExecResult(255, "", "ssh: connect to host: Connection refused")
        return await super().run(target, script, timeout_s=timeout_s)


async def test_a_pod_that_stays_without_runtime_and_sshd_still_fails(fake, s3, tmp_path) -> None:
    """No time-based grace is needed: a RUNNING pod whose runtime stays null and whose
    sshd is really gone fails on the remembered address after run_detached's 5
    unreachable calls (each followed by a status check)."""
    ssh = DeadSsh()
    p = provider(fake, s3, tmp_path, ssh=ssh)
    host = await started(p)
    fake.runtime_gap(host.host_id, FOREVER)
    ssh.dead = True
    with pytest.raises(RemoteCommandError, match="ssh unreachable"):
        await p.stop_engine(host)
    assert ssh.unreachable == 5


async def test_teardown_forgets_the_address(fake, s3, tmp_path) -> None:
    p = provider(fake, s3, tmp_path, ssh=jobs_exec(s3), wheel_path=wheel(tmp_path))
    host = await started(p)
    pod = dict(fake.pods[host.host_id])
    await p.teardown(host)
    # The same id served again, RUNNING without ports: nothing is remembered from before
    # the teardown.
    fake.gets_before_ssh = None
    fake.pods[host.host_id] = pod
    with pytest.raises(RuntimeError, match="no public SSH address yet"):
        await p.run_job(host, load_job())


# --- the runner end to end ------------------------------------------------------------


class GapPodSim(PodSim):
    """`PodSim` whose pods, once their engine is up, answer `runtime: null` to every GET
    by id for the rest of their life (57733138's gap, made permanent)."""

    def __init__(self, s3: Any, fake: FakeRunpod) -> None:
        super().__init__(s3)
        self.fake = fake
        self.jobs_in_gap = 0  # jobs that ran while their pod's GET had no runtime

    def _pod_id(self, target: SshTarget) -> str:
        return self._pod(target).removeprefix("known_hosts-")

    async def start(self, target: SshTarget, script: str) -> Any:
        out = await super().start(target, script)
        self.fake.runtime_gap(self._pod_id(target), FOREVER)
        return out

    async def job(self, target: SshTarget, script: str) -> Any:
        self.jobs_in_gap += in_gap(self.fake, self._pod_id(target))
        return await super().job(target, script)


@pytest.mark.timeout(240)
@pytest.mark.xdist_group("runpod-e2e")
def test_a_sweep_through_a_runtime_gap_loses_no_run(tmp_path, monkeypatch) -> None:
    """The runner on the runpod provider (as test_runpod_e2e) with a gap on every pod
    from its engine start on: every load run and quality pass completes. Before the fix,
    each load point in a gap was RUN_FAILED and each quality pass failed its suite."""
    monkeypatch.delenv(runpod_api.KEY_ENV, raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        db = f"sqlite:///{tmp_path / 'loom.db'}"
        upgrade(db)
        ctx = RunnerContext(
            db_url=db,
            out_dir=tmp_path / "results",
            registry=load_registry(),
            prices=load_prices(),
            budget=load_budget(),
        )
        exp = runpod_experiment(write_yaml(tmp_path / "suite.yaml", SUITE))
        fake = FakeRunpod(gets_before_ssh=1)
        sim = GapPodSim(s3, fake)
        ctx.provider = RunpodProvider(
            RunpodSettings(bucket=BUCKET, owner="arul", poll_interval_s=0.01),
            spec=exp.provider,  # type: ignore[arg-type]
            api=fake.api(),
            prices=ctx.prices,
            s3=s3,
            ssh=sim,
            requirements=lambda extra: f"pkg-{extra or 'base'}==1.0 --hash=sha256:{'0' * 64}\n",
            wheel_path=wheel(tmp_path),
            ssh_dir=tmp_path / "ssh",
        )
        try:
            outcome = asyncio.run(run_experiment(exp, ctx))
        finally:
            sim.close()
    assert outcome.status.value == "completed", outcome.reason
    loads = [s for s in sim.scripts("run_job") if "BENCH_CMD=(job run)" in s]
    evals = [s for s in sim.scripts("run_job") if "BENCH_CMD=(quality job)" in s]
    assert len(loads) == 2 and len(evals) == 2
    with session_scope(ctx.db_url) as s:
        runs = list(s.scalars(select(BenchRun)))
    assert len(runs) == 2 and all(r.status == "completed" for r in runs)
    assert not [e for e in outcome.events if e["kind"] == "quality_failed"]
    assert sim.jobs_in_gap == 4, "a job ran outside a gap: this test is moot"
