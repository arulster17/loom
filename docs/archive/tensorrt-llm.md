# TensorRT-LLM in Loom (archived record, November 2026)

TensorRT-LLM 1.4.0rc2 was benchmarked in Loom in November 2026 as a third serving engine,
next to vLLM and SGLang, and was removed from Loom in PR #20. This page is a frozen record of
what those runs measured. The engine code is gone and the Phase 0 results database was lost,
so these numbers cannot be regenerated. The original write-up and reports are in git history
at `2839f55` (the parent of `feea9e8`, which deleted them): `docs/perf/tensorrt-llm.md`,
`reports/8b-trtllm-v1/leaderboard.md` and `reports/8b-trtllm-why-v1/README.md`.

## What ran

Qwen3-8B on AWS g6e.xlarge (1x L40S 48 GB), on-demand at $1.8829/h including 200 GB of
storage, with vLLM v0.30.0 BF16 as the reference. TensorRT-LLM ran in BF16 and in FP8
(`nvidia/Qwen3-8B-FP8`, ModelOpt, FP8 KV cache), at engine defaults except where noted. The
SLO was TTFT p95 ≤ 1 s and TPOT p95 ≤ 50 ms, judged on the upper end of each 95% CI over 3
repetitions. ITL below is the gap between two tokens of one request, about one decode step.

| Experiment | What | Spend |
|---|---|---|
| d549221f | smoke: vLLM BF16 and TensorRT-LLM BF16 | $1.86 |
| e3694f45 | smoke: TensorRT-LLM FP8 | $1.10 |
| 46938d1f | vLLM BF16 load runs and evals, TensorRT-LLM BF16 load runs; failed part-way | $10.76 |
| a596326d | smoke: TensorRT-LLM logprob divergence | $1.51 |
| 9647a23b | TensorRT-LLM BF16 evals | $1.64 |
| 08204560 | TensorRT-LLM FP8 load runs and evals | $5.52 |
| d35e631b | smoke: BF16 and padded FP8, 4 profile windows | $1.33 |
| 71e2c32c | TensorRT-LLM BF16 with torch-profiler windows | $2.19 |
| ad5b1408 | stock FP8 vs FP8 with CUDA-graph padding | $3.18 |

The first six total $22.39, as recorded in `bench_spend`; the last three ran on 2026-11-05 and
total $6.70. vLLM's side of the profiles is its own profile run, 14d959e5 (same instance type,
same window shape).

## The FP8 finding: CUDA-graph batch sizes

At defaults, TensorRT-LLM FP8 held chat up to 2.49 req/s (fails at 2.619), at $0.1654 per 1M
blended tokens (08204560). Per repetition its step time was bimodal: ITL p50 16-19 ms while
the running batch averaged about 11-20, and 47-50 ms once it averaged about 34-50. At 2.619
req/s one slow repetition widened the TPOT p95 CI to [9.8, 86.5] ms, past the target.

TensorRT-LLM 1.4.0rc2 captures CUDA graphs by default only for decode-only batches of 1-32, 64
and 128, with padding off, so a batch of 33-63 runs every step without a graph. ad5b1408 tested
this on chat at 2.619 and 3.375 req/s, 3 runs each. Each load and repetition replays the same
seeded arrivals in every cell, so the runs are paired.

- **Stock FP8 collapsed in 3 of 6 runs,** on the same 3 traces in both of its experiments
  (08204560 and ad5b1408): ITL p50 went to 49-51 ms or TPOT p95 to 48-54 ms, with the running
  batch peaking at 72-74.
- **With CUDA-graph padding on** (`enable_padding: true, max_batch_size: 128`), FP8 ran all 6
  cleanly: ITL p50 16.8-18.4 ms and TPOT p95 22.5-24.8 ms. Its batches went above 32 (peaks of
  38-40) and were padded up to the 40-request graph.
- **Padded FP8 held the SLO at every tested load:** chat goodput at least 3.375 req/s (not
  bracketed), at $0.1237 per 1M blended tokens against $0.1859 for vLLM BF16 (46938d1f). That
  is at most 0.67x vLLM BF16's cost, an upper bound because the knee was not bracketed. It is a
  comparison point, not a ranked row: its gate was GSM8K and divergence only, and it would
  inherit stock FP8's strict tool-calling failure (same engine, same grammar).

## The BF16 finding: attention, not the GEMMs

At defaults, TensorRT-LLM BF16 was slower than vLLM BF16. In the profiles (71e2c32c against
14d959e5), its decode step at matched batch sizes was longer by 1.3 ms at batch 16 and 7.0 ms
at 64; attention (the XQA kernel) was 76% and 95% of that gap, and GEMM time per step matched
within 2-3%.

## Caveats

- One model (Qwen3-8B) on one GPU (one L40S), each cell on its own host.
- 2.49 req/s (08204560) and the at-least 3.375 req/s (ad5b1408) come from two different runs.
  Pooling ad5b1408's three extra stock runs per load moves stock FP8's chat goodput from 2.49
  to 2.619 req/s; its runs at 2.619 still include two slow ones. Where the padded knee is, and
  whether an explicit batch list without padding does as well, were not measured.
- The slow state was never captured in a trace. Both FP8 profile windows at 3.375 req/s ran
  after the measured runs, at batches 15-30, where both configs have graphs. The mechanism is
  shown by the BF16 trace (decode steps at batches without a graph, 35, 42, 49 and 56, left the
  GPU idle 12-64 ms per step, against about 0.1 ms with a graph) plus the paired padded rerun.

## The quality gate

Both TensorRT-LLM configs were gated against vLLM BF16 ([quality gate](../quality-gate.md))
and failed, with strict tool calling as the only failing task: −13.83 pts [−19.75, −8.15] for
BF16 (9647a23b) and −11.36 pts [−17.04, −6.17] for FP8 (08204560), on 135 items against a
6-point margin. GSM8K, plain tool calling, JSON schema, logprob divergence (KL 0.0006 nats for
BF16, 0.0141 for FP8) and sanity passed; IFEval was inconclusive for both.

The stored samples showed the cause: with strict tools, the engine's `qwen3` parser forced the
prefix `<tool_call>\n{"name":"`, with no space after `"name":`, where Qwen3's chat template
writes `{"name": "`. Forced off its usual tokens, the model picked the wrong function on
multiple-tool requests. This was reported upstream as
[NVIDIA/TensorRT-LLM#21903](https://github.com/NVIDIA/TensorRT-LLM/issues/21903), and a fix
was submitted as [PR #21906](https://github.com/NVIDIA/TensorRT-LLM/pull/21906).
