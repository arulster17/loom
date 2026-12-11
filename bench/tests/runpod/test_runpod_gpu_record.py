"""The job scripts' GPU record (the `# >>> GPU record` block of run_job.sh in
aws_scripts and runpod_scripts), run under bash with a stub nvidia-smi: the columns it
asks for, how it gets past fields a driver refuses, and what loom_bench.metrics.gpu
reads from its output. The whole RunPod job with it: test_runpod_scripts.py."""

import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest

from loom_bench.metrics.gpu import (
    INFO_COLUMNS,
    NVIDIA_SMI_FIELDS,
    SAMPLE_EXTRA_COLUMNS,
    parse_gpu_record,
    summarize_gpu_record,
)

from .gpu_smi_stub import NVIDIA_SMI_STUB

BASH = shutil.which("bash")
# Never on native Windows: there `bash` can be the WSL launcher (the owner's PC runs no
# WSL); CI runs these on Linux.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or BASH is None, reason="needs bash on a POSIX host"
)
TEMPLATE_DIRS = ("aws_scripts", "runpod_scripts")
START, END = "# >>> GPU record", "# <<< GPU record"


def block(template_dir: str) -> str:
    text = (files("loom_bench.providers") / template_dir / "run_job.sh").read_text()
    start = text.index(START)
    end = text.index(END, start)
    return text[start : end + len(END)]


def run(template_dir: str, body: str, tmp_path: Path, **env: str) -> str:
    """`body` after the block, under the scripts' shell options, with the stub on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    smi = bin_dir / "nvidia-smi"
    smi.write_text("#!/bin/bash\n" + NVIDIA_SMI_STUB)
    smi.chmod(0o755)
    assert BASH is not None
    proc = subprocess.run(
        [BASH, "-s"],
        input=f"set -euo pipefail\n{block(template_dir)}\n{body}\n",
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


# Both record and sample, then the sampler's exit status (it execs nvidia-smi, which the
# stub ends at once with STUB_SMI_LOOP_S=0).
RECORD = 'gpu_info; rc=0; (gpu_sampler) || rc=$?; echo "# sampler-rc $rc"'


def test_both_job_scripts_carry_the_same_block() -> None:
    assert block("aws_scripts") == block("runpod_scripts")


@pytest.mark.parametrize("template_dir", TEMPLATE_DIRS)
def test_the_columns_are_the_parser_columns(template_dir: str, tmp_path: Path) -> None:
    out = run(
        template_dir,
        'printf "%s\\n" "${GPU_SAMPLE_COLUMNS[@]}"; echo ---;'
        ' printf "%s\\n" "${GPU_INFO_COLUMNS[@]}"',
        tmp_path,
    )
    sample, info = out.split("---\n")
    assert sample.splitlines() == [*NVIDIA_SMI_FIELDS, *(" ".join(c) for c in SAMPLE_EXTRA_COLUMNS)]
    assert info.splitlines() == ["index", *(" ".join(c) for c in INFO_COLUMNS)]


@pytest.mark.parametrize("template_dir", TEMPLATE_DIRS)
def test_a_current_driver_gets_every_column_in_one_query(template_dir: str, tmp_path: Path) -> None:
    out = run(template_dir, RECORD, tmp_path, STUB_SMI_LOOP_S="0")
    record = parse_gpu_record(out)
    assert record.rejected == []
    assert record.sample_fields == [
        *NVIDIA_SMI_FIELDS,
        *(c[0] for c in SAMPLE_EXTRA_COLUMNS),
    ]
    assert record.host == {"cuda_version": "13.0"}
    info = record.info[0]
    assert (info.power_limit_w, info.enforced_power_limit_w, info.default_power_limit_w) == (
        350,
        350,
        350,
    )
    assert info.max_sm_clock_mhz == 2520 and info.uuid is not None
    assert (info.max_mem_clock_mhz, info.applications_mem_clock_mhz) == (9001, 9001)
    assert (info.applications_graphics_clock_mhz, info.ecc_mode) == (2235, "Disabled")
    m = summarize_gpu_record(record)
    assert m.gpus[0].power_cap_share == 1
    assert m.gpus[0].sm_clock_mean_mhz == 2520
    assert m.gpus[0].mem_clock_mean_mhz == 9001


@pytest.mark.parametrize("template_dir", TEMPLATE_DIRS)
def test_a_refused_field_costs_only_its_own_column(template_dir: str, tmp_path: Path) -> None:
    # The reasons under their old names only, no current SM or memory clock under its
    # first name, and three fields refused under every name.
    refuse = (
        "clocks_event_reasons.active clocks_event_reasons.sw_power_cap clocks.current.sm"
        " clocks.current.memory temperature.gpu clocks.max.sm"
        " clocks.max.streaming_multiprocessor ecc.mode.current"
    )
    out = run(template_dir, RECORD, tmp_path, STUB_SMI_LOOP_S="0", STUB_SMI_REFUSE=refuse)
    assert "# sampler-rc 0" in out
    record = parse_gpu_record(out)
    assert sorted(record.rejected) == [
        "clocks.max.sm|clocks.max.streaming_multiprocessor",
        "ecc.mode.current",
        "temperature.gpu",
    ]
    assert record.sample_fields == [
        *NVIDIA_SMI_FIELDS,
        "clocks.sm",
        "clocks.mem",
        "clocks_throttle_reasons.active",
        "clocks_throttle_reasons.sw_power_cap",
    ]
    (sample,) = record.samples
    assert (sample.power_w, sample.sm_clock_mhz, sample.temperature_c) == (300.5, 2520, None)
    assert sample.mem_clock_mhz == 9001
    assert (sample.clock_reasons, sample.sw_power_cap) == (0x4, True)
    assert record.info[0].power_limit_w == 350
    assert record.info[0].max_sm_clock_mhz is None and record.info[0].ecc_mode is None
    assert record.info[0].max_mem_clock_mhz == 9001


@pytest.mark.parametrize("template_dir", TEMPLATE_DIRS)
def test_a_driver_that_answers_nothing_leaves_no_samples_and_no_error(
    template_dir: str, tmp_path: Path
) -> None:
    every = {*NVIDIA_SMI_FIELDS, "index"}
    every |= {name for col in (*SAMPLE_EXTRA_COLUMNS, *INFO_COLUMNS) for name in col}
    out = run(
        template_dir,
        RECORD,
        tmp_path,
        STUB_SMI_LOOP_S="0",
        STUB_SMI_REFUSE=" ".join(sorted(every)),
    )
    assert "# sampler-rc 0" not in out  # the sampler's own nvidia-smi failed, not the shell
    record = parse_gpu_record(out)
    assert record.samples == [] and record.info == {}
    assert "power.draw" in record.rejected and "power.limit" in record.rejected
    m = summarize_gpu_record(record)
    assert m.n_gpus == 0 and m.overall.n_samples == 0
