"""Realistic store rows for report tests: 3 configs x 4 open-loop loads x 3 repetitions.

Latency is set per load so the SLO verdicts are known in advance:

- vllm-bf16 (on-demand g6e.xlarge): passes 2 and 4 req/s, fails at 6 → goodput 4.
- sglang-bf16 (on-demand g6e.xlarge): passes 2, 4, 6, fails at 8 → goodput 6, so its
  cost at SLO is 2/3 of vllm-bf16's (same instance price, 1.5x the tokens).
- vllm-awq (spot g6e.xlarge): passes up to 8, fails at 10 → goodput 8, the
  cheapest at SLO (ranked at the on-demand price like the others), but it fails the
  quality gate.

Cloud runs record a 200 GB volume and their as-run price: the price-book on-demand
price, or an observed spot price of $1.70/h, each plus that volume.

Each request asks for 200 prompt tokens and returns 100 output tokens, so at load L
req/s output throughput is 100·L tok/s (within the per-repetition window jitter).
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from loom_bench.metrics.summary import summarize_run
from loom_bench.prices import load_prices
from loom_bench.provenance import (
    ContentKind,
    DatasetInfo,
    EngineInfo,
    GitInfo,
    HardwareInfo,
    HostInfo,
    LoadInfo,
    ModelInfo,
    PriceBasis,
    WorkloadInfo,
    build_provenance,
)
from loom_bench.quality.divergence import DivergenceResult
from loom_bench.quality.gate import GatePolicy, evaluate_gate
from loom_bench.quality.sanity import SanityResult
from loom_bench.quality.signoff import QualitySignoff
from loom_bench.quality.tasks.base import ItemResult
from loom_bench.records import LoadMode, Market, RequestRecord, RequestStatus
from loom_bench.slo import Slo
from loom_bench.stats import Interval
from loom_bench.store.models import BenchEvalRun, BenchGateDecision, BenchRun

SLO = Slo(ttft_ms={"p95": 600}, tpot_ms={"p95": 60}, max_error_rate=0.01)
LOADS = (2.0, 4.0, 6.0, 8.0)
REPS = (1, 2, 3)
EXPERIMENT = uuid.UUID(int=1)
CREATED = datetime(2026, 10, 1, tzinfo=UTC)
GIT_SHA = "0123456789abcdef0123456789abcdef01234567"
QWEN_REV = "b968826d9c46dd6066d109eabc6255188de91218"
DIGEST = "sha256:" + "8a" * 32
PROMPT_TOKENS = 200
OUTPUT_TOKENS = 100
TPOT_MS = 30.0
WINDOW_S = 30.0

# base TTFT (ms) per load; the run's p95 is about 1.2x the base
TTFT_VLLM = {2.0: 200.0, 4.0: 300.0, 6.0: 700.0, 8.0: 900.0}
TTFT_SGLANG = {2.0: 150.0, 4.0: 200.0, 6.0: 350.0, 8.0: 800.0}
TTFT_AWQ = {2.0: 150.0, 4.0: 200.0, 6.0: 300.0, 8.0: 400.0, 10.0: 900.0}
AWQ_LOADS = (*LOADS, 10.0)

STORAGE_GB = 200
OBSERVED_SPOT_USD = "1.700000"
DEFAULT = object()


def as_run(market: Market, region: str | None) -> tuple[int | None, PriceBasis | None]:
    """The as-run price and basis a cloud provider records for a g6e.xlarge host."""
    if market is Market.LOCAL or region is None:
        return None, None
    book = load_prices()
    if market is Market.SPOT:
        basis = PriceBasis(
            market=market,
            source="observed_spot",
            spot_price_usd=OBSERVED_SPOT_USD,
            observed_at=CREATED,
            availability_zone=f"{region}a",
            storage_gb=STORAGE_GB,
        )
        return book.with_storage("aws", region, 1_700_000, STORAGE_GB), basis
    basis = PriceBasis(market=market, source="prices_yaml", storage_gb=STORAGE_GB)
    price = book.replica_hourly_cost("aws", region, "g6e.xlarge", market, STORAGE_GB).per_hour
    return price, basis


def _id(*parts: Any) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, "/".join(map(str, parts)))


def records(
    load: float, ttft_ms: float, *, tpot_ms: float = TPOT_MS, missing_usage: int = 0
) -> list[RequestRecord]:
    n = int(load * WINDOW_S)
    out = []
    for i in range(n):
        sent = i / load
        ttft = ttft_ms * (0.8 + 0.4 * i / (n - 1)) / 1000
        first = sent + ttft
        usage = i >= missing_usage
        out.append(
            RequestRecord(
                request_id=f"r{i}",
                status=RequestStatus.OK,
                sent_at_s=sent,
                scheduled_at_s=sent,
                first_token_at_s=first,
                finished_at_s=first + tpot_ms / 1000 * (OUTPUT_TOKENS - 1),
                prompt_tokens=PROMPT_TOKENS if usage else None,
                completion_tokens=OUTPUT_TOKENS if usage else None,
            )
        )
    return out


def make_runs(
    cell_key: str,
    *,
    engine: str = "vllm",
    quantization: str = "none",
    ttft: dict[float, float] = TTFT_VLLM,
    market: Market = Market.ON_DEMAND,
    instance_type: str | None = "g6e.xlarge",
    cloud: str | None = "aws",
    region: str | None = "us-east-1",
    hourly_micros: Any = DEFAULT,
    price_basis: Any = DEFAULT,
    reps: tuple[int, ...] = REPS,
    loads: tuple[float, ...] = LOADS,
    experiment_id: uuid.UUID = EXPERIMENT,
    latency_scale: float = 1.0,
    rep_jitter: float = 0.02,
    missing_usage: int = 0,
    engine_args: dict[str, Any] | None = None,
    workload: str = "chat",
    repo: str = "Qwen/Qwen3-8B",
    hardware: dict[str, Any] | None = None,  # added to the resolved config when given
) -> list[BenchRun]:
    args = engine_args if engine_args is not None else {"max_num_seqs": 256}
    recorded, basis = as_run(market, region)
    if hourly_micros is not DEFAULT:
        recorded = hourly_micros
        if price_basis is DEFAULT and hourly_micros is not None and basis is None:
            basis = PriceBasis(market=market, source="experiment")
    if price_basis is not DEFAULT:
        basis = price_basis
    config: dict[str, Any] = {
        "cell": cell_key,
        "engine": engine,
        "quantization": quantization,
        "engine_args": args,
    }
    if hardware is not None:
        config["hardware"] = hardware
    runs = []
    for load in loads:
        for rep in reps:
            factor = 1 + rep_jitter * (rep - 2)
            summary = summarize_run(
                records(
                    load,
                    ttft[load] * factor * latency_scale,
                    tpot_ms=TPOT_MS * factor * latency_scale,
                    missing_usage=missing_usage,
                ),
                window_s=WINDOW_S * (1 + rep_jitter / 2 * (rep - 2)),
                gpus=1,
                slo=SLO,
            )
            prov = build_provenance(
                config,
                created_at=CREATED,
                hourly_micros=recorded,
                price_basis=basis,
                git=GitInfo(sha=GIT_SHA, dirty=False, branch="main"),
                loadgen={"name": "native", "version": "0.1.0"},
                engine=EngineInfo(
                    name=engine,
                    version="0.30.0" if engine == "vllm" else "0.5.21",
                    image=f"example/{engine}@{DIGEST}",
                    image_digest=DIGEST,
                    args=args,
                ),
                cuda_version="13.0",
                driver_version="580.65",
                model=ModelInfo(repo=repo, revision=QWEN_REV, quantization=quantization),
                hardware=HardwareInfo(gpu_type="L40S", gpu_count=1, instance_type=instance_type),
                cloud=cloud,
                region=region,
                market=market,
                workload=WorkloadInfo(name=workload, content=ContentKind.REALISTIC),
                dataset=DatasetInfo(
                    name="ShareGPT_V3",
                    source="https://huggingface.co/datasets/anon8231489123/ShareGPT_Vicuna_unfiltered",
                    license="apache-2.0",
                ),
                load=LoadInfo(mode=LoadMode.OPEN_LOOP, value=load, seed=7),
                repetition=rep,
                host=HostInfo(python="3.12.7", platform="test"),
            )
            runs.append(
                BenchRun(
                    id=_id(
                        experiment_id,
                        cell_key,
                        load,
                        rep,
                        latency_scale,
                        *([] if workload == "chat" else [workload]),
                    ),
                    experiment_id=experiment_id,
                    cell_key=cell_key,
                    config_hash=prov.config_hash,
                    workload=workload,
                    load_mode=LoadMode.OPEN_LOOP.value,
                    load_value=load,
                    repetition=rep,
                    status="completed",
                    provenance=prov.model_dump(mode="json"),
                    summary=summary.model_dump(mode="json"),
                )
            )
    return runs


def eval_row(config_hash: str, task: str, score: float) -> BenchEvalRun:
    return BenchEvalRun(
        id=_id("eval", config_hash, task),
        experiment_id=EXPERIMENT,
        config_hash=config_hash,
        task=task,
        task_version="1",
        n=500,
        score=score,
        ci_low=score - 0.02,
        ci_high=score + 0.02,
        provenance={},
        created_at=CREATED,
    )


def gate_row(
    baseline: str, candidate: str, decision: str, details: dict[str, Any] | None = None
) -> BenchGateDecision:
    return BenchGateDecision(
        id=_id("gate", baseline, candidate),
        experiment_id=EXPERIMENT,
        baseline_config_hash=baseline,
        candidate_config_hash=candidate,
        decision=decision,
        details=details or {},
        created_at=CREATED,
    )


# A sanity check as a gate decision stores it once measured: 400 outputs, none flagged.
SANITY_PASS: dict[str, Any] = {
    "verdict": "pass",
    "reason": "400 outputs: empty 0.00%",
    "result": {"n": 400, "counts": {"empty": 0}, "rates": {"empty": 0.0}},
}


def measured_details(tasks: dict[str, str]) -> dict[str, Any]:
    """`details` of a decision on `tasks` (task -> verdict) with sanity measured and a
    suite without divergence limits: what the report needs to let a pass stand."""
    return {
        "tasks": [{"task": t, "verdict": v} for t, v in tasks.items()],
        "sanity": SANITY_PASS,
        "policy": {"max_kl": None, "min_top1": None},
    }


def _iv(point: float, lo: float, hi: float) -> dict[str, Any]:
    return Interval(
        point=point, lo=lo, hi=hi, n=48, confidence=0.95, n_boot=100, seed=0
    ).model_dump(mode="json")


def _div(kl: float, top1: float, kl_hi: float, top1_lo: float) -> dict[str, Any]:
    return DivergenceResult(
        n_prompts=48,
        n_positions=3000,
        n_skipped=0,
        top_k=5,
        kl=Interval.model_validate(_iv(kl, 0.0, kl_hi)),
        top1=Interval.model_validate(_iv(top1, top1_lo, 1.0)),
    ).model_dump(mode="json")


def legacy_details(
    decision: str, kl: float, top1: float, *, floor: tuple[float, float] = (0.02, 0.98)
) -> dict[str, Any]:
    """`details` as the 5dc44a8 gate stored them (2026-10-05 to 2026-12-05): limits
    widened to 5x the noise floor (`calibrated`, `noise_multiple`, a hard ceiling), the
    absolute 0.05 / 95% in `policy`, one passing gsm8k task. `decision` is what that
    rule decided for (kl, top1); the caller states it."""
    self_kl, self_top1 = floor
    max_kl = max(0.05, 5 * self_kl)
    min_top1 = 1 - max(0.05, 5 * (1 - self_top1))
    return {
        "decision": decision,
        "blocked": False,
        "method": "paired-bootstrap-over-items/replicate-means/v2",
        "tasks": [
            {
                "task": "gsm8k",
                "verdict": "pass",
                "n": 400,
                "reason": "delta +0.00 pts [-0.75 pts, +0.75 pts], n=400: non-inferior",
            }
        ],
        "divergence": {
            "verdict": decision,
            "reason": f"{'needs review: ' if decision == 'review' else ''}KL {kl:.4f} nats",
            "result": _div(kl, top1, kl, top1),
            "limits": {
                "calibrated": True,
                "noise_multiple": 5.0,
                "self_kl": self_kl,
                "self_top1": self_top1,
                "max_kl": max_kl,
                "min_top1": min_top1,
                "ceiling_kl": 0.5,
                "ceiling_top1": 0.8,
            },
            "self_divergence": _div(self_kl / 2, (1 + self_top1) / 2, self_kl, self_top1),
        },
        "sanity": {
            "verdict": "pass",
            "reason": "400 outputs",
            "result": {"n": 400, "counts": {"empty": 0}, "rates": {"empty": 0.0}},
        },
        "policy": {
            "threshold": 0.01,
            "min_samples": 300,
            "max_kl": 0.05,
            "min_top1": 0.95,
            "noise_multiple": 5.0,
            "ceiling_kl": 0.5,
            "ceiling_top1": 0.8,
            "review_blocks": False,
        },
    }


def legacy_review_details() -> dict[str, Any]:
    """A REVIEW the 5dc44a8 rule stored: KL 0.2 past 5 x a 0.02 floor while every task
    passed. Past the hard 0.05 limit, so it stands as a fail today."""
    return legacy_details("review", 0.2, 0.93)


def legacy_pass_over_absolute_details() -> dict[str, Any]:
    """A PASS the 5dc44a8 rule stored: KL 0.08 inside 5 x a 0.02 floor (0.10), past the
    hard 0.05 limit, so it stands as a fail today."""
    return legacy_details("pass", 0.08, 0.96)


# How the report describes `review_details()`'s divergence.
REVIEW_DIVERGENCE = (
    "KL 0.0200 nats (limit 0.0500), top-1 97.0% (limit 95.0%); noise floor (reported, "
    "not a limit): self-KL 0.0100, self top-1 99.0%"
)


def review_details() -> dict[str, Any]:
    """`details` of a REVIEW the report keeps as a review: a decision of today's gate
    (divergence within the hard limits) marked review by hand. No rule decides REVIEW
    since 2026-12-05 and every stored one is past the hard limits; this stands in for
    whatever might, to test that a review is never ranked or quoted without the user's
    sign-off."""
    same = {"gsm8k": [ItemResult(item_id=str(i), score=float(i % 2)) for i in range(400)]}
    decision = evaluate_gate(
        same,
        same,
        DivergenceResult.model_validate(_div(0.02, 0.97, 0.02, 0.97)),
        SanityResult(
            n=400, counts={"empty": 0, "truncated": 0, "repetition": 0, "language_drift": 0}
        ),
        GatePolicy(n_boot=200),
        self_divergence=DivergenceResult.model_validate(_div(0.005, 0.995, 0.01, 0.99)),
    )
    assert decision.decision.value == "pass"
    doc = decision.details()
    doc["decision"] = "review"
    doc["blocked"] = True
    doc["divergence"] = {**doc["divergence"], "verdict": "review"}
    return doc


def signoff_for(
    gate: BenchGateDecision, name: str, *, date: dt.date = dt.date(2026, 12, 5)
) -> QualitySignoff:
    """The user's sign-off on `gate` (a review) as `bench/quality-signoffs.yaml` holds it."""
    div = gate.details["divergence"]["result"]
    return QualitySignoff(
        config=name,
        config_hash=gate.candidate_config_hash,
        baseline_config_hash=gate.baseline_config_hash,
        gate_decision=gate.id,
        kl=div["kl"]["point"],
        top1=div["top1"]["point"],
        date=date,
        user_words="ok to rank sglang-bf16",
        source="https://github.com/example/loom/pull/1#issuecomment-1",
    )


def assert_self_contained(html: str, allowed: tuple[str, ...]) -> None:
    assert html.startswith("<!doctype html>")
    for banned in ("<link", "<script", "<img", "<iframe", "@import", "url(", "src="):
        assert banned not in html, banned
    hrefs = re.findall(r'<a href="([^"]+)">', html)
    for url in re.findall(r"https?://[^\s\"<>]+", html):
        assert url in hrefs, f"{url} is not a link"
        assert url.startswith(allowed), url
