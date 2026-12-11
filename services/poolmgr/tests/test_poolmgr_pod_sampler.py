"""The serving pod's 1 s sampler (`loom_poolmgr/scripts/pod_sampler.py`; M4 decision D2,
2026-12-09: the next 8B session records on the pod why the engine paused). Measurement
only: no gate reads it.

- Its parsers: an nvidia-smi CSV line per field set (unavailable values are None, a line
  with the wrong field count is dropped), the engine's Prometheus text (summed over
  labels, only the kept names), cgroup `cpu.stat` and pressure files, `/proc/<pid>/stat`
  with a command name holding spaces and parentheses, the cgroup paths of v2 and v1.
- Its output is bounded: past `max_bytes` the file becomes `.1` and a new one starts;
  no file ever grows past the bound.
- serve_engine gets exactly this file's source (`SAMPLER_B64`).
- On Linux, as a process (`python -I -c <source>`, as serve_engine runs it) against a
  stand-in nvidia-smi and a stand-in engine: one line a second with the GPU rows, the
  engine's metrics and the engine session's processes; an nvidia-smi without the newer
  reasons field falls back to the older name; it exits with a `stop` line when the
  engine is gone. As root with the real uids: the podroot test.
- Part 3 of the pod fix (the C10 FAIL of 2026-12-10; the diagnosis's fix 8): the start
  line names the GPU (uuid, PCI bus id, power limits, max SM clock; a field the driver
  refuses is null), the host's CPU model and MHz, and only the allowed RunPod variables;
  SIGUSR1 pauses all sampling (its nvidia-smi child is terminated) with one `pause` line,
  SIGUSR2 resumes it with one more, and the files written meanwhile are named after.
"""

from __future__ import annotations

import base64
import http.server
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from loom_poolmgr import bootstrap, scripts
from loom_poolmgr.scripts import pod_sampler as ps

LINUX = sys.platform.startswith("linux")
BASH = shutil.which("bash")
WAIT_S = 60.0  # a bound for a broken sampler; each wait ends on what it waits for


# ---------------------------------------------------------------------------- parsers


def test_an_smi_line_per_field_set() -> None:
    fields = ps.SMI_FIELD_SETS[0]
    line = (
        "2026/12/09 00:21:50.123, 0, 100, 42, 41511, 46068, 61, 312.40, 2520, 9001, P0, "
        "0x0000000000000001"
    )
    row = ps.parse_smi_line(line, fields)
    assert row == {
        "smi_t": "2026/12/09 00:21:50.123",
        "i": 0,
        "util": 100,
        "mem_util": 42,
        "mem_mib": 41511,
        "mem_total_mib": 46068,
        "temp_c": 61,
        "power_w": 312.4,
        "sm_mhz": 2520,
        "mem_mhz": 9001,
        "pstate": "P0",
        "reasons": "0x0000000000000001",
    }
    older = ps.parse_smi_line(line, ps.SMI_FIELD_SETS[1])
    assert older is not None and older["reasons"] == "0x0000000000000001"
    na = line.replace("312.40", "[N/A]")
    assert ps.parse_smi_line(na, fields)["power_w"] is None
    assert ps.parse_smi_line("Field is not a valid field to query.", fields) is None
    assert ps.parse_smi_line(line.replace(", 0, 100", ", x, 100"), fields) is None


def test_the_engines_metrics_are_summed_over_labels_and_only_the_kept_ones() -> None:
    text = "\n".join(
        [
            "# HELP vllm:num_requests_running Number of requests.",
            "# TYPE vllm:num_requests_running gauge",
            'vllm:num_requests_running{engine="0",model_name="qwen3-8b"} 3.0',
            'vllm:num_requests_running{engine="1",model_name="qwen3-8b"} 2.0',
            'vllm:num_requests_waiting{model_name="qwen3-8b"} 1.0',
            'vllm:kv_cache_usage_perc{model_name="qwen3-8b"} 0.42',
            'vllm:num_preemptions_total{model_name="qwen3-8b"} 7.0',
            'vllm:time_to_first_token_seconds_bucket{le="0.5"} 9.0',
            "vllm:time_to_first_token_seconds_sum 1.5",
            "vllm:time_to_first_token_seconds_count 9.0",
            "vllm:cache_config_info 1.0",
            "process_cpu_seconds_total 12.0",
            "vllm:num_requests_running{bad} not-a-number",
        ]
    )
    assert ps.parse_metrics(text) == {
        "num_requests_running": 5.0,
        "num_requests_waiting": 1.0,
        "kv_cache_usage_perc": 0.42,
        "num_preemptions_total": 7.0,
        "time_to_first_token_seconds_sum": 1.5,
        "time_to_first_token_seconds_count": 9.0,
    }


def test_cgroup_and_pressure_files() -> None:
    stat = "usage_usec 1000\nuser_usec 600\nnr_periods 50\nnr_throttled 3\nthrottled_usec 1200\n"
    assert ps.parse_flat(stat)["nr_throttled"] == 3
    assert ps.parse_flat(stat)["throttled_usec"] == 1200
    psi = (
        "some avg10=1.50 avg60=0.20 avg300=0.00 total=123456\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=99\n"
    )
    assert ps.parse_psi(psi) == {
        "some_avg10": 1.5,
        "some_total": 123456.0,
        "full_avg10": 0.0,
        "full_total": 99.0,
    }
    assert ps.cgroup_dirs("0::/\n") == ["/sys/fs/cgroup"]
    assert ps.cgroup_dirs("0::/kubepods/pod1\n") == [
        "/sys/fs/cgroup/kubepods/pod1",
        "/sys/fs/cgroup",
    ]
    v1 = "12:memory:/docker/abc\n4:cpu,cpuacct:/docker/abc\n1:name=systemd:/docker/abc\n"
    assert ps.cgroup_dirs(v1) == [
        "/sys/fs/cgroup/memory/docker/abc",
        "/sys/fs/cgroup/cpu,cpuacct/docker/abc",
        "/sys/fs/cgroup",
    ]


def test_a_proc_stat_line_with_a_hard_command_name() -> None:
    # Fields: pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt
    # cmajflt utime stime cutime cstime priority nice num_threads itrealvalue starttime
    # vsize rss ...
    line = (
        "4242 (VLLM::Engine (core)) S 1 4200 4200 0 -1 4194560 10 0 3 0 750 125 0 0 39 19 57 0 "
        "100 9999 2048 0"
    )
    assert ps.parse_proc_stat(line) == ("VLLM::Engine (core)", "S", 4200, 875, 57, 2048, 3)
    assert ps.parse_schedstat("123456789 2000000 40\n") == (123456789, 2000000)
    assert ps.parse_schedstat("") is None
    assert ps.parse_proc_stat("garbage") is None


def test_a_zombie_or_missing_engine_is_gone(tmp_path: Path) -> None:
    """The engine's parent may not reap it at once: a zombie counts as gone, so the
    sampler never outlives its engine."""
    for pid, state in ((10, "S"), (11, "Z"), (12, "R")):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(
            f"{pid} (vllm) {state} 1 {pid} {pid} 0 -1 0 0 0 0 0 5 5 0 0 20 0 3 0 1 1 1 0\n"
        )
    assert ps.alive(10, proc=str(tmp_path)) and ps.alive(12, proc=str(tmp_path))
    assert not ps.alive(11, proc=str(tmp_path))
    assert not ps.alive(13, proc=str(tmp_path))


def test_numbers_from_the_tools() -> None:
    assert ps.number(" 42 ") == 42
    assert ps.number("312.40") == 312.4
    assert ps.number("[Not Supported]") is None
    assert ps.number("P0") == "P0"


def test_the_output_never_grows_past_its_bound(tmp_path: Path) -> None:
    out = ps.Output(tmp_path, max_bytes=1000)
    for i in range(100):
        out.write({"kind": "s", "t": i, "pad": "x" * 80})
    out.close()
    cur, old = tmp_path / ps.FILE_NAME, tmp_path / (ps.FILE_NAME + ".1")
    assert cur.stat().st_size <= 1000 and old.stat().st_size <= 1000
    lines = [json.loads(x) for x in old.read_text().splitlines() + cur.read_text().splitlines()]
    ts = [x["t"] for x in lines]
    assert ts == list(range(ts[0], 100))  # the newest kept, in order, whole lines
    assert len(list(tmp_path.iterdir())) == 2


def test_serve_engine_gets_this_files_source() -> None:
    source = (Path(ps.__file__)).read_text().replace("\r\n", "\n")
    assert base64.b64decode(scripts.sampler_b64()).decode() == source
    assert "\n" not in scripts.sampler_b64()
    rendered = bootstrap.engine_script(
        _deployment(), stall_s=600, ready_timeout_s=1800, start_timeout_s=1080
    )
    assert scripts.script_var(rendered, "SAMPLER_B64") == scripts.sampler_b64()


def _deployment() -> bootstrap.Deployment:
    from poolmgr_fakes import deployment, serving_config

    config = serving_config(["qwen3-8b"])
    return deployment(config, "qwen3-8b")


# ---------------------------------------------------------------------------- as a process

FAKE_SMI = r"""#!/bin/bash
q=""; loop=0
for a in "$@"; do
  case "$a" in
    --query-gpu=*) q="${a#--query-gpu=}" ;;
    -lms) loop=1 ;;
  esac
done
case ",$q," in *",@REFUSE@,"*)
  echo "Field \"@REFUSE@\" is not a valid field to query." >&2; exit 2 ;;
esac
row() {
  local f out=() i=$1
  IFS=, read -ra f <<<"$q"
  for x in "${f[@]}"; do
    case "$x" in
      timestamp) out+=("2026/12/09 00:21:50.123") ;;
      index) out+=("$i") ;;
      pstate) out+=("P0") ;;
      clocks_*reasons.active) out+=("0x0000000000000004") ;;
      power.draw) out+=("[N/A]") ;;
      *) out+=("4$i") ;;
    esac
  done
  local IFS=,
  echo "${out[*]}"
}
if [ "$loop" = 1 ]; then
  while :; do row 0; row 1; sleep 0.25; done
fi
row 0
row 1
"""

METRICS = (
    'vllm:num_requests_running{model_name="qwen3-8b"} 4.0\n'
    'vllm:num_requests_waiting{model_name="qwen3-8b"} 0.0\n'
    'vllm:kv_cache_usage_perc{model_name="qwen3-8b"} 0.25\n'
)


class _Metrics(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = METRICS.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: object) -> None:
        pass


@pytest.fixture
def engine_http() -> Iterator[int]:
    """A stand-in engine's /metrics; the server holds its port while the test runs."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Metrics)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def _lines(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    return [json.loads(x) for x in text.splitlines() if x.endswith("}")]


def _run_sampler(
    tmp_path: Path, port: int, refuse: str, env: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    smi = tmp_path / "nvidia-smi"
    smi.write_text(FAKE_SMI.replace("@REFUSE@", refuse))
    smi.chmod(0o755)
    out = tmp_path / "out"
    out.mkdir()
    engine = subprocess.Popen(["sleep", "600"], start_new_session=True)
    argv = [sys.executable, "-I", "-c", scripts.sampler_source()]
    argv += ["--engine-pid", str(engine.pid), "--port", str(port), "--out", str(out)]
    home = tmp_path / "engine-home"  # a watched directory (compile caches)
    home.mkdir()
    argv += ["--smi", str(smi), "--watch", f"{home},{tmp_path / 'absent'}"]
    sampler = subprocess.Popen(argv, stderr=subprocess.PIPE, text=True, env=env)
    path = out / ps.FILE_NAME
    written = False
    try:
        deadline = time.monotonic() + WAIT_S
        while True:
            lines = _lines(path)
            got = [x for x in lines if x.get("kind") == "s" and x.get("gpu") and x.get("vllm")]
            if got and not written:
                (home / "triton").mkdir()
                (home / "triton" / "compiled.bin").write_bytes(b"x" * 10)
                written = True
            if len(got) >= 3 and any("new_files" in x for x in lines):
                break
            assert sampler.poll() is None, sampler.stderr.read() if sampler.stderr else ""
            assert time.monotonic() < deadline, f"no 3 full lines in {WAIT_S} s: {_lines(path)}"
            time.sleep(0.2)
    finally:
        os.killpg(engine.pid, signal.SIGKILL)
        engine.wait(10)
    assert sampler.wait(WAIT_S) == 0  # it noticed the engine is gone
    return _lines(path)


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, cgroups, process groups")
def test_the_sampler_writes_a_line_a_second_and_stops_with_the_engine(
    tmp_path: Path, engine_http: int
) -> None:
    lines = _run_sampler(tmp_path, engine_http, refuse="none.such")
    start, stop = lines[0], lines[-1]
    assert start["kind"] == "start" and start["version"] == ps.VERSION
    assert start["uid"] == os.getuid() and isinstance(start["clk_tck"], int)
    assert stop == {"kind": "stop", "t": stop["t"], "why": "the engine is gone"}
    samples = [x for x in lines if x.get("kind") == "s"]
    full = [x for x in samples if x.get("gpu") and x.get("vllm")]
    first = full[0]
    assert {g["i"] for g in first["gpu"]} == {0, 1}  # every line nvidia-smi printed since
    gpu0 = first["gpu"][0]
    assert gpu0["reasons"] == "0x0000000000000004" and gpu0["power_w"] is None
    assert gpu0["sm_mhz"] == 40 and gpu0["pstate"] == "P0"
    assert first["vllm"] == {
        "num_requests_running": 4.0,
        "num_requests_waiting": 0.0,
        "kv_cache_usage_perc": 0.25,
    }
    assert isinstance(first["vllm_ms"], float) and first["smi_age_s"] is not None
    assert any("smi_fields" in x for x in samples)
    # The engine's session: the stand-in `sleep` is its only process.
    assert [p[1] for p in first["procs"]] == ["sleep"]
    # Its one thread: listed the first time (new), with its run-queue counters.
    [thread] = [t for t in samples[0]["threads"] if t[1] == first["procs"][0][0]]
    assert thread[2] == "sleep" and thread[5] >= 0 and thread[6] >= 0
    # A file written under a watched directory is named in a later line.
    files = [x["new_files"] for x in samples if "new_files" in x]
    assert files and any(p.endswith("compiled.bin") for f in files for _, _, p in f["newest"])
    assert "vllm:num_requests_running" in next(
        x["vllm_names"] for x in samples if "vllm_names" in x
    )
    assert isinstance(first["host_cpu"], list) and isinstance(first["load"], list)
    # Its own cost: its CPU so far, its ended children's (the field-set probes), and the
    # running nvidia-smi loop's ticks once it runs.
    last = samples[-1]["self"]
    assert last["cpu_s"] >= 0 and last["children_cpu_s"] >= 0
    assert isinstance(last["smi_ticks"], int)
    # (A timed wait may end a hair before its deadline: late_ms is then -0.0 or so.)
    assert all(x["late_ms"] > -1.0 and x["took_ms"] >= 0 for x in samples)
    # One line per scheduled slot, the slots at least a second apart (never a burst),
    # whatever the load on the machine: the schedule, not the wall clock's gaps.
    slots = [float(x["slot"]) for x in samples]
    gaps = [b - a for a, b in itertools.pairwise(slots)]
    assert gaps and min(gaps) >= ps.EVERY_S - 0.002, gaps


def test_the_schedule_never_bursts_after_a_late_line() -> None:
    """`next_slot`: on time, a second on; late by under a second, still the old schedule
    (the next slot is a second after the last one, not after the wake); late by a second
    or more, a second from now. Every two slots are at least a second apart."""
    assert ps.next_slot(10.0, 10.2) == 11.0
    assert ps.next_slot(10.0, 10.9) == 11.0
    assert ps.next_slot(10.0, 11.0) == 12.0
    assert ps.next_slot(10.0, 13.5) == 14.5
    slot, now = 0.0, 0.0
    for late in (0.0, 0.6, 0.0, 2.5, 0.99, 0.0, 1.0):
        now = max(now, slot) + late
        nxt = ps.next_slot(slot, now)
        assert nxt - slot >= ps.EVERY_S and nxt > now
        slot = nxt


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, cgroups, process groups")
def test_an_older_driver_falls_back_to_the_throttle_reasons_name(
    tmp_path: Path, engine_http: int
) -> None:
    lines = _run_sampler(tmp_path, engine_http, refuse="clocks_event_reasons.active")
    named = [x["smi_fields"] for x in lines if "smi_fields" in x]
    assert named and named[0][-1] == "clocks_throttle_reasons.active"
    full = [x for x in lines if x.get("kind") == "s" and x.get("gpu")]
    assert full[0]["gpu"][0]["reasons"] == "0x0000000000000004"


# ---------------------------------------------------------------------------- part 3: host facts

CPUINFO_X86 = """processor\t: 0
vendor_id\t: AuthenticAMD
model name\t: AMD EPYC 9354 32-Core Processor
cpu MHz\t\t: 3249.998

processor\t: 1
vendor_id\t: AuthenticAMD
model name\t: AMD EPYC 9354 32-Core Processor
cpu MHz\t\t: 1500.000
"""

CPUINFO_ARM = """processor\t: 0
BogoMIPS\t: 2000.00
CPU part\t: 0xd4f

processor\t: 1
BogoMIPS\t: 2000.00
CPU part\t: 0xd4f
"""


def test_the_hosts_cpu_model_and_mhz() -> None:
    assert ps.cpu_facts(CPUINFO_X86) == {
        "model": "AMD EPYC 9354 32-Core Processor",
        "models": 1,
        "cpus": 2,
        "mhz_min": 1500.0,
        "mhz_max": 3249.998,
        "mhz_mean": 2375.0,
    }
    # An arm64 host names no model and no MHz: null, never a guess.
    assert ps.cpu_facts(CPUINFO_ARM) == {
        "model": None,
        "models": 0,
        "cpus": 2,
        "mhz_min": None,
        "mhz_max": None,
        "mhz_mean": None,
    }
    assert ps.cpu_facts("") is None


def test_only_the_allowed_runpod_variables_reach_the_start_line() -> None:
    environ = {
        "RUNPOD_DC_ID": "US-TX-3",
        "RUNPOD_POD_ID": "fakepod000001",
        "RUNPOD_POD_HOSTNAME": "fakepod000001-64410b5e",
        "RUNPOD_GPU_COUNT": "1",
        "RUNPOD_CPU_COUNT": "16",
        "RUNPOD_API_KEY": "rpa_SECRETSECRETSECRET",
        "RUNPOD_PUBLIC_IP": "203.0.113.9",
        "RUNPOD_TCP_PORT_22": "22022",
        "PUBLIC_KEY": "ssh-ed25519 AAAA",
        "RUNPOD_VOLUME_ID": "",
    }
    assert ps.pod_env(environ) == {
        "RUNPOD_DC_ID": "US-TX-3",
        "RUNPOD_POD_ID": "fakepod000001",
        "RUNPOD_POD_HOSTNAME": "fakepod000001-64410b5e",
        "RUNPOD_GPU_COUNT": "1",
        "RUNPOD_CPU_COUNT": "16",
    }


def test_serve_engine_passes_exactly_the_allowed_names() -> None:
    """serve_engine (root) reads the allowed names from PID 1's environment and hands them
    to the sampler; its list is the sampler's own."""
    text = (Path(ps.__file__).parent / "serve_engine.sh").read_text()
    m = re.search(r"^  for name in ((?:RUNPOD_\w+ ?)+); do$", text, re.M)
    assert m, "serve_engine's allow-list loop"
    assert tuple(m.group(1).split()) == ps.POD_ENV_ALLOW


def test_gpu_facts_name_each_gpu_and_null_a_refused_field() -> None:
    answers: dict[str, str | None] = {
        "uuid": "0, GPU-1b2c\n1, GPU-3d4e\n",
        "pci.bus_id": "0, 00000000:01:00.0\n1, 00000000:41:00.0\n",
        "power.limit": "0, 350.00\n1, [N/A]\n",
        "enforced.power.limit": "0, 350.00\n1, 300.00\n",
        "clocks.max.sm": None,  # the driver refused the field
    }
    assert ps.gpu_facts_rows(answers) == [
        {
            "index": 0,
            "uuid": "GPU-1b2c",
            "pci.bus_id": "00000000:01:00.0",
            "power.limit": 350.0,
            "enforced.power.limit": 350.0,
            "clocks.max.sm": None,
        },
        {
            "index": 1,
            "uuid": "GPU-3d4e",
            "pci.bus_id": "00000000:41:00.0",
            "power.limit": None,
            "enforced.power.limit": 300.0,
            "clocks.max.sm": None,
        },
    ]
    assert ps.gpu_facts_rows({f: None for f in ps.SMI_FACTS}) is None


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, cgroups, process groups")
def test_the_start_line_names_the_gpu_the_cpu_and_the_pod(tmp_path: Path, engine_http: int) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        "RUNPOD_DC_ID": "EU-RO-1",
        "RUNPOD_POD_ID": "fakepod000002",
        "RUNPOD_API_KEY": "rpa_NEVERWRITTENNEVERWRITTEN",
    }
    # This driver does not know clocks.max.sm: the one query fails, then each field alone.
    lines = _run_sampler(tmp_path, engine_http, refuse="clocks.max.sm", env=env)
    start = lines[0]
    assert start["kind"] == "start" and start["version"] == ps.VERSION == 2
    assert start["gpu_facts"] == [
        {
            "index": i,
            "uuid": 40 + i,  # the stand-in prints numbers; a real uuid is text
            "pci.bus_id": 40 + i,
            "power.limit": 40 + i,
            "enforced.power.limit": 40 + i,
            "clocks.max.sm": None,
        }
        for i in (0, 1)
    ]
    assert start["gpu_facts_err"] is None
    assert start["pod_env"] == {"RUNPOD_DC_ID": "EU-RO-1", "RUNPOD_POD_ID": "fakepod000002"}
    assert start["cpu"] is not None and start["cpu"]["cpus"] >= 1
    assert "rpa_NEVER" not in json.dumps(lines)
    # The loop still runs: the facts never take the place of the samples.
    assert [x for x in lines if x.get("kind") == "s" and x.get("gpu")]


# ---------------------------------------------------------------------------- part 3: pause


def _children(pid: int) -> dict[int, str]:
    """pid -> command name of the processes whose parent is `pid`."""
    out: dict[int, str] = {}
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            text = Path(f"/proc/{p}/stat").read_text()
        except OSError:
            continue
        comm = text[text.find("(") + 1 : text.rfind(")")]
        rest = text[text.rfind(")") + 2 :].split()
        if int(rest[1]) == pid and rest[0] not in ("Z", "X"):
            out[int(p)] = comm
    return out


def _wait_for(what: str, check: Any, deadline: float) -> Any:
    while True:
        got = check()
        if got:
            return got
        assert time.monotonic() < deadline, f"not seen in {WAIT_S} s: {what}"
        time.sleep(0.1)


@pytest.mark.skipif(not LINUX or BASH is None, reason="Linux: /proc, signals, process groups")
def test_sigusr1_pauses_all_sampling_and_sigusr2_resumes_it(
    tmp_path: Path, engine_http: int
) -> None:
    smi = tmp_path / "nvidia-smi"
    smi.write_text(FAKE_SMI.replace("@REFUSE@", "none.such"))
    smi.chmod(0o755)
    out = tmp_path / "out"
    out.mkdir()
    home = tmp_path / "engine-home"
    home.mkdir()
    engine = subprocess.Popen(["sleep", "600"], start_new_session=True)
    argv = [sys.executable, "-I", "-c", scripts.sampler_source()]
    argv += ["--engine-pid", str(engine.pid), "--port", str(engine_http), "--out", str(out)]
    argv += ["--smi", str(smi), "--watch", str(home)]
    sampler = subprocess.Popen(argv, stderr=subprocess.PIPE, text=True)
    path = out / ps.FILE_NAME
    deadline = time.monotonic() + WAIT_S

    def full() -> list[dict[str, Any]]:
        return [x for x in _lines(path) if x.get("kind") == "s" and x.get("gpu") and x.get("vllm")]

    def smi_child() -> list[int]:
        return [p for p, comm in _children(sampler.pid).items() if comm == "nvidia-smi"]

    try:
        _wait_for("two full lines", lambda: len(full()) >= 2, deadline)
        [before] = _wait_for("the nvidia-smi loop", smi_child, deadline)
        sampler.send_signal(signal.SIGUSR1)
        sampler.send_signal(signal.SIGUSR1)  # no change: no second line
        _wait_for(
            "the pause line", lambda: any(x.get("kind") == "pause" for x in _lines(path)), deadline
        )
        # Its nvidia-smi is terminated, not only no longer read.
        _wait_for("the nvidia-smi loop gone", lambda: not smi_child(), deadline)
        written = home / "during-the-pause.bin"
        written.write_bytes(b"x")
        # Nothing is sampled while paused: watched for two of its seconds and more.
        paused_at = time.monotonic()
        while time.monotonic() - paused_at < 2.5 * ps.EVERY_S:
            lines = _lines(path)
            i = next(k for k, x in enumerate(lines) if x.get("kind") == "pause")
            assert not [x for x in lines[i + 1 :] if x.get("kind") == "s"], lines[i:]
            assert not smi_child()
            time.sleep(0.1)
        sampler.send_signal(signal.SIGUSR2)
        [after] = _wait_for("a new nvidia-smi loop", smi_child, deadline)
        assert after != before

        def resumed() -> bool:
            lines = _lines(path)
            k = next((n for n, x in enumerate(lines) if x.get("paused") is False), None)
            return k is not None and any(
                x.get("kind") == "s" and x.get("gpu") and x.get("vllm") for x in lines[k:]
            )

        _wait_for("full lines after the resume", resumed, deadline)
        _wait_for(
            "the file written in the pause, named after it",
            lambda: any(
                p.endswith("during-the-pause.bin")
                for x in _lines(path)
                for _, _, p in x.get("new_files", {}).get("newest", [])
            ),
            deadline,
        )
        assert sampler.poll() is None
    finally:
        os.killpg(engine.pid, signal.SIGKILL)
        engine.wait(10)
    assert sampler.wait(WAIT_S) == 0
    lines = _lines(path)
    pauses = [x for x in lines if x.get("kind") == "pause"]
    assert [x["paused"] for x in pauses] == [True, False]
    assert all(set(x) == {"kind", "paused", "t"} for x in pauses)
    i, j = (lines.index(x) for x in pauses)
    assert not [x for x in lines[i:j] if x.get("kind") == "s"]
    # The first line after the resume repeats no reading from before the pause.
    first = next(x for x in lines[j:] if x.get("kind") == "s")
    assert first["vllm_t"] is None or first["vllm_t"] > pauses[0]["t"]
    assert lines[-1]["kind"] == "stop" and lines[-1]["why"] == "the engine is gone"
