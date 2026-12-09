"""A fake of `m4_billing_ops billing-read` for `loom-m4-acceptance`'s tests (C0's and
C18's settled balance, docs/phase1-m4-spec.md §4, §9 Q14): the serving balance and
RunPod's per-pod bill as the piped script prints them (floats as their exact text).

Not a test module (no `test_` prefix).

    bill = FakeBilling(k, balance="23.5")          # answers every read the same
    bill.records.append(record("pod1", T0, gpu="1.09"))
    bill.at = lambda t: ("18.0", [...])             # or: a function of the fake clock's time
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from typing import Any

from devstack_m4_driver_kit import T0, Kit


def record(
    pod: str,
    hour: dt.datetime,
    *,
    gpu: str,
    disk: str = "0",
    cpu: str | int = 0,
) -> dict[str, Any]:
    """One `/billing/pods` record (its hour bucket starts at `hour`'s hour)."""
    start = hour.replace(minute=0, second=0, microsecond=0)
    total = str(sum(float(x) for x in (gpu, disk, cpu)))
    return {
        "podId": pod,
        "startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endTime": (start + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gpuAmount": gpu,
        "diskAmount": disk,
        "cpuAmount": cpu,
        "totalAmount": total,
        "timeBilledMs": 0,
        "diskSpaceBilledGb": 80,
    }


def answer(
    balance: str | None,
    records: list[dict[str, Any]],
    *,
    starts: dt.datetime = T0 - dt.timedelta(days=30),
    count: int | None = None,
) -> dict[str, Any]:
    """The script's JSON object: the balance and the `/billing/pods` body."""
    return {
        "balance": balance,
        "current_spend_per_hr": "0",
        "billing_pods": {
            "metadata": {
                "query": {
                    "bucketSize": "hour",
                    "startTime": starts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endTime": (T0 + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                "recordCount": len(records) if count is None else count,
                "totals": {},
            },
            "records": records,
        },
    }


class FakeBilling:
    """Answers `billing-read` in the poolmgr container. By default every read gives
    `balance` and `records`; `at` (a function of the fake clock's monotonic time, giving
    (balance, records)) replaces both; `raw` replaces the whole answer; `fail` makes the
    read print nothing (a failed read)."""

    def __init__(self, k: Kit, balance: str = "23.5") -> None:
        self.k = k
        self.balance: str | None = balance
        self.records: list[dict[str, Any]] = []
        self.at: Callable[[float], tuple[str | None, list[dict[str, Any]]]] | None = None
        self.raw: Callable[[float], dict[str, Any]] | None = None
        self.fail = False  # the read prints nothing: the driver records a failed read
        self.reads = 0
        k.runner.scripts["billing-read"] = self._run

    def _run(self, args: list[str], stdin: str) -> str:
        self.reads += 1
        if self.fail:
            return ""
        t = self.k.clock.t
        if self.raw is not None:
            return json.dumps(self.raw(t))
        balance, records = (self.balance, self.records) if self.at is None else self.at(t)
        return json.dumps(answer(balance, records))
