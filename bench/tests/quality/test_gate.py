import json

import numpy as np
import pytest
from pydantic import ValidationError

from loom_bench.quality.divergence import DivergenceResult
from loom_bench.quality.gate import (
    GateDecision,
    GatePolicy,
    TaskPolicy,
    Verdict,
    divergence_limits,
    evaluate_gate,
    evaluate_task,
    looser_than,
    recorded_policy,
    worst,
)
from loom_bench.quality.sanity import SanityLimits, SanityResult
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.stats import Interval

FAST = GatePolicy(n_boot=2000, min_samples=50)  # divergence required: KL 0.05, top-1 95%
NO_DIV = GatePolicy(n_boot=2000, min_samples=50, max_kl=None, min_top1=None)
CLEAN = SanityResult(
    n=1000, counts={"empty": 0, "truncated": 0, "repetition": 0, "language_drift": 0}
)


def items(scores, prefix="q", hashes=None):
    return [
        ItemResult(
            item_id=f"{prefix}{i}", score=s, content_hash=None if hashes is None else hashes[i]
        )
        for i, s in enumerate(scores)
    ]


def binary(n, p, seed):
    return (np.random.default_rng(seed).random(n) < p).astype(float).tolist()


def flip(scores, k_down, k_up=0):
    """Copy of `scores` with the first k_down ones turned to 0 and first k_up zeros to 1."""
    out = list(scores)
    ones = [i for i, s in enumerate(out) if s == 1.0][:k_down]
    zeros = [i for i, s in enumerate(out) if s == 0.0][:k_up]
    for i in ones:
        out[i] = 0.0
    for i in zeros:
        out[i] = 1.0
    return out


def test_identical_large_sample_passes():
    base = binary(1000, 0.8, 1)
    v = evaluate_task("t", items(base), items(base), FAST)
    assert v.verdict is Verdict.PASS
    assert v.delta == 0.0
    # Rule-of-three floor: a collapsed bootstrap CI is widened to ±3/n.
    assert v.bootstrap_low == v.bootstrap_high == 0.0
    assert v.ci_low == pytest.approx(-0.003)
    assert v.ci_high == pytest.approx(0.003)


def test_symmetric_noise_passes():
    base = binary(2000, 0.7, 2)
    cand = flip(base, 10, 10)  # 1% of items churn both ways, net zero
    v = evaluate_task("t", items(base), items(cand), FAST)
    assert v.verdict is Verdict.PASS
    assert (v.improved, v.regressed) == (10, 10)
    assert v.ci_low >= -0.01


def test_clear_drop_fails():
    base = binary(1000, 0.8, 3)
    cand = flip(base, 50)
    v = evaluate_task("t", items(base), items(cand), FAST)
    assert v.verdict is Verdict.FAIL
    assert v.delta == pytest.approx(-0.05)
    assert v.ci_high < -0.01
    assert "drop" in v.reason


def test_point_drop_beyond_threshold_fails_even_with_wide_ci():
    base = binary(400, 0.5, 4)
    cand = flip(base, 30, 24)  # net -1.5 pts with lots of churn
    v = evaluate_task("t", items(base), items(cand), FAST)
    assert v.delta == pytest.approx(-0.015)
    assert v.ci_high > -0.01
    assert v.verdict is Verdict.FAIL


def test_small_drop_with_wide_ci_is_inconclusive():
    base = binary(400, 0.5, 5)
    cand = flip(base, 22, 20)  # net -0.5 pts, CI spans the -1 pt margin
    v = evaluate_task("t", items(base), items(cand), FAST)
    assert v.delta == pytest.approx(-0.005)
    assert v.ci_low < -0.01 < v.ci_high
    assert v.verdict is Verdict.INCONCLUSIVE
    assert "more samples" in v.reason


def test_identical_small_sample_is_inconclusive_by_resolution_floor():
    base = binary(150, 0.8, 6)
    v = evaluate_task("t", items(base), items(base), FAST)  # min_samples=50 is met
    assert v.bootstrap_low == 0.0
    assert v.ci_low == pytest.approx(-0.02)
    assert v.verdict is Verdict.INCONCLUSIVE


def test_below_min_samples_is_inconclusive_even_for_big_drops():
    base = [1.0] * 40
    cand = [0.0] * 40
    v = evaluate_task("t", items(base), items(cand), FAST)
    assert v.verdict is Verdict.INCONCLUSIVE
    assert "min_samples" in v.reason
    assert v.ci_low is None


def test_per_task_threshold_and_min_samples():
    base = binary(400, 0.5, 7)
    cand = flip(base, 12)  # -3 pts
    policy = FAST.model_copy(update={"tasks": {"t": TaskPolicy(threshold=0.1, min_samples=10)}})
    v = evaluate_task("t", items(base), items(cand), policy)
    assert v.threshold == 0.1
    assert v.verdict is Verdict.PASS


def test_improvement_passes():
    base = binary(1000, 0.6, 8)
    v = evaluate_task("t", items(base), items(flip(base, 0, 40)), FAST)
    assert v.delta == pytest.approx(0.04)
    assert v.verdict is Verdict.PASS


def test_pairing_is_by_item_id_not_order():
    base = items(binary(500, 0.7, 9))
    v = evaluate_task("t", base, list(reversed(base)), FAST)
    assert v.delta == 0.0
    assert v.improved == v.regressed == 0


def test_mismatched_items_raise():
    base = items([1.0] * 100)
    with pytest.raises(ValueError, match="different items"):
        evaluate_task("t", base, items([1.0] * 100, prefix="x"), FAST)
    with pytest.raises(ValueError, match="duplicate"):
        evaluate_task("t", base + base[:1], base + base[:1], FAST)
    h1 = items([1.0] * 100, hashes=[str(i) for i in range(100)])
    h2 = items([1.0] * 100, hashes=[str(i + 1) for i in range(100)])
    with pytest.raises(ValueError, match="different content"):
        evaluate_task("t", h1, h2, FAST)


def _div(kl, top1):
    def iv(x):
        return Interval(point=x, lo=x, hi=x, n=40, confidence=0.95, n_boot=100, seed=0)

    return DivergenceResult(
        n_prompts=40, n_positions=2000, n_skipped=0, top_k=5, kl=iv(kl), top1=iv(top1)
    )


def test_worst_task_decides_and_blocks():
    good = binary(1000, 0.8, 10)
    bad = binary(1000, 0.8, 11)
    d = evaluate_gate(
        {"a": items(good), "b": items(bad)},
        {"a": items(good), "b": items(flip(bad, 60))},
        None,
        CLEAN,
        NO_DIV,
    )
    assert [t.verdict for t in d.tasks] == [Verdict.PASS, Verdict.FAIL]
    assert d.decision is Verdict.FAIL and d.blocked
    assert d.divergence.verdict is Verdict.PASS
    assert d.divergence.reason == "not in this suite"


def test_inconclusive_always_blocks():
    base = {"a": items([1.0] * 10)}
    d = evaluate_gate(base, base, None, CLEAN, NO_DIV)
    assert d.decision is Verdict.INCONCLUSIVE and d.blocked
    with pytest.raises(ValidationError):
        GatePolicy(inconclusive_blocks=False)


def _floor(kl_hi, top1_lo, *, kl=None, top1=None):
    """A self-divergence (the baseline's noise floor) with these CI bounds."""

    def iv(point, lo, hi):
        return Interval(point=point, lo=lo, hi=hi, n=40, confidence=0.95, n_boot=100, seed=0)

    kl = kl_hi / 2 if kl is None else kl
    top1 = (1 + top1_lo) / 2 if top1 is None else top1
    return DivergenceResult(
        n_prompts=40,
        n_positions=2000,
        n_skipped=0,
        top_k=5,
        kl=iv(kl, 0.0, kl_hi),
        top1=iv(top1, top1_lo, 1.0),
    )


PASSING = {"a": items(binary(1000, 0.8, 12))}


def gate(div, floor=None, policy=FAST, candidate=None):
    return evaluate_gate(PASSING, candidate or PASSING, div, CLEAN, policy, self_divergence=floor)


def test_divergence_limits_are_the_absolute_ones_whatever_the_floor():
    # 5dc44a8 widened these to 5x the floor (KL 0.10, top-1 90% here); since 2026-12-05
    # the floor is reported and never moves a limit.
    for floor in (_floor(0.02, 0.98), _floor(0.2, 0.7), _floor(0.0, 1.0), None):
        lim = divergence_limits(FAST, floor)
        assert (lim.rule, lim.max_kl, lim.min_top1) == ("absolute", 0.05, 0.95)
    lim = divergence_limits(FAST, _floor(0.03, 0.97, kl=0.01, top1=0.995))
    assert lim.floor_measured and (lim.self_kl, lim.self_top1) == (0.03, 0.97)
    none = divergence_limits(FAST, None)
    assert not none.floor_measured and none.self_kl is None and none.self_top1 is None


def test_divergence_within_the_limits_passes_and_reports_the_floor():
    d = gate(_div(0.02, 0.97), _floor(0.01, 0.99))
    assert d.divergence.verdict is Verdict.PASS
    assert d.decision is Verdict.PASS and not d.blocked
    assert "hard limits KL 0.0500 nats, top-1 95.00%" in d.divergence.reason
    assert "noise floor (reported, not a limit): self-KL <= 0.0100" in d.divergence.reason
    unmeasured = gate(_div(0.02, 0.97))
    assert unmeasured.decision is Verdict.PASS
    assert "noise floor not measured" in unmeasured.divergence.reason


def test_divergence_at_the_limits_passes():
    d = gate(_div(0.05, 0.95), _floor(0.01, 0.99))
    assert d.divergence.verdict is Verdict.PASS and d.decision is Verdict.PASS


def test_divergence_over_a_limit_fails_even_when_every_task_passes():
    # Inside 5x this floor (the 5dc44a8 rule passed it), over the hard limits.
    d = gate(_div(0.08, 0.92), _floor(0.02, 0.98))
    assert [t.verdict for t in d.tasks] == [Verdict.PASS]
    assert d.divergence.verdict is Verdict.FAIL
    assert d.decision is Verdict.FAIL and d.blocked
    assert "mean KL 0.0800 nats exceeds 0.0500" in d.divergence.reason
    assert "top-1 agreement 92.00% is below 95.00%" in d.divergence.reason
    assert "self-KL <= 0.0200" in d.divergence.reason
    assert "gate FAIL (blocked)" in d.summary()
    # Either limit alone fails.
    assert gate(_div(0.0501, 0.99), _floor(0.02, 0.98)).decision is Verdict.FAIL
    assert gate(_div(0.01, 0.9499), _floor(0.02, 0.98)).decision is Verdict.FAIL


def test_divergence_over_a_limit_without_a_floor_fails():
    # 5dc44a8 made both of these REVIEW (not blocking).
    for div, what in ((_div(0.2, 0.99), "KL"), (_div(0.01, 0.9), "top-1")):
        d = gate(div)
        assert d.divergence.verdict is Verdict.FAIL, what
        assert what in d.divergence.reason and "noise floor not measured" in d.divergence.reason
        assert d.decision is Verdict.FAIL and d.blocked


def test_the_gate_never_decides_review():
    floors = (None, _floor(0.0, 1.0), _floor(0.02, 0.98), _floor(0.3, 0.6))
    for kl in (0.0, 0.01, 0.05, 0.051, 0.1, 0.4, 0.6, 2.0):
        for top1 in (1.0, 0.96, 0.95, 0.949, 0.9, 0.82, 0.7, 0.3):
            for floor in floors:
                d = gate(_div(kl, top1), floor)
                over = kl > 0.05 or top1 < 0.95
                assert d.decision is (Verdict.FAIL if over else Verdict.PASS), (kl, top1)
                assert d.blocked is over


def test_review_always_blocks():
    with pytest.raises(ValidationError):
        GatePolicy(review_blocks=False)
    assert GatePolicy().review_blocks is True
    # The REVIEW verdict still validates in a decision document, and is blocked. (A
    # document the 5dc44a8 rule stored does not validate as GateDecision: its policy and
    # limits carry keys today's models forbid. Nothing validates stored documents; the
    # report reads them as plain dicts, report.analyze.standing_status.)
    doc = gate(_div(0.01, 0.99)).details()
    doc["divergence"] = {**doc["divergence"], "verdict": "review"}
    doc["decision"] = "review"
    doc["blocked"] = True
    assert GateDecision.model_validate(doc).decision is Verdict.REVIEW


def test_a_required_divergence_that_is_missing_is_inconclusive():
    # Before 2026-12-05 this passed as "not measured".
    d = gate(None)
    assert d.divergence.verdict is Verdict.INCONCLUSIVE
    assert "the suite requires a divergence and none was recorded" in d.divergence.reason
    assert d.decision is Verdict.INCONCLUSIVE and d.blocked
    only_kl = gate(None, policy=FAST.model_copy(update={"min_top1": None}))
    assert only_kl.decision is Verdict.INCONCLUSIVE


def test_no_divergence_in_the_suite_passes_that_check():
    d = gate(None, policy=NO_DIV)
    assert d.divergence.verdict is Verdict.PASS and d.divergence.reason == "not in this suite"
    assert d.decision is Verdict.PASS and not d.blocked


def test_sanity_not_measured_is_inconclusive():
    d = evaluate_gate(PASSING, PASSING, None, None, NO_DIV)
    assert d.sanity.verdict is Verdict.INCONCLUSIVE and d.sanity.reason == "not measured"
    assert d.decision is Verdict.INCONCLUSIVE and d.blocked


def test_sanity_over_no_outputs_is_inconclusive():
    # Rates over zero outputs read 0.0: no check ran, so it must not pass.
    none = SanityResult(n=0, counts={"empty": 0, "truncated": 0})
    d = evaluate_gate(PASSING, PASSING, None, none, NO_DIV)
    assert d.sanity.verdict is Verdict.INCONCLUSIVE and d.sanity.reason == "no outputs checked"
    assert d.decision is Verdict.INCONCLUSIVE and d.blocked


def test_review_ranks_between_pass_and_inconclusive():
    assert worst([Verdict.PASS, Verdict.REVIEW]) is Verdict.REVIEW
    assert worst([Verdict.REVIEW, Verdict.INCONCLUSIVE]) is Verdict.INCONCLUSIVE
    assert worst([Verdict.REVIEW, Verdict.FAIL]) is Verdict.FAIL


def test_sanity_failures():
    base = {"a": items(binary(1000, 0.8, 13))}
    clean = SanityResult(
        n=1000, counts={"empty": 0, "truncated": 5, "repetition": 0, "language_drift": 0}
    )
    assert evaluate_gate(base, base, None, clean, NO_DIV).decision is Verdict.PASS
    loops = SanityResult(
        n=1000, counts={"empty": 0, "truncated": 5, "repetition": 80, "language_drift": 0}
    )
    d = evaluate_gate(base, base, None, loops, NO_DIV)
    assert d.decision is Verdict.FAIL
    assert "repetition rate 8.00%" in d.sanity.reason
    strict = NO_DIV.model_copy(update={"sanity": SanityLimits(max_truncated=0.001)})
    assert evaluate_gate(base, base, None, clean, strict).decision is Verdict.FAIL


def test_task_sets_must_match():
    with pytest.raises(ValueError, match="task sets differ"):
        evaluate_gate({"a": items([1.0] * 3)}, {"b": items([1.0] * 3)}, None, CLEAN, FAST)


def test_decision_is_json_able_for_store():
    base = {"a": items(binary(1000, 0.8, 14))}
    d = evaluate_gate(base, base, _div(0.2, 0.99), CLEAN, FAST, self_divergence=_floor(0.02, 0.98))
    doc = json.loads(json.dumps(d.details()))
    assert doc["decision"] == "fail" and doc["blocked"] is True
    assert doc["method"].endswith("/v3")
    assert doc["tasks"][0]["task"] == "a"
    assert doc["policy"]["threshold"] == 0.01
    assert doc["policy"]["max_kl"] == 0.05 and doc["policy"]["min_top1"] == 0.95
    assert doc["policy"]["review_blocks"] is True and doc["policy"]["inconclusive_blocks"] is True
    assert "noise_multiple" not in doc["policy"]
    div = doc["divergence"]
    assert div["verdict"] == "fail"
    assert div["result"]["kl"]["point"] == 0.2
    assert div["self_divergence"]["kl"]["hi"] == 0.02
    assert div["limits"] == {
        "rule": "absolute",
        "max_kl": 0.05,
        "min_top1": 0.95,
        "floor_measured": True,
        "self_kl": 0.02,
        "self_top1": 0.98,
    }
    assert GateDecision.model_validate(doc) == d
    assert "gate FAIL" in d.summary()


def test_a_failed_divergence_is_inconclusive_and_keeps_the_task_verdicts():
    d = evaluate_gate(
        PASSING, PASSING, None, CLEAN, FAST, divergence_error="ValueError: no positions"
    )
    assert d.divergence.verdict is Verdict.INCONCLUSIVE
    assert d.divergence.reason == "not measured: ValueError: no positions"
    assert [t.verdict for t in d.tasks] == [Verdict.PASS]
    assert d.decision is Verdict.INCONCLUSIVE and d.blocked


def test_looser_than_names_every_loosened_limit():
    strict = FAST.model_copy(update={"tasks": {"a": TaskPolicy(threshold=0.02)}})
    assert looser_than(strict, strict, ["a", "b"]) == []
    assert looser_than(FAST, strict, ["a"]) == []  # a tighter task threshold is fine
    looser = strict.model_copy(
        update={
            "threshold": 0.05,
            "min_samples": 10,
            "confidence": 0.9,
            "max_kl": 0.5,
            "min_top1": 0.8,
            "sanity": SanityLimits(max_empty=0.5),
        }
    )
    found = looser_than(looser, strict, ["a", "b"])
    for part in ("b: threshold", "min_samples 10 < 50", "confidence", "max_kl", "min_top1"):
        assert any(part in f for f in found), part
    assert any("max_empty" in f for f in found)
    assert looser_than(NO_DIV, FAST, ["a"]) == [
        "max_kl None vs 0.05",
        "min_top1 None vs 0.95",
    ]
    assert looser_than(FAST, NO_DIV, ["a"]) == []


def test_looser_than_refuses_another_bootstrap_seed_or_draw_count():
    # Same limits, another seed or n_boot: the same samples' intervals re-rolled, which
    # retried until one passes is a best of N.
    assert looser_than(FAST.model_copy(update={"seed": 7}), FAST, ["a"]) == [
        "seed 7 != 0 (a re-roll of the bootstrap)"
    ]
    for n_boot in (100, 2001):
        assert looser_than(FAST.model_copy(update={"n_boot": n_boot}), FAST, ["a"]) == [
            f"n_boot {n_boot} != 2000 (a re-roll of the bootstrap)"
        ]


def test_recorded_policy_reads_a_stored_policy_and_drops_superseded_keys():
    doc = GatePolicy(seed=5, n_boot=500, max_kl=0.04).model_dump(mode="json")
    assert recorded_policy(doc, FAST) == GatePolicy(seed=5, n_boot=500, max_kl=0.04)
    # As the 5dc44a8 rule stored it: keys of that rule, review_blocks false, no seed or
    # n_boot. The superseded keys are dropped; what is missing comes from the fallback.
    legacy = {
        "threshold": 0.02,
        "min_samples": 300,
        "max_kl": 0.05,
        "min_top1": 0.95,
        "noise_multiple": 5.0,
        "ceiling_kl": 0.5,
        "ceiling_top1": 0.8,
        "review_blocks": False,
    }
    got = recorded_policy(legacy, FAST)
    assert (got.threshold, got.min_samples, got.max_kl, got.min_top1) == (0.02, 300, 0.05, 0.95)
    assert (got.seed, got.n_boot) == (FAST.seed, FAST.n_boot)
    assert got.review_blocks is True
