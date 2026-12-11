"""A stand-in `vllm` package for the sampler warm-up plugin's tests (pod fix part 1).

CI has no GPU and no vLLM. The stand-in keeps what the plugin relies on, as vLLM 0.30.0
has it (read in its source):

- `vllm.plugins.load_general_plugins()`: the entry points of group
  `vllm.general_plugins`, each `load()`ed inside a try that only logs, then called with
  no try (`vllm/plugins/__init__.py`);
- `JitWarmupRegistry` (`vllm/model_executor/warmup/jit_warmup.py`): the class-level
  `ContextVar` `_active`, `activate()` setting and resetting it, the classmethod
  `register()` that drops a registration made while no registry is active, `_add()`'s
  dedup, and `warmup()` expanding each kernel's keys (with `vllm_config` passed when the
  registration has no arguments and `get_warmup_keys` takes it) and compiling them;
- `register_top_k_top_p_warmups()` registering `_topk_topp`, and the three split
  kernels only on a CUDA-like platform (`vllm/v1/sample/ops/topk_topp_sampler.py`);
- `num_compute_units()` (`vllm/utils/platform_utils.py`).

Knobs (environment): `STANDIN_VLLM_VERSION` (default 0.30.0), `STANDIN_PLATFORM`
(`cuda` default, `rocm`, or `cpu`: no split kernels), `STANDIN_NUM_SM` (142),
`STANDIN_NO_KEYS` (kernel names whose `get_warmup_keys` returns nothing), `STANDIN_DROP`
(names removed: `JitWarmupRegistry.<attr>`, `topk_topp_triton.<name>` or
`topk_topp_sampler.register_top_k_top_p_warmups`).

`standin_engine.py` plays the engine: modes `engine` (load the plugins, then what the V2
runner and `kernel_warmup` do; prints `standin-result <json>`), `spawn` (the same in a
`multiprocessing` spawn child), `twice` (the entry point called twice), `serve` (as
`engine`, its lines prefixed `(EngineCore pid=N) ` as vLLM's `decorate_logs` does, then
it creates `STANDIN_READY_FILE` when set and stays up as an engine would).
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from loom_poolmgr import scripts

FILES: dict[str, str] = {
    "vllm/__init__.py": """\
import os

__version__ = os.environ.get("STANDIN_VLLM_VERSION", "0.30.0")
""",
    "vllm/plugins/__init__.py": """\
import logging
import os

logger = logging.getLogger(__name__)
DEFAULT_PLUGINS_GROUP = "vllm.general_plugins"
plugins_loaded = False


def load_plugins_by_group(group):
    from importlib.metadata import entry_points

    raw = os.environ.get("VLLM_PLUGINS")
    allowed = None if raw is None else raw.split(",")
    plugins = {}
    for plugin in entry_points(group=group):
        if allowed is None or plugin.name in allowed:
            try:
                plugins[plugin.name] = plugin.load()
            except Exception:
                logger.exception("Failed to load plugin %s", plugin.name)
    return plugins


def load_general_plugins():
    global plugins_loaded
    if plugins_loaded:
        return
    plugins_loaded = True
    for func in load_plugins_by_group(DEFAULT_PLUGINS_GROUP).values():
        func()
""",
    "vllm/model_executor/__init__.py": "import torch  # noqa: F401  (vLLM's own does)\n",
    "vllm/model_executor/warmup/__init__.py": "",
    "vllm/model_executor/warmup/jit_warmup.py": """\
import inspect
import os
from contextlib import contextmanager
from contextvars import ContextVar


class JitWarmupRegistry:
    _active = ContextVar("active_jit_warmup_registry", default=None)

    def __init__(self, vllm_config):
        self.vllm_config = vllm_config
        self._registrations = {}

    @contextmanager
    def activate(self):
        token = self._active.set(self)
        try:
            yield
        finally:
            self._active.reset(token)

    @classmethod
    def register(cls, kernel, *args, **kwargs):
        registry = cls._active.get()
        if registry is not None:
            registry._add(kernel, args, kwargs)

    def _add(self, kernel, args, kwargs):
        registrations = self._registrations.setdefault(kernel, [])
        if (args, kwargs) not in registrations:
            registrations.append((args, kwargs))

    def __len__(self):
        return sum(len(r) for r in self._registrations.values())

    def warmup(self):
        items = []
        for kernel, registrations in self._registrations.items():
            keys = {}
            for args, kwargs in registrations:
                if (
                    not args
                    and not kwargs
                    and "vllm_config" in inspect.signature(kernel.get_warmup_keys).parameters
                ):
                    kwargs = {"vllm_config": self.vllm_config}
                for key in kernel.get_warmup_keys(*args, **kwargs):
                    keys[key] = None
            if keys:
                items.append((kernel, keys))
        for kernel, keys in items:
            kernel.compile_many(keys)


class StandinKernel:
    \"\"\"A kernel: `count` compile keys; compiling one appends it to COMPILED.\"\"\"

    def __init__(self, name, count):
        self.name = name
        self.count = count

    def register_warmup(self, *args, **kwargs):
        JitWarmupRegistry.register(self, *args, **kwargs)

    def get_warmup_keys(self, *args, **kwargs):
        if self.name in os.environ.get("STANDIN_NO_KEYS", "").split(","):
            return []
        return [(self.name, i) for i in range(self.count)]

    def compile_many(self, keys):
        COMPILED.extend(keys)


COMPILED = []
# A kernel the V2 runner registers itself (vLLM's own warm-up still runs).
runner_kernel = StandinKernel("_runner_kernel", 3)

for _name in os.environ.get("STANDIN_DROP", "").split(","):
    if _name.startswith("JitWarmupRegistry."):
        delattr(JitWarmupRegistry, _name.split(".", 1)[1])
""",
    "vllm/utils/__init__.py": "",
    "vllm/utils/platform_utils.py": """\
import os


def num_compute_units(device_id=0):
    return int(os.environ.get("STANDIN_NUM_SM", "142"))
""",
    "vllm/v1/__init__.py": "",
    "vllm/v1/sample/__init__.py": "",
    "vllm/v1/sample/ops/__init__.py": "",
    "vllm/v1/sample/ops/topk_topp_triton.py": """\
import os

from vllm.model_executor.warmup.jit_warmup import StandinKernel
from vllm.utils.platform_utils import num_compute_units  # noqa: F401  (as the real one)

_topk_topp = StandinKernel("_topk_topp", 20)
_topp_split_stats = StandinKernel("_topp_split_stats", 33)
_topp_split_step = StandinKernel("_topp_split_step", 60)
_topp_split_mask = StandinKernel("_topp_split_mask", 7)

for _name in os.environ.get("STANDIN_DROP", "").split(","):
    if _name.startswith("topk_topp_triton."):
        del globals()[_name.split(".", 1)[1]]
""",
    "vllm/v1/sample/ops/topk_topp_sampler.py": """\
import os

from vllm.v1.sample.ops import topk_topp_triton as _tt


def register_top_k_top_p_warmups():
    if os.environ.get("STANDIN_PLATFORM", "cuda") != "cpu":
        _tt._topk_topp.register_warmup()
        if os.environ.get("STANDIN_PLATFORM", "cuda") in ("cuda", "rocm"):
            _tt._topp_split_stats.register_warmup()
            _tt._topp_split_step.register_warmup()
            _tt._topp_split_mask.register_warmup()


if "topk_topp_sampler.register_top_k_top_p_warmups" in os.environ.get("STANDIN_DROP", ""):
    del register_top_k_top_p_warmups
""",
    "torch/__init__.py": """\
class cuda:
    @staticmethod
    def is_initialized():
        return False
""",
    "standin_engine.py": """\
import json
import multiprocessing
import os
import sys
import time


class Prefixed:
    \"\"\"What vLLM's decorate_logs does to an engine process's stdout.\"\"\"

    def __init__(self, out, prefix):
        self.out, self.prefix, self.at_start = out, prefix, True

    def write(self, text):
        for part in text.splitlines(keepends=True):
            if self.at_start:
                self.out.write(self.prefix)
            self.out.write(part)
            self.at_start = part.endswith("\\n")
        return len(text)

    def flush(self):
        self.out.flush()


def engine():
    from importlib.metadata import entry_points

    from vllm.plugins import load_general_plugins

    load_general_plugins()
    from vllm.model_executor.warmup import jit_warmup

    class Scheduler:
        max_num_seqs = 256

    class Config:
        scheduler_config = Scheduler()

    # The ContextVar rule: a registration made while no registry is active is dropped
    # (not checked when a name the call needs was removed on purpose).
    outside = jit_warmup.JitWarmupRegistry(Config())
    if not os.environ.get("STANDIN_DROP"):
        from vllm.v1.sample.ops.topk_topp_sampler import register_top_k_top_p_warmups

        register_top_k_top_p_warmups()
    # What the V2 runner does: its own registrations inside activate(), then
    # kernel_warmup's registry.warmup().
    registry = jit_warmup.JitWarmupRegistry(Config())
    with registry.activate():
        jit_warmup.runner_kernel.register_warmup()
    registry.warmup()
    found = entry_points(group="vllm.general_plugins")
    return {
        "entry_points": sorted(f"{e.name}={e.value}" for e in found),
        "outside_registrations": len(outside),
        "compiled": sorted({k[0]: 0 for k in jit_warmup.COMPILED}),
        "compiled_count": len(jit_warmup.COMPILED),
        "active_after": jit_warmup.JitWarmupRegistry._active.get() is None,
        "wrapped": getattr(jit_warmup.JitWarmupRegistry.warmup, "_loom_wrapped", False),
    }


def child(queue):
    queue.put(engine())


def main(mode):
    if mode == "engine":
        result = engine()
    elif mode == "spawn":
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        p = ctx.Process(target=child, args=(queue,))
        p.start()
        result = queue.get(timeout=60)
        p.join(60)
        result["child_exitcode"] = p.exitcode
    elif mode == "twice":
        import loom_vllm_warmup
        from vllm.model_executor.warmup import jit_warmup

        original = jit_warmup.JitWarmupRegistry.warmup
        loom_vllm_warmup.register()
        once = jit_warmup.JitWarmupRegistry.warmup
        loom_vllm_warmup.register()
        result = {
            "same_wrapper": jit_warmup.JitWarmupRegistry.warmup is once,
            "wraps_original": once.__wrapped__ is original,
        }
        result.update(engine())
    elif mode == "serve":
        sys.stdout = Prefixed(sys.stdout, "(EngineCore pid=%d) " % os.getpid())
        result = engine()
        print("standin-result " + json.dumps(result), flush=True)
        # Up, as a real engine is once its warm-up is done (the tests' /health waits).
        ready = os.environ.get("STANDIN_READY_FILE")
        if ready:
            open(ready, "w").close()
        while True:
            time.sleep(1)
    else:
        raise SystemExit("unknown mode %r" % mode)
    print("standin-result " + json.dumps(result), flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
""",
}


def write_standin(root: Path) -> Path:
    """The stand-in `vllm` (and `torch`) package and `standin_engine.py` under `root`."""
    for rel, text in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def unpack_plugin(dest: Path) -> Path:
    """`PLUGIN_B64` unpacked into `dest`, as serve_engine unpacks it."""
    dest.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(scripts.plugin_b64())
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")
    return dest


def run_engine(
    standin: Path, plugin_dir: Path | None, mode: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """`standin_engine.py <mode>` in a fresh interpreter, with the stand-in and (when
    given) the unpacked plugin on PYTHONPATH."""
    path = [str(standin)] + ([str(plugin_dir)] if plugin_dir is not None else [])
    full = {k: v for k, v in os.environ.items() if not k.startswith(("STANDIN_", "VLLM_"))}
    full |= {"PYTHONPATH": os.pathsep.join(path), "PYTHONDONTWRITEBYTECODE": "1", **env}
    return subprocess.run(
        [sys.executable, "-s", str(standin / "standin_engine.py"), mode],
        env=full,
        capture_output=True,
        text=True,
        timeout=120,
    )


def result(proc: subprocess.CompletedProcess[str]) -> dict[str, object]:
    """The `standin-result` JSON a run printed."""
    for line in proc.stdout.splitlines():
        if "standin-result " in line:
            out = json.loads(line.split("standin-result ", 1)[1])
            assert isinstance(out, dict)
            return out
    raise AssertionError(f"no standin-result line: {proc.stdout!r} {proc.stderr!r}")


def plugin_lines(proc: subprocess.CompletedProcess[str]) -> list[str]:
    """The plugin's own lines a run printed."""
    return [x for x in proc.stdout.splitlines() if "loom-sampler-warmup " in x]
