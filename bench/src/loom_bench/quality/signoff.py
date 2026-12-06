"""The user's dated sign-offs on gate decisions that need review (`bench/quality-signoffs.yaml`).

A REVIEW gate decision blocks, and the report neither ranks nor quotes its config, until
the user signs that decision off by name with a date ("Old limits, and REVIEW blocks",
the user, 2026-12-05). A sign-off pins the decision it covers: its id, both config hashes
and the divergence the user saw, so it cannot carry over to a re-run or another config
(`report.analyze.quality_for` checks each against the store and refuses a mismatch). It
quotes the user's own words and says where they can be read.

Since 2026-12-05 the gate never decides REVIEW (hard divergence limits), and every
REVIEW stored before then was past those limits, so the report re-derives it as a FAIL
before any sign-off applies: no decision on record can be signed off today. The record
exists so that the rule holds whatever produces a REVIEW later.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import Counter
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from loom_bench.registry import REPO_ROOT, read_yaml

SIGNOFFS_PATH = REPO_ROOT / "bench" / "quality-signoffs.yaml"
# The user's decision that a REVIEW needs their sign-off; no sign-off predates it.
SIGNOFFS_SINCE = dt.date(2026, 12, 5)

ConfigHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SourceUrl = Annotated[str, StringConstraints(pattern=r"^https://\S+$")]


class QualitySignoff(BaseModel):
    """The user's sign-off on one REVIEW gate decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    config: Words  # the name the user signed off, e.g. "fp8-kv8"
    config_hash: ConfigHash
    baseline_config_hash: ConfigHash
    gate_decision: uuid.UUID  # bench_gate_decisions.id
    kl: Annotated[float, Field(ge=0.0)]  # the mean KL the user saw, nats
    top1: Annotated[float, Field(ge=0.0, le=1.0)]  # the top-1 agreement the user saw
    date: dt.date
    user_words: Words  # the user's own words, quoted
    source: SourceUrl  # where they can be read: the user's GitHub comment or commit

    @model_validator(mode="after")
    def _dated(self) -> Self:
        if not SIGNOFFS_SINCE <= self.date <= dt.date.today():
            raise ValueError(f"sign-off date {self.date} is outside {SIGNOFFS_SINCE} .. today")
        return self


class _SignoffFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    signoffs: list[QualitySignoff]

    @model_validator(mode="after")
    def _one_per_decision(self) -> Self:
        dupes = sorted(
            str(k) for k, n in Counter(s.gate_decision for s in self.signoffs).items() if n > 1
        )
        if dupes:
            raise ValueError(f"more than one sign-off for gate decision(s) {dupes}")
        return self


def load_signoffs(path: Path = SIGNOFFS_PATH) -> list[QualitySignoff]:
    """Every sign-off in `path` (default `bench/quality-signoffs.yaml`)."""
    return list(_SignoffFile.model_validate(read_yaml(path)).signoffs)
