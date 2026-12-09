"""The records must not claim more than was measured.

The user's rule (2026-12-05): "i am very against having explained misses if the test is
not good." A record says pass only when every check its pass rule names was made: a row
that itself says a required check was not made is "partly", never "pass", and NOT RUN,
invalid or missing data never count as a pass. These tests read the docs only (no
network, no services), so they run anywhere, CI's flake-check included.

1. No pass row in an acceptance results table names a missing check in the words of
   `GAP` (a fixed word list: it cannot read a row's pass rule, so a gap written in other
   words gets through; extend the list, never shorten it), every verdict in a verdict
   table is a known word, and the parser provably found the tables it checks (positive
   controls: per-document floors of parsed pass rows, the M3 Stage B table and its known
   rows), so a renamed column or a table the parser cannot read fails instead of passing
   on nothing.
2. The RunPod REST v2 migration is not recorded as verified: no end-to-end smoke has
   passed (`docs/runpod-v2-migration-spec.md` §9 step 7), and each status record says so.
3. M3 Stage B is not recorded as fully passed while a Stage B row is open, and M4's
   prerequisite P1 as the user amended it on 2026-12-07 ("P1 as amended ... is met" or
   "... is done") is claimed only while B7 is the only open Stage B row. The M4 spec is
   scanned for both; its prerequisite table's Prerequisite column (the requirement text,
   "M3 Stage B done: ..., B1-B26 passed") is left out of the full-pass scan, because it
   states the rule and no result, while the prose and the "Where it is tracked" cell
   (where P1's verdict is) are scanned.

`docs/phase1-m4-spec.md` is not scanned for the v2 status (2. above): another change owns
that, and adds it to these checks in the change that corrects it.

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

RESULT_HEADERS = ("result", "status")
PASS_CELL = re.compile(r"^(?:pass|passed|met|done|ok)\b", re.IGNORECASE)
# Every other verdict a verdict table may hold. A table is a verdict table when at least
# half its verdict cells start with a known word; then every cell must (an unknown word,
# "verified" or "complete" say, could be a pass the gap scan never reads). "recorded" is
# for an item with no pass rule ("recorded, not gated"): never a pass.
NON_PASS_CELL = re.compile(
    r"^(?:partly|fail|failed|not met|not run|keep|changed|deferred|recorded)\b",
    re.IGNORECASE,
)
# Words with which a row says that something its pass rule needs was not made or not seen.
# A bare "never" is not one ("never reached billing" is a result), so "never" counts only
# with a word of checking. Not in the list yet: "never run", "never triggered", "N of M
# have run" and "only the ... has run", which phase0-acceptance.md's A4, D2, D3 and D4 use
# for scope notes beside "met"; whether those criteria needed a GPU or paid run is the
# user's question (flagged 2026-12-05), and the words join the list with that answer.
_CHECK = (
    r"(?:checked|measured|seen|observed|tested|verified|read|shown|showed|found"
    r"|received|made|done|confirmed|proven|captured)"
)
GAP = re.compile(
    rf"\b(?:not (?:yet )?(?:{_CHECK}|run)\b|never (?:been )?{_CHECK}\b|never (?:saw|see)\b"
    r"|no one\b|nobody\b|unmeasured|untested|unverified|unchecked|still to do"
    r"|not every\b|only up to\b|partly\b|skipped\b|missing\b|unknown\b|except\b)",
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
    # Added 2026-12-09 with the record of the failed M4 run on 24324b4: 28 pass rows (the
    # stages table 1, the rehearsal 9, the 8B session 18; the teardown's C18 is partly, and
    # C8, which has no pass rule, is "recorded, not gated").
    "phase1-m4-acceptance.md": 28,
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


def known_verdict(v: str) -> bool:
    return bool(PASS_CELL.match(v) or NON_PASS_CELL.match(v))


def acceptance_docs() -> list[Path]:
    return sorted(DOCS.glob("*acceptance*.md"))


def normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


# ----------------------------------------------------------------- 1. acceptance tables


def test_gap_words_catch_the_ways_a_row_names_a_missing_check() -> None:
    for gap in (
        "the resend limit was never measured",
        "never checked on the box",
        "Not shown: the mail of P1a",
        "no one checked it",
        "nobody verified it",
        "not every pod's log was read",
        "the proxy half is not measured for those spans",
        "H2's mail is not yet received",
        "the drill was not made",
    ):
        assert GAP.search(gap), gap
    for fine in (
        "the wake never reached billing",
        "0 trust-reason lines; 2 pod directories",
        "every pod's log read over the whole window",
    ):
        assert not GAP.search(fine), fine


def test_verdict_words() -> None:
    for v in (
        "pass (2026-12-02)",
        "met",
        "PASS: cold 503",
        "partly (2026-12-02)",
        "keep",
        "recorded, not gated (no pass rule)",
    ):
        assert known_verdict(v), v
    assert not PASS_CELL.match("recorded, not gated (no pass rule)")
    for v in ("verified", "complete", "yes", "✓", "1891 pass, 2 known skips"):
        assert not known_verdict(v), v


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
        verdicts = [(line, verdict(row, col)) for line, row in table.rows]
        unknown = [(n, v) for n, v in verdicts if not known_verdict(v)]
        if verdicts and len(unknown) * 2 <= len(verdicts):
            bad += [f"{name}:{n}: unknown verdict {v[:40]!r}" for n, v in unknown]
        for line, row in table.rows:
            if not PASS_CELL.match(verdict(row, col)):
                continue
            pass_rows += 1
            text = " ".join(" ".join(row).split())
            for m in GAP.finditer(text):
                start = max(0, m.start() - 60)
                bad.append(f"{name}:{line}: {m.group(0)!r} in ...{text[start : m.end() + 40]}")
    assert not bad, (
        "a pass row says a check it needs was not made (under the user's rule of 2026-12-05 "
        "such a row is 'partly' until the check is made), or a verdict is not a known "
        "word:\n" + "\n".join(bad)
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
            results = {row[0]: verdict(row, col) for _, row in table.rows}
            # A second row with the same id would hide the first one's verdict.
            assert len(results) == len(table.rows), "the Stage B table repeats an item id"
            return table, col, results
    raise AssertionError("the M3 Stage B table (Item | What (spec §13, §10) | Result) is gone")


def test_m3_stage_b_table_is_parsed_with_its_known_rows() -> None:
    _, _, results = m3_stage_b()
    assert len(results) >= 25, f"only {len(results)} Stage B rows parsed"
    for item in ("B1", "B2", "B3", "B5", "B6", "B26"):
        assert PASS_CELL.match(results[item]), f"{item}: {results[item]!r}"
    # Corrected 2026-12-05: it names a check its pass rule needs that was not made. It
    # changes only with the measurement that closes it, in the same commit.
    assert results["B7"].lower().startswith("partly"), f"B7: {results['B7']!r}"
    # B20, partly from 2026-12-05, passed on 2026-12-08 (release 24324b4, mode m3): the
    # rollover under load with both halves read over the whole window, both positive
    # controls found, every pod's log complete, the delivery control at each step, and each
    # recreate window's failures recorded with step and cause. Its row is scanned for gap
    # words like every pass row.
    assert PASS_CELL.match(results["B20"]), f"B20: {results['B20']!r}"
    # m3-a, partly from 2026-12-05, passed on 2026-12-06: P1a's, P1b's and H2's ALARM mails
    # arrived after the operator set each alarm to ALARM. Its row is scanned for gap words
    # like every pass row.
    assert PASS_CELL.match(results["m3-a"]), f"m3-a: {results['m3-a']!r}"
    # B4, partly from 2026-12-05, failed on 2026-12-06 at 19:42Z (the RDS-managed master
    # user secret was readable by the user's admin principal) and passed the same day at
    # 21:29:52Z: after PR #81's resource policy was applied, all 15 secrets had a current
    # version and refused both of the user's profiles (30 of 30). Its row keeps the FAIL
    # and is scanned for gap words like every pass row.
    assert PASS_CELL.match(results["B4"]), f"B4: {results['B4']!r}"
    assert "fail" in results["B4"].lower(), f"B4 must keep its FAIL: {results['B4']!r}"


# ------------------------------------------------------ 2. the RunPod v2 migration record

V2_RECORDS = (
    "CLAUDE.md",
    "docs/PLAN.md",
    "docs/runpod-v2-migration-spec.md",
    "docs/runbook-runpod.md",
)
V2_SCANNED = (*V2_RECORDS, "docs/phase1-runpod-plan.md")
NO_PASS_YET = "no end-to-end smoke pass yet"
VERIFY_WORD = re.compile(
    r"(?<![A-Za-z])(?:verif(?:y|ies|ied|ying|ication)|confirm(?:s|ed|ing)?"
    r"|validated|prove[ns]?|proved|counts? as (?:done|passed|a pass))\b",
    re.IGNORECASE,
)
V2_SUBJECT = re.compile(r"\bv2\b|\bmigration\b|\bsmokes?\b", re.IGNORECASE)
# A negation counts only when it governs the verify word: within the three words before
# it ("not verified", "none is yet verified") or as its agent ("verified by neither").
NEGATED_BEFORE = re.compile(
    r"\b(?:not|no|never|none|neither|nor|nothing|cannot)\b(?:\W+\w+){0,2}\W*$",
    re.IGNORECASE,
)
NEGATED_AFTER = re.compile(r"^\W*by (?:neither|none|nothing|no one|nobody)\b", re.IGNORECASE)
# Clause breaks: punctuation, brackets, and the joins after which a clause may say the
# opposite ("no clean pass but runs 1-4 verify v2", "verified with no clean pass").
CLAUSE_BREAK = re.compile(
    r"[.;:,()\[\]]|\b(?:but|although|though|while|whereas|with)\b", re.IGNORECASE
)


def v2_claims(text: str) -> list[str]:
    """Clauses that say the v2 migration or a smoke verified something, where no negation
    governs the verify word."""
    found = []
    for clause in CLAUSE_BREAK.split(text):
        if not V2_SUBJECT.search(clause):
            continue
        for m in VERIFY_WORD.finditer(clause):
            before, after = clause[: m.start()], clause[m.end() :]
            if not (NEGATED_BEFORE.search(before) or NEGATED_AFTER.search(after)):
                found.append(clause.strip())
                break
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
        "no clean pass but runs 1-4 together verify v2",
        "v2 is verified although no run passed",
        "v2 verified with no clean pass",
        "the migration was verified by run 4 with no SGLang",
        "the migration is confirmed",
        "the migration is validated",
        "v2 counts as proven",
        "the smokes count as a pass",
    ):
        assert v2_claims(old), old
    for fine in (
        "none is yet verified on v2",
        "v2 paths exercised one by one; no end-to-end smoke pass yet",
        "the stall guard is verified by neither unless a run reaches its TTL",
        "it is unverified: the paid smoke cannot tell",
        "the migration is not verified",
        "v2 is never confirmed by a smoke that fails",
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
# Table columns that state a requirement, not a result, left out of the full-pass scan:
# doc -> (the table's header, the column). The M4 spec's P1 row requires "M3 Stage B done:
# ..., B1-B26 passed"; its verdict is in the "Where it is tracked" cell, which is scanned.
REQUIREMENT_COLUMNS = {
    "docs/phase1-m4-spec.md": ("# | Prerequisite | Where it is tracked", 1),
}
# Claims that M3 Stage B passed in full, each tied to Stage B: "every item passed" alone is
# not one (the M4 rehearsal and sessions use it for their own items).
_STAGE_B = r"(?:\bStage B\b|\bB1-B26\b|\bP1\b)"
FULL_PASS_CLAIM = re.compile(
    r"\bStage B (?:has |is |was )?(?:fully |now )?(?:passed|done|complete(?:d)?)\b"
    r"|\bB1-B26 (?:all |have |each )?(?:passed|done)\b"
    r"|\bevery B item\b|\ball (?:the )?B items (?:passed|pass|done)\b"
    rf"|{_STAGE_B}[^.]{{0,60}}?\bevery (?:B )?item passed\b"
    r"|\bB4-B7\b[^.;]*?\b(?:passed|done)\b"
    # A bare "P1 ... is met"; "P1 as amended ... is met" is checked by AMENDED_P1_MET.
    r"|\bP1\b(?! as amended\b)[^.;]{0,60}?\b(?:is|was) (?:now )?(?:met|done)\b",
    re.IGNORECASE,
)
# P1 as the user amended it on 2026-12-07 (docs/PLAN.md, Decisions, "P1 and B7"): every
# B1-B26 item passed except B7, which may stay partly.
# Its verbs are FULL_PASS_CLAIM's own ("met" or "done"), so the carve-out above lets no
# claim through that the full-pass rule would have caught.
AMENDED_P1_MET = re.compile(
    r"\bP1 as amended\b[^.;]{0,80}?\b(?:is|was) (?:now )?(?:met|done)\b", re.IGNORECASE
)
AMENDED_P1_MAY_STAY_OPEN = {"B7"}
# Quoted text (a rule's wording, the user's words) states no result.
QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')


def full_pass_claims(text: str) -> list[str]:
    return [m.group(0) for m in FULL_PASS_CLAIM.finditer(QUOTED.sub(" ", text))]


def stage_b_text(rel: str) -> str:
    """The record's text, normalized, with its requirement columns (REQUIREMENT_COLUMNS)
    blanked; a listed table that is gone fails instead of scanning less."""
    path = ROOT / rel
    assert path.is_file() and path.stat().st_size > 0, f"{rel} is missing or empty"
    if rel not in REQUIREMENT_COLUMNS:
        return normalized(path)
    header_text, col = REQUIREMENT_COLUMNS[rel]
    lines = path.read_text(encoding="utf-8").splitlines()
    found = [t for t in tables(path) if t.header_text == header_text]
    assert found, f"{rel}: the table {header_text!r} is gone: update REQUIREMENT_COLUMNS"
    for table in found:
        for n, row in table.rows:
            if col < len(row):
                lines[n - 1] = "| " + " | ".join((*row[:col], "", *row[col + 1 :])) + " |"
    return " ".join("\n".join(lines).split())


def test_full_pass_detector_is_tied_to_stage_b() -> None:
    for claim in (
        "Stage B passed",
        "Stage B has passed on 2026-12-03",
        "B1-B26 passed",
        "P1 (M3 Stage B; every item passed by 2026-12-03, B22 keep",
        "every B item passed",
        "B1, B2, B4-B7 and B3's DNS done",
        "M4's P1 is met",
        "M4 spec §2's P1 is now met",
        "so P1 is met",
        "P1 (M3 Stage B) is now met",
    ):
        assert full_pass_claims(claim), claim
    for fine in (
        "the rehearsal's report for this release exists, from the box through the public "
        "URL, every item passed except a C5b whose measured cut did not come under 6 MB",
        "the 8B session: every item passed",
        'M4\'s prerequisite P1 ("B1-B26 passed") is not met',
        "M4's P1 is not met until they pass",
        "P1-P4 below are done in M3",
        "the user chose M3 Stage B first",
        "so P1 as amended by the user on 2026-12-07 is met",
        "P1 as written is not met",
    ):
        assert not full_pass_claims(fine), fine
    for amended in (
        "so P1 as amended by the user on 2026-12-07 is met",
        "so M4's P1 as amended by the user on 2026-12-07 is done",
        "P1 as amended on 2026-12-07 was done",
        "with B20's pass P1 as amended is now met",
    ):
        # Out of the full-pass rule, so the amended rule must catch it (the same verbs).
        assert not full_pass_claims(amended), amended
        assert AMENDED_P1_MET.search(amended), amended
    assert not AMENDED_P1_MET.search("P1 as amended: the B1-B26 items must pass")
    assert not AMENDED_P1_MET.search("P1 as amended is not met")


def test_requirement_columns_are_left_out_and_only_they() -> None:
    raw = full_pass_claims(normalized(ROOT / "docs/phase1-m4-spec.md"))
    assert raw, "the M4 spec's P1 requirement text no longer reads as a claim: drop it"
    text = stage_b_text("docs/phase1-m4-spec.md")
    assert "B1-B26 passed" not in text
    # The verdict cell and the prose are still scanned.
    assert "Met as amended (2026-12-08)" in text
    assert "so P1 as amended by the user on 2026-12-07 is met" in text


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
    claims = full_pass_claims(stage_b_text(rel))
    assert not claims, f"M3 Stage B rows {open_rows} are not passed, yet {rel} says {claims}"


@pytest.mark.parametrize("rel", STAGE_B_RECORDS)
def test_amended_p1_met_only_while_b7_is_the_only_open_row(rel: str) -> None:
    open_rows = set(stage_b_open_rows())
    text = QUOTED.sub(" ", normalized(ROOT / rel))
    claims = [m.group(0) for m in AMENDED_P1_MET.finditer(text)]
    extra = open_rows - AMENDED_P1_MAY_STAY_OPEN
    assert not (claims and extra), (
        f"{rel} says {claims}, but Stage B rows {sorted(extra)} are open besides B7"
    )
