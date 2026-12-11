import json

import pytest

from loom_bench.metrics.gpu import (
    NVIDIA_SMI_ARGS,
    parse_gpu_record,
    parse_nvidia_smi,
    summarize_gpu,
    summarize_gpu_record,
)

SMI = """\
2026/10/04 12:00:00.000, 0, 80, 30000, 46068, 250.50
2026/10/04 12:00:00.000, 1, 60, 20000, 46068, 200.00

2026/10/04 12:00:01.000, 0, 100, 31000, 46068, 300.00
2026/10/04 12:00:01.000, 1, [N/A], 21000, 46068, [N/A]
"""


def test_query_args_match_parser_columns():
    assert NVIDIA_SMI_ARGS[1] == (
        "--query-gpu=timestamp,index,utilization.gpu,memory.used,memory.total,power.draw"
    )


def test_parse_nvidia_smi():
    samples = parse_nvidia_smi(SMI)
    assert len(samples) == 4
    s = samples[3]
    assert s.index == 1
    assert s.utilization_pct is None
    assert s.power_w is None
    assert s.memory_used_mib == 21000


def test_summarize_gpu_per_gpu_and_overall():
    m = summarize_gpu(parse_nvidia_smi(SMI))
    assert m.n_gpus == 2
    g0, g1 = m.gpus
    assert g0.index == 0
    assert g0.utilization_mean_pct == 90
    assert g0.utilization_p95_pct == pytest.approx(99)  # 80 + 0.95 * 20
    assert g0.memory_peak_mib == 31000
    assert g0.power_mean_w == pytest.approx(275.25)
    assert g1.utilization_mean_pct == 60
    assert g1.power_mean_w == 200
    assert g1.memory_peak_mib == 21000

    assert m.overall.n_samples == 4
    assert m.overall.utilization_mean_pct == pytest.approx(80)
    assert m.overall.utilization_p95_pct == pytest.approx(98)  # [60, 80, 100] at 95%
    assert m.overall.memory_peak_mib == 31000
    assert m.overall.memory_total_mib == 46068
    assert m.overall.power_mean_w == pytest.approx((250.5 + 200 + 300) / 3)


def test_empty_and_malformed():
    m = summarize_gpu(parse_nvidia_smi(""))
    assert m.n_gpus == 0
    assert m.overall.utilization_mean_pct is None
    with pytest.raises(ValueError):
        parse_nvidia_smi("2026/10/04 12:00:00.000, 0, 80")
    with pytest.raises(ValueError):
        parse_nvidia_smi("2026/10/04 12:00:00.000, 0, busy, 1, 2, 3")


# The job scripts' layout (run_job.sh): host facts, the GPU record, then samples under
# their field line. GPU 1 is idle in its first sample, which the busy statistics skip.
INFO_FIELDS = (
    "index,uuid,pci.bus_id,name,driver_version,power.limit,enforced.power.limit,"
    "power.default_limit,power.min_limit,power.max_limit,clocks.max.sm"
)
SAMPLE_FIELDS = (
    "timestamp,index,utilization.gpu,memory.used,memory.total,power.draw,clocks.sm,"
    "clocks_throttle_reasons.active,clocks_throttle_reasons.sw_power_cap"
)
RECORD = "\n".join(
    [
        "# loom-host cpu_model AMD EPYC 9354 32-Core Processor",
        "# loom-host RUNPOD_DC_ID EU-RO-1",
        f"# loom-gpu-info-fields {INFO_FIELDS}",
        "# loom-gpu-info 0, GPU-aaaa, 00000000:01:00.0, NVIDIA L40S, 580.159.03,"
        " 300.00, 300.00, 350.00, 100.00, 350.00, 2520",
        "# loom-gpu-info 1, GPU-bbbb, 00000000:41:00.0, NVIDIA L40S, 580.159.03,"
        " 350.00, 350.00, 350.00, 100.00, 350.00, [N/A]",
        "# loom-host cuda_version 13.0",
        "# loom-gpu-rejected temperature.gpu",
        f"# loom-gpu-sample-fields {SAMPLE_FIELDS}",
        "2026/12/10 12:00:00.000, 0, 100, 30000, 46068, 299.10, 2100, 0x0000000000000004, Active",
        "2026/12/10 12:00:00.000, 1, 0, 20000, 46068, 80.00, 210, 0x0000000000000001, Not Active",
        "2026/12/10 12:00:01.000, 0, 100, 31000, 46068, 300.00, 2300, 0x0000000000000004, Active",
        "2026/12/10 12:00:01.000, 1, 100, 21000, 46068, 250.00, 2500, 0x0000000000000000,"
        " Not Active",
        "2026/12/10 12:00:02.000, 0, 100, 31000, 46068, 280.00, 2520, 0x0000000000000000,"
        " Not Active",
        "2026/12/10 12:00:02.000, 1, 100, 21000, 46068, 260.00, 2400, 0x0000000000000040,"
        " Not Active",
    ]
)


def test_old_files_parse_as_before():
    record = parse_gpu_record(SMI)
    assert record.sample_fields is None and record.info == {} and record.host == {}
    assert record.samples == parse_nvidia_smi(SMI)
    m = summarize_gpu_record(record)
    assert m.gpus[0].sm_clock_mean_mhz is None and m.gpus[0].power_cap_share is None
    assert m.host == {} and m.rejected_fields == [] and m.record_problems == []


def test_parse_the_job_scripts_record():
    record = parse_gpu_record(RECORD)
    assert record.host == {
        "cpu_model": "AMD EPYC 9354 32-Core Processor",
        "RUNPOD_DC_ID": "EU-RO-1",
        "cuda_version": "13.0",
    }
    assert record.rejected == ["temperature.gpu"]
    assert record.problems == []
    g0, g1 = record.info[0], record.info[1]
    assert (g0.power_limit_w, g0.enforced_power_limit_w, g0.default_power_limit_w) == (
        300,
        300,
        350,
    )
    assert g0.max_sm_clock_mhz == 2520 and g1.max_sm_clock_mhz is None
    assert g0.pci_bus_id == "00000000:01:00.0" and g0.name == "NVIDIA L40S"
    s = record.samples[0]
    assert (s.sm_clock_mhz, s.clock_reasons, s.sw_power_cap, s.temperature_c) == (
        2100,
        0x4,
        True,
        None,
    )


def test_summarize_the_power_cap_and_the_clock():
    m = summarize_gpu_record(parse_gpu_record(RECORD))
    g0, g1 = m.gpus
    assert g0.info is not None and g0.info.power_limit_w == 300
    # GPU 0: at its 300 W cap in 2 of its 3 busy seconds.
    assert g0.n_busy_samples == 3
    assert g0.power_cap_share == pytest.approx(2 / 3)
    assert g0.slowdown_share == 0
    assert g0.sm_clock_mean_mhz == pytest.approx((2100 + 2300 + 2520) / 3)
    assert g0.sm_clock_p10_mhz == pytest.approx(2140)  # 2100 + 0.2 * (2300 - 2100)
    assert g0.power_max_w == 300
    # GPU 1: its idle first second (210 MHz) is left out; a thermal slowdown in 1 of 2.
    assert g1.n_busy_samples == 2
    assert g1.power_cap_share == 0
    assert g1.slowdown_share == pytest.approx(0.5)
    assert g1.sm_clock_mean_mhz == pytest.approx(2450)
    assert g1.temperature_max_c is None
    assert m.overall.n_busy_samples == 5
    assert m.overall.power_cap_share == pytest.approx(2 / 5)
    assert m.host["RUNPOD_DC_ID"] == "EU-RO-1" and m.rejected_fields == ["temperature.gpu"]


def test_memory_clock_application_clocks_and_ecc():
    text = (
        "# loom-gpu-info-fields index,clocks.max.mem,clocks.applications.gr,"
        "clocks.applications.mem,ecc.mode.current\n"
        "# loom-gpu-info 0, 9001, 2235, 9001, Enabled\n"
        "# loom-gpu-sample-fields timestamp,index,utilization.gpu,memory.used,memory.total,"
        "power.draw,clocks.mem\n"
        "t0, 0, 0, 1, 2, 80, 405\n"
        "t1, 0, 100, 1, 2, 300, 9001\n"
        "t2, 0, 100, 1, 2, 300, 8001\n"
        "t3, 0, 100, 1, 2, 300, [N/A]\n"
    )
    record = parse_gpu_record(text)
    assert record.problems == []
    info = record.info[0]
    assert (info.max_mem_clock_mhz, info.ecc_mode) == (9001, "Enabled")
    assert (info.applications_graphics_clock_mhz, info.applications_mem_clock_mhz) == (2235, 9001)
    m = summarize_gpu_record(record)
    # The busy samples only (the idle 405 MHz is left out), [N/A] not counted.
    assert m.gpus[0].mem_clock_mean_mhz == pytest.approx(8501)
    assert m.gpus[0].info is not None and m.gpus[0].info.ecc_mode == "Enabled"


def test_sw_power_cap_column_stands_in_for_a_missing_mask():
    text = (
        "# loom-gpu-sample-fields timestamp,index,utilization.gpu,memory.used,memory.total,"
        "power.draw,clocks_event_reasons.sw_power_cap\n"
        "t0, 0, 100, 1, 2, 300, Active\n"
        "t1, 0, 100, 1, 2, 300, Not Active\n"
        "t2, 0, 100, 1, 2, 300, [N/A]\n"
    )
    m = summarize_gpu_record(parse_gpu_record(text))
    assert m.overall.power_cap_share == pytest.approx(0.5)  # [N/A] is not known, not 0
    assert m.overall.slowdown_share is None


def test_an_unreadable_new_value_is_none_and_named_not_a_failed_run():
    text = (
        "# loom-gpu-info-fields index,power.limit\n"
        "# loom-gpu-info 0, about 300\n"
        "# loom-gpu-info 1, 300, extra\n"
        "# loom-gpu-sample-fields timestamp,index,utilization.gpu,memory.used,memory.total,"
        "power.draw,clocks_event_reasons.active,clocks_event_reasons.sw_power_cap\n"
        "t0, 0, 100, 1, 2, 300, busy, Maybe\n"
    )
    record = parse_gpu_record(text)
    (s,) = record.samples
    assert s.power_w == 300 and s.clock_reasons is None and s.sw_power_cap is None
    assert record.info[0].power_limit_w is None and 1 not in record.info
    assert record.problems == [
        "power.limit: unreadable value 'about 300'",
        "GPU record with 3 fields, not 2",
        "clocks_event_reasons.active: unreadable value 'busy'",
        "clocks_event_reasons.sw_power_cap: unreadable value 'Maybe'",
    ]
    assert summarize_gpu_record(record).record_problems == record.problems


def test_an_unreadable_index_skips_the_gpu_record_line_not_the_run():
    text = (
        "# loom-gpu-info-fields index,power.limit\n"
        "# loom-gpu-info [N/A], 300\n"
        "# loom-gpu-info 1, 350\n"
        "# loom-gpu-sample-fields timestamp,index,utilization.gpu,memory.used,memory.total,"
        "power.draw\n"
        "t0, 1, 100, 1, 2, 300\n"
    )
    record = parse_gpu_record(text)
    assert list(record.info) == [1] and record.info[1].power_limit_w == 350
    assert record.problems == ["GPU record with an unreadable index"]
    assert len(record.samples) == 1


def test_samples_without_index_or_timestamp_are_skipped_not_a_failed_run():
    text = (
        "# loom-gpu-info-fields index,power.limit\n"
        "# loom-gpu-info 0, 300\n"
        "# loom-gpu-sample-fields utilization.gpu,memory.used,memory.total,power.draw\n"
        "100, 1, 2, 300\n"
        "100, 1, 2, 300\n"
    )
    record = parse_gpu_record(text)
    assert record.samples == [] and record.info[0].power_limit_w == 300
    assert record.problems == ["samples without timestamp and index: skipped"]
    m = summarize_gpu_record(record)
    assert m.gpus[0].n_samples == 0 and m.record_problems == record.problems
    no_index = "# loom-gpu-sample-fields timestamp,utilization.gpu\nt0, 100\n"
    assert parse_gpu_record(no_index).problems == ["samples without index: skipped"]


def test_original_columns_stay_strict_in_the_new_layout():
    header = (
        "# loom-gpu-sample-fields timestamp,index,utilization.gpu,memory.used,memory.total,"
        "power.draw,temperature.gpu\n"
    )
    with pytest.raises(ValueError):
        parse_gpu_record(header + "t0, 0, busy, 1, 2, 3, 60\n")
    with pytest.raises(ValueError):
        parse_gpu_record(header + "t0, 0, 100, 1, 2, 3\n")


def test_a_gpu_with_a_record_but_no_sample_is_listed():
    text = "# loom-gpu-info-fields index,power.limit\n# loom-gpu-info 0, 350.00\n"
    m = summarize_gpu_record(parse_gpu_record(text))
    assert m.n_gpus == 1 and m.gpus[0].n_samples == 0
    assert m.gpus[0].info is not None and m.gpus[0].info.power_limit_w == 350


def test_runs_stored_before_the_record_still_load():
    # Three runs stored by a RunPod sweep before the GPU record existed.
    from pathlib import Path

    from loom_bench.metrics.summary import RunSummary

    fixture = Path(__file__).parents[1] / "runpod" / "fixtures" / "reproduce_7a8237d0" / "runs.json"
    runs = json.loads(fixture.read_text())
    for run in runs:
        summary = RunSummary.model_validate(run["summary"])
        assert summary.gpu is not None and summary.gpu.overall.n_samples > 0
        assert summary.gpu.overall.power_cap_share is None
        assert summary.gpu.gpus[0].info is None and summary.gpu.host == {}
