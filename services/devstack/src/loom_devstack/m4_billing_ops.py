"""Piped into the poolmgr container by `loom-m4-acceptance` (`PoolmgrExec.module`), never
run on the driver's side (docs/phase1-m4-spec.md §4 C0 and C18, §7 "Secrets"). The
container holds the manager's RunPod key (`RUNPOD_API_KEY`, modes m4-8b and m4-70b only);
this script uses it there and prints only what is not secret: the serving account's
balance and RunPod's own per-pod bill. Never the key, never the account's e-mail.

    python - billing-read    # one JSON line, below

Two separate RunPod answers, read one after the other:

- GraphQL `myself { clientBalance currentSpendPerHr }`: the balance, as the console shows
  it (read on the box on 2026-12-08 and 2026-12-09 with the same key: it matched the
  console's balance to the cent);
- REST v2 `GET /billing/pods?bucketSize=hour`: RunPod's per-pod bill, one record per pod
  and UTC hour (`podId`, `startTime`, `endTime`, `gpuAmount`, `diskAmount`, `cpuAmount`,
  `totalAmount`, `timeBilledMs`, `diskSpaceBilledGb`), with `metadata` (`query.startTime`
  and `endTime`: one month back from the next hour, `recordCount`, `totals`).

Numbers keep the exact text RunPod sent (`json.loads(..., parse_float=str)`): the driver
compares them in `Decimal` to $0.0001 (§4 C18), and a float would round them. Output:

    {"balance": "<clientBalance text>", "current_spend_per_hr": "<text>",
     "billing_pods": <the /billing/pods body, floats as their text>}

A failed call fails the command (exit != 0, `RunpodApi`'s error with the key redacted);
the driver records it as a failed read, never as a balance. Standard library only, except
`loom_bench`'s `RunpodApi` and `pydantic`, which the poolmgr image has.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

M4_DATA: Any  # defined by the driver above this text (m4_session.with_data)

BALANCE_QUERY = "query { myself { clientBalance currentSpendPerHr } }"
BILLING_PODS = "/billing/pods"


def _api() -> Any:
    from pydantic import SecretStr

    from loom_bench.providers.runpod_api import RunpodApi

    key = os.environ.get("RUNPOD_API_KEY") or ""
    if not key:
        raise SystemExit("RUNPOD_API_KEY is not set in the poolmgr container")
    return RunpodApi(SecretStr(key), user_agent="loom-m4-acceptance")


def exact(text: str) -> Any:
    """JSON with every float kept as its text (ints stay ints)."""
    return json.loads(text, parse_float=str)


def billing_read() -> dict[str, Any]:
    with _api() as api:
        # RunpodApi.graphql parses floats; the raw answer keeps clientBalance's digits.
        resp = api._send(
            "POST",
            api.graphql_url,
            "graphql",
            content=json.dumps({"query": BALANCE_QUERY}).encode(),
        )
        doc = exact(resp.text)
        if not isinstance(doc, dict) or doc.get("errors"):
            raise SystemExit(f"graphql: {api._redact(str((doc or {}).get('errors')))[:300]}")
        me = (doc.get("data") or {}).get("myself") or {}
        pods = api._rest("GET", BILLING_PODS, params={"bucketSize": "hour"}, retry=True)
        body = exact(pods.text)
    return {
        "balance": me.get("clientBalance"),
        "current_spend_per_hr": me.get("currentSpendPerHr"),
        "billing_pods": body,
    }


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    if cmd == "billing-read":
        print(json.dumps(billing_read()))
    else:
        raise SystemExit(f"m4_billing_ops: unknown command {cmd!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
