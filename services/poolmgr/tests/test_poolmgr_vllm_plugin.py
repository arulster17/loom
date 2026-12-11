"""The vLLM sampler warm-up plugin (pod fix part 1; `scripts/vllm_plugin/`).

The paid M4 8B session of 2026-12-10 measured five engine stops of 2.5 to 6.8 s, each a
Triton JIT compile of a sampling kernel in traffic: vLLM 0.30.0's V2 runner never
registers the top-k/top-p warm-ups. The plugin registers them in the registry about to
compile (what upstream PR #54630 does). CI has no vLLM, so these tests run the real
plugin, as serve_engine delivers it (`PLUGIN_B64`), against a stand-in `vllm` with
vLLM 0.30.0's plugin loader and registry rules (`poolmgr_vllm_standin`), each in a fresh
interpreter. What only a paid pod shows: that real vLLM loads it, the real key count and
seconds, and that no compile is left in traffic.
"""

from __future__ import annotations

import base64
import io
import re
import tarfile
from pathlib import Path

import pytest
from poolmgr_vllm_standin import plugin_lines, result, run_engine, unpack_plugin, write_standin

from loom_poolmgr import scripts

ENTRY = "loom_sampler_warmup=loom_vllm_warmup:register"
KERNEL_ORDER = ("_topk_topp", "_topp_split_stats", "_topp_split_step", "_topp_split_mask")
SAMPLER_KERNELS = ["_topk_topp", "_topp_split_mask", "_topp_split_stats", "_topp_split_step"]
REGISTERED_RE = re.compile(
    r"^loom-sampler-warmup registered pid=(\d+) kernels=4 keys=120 "
    r"per_kernel=_topk_topp:20,_topp_split_stats:33,_topp_split_step:60,_topp_split_mask:7 "
    r"num_sm=142 max_num_seqs=256 vllm=0\.30\.0 cuda_initialized=0$"
)
DONE_RE = re.compile(r"^loom-sampler-warmup done pid=(\d+) keys=120 seconds=\d+\.\d\d$")


@pytest.fixture
def standin(tmp_path: Path) -> Path:
    return write_standin(tmp_path / "standin")


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    return unpack_plugin(tmp_path / "vllm-plugin")


# ---------------------------------------------------------------------------- delivery


def test_the_payload_holds_the_package_and_its_entry_point() -> None:
    raw = base64.b64decode(scripts.plugin_b64())
    assert raw[:2] == b"\x1f\x8b"  # gzip'd: serve_engine unpacks it with `tar -xz`
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
        entry = tar.extractfile("loom_vllm_warmup-1.0.dist-info/entry_points.txt")
        assert entry is not None
        entry_text = entry.read().decode()
    assert sorted(members) == sorted(
        [*scripts.PLUGIN_FILES, "loom_vllm_warmup", "loom_vllm_warmup-1.0.dist-info"]
    )
    for m in members.values():
        assert (m.isdir() and m.mode == 0o755) or (m.isfile() and m.mode == 0o644), m.name
        assert m.mtime == 0 and m.uid == 0
    assert entry_text == "[vllm.general_plugins]\nloom_sampler_warmup = loom_vllm_warmup:register\n"
    assert "\n" not in scripts.plugin_b64()
    assert scripts.plugin_b64() == scripts.plugin_b64()  # the same tree, the same bytes


def test_the_payload_lists_every_file_of_the_plugin_directory() -> None:
    root = Path(scripts.__file__).parent / "vllm_plugin"
    found = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    assert found == sorted(scripts.PLUGIN_FILES)


def test_importing_the_plugin_imports_no_vllm(plugin: Path, tmp_path: Path) -> None:
    # A failure to import is only logged by vLLM; everything that can fail runs in
    # register(), whose exception stops the engine start.
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "standin_engine.py").write_text(
        "import sys\nimport loom_vllm_warmup\n"
        "print('standin-result {\"vllm\": %s}' % str('vllm' in sys.modules).lower())\n"
    )
    proc = run_engine(empty, plugin, "x")
    assert proc.returncode == 0, proc.stderr
    assert result(proc) == {"vllm": False}


# ---------------------------------------------------------------------------- loading


def test_vllm_finds_the_entry_point_on_pythonpath_and_registers_the_sampler_kernels(
    standin: Path, plugin: Path
) -> None:
    proc = run_engine(standin, plugin, "engine")
    assert proc.returncode == 0, proc.stderr
    out = result(proc)
    assert out["entry_points"] == [ENTRY]
    assert out["wrapped"] is True
    # The stand-in's ContextVar rule holds: outside activate() nothing registers ...
    assert out["outside_registrations"] == 0
    # ... and the plugin's registrations landed inside the registry that compiled, next
    # to the runner's own kernel (vLLM's own warm-up still runs).
    assert out["compiled"] == sorted(["_runner_kernel", *SAMPLER_KERNELS])
    assert out["compiled_count"] == 3 + 120
    assert out["active_after"] is True  # the active registry is reset afterwards
    lines = plugin_lines(proc)
    assert len(lines) == 3, lines
    loaded = re.match(
        r"^loom-sampler-warmup plugin loaded pid=(\d+) vllm=0\.30\.0 "
        r"cuda_initialized_before=no-torch cuda_initialized_after=0 "
        r"sha256 jit_warmup\.py=([0-9a-f]{64}) topk_topp_sampler\.py=([0-9a-f]{64})$",
        lines[0],
    )
    assert loaded, lines[0]
    registered, done = REGISTERED_RE.match(lines[1]), DONE_RE.match(lines[2])
    assert registered and done, lines
    assert loaded.group(1) == registered.group(1) == done.group(1)


def test_a_spawned_engine_process_finds_it_too(standin: Path, plugin: Path) -> None:
    # vLLM's engine core and workers are child processes: they inherit PYTHONPATH.
    proc = run_engine(standin, plugin, "spawn")
    assert proc.returncode == 0, proc.stderr
    out = result(proc)
    assert out["child_exitcode"] == 0
    assert out["entry_points"] == [ENTRY]
    assert out["compiled"] == sorted(["_runner_kernel", *SAMPLER_KERNELS])
    assert [REGISTERED_RE.match(x) is not None for x in plugin_lines(proc)] == [False, True, False]


def test_without_the_plugin_the_sampler_kernels_are_not_warmed(standin: Path) -> None:
    # The defect, in the stand-in: the V2 runner registers only its own kernels.
    proc = run_engine(standin, None, "engine")
    assert proc.returncode == 0, proc.stderr
    out = result(proc)
    assert out["entry_points"] == [] and out["compiled"] == ["_runner_kernel"]
    assert plugin_lines(proc) == []


def test_the_entry_point_wraps_the_warmup_once(standin: Path, plugin: Path) -> None:
    proc = run_engine(standin, plugin, "twice")
    assert proc.returncode == 0, proc.stderr
    out = result(proc)
    assert out["same_wrapper"] is True and out["wraps_original"] is True
    assert out["compiled_count"] == 3 + 120  # each key compiled once
    assert sum(1 for x in plugin_lines(proc) if REGISTERED_RE.match(x)) == 1


# ---------------------------------------------------------------------------- refusals


def failed(proc: object) -> str:
    assert getattr(proc, "returncode", 0) != 0
    stderr = getattr(proc, "stderr", "")
    assert isinstance(stderr, str)
    assert "standin-result" not in getattr(proc, "stdout", "")
    return stderr


@pytest.mark.parametrize("version", ["0.30.1", "0.31.0", "dev"])
def test_another_vllm_version_stops_the_engine_start(
    standin: Path, plugin: Path, version: str
) -> None:
    # vLLM calls a general plugin with no try around it: the exception ends the start.
    proc = run_engine(standin, plugin, "engine", STANDIN_VLLM_VERSION=version)
    err = failed(proc)
    assert f"loom-sampler-warmup: built for vLLM 0.30.0, found {version}" in err
    assert plugin_lines(proc) == []


@pytest.mark.parametrize(
    ("drop", "says"),
    [
        ("JitWarmupRegistry.activate", "JitWarmupRegistry has no activate"),
        ("JitWarmupRegistry.warmup", "JitWarmupRegistry has no warmup"),
        ("topk_topp_triton._topp_split_mask", "topk_topp_triton has no _topp_split_mask"),
        (
            "topk_topp_sampler.register_top_k_top_p_warmups",
            "a vLLM name it needs is missing",
        ),
    ],
)
def test_a_missing_vllm_name_stops_the_engine_start(
    standin: Path, plugin: Path, drop: str, says: str
) -> None:
    proc = run_engine(standin, plugin, "engine", STANDIN_DROP=drop)
    assert f"loom-sampler-warmup: {says}" in failed(proc)
    assert not any(REGISTERED_RE.match(x) for x in plugin_lines(proc))


@pytest.mark.parametrize(
    ("env", "zero"),
    [
        # A CPU platform registers none, one that is not CUDA-like only _topk_topp.
        ({"STANDIN_PLATFORM": "cpu"}, ", ".join(KERNEL_ORDER)),
        ({"STANDIN_PLATFORM": "xpu"}, "_topp_split_stats, _topp_split_step, _topp_split_mask"),
        ({"STANDIN_NO_KEYS": "_topp_split_step"}, "_topp_split_step"),
    ],
)
def test_a_kernel_with_no_compile_key_stops_the_engine_start(
    standin: Path, plugin: Path, env: dict[str, str], zero: str
) -> None:
    proc = run_engine(standin, plugin, "engine", **env)
    assert f"loom-sampler-warmup: no compile key registered for {zero}" in failed(proc)
    assert not any(REGISTERED_RE.match(x) or DONE_RE.match(x) for x in plugin_lines(proc))


# ---------------------------------------------------------------------------- the pod


def test_engine_script_carries_the_plugin_and_the_verbose_jit_monitor() -> None:
    from poolmgr_fakes import deployment, serving_config, unique_model_id

    from loom_poolmgr import bootstrap

    for base, ranks in (("qwen3-8b", "1"), ("llama-3.3-70b-instruct-fp8", "2")):
        model = unique_model_id(base)
        dep = deployment(serving_config([model]), model, base=base)
        script = bootstrap.engine_script(
            dep, stall_s=600, ready_timeout_s=1200, start_timeout_s=900
        )
        assert scripts.script_var(script, "PLUGIN_B64") == scripts.plugin_b64()
        assert scripts.script_var(script, "JIT_WARMUP_RANKS") == ranks, base
        argv = scripts.script_var(script, "ENGINE_CMD")
        assert isinstance(argv, list)
        assert argv.count("--jit-monitor-verbose") == 1
        assert "--jit-monitor-mode" not in argv  # its default, warn: never error
        assert "--enable-prompt-tokens-details" in argv
