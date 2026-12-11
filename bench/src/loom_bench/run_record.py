"""A run's own record of what it was and what happened (`run-record.json` in its run
directory), written at the end of every run.

Who needs it: M4's driver (`loom-m4-acceptance`, `--fp8-smoke-record`). The owner's
answer of 2026-12-11 (docs/phase1-m4-spec.md §9 answer 21) lets a second counted FP8
smoke run start after a pass only for a new 70B release, so the driver must know, for
each counted smoke run, the commit it ran on and whether it passed. Both come from this
file, which the bench writes from its own facts, never from the operator's typing:

- `git_sha` and `git_dirty`: the commit `bench run` ran on, and whether the tree had
  changes (the bench's `git_info`, the same values the run's provenance carries);
- `status` and `reason`: the run's outcome as the bench recorded it;
- `started_at` and `ended_at`: when the run began (before its first create) and ended
  (after its teardown), by the clock of the machine `bench run` ran on. The driver keeps
  its own list of smoke runs in order by them: it matches each start its check allowed to
  the run that began after it, and refuses a counted run on the commit of a pass that
  began after that pass (§9 answer 21);
- `pods_seen`: every pod or pod name the run's events name (a create answer, a host, a
  refused or misplaced pod, a create whose pod is not known). Empty, with no spend: the
  run got no pod (it only waited for stock, or the planner refused it), so it is not one
  of the smoke's two runs;
- `spent_micros`: the run's whole recorded spend (an estimate; RunPod's billing is the
  record);
- the facts the FP8 smoke's pass rule reads (docs/runbook-runpod.md, "Before the 70B FP8
  run"; M4 spec §3 step 3): which cells' engines started, which cells have a `quality`
  event, the `gate` events (with their reasons, which say whether the divergence was
  measured), and the cells with `quality_failed` or `divergence_failed`;
- `refused_pods`: each pod refused before its engine started, with its stage, reason,
  whether its terminate went through and what its money estimate leaves out (`excludes`);
- `unknown_creates`: the pod names of creates whose pod is not known
  (`pod_create_unknown`): the run's spend is then not known to be complete.

The bench judges nothing here: the driver applies the smoke's pass rule to these facts.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from loom_bench.money import MICROS_PER_USD, Micros
from loom_bench.refused_pods import REFUSED_EVENT, unknown_creates

RUN_RECORD_FILE = "run-record.json"
RUN_RECORD_KIND = "loom-bench/run-record/1"
# The events that name a pod the run made or may have made, and the field that names it.
POD_EVENTS = {
    "pod_create_answer": "pod",
    "provisioned": "host",
    "pod_refused": "pod",
    "pod_misplaced": "pod",
    "pod_create_unknown": "pod",
}


def _cells(events: Iterable[Mapping[str, Any]], kind: str) -> list[str]:
    """The `cell` of each event of `kind`, once each, in order."""
    out: list[str] = []
    for e in events:
        if e.get("kind") == kind and isinstance(e.get("cell"), str) and e["cell"] not in out:
            out.append(e["cell"])
    return out


def run_facts(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The facts of a run's own events that the record keeps."""
    events = list(events)
    return {
        "engine_started_cells": _cells(events, "engine_started"),
        "quality_cells": _cells(events, "quality"),
        "gates": [
            {
                "cell": e.get("cell"),
                "baseline": e.get("baseline"),
                "decision": e.get("decision"),
                "blocked": e.get("blocked"),
                "reasons": list(e.get("reasons") or ()),
            }
            for e in events
            if e.get("kind") == "gate"
        ],
        "quality_failed_cells": _cells(events, "quality_failed"),
        "divergence_failed_cells": _cells(events, "divergence_failed"),
        "refused_pods": [
            {k: e.get(k) for k in ("pod", "stage", "reason", "terminated", "excludes")}
            for e in events
            if e.get("kind") == REFUSED_EVENT
        ],
        "unknown_creates": unknown_creates(events),
        "pods_seen": _pods_seen(events),
    }


def _pods_seen(events: Iterable[Mapping[str, Any]]) -> list[str]:
    """Every pod or pod name a `POD_EVENTS` event names, once each, in order."""
    out: list[str] = []
    for e in events:
        field = POD_EVENTS.get(str(e.get("kind")))
        name = e.get(field) if field else None
        if name is not None and str(name) not in out:
            out.append(str(name))
    return out


def write_run_record(
    run_dir: Path,
    *,
    experiment_id: uuid.UUID,
    experiment: str,
    git_sha: str | None,
    git_dirty: bool | None,
    status: str,
    reason: str | None,
    spent_micros: Micros,
    events: Iterable[Mapping[str, Any]],
    started_at: datetime,
    ended_at: datetime,
) -> Path:
    """Write `run-record.json` (see the module's docstring)."""
    doc = {
        "kind": RUN_RECORD_KIND,
        "experiment_id": str(experiment_id),
        "experiment": experiment,
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "status": status,
        "reason": reason,
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "spent_micros": spent_micros,
        "spent_usd": str(Decimal(spent_micros) / MICROS_PER_USD),
        "spent_is_estimate": True,
        **run_facts(events),
    }
    path = run_dir / RUN_RECORD_FILE
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path
