"""Compare `trivy config` findings, per resource, with the pin (gate audit 2.18).

`.github/terraform/trivyignore.yaml` matches a check ID and a file, so a new resource in
an accepted file is muted with no review (the M4 secrets and the lease-writer user were).
CI job `terraform` therefore also runs trivy WITHOUT the ignore file, with
`--include-non-failures`, on the stack (`head`) and on the tree the user accepted the
findings on (`accepted`, commit 2a52a13, 2026-11-19), and this script checks, for the
stack:

- the FAIL findings, as a multiset of (check ID, file, resource), equal the pin's:
  a new one fails ("needs the user's review"), and so does a pinned one trivy no longer
  reports (a fixed finding leaves the pin and the ignore file);
- the files trivy scanned (its result targets) equal the pin's `targets`: a file trivy
  could not parse, or a new file, changes them;
- each pinned finding's `review` label is mechanical: `user-2026-11-19` exactly when
  trivy reports the same finding on the accepted tree, `pending-LM11` otherwise.

On a mismatch it prints the stack's pin as trivy's output makes it, ready to paste after
review (a new finding is `pending-LM11` until the user accepts it by name). Exit 1 on a
mismatch or unusable input, 0 when everything matches. Stdlib only: it runs on the
runner's python3.

    python3 scripts/trivy_pin.py --stack infra/aws/platform \\
        --pins .github/terraform/trivy-findings.json --accepted accepted.json head.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

USER = "user-2026-11-19"
PENDING = "pending-LM11"
LABELS = (USER, PENDING)

Finding = tuple[str, str, str]  # (check ID, target file, resource)


class Unusable(Exception):
    """The trivy output cannot show the findings (missing, empty or malformed)."""


def check_id(raw: str) -> str:
    """`AVD-AWS-0098` (older trivy JSON) and `AWS-0098` are the same check."""
    return raw.removeprefix("AVD-")


def read_scan(path: Path) -> tuple[Counter[Finding], set[str]]:
    """The FAIL findings (a multiset) and the scanned targets of one trivy JSON report."""
    try:
        doc: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Unusable(f"{path}: unreadable ({e})") from None
    results = doc.get("Results") if isinstance(doc, dict) else None
    if not results:
        raise Unusable(f"{path}: no Results: trivy scanned nothing, so it shows nothing")
    findings: Counter[Finding] = Counter()
    targets: set[str] = set()
    for result in results:
        target = result.get("Target")
        if not target:
            raise Unusable(f"{path}: a result without a Target")
        targets.add(target)
        for m in result.get("Misconfigurations") or []:
            if m.get("Status") != "FAIL":
                continue
            resource = (m.get("CauseMetadata") or {}).get("Resource")
            if not m.get("ID") or not resource:
                raise Unusable(f"{path}: a FAIL finding without an ID or a resource: {m}")
            findings[(check_id(m["ID"]), target, resource)] += 1
    return findings, targets


def pinned(stack: dict[str, Any]) -> tuple[Counter[Finding], dict[Finding, set[str]]]:
    counts: Counter[Finding] = Counter()
    labels: dict[Finding, set[str]] = {}
    for f in stack.get("findings") or []:
        key = (f["id"], f["target"], f["resource"])
        counts[key] += 1
        labels.setdefault(key, set()).add(f["review"])
    return counts, labels


def as_pin(findings: Counter[Finding], targets: set[str], accepted: Counter[Finding]) -> str:
    """The stack's pin as trivy's output makes it (labels from the accepted tree)."""
    rows = [
        {"id": i, "target": t, "resource": r, "review": USER if (i, t, r) in accepted else PENDING}
        for (i, t, r), n in sorted(findings.items())
        for _ in range(n)
    ]
    return json.dumps({"targets": sorted(targets), "findings": rows}, indent=2)


def check(
    stack_name: str, pins: dict[str, Any], head: Path, accepted_scan: Path
) -> tuple[list[str], str]:
    """Problems (empty when the pin holds) and the pin as trivy's output makes it."""
    stacks = pins.get("stacks") or {}
    if stack_name not in stacks:
        return [f"no pin for stack {stack_name}"], ""
    stack = stacks[stack_name]
    try:
        findings, targets = read_scan(head)
        accepted, _ = read_scan(accepted_scan)
    except Unusable as e:
        return [str(e)], ""
    want, labels = pinned(stack)
    problems: list[str] = []
    for key in sorted(set(findings) | set(want)):
        have, pin = findings[key], want[key]
        if have > pin:
            problems.append(
                f"new finding (x{have - pin}): {key}: needs the user's review before it is"
                " pinned (and its check ID and file in the ignore file)"
            )
        elif have < pin:
            problems.append(
                f"pinned but not reported (x{pin - have}): {key}: remove it from the pin, and"
                " from the ignore file if nothing else needs that entry"
            )
    pinned_targets = set(stack.get("targets") or [])
    for t in sorted(targets - pinned_targets):
        problems.append(f"scanned but not pinned: {t} (a new file)")
    for t in sorted(pinned_targets - targets):
        problems.append(f"pinned but not scanned: {t} (gone, or trivy could not read it)")
    for key, got in sorted(labels.items()):
        bad = got - set(LABELS)
        if bad or len(got) != 1:
            problems.append(f"{key}: review label {sorted(got)}, not exactly one of {LABELS}")
            continue
        (label,) = got
        if label == USER and key not in accepted:
            problems.append(
                f"{key}: labelled {USER}, but trivy does not report it on the tree the user"
                " accepted (2a52a13): no recorded review covers it"
            )
        if label == PENDING and key in accepted:
            problems.append(f"{key}: labelled {PENDING}, but the user accepted it on 2026-11-19")
    return problems, as_pin(findings, targets, accepted)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("head", type=Path, help="trivy JSON on the stack")
    p.add_argument("--stack", required=True, help="e.g. infra/aws/platform")
    p.add_argument("--pins", required=True, type=Path, help="trivy-findings.json")
    p.add_argument("--accepted", required=True, type=Path, help="trivy JSON on 2a52a13's tree")
    args = p.parse_args(argv)
    try:
        pins = json.loads(args.pins.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"::error::{args.pins}: unreadable ({e})")
        return 1
    problems, actual = check(args.stack, pins, args.head, args.accepted)
    if not problems:
        print(f"{args.stack}: trivy's findings, per resource, match the pin")
        return 0
    for problem in problems:
        print(f"::error::{args.stack}: {problem}")
    if actual:
        print(f"\nThe pin for {args.stack} as trivy reports it (review new findings first):")
        print(actual)
    return 1


if __name__ == "__main__":
    sys.exit(main())
