"""C15 (docs/phase1-m4-spec.md §4): C6's replacement terminates itself at its lease while
the poolmgr container is stopped; the driver sees it go by TCP connects (three rounds in a
row refused), starts the container again on every exit path, and checks adoption (row
terminated by runpod, lease record gone, no new pod). The failure path (still answering
at epoch + 120 s) stops and terminates the pod. Offline, on `test_devstack_m4_usage_fakes`."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from test_devstack_m4_usage_fakes import Env, assert_no_secret_in_docker, usage_ctx

from loom_devstack import m4_items_usage as usage
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import NotRun, StopRequested, Trickle

LEASE_IN_S = 300.0  # the replacement's lease_until, from the clock's start
IP, SSH, PROXY = "198.51.100.8", 40022, 40443


class Pod:
    """The replacement as the probes and the poolmgr container see it."""

    def __init__(self, env: Env, *, dies_at: float | None, adopt: bool = True) -> None:
        self.env = env
        self.dies_at = dies_at  # clock seconds; None: never
        self.adopt = adopt
        self.running = True  # the poolmgr container
        self.events: list[str] = []
        self.probes: list[tuple[str, int]] = []
        self.lease_exists = True
        self.listed: list[dict[str, str]] = []
        k = env.kit
        k.runner.scripts["lease-record"] = self.lease
        k.runner.scripts["list-pods"] = lambda args, stdin: json.dumps(self.listed)
        k.runner.scripts["terminate"] = self.terminate
        k.runner.cli_hooks.insert(0, lambda argv: self.events.append(f"cli {argv[0]}"))
        inner = k.runner

        def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
            argv = list(argv)
            if argv[1] in ("stop", "start"):
                self.events.append(argv[1])
                self.running = argv[1] == "start"
                if self.running and self.adopt:
                    self.adopted()
            elif argv[1] == "exec":
                assert self.running, f"exec in a stopped container: {argv}"
            return inner(argv, stdin, timeout)

        env.ctx.poolmgr.runner = runner

    def alive(self) -> bool:
        return self.dies_at is None or self.env.kit.clock.t < self.dies_at

    def tcp(self, host: str, port: int, timeout_s: float = 5.0) -> bool:
        assert host == IP and port in (SSH, PROXY)
        self.probes.append((host, port))
        return self.alive()

    def adopted(self) -> None:
        if self.alive():
            return
        p, clock = self.env.kit.platform, self.env.kit.clock
        p.update("pod2", state="terminated", terminated_at=clock.now(), terminated_by="runpod")
        self.lease_exists = False

    def lease(self, args: list[str], stdin: str) -> str:
        assert args == ["lease-record", "pod2"]
        self.events.append("lease-record")
        return json.dumps({"bucket": True, "exists": self.lease_exists, "lease_until": None})

    def terminate(self, args: list[str], stdin: str) -> str:
        assert args == ["terminate", "pod2"]
        self.events.append("terminate")
        return '{"terminated": "pod2"}\n'


def replacement(env: Env, monkeypatch: pytest.MonkeyPatch, pod: Pod) -> None:
    p, clock = env.kit.platform, env.kit.clock
    p.update("pod1", state="terminated", terminated_at=clock.now(), terminated_by="runpod")
    row = p.add_row(
        "pod2",
        model=env.model,
        ready=True,
        public_ip=IP,
        ssh_port=SSH,
        proxy_port=PROXY,
        lease_until=clock.now() + dt.timedelta(seconds=LEASE_IN_S),
    )
    env.ctx.shared["c6_replacement"] = row
    monkeypatch.setattr(usage, "tcp_open", pod.tcp)


def test_c15_sees_the_pod_go_at_its_lease_and_checks_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=LEASE_IN_S + 4)
    replacement(env, monkeypatch, pod)
    env.ctx.trickle = Trickle(lambda: None, env.kit.clock)
    res = ItemResult("c15", "C15")
    usage.c15(env.ctx, res)
    n = res.numbers
    assert n["pod"] == "pod2"
    epoch = env.kit.clock.start + dt.timedelta(seconds=LEASE_IN_S)
    assert n["lease_epoch"] == epoch.isoformat()
    assert n["gone_after_epoch_s"] == 10.0  # the first refused round after the death
    assert n["probe_rounds"] == 34  # rounds at 0, 10, ..., 330: 31 answered, 3 refused
    assert n["row"] == {"terminated_by": "runpod", "failure": None}
    assert n["lease_record"] is False and n["rows_after"] == 0 and n["runpod_pods"] == 0
    assert pod.events[:2] == ["stop", "start"]  # nothing touched the container meanwhile
    assert pod.events.count("stop") == pod.events.count("start") == 1
    assert "terminate" not in pod.events and "cli stop" not in pod.events
    assert env.ctx.trickle.stopped and env.kit.platform.wakes_deleted == [env.model]
    assert any("H1" in note for note in res.notes)
    assert set(pod.probes) == {(IP, SSH), (IP, PROXY)}
    assert_no_secret_in_docker(env)


def test_c15_failure_path_when_the_pod_outlives_its_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=None)
    replacement(env, monkeypatch, pod)
    res = ItemResult("c15", "C15")
    with pytest.raises(AcceptanceError, match="still answers 120 s after its lease epoch"):
        usage.c15(env.ctx, res)
    assert env.kit.clock.t >= LEASE_IN_S + usage.C15_GRACE_S
    assert pod.events == ["stop", "start", "cli stop", "terminate"]
    assert res.numbers["terminated_by_driver"] == "pod2"


def test_c15_fails_on_a_pod_gone_before_its_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=100)
    replacement(env, monkeypatch, pod)
    with pytest.raises(AcceptanceError, match="before its lease epoch"):
        usage.c15(env.ctx, ItemResult("c15", "C15"))
    assert pod.events[:2] == ["stop", "start"]


def test_c15_fails_when_adoption_leaves_the_lease_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=LEASE_IN_S + 4)
    replacement(env, monkeypatch, pod)
    real = pod.adopted

    def keep_record() -> None:
        real()
        pod.lease_exists = True

    pod.adopted = keep_record  # type: ignore[method-assign]
    res = ItemResult("c15", "C15")
    with pytest.raises(AcceptanceError, match="lease record of pod2 is still there"):
        usage.c15(env.ctx, res)
    assert env.kit.clock.t >= LEASE_IN_S + usage.ADOPT_WAIT_S


def test_c15_fails_while_runpod_still_lists_the_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=LEASE_IN_S + 4)
    pod.listed = [{"id": "pod2", "name": "loom-serve-pod2", "desiredStatus": "EXITED"}]
    replacement(env, monkeypatch, pod)
    with pytest.raises(AcceptanceError, match="RunPod still lists pod2"):
        usage.c15(env.ctx, ItemResult("c15", "C15"))


def test_c15_starts_the_container_again_on_a_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=LEASE_IN_S + 4, adopt=False)
    replacement(env, monkeypatch, pod)

    def signal_at_60(t: float) -> None:
        if t >= 60:
            env.ctx.stop_signal = "SIGTERM"
            env.ctx.stop_event.set()

    env.kit.clock.on_sleep.append(signal_at_60)
    with pytest.raises(StopRequested):
        usage.c15(env.ctx, ItemResult("c15", "C15"))
    assert pod.events == ["stop", "start"] and pod.running


def test_c15_starts_the_container_again_when_its_stop_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGHUP (a dropped SSM session) during `docker stop` raises StopRequested from
    inside `poolmgr.stop()`; the container is started again all the same, so the driver's
    stop and its RunPod fallback have a container to exec in."""
    env = usage_ctx(tmp_path, monkeypatch)
    pod = Pod(env, dies_at=LEASE_IN_S + 4, adopt=False)
    replacement(env, monkeypatch, pod)
    piped = env.ctx.poolmgr.runner

    def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        out = piped(argv, stdin, timeout)
        if list(argv)[1] == "stop":
            raise StopRequested("SIGHUP")  # the handler fires while docker stop runs
        return out

    env.ctx.poolmgr.runner = runner
    with pytest.raises(StopRequested):
        usage.c15(env.ctx, ItemResult("c15", "C15"))
    assert pod.events == ["stop", "start"] and pod.running


def test_c15_is_not_run_without_c6_s_replacement_or_on_the_70b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = usage_ctx(tmp_path, monkeypatch)
    with pytest.raises(NotRun, match="no replacement"):
        usage.c15(env.ctx, ItemResult("c15", "C15"))
    env70 = usage_ctx(tmp_path / "70b", monkeypatch, phase="70b")
    with pytest.raises(NotRun, match="8B only"):
        usage.c15(env70.ctx, ItemResult("c15", "C15"))
    assert env.kit.runner.calls == [] and env70.kit.runner.calls == []
