"""GPU utilization, memory, power, clocks and clock-lowering reasons from periodic
`nvidia-smi` samples, and the GPU and host record taken once at the job's start.

Two layouts of a job's `gpu.csv` are read:

- The original one (every run stored before the GPU record existed, and the in-process
  sampler `NVIDIA_SMI_ARGS`): sample lines only, in the order `NVIDIA_SMI_FIELDS`.
- The job scripts' current one (`run_job.sh` in aws_scripts and runpod_scripts): `# `
  comment lines first, then the sample lines in the order a
  `# loom-gpu-sample-fields <a,b,...>` line names. The comment lines are
  `# loom-host <key> <value>` (the host's CPU model and CUDA version and, on RunPod,
  the allow-listed pod variables), `# loom-gpu-info-fields <a,b,...>` followed by one
  `# loom-gpu-info <values>` line per GPU, and `# loom-gpu-rejected <names>` for each
  column this driver's nvidia-smi accepted under none of its names (left out, so the
  sampling itself never fails on it).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np
from pydantic import BaseModel

# The original layout. The in-process sampler (`loom_bench.jobexec`) still uses it.
NVIDIA_SMI_FIELDS = (
    "timestamp",
    "index",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "power.draw",
)
NVIDIA_SMI_ARGS = (
    "nvidia-smi",
    f"--query-gpu={','.join(NVIDIA_SMI_FIELDS)}",
    "--format=csv,noheader,nounits",
)

# The job scripts' sample columns after NVIDIA_SMI_FIELDS, each with its names in the
# order run_job.sh tries them (drivers from R535 on name the "throttle" reasons "event"
# reasons). A column nvidia-smi accepts under none of its names is left out.
SAMPLE_EXTRA_COLUMNS: tuple[tuple[str, ...], ...] = (
    ("clocks.current.sm", "clocks.sm"),
    ("clocks.current.memory", "clocks.mem"),
    ("temperature.gpu",),
    ("clocks_event_reasons.active", "clocks_throttle_reasons.active"),
    ("clocks_event_reasons.sw_power_cap", "clocks_throttle_reasons.sw_power_cap"),
)
# The job scripts' once-per-job GPU record, after `index`.
INFO_COLUMNS: tuple[tuple[str, ...], ...] = (
    ("uuid",),
    ("pci.bus_id",),
    ("name",),
    ("driver_version",),
    ("power.limit",),
    ("enforced.power.limit",),
    ("power.default_limit",),
    ("power.min_limit",),
    ("power.max_limit",),
    ("clocks.max.sm", "clocks.max.streaming_multiprocessor"),
    ("clocks.max.memory", "clocks.max.mem"),
    ("clocks.applications.graphics", "clocks.applications.gr"),
    ("clocks.applications.memory", "clocks.applications.mem"),
    ("ecc.mode.current",),
)

# Bits of the clock-lowering reasons mask (NVML's nvmlClocksEventReason* constants): the
# software power cap (the driver lowers the clocks to hold the board at its power
# limit), and the slowdowns for heat or a hardware signal (HW slowdown 0x8, SW thermal
# 0x20, HW thermal 0x40, HW power brake 0x80).
REASON_SW_POWER_CAP = 0x4
REASON_SLOWDOWN = 0x8 | 0x20 | 0x40 | 0x80

_UNAVAILABLE = {"[N/A]", "N/A", "[Not Supported]", "[Unknown Error]"}

_SAMPLE_PREFIX = "# loom-gpu-sample-fields "
_INFO_FIELDS_PREFIX = "# loom-gpu-info-fields "
_INFO_PREFIX = "# loom-gpu-info "
_HOST_PREFIX = "# loom-host "
_REJECTED_PREFIX = "# loom-gpu-rejected "


@dataclass(frozen=True, slots=True)
class GpuSample:
    timestamp: str
    index: int
    utilization_pct: float | None
    memory_used_mib: float | None
    memory_total_mib: float | None
    power_w: float | None
    sm_clock_mhz: float | None = None
    mem_clock_mhz: float | None = None
    temperature_c: float | None = None
    clock_reasons: int | None = None  # the active reasons' bit mask
    sw_power_cap: bool | None = None


class GpuInfo(BaseModel):
    """One GPU as nvidia-smi saw it at the job's start; None: not reported or refused."""

    index: int
    uuid: str | None = None
    pci_bus_id: str | None = None
    name: str | None = None
    driver_version: str | None = None
    power_limit_w: float | None = None
    enforced_power_limit_w: float | None = None
    default_power_limit_w: float | None = None
    min_power_limit_w: float | None = None
    max_power_limit_w: float | None = None
    max_sm_clock_mhz: float | None = None
    max_mem_clock_mhz: float | None = None
    # The application clocks the driver targets (a lowered setting caps the clocks).
    applications_graphics_clock_mhz: float | None = None
    applications_mem_clock_mhz: float | None = None
    # "Enabled" or "Disabled": ECC on a GDDR board costs memory bandwidth.
    ecc_mode: str | None = None


@dataclass(frozen=True, slots=True)
class GpuRecord:
    """Everything a job's gpu.csv holds."""

    samples: list[GpuSample]
    info: dict[int, GpuInfo] = field(default_factory=dict)
    host: dict[str, str] = field(default_factory=dict)
    rejected: list[str] = field(default_factory=list)
    # Values and GPU record lines that could not be read (see _STRICT_COLUMNS).
    problems: list[str] = field(default_factory=list)
    # The sample columns as the file names them; None for the original layout.
    sample_fields: list[str] | None = None


def _num(text: str) -> float | None:
    text = text.strip()
    if text in _UNAVAILABLE:
        return None
    return float(text)


def _text(text: str) -> str | None:
    text = text.strip()
    return None if not text or text in _UNAVAILABLE else text


def _hex(text: str) -> int | None:
    text = text.strip()
    if text in _UNAVAILABLE:
        return None
    return int(text, 16)


def _active(text: str) -> bool | None:
    text = text.strip()
    if text in _UNAVAILABLE:
        return None
    if text == "Active":
        return True
    if text == "Not Active":
        return False
    raise ValueError(f"neither Active nor Not Active: {text!r}")


def _index(text: str) -> int:
    return int(text.strip())


def _aliases(columns: Sequence[tuple[str, ...]]) -> dict[str, str]:
    """Every name of each column -> the column's first name."""
    return {name: col[0] for col in columns for name in col}


_SAMPLE_ALIASES = _aliases(SAMPLE_EXTRA_COLUMNS)
_INFO_ALIASES = _aliases(INFO_COLUMNS)

# Sample column (its first name) -> (GpuSample attribute, converter).
_SAMPLE_PARSERS: dict[str, tuple[str, Callable[[str], object]]] = {
    "timestamp": ("timestamp", str.strip),
    "index": ("index", _index),
    "utilization.gpu": ("utilization_pct", _num),
    "memory.used": ("memory_used_mib", _num),
    "memory.total": ("memory_total_mib", _num),
    "power.draw": ("power_w", _num),
    "clocks.current.sm": ("sm_clock_mhz", _num),
    "clocks.current.memory": ("mem_clock_mhz", _num),
    "temperature.gpu": ("temperature_c", _num),
    "clocks_event_reasons.active": ("clock_reasons", _hex),
    "clocks_event_reasons.sw_power_cap": ("sw_power_cap", _active),
}
# Info column (its first name) -> (GpuInfo field, converter).
_INFO_PARSERS: dict[str, tuple[str, Callable[[str], object]]] = {
    "index": ("index", _index),
    "uuid": ("uuid", _text),
    "pci.bus_id": ("pci_bus_id", _text),
    "name": ("name", _text),
    "driver_version": ("driver_version", _text),
    "power.limit": ("power_limit_w", _num),
    "enforced.power.limit": ("enforced_power_limit_w", _num),
    "power.default_limit": ("default_power_limit_w", _num),
    "power.min_limit": ("min_power_limit_w", _num),
    "power.max_limit": ("max_power_limit_w", _num),
    "clocks.max.sm": ("max_sm_clock_mhz", _num),
    "clocks.max.memory": ("max_mem_clock_mhz", _num),
    "clocks.applications.graphics": ("applications_graphics_clock_mhz", _num),
    "clocks.applications.memory": ("applications_mem_clock_mhz", _num),
    "ecc.mode.current": ("ecc_mode", _text),
}


# The original columns: a value there that is neither a number nor nvidia-smi's
# "unavailable" makes the line, and the file, malformed (as before the GPU record). A
# later column's or the GPU record's unreadable value is None instead, named in
# GpuRecord.problems: a field the bench did not know a driver's answer to must never
# cost the run's other results.
_STRICT_COLUMNS = frozenset(NVIDIA_SMI_FIELDS)
_MAX_PROBLEMS = 20


def _convert(
    parts: Sequence[str],
    columns: Sequence[str],
    parsers: Mapping[str, tuple[str, Callable[[str], object]]],
    aliases: Mapping[str, str],
    problems: list[str],
) -> dict[str, object]:
    """The known columns' values by attribute; a column the parser does not know is
    skipped."""
    values: dict[str, object] = {}
    for name, text in zip(columns, parts, strict=True):
        column = aliases.get(name, name)
        parser = parsers.get(column)
        if parser is None:
            continue
        attr, convert = parser
        try:
            values[attr] = convert(text)
        except ValueError:
            if column in _STRICT_COLUMNS:
                raise
            values[attr] = None
            _problem(problems, f"{name}: unreadable value {text.strip()!r}")
    return values


def _problem(problems: list[str], text: str) -> None:
    if text not in problems and len(problems) < _MAX_PROBLEMS:
        problems.append(text)


def _split(text: str) -> list[str]:
    return [p.strip() for p in text.split(",")]


def _field_names(text: str) -> list[str]:
    return [f.strip() for f in text.split(",") if f.strip()]


def _info_line(text: str, info_fields: list[str] | None, problems: list[str]) -> GpuInfo | None:
    if info_fields is None:
        _problem(problems, "GPU record before its field line")
        return None
    parts = _split(text)
    if len(parts) != len(info_fields):
        _problem(problems, f"GPU record with {len(parts)} fields, not {len(info_fields)}")
        return None
    try:
        values = _convert(parts, info_fields, _INFO_PARSERS, _INFO_ALIASES, problems)
    except ValueError:  # only `index` is strict here
        _problem(problems, "GPU record with an unreadable index")
        return None
    if values.get("index") is None:
        _problem(problems, "GPU record without an index")
        return None
    return GpuInfo.model_validate(values)


def parse_gpu_record(text: str) -> GpuRecord:
    """Parse a job's gpu.csv in either layout (see the module docstring).

    Fields nvidia-smi reports as unavailable become None. A sample line with the wrong
    number of fields, or with a value in an original column that is not a number,
    raises ValueError (as before the GPU record existed); see _STRICT_COLUMNS for the
    rest. Sample lines under a field line without timestamp or index, and a GPU record
    line with an unreadable index, are skipped and named in problems. A comment line of
    another kind is skipped.
    """
    sample_fields: list[str] | None = None
    info_fields: list[str] | None = None
    record = GpuRecord(samples=[])
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(_SAMPLE_PREFIX):
            sample_fields = _field_names(line.removeprefix(_SAMPLE_PREFIX))
        elif line.startswith(_INFO_FIELDS_PREFIX):
            info_fields = _field_names(line.removeprefix(_INFO_FIELDS_PREFIX))
        elif line.startswith(_INFO_PREFIX):
            gpu = _info_line(line.removeprefix(_INFO_PREFIX), info_fields, record.problems)
            if gpu is not None:
                record.info[gpu.index] = gpu
        elif line.startswith(_HOST_PREFIX):
            key, _, value = line.removeprefix(_HOST_PREFIX).partition(" ")
            record.host[key] = value.strip()
        elif line.startswith(_REJECTED_PREFIX):
            record.rejected.append(line.removeprefix(_REJECTED_PREFIX).strip())
        elif not line.startswith("#"):
            columns = list(NVIDIA_SMI_FIELDS) if sample_fields is None else sample_fields
            missing = [c for c in ("timestamp", "index") if c not in columns]
            if missing:
                # The sampler's field line left out a column every sample needs (its
                # per-field probe failed on it): the samples cannot be read, and the
                # record must not cost the run's other results.
                _problem(record.problems, f"samples without {' and '.join(missing)}: skipped")
                continue
            parts = _split(line)
            if len(parts) != len(columns):
                raise ValueError(f"expected {len(columns)} fields: {raw!r}")
            try:
                values = _convert(parts, columns, _SAMPLE_PARSERS, _SAMPLE_ALIASES, record.problems)
                for attr in ("utilization_pct", "memory_used_mib", "memory_total_mib", "power_w"):
                    values.setdefault(attr, None)
                record.samples.append(GpuSample(**values))  # type: ignore[arg-type]
            except (TypeError, ValueError) as e:
                raise ValueError(f"malformed nvidia-smi line: {raw!r}") from e
    return GpuRecord(
        samples=record.samples,
        info=record.info,
        host=record.host,
        rejected=record.rejected,
        problems=record.problems,
        sample_fields=sample_fields,
    )


def parse_nvidia_smi(text: str) -> list[GpuSample]:
    """The samples of a gpu.csv in either layout, or of `NVIDIA_SMI_ARGS`' output
    (possibly many polls concatenated)."""
    return parse_gpu_record(text).samples


class GpuStats(BaseModel):
    n_samples: int
    utilization_mean_pct: float | None
    utilization_p95_pct: float | None
    memory_peak_mib: float | None
    memory_total_mib: float | None
    power_mean_w: float | None
    # The fields below are None on runs stored before the job scripts recorded them,
    # and when nvidia-smi gave no value. The clock and the shares are taken over the
    # busy samples, those with utilization.gpu above 0 (a kernel ran in the sample's
    # period): the idle seconds at the job's start and end would pull the clock down and
    # the shares toward 0.
    n_busy_samples: int | None = None
    # Share of the busy samples with the software power cap active (the driver holding
    # the clocks down to keep the board at its power limit): the reasons mask's bit 0x4,
    # else the sw_power_cap column.
    power_cap_share: float | None = None
    # Share of the busy samples with a heat or hardware slowdown active (mask 0xE8).
    slowdown_share: float | None = None
    sm_clock_mean_mhz: float | None = None
    sm_clock_p10_mhz: float | None = None
    # The memory clock over the busy samples (decode is mostly bound by memory bandwidth).
    mem_clock_mean_mhz: float | None = None
    temperature_max_c: float | None = None
    power_max_w: float | None = None


class PerGpuStats(GpuStats):
    index: int
    info: GpuInfo | None = None


class GpuMetrics(BaseModel):
    """`overall` pools samples from all GPUs, so its power is the per-GPU mean."""

    n_gpus: int
    overall: GpuStats
    gpus: list[PerGpuStats]
    # Recorded once at the job's start (empty on runs stored before it existed): the
    # host's facts (`# loom-host` lines) and the columns the driver refused.
    host: dict[str, str] = {}
    rejected_fields: list[str] = []
    # What in the record could not be read (GpuRecord.problems).
    record_problems: list[str] = []


def _power_capped(s: GpuSample) -> bool | None:
    if s.clock_reasons is not None:
        return bool(s.clock_reasons & REASON_SW_POWER_CAP)
    return s.sw_power_cap


def _slowed(s: GpuSample) -> bool | None:
    return None if s.clock_reasons is None else bool(s.clock_reasons & REASON_SLOWDOWN)


def _share(flags: Sequence[bool | None]) -> float | None:
    known = [f for f in flags if f is not None]
    return sum(known) / len(known) if known else None


def _stats(samples: Sequence[GpuSample]) -> dict[str, float | int | None]:
    util = [s.utilization_pct for s in samples if s.utilization_pct is not None]
    mem = [s.memory_used_mib for s in samples if s.memory_used_mib is not None]
    total = [s.memory_total_mib for s in samples if s.memory_total_mib is not None]
    power = [s.power_w for s in samples if s.power_w is not None]
    busy = [s for s in samples if s.utilization_pct is not None and s.utilization_pct > 0]
    clock = [s.sm_clock_mhz for s in busy if s.sm_clock_mhz is not None]
    mem_clock = [s.mem_clock_mhz for s in busy if s.mem_clock_mhz is not None]
    temp = [s.temperature_c for s in samples if s.temperature_c is not None]
    return {
        "n_samples": len(samples),
        "utilization_mean_pct": math.fsum(util) / len(util) if util else None,
        "utilization_p95_pct": float(np.percentile(util, 95)) if util else None,
        "memory_peak_mib": max(mem) if mem else None,
        "memory_total_mib": max(total) if total else None,
        "power_mean_w": math.fsum(power) / len(power) if power else None,
        "n_busy_samples": len(busy),
        "power_cap_share": _share([_power_capped(s) for s in busy]),
        "slowdown_share": _share([_slowed(s) for s in busy]),
        "sm_clock_mean_mhz": math.fsum(clock) / len(clock) if clock else None,
        "sm_clock_p10_mhz": float(np.percentile(clock, 10)) if clock else None,
        "mem_clock_mean_mhz": math.fsum(mem_clock) / len(mem_clock) if mem_clock else None,
        "temperature_max_c": max(temp) if temp else None,
        "power_max_w": max(power) if power else None,
    }


def summarize_gpu(
    samples: Sequence[GpuSample],
    *,
    info: Mapping[int, GpuInfo] | None = None,
    host: Mapping[str, str] | None = None,
    rejected: Sequence[str] = (),
    problems: Sequence[str] = (),
) -> GpuMetrics:
    """Per-GPU and pooled statistics. A GPU in `info` with no sample is listed with
    n_samples 0 (the sampler failed after the record was taken)."""
    info = info or {}
    by_index: dict[int, list[GpuSample]] = {i: [] for i in info}
    for s in samples:
        by_index.setdefault(s.index, []).append(s)
    return GpuMetrics(
        n_gpus=len(by_index),
        overall=GpuStats.model_validate(_stats(samples)),
        gpus=[
            PerGpuStats.model_validate({"index": i, "info": info.get(i), **_stats(by_index[i])})
            for i in sorted(by_index)
        ],
        host=dict(host or {}),
        rejected_fields=list(rejected),
        record_problems=list(problems),
    )


def summarize_gpu_record(record: GpuRecord) -> GpuMetrics:
    return summarize_gpu(
        record.samples,
        info=record.info,
        host=record.host,
        rejected=record.rejected,
        problems=record.problems,
    )
