"""The serving pod's shell scripts (docs/phase1-m2-spec.md §5, §11 "Serve scripts").

- `serve_start`: the pod's start command (RunPod's `cmd`, under `bash -c`): the
  lease watchdog and sshd;
- `serve_bootstrap`: over SSH (`bash -s`) with the secrets after it on stdin: the two
  uids, the proxy's files, the proxy;
- `serve_engine`: over SSH, detached (`run_detached`), no secrets: weights, engine,
  the pod's 1 s sampler (`pod_sampler.py`, its source in `SAMPLER_B64`: `sampler_b64()`),
  the vLLM sampler warm-up plugin (`vllm_plugin/`, a gzip'd tar in `PLUGIN_B64`),
  isolation checks, then the traffic warm-up and compile probe (`pod_warmup.py`, its
  source in `WARMUP_B64`: `warmup_b64()`), then the compile guard (`pod_compile_guard.py`,
  its source in `GUARD_B64`: `guard_b64()`);
- `serve_lease`: over SSH (`bash -s`): an atomic write of the lease file.

`render(name, **values)` has the bench's `render_script` contract
(`loom_bench.providers.aws_ssm`): each template starts with `# requires: NAME ...`, and
exactly those variables must be given. They are prepended as `shlex.quote`d bash
assignments (lists become bash arrays) after `set -euo pipefail`, followed by this
package's own `common.sh` (`stage`, `sysinfo`, `fail`, `fail_log`). No variable ever
carries a secret: secrets reach a pod only on SSH stdin (`loom_poolmgr.bootstrap`).
"""

from __future__ import annotations

import base64
import gzip
import io
import re
import shlex
import tarfile
from collections.abc import Sequence
from importlib.resources import files

ScriptValue = str | int | Sequence[str]

SCRIPTS = ("serve_start", "serve_bootstrap", "serve_engine", "serve_lease")

_REQUIRES_RE = re.compile(r"^# requires:(.*)$", re.MULTILINE)
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _template(name: str) -> str:
    if name not in (*SCRIPTS, "common"):
        raise ValueError(f"unknown serve script {name!r} (one of {', '.join(SCRIPTS)})")
    # A Windows checkout may hold CRLF; bash would read every \r as part of a word.
    return (files("loom_poolmgr.scripts") / f"{name}.sh").read_text().replace("\r\n", "\n")


def sampler_source() -> str:
    """`pod_sampler.py`'s source (serve_engine runs it with `python3 -I -c`)."""
    text = (files("loom_poolmgr.scripts") / "pod_sampler.py").read_text()
    return text.replace("\r\n", "\n")


def sampler_b64() -> str:
    """serve_engine's `SAMPLER_B64`: `sampler_source()` as one line of base64, so the
    rendered script keeps one line per variable (`script_var` reads them that way)."""
    return base64.b64encode(sampler_source().encode()).decode()


# Pod fix part 1: the vLLM general plugin serve_engine unpacks into the engine's
# PYTHONPATH (`vllm_plugin/loom_vllm_warmup/__init__.py` says what it does). Its files,
# relative to `vllm_plugin/`: the package and the `.dist-info` whose `entry_points.txt`
# vLLM finds. Listed, not walked, so no cache file a test run leaves there travels.
PLUGIN_FILES = (
    "loom_vllm_warmup/__init__.py",
    "loom_vllm_warmup-1.0.dist-info/METADATA",
    "loom_vllm_warmup-1.0.dist-info/entry_points.txt",
)


def plugin_tar() -> bytes:
    """`PLUGIN_FILES` as an uncompressed tar (ustar): their directories (0755) then the
    files (0644), owner 0, mtime 0, LF line ends, so the same tree gives the same bytes."""
    root = files("loom_poolmgr.scripts") / "vllm_plugin"
    dirs = sorted({name.rsplit("/", 1)[0] for name in PLUGIN_FILES})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for d in dirs:
            info = tarfile.TarInfo(d)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for name in PLUGIN_FILES:
            data = root.joinpath(*name.split("/")).read_bytes().replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def plugin_b64() -> str:
    """serve_engine's `PLUGIN_B64`: `plugin_tar()` gzip'd (mtime 0, so the same tree
    gives the same bytes) as one line of base64. Gzip'd because a plain tar's zero padding
    encodes as long runs of `A`, which match any other tar's base64, the secrets payload's
    included (test_poolmgr_mgr_create's search for it in the rendered scripts)."""
    return base64.b64encode(gzip.compress(plugin_tar(), compresslevel=9, mtime=0)).decode()


# Part 2 of the Cause A fix (C10 FAIL, 2026-12-10): the traffic warm-up and compile probe.
def warmup_source() -> str:
    """`pod_warmup.py`'s source (serve_engine runs it with `python3 -I -c`)."""
    text = (files("loom_poolmgr.scripts") / "pod_warmup.py").read_text()
    return text.replace("\r\n", "\n")


def warmup_b64() -> str:
    """serve_engine's `WARMUP_B64`: `warmup_source()` as one line of base64."""
    return base64.b64encode(warmup_source().encode()).decode()


# Part 3 of the pod fix (C10 FAIL of 2026-12-10, Cause A): the compile guard's source.
def guard_source() -> str:
    """`pod_compile_guard.py`'s source (serve_engine runs it with `python3 -I -c`)."""
    text = (files("loom_poolmgr.scripts") / "pod_compile_guard.py").read_text()
    return text.replace("\r\n", "\n")


def guard_b64() -> str:
    """serve_engine's `GUARD_B64`: `guard_source()` as one line of base64."""
    return base64.b64encode(guard_source().encode()).decode()


def required_vars(name: str) -> frozenset[str]:
    """The variables template `name` requires (its `# requires:` line)."""
    m = _REQUIRES_RE.search(_template(name))
    if m is None:
        raise ValueError(f"script {name} has no '# requires:' line")
    return frozenset(m.group(1).split())


def _assign(name: str, value: ScriptValue) -> str:
    if not _NAME_RE.match(name):
        raise ValueError(f"invalid script variable {name!r}")
    if isinstance(value, bool):
        raise TypeError(f"{name}: use 0/1, not a bool")
    if isinstance(value, str | int):
        return f"{name}={shlex.quote(str(value))}"
    return f"{name}=({' '.join(shlex.quote(str(v)) for v in value)})"


def render(name: str, **values: ScriptValue) -> str:
    """Bash script for template `name` with exactly its required variables set."""
    body = _template(name)
    required = required_vars(name)
    missing, extra = required - values.keys(), values.keys() - required
    if missing or extra:
        raise ValueError(f"script {name}: missing {sorted(missing)}, unexpected {sorted(extra)}")
    lines = ["#!/bin/bash", "set -euo pipefail", "umask 022"]
    lines += [_assign(k, values[k]) for k in sorted(values)]
    return "\n".join(lines) + "\n\n" + _template("common") + "\n" + body


def script_name(script: str) -> str:
    """Which template a rendered script came from, by its `# requires:` line (each
    template requires a different set). For fakes that answer the manager's SSH calls."""
    m = _REQUIRES_RE.search(script)
    if m is None:
        raise ValueError("not a rendered serve script")
    found = frozenset(m.group(1).split())
    for name in SCRIPTS:
        if required_vars(name) == found:
            return name
    raise ValueError(f"no serve script requires {sorted(found)}")


def script_var(script: str, name: str) -> str | list[str]:
    """A variable as rendered into `script`: a string, or a list for an array."""
    m = re.search(rf"^{re.escape(name)}=(.*)$", script, re.MULTILINE)
    if m is None:
        raise KeyError(name)
    raw = m.group(1)
    if raw.startswith("("):
        # Arrays are rendered on one line, each element quoted.
        return shlex.split(raw[1:-1])
    (value,) = shlex.split(raw)
    return value
