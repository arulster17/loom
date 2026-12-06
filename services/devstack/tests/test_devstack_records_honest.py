"""The records must not claim more than was measured.

The user's rule (2026-12-05): "i am very against having explained misses if the test is
not good." A record says pass only when every check its pass rule names was made: a row
that itself says a required check was not made is "partly", never "pass", and NOT RUN,
invalid or missing data never count as a pass. These tests read the docs only (no
network, no services), so they run anywhere, CI's flake-check included.

1. No pass row in an acceptance results table declares a missing check, and the parser
   provably found the tables it checks (positive controls: per-document floors of parsed
   pass rows, the M3 Stage B table and its known rows), so a renamed column or a table
   the parser cannot read fails instead of passing on nothing.
2. The RunPod REST v2 migration is not recorded as verified: no end-to-end smoke has
   passed (`docs/runpod-v2-migration-spec.md` §9 step 7), and each status record says so.
3. M3 Stage B is not recorded as fully passed while a Stage B row is partly, and M4's
   prerequisite P1 (Stage B passed) is not marked done then.

Changing a floor or a known row below goes with the evidence that changed it, in the same
commit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
M3 = DOCS / "phase1-m3-acceptance.md"
M4_SPEC = DOCS / "phase1-m4-spec.md"

RESULT_HEADERS = ("result", "status")
PASS_CELL = re.compile(r"^(?:pass|passed|met|done|ok)\b", re.IGNORECASE)
# Words with which a row says that something its pass rule needs was not made or not seen.
GAP = re.compile(
    r"\b(?:not (?:yet )?(?:checked|measured|seen|observed|tested|verified|read|run)\b"
    r"|unmeasured|untested|unverified|still to do|not every\b|only up to\b|partly\b"
    r"|skipped\b|missing\b|unknown\b|except\b)",
    re.IGNORECASE,
)
# A first-column cell that names an acceptance item: A1, B20, B10-B19: m3-0, m3-a, 0, a.
ITEM_ID = re.compile(r"^(?:[A-Z]\d+(?:-[A-Z]\d+)?(?::.*)?|m\d-\w+|\d+|[a-z])$")
# Item tables that hold no verdict column, each with the reason; any other table of items
# without a Result or Status column fails until it is reviewed and listed here.
ITEM_TABLES_WITHOUT_VERDICT = {
    ("phase1-m1-acceptance.md", "# | Item | What the run checks"): (
        "describes what items j-m check; their verdicts are rows of the Status table"
    ),
    ("phase1-m2-acceptance.md", "Item | With the manager"): (
        "the numbers of M1's items re-run with the manager; the verdict (exit 0, every "
        "item PASS) is the bold line above the table"
    ),
}
# Floors of pass rows the parser must find per document (positive control).
PASS_ROW_FLOOR = {
    "phase0-acceptance.md": 16,
    "phase1-m1-acceptance.md": 10,
    "phase1-m2-acceptance.md": 5,
    "phase1-m3-acceptance.md": 20,
}


@dataclass(frozen=True)
class Table:
    doc: str
    line: int  # 1-based line of the header row
    header: tuple[str, ...]
    rows: tuple[tuple[int, tuple[str, ...]], ...]  # (1-based line, cells)

    @property
    def header_text(self) -> str:
        return " | ".join(self.header)

    def verdict_column(self) -> int | None:
        for k, name in enumerate(self.header):
            if name.strip().lower() in RESULT_HEADERS:
                return k
        return None


def cells(line: str) -> tuple[str, ...]:
    return tuple(c.strip() for c in line.strip().strip("|").split("|"))


def tables(path: Path) -> list[Table]:
    lines = path.read_text(encoding="utf-8").splitlines()
    found: list[Table] = []
    i = 0
    while i < len(lines):
        if (
            lines[i].startswith("|")
            and i + 1 < len(lines)
            and re.match(r"^\|\s*:?-{3,}", lines[i + 1])
        ):
            header = cells(lines[i])
            j = i + 2
            rows: list[tuple[int, tuple[str, ...]]] = []
            while j < len(lines) and lines[j].startswith("|"):
                rows.append((j + 1, cells(lines[j])))
                j += 1
            found.append(Table(path.name, i + 1, header, tuple(rows)))
            i = j
        else:
            i += 1
    return found


def verdict(row: tuple[str, ...], col: int) -> str:
    return row[col].replace("*", "").strip() if col < len(row) else ""


def acceptance_docs() -> list[Path]:
    return sorted(DOCS.glob("*acceptance*.md"))


def normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


# ----------------------------------------------------------------- 1. acceptance tables


def test_the_acceptance_docs_are_the_ones_the_floors_name() -> None:
    names = {p.name for p in acceptance_docs()}
    assert names == set(PASS_ROW_FLOOR), (
        "an acceptance doc was added, renamed or removed: give it a floor in PASS_ROW_FLOOR"
    )


@pytest.mark.parametrize("name", sorted(PASS_ROW_FLOOR))
def test_no_pass_row_declares_a_missing_check(name: str) -> None:
    path = DOCS / name
    assert path.is_file() and path.stat().st_size > 0, f"{name} is missing or empty"
    pass_rows = 0
    bad: list[str] = []
    for table in tables(path):
        col = table.verdict_column()
        if col is None:
            continue
        for line, row in table.rows:
            if not PASS_CELL.match(verdict(row, col)):
                continue
            pass_rows += 1
            text = " ".join(" ".join(row).split())
            for m in GAP.finditer(text):
                start = max(0, m.start() - 60)
                bad.append(f"{name}:{line}: {m.group(0)!r} in ...{text[start : m.end() + 40]}")
    assert not bad, (
        "a pass row says a check it needs was not made; under the user's rule (2026-12-05) "
        "such a row is 'partly' until the check is made:\n" + "\n".join(bad)
    )
    assert pass_rows >= PASS_ROW_FLOOR[name], (
        f"{name}: only {pass_rows} pass rows parsed (floor {PASS_ROW_FLOOR[name]}): a "
        "verdict column was renamed or a table no longer parses"
    )


@pytest.mark.parametrize("path", acceptance_docs(), ids=lambda p: p.name)
def test_every_item_table_has_a_verdict_column(path: Path) -> None:
    bad: list[str] = []
    for table in tables(path):
        if table.verdict_column() is not None:
            continue
        lowered = {h.strip().lower() for h in table.header}
        first = [row[0].strip("*` ") for _, row in table.rows if row]
        items = sum(1 for c in first if ITEM_ID.match(c))
        if not ({"item", "#"} & lowered or (first and items * 2 >= len(first))):
            continue
        if (path.name, table.header_text) in ITEM_TABLES_WITHOUT_VERDICT:
            continue
        bad.append(f"{path.name}:{table.line}: {table.header_text}")
    assert not bad, (
        "a table of acceptance items has no Result or Status column, so no check above "
        "can read its verdicts:\n" + "\n".join(bad)
    )


def test_the_listed_tables_without_a_verdict_still_exist() -> None:
    present = {(p.name, t.header_text) for p in acceptance_docs() for t in tables(p)}
    stale = set(ITEM_TABLES_WITHOUT_VERDICT) - present
    assert not stale, f"listed but no longer present (remove them): {sorted(stale)}"


def m3_stage_b() -> tuple[Table, int, dict[str, str]]:
    for table in tables(M3):
        if table.header[:3] == ("Item", "What (spec §13, §10)", "Result"):
            col = table.verdict_column()
            assert col == 2
            return table, col, {row[0]: verdict(row, col) for _, row in table.rows}
    raise AssertionError("the M3 Stage B table (Item | What (spec §13, §10) | Result) is gone")


def test_m3_stage_b_table_is_parsed_with_its_known_rows() -> None:
    _, _, results = m3_stage_b()
    assert len(results) >= 25, f"only {len(results)} Stage B rows parsed"
    for item in ("B1", "B2", "B3", "B5", "B6", "B26"):
        assert PASS_CELL.match(results[item]), f"{item}: {results[item]!r}"
    # Corrected 2026-12-05: each names a check its pass rule needs that was not made. One
    # of these changes only with the measurement that closes it, in the same commit.
    for item in ("B4", "B7", "B20", "m3-a"):
        assert results[item].lower().startswith("partly"), f"{item}: {results[item]!r}"


# ------------------------------------------------------ 2. the RunPod v2 migration record

V2_RECORDS = (
    "CLAUDE.md",
    "docs/PLAN.md",
    "docs/runpod-v2-migration-spec.md",
    "docs/runbook-runpod.md",
    "docs/phase1-m4-spec.md",
)
V2_SCANNED = (*V2_RECORDS, "docs/phase1-runpod-plan.md")
NO_PASS_YET = "no end-to-end smoke pass yet"
VERIFY_WORD = re.compile(r"(?<![A-Za-z])verif(?:y|ies|ied|ying|ication)\b", re.IGNORECASE)
V2_SUBJECT = re.compile(r"\bv2\b|\bmigration\b|\bsmokes?\b", re.IGNORECASE)
NEGATION = re.compile(r"\b(?:not|no|never|none|neither|nor)\b", re.IGNORECASE)


def v2_claims(text: str) -> list[str]:
    """Clauses (split at . ; : , and brackets) that say the v2 migration or a smoke
    verified something, without a negation in the same clause."""
    found = []
    for clause in re.split(r"[.;:,()\[\]]", text):
        claim = VERIFY_WORD.search(clause) and V2_SUBJECT.search(clause)
        if claim and not NEGATION.search(clause):
            found.append(clause.strip())
    return found


def test_v2_claim_detector_catches_the_old_wordings_and_spares_negations() -> None:
    for old in (
        "no clean pass, but runs 1-4 together verify v2",
        "the four paid smokes of 2026-12-04 together verified it, with no clean pass",
        "the stall guard), so the migration counts as verified (user, 2026-12-04)",
        "runs 1-4 together ran every v2 path live at least once, so v2 counts as verified.",
        "merged as PR #53, verified by the four paid smokes of 2026-12-04 together",
        "v2 is verified",
        "the migration was verified by run 4",
    ):
        assert v2_claims(old), old
    for fine in (
        "none is yet verified on v2",
        "v2 paths exercised one by one; no end-to-end smoke pass yet",
        "the stall guard is verified by neither unless a run reaches its TTL",
        "it is unverified: the paid smoke cannot tell",
    ):
        assert not v2_claims(fine), fine


@pytest.mark.parametrize("rel", V2_SCANNED)
def test_v2_migration_not_recorded_as_verified(rel: str) -> None:
    path = ROOT / rel
    assert path.is_file() and path.stat().st_size > 0, f"{rel} is missing or empty"
    text = normalized(path)
    assert re.search(r"\bv2\b", text), f"{rel} no longer mentions v2: update V2_SCANNED"
    claims = v2_claims(text)
    assert not claims, (
        "no RunPod smoke has passed end to end on v2 (runpod-v2-migration-spec.md §9 step "
        f"7); {rel} records it as verified:\n" + "\n".join(claims)
    )


@pytest.mark.parametrize("rel", V2_RECORDS)
def test_v2_records_say_no_end_to_end_pass_yet(rel: str) -> None:
    text = normalized(ROOT / rel)
    assert NO_PASS_YET in text, (
        f"{rel} records the v2 migration's status without {NO_PASS_YET!r}; change it only "
        "together with the experiment id of the run that passed every v2 check"
    )


def test_v2_closing_run_is_named_where_the_checks_live() -> None:
    for rel in ("docs/runpod-v2-migration-spec.md", "docs/runbook-runpod.md"):
        text = normalized(ROOT / rel)
        assert "runpod-smoke-fp8" in text and "no end-to-end" in text, rel


# -------------------------------------------------- 3. M3 Stage B and M4's prerequisite P1

STAGE_B_RECORDS = (
    "CLAUDE.md",
    "docs/PLAN.md",
    "docs/phase1-runpod-plan.md",
    "docs/phase1-m3-acceptance.md",
    "docs/phase1-m4-spec.md",
)
FULL_PASS_CLAIM = re.compile(
    r"every (?:B )?item passed|every B item|B4-B7 (?:and [^.;]*? )?(?:passed|done)",
    re.IGNORECASE,
)


def stage_b_open_rows() -> list[str]:
    _, _, results = m3_stage_b()
    return [
        item
        for item, result in results.items()
        if not (PASS_CELL.match(result) or result.lower().startswith("keep"))
    ]


@pytest.mark.parametrize("rel", STAGE_B_RECORDS)
def test_stage_b_not_recorded_as_fully_passed_while_a_row_is_open(rel: str) -> None:
    open_rows = stage_b_open_rows()
    if not open_rows:
        return
    text = normalized(ROOT / rel)
    claims = [m.group(0) for m in FULL_PASS_CLAIM.finditer(text)]
    assert not claims, f"M3 Stage B rows {open_rows} are not passed, yet {rel} says {claims}"


def test_m4_p1_not_done_while_a_stage_b_row_is_open() -> None:
    open_rows = stage_b_open_rows()
    rows = [row for t in tables(M4_SPEC) for _, row in t.rows if row and row[0] == "P1"]
    assert len(rows) == 1, "M4 spec's prerequisite table has no single P1 row"
    status = rows[0][2] if len(rows[0]) > 2 else ""
    if open_rows:
        assert not status.lower().startswith("done"), (
            f"M4 P1 (M3 Stage B passed) reads {status[:40]!r} while {open_rows} are not passed"
        )
