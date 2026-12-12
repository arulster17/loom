"""Side processes of the gateway profile (measurement only):

    python gwp_side.py scrape --url http://127.0.0.1:9100/metrics --out scrapes.jsonl
    python gwp_side.py burn --fraction 0.25

`scrape` reads the gateway's metrics page as the box's two scrapers do
(deploy/prometheus.yml: Prometheus every 15 s; deploy/cloudwatch-prometheus.yml: the
CloudWatch agent every 60 s, which aligns its collection to the minute). Prometheus is
imitated every 15 s at second 7.5 of each quarter minute; the CloudWatch agent at second
0 of even minutes only, so minutes with and without a scrape at :00 can be compared. One
JSON line per scrape: which, start (unix), duration ms, bytes.

`burn` spends `--fraction` of one CPU in 5 ms slices, standing in for the box's other
processes (pool manager, billing, web, Prometheus) during C10's gateway reps.
"""

from __future__ import annotations

import argparse
import json
import math
import time

import httpx

PROM_PERIOD_S = 15.0
PROM_OFFSET_S = 7.5
SLICE_S = 0.005


def next_scrape(now: float) -> tuple[float, str]:
    prom = math.floor((now - PROM_OFFSET_S) / PROM_PERIOD_S + 1) * PROM_PERIOD_S + PROM_OFFSET_S
    minute = math.floor(now / 60 + 1) * 60
    while int(minute // 60) % 2:
        minute += 60
    return (prom, "prometheus") if prom < minute else (minute, "cloudwatch")


def scrape(url: str, out: str) -> None:
    with httpx.Client(timeout=10, trust_env=False) as http, open(out, "a") as f:
        while True:
            at, which = next_scrape(time.time())
            time.sleep(max(0.0, at - time.time()))
            start = time.time()
            t0 = time.perf_counter()
            try:
                size: int | None = len(http.get(url).content)
                error = None
            except httpx.HTTPError as e:
                size, error = None, type(e).__name__
            took = (time.perf_counter() - t0) * 1000
            line = {"which": which, "start": round(start, 4), "ms": round(took, 3), "bytes": size}
            if error:
                line["error"] = error
            f.write(json.dumps(line) + "\n")
            f.flush()


def burn(fraction: float) -> None:
    idle = SLICE_S * (1 - fraction) / fraction
    while True:
        end = time.perf_counter() + SLICE_S
        while time.perf_counter() < end:
            pass
        time.sleep(idle)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scrape")
    s.add_argument("--url", required=True)
    s.add_argument("--out", required=True)
    b = sub.add_parser("burn")
    b.add_argument("--fraction", type=float, required=True)
    args = p.parse_args()
    if args.cmd == "scrape":
        scrape(args.url, args.out)
    else:
        burn(args.fraction)


if __name__ == "__main__":
    main()
