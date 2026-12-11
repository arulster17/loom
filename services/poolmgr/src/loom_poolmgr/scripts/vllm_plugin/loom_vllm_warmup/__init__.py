"""Loom's vLLM general plugin on serving pods: compile vLLM 0.30.0's top-k/top-p sampler
kernels at engine start, not in the middle of traffic (pod fix part 1).

Why. The paid M4 8B session of 2026-12-10 (release a0f7154) measured five engine stops of
2.5 to 6.8 s, each a Triton JIT compile of a sampling kernel (`_topk_topp_kernel` and the
three `_topp_sb_*` split kernels, among others) the first time a sampled request shared a
batch with greedy ones. vLLM 0.30.0's V2 model runner never registers the sampler
warm-ups, so its own kernel warm-up has nothing to compile for them ("JIT kernel warmup
finished in 0.00s"), and every pod starts with an empty compile cache.

Upstream: vLLM issue #54425, fixed on main only by PR #54630 (commit
2603341622d91d3af8d12fddc5ce127f1936fb3e, merged 2026-12-08), which calls
`register_top_k_top_p_warmups()` inside `jit_warmup_registry.activate()` in the V2
model runner on CUDA. v0.31.0 makes that call on ROCm only, and v0.35.0 still gates it.
This plugin makes the same call, in the registry that is about to compile, at the start
of that registry's `warmup()`. Upstream makes it on the last pipeline rank only; here
every rank registers (the serving models run with pipeline parallel size 1).
The Gumbel and logprobs kernels are not registered by that call, upstream or here.

How vLLM runs it (v0.30.0, read in source): `vllm.plugins.load_general_plugins()` loads
the entry points of group `vllm.general_plugins` in every vLLM process (the API server,
the engine core, each worker) and calls them with no try around the call, so an
exception here stops the engine start; a plugin that fails to import is only logged,
which serve_engine's log check turns into a failed start. The entry point is this
package's `loom_vllm_warmup-1.0.dist-info/entry_points.txt`; serve_engine puts the
directory holding both on the engine's `PYTHONPATH`. `kernel_warmup()` then calls
`worker.model_runner.jit_warmup_registry.warmup()`, which this plugin wraps on the class.

What it prints (stdout, one write per line, read by serve_engine anywhere in a line:
vLLM puts `(EngineCore pid=N) ` or `(Worker_TP0 pid=N) ` before each):

- `loom-sampler-warmup plugin loaded pid=P vllm=V cuda_initialized_before=X
  cuda_initialized_after=X sha256 jit_warmup.py=H topk_topp_sampler.py=H`, at load, in
  every vLLM process (`cuda_initialized_*`: `torch.cuda.is_initialized()` before and
  after this plugin imports vLLM's warm-up module, `no-torch` when torch is not yet
  imported; the hashes are information only);
- `loom-sampler-warmup registered pid=P kernels=4 keys=K per_kernel=NAME:N,... num_sm=S
  max_num_seqs=M vllm=V cuda_initialized=X`, in each process that runs the warm-up
  (one per tensor-parallel rank), before vLLM compiles; `keys` counts the four kernels'
  compile keys as the registry expands them; `num_sm` is the SM count the kernels use
  (`num_compute_units()`);
- `loom-sampler-warmup done pid=P keys=K seconds=S` once the registry's whole warm-up
  (every kernel registered in it, these four included) has finished in S seconds.

It raises, which fails the engine start, on a vLLM other than 0.30.0, on any vLLM name it
uses being missing, and on any of the four kernels having no compile key. It is tied to
0.30.0 on purpose: an engine upgrade fails until someone reads the new version's source.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import os
import sys
import time
from collections.abc import Callable
from typing import Any

EXPECTED_VLLM = "0.30.0"
MARK = "loom-sampler-warmup"
# The four kernels `register_top_k_top_p_warmups()` registers on CUDA (v0.30.0,
# `vllm/v1/sample/ops/topk_topp_sampler.py`), by their names in
# `vllm.v1.sample.ops.topk_topp_triton`.
KERNELS = ("_topk_topp", "_topp_split_stats", "_topp_split_step", "_topp_split_mask")
# What this plugin uses of `JitWarmupRegistry`: on the class, and on the instance.
REGISTRY_CLASS_NAMES = ("warmup", "activate", "register", "_active")
REGISTRY_INSTANCE_NAMES = ("_registrations", "vllm_config")
# vLLM files whose sha256 is printed (information only), relative to the vllm package.
HASHED_FILES = ("model_executor/warmup/jit_warmup.py", "v1/sample/ops/topk_topp_sampler.py")
WRAPPED_FLAG = "_loom_wrapped"


def _say(text: str) -> None:
    # One write per line, so another thread's output cannot land inside it.
    sys.stdout.write(f"{MARK} {text}\n")
    sys.stdout.flush()


def _cuda_initialized() -> str:
    torch = sys.modules.get("torch")
    if torch is None:
        return "no-torch"
    try:
        return "1" if torch.cuda.is_initialized() else "0"
    except Exception as e:  # information only
        return f"unknown:{type(e).__name__}"


def _sha256(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError as e:
        return f"unreadable:{type(e).__name__}"


def _missing(obj: Any, names: tuple[str, ...]) -> list[str]:
    return [n for n in names if not hasattr(obj, n)]


def count_keys(registry: Any, kernel: Any) -> int:
    """`kernel`'s distinct compile keys in `registry`, expanded as v0.30.0's
    `JitWarmupRegistry.warmup` expands them (`jit_warmup.py`, its first loop)."""
    keys: dict[Any, None] = {}
    for args, kwargs in registry._registrations.get(kernel, []):
        if (
            not args
            and not kwargs
            and "vllm_config" in inspect.signature(kernel.get_warmup_keys).parameters
        ):
            kwargs = {"vllm_config": registry.vllm_config}
        for key in kernel.get_warmup_keys(*args, **kwargs):
            keys[key] = None
    return len(keys)


def _wrap(original: Callable[[Any], None], version: str) -> Callable[[Any], None]:
    @functools.wraps(original)
    def warmup(self: Any) -> None:
        missing = _missing(self, REGISTRY_INSTANCE_NAMES)
        if missing:
            raise RuntimeError(f"{MARK}: JitWarmupRegistry has no {', '.join(missing)}")
        try:
            from vllm.utils.platform_utils import (  # type: ignore[import-not-found]
                num_compute_units,
            )
            from vllm.v1.sample.ops import (  # type: ignore[import-not-found]
                topk_topp_triton,
            )
            from vllm.v1.sample.ops.topk_topp_sampler import (  # type: ignore[import-not-found]
                register_top_k_top_p_warmups,
            )
        except ImportError as e:
            raise RuntimeError(f"{MARK}: a vLLM name it needs is missing: {e}") from e
        kernels = {name: getattr(topk_topp_triton, name, None) for name in KERNELS}
        absent = [name for name, k in kernels.items() if k is None]
        if absent:
            raise RuntimeError(f"{MARK}: topk_topp_triton has no {', '.join(absent)}")
        # What upstream PR #54630 does: register inside this registry, made active.
        with self.activate():
            register_top_k_top_p_warmups()
        per_kernel = {name: count_keys(self, k) for name, k in kernels.items()}
        zero = [name for name, n in per_kernel.items() if n == 0]
        if zero:
            raise RuntimeError(f"{MARK}: no compile key registered for {', '.join(zero)}")
        scheduler = getattr(self.vllm_config, "scheduler_config", None)
        max_num_seqs = getattr(scheduler, "max_num_seqs", None)
        if max_num_seqs is None:
            raise RuntimeError(f"{MARK}: vllm_config has no scheduler_config.max_num_seqs")
        keys = sum(per_kernel.values())
        _say(
            f"registered pid={os.getpid()} kernels={len(per_kernel)} keys={keys} "
            f"per_kernel={','.join(f'{n}:{c}' for n, c in per_kernel.items())} "
            f"num_sm={num_compute_units()} max_num_seqs={max_num_seqs} vllm={version} "
            f"cuda_initialized={_cuda_initialized()}"
        )
        t0 = time.perf_counter()
        original(self)
        _say(f"done pid={os.getpid()} keys={keys} seconds={time.perf_counter() - t0:.2f}")

    setattr(warmup, WRAPPED_FLAG, True)
    return warmup


def register() -> None:
    """vLLM's general plugin entry point (`loom_sampler_warmup`)."""
    import vllm  # type: ignore[import-not-found]

    version = getattr(vllm, "__version__", None)
    if version != EXPECTED_VLLM:
        raise RuntimeError(
            f"{MARK}: built for vLLM {EXPECTED_VLLM}, found {version}: read the new "
            "version's sampler warm-up before changing this plugin"
        )
    root = os.path.dirname(os.path.abspath(vllm.__file__))
    hashes = " ".join(
        f"{os.path.basename(p)}={_sha256(os.path.join(root, p))}" for p in HASHED_FILES
    )
    before = _cuda_initialized()
    try:
        from vllm.model_executor.warmup import jit_warmup  # type: ignore[import-not-found]
    except ImportError as e:
        raise RuntimeError(f"{MARK}: a vLLM name it needs is missing: {e}") from e
    after = _cuda_initialized()
    registry = getattr(jit_warmup, "JitWarmupRegistry", None)
    if registry is None:
        raise RuntimeError(
            f"{MARK}: vllm.model_executor.warmup.jit_warmup has no JitWarmupRegistry"
        )
    missing = _missing(registry, REGISTRY_CLASS_NAMES)
    if missing:
        raise RuntimeError(f"{MARK}: JitWarmupRegistry has no {', '.join(missing)}")
    _say(
        f"plugin loaded pid={os.getpid()} vllm={version} cuda_initialized_before={before} "
        f"cuda_initialized_after={after} sha256 {hashes}"
    )
    if getattr(registry.warmup, WRAPPED_FLAG, False):
        return  # loaded before in this process: wrap once
    registry.warmup = _wrap(registry.warmup, version)
