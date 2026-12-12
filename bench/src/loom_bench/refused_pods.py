"""Pods the bench created and then refused before their engine started.

The owner's decision of 2026-12-11 (docs/phase1-m4-spec.md §9, answer 20), word for
word: "A pod refused before the engine starts is not one of the two FP8 smoke runs;
record it with its cost and tell me before creating another. No automatic retry of a
misplaced pod. Yes, count refused pods' money in the bench's spend."

What this module does for it:
- `refused_before_engine`: from a run's own events, whether the run is one whose pods
  were all refused before any engine started (a `pod_refused` event, and no
  `engine_started` event). Only these recorded facts decide it, never the operator. A
  run that does not show it is an ordinary run.
- `write_record`: the run's record of that (`refused-before-engine.json` in its run
  directory), with its cost, each refused pod's id and reason. M4's driver takes it as
  `--fp8-smoke-refused <path>` (loom_devstack.m4_acceptance): such a run's cost counts in
  M4-to-date, and it is not one of the two FP8 smoke runs.
- `refused_pod_refusals`: "tell me before creating another". After a RunPod run with a
  refused pod, `bench plan` (and so `bench run` and `bench reproduce`) refuses the next
  RunPod run until the operator names each refused pod with `--after-refused-pod <pod
  id>`. Who needs this: the owner, who asked to be told before money is spent on
  another pod. The flag is the operator's statement that the owner was told; the bench
  cannot check that, so the run records it (`after_refused_pods` event).

A create whose pod is not known (`pod_create_unknown`, the runpod provider): the create
got no usable answer (no answer, a 5xx, or a 2xx the bench cannot use), and the search by
the pod's name then failed or found no pod. RunPod may have made a billed pod that the
bench cannot see. It is held like a refused pod: one spend row of $0 (the bench cannot
know whether a pod exists: "unknown pod: RunPod's billing is the record"), the next
RunPod run refused until it is named with `--after-refused-pod <pod name>` (its id is
not known), and the run's records list it (`unknown_creates`), so M4's driver refuses
the run's record. The operator checks RunPod's pod list for a pod of that name, and
RunPod's billing for its charge, before the owner is told.

The money itself: each refusal is one `bench_spend` row (`BudgetGuard.add_refused`),
whose basis holds the refusal under `refused_before_engine`; that row is what the check
above reads. The amount is an estimate (the pod's rate times its life); RunPod's billing
is the record. For a persistent volume the estimate is known to leave the volume's own
charge out (`excludes`): the plan's refusal, the run's red panel and the record say so,
and the volume must be checked as deleted, and its charge read in RunPod's billing,
before the owner is told (`excluded_note`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from loom_bench.money import MICROS_PER_USD, Micros, format_usd
from loom_bench.store.models import BenchExperiment, BenchSpend

REFUSED_EVENT = "pod_refused"
# A create that got no usable answer whose pod the search by name could not find (or the
# search failed): whether RunPod made a pod is not known. Held like a refused pod.
UNKNOWN_EVENT = "pod_create_unknown"
UNKNOWN_REASON = "create_unknown"
UNKNOWN_NOTE = "unknown pod: RunPod's billing is the record"
# The provider events the bench holds the next RunPod run for, and records as refused.
HELD_EVENTS = (REFUSED_EVENT, UNKNOWN_EVENT)
ENGINE_STARTED_EVENT = "engine_started"
ACK_EVENT = "after_refused_pods"
RECORD_FILE = "refused-before-engine.json"
RECORD_KIND = "loom-bench/refused-before-engine/1"
BASIS_KEY = "refused_before_engine"
# The reason `run_experiment` gives an experiment the planner refused: it created no pod.
PLANNER_REFUSED = "refused by planner"


def refused_before_engine(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
    """The run's `pod_refused` and `pod_create_unknown` events when it has at least one
    and no engine started on any pod; else None. Read from the run's own events only."""
    refused: list[dict[str, Any]] = []
    for e in events:
        kind = e.get("kind")
        if kind == ENGINE_STARTED_EVENT:
            return None
        if kind in HELD_EVENTS:
            refused.append(dict(e))
    return refused or None


def unknown_creates(events: Iterable[Mapping[str, Any]]) -> list[str]:
    """The pod names of the run's creates whose pod is not known (`pod_create_unknown`)."""
    return [str(e.get("pod")) for e in events if e.get("kind") == UNKNOWN_EVENT]


def _usd(micros: Micros) -> str:
    return str(Decimal(micros) / MICROS_PER_USD)


def excluded_note(refusal: Mapping[str, Any]) -> str:
    """What a refusal's money estimate leaves out, as a clause to add after it, or "".
    For a persistent volume (`excludes`): its own charge is not in the estimate; before
    the owner is told, check in RunPod that the volume is deleted and read its charge in
    RunPod's billing (a network volume can bill after its pod is gone)."""
    excluded = refusal.get("excludes")
    if not excluded:
        return ""
    return (
        f"; the estimate leaves out the {excluded}: before the owner is told, check in "
        "RunPod that the volume is deleted and read its charge in RunPod's billing"
    )


def write_record(
    run_dir: Path,
    *,
    experiment_id: uuid.UUID,
    experiment: str,
    git_sha: str | None,
    status: str,
    reason: str | None,
    spent_micros: Micros,
    refused: Sequence[Mapping[str, Any]],
    started_at: datetime,
    ended_at: datetime,
) -> Path:
    """Write `refused-before-engine.json`: the run, its whole recorded spend (the refused
    pods' estimates included), and each refused pod as its `pod_refused` event has it.
    `spent_excludes` lists what that spend is known to leave out (a persistent volume's
    charge); M4's driver refuses a record that names anything there. `unknown_creates`
    lists the pod names of creates whose pod is not known (`pod_create_unknown`): the
    run's spend is then not known to be complete, and M4's driver refuses the record.
    `started_at` and `ended_at` are the run's, as in `run-record.json`: M4's driver
    matches the start its check allowed to the run that began after it."""
    excludes = sorted({str(r["excludes"]) for r in refused if r.get("excludes")})
    doc = {
        "kind": RECORD_KIND,
        "experiment_id": str(experiment_id),
        "experiment": experiment,
        "git_sha": git_sha,
        "status": status,
        "reason": reason,
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "engine_started": False,
        "spent_micros": spent_micros,
        "spent_usd": _usd(spent_micros),
        "spent_is_estimate": True,
        "spent_excludes": excludes,
        "unknown_creates": [
            str(r.get("pod")) for r in refused if r.get("reason") == UNKNOWN_REASON
        ],
        "pods": [
            {k: v for k, v in r.items() if k not in ("kind", "at", "observed_at")} for r in refused
        ],
    }
    path = run_dir / RECORD_FILE
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _is_runpod(spec: Mapping[str, Any] | None) -> bool:
    provider = (spec or {}).get("provider")
    return isinstance(provider, Mapping) and provider.get("kind") == "runpod"


def last_runpod_refusals(
    session: Session, *, exclude: uuid.UUID | None = None
) -> tuple[BenchExperiment, list[dict[str, Any]]] | None:
    """The last RunPod experiment that got past its plan (newest first; an experiment
    the planner refused created no pod), and the refusals its spend rows record. None
    when there is no such experiment."""
    query = select(BenchExperiment).order_by(BenchExperiment.created_at.desc())
    for row in session.scalars(query):
        if row.id == exclude or not _is_runpod(row.spec):
            continue
        if (row.abort_reason or "").startswith(PLANNER_REFUSED):
            continue
        spends = session.scalars(
            select(BenchSpend)
            .where(BenchSpend.experiment_id == row.id)
            .order_by(BenchSpend.recorded_at)
        )
        refusals = [
            dict(s.basis[BASIS_KEY])
            for s in spends
            if isinstance(s.basis, Mapping) and isinstance(s.basis.get(BASIS_KEY), Mapping)
        ]
        return row, refusals
    return None


def refused_pod_refusals(
    session: Session,
    exp: Any,
    acknowledged: Iterable[str],
    *,
    exclude: uuid.UUID | None = None,
) -> list[str]:
    """Plan refusals for a RunPod experiment while the last RunPod run has a pod refused
    before its engine started that `acknowledged` (`--after-refused-pod`) does not name,
    or when `acknowledged` names a pod that run did not refuse (an old or mistyped id
    never opens the way). Other providers: none."""
    acked = set(acknowledged)
    if getattr(exp.provider, "kind", None) != "runpod":
        return (
            [f"--after-refused-pod {', '.join(sorted(acked))}: only for a RunPod experiment"]
            if acked
            else []
        )
    last = last_runpod_refusals(session, exclude=exclude)
    row, refusals = last if last is not None else (None, [])
    pods = [str(r.get("pod")) for r in refusals]
    out: list[str] = []
    for r in refusals:
        pod = str(r.get("pod"))
        if pod in acked:
            continue
        assert row is not None
        if r.get("reason") == UNKNOWN_REASON:
            out.append(
                f"the last RunPod run, experiment {row.id} ({row.name}), had a create whose pod"
                f" is not known (pod name {pod}: {str(r.get('error'))[:300]}). Whether RunPod"
                f" made a pod is not known, so the bench recorded $0 for it ({UNKNOWN_NOTE})."
                " Check RunPod's pod list for a pod of that name and RunPod's billing for its"
                " charge, then tell the owner (the owner's rule of 2026-12-11: record it with"
                " its cost and tell the owner before creating another pod). After the owner"
                f" was told, give --after-refused-pod {pod}"
            )
            continue
        accrued = r.get("accrued_micros")
        spent = format_usd(row.spent_micros)
        money = (
            f"about {format_usd(int(accrued))} accrued for it"
            if isinstance(accrued, int)
            else f"accrued with the run's own pod spend; the run spent {spent}"
        )
        terminated = "" if r.get("terminated", True) else "; its terminate FAILED: check RunPod"
        out.append(
            f"the last RunPod run, experiment {row.id} ({row.name}), had pod {pod} refused "
            f"before its engine started ({r.get('reason')} at {r.get('stage')}: "
            f"{str(r.get('error'))[:300]}; {money}, an estimate{excluded_note(r)}"
            f"{terminated}). The owner's rule of 2026-12-11: record it with its cost and "
            "tell the owner before creating another pod. After the owner was told, give "
            f"--after-refused-pod {pod}"
        )
    stale = sorted(acked - set(pods))
    if stale:
        out.append(
            f"--after-refused-pod {', '.join(stale)}: not a pod refused before its engine "
            "started in the last RunPod run"
            + (f" (experiment {row.id})" if row is not None else " (there is none)")
        )
    return out
