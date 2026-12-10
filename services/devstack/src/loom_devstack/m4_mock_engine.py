"""The free rehearsal's mock engine at C10's 8B shape (docs/phase1-m4-spec.md §3 step 1,
§5 "Load test", "The rehearsal's C10"): `loom-m4-acceptance rehearse` pipes it into the
poolmgr container, where the mock backend (`loom_poolmgr.local`, serving mode m3) runs each
pod's engine (`python -m loom_bench.mock`) as a subprocess on a loopback port:

    python - mock-timing <pod id>     # M4_DATA: {"set": {<timing fields>}} or {"set": null}

It finds the pod's engine by its standard output, the pod's `engine.log` in the pod's own
directory (`<state dir>/pods/<pod id>/engine.log`, `loom_poolmgr.local`), and its port by
its command line (`--port N`), then reads (`"set": null`) or changes the engine's timing
(`GET` / `POST http://127.0.0.1:<port>/mock/timing`, the mock's own endpoint; the pod
proxy forwards no such path). It prints one JSON object: the engine's pid count, its
timing before and after, and its step clock's statistics (`loom_bench.mock.engine
.ClockStats`). A pod that has no mock engine (a RunPod pod: vLLM is not on this machine)
is found nowhere, and the program fails: it never sends anything elsewhere.

Standard library and httpx only (the poolmgr image has no loom_devstack). Nothing secret
is read or printed.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from typing import Any

POD_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
ENGINE_MODULE = "loom_bench.mock"
ENGINE_LOG = "engine.log"
TIMEOUT_S = 10.0


def find_engines(
    pod_id: str, proc: str = "/proc", readlink: Callable[[str], str] = os.readlink
) -> list[tuple[int, int]]:
    """(pid, port) of every running `python -m loom_bench.mock` whose standard output is
    `.../<pod_id>/engine.log` (the local backend's pod directory)."""
    out: list[tuple[int, int]] = []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if ENGINE_MODULE not in argv or "--port" not in argv:
            continue
        try:
            stdout = readlink(os.path.join(proc, pid, "fd", "1"))
        except OSError:
            continue
        head, name = os.path.split(stdout)
        if name != ENGINE_LOG or os.path.basename(head) != pod_id:
            continue
        at = argv.index("--port") + 1
        if at < len(argv) and argv[at].isdigit():
            out.append((int(pid), int(argv[at])))
    return out


def timing(port: int, changes: dict[str, Any] | None) -> dict[str, Any]:
    """The engine's `/mock/timing`: changed to `changes` first when given. Returns its
    timing before (None when only read), after, and its step clock's statistics (read
    before the change, so they cover the period since the last change)."""
    import httpx

    base = f"http://127.0.0.1:{port}/mock/timing"
    with httpx.Client(timeout=TIMEOUT_S, trust_env=False) as client:
        r = client.get(base)
        r.raise_for_status()
        before = r.json()
        if changes is None:
            return {"previous": None, "timing": before["timing"], "clock": before["clock"]}
        r = client.post(base, json=changes)
        r.raise_for_status()
        after = r.json()
    return {"previous": after["previous"], "timing": after["timing"], "clock": before["clock"]}


def run(
    pod_id: str,
    data: Any,
    proc: str = "/proc",
    readlink: Callable[[str], str] = os.readlink,
) -> dict[str, Any]:
    if not isinstance(data, dict) or "set" not in data:
        raise ValueError("M4_DATA is not {'set': ...}")
    changes = data["set"]
    if changes is not None and not isinstance(changes, dict):
        raise ValueError("'set' is not an object")
    found = find_engines(pod_id, proc, readlink)
    if len(found) != 1:
        return {"engines": len(found)}
    _, port = found[0]
    return {"engines": 1, **timing(port, changes)}


def main(argv: list[str], data: Any) -> int:
    if len(argv) != 2 or argv[0] != "mock-timing" or not POD_ID.match(argv[1]):
        sys.stderr.write("usage: python - mock-timing <pod id>\n")
        return 2
    try:
        out = run(argv[1], data)
    except Exception as e:
        sys.stderr.write(f"m4_mock_engine: failed: {type(e).__name__}\n")
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], globals().get("M4_DATA")))
