"""`loom-m4-acceptance`'s pod items (docs/phase1-m4-spec.md §4: C7, C9, C12, C13, C14
and its renewal half, C16, C18) on the driver kit's fakes. The poolmgr container's
`m4_pod_checks` and `m4_pod_ops` are answered by `FakeBox`, which reads each call's
`M4_DATA` from the program on stdin, as the container would; the pod's answers are the
pod scripts' output format (C13's is a real run's, against a fake pod layout in a
container). The clock moves only when slept on, so nothing here waits.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from devstack_m4_driver_kit import PRICE_8B, PRICE_70B, T0, Kit, answer_manual, make_ctx

from loom_devstack import m4_items_pod as pod
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import MODEL_OF, Lead, M4Start, NotRun, SessionCtx, Tenant

M8, M70 = MODEL_OF["8b"], MODEL_OF["70b"]
EIP = "44.212.10.20"  # box_args' elastic_ip


def data_of(stdin: str) -> Any:
    """`M4_DATA` as `with_data` put it into the program text."""
    m = re.search(r"^M4_DATA = __import__\('json'\)\.loads\((.*)\)$", stdin, re.M)
    assert m is not None, "no M4_DATA in the program"
    return json.loads(json.loads(m.group(1)))


def at(seconds: float) -> dt.datetime:
    return T0 + dt.timedelta(seconds=seconds)


def epoch(seconds: float) -> int:
    return int(at(seconds).timestamp())


class FakeBox:
    """The poolmgr container's answers to `m4_pod_checks` and `m4_pod_ops`; `ssh` maps a
    marker in a pod script to its stdout (a function of the script)."""

    def __init__(self, k: Kit) -> None:
        self.k = k
        self.ssh: list[tuple[str, Callable[[str], str]]] = []
        self.ssh_data: list[dict[str, Any]] = []
        self.programs: list[str] = []
        self.sshd: dict[str, Any] = {
            "rc": 0,
            "stderr_tail": "",
            "authorized_keys": 1,
            "manager_key": True,
            "other_keys": 0,
            "config": {"PasswordAuthentication": "no", "AllowUsers": "root"},
            "sshd_procs": 1,
            "throwaway_rc": 255,
            "throwaway_stderr_tail": "Permission denied (publickey).",
        }
        self.proxy: dict[str, Any] = {"ok": True, "status": 200, "names": []}
        self.samples: Callable[[], list[list[Any]]] = list
        self.record: Callable[[str], dict[str, Any]] = lambda pod_id: {"available": False}
        self.prefix: Callable[[], dict[str, Any]] = lambda: {"available": True, "keys": []}
        self.runtime: Callable[[], dict[str, Any]] = lambda: {"available": True, "gpus": []}
        self.flags: dict[str, Any] = {
            "p6_runpod_key": True,
            "p10_lease_bucket": True,
            "mock_backend": False,
            "serving_yaml": "/etc/loom/serving/serving.yaml",
        }
        self.pods: Callable[[], list[dict[str, Any]]] = list
        # `pod-logs` (M4 D2): the data of each call, and its answer.
        self.log_calls: list[dict[str, Any]] = []
        self.logs: Callable[[dict[str, Any]], dict[str, Any]] = lambda d: {
            "rc": 0,
            "files": [
                {
                    "name": f"20261209T002500Z-{d['pod_id']}-m4-{d['label']}-engine.log",
                    "bytes": 1234,
                    "sha256": "ab" * 32,
                }
            ],
            "problems": [],
        }
        handlers: dict[str, Callable[[Any], Any]] = {
            "pod-ssh": self._pod_ssh,
            "pod-sshd": lambda d: self.sshd,
            "proxy-metrics": lambda d: self.proxy,
            "poolmgr-metrics": lambda d: {"samples": self.samples()},
            "lease-record": lambda d: self.record(d["pod_id"]),
            "lease-prefix": lambda d: self.prefix(),
            "gpu-runtime": lambda d: self.runtime(),
            "preflight": lambda d: self.flags,
            "list-pods": lambda d: self.pods(),
            "pod-logs": self._pod_logs,
        }
        for name, fn in handlers.items():
            k.runner.scripts[name] = self._wrap(fn)

    def _wrap(self, fn: Callable[[Any], Any]) -> Callable[[list[str], str], str]:
        def run(args: list[str], stdin: str) -> str:
            self.programs.append(stdin)
            return json.dumps(fn(data_of(stdin)))

        return run

    def _pod_ssh(self, d: dict[str, Any]) -> dict[str, Any]:
        self.ssh_data.append(d)
        for marker, fn in self.ssh:
            if marker in d["script"]:
                out: Any = fn(d["script"])
                if isinstance(out, dict):  # the whole answer (a non-zero rc)
                    return out
                return {"rc": 0, "stdout": out, "stderr_tail": ""}
        return {"rc": 255, "stdout": "", "stderr_tail": "Connection refused"}

    def _pod_logs(self, d: dict[str, Any]) -> dict[str, Any]:
        self.log_calls.append(d)
        return self.logs(d)

    def calls(self, name: str) -> int:
        return sum(1 for c in self.k.runner.script_calls if c and c[0] == name)


def ready_pod(k: Kit, pod_id: str = "pod1", **over: Any) -> None:
    fields: dict[str, Any] = {
        "public_ip": "198.51.100.7",
        "ssh_port": 40022,
        "proxy_port": 40001,
        "data_center": "EU-RO-1",
        "gpu_type_id": "NVIDIA L40S",
        "gpu_count": 1,
        "ready_at": at(-60),
        "lease_until": at(900),
        "stages": {
            "pod_created": 1.2,
            "pod_running": 41.0,
            "ssh_online": 63.5,
            "sshd_ready": 70.1,
            "weights_ready": 150.2,
            "engine_started": 151.0,
            "engine_healthy": 190.4,
            "first_token": 192.7,
        },
    }
    fields.update(over)
    created = fields.pop("created_at", at(-300))
    model = fields.pop("model", M8)
    k.platform.add_row(pod_id, model=model, created_at=created, ready=True, **fields)


def setup(tmp_path: Path, **kw: Any) -> tuple[SessionCtx, Kit, FakeBox]:
    ctx, k = make_ctx(tmp_path, **kw)
    return ctx, k, FakeBox(k)


# ---------------------------------------------------------------------------- C7


def test_c7_records_the_cold_start(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    ctx.shared["wake"] = {
        "status": 503,
        "code": "model_unavailable",
        "retry_after_s": "240",
        "at": at(-300).isoformat(),
    }
    box.samples = lambda: [
        ["loom_poolmgr_cold_start_seconds_count", {"model": M8, "stage": "first_token"}, 1.0],
        ["loom_poolmgr_cold_start_seconds_sum", {"model": M8, "stage": "first_token"}, 192.7],
        ["loom_poolmgr_cold_start_seconds_count", {"model": M70, "stage": "first_token"}, 9.0],
    ]
    res = ItemResult("c7", "t")
    pod.c7(ctx, res)
    n = res.numbers
    assert n["create_to_first_token_s"] == 192.7
    assert n["create_to_routable_s"] == 240.0
    assert n["data_center"] == "EU-RO-1"
    assert n["retry_after_s"] == 240.0
    assert n["stages_missing"] == []
    assert list(n["stages_s"]) == list(pod.STAGES)
    assert n["manager_histogram"] == {"first_token": {"count": 1.0, "sum_s": 192.7}}
    assert any("within plan §5's image cached 162-221 s" in x for x in res.notes)
    assert any("pod_running at 41.0 s" in x for x in res.notes)
    assert res.status == "PASS"
    assert box.programs and all("m4_pod_checks" in p for p in box.programs)


def test_c7_fails_past_the_bootstrap_timeout_and_notes_a_warm_wake(tmp_path: Path) -> None:
    ctx, k, _ = setup(tmp_path)
    ready_pod(k, created_at=at(-1500), ready_at=at(-100))
    ctx.shared["wake"] = {"status": 200, "code": None, "retry_after_s": None, "at": "x"}
    res = ItemResult("c7", "t")
    with pytest.raises(AcceptanceError, match=r"1400.0 s > bootstrap_timeout_s 1200"):
        pod.c7(ctx, res)
    assert any("not 503 model_unavailable" in x for x in res.notes)


# ---------------------------------------------------------------------------- C9


def smi_line(index: int, util: float) -> str:
    return f"2026/12/07 12:00:00.000, {index}, {util}, 40000, 46068, 280.5\n"


def test_c9_samples_every_5_s_and_the_api_every_15_s_until_c10_ends(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    ctx.shared["c10_windows"] = [(at(10), at(50))]

    def smi(script: str) -> str:
        return smi_line(0, 85.0 if 10 <= k.clock.t <= 50 else 0.0)

    box.ssh.append(("--query-gpu=timestamp", smi))
    box.runtime = lambda: {
        "available": True,
        "gpus": [{"gpu_util_percent": 80, "memory_util_percent": 87}],
    }
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 60 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    n = res.numbers
    assert len(n["samples"]) == 13  # t = 0, 5, ..., 60
    assert [s[0] for s in n["samples"]][:3] == [0.0, 5.0, 10.0]
    assert box.calls("gpu-runtime") == 5  # t = 0, 15, 30, 45, 60
    assert n["per_gpu"]["0"]["samples_under_load"] == 9
    assert n["per_gpu"]["0"]["util_mean_pct"] == 85.0
    assert n["per_gpu"]["0"]["mem_used_fraction"] == round(40000 / 46068, 3)
    assert n["api"]["available"] is True
    assert n["api_vs_smi"]["0"] == {
        "api_util_mean_pct": 80.0,
        "smi_util_mean_pct": 85.0,
        "api_minus_smi_pct": -5.0,
    }
    assert "topology" not in n  # one GPU
    assert res.status == "PASS"


def test_c9_fails_on_an_idle_gpu_and_records_a_missing_api(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path, phase="70b")
    ready_pod(k, model=M70, gpu_count=2, gpu_type_id="NVIDIA H100 80GB HBM3", price=PRICE_70B)
    box.ssh.append(("--query-gpu=timestamp", lambda s: smi_line(0, 90.0) + smi_line(1, 0.0)))
    box.ssh.append(("topo -m", lambda s: "\tGPU0\tGPU1\nGPU0\t X \tNV18\n"))
    box.runtime = lambda: {"available": False, "error": "Cannot query field gpuUtilPercent"}
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 60 else None)
    res = ItemResult("c9", "t")
    with pytest.raises(AcceptanceError, match=r"never above 0 under load on GPUs \[1\]"):
        pod.c9(ctx, res, lead)
    assert box.calls("gpu-runtime") == 3  # gives up after three answers without the fields
    assert res.numbers["api"] == {
        "available": False,
        "error": "Cannot query field gpuUtilPercent",
        "samples": [],
    }
    assert res.numbers["topology"] == ["\tGPU0\tGPU1", "GPU0\t X \tNV18"]
    assert any("not available" in x for x in res.notes)
    assert any("no measured windows" in x for x in res.notes)


def test_c9_stamps_each_sample_after_its_ssh_call_too(tmp_path: Path) -> None:
    """M4 D2: a slow SSH call shows. The fake pod answers the third call 3.5 s late; its
    samples keep the call's start as `t_s` and get the return as `t_end_s`, and a failed
    call is listed with no samples."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    ctx.shared["c10_windows"] = [(at(0), at(60))]
    n_calls = [0]

    def smi(script: str) -> str:
        n_calls[0] += 1
        if n_calls[0] == 3:
            k.clock.t += 3.5  # the call itself takes 3.5 s
        if n_calls[0] == 5:
            raise AcceptanceError("ssh to pod pod1: exit 255: timed out")
        return smi_line(0, 90.0)

    box.ssh.append(("--query-gpu=timestamp", smi))
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 30 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    n = res.numbers
    assert n["sample_fields"][-1] == "t_end_s"
    first, _, third = n["samples"][:3]
    assert first[0] == first[-1] == 0.0  # no time passes in the fake's other calls
    assert third[0] == 10.0 and third[-1] == 13.5
    assert [10.0, 13.5, 1, None, None] in n["smi_calls"]  # no pod stamps in this fake
    failed = [c for c in n["smi_calls"] if c[2] is None]
    assert len(failed) == 1 and failed[0][0] == failed[0][1]
    assert n["smi_call_max_s"] == 3.5
    assert n["errors"] == 1
    assert n["pod_clock_offset"] is None
    assert res.status == "PASS"


def test_c9_records_the_pods_clock_around_nvidia_smi(tmp_path: Path) -> None:
    """M4 D2: the pod prints its clock before and after nvidia-smi; the stamps are kept
    per call (the pod sampler's clock) and bound the pod's offset from the driver's. Here
    the pod runs 2.25 s ahead and the second call takes 0.5 s."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    n_calls = [0]

    def smi(script: str) -> str:
        assert script.startswith('echo "loom-t0 $(date +%s.%N)"\n')
        assert 'rc=$?\necho "loom-t1 $(date +%s.%N)"\nexit "$rc"' in script
        n_calls[0] += 1
        took = 0.5 if n_calls[0] == 2 else 1.0
        start = k.clock.now().timestamp() + 2.25
        k.clock.t += took
        return f"loom-t0 {start:.6f}\n" + smi_line(0, 90.0) + f"loom-t1 {start + took:.6f}\n"

    box.ssh.append(("--query-gpu=timestamp", smi))
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 12 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    n = res.numbers
    assert n["smi_call_fields"] == ["t_s", "t_end_s", "samples", "pod_t0", "pod_t1"]
    second = n["smi_calls"][1]
    assert second[2] == 1 and second[4] - second[3] == pytest.approx(0.5)
    assert second[3] == pytest.approx(at(second[0]).timestamp() + 2.25)
    # The narrowest call (0.5 s) bounds the offset: [2.25 - 0.5, 2.25].
    assert n["pod_clock_offset"] == {"lo_s": 1.75, "hi_s": 2.25}
    assert len(n["samples"]) == len(n["smi_calls"])  # the stamps are not GPU lines
    assert res.status == "PASS"


def test_c9_a_failed_nvidia_smi_is_an_error_even_with_rows_on_stdout(tmp_path: Path) -> None:
    """The stamps never hide nvidia-smi's exit status: a call whose script exits non-zero
    is an error with no sample, even when nvidia-smi printed well-formed rows first."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    ctx.shared["c10_windows"] = [(at(0), at(60))]
    n_calls = [0]

    def smi(script: str) -> Any:
        n_calls[0] += 1
        if n_calls[0] == 2:
            out = "loom-t0 1.0\n" + smi_line(0, 90.0) + "loom-t1 2.0\n"
            return {"rc": 1, "stdout": out, "stderr_tail": "NVML: Unknown Error"}
        return smi_line(0, 90.0)

    box.ssh.append(("--query-gpu=timestamp", smi))
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 12 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    n = res.numbers
    assert n["errors"] == 1
    second = n["smi_calls"][1]
    assert second[2] is None and second[3] is None  # failed: no samples, no stamps kept
    assert len(n["samples"]) == len(n["smi_calls"]) - 1
    assert any("1 nvidia-smi samples failed" in x for x in res.notes)


@pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs POSIX bash")
@pytest.mark.parametrize("smi_rc", [0, 1, 127])
def test_c9_s_pod_script_exits_with_nvidia_smi_s_status(tmp_path: Path, smi_rc: int) -> None:
    """`smi_script` run by bash as the pod runs it (`bash -s`, no `set -e`), against a
    stand-in nvidia-smi that prints a row and exits `smi_rc`: the script's status is
    nvidia-smi's, and both stamps are printed either way."""
    fake = tmp_path / "nvidia-smi"
    fake.write_text(f"#!/bin/sh\necho '0, 90, 1000, 46068, 300'\nexit {smi_rc}\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        ["bash", "-s"],
        input=pod.smi_script(),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert r.returncode == smi_rc, r.stderr
    rest, t0, t1 = pod.split_stamps(r.stdout)
    assert t0 is not None and t1 is not None and t1 >= t0
    assert rest.strip() == "0, 90, 1000, 46068, 300"


def test_c9_copies_the_pods_logs_once_c10_is_over(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.ssh.append(("--query-gpu=timestamp", lambda s: smi_line(0, 90.0)))
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 10 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    [call] = box.log_calls
    assert call["label"] == "c9" and call["pod_id"] == "pod1"
    assert (call["host"], call["port"]) == ("198.51.100.7", 40022)
    snap = res.numbers["pod_logs"]
    assert snap["fetched"] is True and snap["files"][0]["name"].endswith("-m4-c9-engine.log")
    assert res.status == "PASS"


def test_c9_s_log_copy_fits_in_the_drivers_wait_for_c9(tmp_path: Path) -> None:
    """C9 is a companion: the driver waits for it `companion_join_s` after C10 ends, then
    records it FAIL "did not return". Its log copy is cut to what is left of that wait
    (less a margin), and not made when too little is left: a slow copy never fails C9."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    assert ctx.manual_timeout_s == 300.0  # the wait: 300 + 120 = 420 s after C10 ends
    lead = Lead("c10")
    slow = {"s": 0.0}

    def smi(script: str) -> str:
        if lead.done.is_set():
            k.clock.t += slow["s"]  # the call in flight when C10 ended hangs this long
        return smi_line(0, 90.0)

    box.ssh.append(("--query-gpu=timestamp", smi))
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 10 else None)

    # A hung call of 200 s: C10 ended after the check at t=5, so 5 + 420 - 210 = 215 s are
    # left; the copy's SSH time is 215 - 30 - 60 = 125 s, its container call 185 s.
    slow["s"] = 200.0
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    [call] = box.log_calls
    assert call["timeout_s"] == pytest.approx(125.0)
    assert res.numbers["pod_logs"]["budget_s"] == pytest.approx(215.0)
    assert res.status == "PASS"

    # A hung call of 350 s: 5 + 420 - 360 = 65 s left, under the copy's least (20 + 60 +
    # 30 s): no copy.
    (tmp_path / "b").mkdir()
    ctx, k, box = setup(tmp_path / "b")
    ready_pod(k)
    lead = Lead("c10")
    box.ssh.append(("--query-gpu=timestamp", smi))
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 10 else None)
    slow["s"] = 350.0
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    assert box.log_calls == []
    snap = res.numbers["pod_logs"]
    assert snap["fetched"] is False and snap["error"].startswith("not made: 65 s left")
    assert any("not copied (information only)" in x for x in res.notes)
    assert res.status == "PASS"


def test_the_log_copy_s_timeouts() -> None:
    assert pod.pod_logs_timeout(None) == pod.POD_LOGS_TIMEOUT_S
    assert pod.pod_logs_timeout(1000.0) == pod.POD_LOGS_TIMEOUT_S
    assert pod.pod_logs_timeout(200.0) == pytest.approx(110.0)
    assert pod.pod_logs_timeout(110.0) == pytest.approx(20.0)
    assert pod.pod_logs_timeout(109.0) is None
    assert pod.pod_logs_timeout(-5.0) is None


def test_a_stop_during_the_log_copy_is_never_swallowed(tmp_path: Path) -> None:
    from loom_devstack.m4_session import StopRequested

    ctx, k, box = setup(tmp_path)
    ready_pod(k)

    def stop(d: dict[str, Any]) -> dict[str, Any]:
        raise StopRequested("SIGHUP")

    box.logs = stop
    with pytest.raises(StopRequested):
        pod.snapshot_pod_logs(ctx, ctx.ready_pod(), "c12")


def test_a_failed_log_copy_is_a_note_never_a_failure(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.ssh.append(("--query-gpu=timestamp", lambda s: smi_line(0, 90.0)))
    box.logs = lambda d: {"rc": 255, "files": [], "problems": [], "stderr_tail": "refused"}
    lead = Lead("c10")
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 10 else None)
    res = ItemResult("c9", "t")
    pod.c9(ctx, res, lead)
    assert res.status == "PASS"
    assert res.numbers["pod_logs"]["fetched"] is False
    assert "ssh exit 255" in res.numbers["pod_logs"]["error"]
    assert any("not copied (information only)" in x for x in res.notes)

    def broken(d: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("the container's script failed")

    box.logs = broken  # the module call itself fails: the same, a note
    snap = pod.snapshot_pod_logs(ctx, ctx.ready_pod(), "c12")
    assert snap["fetched"] is False and "error" in snap


# ---------------------------------------------------------------------------- C12


class FakeHttp:
    def __init__(self, status: int = 400) -> None:
        self.status = status
        self.posts: list[dict[str, Any]] = []

    def post(self, path: str, json: dict[str, Any]) -> SimpleNamespace:
        self.posts.append(json)
        return SimpleNamespace(status_code=self.status)


def with_logs(ctx: SessionCtx, logs: dict[str, str]) -> list[list[str]]:
    """The compose project's containers and their logs, behind the kit's runner."""
    inner = ctx.poolmgr.runner
    seen: list[list[str]] = []

    def run(argv: Any, stdin: str | None, timeout: float) -> tuple[int, str, str]:
        argv = list(argv)
        seen.append(argv)
        if argv[1] == "ps" and not any("service=" in a for a in argv):
            return 0, "\n".join(logs) + "\n", ""
        if argv[1] == "logs":
            return 0, logs[argv[2]], ""
        if argv[1] == "inspect":
            return 0, f"/loom-{argv[-1]}-1\n", ""
        return inner(argv, stdin, timeout)

    ctx.poolmgr.runner = run
    return seen


def grep_answer(matches: dict[str, int], sizes: dict[str, int]) -> Callable[[str], str]:
    def answer(script: str) -> str:
        out = [f"size {b} {p}" for p, b in sizes.items()]
        out += [f"count {p}:{matches.get(p, 0)}" for p in sizes]
        rc = 0 if any(matches.values()) else 1
        return "\n".join([*out, f"grep_rc {rc}"]) + "\n"

    return answer


SIZES = {
    "/var/log/loom/engine.log": 90_000,
    "/opt/loom/proxy-venv.log": 2_000,
    "/var/lib/loom/sshd.log": 500,
}


def c12_ctx(tmp_path: Path) -> tuple[SessionCtx, Kit, FakeBox]:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    ctx.tenant = Tenant("org1", "lk_live_tenantsecretkey")
    ctx.poolmgr.forbidden.add("lk_live_tenantsecretkey")
    ctx.http = FakeHttp()
    ctx.report.canaries.update({"m4canary0123456789abcdef", "lk_live_tenantsecretkey"})
    ctx.shared["c10_substrings"] = ["a Lab prompt's forty characters of text!", "two\nlines"]
    ctx.shared["pod_engine_log_bytes"] = {"pod_id": "pod1", "bytes": 10_000}
    return ctx, k, box


def test_c12_greps_the_pod_with_patterns_on_stdin_and_scans_the_containers(
    tmp_path: Path,
) -> None:
    ctx, k, box = c12_ctx(tmp_path)
    box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
    seen = with_logs(ctx, {"c1": "gateway: request ok\n", "c2": "billing: posted\n"})
    res = ItemResult("c12", "t")
    pod.c12(ctx, res)
    assert res.status == "PASS"
    n = res.numbers
    assert n["refused_request"] == {"status": 400}
    refused = ctx.http.posts[0]
    assert refused["min_tokens"] > refused["max_tokens"]
    assert refused["messages"][0]["content"].startswith("m4canary")
    script = box.ssh_data[0]["script"]
    # The canaries and the substring travel in the script's heredoc, never in an argv;
    # the tenant's key and a multi-line pattern never reach the pod.
    assert "m4canary0123456789abcdef" in script
    assert "a Lab prompt's forty characters of text!" in script
    assert "lk_live_tenantsecretkey" not in script
    assert "two\nlines" not in script
    assert n["pod_patterns"] == 3  # two canaries (one from the refused request) + 1 substring
    assert any("2 patterns not sent" in x for x in res.notes)
    flat = " ".join(" ".join(a) for a in k.runner.calls + seen)
    assert "m4canary" not in flat and "forty characters" not in flat
    assert n["pod"]["total_matches"] == 0
    assert n["engine_log_bytes"] == 90_000 and n["engine_log_bytes_at_c13"] == 10_000
    assert n["containers"] == {"containers": 2, "log_lines": 2, "hits": {}}


def test_c12_fails_on_prompt_text_in_a_pod_log_with_counts_only(tmp_path: Path) -> None:
    ctx, _, box = c12_ctx(tmp_path)
    box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({"/var/lib/loom/sshd.log": 2}, SIZES)))
    with_logs(ctx, {"c1": "fine\n"})
    res = ItemResult("c12", "t")
    with pytest.raises(AcceptanceError, match=r"pod logs .*'/var/lib/loom/sshd.log': 2"):
        pod.c12(ctx, res)
    assert res.numbers["pod"]["files"]["/var/lib/loom/sshd.log"] == {"bytes": 500, "matches": 2}


def test_c12_fails_on_a_container_log_hit_and_a_flat_engine_log(tmp_path: Path) -> None:
    ctx, _, box = c12_ctx(tmp_path)
    box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
    with_logs(ctx, {"c1": "leaked m4canary0123456789abcdef\n"})
    res = ItemResult("c12", "t")
    with pytest.raises(AcceptanceError, match=r"container logs .*'loom-c1-1': 1"):
        pod.c12(ctx, res)
    ctx2, _, box2 = c12_ctx(tmp_path / "flat")
    ctx2.shared["pod_engine_log_bytes"] = {"pod_id": "pod1", "bytes": 90_000}
    box2.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
    with_logs(ctx2, {"c1": "fine\n"})
    with pytest.raises(AcceptanceError, match="did not grow"):
        pod.c12(ctx2, ItemResult("c12", "t"))


def test_c12_fails_when_the_refused_request_is_not_refused(tmp_path: Path) -> None:
    """§4 C12's 4xx is a check (the old rule wrote a note and passed)."""
    ctx, _, box = c12_ctx(tmp_path)
    box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
    with_logs(ctx, {"c1": "fine\n"})
    ctx.http.status = 200
    with pytest.raises(AcceptanceError, match="got 200, not a 4xx"):
        pod.c12(ctx, ItemResult("c12", "t"))


def test_c12_fails_without_c13_s_engine_log_size(tmp_path: Path) -> None:
    """No size from C13 on this pod: engine.log's growth is not measured, a failure (the
    old rule wrote a note and passed)."""
    for earlier in (None, {"pod_id": "another-pod", "bytes": 10}):
        ctx, _, box = c12_ctx(tmp_path / str(bool(earlier)))
        if earlier is None:
            del ctx.shared["pod_engine_log_bytes"]
        else:
            ctx.shared["pod_engine_log_bytes"] = earlier
        box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
        with_logs(ctx, {"c1": "fine\n"})
        with pytest.raises(AcceptanceError, match="growth is not measured"):
            pod.c12(ctx, ItemResult("c12", "t"))


def test_c12_needs_the_public_client(tmp_path: Path) -> None:
    ctx, _, _ = c12_ctx(tmp_path)
    ctx.http = None
    with pytest.raises(AcceptanceError, match="no public client"):
        pod.c12(ctx, ItemResult("c12", "t"))


def test_grep_script_heredoc_terminator_avoids_the_patterns() -> None:
    s = pod.grep_script(["@END@ in a prompt", "plain"])
    end = re.search(r"<<'(M4PATTERNS_[0-9a-f]+)'", s)
    assert end is not None
    assert s.count(end.group(1)) == 2
    assert "@END@ in a prompt\nplain\n" + end.group(1) in s


# ---------------------------------------------------------------------------- C13

# A real run of `setup_script()` against a fake pod layout (python:3.12-slim as root:
# the two service users, the proxy files, a venv, listeners as loomproxy on 0.0.0.0:8443
# and as loomengine on 127.0.0.1:8000 with HF_HUB_OFFLINE=1).
SETUP_OUT = """\
sshd_path /usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
sshd_python /usr/local/bin/python3
sshd_python_version CPython 3.12.16
pid1_path /usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
pid1_python /usr/local/bin/python3
pid1_python_version CPython 3.12.16
venv_python_version CPython 3.12.16
podproxy_help_rc 0
uid loomproxy 10002 10002
uid loomengine 10003 10003
file /etc/loom/proxy/allow 600 loomproxy
file /etc/loom/proxy/ca.crt 600 loomproxy
file /etc/loom/proxy/server.crt 600 loomproxy
file /etc/loom/proxy/server.key 600 loomproxy
file /etc/loom/proxy/token 600 loomproxy
dir /opt/loom 755 root
dir /etc/loom 711 root
dir /etc/loom/proxy 700 loomproxy
listen_tool proc
listen 0.0.0.0:8443 none loomproxy
listen 127.0.0.1:8000 none loomengine
engine_user loomengine
engine_hf_offline 1
proxy_user loomproxy
proxy_from_venv 1
allow 44.212.10.20/32
engine_log_bytes 20
"""


def test_c13_passes_a_set_up_pod_and_remembers_engine_log_size(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.ssh.append(("podproxy_help_rc", lambda s: SETUP_OUT))
    res = ItemResult("c13", "t")
    pod.c13(ctx, res)
    assert res.status == "PASS", res.notes
    n = res.numbers
    assert n["uids"] == {"loomproxy": ["10002", "10002"], "loomengine": ["10003", "10003"]}
    assert n["allow"] == [f"{EIP}/32"]
    assert n["listeners"][1] == {
        "addr": "127.0.0.1",
        "port": 8000,
        "pid": "none",
        "user": "loomengine",
    }
    assert n["engine_isolation_ok"] is True and n["proxy_from_venv"] is True
    assert ctx.shared["pod_engine_log_bytes"] == {"pod_id": "pod1", "bytes": 20}
    script = box.ssh_data[0]["script"]
    # PID 1's environment is read through a filter that keeps only PATH=.
    assert "grep '^PATH='" in script and "grep -cxz 'HF_HUB_OFFLINE=1'" in script
    # The venv's --help runs as the proxy uid: root passes a 0700 parent (M4, 2026-12-05).
    assert "setpriv --reuid=10002 --regid=10002 --clear-groups" in script
    assert "@PROXY_UID@" not in script
    assert n["proxy_dirs"]["/etc/loom"] == {"mode": "711", "owner": "root"}


def test_c13_lists_every_setup_problem(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    bad = (
        SETUP_OUT.replace("file /etc/loom/proxy/token 600", "file /etc/loom/proxy/token 644")
        .replace("listen 127.0.0.1:8000 none loomengine", "listen 0.0.0.0:8000 none root")
        .replace("allow 44.212.10.20/32", "allow 0.0.0.0/0")
        .replace("engine_hf_offline 1", "engine_hf_offline 0")
        .replace("uid loomproxy 10002", "uid loomproxy 1001")
        .replace("dir /opt/loom 755 root", "dir /opt/loom 700 root")
        .replace("dir /etc/loom/proxy 700 loomproxy", "dir /etc/loom/proxy 755 loomproxy")
    )
    box.ssh.append(("podproxy_help_rc", lambda s: bad))
    res = ItemResult("c13", "t")
    with pytest.raises(AcceptanceError) as e:
        pod.c13(ctx, res)
    msg = str(e.value)
    for part in (
        "loomproxy uid ['1001', '10002'], not 10002",
        "token': {'mode': '644'",
        "the engine listens on ['0.0.0.0']",
        "port 8000 is not held by loomengine",
        "HF_HUB_OFFLINE=1 not in the engine's environment (0)",
        "the allow file holds ['0.0.0.0/0'], not exactly ['44.212.10.20/32']",
        "/opt/loom is 700 root, not root's with o+x and no g/o write",
        "/etc/loom/proxy is {'mode': '755', 'owner': 'loomproxy'}, not 700 loomproxy",
    ):
        assert part in msg


def test_c13_fails_when_engine_log_s_size_is_not_read(tmp_path: Path) -> None:
    """`stat` printing "none": C12 would have no size to judge growth from."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.ssh.append(
        (
            "podproxy_help_rc",
            lambda s: SETUP_OUT.replace("engine_log_bytes 20", "engine_log_bytes none"),
        )
    )
    with pytest.raises(AcceptanceError, match="size not read"):
        pod.c13(ctx, ItemResult("c13", "t"))
    assert "pod_engine_log_bytes" not in ctx.shared


def test_c13_notes_a_harmless_pid1_python_difference(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    other = SETUP_OUT.replace(
        "pid1_python_version CPython 3.12.16", "pid1_python_version CPython 3.10.12"
    )
    box.ssh.append(("podproxy_help_rc", lambda s: other))
    res = ItemResult("c13", "t")
    pod.c13(ctx, res)
    assert res.status == "PASS"
    assert any("harmless" in x for x in res.notes)


# ---------------------------------------------------------------------------- C14


def test_c14_checks_sshd_and_a_throwaway_key(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, lease_until=at(900))
    box.ssh.append(("cat /run/loom/lease", lambda s: f"{epoch(900)}\n"))
    box.record = lambda pod_id: {
        "available": True,
        "exists": True,
        "lease_until": at(900).isoformat(),
        "written_at": at(-100).isoformat(),
        "last_modified": at(-100).isoformat(),
    }
    res = ItemResult("c14", "t")
    pod.c14(ctx, res)
    assert res.status == "PASS"
    assert res.numbers["throwaway_login_rc"] == 255
    assert res.numbers["lease"]["pod_epoch"] == res.numbers["lease"]["row_lease_until"]
    assert res.numbers["lease"]["record_age_s"] == 100.0
    assert data_of(box.programs[0]) == {"pod_id": "pod1", "host": "198.51.100.7", "port": 40022}


def test_c14_fails_on_a_second_key_and_an_accepted_throwaway(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.sshd.update(authorized_keys=2, other_keys=1, throwaway_rc=0)
    box.sshd["config"] = {"PasswordAuthentication": "yes", "AllowUsers": "root"}
    res = ItemResult("c14", "t")
    with pytest.raises(AcceptanceError) as e:
        pod.c14(ctx, res)
    msg = str(e.value)
    assert "authorized_keys: 2 keys" in msg
    assert "PasswordAuthentication 'yes'" in msg
    assert "throwaway key's login exited 0" in msg
    assert any("lease snapshot" in x for x in res.notes)  # no lease handler: recorded


def renewal_box(k: Kit, box: FakeBox, *, renew_at: float | None, errors: float = 0) -> None:
    """The manager renews at `renew_at` (s): the pod's file, the row, the S3 record and
    the counter move together; before, the lease is the old one."""

    def renewed() -> bool:
        return renew_at is not None and k.clock.t >= renew_at

    def lease(script: str) -> str:
        return f"{epoch(1500) if renewed() else epoch(900)}\n"

    def record(pod_id: str) -> dict[str, Any]:
        until, written = (at(1500), at(renew_at or 0)) if renewed() else (at(900), at(-300))
        return {
            "available": True,
            "exists": True,
            "lease_until": until.isoformat(),
            "written_at": written.isoformat(),
        }

    box.ssh.append(("cat /run/loom/lease", lease))
    box.record = record
    box.samples = lambda: [
        ["loom_poolmgr_lease_renewals_total", {"result": "ok"}, 5.0 if renewed() else 4.0],
        ["loom_poolmgr_lease_renewals_total", {"result": "error"}, errors],
    ]

    def row(t: float) -> None:
        if renewed():
            k.platform.update("pod1", lease_until=at(1500))

    k.clock.on_sleep.append(row)


def test_c14_renewal_sees_one_renewal_everywhere(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, lease_until=at(900))
    renewal_box(k, box, renew_at=200)
    res = ItemResult("c14-renewal", "t")
    pod.c14_renewal(ctx, res, Lead("c10"))
    assert res.status == "PASS"
    n = res.numbers
    assert (n["epoch_before"], n["epoch_after"], n["moved_after_s"]) == (
        epoch(900),
        epoch(1500),
        200.0,
    )
    assert n["lease"]["record_age_s"] == 0.0
    assert n["renewals_before"] == {"ok": 4.0, "error": 0.0}
    assert n["renewals_after"] == {"ok": 5.0, "error": 0.0}


def test_c14_renewal_fails_when_the_lease_never_moves(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, lease_until=at(900))
    renewal_box(k, box, renew_at=None)
    with pytest.raises(AcceptanceError, match="did not move within 345 s"):
        pod.c14_renewal(ctx, ItemResult("c14-renewal", "t"), Lead("c10", standalone=True))
    assert k.clock.t == 360


def test_c14_renewal_fails_on_renewal_errors(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, lease_until=at(900))
    renewal_box(k, box, renew_at=100, errors=1)
    with pytest.raises(AcceptanceError, match="lease renewal errors: 1 then 1"):
        pod.c14_renewal(ctx, ItemResult("c14-renewal", "t"), Lead("c10"))


# ---------------------------------------------------------------------------- C16

VLLM_NAMES = [
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:generation_tokens",
    "vllm:generation_tokens_total",
    "vllm:prompt_tokens",
    "vllm:prompt_tokens_total",
    "vllm:time_to_first_token_seconds",
    "vllm:time_to_first_token_seconds_bucket",
    "vllm:e2e_request_latency_seconds_bucket",
    "vllm:kv_cache_usage_perc",
    "vllm:prefix_cache_hits_total",
]


def test_c16_checks_metric_names_and_gpu_fields(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k)
    box.proxy = {"ok": True, "status": 200, "names": VLLM_NAMES}
    box.ssh.append(
        (
            "--query-gpu=index,name,driver_version",
            lambda s: "gpu 0, NVIDIA L40S, 550.54.15\ncuda 12.4\n",
        )
    )
    res = ItemResult("c16", "t")
    pod.c16(ctx, res)
    assert res.status == "PASS"
    n = res.numbers
    assert all(n["required_metrics"].values())
    assert n["cache_metrics"] == ["vllm:kv_cache_usage_perc", "vllm:prefix_cache_hits_total"]
    assert (n["driver_version"], n["cuda_version"]) == ("550.54.15", "12.4")
    assert data_of(box.programs[0]) == {"model": M8, "pod_id": "pod1"}


def test_c16_fails_on_a_missing_metric_and_a_gpu_mismatch(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, gpu_count=2, gpu_type_id="NVIDIA H100 80GB HBM3")
    box.proxy = {"ok": True, "status": 200, "names": VLLM_NAMES[:4]}
    box.ssh.append(
        (
            "--query-gpu=index,name,driver_version",
            lambda s: "gpu 0, NVIDIA L40S, 550.54.15\ncuda \n",
        )
    )
    with pytest.raises(AcceptanceError) as e:
        pod.c16(ctx, ItemResult("c16", "t"))
    msg = str(e.value)
    assert "vllm:prompt_tokens_total" in msg and "vllm:e2e_request_latency_seconds" in msg
    assert "lists 1 GPUs, the pod has 2" in msg
    assert "do not match gpu_type_id 'NVIDIA H100 80GB HBM3'" in msg
    assert "CUDA version did not parse" in msg


# ---------------------------------------------------------------------------- C18

GOOD_MANUAL = {
    "volumes": 0,
    "reaper_error": False,
    "reaper_targets": 0,
    "p1a_ok": True,
    "p1b_ok": True,
    "balance_usd": "18.83",  # $20.00 at C0: a $1.17 drop
    "data_transfer_line": False,
}
BALANCE_AT_C0 = "20.00"


def stopped(ctx: SessionCtx, k: Kit, *, run_s: float = 3600) -> None:
    """A session that ran `run_s` from its C0 at T0 (which recorded the balance), then
    the driver's stop."""
    ctx.windows["c0"] = (T0, T0)
    ctx.results["c0"] = ItemResult("c0", "c0", numbers={"balance_usd": BALANCE_AT_C0})
    k.clock.sleep(run_s)
    ctx.report.stopping = ctx.stop_and_wait("end")


def test_c18_after_a_session_waits_for_runpod_and_asks_the_manual_half(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    lists = iter([[{"id": "pod1", "name": "loom-serve-pod1", "desiredStatus": "EXITED"}], []])
    box.pods = lambda: next(lists)
    answer_manual(ctx, k.clock, "c18", GOOD_MANUAL, at=k.clock.t + 15)
    res = ItemResult("c18", "t")
    pod.c18(ctx, res)
    assert res.status == "PASS"
    n = res.numbers
    assert n["session_spend_usd"] == "1.1600"  # 1 h at $1.16/h since C0
    assert n["runpod_pods"] == [] and n["runpod_settled_after_s"] == 10.0
    assert n["lease_keys"] == []
    assert n["live_rows"] == [] and n["rows_without_termination"] == []
    assert n["balance_minus_spend_usd"] == "0.0100"
    assert n["balance_drop_usd"] == "1.1700" and n["balance_at_c0_usd"] == "20.0000"
    assert n["gap_usd"] == "0.0100" and n["shortfall_usd"] == "0.0000"
    assert n["serving_mode"] == "m4"
    assert ctx.report.manual[-1]["answered"] is True
    assert "$1.1600" in ctx.report.manual[-1]["prompt"]


def test_c18_fails_on_left_pods_records_and_a_balance_gap(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path)
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    box.prefix = lambda: {"available": True, "keys": ["serving/leases/pod1"]}
    with pytest.raises(AcceptanceError, match="lease records left"):
        pod.c18(ctx, ItemResult("c18", "t"))
    assert ctx.report.manual == []  # no MANUAL wait while something is left

    ctx2, k2, _ = setup(tmp_path / "gap")
    ready_pod(k2, created_at=at(-10))
    stopped(ctx2, k2)
    answer_manual(ctx2, k2.clock, "c18", {**GOOD_MANUAL, "balance_usd": "18.00"}, at=k2.clock.t)
    with pytest.raises(AcceptanceError, match="the accrual does not match"):
        pod.c18(ctx2, ItemResult("c18", "t"))


def earlier_session(ctx: SessionCtx, name: str, shortfall: str, *, status: str = "PASS") -> None:
    doc = {
        "items": [
            {
                "item": "c18",
                "status": status,
                "numbers": {"shortfall_usd": shortfall, "manual": {"line_items": []}},
            }
        ]
    }
    ctx.acceptance_dir.mkdir(parents=True, exist_ok=True)
    (ctx.acceptance_dir / name).write_text(json.dumps(doc))


def lag(report: str, usd: str) -> dict[str, str]:
    return {"kind": pod.LINE_ITEM_KIND, "report": report, "usd": usd}


@pytest.mark.parametrize(
    ("items", "why"),
    [
        # The audit's example: an $8 drop against $3 of spend passed with any free-text item.
        (["an earlier pod 5.00"], "unknown kind"),
        ([lag("m4-70b.json", "5.00")], "not an earlier session's report"),  # this session
        ([lag("m4-8b.json", "5.00")], "more than its recorded shortfall"),
        ([lag("m4-8b.json", "-1")], "not positive"),
        ([lag("m4-8b.json", "lots")], "not a number"),
    ],
)
def test_c18_line_items_must_be_typed_priced_and_bounded(
    tmp_path: Path, items: list[Any], why: str
) -> None:
    ctx, k, _ = setup(tmp_path, phase="70b")
    ready_pod(k, model=M70, price=PRICE_70B, created_at=at(-10))
    stopped(ctx, k, run_s=1282)  # about $3.00 at $8.42/h
    earlier_session(ctx, "m4-8b.json", "0.04")
    ctx.results["c0"].numbers["balance_usd"] = "40.00"
    answer = {**GOOD_MANUAL, "balance_usd": "32.00", "line_items": items}  # an $8 drop
    answer_manual(ctx, k.clock, "c18", answer, at=k.clock.t)
    with pytest.raises(AcceptanceError, match=why):
        pod.c18(ctx, ItemResult("c18", "t"))


def test_c18_a_typed_line_item_within_the_earlier_shortfall_closes_the_gap(
    tmp_path: Path,
) -> None:
    """The 8B's C18 passed with its balance $0.04 short of its spend (RunPod posted late);
    those charges land in the 70B's window, which may claim them, and only them."""
    ctx, k, _ = setup(tmp_path, phase="70b")
    ready_pod(k, model=M70, price=PRICE_70B, created_at=at(-10))
    stopped(ctx, k, run_s=1282)
    earlier_session(ctx, "m4-8b.json", "0.0400")
    res0 = ItemResult("c18", "t")
    spend = Decimal(pod.usd(pod.spend_micros(ctx.rows(), T0, k.clock.now())))
    ctx.results["c0"].numbers["balance_usd"] = "40.00"
    balance = (
        Decimal("40.00") - spend - Decimal("0.04") - Decimal("0.03")
    )  # $0.03 left: within tolerance
    answer = {**GOOD_MANUAL, "balance_usd": str(balance), "line_items": [lag("m4-8b.json", "0.04")]}
    answer_manual(ctx, k.clock, "c18", answer, at=k.clock.t)
    pod.c18(ctx, res0)
    assert res0.status == "PASS"
    assert res0.numbers["line_items_usd"] == "0.0400" and res0.numbers["gap_usd"] == "0.0300"
    # The same claim against an 8B whose C18 did not pass: no recorded shortfall, refused.
    ctx2, k2, _ = setup(tmp_path / "twice", phase="70b")
    ready_pod(k2, model=M70, price=PRICE_70B, created_at=at(-10))
    stopped(ctx2, k2, run_s=1282)
    earlier_session(ctx2, "m4-8b.json", "0.0400", status="FAIL")
    ctx2.results["c0"].numbers["balance_usd"] = "40.00"
    answer_manual(ctx2, k2.clock, "c18", answer, at=k2.clock.t)
    with pytest.raises(AcceptanceError, match="no passed C18 with a recorded shortfall"):
        pod.c18(ctx2, ItemResult("c18", "t"))


def test_c18_without_the_c0_balance_fails(tmp_path: Path) -> None:
    ctx, k, _ = setup(tmp_path)
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    ctx.results["c0"].numbers.pop("balance_usd")
    answer_manual(ctx, k.clock, "c18", GOOD_MANUAL, at=k.clock.t)
    with pytest.raises(AcceptanceError, match="no balance recorded at this session's C0"):
        pod.c18(ctx, ItemResult("c18", "t"))


def test_c18_manual_timeout_is_not_run_with_the_automated_numbers(tmp_path: Path) -> None:
    ctx, k, _ = setup(tmp_path)
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    res = ItemResult("c18", "t")
    with pytest.raises(NotRun, match="MANUAL c18"):
        pod.c18(ctx, res)
    assert res.numbers["runpod_pods"] == [] and res.numbers["lease_keys"] == []


def test_c18_in_the_rehearsal_skips_runpod_and_the_manual_half(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path, phase="rehearse")
    ready_pod(k, price=0)
    box.flags.update(p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True)
    stopped(ctx, k)
    res = ItemResult("c18", "t")
    pod.c18(ctx, res)
    assert res.status == "PASS"
    assert box.calls("list-pods") == 0 and box.calls("lease-prefix") == 0
    assert ctx.report.manual == []


def test_teardown_in_an_m4_mode_asks_for_the_switch(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path, phase="teardown", start=M4Start(started_at=at(-7200)))
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    with pytest.raises(AcceptanceError, match="not in mode m3 yet"):
        pod.c18(ctx, ItemResult("c18", "t"))
    assert box.calls("list-pods") == 1


def write_c18_report(ctx: SessionCtx, name: str, checked: dt.datetime) -> None:
    doc = {
        "items": [
            {
                "item": "c18",
                "numbers": {"checked_at": checked.isoformat(), "runpod_pods": [], "lease_keys": []},
            }
        ]
    }
    ctx.acceptance_dir.mkdir(parents=True, exist_ok=True)
    (ctx.acceptance_dir / name).write_text(json.dumps(doc))


def test_teardown_in_mode_m3_uses_the_last_c18_that_listed_runpod(tmp_path: Path) -> None:
    base = M4Start(
        started_at=at(-7200), balance_baseline_usd=Decimal("20"), balance_baseline_at=at(-7200)
    )
    ctx, k, box = setup(tmp_path, phase="teardown", start=base)
    ready_pod(k, created_at=at(-10))
    box.flags.update(p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True)
    stopped(ctx, k)
    with pytest.raises(AcceptanceError, match="no earlier C18"):
        pod.c18(ctx, ItemResult("c18", "t"))
    write_c18_report(ctx, "m4-70b.json", at(100))  # before the pod ended (t = 3600)
    with pytest.raises(AcceptanceError, match="no earlier C18"):
        pod.c18(ctx, ItemResult("c18", "t"))
    write_c18_report(ctx, "m4-teardown.json", at(3700))
    answer_manual(ctx, k.clock, "c18", GOOD_MANUAL, at=k.clock.t)
    res = ItemResult("c18", "t")
    pod.c18(ctx, res)
    assert res.status == "PASS"
    assert res.numbers["earlier_c18"] == {
        "file": "m4-teardown.json",
        "checked_at": at(3700).isoformat(),
    }
    # M4's spend since the balance recorded at its first paid C0: the row's 3610 s.
    assert res.numbers["session_spend_usd"] == "1.1632"
    assert res.numbers["balance_baseline_usd"] == "20"
    assert box.calls("list-pods") == 0
    assert "since M4's first paid C0" in ctx.report.manual[-1]["prompt"]


def test_teardown_takes_no_line_items_and_needs_the_baseline(tmp_path: Path) -> None:
    """The teardown's window holds M4's whole spend since the first paid C0's balance:
    nothing can be explained away by a line item; without that balance it fails (never
    an assumed $50)."""
    base = M4Start(
        started_at=at(-7200), balance_baseline_usd=Decimal("20"), balance_baseline_at=at(-7200)
    )
    ctx, k, box = setup(tmp_path, phase="teardown", start=base)
    ready_pod(k, created_at=at(-10))
    box.flags.update(p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True)
    stopped(ctx, k)
    write_c18_report(ctx, "m4-teardown.json", at(3700))
    items = {**GOOD_MANUAL, "line_items": [lag("m4-8b.json", "0.01")]}
    answer_manual(ctx, k.clock, "c18", items, at=k.clock.t)
    with pytest.raises(AcceptanceError, match="line items in the teardown"):
        pod.c18(ctx, ItemResult("c18", "t"))
    ctx2, k2, box2 = setup(
        tmp_path / "nobase", phase="teardown", start=M4Start(started_at=at(-7200))
    )
    ready_pod(k2, created_at=at(-10))
    box2.flags.update(p6_runpod_key=False, p10_lease_bucket=False, mock_backend=True)
    stopped(ctx2, k2)
    write_c18_report(ctx2, "m4-teardown.json", at(3700))
    answer_manual(ctx2, k2.clock, "c18", GOOD_MANUAL, at=k2.clock.t)
    with pytest.raises(AcceptanceError, match="no balance recorded at M4's first paid C0"):
        pod.c18(ctx2, ItemResult("c18", "t"))


def test_c18_in_a_paid_session_needs_the_runpod_key(tmp_path: Path) -> None:
    ctx, k, box = setup(tmp_path, phase="70b")
    ready_pod(k, model=M70, price=PRICE_70B, created_at=at(-10))
    box.flags.update(p6_runpod_key=False)
    stopped(ctx, k, run_s=60)
    with pytest.raises(AcceptanceError, match="no RunPod key"):
        pod.c18(ctx, ItemResult("c18", "t"))


def test_items_never_put_a_secret_in_argv(tmp_path: Path) -> None:
    ctx, k, box = c12_ctx(tmp_path)
    box.ssh.append(("grep -r -a -c -H -F -f -", grep_answer({}, SIZES)))
    with_logs(ctx, {"c1": "x\n"})
    pod.c12(ctx, ItemResult("c12", "t"))
    for argv in k.runner.calls:
        assert not any("lk_live_tenantsecretkey" in a for a in argv)
    assert all("lk_live_tenantsecretkey" not in (s or "") for s in k.runner.stdins)
    assert PRICE_8B  # the kit's prices are what the rows carry


# ---------------------------------------------------------------------------- in a session


def test_the_pod_items_run_in_the_drivers_session(tmp_path: Path) -> None:
    """`run_session` with the default table: C7 after the driver's wait, C13, C14, C16,
    C14's renewal half standalone in C10's place, then C18 after the stop."""
    from loom_devstack import m4_acceptance as m4

    ctx, k, box = setup(tmp_path, start=M4Start(started_at=T0))
    ready_pod(k, created_at=at(-250), ready_at=at(-10), lease_until=at(900))
    box.ssh.append(("podproxy_help_rc", lambda s: SETUP_OUT))
    box.ssh.append(
        (
            "--query-gpu=index,name,driver_version",
            lambda s: "gpu 0, NVIDIA L40S, 550.54.15\ncuda 12.4\n",
        )
    )
    box.proxy = {"ok": True, "status": 200, "names": VLLM_NAMES}
    renewal_box(k, box, renew_at=120)
    answer = ctx.manual_path("c18")

    def operator(t: float) -> None:  # answers once C18 asks (an earlier file is stale)
        if any(m["name"] == "c18" for m in ctx.report.manual):
            answer.parent.mkdir(parents=True, exist_ok=True)
            answer.write_text(json.dumps({**GOOD_MANUAL, "balance_usd": "19.96"}))
            k.clock.on_sleep.remove(operator)

    k.clock.on_sleep.append(operator)
    table = m4.default_table()
    table.items["c0"] = lambda ctx, res: res.numbers.update(balance_usd=BALANCE_AT_C0)
    m4.run_session(ctx, m4.select_items("8b", "c13,c14,c16"), table)
    got = {i.item: i for i in ctx.report.items}
    assert list(got) == ["c0", "c7", "c13", "c14", "c16", m4.RENEWAL, "c18"]
    bad = {i: (r.status, r.notes) for i, r in got.items() if r.status != "PASS"}
    assert not bad, bad
    # Every item it ran passed; an `--only` run is incomplete as a session (exit 4).
    assert ctx.report.stop is None and not ctx.report.failed and ctx.report.exit_code == 4
    assert got["c18"].numbers["session_spend_usd"] != "0.0000"


def test_c14_renewal_fails_on_a_refused_lease_read(tmp_path: Path) -> None:
    """lease-record gives a failed S3 call's code only (never its message, which holds
    the account id); C14 reports the code, not a missing record."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k, lease_until=at(900))
    renewal_box(k, box, renew_at=100)
    box.record = lambda pod_id: {"available": True, "error": "AccessDenied"}
    with pytest.raises(AcceptanceError, match="reading serving/leases/pod1 failed: AccessDenied"):
        pod.c14_renewal(ctx, ItemResult("c14-renewal", "t"), Lead("c10"))


def test_c18_fails_when_the_lease_prefix_cannot_be_listed(tmp_path: Path) -> None:
    """A refused list is a failure, not an empty prefix."""
    ctx, k, box = setup(tmp_path)
    ready_pod(k, created_at=at(-10))
    stopped(ctx, k)
    box.prefix = lambda: {"available": True, "error": "AccessDenied"}
    res = ItemResult("c18", "t")
    with pytest.raises(AcceptanceError, match="listing the lease prefix failed: AccessDenied"):
        pod.c18(ctx, res)
    assert res.numbers["lease_keys"] is None


@pytest.mark.parametrize("claimed_by", ["m4-70b.2026-12-08T10-00-00Z.json", "m4-70b-only-c18.json"])
def test_c18_a_shortfall_claimed_by_an_earlier_70b_run_is_not_claimed_again(
    tmp_path: Path, claimed_by: str
) -> None:
    """A re-run 70B: the first 70B's report (moved aside) already claimed the 8B's $0.04
    of late charges; they posted once, so the re-run may not claim them again."""
    ctx, k, _ = setup(tmp_path, phase="70b")
    ready_pod(k, model=M70, price=PRICE_70B, created_at=at(-10))
    stopped(ctx, k, run_s=1282)
    earlier_session(ctx, "m4-8b.json", "0.0400")
    earlier = {
        "items": [
            {
                "item": "c18",
                "status": "FAIL",  # a claim counts whatever its report's verdict
                "numbers": {"manual": {"line_items": [lag("m4-8b.json", "0.03")]}},
            }
        ]
    }
    (ctx.acceptance_dir / claimed_by).write_text(json.dumps(earlier))
    ctx.results["c0"].numbers["balance_usd"] = "40.00"
    spend = Decimal(pod.usd(pod.spend_micros(ctx.rows(), T0, k.clock.now())))
    balance = Decimal("40.00") - spend - Decimal("0.04")
    answer = {**GOOD_MANUAL, "balance_usd": str(balance), "line_items": [lag("m4-8b.json", "0.04")]}
    answer_manual(ctx, k.clock, "c18", answer, at=k.clock.t)
    with pytest.raises(AcceptanceError, match=r"recorded shortfall left \(\$0\.0100\)"):
        pod.c18(ctx, ItemResult("c18", "t"))
    assert pod.claiming_reports(ctx, "m4-8b.json", "m4-70b.json") == [claimed_by]
