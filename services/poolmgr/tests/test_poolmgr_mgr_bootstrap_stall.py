"""A serving pod whose engine start hangs fails within a bounded time, with its log tail
(docs/phase1-m2-spec.md §5 "Bootstrap", §11 "Timing rules"; bench smoke bb8c6d53).

serve_engine guards each step itself (nvidia-smi within SMI_TIMEOUT_S, the weights step
against WEIGHTS_STALL_S without enough progress, restarted WEIGHTS_RESTARTS times, the
engine against ENGINE_STALL_S: test_poolmgr_scripts_serve_engine.py). Here the manager's
side:

- the script's own deadline (START_TIMEOUT_S) is what is left of `bootstrap_timeout_s`
  when it starts, less `ENGINE_SCRIPT_MARGIN_S`, so it fails, with its log tail, before
  the manager's deadline would end the bootstrap with none;
- the margin covers a launch call that hangs to its SSH timeout and is retried, the
  script's overrun past its deadline and the poll that sees it exit;
- a failure the script reported outranks the manager's deadline when it is read just
  after it (a slow poll); a failure with no `loom-error` line passes through as the
  `RemoteCommandError` it is;
- a bootstrap with too little time left for that fails without starting the script;
- the script's `loom-error` reason leads the row's `failure` (cut to 500 characters, so a
  long log tail must not push it out) and the whole stderr tail is in the manager's log;
- such a failure counts toward `crash_loop` as any bootstrap failure does.

The settings M4 runs with (deploy/serving.m4-*.yaml) leave the guards room to fire first.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import pytest
import yaml
from poolmgr_fakes import (
    FakePod,
    FakeServing,
    drive,
    env_fixture,  # noqa: F401
    serving_config,
    settle,
    tick,
    unique_model_id,
    wait_until,
)

from loom_platform.testing import pg_url, redis_client  # noqa: F401
from loom_poolmgr import bootstrap, scripts
from loom_poolmgr.manager import ENGINE_POLL_S

ROOT = Path(__file__).resolve().parents[3]
# Health settings: the fakes' defaults, and M4's (deploy/serving.m4-70b.yaml: the 70B's
# ~70 GB download and 13.5 min worst cold start).
HEALTH = {
    "default": {"bootstrap_timeout_s": 600, "bootstrap_stall_s": 60},
    "m4-70b": {"bootstrap_timeout_s": 1200, "bootstrap_stall_s": 600},
}
# Create to SSH on a RunPod pod (image pull and sshd), generously: the time serve_engine
# does not get.
PRE_ENGINE_S = 300


async def row_of(env: FakeServing, pod: FakePod) -> dict[str, Any]:
    (row,) = [r for r in await env.rows(pod.model) if r["pod_name"] == pod.name]
    return row


def engine_calls(env: FakeServing) -> list[Any]:
    return [c for c in env.pods.calls if c.kind == "serve_engine"]


@pytest.mark.parametrize("health", sorted(HEALTH))
async def test_serve_engine_ends_before_the_managers_deadline(
    env: FakeServing, health: str
) -> None:
    values = HEALTH[health]
    model = unique_model_id()
    manager = env.manager(serving_config([model], health=values))
    await manager.start()
    env.pods.behaviour.engine = "hang"
    env.pods.behaviour.offline_probes = 6  # sshd answers about 30 s after the create
    await env.wake(model)
    await manager.reconcile_once()
    await drive(env.clock, lambda: bool(engine_calls(env)))
    pod = env.pods.only()
    (call,) = engine_calls(env)
    created = (await row_of(env, pod))["created_at"].timestamp()
    left = math.floor(created + values["bootstrap_timeout_s"] - call.at)
    assert left < values["bootstrap_timeout_s"]  # SSH took some of it
    script = call.script
    start_s = int(str(scripts.script_var(script, "START_TIMEOUT_S")))
    assert start_s == left - bootstrap.ENGINE_SCRIPT_MARGIN_S
    assert scripts.script_var(script, "SMI_TIMEOUT_S") == str(bootstrap.SMI_TIMEOUT_S)
    assert scripts.script_var(script, "ENGINE_STALL_S") == str(values["bootstrap_stall_s"])
    assert scripts.script_var(script, "WEIGHTS_STALL_S") == str(bootstrap.WEIGHTS_STALL_S)
    assert scripts.script_var(script, "WEIGHTS_MIN_PROGRESS_BYTES") == str(
        bootstrap.WEIGHTS_MIN_PROGRESS_BYTES
    )
    assert scripts.script_var(script, "WEIGHTS_RESTARTS") == str(bootstrap.WEIGHTS_RESTARTS)
    env.pods.release_engine(pod.pod_id, mode="ok")
    await settle(manager, env.clock)
    assert (await row_of(env, pod))["state"] == "ready"


async def test_too_little_time_left_fails_without_starting_the_engine(env: FakeServing) -> None:
    model = unique_model_id()
    manager = env.manager(serving_config([model], health={"bootstrap_timeout_s": 120}))
    await manager.start()
    # sshd answers 75 s after the create: 45 s left, under the script's margin.
    env.pods.behaviour.offline_probes = 15
    await env.wake(model)
    await tick(manager, env.clock, advance=1)
    pod = env.pods.only()
    assert engine_calls(env) == []
    row = await row_of(env, pod)
    assert row["state"] == "terminated", row
    assert row["failure"].startswith("bootstrap: BootstrapTimeout"), row["failure"]
    assert "too little to start the engine" in row["failure"]
    assert not env.runpod.has(pod.pod_id)


STALL_TAIL = "".join(
    f"2026-12-04 10:{i:02d}:00 Fetching model-{i:05d}-of-00030.safetensors from the hub\n"
    for i in range(50)
)
STALL_ERROR = (
    "loom-error weight download stalled: no progress for 600s "
    "(weights.log and the weights cache did not grow)"
)


async def test_the_scripts_reason_and_log_tail_reach_the_failure_and_the_log(
    env: FakeServing, caplog: pytest.LogCaptureFixture
) -> None:
    model = unique_model_id()
    # M4's rule: one replacement an hour, so the second failure holds the model.
    config = serving_config([model], lifecycle={"max_replacements_per_hour": 1})
    manager = env.manager(config)
    await manager.start()
    env.pods.behaviour.engine = "fail"
    env.pods.behaviour.engine_stderr = STALL_TAIL + STALL_ERROR + "\n"
    caplog.set_level(logging.ERROR, logger="loom_poolmgr.manager")
    for _ in range(60):
        await env.wake(model)
        await tick(manager, env.clock, advance=5)
        if (await env.pool(model)).reason == "crash_loop":
            break
    pool = await env.pool(model)
    assert (pool.state, pool.reason) == ("unavailable", "crash_loop")
    rows = await env.rows(model)
    assert len(rows) == 2, rows
    for row in rows:
        failure = row["failure"]
        assert row["state"] == "terminated", row
        # The reason first, then as much of the log's end as fits in 500 characters.
        assert failure.startswith(
            "bootstrap: EngineStartFailed: serve_engine exited 1: weight download stalled: "
            "no progress for 600s"
        ), failure
        assert "model-00049-of-00030" in failure, failure
        assert "loom-error" not in failure
        assert len(failure) <= 500
    # The whole tail (first line included) is in the manager's log, once per pod.
    logged = [r.getMessage() for r in caplog.records if "model-00000-of-00030" in r.getMessage()]
    assert len(logged) == 2, logged
    for message, row in zip(logged, sorted(rows, key=lambda r: r["created_at"]), strict=True):
        assert row["pod_id"] in message
        assert STALL_ERROR in message


async def between_polls(env: FakeServing, after: float) -> None:
    """Wait until the bootstrap sleeps between two serve_engine polls, on a sleep that
    ends after `after`."""

    def sleeping() -> bool:
        nxt = env.clock.next_deadline()
        return nxt is not None and nxt > after

    await wait_until(sleeping)


async def failure_of(env: FakeServing, manager: Any, pod: FakePod) -> str:
    await settle(manager, env.clock)
    row = await row_of(env, pod)
    assert row["state"] == "terminated", row
    failure = row["failure"]
    assert isinstance(failure, str)
    return failure


async def test_the_margin_covers_a_hung_launch_call(env: FakeServing) -> None:
    # The script's deadline counts from when it starts on the pod. Its launch call hangs
    # to its SSH timeout and is retried after a poll: the script starts that much later,
    # and a start that then fails at the very end of its own time (its deadline plus its
    # overrun) is still seen by a poll before the manager's deadline.
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.pods.behaviour.engine = "hang"
    env.pods.behaviour.engine_stderr = STALL_TAIL + STALL_ERROR + "\n"
    env.pods.behaviour.hung_launches = 1
    await env.wake(model)
    await manager.reconcile_once()
    await drive(env.clock, lambda: bool(engine_calls(env)))
    pod = env.pods.only()
    (call,) = engine_calls(env)
    launches = [c for c in env.pods.calls if "loom-launched" in c.stdin]
    assert len(launches) == 2  # the hung one, then the retry that started the script
    assert call.at - launches[0].at >= bootstrap.ENGINE_CALL_TIMEOUT_S + ENGINE_POLL_S
    deadline = (await row_of(env, pod))["created_at"].timestamp() + 600
    start_s = int(str(scripts.script_var(call.script, "START_TIMEOUT_S")))
    script_ends = call.at + start_s + bootstrap.ENGINE_SCRIPT_OVERRUN_S
    assert script_ends + ENGINE_POLL_S < deadline
    await between_polls(env, call.at)
    env.clock.set(script_ends)
    await between_polls(env, script_ends)
    assert (await row_of(env, pod))["state"] == "bootstrapping"
    env.pods.release_engine(pod.pod_id, mode="fail")
    failure = await failure_of(env, manager, pod)
    assert failure.startswith(
        "bootstrap: EngineStartFailed: serve_engine exited 1: weight download stalled"
    ), failure
    assert env.clock() < deadline


async def test_a_failure_read_after_the_deadline_keeps_its_reason(env: FakeServing) -> None:
    # The script failed before the manager's deadline, but the poll that sees it runs
    # after it (a slow round trip): the script's own reason and log tail are kept rather
    # than a bare BootstrapTimeout.
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.pods.behaviour.engine = "hang"
    env.pods.behaviour.engine_stderr = STALL_TAIL + STALL_ERROR + "\n"
    await env.wake(model)
    await manager.reconcile_once()
    await drive(env.clock, lambda: bool(engine_calls(env)))
    pod = env.pods.only()
    (call,) = engine_calls(env)
    deadline = (await row_of(env, pod))["created_at"].timestamp() + 600
    await between_polls(env, call.at)
    env.pods.release_engine(pod.pod_id, mode="fail")
    env.clock.set(deadline + 1)
    failure = await failure_of(env, manager, pod)
    assert failure.startswith(
        "bootstrap: EngineStartFailed: serve_engine exited 1: weight download stalled"
    ), failure


async def test_a_failure_without_a_loom_error_line_passes_through(
    env: FakeServing, caplog: pytest.LogCaptureFixture
) -> None:
    # serve_engine killed by a signal (or bash failing before its own checks) prints no
    # loom-error line: the failure is the RemoteCommandError, with its stderr tail.
    model = unique_model_id()
    manager = env.manager(serving_config([model]))
    await manager.start()
    env.pods.behaviour.engine = "fail"
    env.pods.behaviour.engine_stderr = "run.sh: line 140: 4242 Killed  python3 -c ...\n"
    caplog.set_level(logging.ERROR, logger="loom_poolmgr.manager")
    await env.wake(model)
    await tick(manager, env.clock, advance=1)
    pod = env.pods.only()
    failure = await failure_of(env, manager, pod)
    assert failure == (
        "bootstrap: RemoteCommandError: serve_engine exited 1: "
        "run.sh: line 140: 4242 Killed  python3 -c ..."
    ), failure
    assert not [r for r in caplog.records if "serve_engine stderr:" in r.getMessage()]


def health_of(path: Path) -> dict[str, Any]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return {"health": doc["health"], "models": doc["models"]}


@pytest.mark.parametrize(
    "name", ["config/serving.yaml", "deploy/serving.m4-8b.yaml", "deploy/serving.m4-70b.yaml"]
)
def test_the_committed_settings_let_the_guards_fire_first(name: str) -> None:
    doc = health_of(ROOT / name)
    h = doc["health"]
    timeout, stall = h["bootstrap_timeout_s"], h["bootstrap_stall_s"]
    # A start that hangs at its first weights byte, on a pod that took PRE_ENGINE_S to
    # reach SSH, fails on the weights stall guard after its restarts (with weights.log's
    # tail) inside the script's window, which ends ENGINE_SCRIPT_MARGIN_S before the
    # manager's deadline. An engine that goes silent at once fails on ENGINE_STALL_S.
    window = timeout - PRE_ENGINE_S - bootstrap.ENGINE_SCRIPT_MARGIN_S
    weights_give_up = (1 + bootstrap.WEIGHTS_RESTARTS) * bootstrap.WEIGHTS_STALL_S
    assert bootstrap.SMI_TIMEOUT_S + weights_give_up < window, (name, window)
    assert bootstrap.SMI_TIMEOUT_S + stall < window, (name, window)
    # A hung nvidia-smi is a host fault: it fails in minutes, not at the stall window.
    assert stall >= bootstrap.SMI_TIMEOUT_S
    # The margin does not eat the cold start the gateway promises.
    for model, served in doc["models"].items():
        estimate = served["cold_start_estimate_s"]
        assert estimate + bootstrap.ENGINE_SCRIPT_MARGIN_S < timeout, (name, model)
