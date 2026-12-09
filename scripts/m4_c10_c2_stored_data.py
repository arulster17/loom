"""Apply C10's rule c2 (docs/phase1-m4-spec.md §9 Q13, the user's decision D3 of 2026-12-09) to
what a stored session report can give: free, read-only, on the operator's copy of a report.

    python scripts/m4_c10_c2_stored_data.py <m4-8b.json>

c2 is per request: client TTFT minus the pod round trip's first byte, its exact p95 per
repetition, gateway <= direct + 10 ms. A report from before rule c2 (release 24324b4 and
earlier) holds no per-request client records, so the p95 form cannot be computed from it.
What it holds per repetition is each path's mean client TTFT (`ttft_mean_ms`) and mean
pod first byte (the gateway log's `upstream_first_byte_ms` mean; the direct client's
`first_byte_ms` mean), so this prints the mean form only, per pair: gateway mean minus
direct mean, against the same 10 ms. The mean form is not c2: it is printed as what the
stored data shows, never as a c2 verdict. A missing field prints "not available".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

BUDGET_MS = 10.0


def _mean(value: Any) -> float | None:
    if isinstance(value, dict) and isinstance(value.get("mean"), int | float):
        return float(value["mean"])
    return None


def outside_pod_means(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Per C10 attempt and repetition: each path's mean client TTFT minus its mean pod
    first byte (ms), and the gateway's minus the direct path's."""
    out: list[dict[str, Any]] = []
    for item in report.get("items") or []:
        if item.get("item") != "c10":
            continue
        for n, attempt in enumerate((item.get("numbers") or {}).get("attempts") or []):
            by: dict[tuple[str, int], dict[str, Any]] = {
                (r.get("path"), r.get("rep")): r for r in attempt.get("reps") or []
            }
            for rep in sorted({k[1] for k in by}):
                row: dict[str, Any] = {"attempt": n, "rep": rep}
                for path in ("gateway", "direct"):
                    r = by.get((path, rep)) or {}
                    ttft = r.get("ttft_mean_ms")
                    if path == "gateway":
                        log = (r.get("upstream_timing") or {}).get("log")
                        fb = (
                            _mean(log.get("upstream_first_byte_ms"))
                            if isinstance(log, dict)
                            else None
                        )
                    else:
                        fb = _mean(r.get("first_byte_ms"))
                    row[path] = (
                        round(float(ttft) - fb, 3)
                        if isinstance(ttft, int | float) and fb is not None
                        else None
                    )
                g, d = row["gateway"], row["direct"]
                row["difference"] = None if g is None or d is None else round(g - d, 3)
                out.append(row)
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: python scripts/m4_c10_c2_stored_data.py <report.json>\n")
        return 2
    report = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    print("c2's p95 form: not computable (the report holds no per-request client records)")
    print("mean form (not c2): client TTFT mean - pod first-byte mean, ms")
    for row in outside_pod_means(report):
        diff = row["difference"]
        verdict = "not available" if diff is None else ("over" if diff > BUDGET_MS else "within")
        print(
            f"attempt {row['attempt']} rep {row['rep']}: gateway {row['gateway']},"
            f" direct {row['direct']}, difference {diff} ({verdict} {BUDGET_MS:g} ms)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
