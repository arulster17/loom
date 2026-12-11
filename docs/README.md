# Loom docs

## Start here

- [PLAN.md](PLAN.md): decisions, stack, phase plan, Postgres schemas, registry schema, open questions.
- [architecture.md](architecture.md): Phase 0 components, data flow, module contracts, where each measurement lives.
- [phase1-runpod-plan.md](phase1-runpod-plan.md): Phase 1 serving on RunPod: where things run, gateway-to-pod security, replicas, costs, milestones; M1, M2 and M3 Stage A are merged into `main`.
- [phase1-contracts.md](phase1-contracts.md): Phase 1 M1 contracts: services and env, schema and ledger, Redis keys and reserve/settle, usage stream, gateway-to-pod, errors, cost headers.
- [phase1-m1-acceptance.md](phase1-m1-acceptance.md): M1 (the platform on the mock backend): acceptance results, with how to reproduce each for free.
- [phase1-m2-spec.md](phase1-m2-spec.md) and [phase1-m2-acceptance.md](phase1-m2-acceptance.md): M2 (the pool manager, offline): spec and acceptance record.
- [phase1-m3-spec.md](phase1-m3-spec.md) and [phase1-m3-acceptance.md](phase1-m3-acceptance.md): M3 (the AWS control plane, built and tested offline): spec and Stage A acceptance record.
- [m3-review-fixes-spec.md](m3-review-fixes-spec.md): the fixes from the review before M3.
- [m4-local-gateway-check.md](m4-local-gateway-check.md): whether M4 can run with the gateway and pool manager on the user's machine (free check, 2026-11-30).
- [phase1-m4-spec.md](phase1-m4-spec.md): M4 (serving smoke on RunPod, run from the AWS box): spec, the user's answers to its §9 applied 2026-12-01 (cap $35; $52.50 since 2026-12-11, §9 answer 21).
- [local-dev.md](local-dev.md): setup, tests, the mock backend, mock experiments end to end, lint, CI.

## Benchmark Lab

- [benchmark-lab.md](benchmark-lab.md): running experiments: commands, experiment YAML, budget rails, provenance, results layout.
- [load-generators.md](load-generators.md): the native load generator and the `vllm bench` / `sglang` wrappers.
- [quality-gate.md](quality-gate.md): eval suites, the gate's decision rule, sample sizes, logprob divergence, sanity checks.
- [perf/roofline-and-profiling.md](perf/roofline-and-profiling.md): why the numbers come out as they do: decode-step floors (`bench roofline`), achieved share per config, the fp8-kv8 2.4x explained, engine profile windows (`profile:`, `bench profile analyze`).
- [cost-model.md](cost-model.md): $/1M tokens at SLO: goodput, allocation, CIs, what the hourly price includes, margins.
- [perf/speculative-decoding.md](perf/speculative-decoding.md): speculative decoding in plain words, the Qwen3-8B n-gram vs EAGLE3 study (measured, 53e4c107) and why EAGLE3 did not help the 70B on 4x L40S.
- [site.md](site.md): the public results site: snapshot export, build, deployment, waitlist form.

## Write-ups

- [writeups/70b-fp8-on-h100.md](writeups/70b-fp8-on-h100.md): serving Llama 3.3 70B under a 50 ms TPOT SLO: the cross-socket 4x L40S dead end, FP8 on 2x H100 SXM, and making the quality gate decide.
- README charts: drawn by [`scripts/readme_charts.py`](../scripts/readme_charts.py) from the committed report CSVs into [img/](img/).

## Operations

- [aws-setup.md](aws-setup.md): one-time AWS account setup: quotas, HF token secret, Terraform, runner policy, settings.
- [runbook-runpod.md](runbook-runpod.md): GPU runs on RunPod (the primary path): preflight, monitoring spend, incidents, teardown checks, smoke test.
- [runbook.md](runbook.md): GPU runs on AWS: preflight, monitoring spend, incidents, reproducing, publishing, teardown.
- [runbook-platform.md](runbook-platform.md): the Phase 1 control plane on AWS (M3, Stage B): deploy, rollback, secrets, Stripe, SES, alarms, teardown.
- [runbook-stripe.md](runbook-stripe.md): the M3 Stripe test-mode runbook: operating the webhook on the deployed box.
- [runbook-pod-ca.md](runbook-pod-ca.md): the pod CA: rollover, expiry, the gateway's certificate.
- [security.md](security.md): Phase 0 security measures and their limits; Phase 1 requirements.

## Reference (how to add ...)

- [how-to/add-model.md](how-to/add-model.md): a model in `config/models.yaml` (config only).
- [how-to/add-engine.md](how-to/add-engine.md): a serving engine (code).
- [how-to/add-gpu-type.md](how-to/add-gpu-type.md): an instance type in `bench/prices.yaml` (config only).
- [how-to/add-workload-profile.md](how-to/add-workload-profile.md): a workload profile in `bench/workloads/` (config only).
- [how-to/add-eval-task.md](how-to/add-eval-task.md): an eval task for the quality gate (code).
- [how-to/price-a-model.md](how-to/price-a-model.md): a swept winner and its price in `config/models.yaml` (cost-plus, market, or both).

## Policy

- [legal/competitor-benchmarking.md](legal/competitor-benchmarking.md): no tooling for third-party APIs; public list prices only.
- [waitlist.md](waitlist.md): waitlist signup counts, recorded as a demand signal.
