"""Which gate decision stands when a config was gated more than once."""

import uuid
from datetime import UTC, datetime

import pytest

from loom_bench.report.analyze import GateDivergence, effective_gate, quality_for, standing_status
from loom_bench.store.models import BenchGateDecision

from .factories import (
    gate_row,
    legacy_details,
    legacy_pass_over_absolute_details,
    legacy_review_details,
    measured_details,
    review_details,
    signoff_for,
)

BASE, CAND = "b" * 64, "c" * 64
STRICT = {"gsm8k": "pass", "ifeval": "inconclusive", "tool_calling_strict": "fail"}


def _gate(decision: str, day: int, tasks: dict[str, str]) -> BenchGateDecision:
    row = gate_row(BASE, CAND, decision, measured_details(tasks))
    row.id = uuid.uuid5(uuid.NAMESPACE_URL, f"gate/{day}/{decision}")
    row.created_at = datetime(2026, 11, day, tzinfo=UTC)
    return row


def test_a_later_narrower_gate_does_not_clear_an_earlier_failure() -> None:
    # A candidate's phase0-strict FAIL on tool_calling_strict on 11-04, then a GSM8K-only
    # PASS on 11-05 from a later spec that ran GSM8K alone. The FAIL stands.
    full_fail, gsm8k_pass = _gate("fail", 4, STRICT), _gate("pass", 5, {"gsm8k": "pass"})
    assert effective_gate([gsm8k_pass, full_fail]) is full_fail
    q = quality_for(CAND, [], [full_fail, gsm8k_pass], signoffs=[])
    assert q is not None and q.gate == "fail"
    assert {c.name for c in q.checks} == {*STRICT, "sanity"}


def test_a_later_gate_that_reran_every_task_replaces_the_earlier_one() -> None:
    full_fail = _gate("fail", 4, STRICT)
    rerun = _gate("pass", 6, {t: "pass" for t in STRICT})
    assert effective_gate([full_fail, rerun]) is rerun


def test_a_later_failure_stands_over_an_earlier_pass() -> None:
    rerun = _gate("pass", 6, {t: "pass" for t in STRICT})
    later_fail = _gate("fail", 7, {"gsm8k": "fail"})
    assert effective_gate([rerun, later_fail]) is later_fail
    assert effective_gate([]) is None


# --- decisions stored under the superseded 5dc44a8 rule (2026-10-05 to 2026-12-05) ---


def _stored(decision: str, day: int, details: dict) -> BenchGateDecision:
    row = gate_row(BASE, CAND, decision, details)
    row.id = uuid.uuid5(uuid.NAMESPACE_URL, f"stored/{day}/{decision}")
    row.created_at = datetime(2026, 11, day, tzinfo=UTC)
    return row


def test_a_legacy_pass_past_the_hard_limits_stands_as_a_fail() -> None:
    gate = _stored("pass", 4, legacy_pass_over_absolute_details())
    standing = standing_status(gate)
    assert standing.status == "fail"
    (div,) = [c for c in standing.checks if c.name == "divergence"]
    assert div.verdict == "fail"
    assert "past the hard limits; stored as pass, decided under the noise-floor rule" in (
        div.reason or ""
    )
    q = quality_for(CAND, [], [gate], signoffs=[])
    assert q is not None and q.gate == "fail"
    assert q.divergence is not None and q.divergence.legacy and q.divergence.over_limits()


def test_a_legacy_review_stands_as_a_fail() -> None:
    q = quality_for(CAND, [], [_stored("review", 4, legacy_review_details())], signoffs=[])
    assert q is not None and q.gate == "fail" and q.signoff is None


def test_an_earlier_legacy_pass_past_the_limits_is_not_hidden_by_a_narrower_pass() -> None:
    # The stored severities (pass, pass) would keep the later one; re-derived, the
    # earlier one fails on what the later one never re-decided (the divergence).
    early = _stored("pass", 4, legacy_pass_over_absolute_details())
    later = _gate("pass", 5, {"gsm8k": "pass"})
    assert effective_gate([early, later]) is early
    q = quality_for(CAND, [], [early, later], signoffs=[])
    assert q is not None and q.gate == "fail"


def test_a_stored_pass_with_nothing_measured_is_inconclusive() -> None:
    # Before 2026-12-05 a required divergence the gate never saw passed as "not
    # measured" (e.g. `gate_stored` against another baseline's reference); so did sanity.
    details = legacy_details("pass", 0.01, 0.99)
    details["divergence"] = {"verdict": "pass", "reason": "not measured"}
    assert standing_status(_stored("pass", 4, details)).status == "inconclusive"
    no_sanity = legacy_details("pass", 0.01, 0.99)
    no_sanity["sanity"] = {"verdict": "pass", "reason": "not measured"}
    assert standing_status(_stored("pass", 4, no_sanity)).status == "inconclusive"
    # Within the hard limits and measured: the stored pass stands.
    assert standing_status(_stored("pass", 4, legacy_details("pass", 0.01, 0.99))).status == "pass"


def test_a_stored_pass_missing_a_check_or_over_no_outputs_is_inconclusive() -> None:
    # A check the decision never stored was not measured either; nor is a sanity check
    # over no outputs (its rates read 0.0).
    no_sanity = legacy_details("pass", 0.01, 0.99)
    del no_sanity["sanity"]
    standing = standing_status(_stored("pass", 4, no_sanity))
    assert standing.status == "inconclusive"
    assert ("sanity", "inconclusive", "not stored") in {
        (c.name, c.verdict, c.reason) for c in standing.checks
    }
    no_div = legacy_details("pass", 0.01, 0.99)
    del no_div["divergence"]  # its policy requires one (0.05 / 95%)
    standing = standing_status(_stored("pass", 4, no_div))
    assert standing.status == "inconclusive"
    assert any(c.name == "divergence" and c.verdict == "inconclusive" for c in standing.checks)
    zero = legacy_details("pass", 0.01, 0.99)
    zero["sanity"] = {
        "verdict": "pass",
        "reason": "0 outputs: ",
        "result": {"n": 0, "counts": {}, "rates": {}},
    }
    assert standing_status(_stored("pass", 4, zero)).status == "inconclusive"
    # Without divergence limits in its policy, a decision that stored no divergence and
    # a measured sanity check stands.
    assert standing_status(_stored("pass", 4, measured_details({"gsm8k": "pass"}))).status == (
        "pass"
    )


def test_a_legacy_inconclusive_past_the_hard_limits_is_a_fail() -> None:
    details = legacy_details("pass", 0.08, 0.96)
    details["tasks"][0]["verdict"] = "inconclusive"
    details["decision"] = "inconclusive"
    assert standing_status(_stored("inconclusive", 4, details)).status == "fail"


def test_the_committed_fp8_kv8_divergence_renders_against_the_hard_limits() -> None:
    # reports/8b-config-sweep-v1 fp8-kv8: KL 0.0109, top-1 95.8%, floor 0.0005 / 99.3%,
    # stored under 5dc44a8 as inconclusive (json_schema). Inside the hard limits, so its
    # verdict does not change; the text now names the hard limits and a reported floor.
    details = legacy_details("inconclusive", 0.0109, 0.958, floor=(0.0005, 0.993))
    details["tasks"][0]["verdict"] = "inconclusive"
    div = GateDivergence.from_details(details)
    assert div is not None and div.legacy and not div.over_limits()
    assert div.text() == (
        "KL 0.0109 nats (limit 0.0500), top-1 95.8% (limit 95.0%); noise floor (reported, "
        "not a limit): self-KL 0.0005, self top-1 99.3%"
    )
    assert standing_status(_stored("inconclusive", 4, details)).status == "inconclusive"


# --- the user's sign-offs (bench/quality-signoffs.yaml) ---


def test_a_signoff_attaches_only_to_the_review_it_names() -> None:
    review = _stored("review", 4, review_details())
    so = signoff_for(review, "cand")
    q = quality_for(CAND, [], [review], signoffs=[so])
    assert q is not None and q.gate == "review" and q.signoff == so
    unsigned = quality_for(CAND, [], [review], signoffs=[])
    assert unsigned is not None and unsigned.signoff is None
    # A sign-off for a decision this store does not hold changes nothing.
    other = so.model_copy(update={"gate_decision": uuid.uuid4()})
    assert quality_for(CAND, [], [review], signoffs=[other]).signoff is None


def test_a_signoff_that_does_not_match_its_decision_is_refused() -> None:
    review = _stored("review", 4, review_details())
    so = signoff_for(review, "cand")
    for update, match in (
        ({"config_hash": "d" * 64}, "not dddddddddddd"),
        ({"baseline_config_hash": "d" * 64}, "not cccccccccccc vs dddddddddddd"),
        ({"kl": so.kl + 0.001}, "recorded KL"),
        ({"top1": so.top1 - 0.001}, "recorded KL"),
    ):
        with pytest.raises(ValueError, match=match):
            quality_for(CAND, [], [review], signoffs=[so.model_copy(update=update)])


def test_a_signoff_on_a_decision_that_is_not_a_review_is_refused() -> None:
    passed = _stored("pass", 4, legacy_details("pass", 0.01, 0.99))
    passed.details = {**passed.details, "decision": "pass"}
    with pytest.raises(ValueError, match="which is pass, not review"):
        quality_for(CAND, [], [passed], signoffs=[signoff_for(passed, "cand")])


def test_a_decision_from_before_5dc44a8_is_read_against_its_policy_limits() -> None:
    # Before 5dc44a8 a decision recorded its divergence without `limits`; its policy held
    # the hard limits then too.
    details = legacy_details("pass", 0.01, 0.99)
    del details["divergence"]["limits"]
    div = GateDivergence.from_details(details)
    assert div is not None and div.legacy and not div.floor_measured
    assert (div.max_kl, div.min_top1) == (0.05, 0.95)
    assert div.text() == (
        "KL 0.0100 nats (limit 0.0500), top-1 99.0% (limit 95.0%); noise floor not measured"
    )
    assert standing_status(_stored("pass", 4, details)).status == "pass"
    over = legacy_details("pass", 0.08, 0.99)
    del over["divergence"]["limits"]
    assert standing_status(_stored("pass", 4, over)).status == "fail"
