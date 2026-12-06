"""The user's sign-offs on REVIEW gate decisions (bench/quality-signoffs.yaml)."""

import datetime as dt
import uuid

import pytest
import yaml
from pydantic import ValidationError

from loom_bench.quality.signoff import SIGNOFFS_PATH, SIGNOFFS_SINCE, QualitySignoff, load_signoffs

ENTRY = {
    "config": "fp8-kv8",
    "config_hash": "c" * 64,
    "baseline_config_hash": "b" * 64,
    "gate_decision": str(uuid.UUID(int=1)),
    "kl": 0.0612,
    "top1": 0.9431,
    "date": "2026-12-05",
    "user_words": "fp8-kv8 is fine, rank it",
    "source": "https://github.com/example/loom/pull/1#issuecomment-1",
}


def test_the_shipped_file_has_no_signoffs():
    # Pinned: any entry the user adds changes this line in the same diff, so it shows in
    # review. No decision on record can be signed off today (every stored REVIEW is past
    # the hard limits and stands as a fail).
    assert load_signoffs() == []
    assert SIGNOFFS_PATH.name == "quality-signoffs.yaml"


def test_an_entry_names_the_decision_quotes_the_user_and_links_the_words():
    so = QualitySignoff.model_validate(ENTRY)
    assert so.date == dt.date(2026, 12, 5) and so.gate_decision == uuid.UUID(int=1)
    for key in ENTRY:
        doc = {k: v for k, v in ENTRY.items() if k != key}
        with pytest.raises(ValidationError):
            QualitySignoff.model_validate(doc)
    for bad in (
        {"user_words": "   "},
        {"config": ""},
        {"source": "the user said so"},
        {"source": "http://github.com/x"},
        {"config_hash": "C" * 64},
        {"baseline_config_hash": "b" * 12},
        {"top1": 1.2},
        {"kl": -0.1},
        {"extra": 1},
    ):
        with pytest.raises(ValidationError):
            QualitySignoff.model_validate({**ENTRY, **bad})


def test_a_signoff_is_dated_from_the_users_decision_to_today():
    assert dt.date(2026, 12, 5) == SIGNOFFS_SINCE
    before = (SIGNOFFS_SINCE - dt.timedelta(days=1)).isoformat()
    future = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    for date in (before, future):
        with pytest.raises(ValidationError, match="outside"):
            QualitySignoff.model_validate({**ENTRY, "date": date})


def test_one_signoff_per_decision(tmp_path):
    path = tmp_path / "signoffs.yaml"
    path.write_text(yaml.safe_dump({"signoffs": [ENTRY]}), encoding="utf-8")
    assert [s.config for s in load_signoffs(path)] == ["fp8-kv8"]
    path.write_text(yaml.safe_dump({"signoffs": [ENTRY, ENTRY]}), encoding="utf-8")
    with pytest.raises(ValidationError, match="more than one sign-off"):
        load_signoffs(path)
    path.write_text(yaml.safe_dump({"signoff": []}), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_signoffs(path)
