"""Machine-speed probe for the A/B job (measurement only; see README.md).

    taskset -c 0 python gwp_calib.py [--blocks 7] [--ops 20000]

Times a fixed piece of pure-Python work, the kind the gateway does per chunk (parse an
SSE line's JSON, drop a key, dump it again), in `--blocks` blocks of `--ops` operations,
and prints one JSON line: the median and the lowest block's operations per second. The
A/B job runs it on CPUs 0 and 1 (the gateway's) before and after every run, with the
same interpreter each time, so a change of the runner's speed during the job shows as a
change of this number, apart from any change of the gateway.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time

CHUNK = (
    '{"id":"chatcmpl-0123456789abcdef","object":"chat.completion.chunk","created":1796843359,'
    '"model":"meta-llama/Llama-3.1-8B-Instruct","choices":[{"index":0,"delta":'
    '{"content":" token"},"logprobs":null,"finish_reason":null}],'
    '"usage":{"prompt_tokens":512,"total_tokens":600,"completion_tokens":88}}'
)


def block(ops: int) -> float:
    line = "data: " + CHUNK
    t0 = time.perf_counter()
    for _ in range(ops):
        obj = json.loads(line[6:])
        obj.pop("usage", None)
        out = "data: " + json.dumps(obj, separators=(",", ":")) + "\n\n"
    t1 = time.perf_counter()
    assert out
    return ops / (t1 - t0)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--blocks", type=int, default=7)
    p.add_argument("--ops", type=int, default=20000)
    a = p.parse_args()
    block(a.ops // 10)  # warm-up
    rates = [block(a.ops) for _ in range(a.blocks)]
    cpus = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    print(json.dumps({
        "cpus": cpus,
        "ops_per_block": a.ops,
        "blocks": a.blocks,
        "median_kops_per_s": round(statistics.median(rates) / 1000, 2),
        "min_kops_per_s": round(min(rates) / 1000, 2),
    }))  # fmt: skip


if __name__ == "__main__":
    main()
