"""How `bootstrap.start_engine` turns serve_engine's result into an exception
(services/poolmgr/README.md, "A bootstrap that hangs").

- a failure the script reports (its `loom-error` line, after a log tail) raises
  `EngineStartFailed`: the reason, then the end of the tail; the whole tail on `stderr`;
- one with no `loom-error` line (a signal, `ssh unreachable`, a timeout with a silent
  script) passes through as the `RemoteCommandError` it is;
- a timeout (`run_detached` gave up: exit code None) reads `timed out`;
- `check_host`'s exception wins over the result, unless it is one of `deadline_errors`
  and the script reported its own failure before it was raised.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from loom_bench.providers.runpod_ssh import ExecResult, RemoteCommandError, SshTarget
from loom_poolmgr import bootstrap
from loom_poolmgr.bootstrap import EngineStartFailed

TAIL = "INFO loading weights\nINFO still loading\n"
REPORTED = TAIL + "loom-error engine stalled: no output for 600s before it was healthy\n"


class Deadline(RuntimeError):
    """The manager's bootstrap deadline (its BootstrapTimeout)."""


class Lost(RuntimeError):
    """The pod is gone (the manager's PodLost)."""


class ScriptedPod:
    """Answers `run_detached`'s calls for one serve_engine run: the script exits `rc`
    with `stderr` (rc None: it never exits)."""

    def __init__(self, *, rc: int | None, stderr: str, stdout: str = "") -> None:
        self.rc = rc
        self.stderr = stderr
        self.stdout = stdout
        self.scripts: list[str] = []
        self.killed = False

    async def run(self, target: SshTarget, script: str, *, timeout_s: float) -> ExecResult:
        self.scripts.append(script)
        if "loom-launched" in script:
            return ExecResult(0, "loom-launched\n", "")
        if script.startswith("tail -c "):
            return ExecResult(0, self.stderr, "")
        if "loom-running" in script:
            return ExecResult(
                0, "loom-running\n" if self.rc is None else f"loom-rc {self.rc}\n", ""
            )
        if "kill -KILL" in script:
            self.killed = True
            return ExecResult(0, "", "")
        return ExecResult(0, self.stdout, "")  # the collect

    def collected(self) -> bool:
        return any('cat "$d/stdout"' in s for s in self.scripts)


def target() -> SshTarget:
    return SshTarget(host="127.0.0.1", port=22001, key_path=Path("k"), known_hosts=Path("kh"))


async def no_sleep(seconds: float) -> None:
    return None


async def alive() -> None:
    return None


async def start(
    pod: ScriptedPod,
    *,
    timeout_s: float = 600.0,
    check_host: Callable[[], Awaitable[None]] = alive,
    deadline_errors: tuple[type[Exception], ...] = (),
) -> dict[str, float]:
    return await bootstrap.start_engine(
        pod,
        target(),
        "# script\n",
        timeout_s=timeout_s,
        poll_s=5.0,
        check_host=check_host,
        sleep=no_sleep,
        deadline_errors=deadline_errors,
    )


async def test_a_reported_failure_raises_engine_start_failed() -> None:
    with pytest.raises(EngineStartFailed) as e:
        await start(ScriptedPod(rc=1, stderr=REPORTED))
    assert str(e.value) == (
        "serve_engine exited 1: engine stalled: no output for 600s before it was healthy; "
        "log: INFO loading weights | INFO still loading"
    )
    assert e.value.returncode == 1
    assert e.value.stderr == REPORTED


async def test_a_timed_out_script_that_reported_reads_timed_out() -> None:
    pod = ScriptedPod(rc=None, stderr=REPORTED)
    with pytest.raises(EngineStartFailed) as e:
        await start(pod, timeout_s=-1.0)
    assert str(e.value).startswith("serve_engine timed out: engine stalled: no output for 600s")
    assert e.value.returncode is None
    assert pod.killed


@pytest.mark.parametrize("rc", [1, 137, None])
async def test_a_failure_without_a_loom_error_line_passes_through(rc: int | None) -> None:
    stderr = "run.sh: line 140: 4242 Killed  python3 -c ...\n" if rc else ""
    with pytest.raises(RemoteCommandError) as e:
        await start(ScriptedPod(rc=rc, stderr=stderr), timeout_s=-1.0)
    assert not isinstance(e.value, EngineStartFailed)
    assert e.value.returncode == rc
    status = "timed out" if rc is None else f"exited {rc}"
    assert str(e.value) == f"serve_engine {status}: {stderr.strip()}"


async def test_unreachable_ssh_passes_through() -> None:
    class Unreachable(ScriptedPod):
        async def run(self, target: SshTarget, script: str, *, timeout_s: float) -> ExecResult:
            if "loom-launched" in script:
                return await super().run(target, script, timeout_s=timeout_s)
            return ExecResult(255, "", "ssh: connect to host: Connection timed out\n")

    with pytest.raises(RemoteCommandError) as e:
        await start(Unreachable(rc=1, stderr=REPORTED))
    assert not isinstance(e.value, EngineStartFailed)
    assert "ssh unreachable" in str(e.value)


async def test_a_reported_failure_outranks_a_deadline_raised_after_it() -> None:
    pod = ScriptedPod(rc=1, stderr=REPORTED)

    async def deadline_once_collected() -> None:
        if pod.collected():
            raise Deadline("no first token within 1200 s")

    with pytest.raises(EngineStartFailed) as e:
        await start(pod, check_host=deadline_once_collected, deadline_errors=(Deadline,))
    assert str(e.value).startswith("serve_engine exited 1: engine stalled")
    assert isinstance(e.value.__cause__, Deadline)


async def test_the_deadline_wins_without_a_reported_failure() -> None:
    pod = ScriptedPod(rc=1, stderr="Killed\n")

    async def deadline_once_collected() -> None:
        if pod.collected():
            raise Deadline("no first token within 1200 s")

    with pytest.raises(Deadline):
        await start(pod, check_host=deadline_once_collected, deadline_errors=(Deadline,))


async def test_the_deadline_wins_while_the_script_runs() -> None:
    # No result read yet: nothing to rank above the deadline.
    pod = ScriptedPod(rc=None, stderr=REPORTED)
    polls = 0

    async def deadline_on_second_poll() -> None:
        nonlocal polls
        polls += 1
        if polls >= 2:
            raise Deadline("no first token within 1200 s")

    with pytest.raises(Deadline):
        await start(pod, check_host=deadline_on_second_poll, deadline_errors=(Deadline,))


async def test_a_lost_pod_wins_over_a_reported_failure() -> None:
    pod = ScriptedPod(rc=1, stderr=REPORTED)

    async def lost_once_collected() -> None:
        if pod.collected():
            raise Lost("pod-1 is gone")

    with pytest.raises(Lost):
        await start(pod, check_host=lost_once_collected, deadline_errors=(Deadline,))


async def test_a_started_engines_facts_are_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    # The facts survive nowhere else: run_detached deletes the pod's copy of stdout.
    stdout = (
        "loom-stage first_token 5.0\n"
        "loom-sys vllm_plugins loom_sampler_warmup,other_plugin\n"
        "loom-sys engine_pythonpath /opt/loom/vllm-plugin:/usr/lib/extra\n"
        "loom-sys engine_isolation ok\n"
        "loom-sys compile_guard started 4242\n"
    )
    caplog.set_level("INFO", logger="loom_poolmgr.bootstrap")
    stages = await bootstrap.start_engine(
        ScriptedPod(rc=0, stderr="", stdout=stdout),
        target(),
        "# script\n",
        timeout_s=600.0,
        poll_s=5.0,
        check_host=alive,
        sleep=no_sleep,
        label="pod p1 (qwen3-8b)",
    )
    assert stages == {"first_token": 5.0}
    [record] = [r for r in caplog.records if "serve_engine facts" in r.getMessage()]
    assert record.levelname == "INFO"
    assert record.getMessage() == (
        "pod p1 (qwen3-8b): serve_engine facts: "
        "vllm_plugins loom_sampler_warmup,other_plugin; "
        "engine_pythonpath /opt/loom/vllm-plugin:/usr/lib/extra; "
        "engine_isolation ok; compile_guard started 4242"
    )


def test_the_last_loom_error_line_is_the_reason_and_the_tail_is_cut() -> None:
    long = "".join(f"line {i:04d} of the weights log\n" for i in range(200))
    stderr = "loom-error first\n" + long + "loom-error the reason\n"
    err = EngineStartFailed(1, "", stderr)
    message = str(err)
    assert message.startswith("serve_engine exited 1: the reason; log: ...")
    assert message.endswith("line 0199 of the weights log")
    tail = message.split("; log: ", 1)[1]
    assert len(tail) == len("...") + 300
    assert err.reason == "the reason"


def test_a_failure_with_no_loom_error_line_is_not_an_engine_start_failure() -> None:
    assert bootstrap.reported_failure(RemoteCommandError("serve_engine", 1, "", "Killed\n")) is None
    assert bootstrap.reported_failure(RemoteCommandError("serve_engine", 1, "", "")) is None
    found = bootstrap.reported_failure(RemoteCommandError("serve_engine", None, "", REPORTED))
    assert isinstance(found, EngineStartFailed)
    assert found.returncode is None
