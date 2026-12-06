# Loom build plan

Status: Phase 0 leaderboards done (8B and 70B on RunPod). The 70B ran on 2x H100 SXM (9f0853d7): BF16 meets the SLO, and FP8 passes the quality gate against BF16 on every task in the quality-only rerun on the 135-item tool-calling set (9e5f7866, $3.29), so FP8 ships as its own labelled row. The Qwen3-8B config sweep ran 2026-10-09/10 (7a8237d0, $14.44, after smokes 8bc65cfa and 55a6222b): fp8-kv8 is cheapest at the SLO (chat $0.0467 per 1M blended against bf16's $0.1032), but all four candidates' gates against BF16 are inconclusive (gsm8k's 1-point margin on every one), so none ships and BF16 stays the only verified 8B row; prices set 2026-10-11 (cost-plus 20% per side on the RunPod cost's CI high bound): Qwen3 8B $0.077 / $0.368 per 1M input / output, Llama 3.3 70B FP8 $0.571 / $0.797; the 70B rows now describe 2x H100 SXM at TP=2. Model A on AWS ran 2026-10-10/11 (95cde129, $6.39, one g6e.xlarge on-demand; smokes $2.25): BF16 there matches RunPod's latency at equal load and its knee (chat 2.213 req/s, $0.1765 per 1M blended at AWS's $1.88/h), and fp8-kv8's gate fails on ifeval (-2.03 pts against a 2-pt margin), so BF16 stays the 8B row. Phase 0 was accepted by the user 2026-10-31. Phase 1 M1 (the platform running locally on the mock) was built and accepted on branch `phase1-m1` (2026-11-01) and merged into `main` (2026-11-15); review follow-ups for M3 and M5 are listed in [phase1-runpod-plan.md](phase1-runpod-plan.md#follow-ups-from-the-m1-pre-merge-review-2026-11-15). The performance track on the Lab (roofline analysis and profiling, and a speculative-decoding study) ran 2026-11-02 to 2026-11-04 and is merged into `main`. Phase 1 M2 (the pool manager, built and proved offline: fakes and the local backend in compose, no RunPod calls) was built on branch `phase1-m2-pool` (spec [phase1-m2-spec.md](phase1-m2-spec.md)) and merged into `main` (2026-11-16, PR #8). Before M3, the review follow-ups R1-R6, R8, R9 and R11-R14 were fixed in three PRs merged into `main` (#12-#14; [m3-review-fixes-spec.md](m3-review-fixes-spec.md)). Phase 1 M3 (the AWS control plane) has its Stage A (free: code, tests, runbooks, Terraform up to `terraform plan`) built on branch `phase1-m3` to [phase1-m3-spec.md](phase1-m3-spec.md), tested offline (Terraform under `mock_provider`, the production stack run locally, no AWS or Stripe calls), verified at the branch head and merged into `main` on 2026-11-20 (PR #15, every CI job passing); A28 (the `terraform plan` with the user's read-only credentials, spec §5.5, §13) passed on 2026-12-01. Stage B (`terraform apply`, DNS, deploy, the live acceptance, teardown) has the user's yes (2026-12-02, cap $25); the stack is applied and https://jacamar.dev serves since 2026-12-02 (B1, B2, B5, B6 and B3's DNS done; release 7b07406, PR #50), and the acceptance passed on 2026-12-02 (B10-B19 but m3-a, B23, B25, B26, B24's Google half; B22 keep); on 2026-12-03 B3's SES verification and B24 (the magic-link sign-in, its sender and link checked) passed, and so did the cost check (spec §14 corrected: about $68 a month) and B21 (the optional RDS point-in-time restore drill); SES production access was granted on 2026-12-03 (transactional; 50,000 mails a day, 14 a second), so sign-in mail reaches any address; B4, B7, B20 and m3-a are partly (corrected 2026-12-05 under the user's rule, Decisions, "Gate rule and audit answers": B4 never showed the user's principal unable to read the secrets, B7 measured neither Stripe's resend limit nor its later retries, B20's proxy half was read only up to each gate, m3-a saw no P1a or P1b mail and recorded H2's as sent, not received; each row names what closes it); results are in [phase1-m3-acceptance.md](phase1-m3-acceptance.md). On 2026-11-30 the user named the product Jacamar (jacamar.dev), decided the site stays up after Stage B, and set the order for the rest of Phase 1: a free check whether M4 can run against a local gateway comes first (Decisions, "Remaining Phase 1 order"); it found M4 would work from home with changes, and the user chose Stage B first (2026-12-01): Stage B → M4 → M5. Before M4, the RunPod REST v2 migration merged (PR #53, 2026-12-03); the four paid smokes of 2026-12-04 ($3.87) exercised the v2 paths one by one, with no end-to-end smoke pass yet (corrected 2026-12-05; what was never seen live, and what can close it: the vLLM path by the US-pinned `runpod-smoke-fp8` on the M4 release passing every v2 check once the bench records the create answer and the `DELETE`'s status, the SGLang path by a full `runpod-smoke` on the final code; [runpod-v2-migration-spec.md](runpod-v2-migration-spec.md) §9 step 7). M4 is under way, facts only: on 2026-12-05 M4's platform apply ran (serving reaper live, dry run off; a live invoke reaped 0) and the box took release 076e3db (`images` run 47491203362), whose first 8B session stopped at C7 with $0 spent (the serving manager key got 401 on GraphQL); then release 9cf1e8d (adds PRs #70 and #71; `images` run 47520973482), where the box rehearsal and the 8B session reported 20 of 22 items PASS by the 9cf1e8d driver, whose pass rules the 2026-12-05 gate-loosening audit found loose (NOT RUN counted as a pass, C19's client failures never failing it, a failed C5b rehearsal switching C5b off, among others), so none of them counts as passed until re-run under the tightened driver; C10 failed (TTFT p95 653.5 ms, then 627.5 ms on its re-run, against 410 ms; the engine's own TTFT p95 was about 430 ms, above the Lab's 360.9 ms high) and C11 failed (gateway p50 added overhead 12.2 ms against < 10 ms); C19's rollover left the pod CA `Loom pod CA 2026-12-05`; session $1.2157, M4 to date $1.2228; the FP8 smoke and the 70B wait until every 8B gate passes (M4 spec §3). PR #72 (streams reuse pod connections, HTTP/1.1 only, 60 s keep-alive, upstream timing metrics; the 8B C10 data had shown a new TCP+TLS connection per stream) merged into `main` as c501e90 on 2026-12-05 PT (02:28Z on 12-06) with the user's yes; no `images` build and no M4 session has run on it. M4's prerequisite P1 ("B1-B26 passed") is not met since the 2026-12-05 corrections (B4, B7, B20 and m3-a partly), so the 9cf1e8d session ran with P1 unmet in hindsight: its FAILs stand and no PASS from it carries over; the next M4 session waits until those four pass, unless the user changes P1 in their own words. Later phases start only after the previous phase is approved.

## Decisions so far

| Decision | Choice | Why |
|---|---|---|
| Phase 0 GPU provisioning | EC2 spot + Docker, driven over SSM; instance self-terminates at TTL | Cheapest and fastest under the $150 cap; no EKS control plane or cluster spin-up. Providers are pluggable, so a k8s/Helm provider (Phase 1) makes EKS/GKE runs a config change. |
| Phase 0 GPU provider (2026-10-05) | RunPod Secure Cloud on-demand: Qwen3-8B on 1x L40S, Llama 3.3 70B on 4x L40S. The `runpod` provider is built (2026-10-06): one pod per engine image, driven over direct SSH, jobs as an unprivileged user, results through presigned S3 URLs ([runbook-runpod.md](runbook-runpod.md)). EC2 (`aws_ec2`) stays as the secondary path; a spot quota increase is pending with AWS. | The AWS GPU spot quota is 0. Secure Cloud over Community for steadier latency. AWS support is still needed later. |
| Phase 0 region | AWS `us-east-1` | Deepest GPU capacity and spot pools; prices in `bench/prices.yaml`. |
| License | Apache-2.0 | Permissive with patent grant; same as vLLM / SGLang. |
| Quality standard for candidates (2026-10-08) | A candidate config (other precision, engine or serving technique) can ship if the quality gate passes it against the BF16 baseline, within each task's margin. Its precision always appears in the row name, and BF16 always stays the reference row. | Byte-identical output to BF16 is not the bar: BF16 itself is not identical from run to run (measured self-divergence and per-item eval noise, [quality-gate.md](quality-gate.md)). |
| 70B on 4x L40S (2026-10-08) | **FP8 on 4x L40S is on hold** (superseded by the 2x H100 SXM row below; 4x L40S had no stock). As planned: BF16 stays the reference and headline row, with its measured 50 ms TPOT p95 miss. FP8 is tried as its own labeled row ("Llama 3.3 70B FP8"), gated against BF16, with a $15 cap. If the gate fails FP8, record the score cost and accept the miss. No per-model SLO. BF16 on H100/H200 is a possible later run. | The measured floors are the PCIe host's (no working P2P across sockets). FP8 halves the bytes per token on the same hardware. Moving the SLO would hide the result. |
| 70B on 2x H100 SXM (2026-10-08) | Approved: Llama 3.3 70B on one RunPod Secure 2x H100 SXM pod, TP=2, vLLM v0.30.0. BF16 is the reference row and FP8 its own labeled row, gated against that BF16 cell in-run. $45 cap (`llama-3.3-70b-h100-tp2-runpod`, estimate $40.53), with the $9 smoke (`runpod-smoke-h100`, estimate $6.78) run first. Replaces the FP8 run on 4x L40S, which stays in the repo on hold. **Ran 2026-10-09 (9f0853d7, $25.18; smokes 4e50b5a5, e929eb0c, 4680fa3e, $6.15).** BF16 meets the 50 ms SLO at 0.5 req/s on fixed-1k-1k (TPOT p95 31 ms; untrusted, TTFT p95 CV 21.8%), $2.37/1M blended. FP8 holds 2 req/s (trusted), $0.546/1M blended at 1k/1k and $0.263 on shared-prefix. In that run FP8's gate was inconclusive (blocked) on `tool_calling_strict` alone, -1.67 pts [-6.67, +3.33] on 60 items; every other task, divergence and sanity passed. `tool_calling` is now 135 items (data version 2, 2026-10-09). **The quality-only rerun of both configs ran 2026-10-09 (9e5f7866, $3.29 of a $22 cap; planned $10.20): FP8's gate passes on every task**, tool_calling +0.74 pts [-1.48, +3.70] and tool_calling_strict +1.48 pts [-0.74, +3.70] on 135 items against the 6-point margin, gsm8k, ifeval, json_schema, divergence (KL 0.0040 nats, top-1 98.15%) and sanity too. FP8 is shippable as its own row ("Llama 3.3 70B FP8"); BF16 stays the reference row. Report: `reports/70b-h100-v2/`. **Registry rows moved to this config 2026-10-11** (FP8 priced, BF16 unpriced). Results: [benchmark-lab.md](benchmark-lab.md#70b-on-2x-h100-sxm-9f0853d7-2026-10-09) and [the rerun](benchmark-lab.md#70b-fp8-gate-on-tool-calling-data-version-2-9e5f7866-2026-10-09). | 4x L40S had no stock, and its cross-socket host (no working P2P) is the known TPOT floor. On H100 SXM a decode step reads its shard at ~3.35 TB/s and the TP all-reduce runs over NVLink. A same-host BF16 baseline isolates precision from the GPU. |
| Tool calling scores | The current task (plain tools, as most clients send them) stays the headline score. A strict-mode variant (`strict: true`, so vLLM constrains arguments to the schema) is added and reported next to it. Measured 2026-10-09: on Llama 3.3 70B with vLLM 0.30 strict mode never engages (xgrammar's Llama format only triggers on a call starting `{"name": `, and the 70B starts its calls another way), so both tasks score 0.450. Engine behaviour, documented in [quality-gate.md](quality-gate.md); failed strict items now also store the model's raw reply. | Llama 3.3 70B sends numbers as strings (0.450); both behaviours are useful to know, and the headline keeps measuring the default. |
| Phase 1 (2026-10-08) | Approved, then **paused 2026-10-08** until the user accepts the reworked Phase 0 (report rework, 8B config sweep, 70B on H100); it needs model prices from the Lab. **Phase 0 accepted by the user 2026-10-31; Phase 1 resumes.** Gateway and web app resume after that acceptance. Checklist: [phase0-acceptance.md](phase0-acceptance.md). The results site is not published yet (hold until the user says so). | |
| Gateway language (2026-10-08) | Python FastAPI + uvloop (confirmed) | See the Stack table. Revisit Go only if the p50 overhead test (< 10 ms) fails. |
| Ledger design (2026-10-08) | The Phase 1 draft below is accepted: double-entry, append-only, integer micro-dollars, idempotency keys, usage debits batched per org per minute, balance cached in Redis and reconciled every minute. | Expensive to reverse, so confirmed before building. |
| Stripe (2026-10-08) | Test mode only for Phase 1. The user creates the Stripe account; billing is built against a local Stripe stub until test-mode keys exist. | No accounts are created on the user's behalf. |
| Qwen3-8B config sweep (approved 2026-10-09; ran 2026-10-09/10) | Approved at a $25 cap, smoke first ($4.25 cap); the L40 / RTX 6000 Ada follow-up with the winning config is approved too.  `qwen3-8b-config-sweep-runpod`: vLLM v0.30.0 on RunPod Secure 1x L40S, five cells (BF16 reference; BF16 + FP8 KV cache; FP8-dynamic weights; FP8 + FP8 KV; FP8 + FP8 KV + `max_num_batched_tokens` 1024), each candidate gated vs BF16 in-run on phase0-strict with 3 passes, on chat-sharegpt (realistic, leading) and fixed-1k-1k, with windows sized to the measured variance. Three pods in sequence (`host_group`, a pod's TTL is capped at 8 h): estimate $18.71, worst case $24.77, proposed cap $25; smoke `runpod-smoke-8b-sweep` first ($3.20 estimate, $4.25 cap; **passed 2026-10-09, `8bc65cfa`, $1.02**: every path of the sweep ran on three pods, all four gates measured divergence, see [runbook-runpod.md](runbook-runpod.md#smoke-test)). Then the winner and its price go into `config/models.yaml` ([how-to/price-a-model.md](how-to/price-a-model.md): cost-plus, market, or market floored at cost-plus; the margin is the user's call). L40 / RTX 6000 Ada (25% / 9% cheaper per hour, same Ada FP8 kernels) are a ~$3 follow-up with the winning config: drafted as `qwen3-8b-winner-ada-runpod` (one pod per card, chat-sharegpt at the sweep's windows, gated against the sweep's stored BF16; planned $3.60, worst case $4.58, cap $5, or ~$3.03 at three search points), filled in from the sweep's result on 2026-10-10 with fp8-kv8 and the stored bf16 baseline; `bench plan` accepts it ($3.60, worst case $4.58, cap $5), not run. Design: [benchmark-lab.md](benchmark-lab.md#qwen3-8b-config-sweep-proposed). The planner's eval estimate is now calibrated on stored passes (scaled by each GPU's decode-step floor), which also brings the 70B H100 quality-only rerun from $14.88 to $10.20 planned (with the 135-item tool-calling set). | **Result (7a8237d0, 2026-10-10, $14.44, exit 0; [benchmark-lab.md](benchmark-lab.md#qwen3-8b-config-sweep-result-7a8237d0-2026-10-10), [reports/8b-config-sweep-v1](../reports/8b-config-sweep-v1/leaderboard.md))**: 135/135 runs, every goodput trusted. Chat goodput / $ per 1M blended: bf16 2.213 req/s / $0.1032, bf16-kv8 3.674 / $0.0670, fp8 3.865 / $0.0636, fp8-kv8 5.239 / $0.0467, fp8-kv8-mbt1024 4.734 / $0.0522. Every candidate's gate is INCONCLUSIVE (gsm8k CI crosses -1.00 on all four, none a measured drop; ifeval crosses -2.00 on bf16-kv8 and fp8-kv8-mbt1024); divergence and sanity pass on all. So no candidate ships; BF16 (`qwen3-8b`) is the only verified row, and the 8B price stays null: cost-plus, market and market-floored options are computed in benchmark-lab.md for the user to choose. Settling fp8-kv8 needs a quality-only rerun with more passes (not approved). Before the sweep, `runpod-smoke-8b-search-fail` (55a6222b, $1.12) ran the search's descent, bisection and overloaded drain on a pod. |
| 8B ships as BF16 (2026-10-10) | Qwen3-8B ships on BF16. FP8 + FP8 KV (fp8-kv8) stays unshipped: its gsm8k gate cannot resolve on 1,319 items, because most of its variance is consistent per-item flips that more passes do not average out; a larger math set is a possible later follow-up. | The quality standard: a candidate ships only on a gate pass; margins are not moved. |
| Model A on AWS (2026-10-10) | Approved: `aws-smoke-g6e` ($5 cap) then `qwen3-8b-aws-g6e` ($12.50 cap) on one g6e.xlarge on-demand (the 4 vCPU on-demand G/VT quota; spot is still 0), bf16 + fp8-kv8 on chat-sharegpt with 3 quality passes. AWS spend shares the single $150 Phase 0 pool with RunPod. **Ran 2026-10-10/11**: smoke a7bc3123 ($0.58) found a client-mount bug (fixed), smoke 80ff5648 ($1.67) passed, real run 95cde129 ($6.39, exit 0, 30/30 runs; four $0 launch attempts hit on-demand `InsufficientInstanceCapacity`). bf16 2.213 req/s (fails at 2.449), $0.1765 per 1M blended; fp8-kv8 5.239 req/s, $0.0799, gate FAIL (ifeval -2.03 [-4.37, +0.25]; gsm8k inconclusive). Latency within normal variance of RunPod 7a8237d0 at all 10 matched loads, same knees, same GPU utilisation; cost is 1.71x through the hourly price. Report [reports/8b-aws-g6e-v1](../reports/8b-aws-g6e-v1/leaderboard.md), details in [benchmark-lab.md](benchmark-lab.md#qwen3-8b-on-aws-g6exlarge-result-95cde129-2026-10-11).  **vLLM vs SGLang on AWS (D6) ran 2026-10-11/12** (approved caps $4.00 smoke + $9.75 run, with vLLM BF16 served again on the same host): smoke deb3ba58 ($1.96) passed, real run fccf9ed3 ($7.00, exit 0, 30/30 runs, three $0 no-capacity attempts before the smoke). vLLM 2.213 req/s, $0.1765 per 1M blended (same knee and within normal variance of 95cde129); SGLang 1.633 req/s, $0.2453, gate FAIL on tool_calling_strict (−11.11 pts; everything else passes). Report [reports/8b-aws-engines-v1](../reports/8b-aws-engines-v1/leaderboard.md), details in [benchmark-lab.md](benchmark-lab.md#qwen3-8b-vllm-vs-sglang-on-aws-g6exlarge-result-fccf9ed3-2026-10-12). | Meets §7.8's "vLLM vs SGLang, one GPU type, AWS" (D6) and cross-checks RunPod's numbers; vLLM stays the 8B engine. |
| Phase 0 acceptance gaps (2026-10-11) | Before approval: one paid `bench reproduce` of a stored 8B RunPod run (A1), a scheduled RunPod reaper (A5), and vLLM vs SGLang on AWS g6e.xlarge (D6; **done 2026-10-12**, fccf9ed3). Accepted as-is: results stay in SQLite until Phase 1 (D5); profiles and eval tasks not yet run on a GPU (D2-D4). The 70B registry rows move to FP8 on 2x H100 SXM, TP=2 (**done 2026-10-11**: both rows, BF16 reference and FP8, now carry 9f0853d7's config, vLLM 0.30.0, `gpu_memory_utilization` 0.95, RunPod `h100-sxm-x2` only; the old 70B specs restate the 4x L40S row they ran on and keep their recorded config hashes). Results site and waitlist deferred, no backend chosen. Prices: decided the same day (next row). | User decisions 2026-10-11. |
| Pricing and Phase 1 serving cloud (2026-10-11) | The Phase 1 MVP serves from RunPod; AWS stays the second cloud (AWS cannot run the 70B today: P quota 0; the 8B costs 1.71x more there). Positioning: between budget and premium providers, with the open benchmarks as the differentiator. Separate input and output prices, each cost-plus 20% on the measured RunPod cost at SLO (100% utilisation assumption). **In `config/models.yaml` (2026-10-11)**, on each side's 95% CI high bound, rounded up to the next $0.001 per 1M, cached input = input: `qwen3-8b` $0.077 / $0.368 (7a8237d0 bf16, chat-sharegpt), `llama-3.3-70b-instruct-fp8` $0.571 / $0.797 (9f0853d7, fixed-1k-1k). Unpriced: the BF16 70B reference row and `qwen3-8b-fp8` (not shipped). All rows stay `preview`. Arithmetic: [how-to/price-a-model.md](how-to/price-a-model.md#option-a-cost-plus). A cell's config hash records `pricing` as null, so prices never move hashes. | The cheapest providers' prices are below our on-demand cost; premium providers are 25-40% above cost-plus 20% on the 70B. Cost-lowering levers for later: committed pricing, cheaper Ada cards, spot, cached-token discounts. |
| Phase 1 serving questions (2026-10-31) | Answers to [phase1-runpod-plan.md](phase1-runpod-plan.md#15-open-questions-for-the-user) questions 1, 2, 7 and 8, plus a new one. (1) Availability: **on demand** for both models (pods start on a request and stop when idle); always-on is not decided and comes back when there are outside users. (New) No GPU of the model's own config available: **no fallback** to other GPU types: the API declines the request with a clear "model temporarily unavailable" error. (2) **Yes**, a separate RunPod account for serving; the user creates it. (7) **Yes**, US datacenters only for serving pods. (8) Signups: **manual approval by an admin for every signup** at first; open signups later. Questions 3-6, 9 and 10 stay open until their milestones. | User decisions 2026-10-31. The no-fallback rule follows a $0 failed launch the same day: the 70B FP8 capacity search (2b291998, fixed-1k-1k only, $14.70 cap) found no 2x H100 SXM Secure pod for its whole 2 h wait, although RunPod listed the stock as Medium/Low. |
| Phase 1 control-plane questions (2026-11-18) | Answers to [phase1-runpod-plan.md](phase1-runpod-plan.md#15-open-questions-for-the-user) questions 4-6, as decided in [phase1-m3-spec.md](phase1-m3-spec.md) §15 (D16). (4) **Approve** the AWS control plane as in the spec's §14 (about $63 a month, a $75 a month budget, a Stage B cap of $25 over 14 days), at Stage B and with the Stage B yes. (5) **Replaced**: the product name and the domain are not decided; each is one setting (spec §6.11), and the user registers the domain before Stage B (nothing in Stage A needs it). (6) **SES** in the same AWS account, with production access requested once the domain is verified. Questions 3, 9 and 10 stay open until their milestones. | User decisions 2026-11-18, with the M3 spec's approval. Stage B still needs the user's separate yes. |
| Product name and domain (2026-11-30) | Public name **Jacamar**, domain **jacamar.dev** (registered by the user at Porkbun; jacamar.ai not bought). Both stay single settings (`brand_name`, `domain`); internal `loom` names (packages, services, env-var prefixes, resources) stay. Where DNS lives (Route 53 zone or Porkbun) is decided at Stage B. Answers question 5 of the 2026-11-18 row. | The project is mainly an engineering portfolio piece and probably won't charge real customers, so .dev fits. |
| Remaining Phase 1 order (2026-11-30) | Goal: show Loom as production inference infrastructure, not only a benchmark lab. Real GPU serving (M4) matters most. (1) First, a **free check whether M4 can run against a gateway on the user's machine**; one M4 check needs a fixed gateway source IP, which may rule it out. If it works, M4 runs before Stage B; if not, the order stays **M3 Stage B → M4 → M5**. (2) Caps approved: Stage B $25, M4 $20, M5 $35 (answers [phase1-runpod-plan.md](phase1-runpod-plan.md#15-open-questions-for-the-user) question 10). M4's became $25 on 2026-12-01 (row below), then $35 the same day (the $5 for C19 and the rest retry headroom; the plan stays about $25). (3) The site **stays up** after Stage B (about $63 a month for AWS, the $75 monthly budget alarm, GPU time extra); no teardown. (4) The end scope (M5 plus a "Lab predicted X, production measured Y" writeup, or also a small Phase 3: scale-to-zero, warm pools, cold start) is decided after M4. (6) **Decided 2026-12-01:** the local-M4 check found M4 would work from home with changes ([m4-local-gateway-check.md](m4-local-gateway-check.md)); the user chose **M3 Stage B first**, so the order is Stage B → M4 → M5 and the home variant is not built. (5) Ideas for after M4, not yet approved: an admin warm-up button or scheduled warm window, weights on a RunPod network volume to cut cold start, more models, RunPod Serverless as a second pool type. | User decisions 2026-11-30. Spending rule: [CLAUDE.md](../CLAUDE.md), "Spending money: ask first" (standing approval for M4 and M5 within their caps; Stage B's apply and the `images` workflow still need a yes). |
| M4 spec questions (2026-12-01) | Answers to [phase1-m4-spec.md](phase1-m4-spec.md) §9, applied to the whole spec. (1) **One yes** for M4's `terraform apply` and `images` dispatch; the serving reaper and P1 alarms stay live after M4. (2) Lease writes through a **narrow IAM user**, its key in Secrets Manager container `poolmgr-lease-writer`. (3) C10's load-test pass rule accepted. (4) **Abort billing closes the slow-reader gap**: a stream that ends early is billed what the gateway received from the engine; the gateway reads the engine independently of the client (256 KiB backlog, then the stream is cut), so the client cannot enlarge the unbilled residual (built on branch `m4-abort-billing`; "the engine's counter delta" as first worded cannot be enforced literally, spec §9 Q4). (5) **C19 (pod CA rollover) on both models; M4's cap becomes $25** ($20 + $5 approved for C19), **then $35** later the same day: the $5 for C19, the rest retry headroom, the plan kept to about $25. (6) C3's other-IP probe holds a **real throwaway client certificate** from the pod CA (15 min; the laptop's key, signed on the box; no long-lived key moves). (7) **`runpod-smoke-fp8`** (about $0.93, bench account) before the 70B session, counted in M4's spend. | User decisions 2026-12-01 ("less holes in our billing that can be abused" for (4)). Worst case $23.22 ($24.47 with one FP8 smoke retry) under the $35 cap (spec §6). |
| M4 spec questions (2026-12-04) | Recorded in [phase1-m4-spec.md](phase1-m4-spec.md) §9 Q8 and Q9 and applied to the spec; the spending clauses are in [CLAUDE.md](../CLAUDE.md), "Spending money: ask first". (8) The user's decision: the serving balance may be up to $50 (the user funded it with $50), a backstop; M4's cap stays $35 and the serving files' `monthly_cap_usd` 32.5; auto-pay and auto-reload are off (confirmed); an overrun from a pod the manager creates on its own that a lost manager or box strands before `ssh_online` is accepted up to the $50 balance and is not by itself a reason to stop M4. (9) After the 2026-12-04 smokes (EU-NL-1 downloaded at ~6 MB/s): (a) the 70B keeps `bootstrap_timeout_s` = `lease_ttl_s` = 1200; (b) a session whose pod failed because its weights downloaded too slowly (too slow, not in time, or stalled through every restart; stalls added by the user the same day) may be re-run at once under the $35 approval, and after the second such failed bootstrap in M4 the operator stops and asks; (c) the FP8 smoke is pinned to US datacenters, and a run that never got a pod is not one of its two runs; (d) M4 stays US-only. Built in PR #67 (merged as 076e3db, the M4 release, with PRs #61-#66): the weight download's too-slow check in both start scripts and the smoke's 30 MB/s download floor. | User decisions 2026-12-04. Each re-run still passes C0 and the budget rule; the worst case already prices two failed 70B bootstraps (spec §6). |
| RunPod REST v2 migration (2026-12-03) | `rest.runpod.io` is gone (NXDOMAIN), so every v1 REST call failed: the bench, the FP8 smoke and M4 were blocked, and the bench RunPod reaper had failed every run since about 2026-11-15 without an alarm. The user's four answers: (1) scope: move every v1 REST user to `https://api.runpod.io/v2` and add a CloudWatch alarm that mails ops when the bench reaper keeps failing (later the same day the user added a second one for when it stops running); (2) read-only live reads of the v2 API with the bench key are fine; (3) the Terraform applies after the merge each need a new yes; (4) one paid `runpod-smoke` (cap $2.25) after the merge. Spec [runpod-v2-migration-spec.md](runpod-v2-migration-spec.md), branch `runpod-api-v2`; post-merge steps in its §9 | Loom had no fallback when RunPod retired the v1 host, and the reaper's silent failure showed a backstop needs an alarm of its own. GraphQL (stock, `podTerminate`) still works and stays. |
| Same-socket 2x L40S FP8 70B (2026-10-08) | Not now. | Considered (FP8 70B fits on 2x L40S with working P2P); outside the approved hardware config. |

## Stack

| Layer | Choice | One-line justification |
|---|---|---|
| Benchmark Lab | Python 3.12+, `uv` workspace | vLLM, SGLang, lm-eval-harness are Python; wrap them in-process instead of reimplementing. |
| CLI | Typer | Typed commands, little code. |
| Config | YAML + Pydantic v2 | Registry, prices, experiments and workloads are validated at load time; adding a model is a YAML change. |
| HTTP client | `httpx` async, hand-rolled SSE parsing | Per-chunk timestamps with no client-side buffering. |
| Mock backend | FastAPI + uvicorn | OpenAI-compatible streamer with a simulated batching GPU (queueing, prefill/decode costs, prefix cache, `/metrics`), so the whole Lab runs without a GPU. |
| Results store | Postgres (SQLAlchemy 2 + Alembic) for provenance and aggregates; Parquet for per-request rows | Postgres is queryable and shared with the platform later; Parquet keeps millions of request rows cheap. |
| Stats | numpy + scipy | Log-scale t-intervals (geometric means) for positive metrics and clipped t-intervals for fractions across repetitions; paired bootstrap for eval deltas. |
| Quality | lm-evaluation-harness for MMLU-Pro / GSM8K / IFEval; native tasks for code exec (sandboxed), JSON-schema validity, tool calling, needle retrieval, logprob divergence | lm-eval covers the standard tasks; the native ones need control over sandboxing and per-sample scoring. |
| AWS | boto3 (EC2, SSM, S3, Secrets Manager); Terraform for the bucket, IAM role and reaper Lambda | Least-privilege role and the reaper exist independently of any laptop. |
| Reports / site | Jinja2 → markdown, HTML, CSV; static site published to GitHub Pages | No server to run; repo is public. |
| Gateway (Phase 1) | Python FastAPI + uvloop | Shares registry and pricing code with Lab and billing, so prices cannot drift; one Redis Lua call per request keeps p50 overhead well under 10 ms. Revisit Go if the overhead test fails. |
| Web (Phase 1) | Next.js App Router, Tailwind, Auth.js + Postgres adapter | Per spec. |

## Phase 0 plan (increments, each committed with tests)

1. Scaffold: uv workspace, `loom-bench` package, CI, docker-compose Postgres.
2. Config schemas + loaders: `config/models.yaml`, `bench/prices.yaml`, `bench/competitors.yaml`; integer micro-dollar money type.
3. Mock backend with simulated batching GPU and Prometheus metrics.
4. Native load generator: OpenAI-compatible streaming client; open-loop arrivals (Poisson, bursty, ramp, diurnal, trace replay) and closed-loop concurrency; warmup discard.
5. Workload profiles: fixed shapes 128/128, 1k/1k, 8k/1k, 32k/1k; chat (ShareGPT-style); shared prefix with 0-95% knob; long-context needle; code completion; long generation; trace replay.
6. Metrics: TTFT / TPOT / ITL / E2E percentiles, throughput per replica and per GPU, SLO attainment, goodput via load sweep, max sustainable concurrency; server-side queue time, preemptions, KV-cache use, prefix-cache hit rate; GPU utilization.
7. Cost: $/1M input and output tokens at SLO, from goodput and `prices.yaml`, with confidence intervals.
8. Storage + provenance: Postgres tables, Parquet, CSV export; config hashing.
9. Runner: experiment matrix expansion, dry-run plan with cost estimate, budget guard with hard abort, repetitions, teardown. Providers: `mock`, `local`, `aws_ec2`.
10. Reports: leaderboard (md / HTML / CSV), `bench compare`, `bench reproduce`, competitiveness view and margin flags.
11. Quality: pinned eval subsets, gate (paired non-inferiority with CIs), logprob divergence (KL, top-1 agreement), sanity checks; test proving the gate blocks a broken config.
12. AWS provider + TTL reaper + Terraform; wrappers for `vllm bench serve` and `sglang.bench_serving`.
13. Public results page + waitlist form.
14. **Stop and ask** for the AWS account, HF token and GPU quota, then run the first leaderboards for Qwen3-8B (vLLM vs SGLang, 1 GPU type) and Llama 3.3 70B (one TP config).

## Postgres schema

All money is `BIGINT` micro-dollars. Timestamps are `timestamptz`.

### Phase 0 (Benchmark Lab) — being built now

```sql
bench_experiments (
  id uuid PRIMARY KEY, name text, spec jsonb, spec_hash text,
  git_sha text, git_dirty bool, status text,           -- planned|running|completed|aborted|failed
  budget_micros bigint, spent_micros bigint DEFAULT 0, abort_reason text,
  created_at timestamptz, finished_at timestamptz)

bench_runs (                                           -- one load point x one repetition
  id uuid PRIMARY KEY, experiment_id uuid REFERENCES bench_experiments,
  cell_key text, config_hash text, workload text, load_mode text,  -- open_loop|closed_loop
  load_value double precision, repetition int, status text,
  provenance jsonb,                                    -- git sha, engine+version, image digest, CUDA/driver,
                                                       -- model revision, GPU, cloud, region, dataset+license, ...
  summary jsonb,                                       -- percentiles, throughput, SLO attainment, server metrics
  requests_uri text,                                   -- Parquet with per-request rows
  started_at timestamptz, finished_at timestamptz)

bench_cold_starts (id uuid, experiment_id uuid, resource_id text, kind text,   -- cold|warm
  stages jsonb, total_s double precision, created_at timestamptz)

bench_eval_runs (id uuid, experiment_id uuid, config_hash text, task text, task_version text,
  n int, score double precision, ci_low double precision, ci_high double precision,
  provenance jsonb, samples_uri text, created_at timestamptz)

bench_gate_decisions (id uuid, experiment_id uuid, baseline_config_hash text,
  candidate_config_hash text, decision text,           -- pass|fail|inconclusive
  details jsonb, created_at timestamptz)

bench_resources (id uuid, provider text, resource_type text, resource_id text, region text,
  experiment_id uuid, tags jsonb, created_at timestamptz, ttl_at timestamptz,
  terminated_at timestamptz, terminated_by text)       -- runner|reaper|self-ttl

bench_spend (id uuid, experiment_id uuid, resource_id text, amount_micros bigint,
  basis jsonb, recorded_at timestamptz)                -- price used, seconds, market (spot/on-demand)

waitlist_signups (id uuid, email citext UNIQUE, source text, created_at timestamptz)
```

### Phase 1 (platform) — accepted 2026-10-08

How Phase 1 serves from RunPod (control plane, pod security, replicas, costs, milestones; draft for approval): [phase1-runpod-plan.md](phase1-runpod-plan.md).

Billing and ledger design are expensive to reverse; this draft was reviewed and accepted at the start of Phase 1.

Built as SQL migrations in `services/platform_common` (2026-11-01). Additions to the draft (uuid Auth.js ids, `users.role`, `orgs.status` `pending_approval`/`rejected` for manual signup approval with the $5 credit posted only on approval, limit overrides, `usage_events.ledger_transaction_id`) are listed in [phase1-contracts.md](phase1-contracts.md#3-postgres).

```sql
-- Auth.js Postgres adapter tables: users, accounts, sessions, verification_token
orgs (id uuid PK, name text, status text,          -- active|suspended
  suspended_at timestamptz, suspended_reason text, retention_days int DEFAULT 0, created_at timestamptz)
org_members (org_id uuid, user_id uuid, role text, PRIMARY KEY (org_id, user_id))   -- owner|admin|member
api_keys (id uuid PK, org_id uuid, created_by uuid, name text,
  prefix text UNIQUE, key_hash bytea UNIQUE,       -- SHA-256 of the full key; plaintext shown once
  scopes text[], spend_limit_micros bigint, rpm_limit int, tpm_limit int,
  created_at timestamptz, last_used_at timestamptz, revoked_at timestamptz)
usage_events (id uuid PK,                          -- request id = idempotency key
  org_id uuid, api_key_id uuid, model_id text, price_version text, cloud text, region text,
  prompt_tokens int, completion_tokens int, cached_prompt_tokens int,
  latency_ms int, ttft_ms int, status text,        -- ok|aborted|error
  cost_micros bigint, created_at timestamptz)      -- partitioned by month
ledger_accounts (id uuid PK, org_id uuid NULL, kind text)   -- org_credit|revenue|stripe_clearing|promo_expense
ledger_transactions (id uuid PK, kind text,        -- purchase|usage|refund|promo|adjustment
  idempotency_key text UNIQUE, org_id uuid, external_ref text, memo text, created_at timestamptz)
ledger_entries (id bigserial PK, transaction_id uuid, account_id uuid, amount_micros bigint)
  -- deferred constraint trigger: entries of each transaction sum to zero; table is append-only
stripe_events (id text PK, type text, payload jsonb, received_at timestamptz, processed_at timestamptz)
auto_recharge (org_id uuid PK, enabled bool, threshold_micros bigint, amount_micros bigint)
admin_audit_log (id bigserial PK, actor_user_id uuid, action text, target_type text,
  target_id text, details jsonb, created_at timestamptz)   -- UPDATE/DELETE revoked + trigger
```

Usage debits would post to the ledger in per-org batches (one transaction per org per minute referencing the covered `usage_events`) rather than one transaction per request. Balance = sum of `org_credit` entries, cached in Redis and reconciled every minute.

## Model registry schema (`config/models.yaml`)

Enforced by `loom_bench.registry` (Pydantic). Adding a model is a YAML change.

```yaml
models:
  - id: qwen3-8b                    # public API id
    display_name: Qwen3 8B
    hf:
      repo: Qwen/Qwen3-8B
      revision: <40-char commit sha>  # required, pinned
      license: apache-2.0
      gated: false                    # false | auto | manual
      size_bytes: 16381516776
      quant_method: null              # checkpoint format, from config.json quantization_config:
                                      # fp8|compressed-tensors|awq|gptq|modelopt; null = BF16/FP16
      trust_remote_code: false        # true requires trust_remote_code_review {reviewer, date, notes}
    engine:
      name: vllm                      # vllm | sglang
      version: "x.y.z"
      image: vllm/vllm-openai@sha256:<digest>   # digest required
      args: {}                        # engine-specific flags (prefix caching, max seqs, ...);
                                      # flags set from fields here (quantization, tp, ...) are refused
      chat_template_kwargs: {}        # sent with chat requests in benchmarks and evals
    hardware:
      gpu: L40S
      gpus_per_replica: 1             # must equal tp * pp
      nodes_per_replica: 1            # >1 reserved for LeaderWorkerSet / KubeRay (not built yet)
      instance_types: {aws: g6e.xlarge}
    parallelism: {tp: 1, pp: 1, ep: 1}
    max_context: 32768
    quantization: none                # serving precision: none|fp8|awq|gptq|w4a16|w8a8|fp4|nvfp4
    kv_cache_dtype: auto
    pricing:                          # integer micro-dollars per 1M tokens
      input_per_mtok: 0
      output_per_mtok: 0
      cached_input_per_mtok: 0        # must be <= input
    scaling: {min_replicas: 0, max_replicas: 1}
    clouds: [aws]
    capabilities: {tools: true, json_schema: true, vision: false, reasoning: true}
    routing_tier: 1
    status: preview                   # enabled|preview|disabled
```

`hf.quant_method` describes the checkpoint; `quantization` is the precision served.
Allowed pairs (`registry.CHECKPOINT_PRECISIONS`) and the engine flag they render
(`engines.quantization_flag`, same for vLLM and SGLang):

| `hf.quant_method` | `quantization` | `--quantization` |
|---|---|---|
| null | none | none |
| null | fp8 | `fp8` (quantized on load) |
| fp8 | fp8 | none |
| compressed-tensors | fp8, w8a8, w4a16, nvfp4 | none |
| awq | awq | none |
| gptq | gptq | none |
| modelopt | fp8, nvfp4 | none |

A pre-quantized checkpoint names its method in `config.json`, which the engine reads;
passing a different `--quantization` makes it refuse to start. Any other pair is rejected
when the registry loads.

## Open questions

Asked now:
- ~~Provisioning approach~~ → EC2 spot + Docker; secondary for GPU benches since the AWS GPU spot quota came back 0 (RunPod Secure Cloud on-demand is the primary; a quota increase is pending with AWS).
- ~~License~~ → Apache-2.0.

Needed later (will stop and ask when reached):
1. ~~AWS account access and GPU spot quota~~ → account access is set up and `infra/aws/bench` is applied; the GPU spot quota is 0, so GPU benches move to RunPod (see Decisions).
2. ~~Hugging Face token with the Llama 3.3 license accepted~~ → done. On AWS it is in Secrets Manager (`loom/hf-token`); on RunPod it is a RunPod secret ([security.md](security.md#runpod-pods-runpod)). Never in the repo.
3. Waitlist backend for the public results page: a form service (Formspree / Buttondown) or a small AWS Lambda writing to Postgres.
4. ~~Phase 1: confirm gateway language, ledger design and Stripe account before building~~ → confirmed 2026-10-08 (see Decisions).
5. ~~Approval to build the RunPod provider~~ → approved and built (2026-10-06).

Later (RunPod hardening and follow-ups):
- Scheduled RunPod reaper: built (2026-10-10) as its own Lambda, `loom-bench-runpod-reaper` (`infra/aws/bench/runpod_reaper.tf`), with its RunPod key in Secrets Manager; set up by [aws-setup.md, step 8](aws-setup.md#8-turn-on-the-runpod-reaper). It is live (`runpod_reaper_dry_run = false`) and has run every 15 minutes since 2026-10-30, but it failed every run from about 2026-11-15, when RunPod retired `rest.runpod.io`, and nothing noticed: until it works again, the backstops are the in-pod TTL watchdog and a manual `bench reap`, and a pod stuck before its container starts has no watchdog. The v2 migration (2026-12-03, [runpod-v2-migration-spec.md](runpod-v2-migration-spec.md)) moves it to `/v2` and adds three bench alarms that mail `ops_email`: `loom-bench-runpod-reaper-errors` (two failed runs within 45 minutes), `loom-bench-runpod-reaper-not-running` (no run for about an hour) and `loom-bench-runpod-reaper-queued-pod` (a Loom-named queued pod found, once).
- Codify the `loom-runpod-bench` IAM user (created with the CLI) in Terraform.
- Run the engine as a non-root user in the pod; today it runs as root and can read the HF token and the pod-scoped key ([security.md](security.md#runpod-pods-runpod)).
- Before every paid sweep: the RunPod smoke (`runpod-smoke`, about $1) runs every code
  path of the Qwen sweep at minimal scale, and CI's `pod-client-env` job rebuilds the
  pods' client environment and runs every eval task offline. The first 8B sweep
  (058128e9, $3.39) failed on an lm-eval extra the old vLLM-only smoke never touched.
- Optionally pin both pods of a vLLM vs SGLang comparison to one datacenter (`provider.data_center_ids`); today RunPod chooses and the datacenter is recorded per run.
- The AWS GPU spot quota increase is pending with AWS; when granted, the `aws_ec2` specs can run as well.
- Keep watch on GPU provider and inference-API announcements (RunPod, AWS, competitors) that change our costs, prices or Phase 3 plans, and note each relevant one here. First: RunPod Batch Inference went GA on 2026-10-28 ([post](https://www.runpod.io/blog/batch-inference-is-now-generally-available-on-runpod), [docs](https://docs.runpod.io/serverless/batch-jobs)). It is Serverless only (we use Pods), best-effort within 24 h, 20-30% off the Serverless per-second rate (20% on H100), RunPod's own API rather than OpenAI `/v1/batches`, and 5,000 requests per batch / 50k a day by default. No change now; when Phase 3's Batch API is designed, price it against filling our own idle Pod capacity at current Serverless rates.
