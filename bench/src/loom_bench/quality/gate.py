"""Regression gate: is a candidate config non-inferior to the baseline?

Per task, scores are paired by item id and delta = mean(candidate) -
mean(baseline), with a percentile-bootstrap CI over items
(`paired_bootstrap_delta`, items resampled jointly). A side run R > 1 times
(`quality.replicates`) contributes each item's mean score over its R passes
(`pool_replicates`): engine nondeterminism then adds var/R instead of its full
variance to every item's difference, and the bootstrap over items still carries
what remains of it. The CI is then widened to
at least ±3/n around the point delta (rule of three): with n items a bootstrap
cannot see effects rarer than about 1/n, and when the two configs agree on
every item its interval collapses to a single point, which would "prove"
non-inferiority from a handful of items.

With threshold t (default 0.01 = one point absolute) and CI [lo, hi]:

- n < min_samples                       -> INCONCLUSIVE
- point delta < -t, or hi < -t          -> FAIL
- lo >= -t                              -> PASS (non-inferiority shown)
- otherwise                             -> INCONCLUSIVE (needs more samples)

A two-sided 95% CI makes the PASS rule a one-sided test at 2.5%. The verdicts do not
look at zero, but the reasons do: a CI wholly below zero is a measurable drop and
is reported as one, whatever the verdict ("non-inferior, but measurably lower";
"a real drop, not shown to be within the margin"), so an INCONCLUSIVE never hides a
regression the data already shows.

`GATE_METHOD` names this procedure and is stored with every decision.

Logprob divergence has hard limits (the user's decision, 2026-12-05: "Old limits,
and REVIEW blocks"), the rule this gate had before 5dc44a8 (2026-10-05):

- mean KL above `max_kl` (0.05 nats) or top-1 agreement below `min_top1` (95%)
                                                -> FAIL, whatever the task verdicts
- otherwise                                     -> PASS

The baseline's self-divergence (`self_divergence`: the baseline scored against its own
reference under different batching, its noise floor) is still measured and is reported
with every decision, for information only: it never sets or widens a limit. A suite with
divergence limits whose divergence was not measured is INCONCLUSIVE: with the error when
its capture or scoring raised, else because none was recorded (e.g. a candidate scored
against another baseline's reference). Only a suite without divergence limits passes that
check unmeasured. A sanity rate above its limit FAILs, and sanity not measured is
INCONCLUSIVE (so is a sanity check over no outputs): missing data never counts as a pass.

The gate never decides REVIEW. The verdict stays only so that decisions stored between
5dc44a8 and 2026-12-05 (divergence past noise-calibrated limits while every task passed)
still load; the report re-derives those under the hard limits (`report.analyze`). The
overall decision is the worst part (FAIL > INCONCLUSIVE > REVIEW > PASS); the change is
blocked on FAIL, INCONCLUSIVE and REVIEW alike (`inconclusive_blocks` and `review_blocks`
are fixed true).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from loom_bench.quality.divergence import DivergenceResult
from loom_bench.quality.sanity import SanityLimits, SanityResult
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.stats import paired_bootstrap_delta

Threshold = Annotated[float, Field(ge=0.0, lt=1.0)]
Nats = Annotated[float, Field(ge=0.0)]
Share = Annotated[float, Field(ge=0.0, le=1.0)]
MinSamples = Annotated[int, Field(ge=2)]
RESOLUTION_FACTOR = 3.0
# v1: one pass per side. v2: per-item means over each side's replicates, and reasons
# that name a CI wholly below zero. v3 (2026-12-05): hard divergence limits (the noise
# floor is reported only), REVIEW and INCONCLUSIVE always block, and a required
# divergence or sanity check that was not measured is INCONCLUSIVE.
GATE_METHOD = "paired-bootstrap-over-items/replicate-means/v3"


class Verdict(StrEnum):
    PASS = "pass"
    # Not decided since 2026-12-05 (hard divergence limits): kept for decisions stored
    # under the 5dc44a8 rule; always blocks, and never ranks without the user's sign-off.
    REVIEW = "review"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


_SEVERITY = {Verdict.PASS: 0, Verdict.REVIEW: 1, Verdict.INCONCLUSIVE: 2, Verdict.FAIL: 3}


def worst(verdicts: Sequence[Verdict]) -> Verdict:
    return max(verdicts, key=_SEVERITY.__getitem__, default=Verdict.PASS)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskPolicy(_Strict):
    threshold: Threshold | None = None
    min_samples: MinSamples | None = None


class GatePolicy(_Strict):
    threshold: Threshold = 0.01
    min_samples: MinSamples = 300
    confidence: Annotated[float, Field(gt=0.0, lt=1.0)] = 0.95
    n_boot: Annotated[int, Field(ge=100)] = 10_000
    seed: int = 0
    # Fixed true: missing data never lets a change through.
    inconclusive_blocks: Literal[True] = True
    tasks: dict[str, TaskPolicy] = Field(default_factory=dict)
    # Divergence: hard limits (None: this suite measures no divergence). The baseline's
    # noise floor is reported with each decision and never moves them.
    max_kl: Nats | None = 0.05
    min_top1: Share | None = 0.95
    # Fixed true: "Old limits, and REVIEW blocks" (the user, 2026-12-05).
    review_blocks: Literal[True] = True
    sanity: SanityLimits = Field(default_factory=SanityLimits)

    @property
    def divergence_required(self) -> bool:
        return self.max_kl is not None or self.min_top1 is not None

    def threshold_for(self, task: str) -> float:
        tp = self.tasks.get(task)
        return self.threshold if tp is None or tp.threshold is None else tp.threshold

    def min_samples_for(self, task: str) -> int:
        tp = self.tasks.get(task)
        return self.min_samples if tp is None or tp.min_samples is None else tp.min_samples


def looser_than(policy: GatePolicy, recorded: GatePolicy, tasks: Iterable[str]) -> list[str]:
    """Where `policy` would let through what `recorded` would not, one clause per limit;
    empty when `policy` is at least as strict on every task in `tasks` and every check.

    `bench quality gate` re-decides a stored gate only under limits at least as strict
    as the recorded ones, so a re-decision can never waive what they would block. The
    bootstrap's `seed` and `n_boot` must be the recorded ones: another seed or draw
    count re-rolls the same samples' confidence intervals, and retrying until one comes
    out PASS is a best of N.
    """
    out = []
    if policy.seed != recorded.seed:
        out.append(f"seed {policy.seed} != {recorded.seed} (a re-roll of the bootstrap)")
    if policy.n_boot != recorded.n_boot:
        out.append(f"n_boot {policy.n_boot} != {recorded.n_boot} (a re-roll of the bootstrap)")
    for task in sorted(set(tasks) | policy.tasks.keys() | recorded.tasks.keys()):
        if policy.threshold_for(task) > recorded.threshold_for(task):
            out.append(
                f"{task}: threshold {policy.threshold_for(task)} > {recorded.threshold_for(task)}"
            )
        if policy.min_samples_for(task) < recorded.min_samples_for(task):
            out.append(
                f"{task}: min_samples {policy.min_samples_for(task)} < "
                f"{recorded.min_samples_for(task)}"
            )
    if policy.confidence < recorded.confidence:
        out.append(f"confidence {policy.confidence} < {recorded.confidence}")
    if recorded.max_kl is not None and (policy.max_kl is None or policy.max_kl > recorded.max_kl):
        out.append(f"max_kl {policy.max_kl} vs {recorded.max_kl}")
    if recorded.min_top1 is not None and (
        policy.min_top1 is None or policy.min_top1 < recorded.min_top1
    ):
        out.append(f"min_top1 {policy.min_top1} vs {recorded.min_top1}")
    for name, limit in recorded.sanity.model_dump().items():
        if getattr(policy.sanity, name) > limit:
            out.append(f"sanity {name} {getattr(policy.sanity, name)} > {limit}")
    return out


def recorded_policy(doc: Mapping[str, Any], fallback: GatePolicy) -> GatePolicy:
    """The policy a stored decision recorded (`details["policy"]`), for `looser_than`.

    Keys of superseded rules (5dc44a8's `noise_multiple`, `ceiling_*`, and its
    `review_blocks: false`) are dropped: today's limits never read them. A key the stored
    policy lacks takes `fallback`'s value (the suite as its file reads now)."""
    keep = set(GatePolicy.model_fields) - {"review_blocks", "inconclusive_blocks"}
    return GatePolicy.model_validate(
        {**fallback.model_dump(), **{k: v for k, v in doc.items() if k in keep}}
    )


class TaskVerdict(_Strict):
    task: str
    verdict: Verdict
    n: int
    threshold: float
    min_samples: int
    baseline_mean: float
    candidate_mean: float
    delta: float
    ci_low: float | None
    ci_high: float | None
    bootstrap_low: float | None
    bootstrap_high: float | None
    improved: int  # items scoring higher on the candidate
    regressed: int  # items scoring lower on the candidate
    reason: str


class CheckVerdict(_Strict):
    verdict: Verdict
    reason: str
    result: dict[str, Any] | None = None


class DivergenceLimits(_Strict):
    """The divergence limits one decision applied, and the baseline's noise floor."""

    rule: Literal["absolute"] = "absolute"  # hard limits; the floor never moves them
    max_kl: float | None
    min_top1: float | None
    floor_measured: bool  # whether the baseline's self-divergence was measured
    self_kl: float | None  # CI upper bound of the baseline's self-KL; reported only
    self_top1: float | None  # CI lower bound of its self top-1 agreement; reported only


class DivergenceVerdict(CheckVerdict):
    limits: DivergenceLimits | None = None
    self_divergence: dict[str, Any] | None = None


class GateDecision(_Strict):
    decision: Verdict
    blocked: bool
    tasks: list[TaskVerdict]
    divergence: DivergenceVerdict
    sanity: CheckVerdict
    policy: GatePolicy
    method: str = GATE_METHOD
    baseline_replicates: int = 1
    candidate_replicates: int = 1
    # Tasks only one side ran, with why, when the gate pairs the shared tasks only (a
    # baseline from an earlier experiment that predates a task): reported, not gated.
    ungated: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        parts = [t.verdict for t in self.tasks] + [self.divergence.verdict, self.sanity.verdict]
        if self.decision != worst(parts):
            raise ValueError("decision must be the worst of its parts")
        return self

    @property
    def reasons(self) -> list[str]:
        return (
            [f"{t.task}: {t.reason}" for t in self.tasks]
            + [f"{task}: not gated: {why}" for task, why in sorted(self.ungated.items())]
            + [
                f"divergence: {self.divergence.reason}",
                f"sanity: {self.sanity.reason}",
            ]
        )

    def details(self) -> dict[str, Any]:
        """JSON document for `record_gate_decision(details=...)`."""
        return self.model_dump(mode="json")

    def summary(self) -> str:
        head = f"gate {self.decision.value.upper()}"
        if self.blocked:
            head += " (blocked)"
        return "\n".join([head, *(f"  {r}" for r in self.reasons)])


def _pts(x: float) -> str:
    return f"{100 * x:+.2f} pts"


def _pair(
    task: str, baseline: Sequence[ItemResult], candidate: Sequence[ItemResult]
) -> tuple[list[float], list[float]]:
    base = {r.item_id: r for r in baseline}
    cand = {r.item_id: r for r in candidate}
    if len(base) != len(baseline) or len(cand) != len(candidate):
        raise ValueError(f"{task}: duplicate item ids")
    if base.keys() != cand.keys():
        only_b, only_c = len(base.keys() - cand.keys()), len(cand.keys() - base.keys())
        raise ValueError(
            f"{task}: baseline and candidate cover different items "
            f"({only_b} only in baseline, {only_c} only in candidate)"
        )
    ids = sorted(base)
    for i in ids:
        hb, hc = base[i].content_hash, cand[i].content_hash
        if hb is not None and hc is not None and hb != hc:
            raise ValueError(f"{task}: item {i!r} has different content in baseline and candidate")
    return [base[i].score for i in ids], [cand[i].score for i in ids]


def evaluate_task(
    task: str,
    baseline: Sequence[ItemResult],
    candidate: Sequence[ItemResult],
    policy: GatePolicy,
) -> TaskVerdict:
    b, c = _pair(task, baseline, candidate)
    n, t, min_n = len(b), policy.threshold_for(task), policy.min_samples_for(task)
    common: dict[str, Any] = {
        "task": task,
        "n": n,
        "threshold": t,
        "min_samples": min_n,
        "baseline_mean": sum(b) / n if n else 0.0,
        "candidate_mean": sum(c) / n if n else 0.0,
        "improved": sum(1 for x, y in zip(b, c, strict=True) if y > x),
        "regressed": sum(1 for x, y in zip(b, c, strict=True) if y < x),
    }
    if n < min_n:
        delta = common["candidate_mean"] - common["baseline_mean"]
        return TaskVerdict(
            verdict=Verdict.INCONCLUSIVE,
            delta=delta,
            ci_low=None,
            ci_high=None,
            bootstrap_low=None,
            bootstrap_high=None,
            reason=f"n={n} is below min_samples={min_n} (delta {_pts(delta)})",
            **common,
        )
    boot = paired_bootstrap_delta(
        c, b, confidence=policy.confidence, n_boot=policy.n_boot, seed=policy.seed
    )
    if boot.lo is None or boot.hi is None:
        raise ValueError(f"{task}: a paired bootstrap needs at least 2 items")
    floor = RESOLUTION_FACTOR / n
    lo, hi = min(boot.lo, boot.point - floor), max(boot.hi, boot.point + floor)
    ci = f"{_pts(boot.point)} [{_pts(lo)}, {_pts(hi)}], n={n}"
    real_drop = hi < 0.0
    if boot.point < -t:
        verdict, why = Verdict.FAIL, f"delta {ci} is a drop of more than {100 * t:.2f} pts"
    elif hi < -t:
        verdict, why = Verdict.FAIL, f"delta {ci}: whole CI below -{100 * t:.2f} pts"
    elif lo >= -t:
        verdict, why = Verdict.PASS, f"delta {ci}: non-inferior at {100 * t:.2f} pts"
        if real_drop:
            why += ", but measurably lower (CI below 0)"
    elif real_drop:
        verdict, why = (
            Verdict.INCONCLUSIVE,
            f"delta {ci}: a real drop (CI below 0), not shown to be within "
            f"{100 * t:.2f} pts; more samples needed",
        )
    else:
        verdict, why = (
            Verdict.INCONCLUSIVE,
            f"delta {ci}: CI crosses -{100 * t:.2f} pts, more samples needed",
        )
    return TaskVerdict(
        verdict=verdict,
        delta=boot.point,
        ci_low=lo,
        ci_high=hi,
        bootstrap_low=boot.lo,
        bootstrap_high=boot.hi,
        reason=why,
        **common,
    )


def divergence_limits(
    policy: GatePolicy, self_divergence: DivergenceResult | None
) -> DivergenceLimits:
    """The policy's hard divergence limits, with the baseline's noise floor (its
    self-divergence) attached for the reader when it was measured. The floor never
    widens a limit."""
    if self_divergence is None:
        return DivergenceLimits(
            max_kl=policy.max_kl,
            min_top1=policy.min_top1,
            floor_measured=False,
            self_kl=None,
            self_top1=None,
        )
    kl, top1 = self_divergence.kl, self_divergence.top1
    return DivergenceLimits(
        max_kl=policy.max_kl,
        min_top1=policy.min_top1,
        floor_measured=True,
        self_kl=kl.point if kl.hi is None else kl.hi,
        self_top1=top1.point if top1.lo is None else top1.lo,
    )


def limits_text(lim: DivergenceLimits) -> str:
    kl = "none" if lim.max_kl is None else f"{lim.max_kl:.4f} nats"
    top1 = "none" if lim.min_top1 is None else f"{lim.min_top1:.2%}"
    if not lim.floor_measured:
        floor = "noise floor not measured"
    else:
        assert lim.self_kl is not None and lim.self_top1 is not None
        floor = (
            f"noise floor (reported, not a limit): self-KL <= {lim.self_kl:.4f} nats, "
            f"self top-1 >= {lim.self_top1:.2%}"
        )
    return f"hard limits KL {kl}, top-1 {top1}; {floor}"


def _divergence_verdict(
    div: DivergenceResult | None,
    self_div: DivergenceResult | None,
    policy: GatePolicy,
    error: str | None = None,
) -> DivergenceVerdict:
    if error is not None:
        return DivergenceVerdict(verdict=Verdict.INCONCLUSIVE, reason=f"not measured: {error}")
    if div is None:
        if not policy.divergence_required:
            return DivergenceVerdict(verdict=Verdict.PASS, reason="not in this suite")
        return DivergenceVerdict(
            verdict=Verdict.INCONCLUSIVE,
            reason="not measured: the suite requires a divergence and none was recorded",
        )
    lim = divergence_limits(policy, self_div)
    kl, top1 = div.kl.point, div.top1.point
    record: dict[str, Any] = {
        "result": div.model_dump(mode="json"),
        "limits": lim,
        "self_divergence": None if self_div is None else self_div.model_dump(mode="json"),
    }
    measured = f"{div.n_prompts} prompts, {div.n_positions} positions"
    over = []
    if lim.max_kl is not None and kl > lim.max_kl:
        over.append(f"mean KL {kl:.4f} nats exceeds {lim.max_kl:.4f}")
    if lim.min_top1 is not None and top1 < lim.min_top1:
        over.append(f"top-1 agreement {top1:.2%} is below {lim.min_top1:.2%}")
    if over:
        return DivergenceVerdict(
            verdict=Verdict.FAIL,
            reason=f"{'; '.join(over)} ({measured}); {limits_text(lim)}",
            **record,
        )
    return DivergenceVerdict(
        verdict=Verdict.PASS,
        reason=f"KL {kl:.4f} nats, top-1 {top1:.2%} ({measured}); {limits_text(lim)}",
        **record,
    )


def _sanity_verdict(sanity: SanityResult | None, policy: GatePolicy) -> CheckVerdict:
    if sanity is None:
        return CheckVerdict(verdict=Verdict.INCONCLUSIVE, reason="not measured")
    if sanity.n == 0:
        # No output checked: nothing was measured, so it is no pass.
        return CheckVerdict(
            verdict=Verdict.INCONCLUSIVE,
            reason="no outputs checked",
            result={**sanity.model_dump(mode="json"), "rates": sanity.rates},
        )
    problems = sanity.violations(policy.sanity)
    rates = ", ".join(f"{k} {v:.2%}" for k, v in sanity.rates.items())
    return CheckVerdict(
        verdict=Verdict.FAIL if problems else Verdict.PASS,
        reason="; ".join(problems) if problems else f"{sanity.n} outputs: {rates}",
        result={**sanity.model_dump(mode="json"), "rates": sanity.rates},
    )


def evaluate_gate(
    baseline: Mapping[str, Sequence[ItemResult]],
    candidate: Mapping[str, Sequence[ItemResult]],
    divergence: DivergenceResult | None,
    sanity: SanityResult | None,
    policy: GatePolicy | None = None,
    *,
    self_divergence: DivergenceResult | None = None,
    divergence_error: str | None = None,
    baseline_replicates: int = 1,
    candidate_replicates: int = 1,
    ungated: Mapping[str, str] | None = None,
) -> GateDecision:
    """Decide whether `candidate` may replace `baseline`; see the module docstring.

    `self_divergence` is the baseline scored against its own divergence reference under
    different batching: its noise floor, reported with the decision and never a limit.
    `divergence_error` is why a divergence the suite asks for was not measured (its
    capture or scoring failed): the divergence check is then inconclusive, with that
    reason, and the task verdicts stand. `sanity` None is inconclusive too.
    `*_replicates` is how many passes each side's item scores average
    (`pool_replicates`); they are recorded with the decision.
    """
    policy = policy or GatePolicy()
    if baseline.keys() != candidate.keys():
        raise ValueError(
            f"task sets differ: baseline {sorted(baseline)}, candidate {sorted(candidate)}"
        )
    tasks = [evaluate_task(name, baseline[name], candidate[name], policy) for name in baseline]
    div = _divergence_verdict(divergence, self_divergence, policy, divergence_error)
    san = _sanity_verdict(sanity, policy)
    decision = worst([t.verdict for t in tasks] + [div.verdict, san.verdict])
    # Every verdict but PASS blocks (inconclusive_blocks and review_blocks are fixed true).
    blocked = decision is not Verdict.PASS
    return GateDecision(
        decision=decision,
        blocked=blocked,
        tasks=tasks,
        divergence=div,
        sanity=san,
        policy=policy,
        baseline_replicates=baseline_replicates,
        candidate_replicates=candidate_replicates,
        ungated=dict(ungated or {}),
    )
