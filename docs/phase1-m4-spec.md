# Phase 1 M4: serving smoke on RunPod (spec)

Status: draft, 2026-12-01. The user's decisions on §9's questions were recorded 2026-12-01
and §1-§8 follow them (cap $35, raised from $25 the same day; C19 on both models, C3 with
a throwaway pod-CA certificate, abort billing by what the gateway received, the FP8 smoke
before the 70B; §9 keeps the questions and the answers). Built so far, on `main`: P2-P4
(§2); the Terraform prerequisites (P6, P7, P9's lease writer, P10's site keys, P11's
switch; PR #34) and the deploy side of P6-P10 with the serving modes and P8's bundle (PR
#36); P15, abort billing (PR #35); the $35 cap in CLAUDE.md and the serving files'
`monthly_cap_usd` 32.5 (PR #37); P12's `loom-deploy acceptance --driver m4` and the Lab
CSVs in the image, and P13's `loom-m4-requests` (PR #38). With PR #39 (branch
`m4-driver`): P12's driver, `loom-m4-acceptance` (§7), and its local rehearsal on the dev
stack (`rehearse --local`, passed 2026-12-01; CI's `acceptance` job runs it after M2's).
Done since: P1 (M3 Stage B; every item passed by 2026-12-03, B22 keep,
[phase1-m3-acceptance.md](phase1-m3-acceptance.md)), P5 (the serving account: funded with
$50 by the user, 2026-12-04, §9 Q8; auto-pay and auto-reload off, confirmed by the user
2026-12-04), P16 (the RunPod REST v2 migration, added 2026-12-03: merged as PR #53,
verified by the four paid smokes of 2026-12-04 together (no clean pass), both reapers'
dry-run invokes passed on `/v2`). The M4 release is `main` 076e3db, the merge of PR #67,
with PRs #61-#67 (P16). Not done: the `images` dispatch that builds 076e3db and the apply,
both under P14's yes; the box rehearsal (§3 step 1), the FP8 smoke (§3 step 3) and both
sessions. M4 runs after
M3 Stage B, from the AWS box (order decided 2026-12-01, [PLAN.md](PLAN.md), "Remaining
Phase 1 order"). Background: [phase1-runpod-plan.md](phase1-runpod-plan.md) §3-§11 and
§13 (row M4), [phase1-m3-spec.md](phase1-m3-spec.md) (the box, secrets, deploy, alarms),
[m4-local-gateway-check.md](m4-local-gateway-check.md) (what M4 needs wherever it runs),
[m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md), and "What M4 must check on a real
pod" in [services/poolmgr/README.md](../services/poolmgr/README.md).

## 1. Goal and scope

M4 is the first time the pool manager runs real pods. It proves, on one pod at a time:
one Qwen3-8B pod (1x L40S), then one Llama 3.3 70B FP8 pod (2x H100 SXM, TP=2), each
served through the real gateway on the M3 box. Plan §13, row M4:

- the mTLS path works, and the pod refuses a request without our client certificate and
  a request from another IP;
- usage equals the engine's tokens exactly, including a client abort and a pod
  terminated mid-stream;
- cold start, gateway-to-pod RTT and GPU metrics are recorded;
- a load test through the gateway at the Lab's goodput reports TTFT and tokens/s within
  the Lab's intervals plus the RTT;
- the engine log holds no prompt text, and teardown is verified.

It also runs the pod checks M2 left to M4 (README items 1-6), re-measures the gateway's
p50 added overhead against a real pod, and runs one pod CA rollover against each model's
pod (C19, §9 Q5).

"Exactly" on a client abort is §9 Q4's rule: a stream that ends early is billed what the
gateway received from the engine, and the gateway never stops reading the engine while
the client lags, so what stays unbilled is bounded by the network and the engine's abort
latency, not by how the client reads (C5 measures it against a 0.5 s budget).

Non-goals: always-on serving, more than one replica, autoscaling, network volumes, live
Stripe, outside users (signups stay admin-approved, so the test tenant has the pods to
itself), dashboards (M5), both models up together (M5's window), and a forced setup
failure on a paid pod (README item 4's `loom_terminate setup_failed`, `serve_start.sh:125`:
a natural one is recorded if it happens).

## 2. Prerequisites

None of these is in `main` today unless marked done. Each paid step refuses to start until
all of them hold (C0 checks the ones it can see).

| # | Prerequisite | Where it is tracked |
|---|---|---|
| P1 | M3 Stage B done: the box up on a release of `main`, B1-B26 passed | Done (2026-12-03); [phase1-m3-acceptance.md](phase1-m3-acceptance.md), Stage B table |
| P2 | M4-1, the pod CA rollover | Done (PR #27); plan §13, "M4 prerequisites from M3" |
| P3 | `openssh-client` in the poolmgr image (`OpenSshExec` runs `ssh`, `cli.py:209`) | Done (PR #30; `services/poolmgr/Dockerfile:17`) |
| P4 | The gateway-to-pod RTT metric in the gateway's Prometheus endpoint | Done (PR #31; `loom_gateway_upstream_rtt_seconds`, `loom_gateway/metrics.py:129-130`) |
| P5 | The RunPod serving account (the user creates it), funded to at most $50 and at least the session's plan (the driver's `plan` estimate, §7, so RunPod does not stop the pods mid-session), with auto-pay and auto-reload off. The user's decision of 2026-12-04 (§9 Q8; the account held $50 then): the balance is a backstop, not the bound on M4's spend. The bounds are M4's open cap (§3: $35 − M4-to-date, less $1.25, the FP8 smoke's cap, for each smoke run still allowed; so $32.50 before the first session, which holds out the smoke and one retry), the spend guard (`monthly_cap_usd` 32.5) and `plan` (§6, "Bounds"). Until 2026-12-04 P5 asked for a balance of at most M4's open cap, so that the balance was the last hard bound (m4-local-gateway-check.md, change 4); §6, "Lost manager", says what the change costs. No top-up during M4: the account gets no money after its $50 funding of 2026-12-04 without the user's yes, so that $50 bounds the serving spend of all of M4, not of each session (C0's MANUAL half asks, `no_top_up`). The smoke is paid from the bench account and never lowers this balance. Two API keys: the reaper's (`serving-runpod-key`) and the manager's | Done (2026-12-04); user; plan decision 2026-10-31; cap $35, §6; balance up to $50, §9 Q8 |
| P6 | The manager's RunPod key on the box. The instance role is denied `serving-runpod-key` (`iam.tf:75-78`, `secrets.tf:43-57`), so the manager gets its own secret container (`poolmgr-runpod-key`, instance role read only), rendered into `poolmgr.env` as `RUNPOD_API_KEY`. Plan §10 already says the manager's key is readable only by the instance role | This spec; Terraform and `loom-deploy` |
| P7 | The manager's SSH key as a secret (`poolmgr-ssh`, generated by `secrets init`, rendered 0400) and `LOOM_POOLMGR_SSH_KEY`. The manager refuses to start on the box without it (`settings.py:158-163`); the key must also survive restarts so adoption can reach running pods | This spec; `secrets.tf`, `deploy.py` |
| P8 | The pinned pod proxy bundle in the release: the `images` workflow builds it (`loom-podproxy-bundle`), its sha256 matches `config/serving-artifacts.lock`, `LOOM_POOLMGR_PROXY_BUNDLE` points at it (required with provider runpod, `settings.py:122-126`) | This spec; `images.yml`, `compose.prod.yml` |
| P9 | Lease records from the poolmgr container. IMDS hop limit 1 cuts it off from the instance role (`phase1-m3-spec.md` §5.6). Route (b), chosen 2026-12-01 (§9 Q2): a narrow IAM user (`s3:PutObject`, `GetObject`, `DeleteObject` on `serving/leases/*` only, `ListBucket` on that prefix), its access key created by the operator and stored in its own Secrets Manager container `poolmgr-lease-writer` (+$0.40 a month) like the SES SMTP user, rendered 0400 into the poolmgr's secrets with `AWS_SHARED_CREDENTIALS_FILE` pointing at it. The hop limit stays 1. The instance role had M3's put, get and delete on `serving/leases/*`, unused after (b); the user removed them (2026-12-01; `iam.tf:97-99`, `phase1-m3-spec.md` §5.2, §5.6, A6's test pins their absence), so a lease check on the box host now fails with `AccessDenied`; C0 runs the check from the poolmgr container and first proves the caller is the lease writer (`infra/aws/platform/README.md`, "Live check") | This spec; Terraform (`iam.tf`, `secrets.tf`) and `deploy.py` |
| P10 | **Serving modes.** `compose.prod.yml` hard-codes the mock backend today (`LOOM_POOLMGR_MOCK_BACKEND`, `LOOM_POOLMGR_LOCAL_HOST`, `LOOM_POOLMGR_ALLOW_CIDRS`, `compose.prod.yml:146,159-160`) and mounts `./serving.m3.yaml` into the gateway and poolmgr (`:93,162`). M4 adds a mode chosen per apply (`loom-deploy apply --serving m3\|m4-8b\|m4-70b`, recorded in `release.json`) that sets the serving file and the env set together through `compose.env`: `m3` = `serving.m3.yaml` plus the three mock variables (the M3 state, also the rehearsal and the resting mode after M4); `m4-*` = the M4 file (§3), no mock variables, `LOOM_POOLMGR_LEASE_BUCKET`, and the EIP rendered into `gateway_egress_cidrs`. The manager refuses provider local outside dev without the mock flag (`settings.py:166-168`) and refuses the flag with provider runpod (`settings.py:129-134`), so a mismatched pair does not start. Also `LOOM_CLOUD=runpod` on the gateway in `m4-*` (`loom_gateway/settings.py:25` defaults to `local`, and usage events carry it). Two new keys in `/loom/platform/site` (`site.tf:11-19` has neither): `elastic_ip` (output `elastic_ip`, `outputs.tf:16`) and `lease_bucket` | This spec; `compose.prod.yml`, `deploy.py`, `site.tf` |
| P11 | The serving reaper live: `LOOM_RUNPOD_REAPER_DRY_RUN` follows a variable instead of the hard-coded `"true"` (`reaper_serving.tf:41`), `serving_reaper_enabled = true` (schedule, and P1a/P1b actions, `alarms.tf:37,55`). The operator puts the reaper's key into `loom/platform/serving-runpod-key`. `LOOM_RUNPOD_REAPER_PREFIX` stays at its default: the serving rule matches `loom-serve-` whatever the prefix (`runpod_reaper_lambda.py`, the module docstring and `SERVING_PREFIX`/`SERVING_NAME_RE`); the stale note at `reaper_serving.tf:5-6` is fixed in the same change. A hard gate before the 70B session (§6, "Lost manager") | This spec; Terraform |
| P12 | `loom-m4-acceptance` (§7); an open-loop mode for the load generator; the Lab CSVs (`reports/8b-config-sweep-v1/leaderboard.csv`, `reports/70b-h100-v2/leaderboard.csv`, `docs/img/data/70b-h100-9f0853d7-load-sweep.csv`) copied into the devstack image (`services/devstack/Dockerfile:34-40` copies neither `reports/` nor `docs/`); and `loom-deploy acceptance --driver m4`, which today hard-codes `loom-m3-acceptance` and its m3-only options and host check (`--p4-release`, `--domain`, `--release`, `--webhook-secret-file`, m3-p; `deploy.py:1968-2011`). The m4 path takes its own arguments, writes `m4-<phase>.json`, skips m3-p, and starts the container detached (§7). C3's signing tool (§4, C3), run in the poolmgr container | This spec; PR #38 (branch `m4-acceptance-plumbing`): `--driver m4` (`deploy.py` `cmd_acceptance_m4`: passes `--json`, `--release`, `--domain` and `--elastic-ip`, copies `release.json` into the acceptance directory, an `--only` run's report is `m4-<phase>-only-<items>.json` and an earlier report is moved aside; `docker stop` waits 12 min, `stop_grace_period` in `compose.prod.yml`) and the Lab CSVs at their repository paths under `/app` (`LOOM_M4_LAB_DIR`, the driver's `--lab-root` default; `loom_devstack/m4_lab.py`) |
| P13 | The prepared request sets: built off the box (the `images` workflow, which has the network) from the `chat-sharegpt` dataset (673 MB, pinned sha256) and `fixed-1k-1k` with both tokenizers at their registry revisions, each set a few MB with its own sha256, uploaded with the release and placed by `loom-deploy apply` under `/var/lib/loom/acceptance/requests/` (already mounted into `acceptance`, `compose.prod.yml:269`). The bench's ShareGPT reader `json.load`s the whole file (`sharegpt.py:36`), several GB of RAM on a 4 GiB box shared with every service, so the dataset never goes on the box | Branch `m4-acceptance-plumbing`: `loom-m4-requests` (`loom_devstack/m4_requests.py`; the Lab's seeds, arrivals and bodies; refuses a seed or workload profile hash other than the Lab's), the `images` step "Acceptance request sets", the manifest's `acceptance_requests`, placed by a full apply. Files: `chat-sharegpt-8b.jsonl`, `fixed-1k-1k-70b.jsonl`, `sets.json` (provenance) and `manifest.json` (`{file name: sha256}` of the others) |
| P14 | The user's yes for the Terraform apply (P6, P7, P9's IAM user and `poolmgr-lease-writer`, P10's site keys, P11) and the `images` dispatch that builds the M4 release (CLAUDE.md: never without a yes). **Given 2026-12-01** (§9 Q1): one yes covers that apply and that dispatch; the reaper and P1 alarms stay live after M4. Any further apply or dispatch (a fix found in a session) asks again | §9 Q1 |
| P15 | Abort billing by what the gateway received (§9 Q4): the gateway reads a stream's upstream independently of the client into a per-stream backlog of at most `LOOM_STREAM_BACKLOG_BYTES` (256 KiB); a stream whose backlog would overflow while the upstream is open is cut (`client_too_slow`); every end other than the client receiving `[DONE]` settles `aborted` for the prompt plus, per choice, the highest running count received (the engine's final usage when it was received), and closes the upstream at once. Metrics `loom_gateway_stream_aborts_total{reason}` and `loom_gateway_unforwarded_completion_tokens_total`. Contracts §9's "Per-chunk usage" sentence (`phase1-contracts.md:1059-1064`), `loom_platform`, the gateway, their tests and M1's abort checks (`acceptance.py:1076-1091`, and the slow reader, part 1b, `acceptance.py:1175-1328`) change together | Branch `m4-abort-billing` |
| P16 | The RunPod REST v2 migration merged (`rest.runpod.io` is gone, so every v1 REST call fails; spec [runpod-v2-migration-spec.md](runpod-v2-migration-spec.md)), and dry-run invokes of both reapers pass on `/v2` (its §9 step 4). The M4 release is `main` 076e3db (the merge of PR #67), not the migration's merge commit 137a509. It contains the v2 smoke's fixes #61-#64 (migration spec §9 step 7; #63, the pool manager's stall guards and start deadline, and #64, the download restart, change the pool manager M4 runs, its §9 step 10); the serving balance rule (P5) and the driver's reaper-tail rule (`REAPER_TAIL_S`, §3), PR #65 (d533327); the fakes checked against real, redacted v2 pod JSON, PR #66 (9339357); and the weight download's too-slow check, PR #67 (§9 Q9): `serve_engine.sh` fails a download whose bytes left, at its measured rate, need more than 5/4 of the time to its deadline less 60 s, after one restart on the other transport, with the measured and needed rates, instead of at the deadline (a ~6 MB/s host about 8 min in), and the FP8 smoke is pinned to US datacenters with a 30 MB/s download floor. The `images` dispatch (P14; not run as of 2026-12-04) builds `main` while it is still 076e3db, so a later `main` commit, a docs-only merge included, is not this release; the FP8 smoke runs on 076e3db too (§3 step 3) | Done (PR #53; smokes 2026-12-04); branch `runpod-api-v2`; migration spec §9; PRs #61-#67 |

## 3. Run sequence

**Serving files.** Two committed templates, `deploy/serving.m4-8b.yaml` and
`deploy/serving.m4-70b.yaml`, each listing **one** model. The other model is then
`not_configured` and no wake can start it (`loom_platform/serving.py:186-188`,
`manager.py:1166-1168`); the spend guard alone would admit both. Both files: provider
`runpod`; `gateway_egress_cidrs: ["<Elastic IP>/32"]`, rendered by `loom-deploy` from the
site key (P10), so no IP is committed; `monthly_cap_usd: 32.5`: M4's $35 cap (§6) less
two FP8 smoke caps of $1.25 (step 3, the smoke and at most one retry; `bench plan`'s cap,
`runbook-runpod.md:111`), which run in the bench account where the guard cannot see them
(less in a later month, §6);
`max_price_ratio: 1.05` (the default 1.25 admits a 2x H100 SXM at $9.98/h, `serving.yaml:15`,
listed $7.98 with stock "Low" on 2026-10-08, `bench/prices.yaml`); `max_replacements_per_hour:
1` (the lowest allowed, `serving.py:107` is `PositiveInt`; the manager holds the model at
`crash_loop` after the second failure, `manager.py:1532`); `lease_ttl_s: 1200`;
`bootstrap_timeout_s: 1200`; `idle_stop_s: 600`; `max_replicas: 1`. Why 1200 s: it is above
the slowest 70B cold start estimate (13.5 min, plan §5), a lost manager then costs at most
one 1200 s lease on the 70B instead of an hour, and the guard reserves $2.66 per 70B create
instead of $7.98, so a failed 70B bootstrap still leaves room for one retry
([m4-local-gateway-check.md](m4-local-gateway-check.md), "Why `lease_ttl_s` 1200").
Switching modes is `loom-deploy apply --serving <mode>`, done only after `serving_pods`
shows no live pod.

**Order.**

1. **Rehearsal, free.** The M4 release in mode `m3` (mock backend): `loom-m4-acceptance
   rehearse` runs every step that needs no RunPod (tenant, SDK calls, counters, C5a and
   C5b, open-loop generator at a low rate, report, stop and teardown logic) and records the
   `acceptance` container's peak RSS and the box's free memory. It covers the driver and
   the control-plane paths on the same commit. C5a and C5b run as in §4: through the public
   URL (Docker's NAT, Caddy and both TCP legs, the path the paid runs use), the same request
   (the mock honours `min_tokens` and streams `top_logprobs` up to 20,
   `bench/src/loom_bench/mock/server.py:96,116,623`) and the same `SO_RCVBUF`. For C5b it
   records whether `client_too_slow` fired and the stream bytes the gateway had received
   when it cut (its `stream cut: client too slow` log line, `received_bytes`, contracts §9
   "Stream reading"), which is what the downstream buffers plus the 256 KiB backlog held;
   the completion tokens billed at the cut times the driver's mean bytes per content chunk
   over its first 10 is the check on it. **Gate for the paid C5b:** the rehearsal's cut fired, at under
   6 MB (half of the 70B's ~12 MB stream, about 4k tokens at ~1.5 KB each). Otherwise C5b
   is recorded as not run in both sessions (C5a still runs) and the request is re-planned;
   the 70B's C5b also needs the 8B's cut under 6 MB. The rehearsal's own C5b then fails,
   and that failure alone does not block the paid sessions, provided C5b measured the
   outcome (no usage row while it stayed connected, or the cut's bytes); any other failed
   or not-run item does. Only the gateway-to-pod leg differs on
   a real pod, and the gateway reads it whatever the client does, so the bytes at the cut
   carry over. It is not the runbook's paid smoke
   ([runbook-runpod.md](runbook-runpod.md), "Smoke test"): no pod-side path runs. The
   release is built from a clean commit of `main`; C0 refuses a dirty one.
2. **8B session** in mode `m4-8b`. It is the real-pod smoke for the 70B's shared paths
   (venv, users, ports, allowlist, watchdog, metrics names, SIGHUP, the CA rollover); the
   8B itself has no paid smoke.
3. **FP8 smoke, bench account** (§9 Q7), only if every 8B gate passed: `runpod-smoke-fp8`
   (one Secure 1x L40S pod; estimate $0.93, worst case $1.19, cap $1.25,
   `runbook-runpod.md:111`) from the operator's machine with the
   bench's RunPod account, as that runbook's "Smoke test" says: `bench plan` first, then
   `bench run` on the M4 release's commit with a clean git tree. It runs in US
   datacenters only (`provider.data_center_ids`; the user's answer of 2026-12-04, §9 Q9):
   two runs of the 8B `runpod-smoke` on 2026-12-04 (4efc4d31 and 56630e3b, not FP8 smoke
   runs) landed in EU-NL-1, where Hugging Face downloads ran at ~6 MB/s, and this smoke's
   25.8 GB (Qwen3-8B, then the FP8 checkpoint) would take about 72 min there, past its
   65 min TTL. A slow US host is still possible, and the cold start's own deadline (the
   pod's TTL) does not see the FP8 fetch and the jobs after it, so the smoke also sets a
   download floor (`weights_min_bytes_per_s`, 30 MB/s; its plan needs about 25 MB/s to fit
   the TTL): under it the download is restarted once on the other transport, then the run
   fails about 8 min into its download instead of at its TTL, and that run is one of the
   two. A run that never got a pod (it only waited for L40S stock, `capacity_wait_s`,
   about $0) is not one of the smoke's two runs: it is not given to the 70B's C0 as
   `--fp8-smoke` and adds nothing to M4-to-date. It runs the FP8 path the
   70B serves: RedHatAI's FP8-dynamic compressed-tensors checkpoint (made like the 70B's)
   loaded by vLLM v0.30.0 with no `--quantization` flag, and a warm restart onto it
   (`bench/experiments/runpod-smoke-fp8.yaml:1-22`). Pass: the runbook's checks (both
   cells' `engine_started`, `quality` events for both, a `gate` event for `vllm-fp8` with
   a measured divergence, no `quality_failed` or `divergence_failed`). A failed smoke
   stops M4 before the 70B for a re-plan, after which one retry may run (two runs at
   most; §3, stop rules). Each run's cost counts in M4-to-date (§6) though the bench
   account pays it; the 70B's C0 takes the id and cost of every run that got a pod.
   Still not smoked through the manager before the 70B: TP=2 and NCCL (`NCCL_P2P_LEVEL`),
   sm_90 FP8 GEMMs, about
   70 GB of weights on a 120 GB disk against the 1200 s bootstrap timeout (~84-145 MB/s
   needed; a host too slow for it now fails early, §3 stop rules and §9 Q9), and H100 SXM
   stock. Lab run 9f0853d7 ran the first two on 2x H100 SXM through the bench, not the
   manager; the 70B's failed-bootstrap worst case is priced in §6.
4. **70B session** in mode `m4-70b`, only if every 8B gate and the FP8 smoke passed, on the
   same release. C6 is its last step and doubles as the teardown.
5. **Final teardown** (C18), then `loom-deploy apply --serving m3`: the box rests in the
   mock mode, where no request can wake a paid pod, and C18 checks it. Any later real-pod
   serving needs the user's yes or M5's approval. Then the results note
   `docs/phase1-m4-acceptance.md`.

**Steps within a session.** C0 runs first. Then:

- **8B:** wake and cold start (C7); C13, C14; C4 opens its counters, C1, C4 closes them;
  C2; C5; C16; C17; C11; C10 with C3, C8, C9 and C14's renewal overlapped; C19; C12; C6
  (the replacement's cold start is a second C7 sample); C15 last; C18.
- **70B:** wake and cold start (C7); C13, C14; C4 with C1; C2; C5; C16; C17; C11; C10 with
  C3, C8, C9 and C14's renewal; C19; C12; C6 last; C18.

C19 comes after C10 in both sessions: C3's throwaway certificate (§4) is signed by the CA
in use before the rollover, and the load test runs on an unchanged trust set. It comes
before C12, so C12's scan covers its light request loop, and before C6, which ends the
pod.

`--only` refuses a selection that leaves out an item it depends on (C4 needs C1, C15
needs C6, C12 runs after the items whose prompts it looks for). Between steps the driver
sends one short canaried request a minute (paused during C4's and C5's counter windows), so
a pause never reaches `idle_stop_s`.

**Never both models, nothing else on the models.** The serving files enforce one model; C0
also refuses a session while any `serving_pods` row is live, or while any org other than
the test tenant holds an unrevoked API key (the M3 acceptance tenants: the operator revokes
them first). From the switch on, nothing else may call a model: not `loom-m1-acceptance`
or `loom-m3-acceptance` (their m3-0 calls both models and would wake a paid pod), not the
playground.

**Stop rules** (the driver enforces them; the spend guard never stops a running pod, plan §5):

- **M4's open cap** is $35 (M4's cap: the user raised it from $20 on 2026-12-01, $5 for
  C19 on both models and the rest retry headroom, §6) − M4-to-date − $1.25 × r, where
  $1.25 is the FP8 smoke's cap (step 3) and r the smoke runs still allowed: 2 before the
  first (the smoke and one retry), 1 after a failed first run, 0 once a run passed or two
  have run. M4-to-date is every `serving_pods` row's cost since M4's start (the first
  session's first create, recorded in `/var/lib/loom/acceptance/m4-start.json`), not
  month to date (`spend.py:33-36` resets on the 1st), plus the reported cost of every
  FP8 smoke run that got a pod, the failed one too (recorded in the same file by the
  70B's C0; a run that only waited for stock is not one, step 3). Holding
  out the caps of the runs still to come keeps the creates the driver starts, and the
  smoke runs, within $35 (with the per-step rule below, which counts a new pod's reaper
  tail): the bench account pays the smoke, so neither the serving guard nor the serving
  balance sees it. The exceptions are the creates the manager starts on its own, when the
  manager or the box is then lost before the new pod reaches `ssh_online` (§6, "Lost
  manager"): a second create after a failed bootstrap, and a replacement after a ready
  pod is lost mid-session. Example: the 8B session runs under an open cap of $32.50
  and spends s8; the smoke passes at $0.93; before the 70B the open cap is $35 − s8 − $0.93 =
  $34.07 − s8. The serving balance (P5, at most $50 since 2026-12-04, §9 Q8) is not part
  of this arithmetic; C0 checks only that it is at most $50 and covers the session's plan.
- **A second FP8 smoke run** (a retry, after a failed first run and its re-plan, step 3)
  adds its reported cost to M4-to-date like the first, and the 70B's C0 takes both runs.
  Its $1.25 was held out from the start (r = 2), so the 8B session could not spend it:
  with runs costing c1 and c2 (each ≤ $1.25), the open cap before the 70B is
  $35 − s8 − c1 − c2 ≥ $32.50 − s8. Had only one cap been held out ($33.75), the 8B could
  have spent up to $33.75, and a failed run and its retry would then take M4 past $35. A third run is not allowed:
  two failed smoke runs stop M4 before the 70B and go to the user. A run that never got a
  pod (it only waited for stock) is not counted (step 3).
- Before each step: each live pod's `cost_per_hr_micros` × (the step's planned length,
  MANUAL waits included, + `lease_ttl_s`) must fit in M4's open cap (M4-to-date + it ≤
  $35 − $1.25 × r: ≤ $32.50 in the 8B session, ≤ $35 in the 70B session, where r is 0).
  The `lease_ttl_s` term covers a driver or manager that dies mid-step. A step that
  creates a pod (the wake, the 8B's C6 replacement) adds it at the phase's price ceiling
  for at least 2.5 h (`REAPER_TAIL_S`): until its container starts it has no watchdog,
  and a lost manager leaves it to the reaper (§6, "Lost manager"; 2 h, the reaper's
  15-minute schedule and one failed reaper run). So no create the driver starts could be
  taken past $35 by a lost manager: on the 70B ($21.05) none once M4-to-date is above
  $13.95, on the 8B ($2.90) none above $29.60 ($32.10 once r is 0). Otherwise
  `loom-poolmgr stop <model>`, wait for no live pod, report, exit. With the 70B up at the
  ratio's price ($8.42/h) this stops the run at about $32.19 M4-to-date ($35 − 1200 s ×
  $8.42/h), less the step.
- Every exit path (error, SIGINT, SIGTERM, SIGHUP) stops the model and waits for no live
  pod. If `drain_max_s` + 2 × `reconcile_every_s` (630 s) pass without that, the driver
  terminates the pod with `RunpodApi.terminate_pod` from the poolmgr container and reports
  it (the reused `stop_model` waits only 120 s, `acceptance.py:523-532`).
- While waiting for a pod to be ready, the driver polls `serving_pods` every second. On a
  `failed` or `terminated` row for the model it stops warming (`ensure_ready` re-warms
  every 15 s, `acceptance.py:506`), deletes `loom:pool:<model>:wake`
  (`loom_platform/pool.py:35`) and issues `loom-poolmgr stop`. Its timeout is
  `bootstrap_timeout_s`. A failed bootstrap ends the session. **Slow download** (the
  user's answer of 2026-12-04, §9 Q9): when the pod failed because its weights downloaded
  too slowly, too slow, not in time or stalled (the row's failure is serve_engine's
  `weight download too slow`, `weight download not done within the start's Ns` or
  `weight download stalled`, under 64 MiB in 120 s through every restart, as in smoke
  run 3's xet trickle), the session may be re-run at once under the standing approval,
  on a new pod that usually lands on another host. Any other weights failure (a missing
  or refused repo, `not cached`) is not covered: it ends the session for a re-plan or
  goes to the user, as other failed bootstraps do. A stall from a Hugging Face or xet
  outage looks the same on the pod; the limit of two below bounds it. The
  re-run's C0 and the budget rule ("Before each step") still hold: the
  failed pod's cost is in M4-to-date, and the worst case (§6) already prices two failed
  70B bootstraps. After the second such failed bootstrap in M4 (both sessions counted),
  stop and ask the user; the manager's `max_replacements_per_hour: 1` also holds the model
  at `crash_loop` after a second failure within the hour, and only `loom-poolmgr reset`
  clears it. Any other failed 70B bootstrap (a timeout of another kind, `price_too_high`,
  `crash_loop`, any other reason) ends the session for a re-plan, as before. A second
  create that started anyway is reported and counted against the cap. Nothing in the
  driver blocks the re-run: `m4-start.json` keeps M4's start and the smoke runs (the 70B's
  re-run gives the same `--fp8-smoke` pairs, which replace themselves by run id),
  `loom-deploy acceptance --driver m4` moves the failed session's report aside, and C0
  refuses only a live row, a hold or a pod RunPod still lists.
- MANUAL steps in paid sessions wait at most 300 s (`--manual-timeout-s`, 900 in M3,
  `m3_acceptance.py:689`). On timeout the item is recorded as not run and the session goes
  on.
- No capacity costs nothing: the driver waits up to 30 min with the manager's backoff,
  then stops and reports.
- Time boxes from the first create: 8B 120 min, 70B 100 min (§6; the 70B's grew from 80
  min for C19 and C5b). At the box the driver stops the model, whatever is left.

## 4. Acceptance items

Box items run from the `acceptance` container through `loom-deploy acceptance` (§7). "Per
model" items run in both sessions. Every item writes its numbers to the JSON report.

| ID | Check | How | Pass | Recorded |
|---|---|---|---|---|
| C0 | Preflight | Driver, before each session | Release is a clean commit of `main`; the mode and the serving file agree (P10) and the file is as §3 with provider runpod and `[<EIP>/32]`; no mock-backend flag; P3-P13 and P15 present; the rehearsal's report for this release exists, from the box through the public URL, every item passed except a C5b whose measured cut did not come under 6 MB, and C5b is switched off for the session unless its C5b gate passed (§3 step 1; before the 70B, the 8B's C5b too); the request sets match their sha256; RunPod `list_pods()` empty; `loom-poolmgr status` shows no holds; no other org holds an unrevoked key; the budget rule (§3) holds; `monthly_cap_usd` ≤ 32.5 − M4's `serving_pods` spend in earlier UTC months (the guard cannot see that, nor the FP8 smoke runs, §6). From the poolmgr container, the lease writer check (`infra/aws/platform/README.md`, "M4", "Live check"): STS `GetCallerIdentity` is the IAM user `loom-poolmgr-lease-writer`, and a put, a list of the prefix showing it, a get, a delete and a second delete of `serving/leases/m4-check` succeed (each failure reported as its error code only). C3's CSR (`--c3-csr`) parses, its self-signature verifies and its key is EC P-256. Before the 70B: `--fp8-smoke <run id> --fp8-smoke-usd <usd>` given once per smoke run that got a pod, the failed one too (refused without; at most two; a run that only waited for stock is not given, §3 step 3), each recorded in `m4-start.json` and added to M4-to-date. **Manual:** the operator confirms that CLAUDE.md's standing approval on `main` (`CLAUDE.md:62`) gives M4 a $35 cap (the user's change of 2026-12-01, §6; refused otherwise), and the RunPod serving balance ≤ $50 (P5's backstop, the user's decision of 2026-12-04, §9 Q8) and ≥ the session's plan (`plan`'s estimate, §7) with auto-pay and auto-reload off and no top-up since the $50 funding (P5; refused otherwise) and, before the 70B, that P11 is live and the FP8 smoke passed on the release's commit (§3 step 3) | Release sha, M4-to-date, balance, free memory, each FP8 smoke run's id and cost, the lease writer as the ARN's resource part (`user/loom-poolmgr-lease-writer`; never the ARN, which holds the account id) |
| C1 | mTLS path through the real gateway, per model | Wake with one request (503 `model_unavailable` + `Retry-After`), wait until ready, then the SDK's four calls (chat and completions, streamed and not) through `https://api.<domain>/v1` | All 200. Pool hash URL is `https://<public_ip>:<mapped 8443>` and `server_name` = pod id, equal to the `serving_pods` row. A TLS connection from the poolmgr container with SNI = pod id sees a certificate whose SAN is the pod id; one expecting another name fails. The proxy logs no peer for accepted connections (`proxy.py:240,262,266` are its only peer lines), so the source address is proven by C2's log lines (the proxy sees the EIP), C13's `allow` file (exactly `<EIP>/32`) and these calls passing that allowlist | Pod id, data center, URL |
| C2 | Refused without our client certificate, per model | From the poolmgr container (the EIP passes the allowlist): TLS with no client certificate; with a certificate from a throwaway CA; with a valid client certificate but no `X-Loom-Pod-Token`. The first two send an HTTP request after the handshake and read until EOF or the alert (TLS 1.3 checks the client certificate after the client's Finished) | No HTTP response in the first two, and the proxy log has `TLS handshake with <EIP> failed` (WARNING, `proxy.py:266`) for each, not the DEBUG close (`:262`); the third gets 403 (`proxy.py:374`) | Log lines (counts only) |
| C3 | Refused from another IP with a valid client certificate, per model (§9 Q6) | **Manual**, overlapped with C10 so it costs no extra pod time; design below the table. Before the session, on the laptop: `loom-m4-acceptance --external --c3-prepare` prints the laptop's public IPv4, makes a fresh EC P-256 key (mode 0600 in `--c3-dir`, never printed) and prints a CSR for it as one base64 line. The operator starts the box run with `--other-ip <ip> --c3-csr <base64>` (no TTY: `compose run -T`, `deploy.py:1995`). At C3 the driver has the poolmgr container sign the CSR with the pod CA (valid 15 min) and prints the certificate as one base64 line, its serial and validity, the pod's `<ip>:<port>` and pod id (never the pool hash: it holds the token). On the laptop: `loom-m4-acceptance --external --c3-dir <dir> --pod <ip>:<port> --server-name <pod id> --client-cert <base64>` checks the certificate, opens TLS 1.3 to the pod with that certificate and key (an HTTP request follows if a handshake completes), then deletes the key and certificate whatever the result; the box run polls the proxy log | Laptop: TCP connects, zero bytes back, no ServerHello. Pod log: `refused connection from <laptop IP>: source address not allowed` (`proxy.py:238-240`) inside the probe window, and no `TLS handshake with <laptop IP>` line. Match the laptop's IP: scanners leave refused lines too. The certificate was valid at the probe: the box's check that it chains to the `pod-ca` in use (one of the CAs a pod's `ca.crt` trusts, `proxy.py:143-146`) passed, the laptop's check that it holds the laptop key's public key passed, and the probe time lies within its notBefore-notAfter. The laptop's key file is gone after the probe | Laptop IP, log line time, certificate serial, notBefore, notAfter, probe time, key deleted |
| C4 | Usage equals engine tokens, completed requests, per model | Read `vllm:prompt_tokens_total` and `vllm:generation_tokens_total` through the proxy before and after C1's calls (from the poolmgr container); `wait_posted`. One prompt of at least 64 tokens (vLLM caches whole 16-token blocks) is sent twice, the second non-streamed | Sum of `usage_events` prompt and completion tokens equals each counter delta exactly; no other org's usage in the window. Every streamed chunk carries usage (vLLM 0.30.0 honours `continuous_usage_stats`, plan §8). The repeated prompt's `usage.prompt_tokens_details.cached_tokens` > 0, equals `usage_events.cached_prompt_tokens`, and its cost uses the cached input price (plan §9) | Both deltas, cached tokens |
| C5 | Usage on a client abort, per model, two cases (§9 Q4; P15) | Through the public URL. `R = n × ceil(0.5 s / TPOT) + 1`, TPOT being the driver's mean inter-chunk time over the request's first 10 content chunks, floored at 1 ms (M1's `residual_bound`, `acceptance.py:671-675`; the 0.5 s covers the RunPod-to-AWS RTT plus vLLM's abort). Each case waits for the usage row, the replica's `vllm:num_requests_running` = 0 and the gateway metrics. **C5a, prompt hang-up:** M1 item a part 1a (`acceptance.py:1046-1108`), `min_tokens` 100, `max_tokens` 400; hang up after 10 content chunks. **C5b, slow reader:** M1 item a part 1b's case (`acceptance.py:1175-1328`, which streams 8 choices on the mock) on part 1a's request with one choice, with `min_tokens` = `max_tokens` = 8000 and `top_logprobs` 20 (about 12 MB of stream at ~1.5 KB per token; it must exceed the downstream buffers, Docker's NAT, Caddy and the kernel's autotuned socket buffers of a few MB each, plus the 256 KiB backlog, which nothing proves before the rehearsal: the paid C5b runs only after the rehearsal's cut came under 6 MB, §3 step 1); the driver's socket has `SO_RCVBUF` 4096; it reads 10 content chunks, then stops reading and stays connected, keeping the response's event iterator referenced until the row is in (a dropped iterator is closed, which closes the connection: a hang-up, `client_gone`, as in part 1b's first CI run, `acceptance.py:1223-1227`) | **C5a:** row `aborted`; prompt tokens = prompt delta; client saw ≤ billed completion tokens ≤ generation delta; generation delta − billed ≤ R. **C5b:** the usage row is written while the driver is still connected (the cut); `loom_gateway_stream_aborts_total{reason="client_too_slow"}` +1; row `aborted`; prompt tokens = prompt delta; billed ≥ client saw; generation delta − billed ≤ R; `loom_gateway_unforwarded_completion_tokens_total` > 0. Prompt delta = prompt tokens holds for one choice only: the engine counts the prompt once per sequence (vLLM fans `n` out into child requests; the mock likewise, `sim.py:367`) and billing once, so a case with n choices checks prompt delta = n × billed prompt tokens, as M1's 8-choice part 1b does (`engine_prompt_tokens`, `acceptance.py:678-685`) | Both cases: client count, billed, engine delta, residual (engine delta − billed), unforwarded tokens, TPOT. C5b: bytes received at the cut (the gateway's `stream cut: client too slow` log line, `received_bytes`, contracts §9 "Stream reading"; billed × mean chunk bytes as a check), against the rehearsal's |
| C6 | Exact usage when the pod is terminated mid-stream, per model | M2's `pod_kill_replaced` (`m2_acceptance.py:236-306`) with a real terminate and a longer stream: `min_tokens` = `max_tokens` = 4000 (under `LOOM_MAX_TOKENS_CAP` 16,384 and the 32,768 context), so it outlasts RunPod's asynchronous stop (M2's 200 tokens end in about 5 s on the 8B). After 10 content chunks the driver calls `RunpodApi.terminate_pod` in the poolmgr container (`runpod_api.py`, `RunpodApi.terminate_pod`: REST `DELETE /v2/pods/{id}`, GraphQL on 401/403). Driver-side stream timeout 660 s (the gateway's upstream read timeout is `request_timeout_s` 600, `routing.py:312-317`). 70B: before the kill the warm loop and trickle stop and the wake key is deleted (a live wake makes the next tick create a replacement, `manager.py:1061-1079`); `loom-poolmgr stop` as soon as the stream ends | Stream ends with an `upstream_lost` error chunk and `[DONE]`; row `aborted` with (prompt, completion) = the last per-chunk usage the client saw; within 2 × `pod_state_every_s` + `reconcile_every_s` + 30 s (105 s; a first miss triggers a GET, `manager.py:775-791`) the row is terminated with `terminated_by='runpod'`, failure `pod_lost`; the pool leaves `ready`. 8B: one request then gets 503 and a replacement becomes ready; `loom-poolmgr reset` after. 70B: no new `serving_pods` row for the model after the kill | Terminate-to-error-chunk time, whether the end was a reset or the read timeout, detection delay, replacement's cold start (8B) |
| C7 | Cold start recorded, per model | `serving_pods.stages` and `ready_at`, `loom_poolmgr_cold_start_seconds` at `http://poolmgr:9102/metrics`, the gateway's `Retry-After` while warming | Recorded, not gated; the pod is ready before `bootstrap_timeout_s` | §5 |
| C8 | Gateway-to-pod RTT recorded, per model | The RTT metric (P4) during C1 and C10, plus 20 TCP connects from the poolmgr container | Recorded, not gated | p50, p95, data center |
| C9 | GPU metrics recorded, per model | During C10: `nvidia-smi` over SSH every 5 s (bench's `NVIDIA_SMI_ARGS`, `parse_nvidia_smi`), and the RunPod GraphQL pod runtime (`runtime.gpus[].gpuUtilPercent`, `memoryUtilPercent`) every 15 s | `nvidia-smi` parses and shows utilisation > 0 on every GPU under load. The API half is recorded; if its fields do not exist it is recorded as not available (plan §9 said "to verify the fields in M4") | Per-GPU samples, API vs `nvidia-smi` |
| C10 | Load test against the Lab, per model | §5, through the gateway, from the box | Default rule (accepted, §9 Q3): TTFT p95 ≤ Lab high + RTT p95 + 10 ms; TPOT p95 ≤ Lab high; output tok/s ≥ Lab low; error rate ≤ 1%. A miss is reported with its likely cause and re-run once. An invalid run (§5) is re-run once; if both attempts are invalid, C10 is "not measured" and the session does not count as passed | §5, per-container CPU |
| C11 | Gateway p50 added overhead, per model | M1 item d's `overhead_probe.py` in the poolmgr container against the real pod (as m3-d), about 400 pairs | p50 < 10 ms | p50, p99, the gateway's overhead histograms |
| C12 | No prompt text in any log, per model | Every prompt the driver writes carries a fresh canary (C1-C5, C17, C19's request loop, the trickle, and one request the engine refuses with a 4xx). C10's prompts are the Lab's, unchanged (a canary would change token counts), so the driver also samples 20 distinctive 40-character substrings from the C10 prompts it sent. Over SSH, `grep -r -c -F -f -` with all of them on stdin over `/var/log/loom/*.log`, `/opt/loom/proxy-venv.log`, `/var/lib/loom/*.log` and the `/var/lib/loom/ctl` directory; then M3's container-log scan (m3-i) on the box | 0 matches in every file; `engine.log` is not empty and grew during the run. Only counts and sizes come back, never log text | File sizes, counts |
| C13 | Pod setup (README 1-3), per model | Over SSH: `python3` on sshd's `PATH` and on PID 1's (read with a filter that prints only `PATH=`; `/proc/1/environ` holds the pod-scoped key); `/opt/loom/proxy-venv/bin/loom-podproxy --help` as `loomproxy` (root passes any directory mode); `id loomproxy loomengine`; `stat` of `/etc/loom/proxy/*` and of `/opt/loom`, `/etc/loom`, `/etc/loom/proxy`; `ss -ltnp`; `HF_HUB_OFFLINE=1` in the engine's environ (filtered); the `allow` file | Both `python3`s are CPython 3.12 (the bundle is cp312, `bundle.py:63-72`), or the report says why the difference is harmless; uids 10002/10003; files 600 `loomproxy`; `/etc/loom/proxy` 700 `loomproxy`, `/opt/loom` and `/etc/loom` root's with o+x and no group or other write; engine as `loomengine` on `127.0.0.1:8000` only, proxy on `0.0.0.0:8443`; `allow` holds exactly `<EIP>/32`. Implied by readiness, and recorded: `engine_isolation ok` (the bootstrap fails without it: `start_engine` in `bootstrap.py`) and the venv install (the proxy runs from `/opt/loom/proxy-venv`) | Versions, paths |
| C14 | sshd and lease (README 4a-b), per model | Over SSH: `authorized_keys` and `/var/lib/loom/sshd_config`; a throwaway key is refused; read `/run/loom/lease` across one renewal (overlapped with C10); `loom_poolmgr_lease_renewals_total`; the S3 record | One authorized key, the manager's; `PasswordAuthentication no`, `AllowUsers root`; throwaway login exit 255; the epoch moves and equals `serving_pods.lease_until`; renewals `error` stays 0; `serving/leases/<pod id>` has `lease_until` = `serving_pods.lease_until` and is at most `lease_renew_every_s` + `reconcile_every_s` + 30 s (345 s) old (a failed write only logs a warning, `manager.py:1511-1514`, and the live reaper would then reap the pod at 2 h) | Epochs, record age |
| C15 | The pod terminates itself at its lease (README 4c), 8B only, the session's last pod step | On C6's replacement: stop the trickle, delete the wake key, `docker stop` the poolmgr container (as m3-s does with billing, `m3_acceptance.py:399-409`; the `acceptance` image has the docker CLI only, no compose plugin, `Dockerfile:8-10`). With no key in the container, the driver detects the end by TCP connects to the pod's public SSH and 8443 ports every 10 s until three in a row are refused or time out. Then `docker start` poolmgr and confirm with `list_pods()` in it. If the pod still answers at lease epoch + 120 s: `docker start` poolmgr, `loom-poolmgr stop`, `RunpodApi.terminate_pod` from the poolmgr container, and C15 fails | The pod is gone at or after its lease epoch and before epoch + 120 s; after the restart, adoption marks the row terminated by `runpod` and deletes its lease record; no new pod. H1 fires while poolmgr is down: expected, noted | Lease epoch, gone time |
| C16 | Metric names and GPU fields (README 5), per model | `/metrics` through the proxy; `nvidia-smi` over SSH | `vllm:num_requests_running`, `vllm:generation_tokens_total`, `vllm:prompt_tokens_total`, `vllm:num_requests_waiting`, `vllm:time_to_first_token_seconds`, `vllm:e2e_request_latency_seconds` exist; GPU name, count, driver and CUDA version parse and match the pod's `gpu_type_id` and count. The manager checks `engine_isolation` and drops the other `loom-sys` lines (`start_engine` in `bootstrap.py`), so the driver reads gpus, driver and CUDA version itself | KV-cache and prefix-cache metric names present (for M5) |
| C17 | SIGHUP during a stream (README 6), per model | Over SSH read `/opt/loom/proxy-venv.pid` (`serve_bootstrap.sh:132`). A stream with `min_tokens` = `max_tokens` = 2000 (about 50-60 s; the manager pops the command on its next 15 s tick, then delivers over SSH); after 5 chunks `loom-poolmgr rekey --model <m>`. Read the pid file again after `[DONE]` | The stream reaches `[DONE]` with no error, row `ok`; the pid is unchanged and the process alive; `/opt/loom/proxy-venv.log` has `reloaded certificate, key, client CA, token and allowlist` (`proxy.py:545-548`) timed between the stream's first chunk and its `[DONE]`; the manager logs `admin rekey: new server certificate on pod <id>` (`manager.py:1004`; it does not log the proxy's pid: `deliver` in `bootstrap.py`); a fresh TLS connection sees a new serial and `notBefore`; a new request returns 200 | Serials, first chunk, reload and `[DONE]` times |
| C18 | Teardown verified, after each session | `loom-poolmgr stop`, then from the poolmgr container `list_pods()`; `serving_pods`; the lease prefix. After the last session, mode `m3` deployed (§3 step 5). **Manual**: the operator checks network volumes in the RunPod console (`RunpodApi` lists none), invokes the serving reaper with `{"dry_run": true}`, checks P1a/P1b, and the RunPod balance and billing | Pods `[]` and volumes none (the account is serving only); every row terminated with `terminated_by` and `terminated_at`; no record under `serving/leases/`; the reaper run has no error and 0 targets; \|balance drop − the session's `serving_pods` spend\| ≤ max($0.05, 2%), else the line items are listed; no data-transfer line (plan §3, "to verify in M4"); after the last session the poolmgr runs the mock backend | Spend per session |
| C19 | One pod CA rollover against a real pod, per model (§9 Q5: both models; the user approved $5 more for it, §6) | **Manual**: step 0 of [runbook-pod-ca.md](runbook-pod-ca.md) (make the new CA) is done before each session, free and off the clock: one new CA for the 8B's rollover and another for the 70B's, which starts from the CA the 8B's left in use. Steps 1-3 run in the session, after C10 (§3), while the driver keeps a light canaried request loop running; each `loom-deploy apply` in them passes the session's `--serving m4-<phase>` (P10) | No request fails for a trust reason; failures in the manager-restart gaps are recorded with step and cause, as B20 does; the manager adopts the running pod after each restart (no new `serving_pods` row); the pod is re-keyed by the new CA | Failures per step, step times |

**C3's throwaway certificate (§9 Q6).** No private key that the platform trusts beyond
the probe moves, and nothing secret is printed:

- The pod CA's key stays where it is. `loom-deploy` renders secret `pod-ca` into
  `/run/loom/secrets/poolmgr/ca.key` (`deploy.py:1163-1166`), mounted read-only into the
  poolmgr container only (`compose.prod.yml:148-149,163`); the `acceptance` container has
  no secrets (§7). The gateway's and the manager's client keys are not used.
- The throwaway key is made on the laptop and never leaves it. Only the CSR (the public
  key) goes to the box, as a run argument (public, so argv is fine, §7), and only the
  certificate (public) comes back, through the box run's log.
- The signing script is piped into the poolmgr container like `pod_tool`
  (`acceptance.py:470-473`) and writes nothing to disk. It loads the CA from
  `LOOM_POOLMGR_CA_CERT` / `_KEY`, verifies the CSR's self-signature, and issues a
  certificate for the CSR's public key only. The certificate gets the client profile of
  `CertificateAuthority._issue` (`pki.py:154-189`: `CA:false`, `clientAuth`, no SAN), CN
  `loom-m4-c3-probe`, notBefore = now − 60 s and notAfter = now + 15 min. The CSR's subject
  and extensions are ignored. The script checks that the certificate is directly issued by
  `ca.crt` before it returns it.
- The certificate is signed at C3, not before the session, so its 15 minutes cover the
  probe (MANUAL wait 300 s) with margin. During them any pod proxy would accept it as a
  client certificate (`proxy.py:143-146`: any client certificate from a trusted CA), but
  only from an allowlisted address (the EIP, `proxy.py:238-242`), and a request also needs
  the pod token (`proxy.py:373-375`); the laptop has neither. With no SAN it can never pass
  as a pod's server certificate. There is no revocation list: the 15 minutes are the
  bound, and the laptop deletes the key at the end of the probe.
- The proxy refuses before the TLS handshake, so the certificate is never sent. What the
  real certificate adds to a cert-less probe is that the refused client held a credential
  a pod accepts from an allowed address, so the refusal is by address alone.

## 5. Measurements

**Cold start (C7).** Two numbers per pod: create to first token (`stages['first_token']`,
comparable with the Lab and plan §5) and create to routable (`ready_at - created_at`,
adds proxy `/health` and the one-token probe). Every stage offset (`pod_running`,
`ssh_online`, `sshd_ready`, `weights_ready`, `engine_started`, `engine_healthy`,
`first_token`), data center and whether the image was cached go in the report. Compared
with plan §5: 8B 162-221 s with the image cached, 245-421 s without; 70B FP8 estimated
5.1-7.5 min, up to 13.5 min. Also compared with `cold_start_estimate_s` (240 / 450, the
gateway's `Retry-After`); the note says whether those need changing. The 8B replacement in
C6 is a second sample.

**RTT (C8).** p50 and p95 of the RTT metric per replica over C10's measured windows,
reported next to `loom_gateway_overhead_seconds` and never folded into it (plan §4, §9).
The TCP connect median from the poolmgr container is the cross-check.

**GPU (C9).** Per GPU and per sample: utilisation, memory used and total, power, from
`nvidia-smi`; `nvidia-smi topo -m` once on the 70B. The RunPod API figures next to them,
with the difference. The 70B should show about 0.95 of memory used (`gpu_memory_utilization`).

**Load test (C10).** Open loop, Poisson arrivals, the Lab's workload, seed, windows and 3
repetitions, so the 95% intervals are computed the Lab's way (bench's stats: geometric
mean over repetitions, log-t interval). Requests come from the prepared sets (P13) and keep
the profiles' `ignore_eos` (the gateway allows it, `request_body.py:65`). The driver reads
the Lab figures from the CSVs copied into the image (P12), not from numbers in code.

| | 8B | 70B FP8 |
|---|---|---|
| Lab row | 7a8237d0 `bf16`, `reports/8b-config-sweep-v1/leaderboard.csv` (`leaderboard.md:78`) | 9f0853d7 `vllm-tp2-fp8`, `reports/70b-h100-v2/leaderboard.csv` (`leaderboard.md:69`; `docs/img/data/70b-h100-9f0853d7-load-sweep.csv:4`) |
| Workload, rate | `chat-sharegpt`, 2.213 req/s (fails at 2.449) | `fixed-1k-1k` (`/v1/completions`), 2 req/s (fails at 4) |
| Window | 255 s, 45 s warmup, 60 s drain (`qwen3-8b-config-sweep-runpod.yaml:104-109`) | 180 s, 30 s warmup, 90 s drain (`llama-3.3-70b-h100-tp2-runpod.yaml:71-77`) |
| TTFT p95 | 339 [318, 361] ms | 304 [275, 336] ms |
| TPOT p95 | 40.8 [38.9, 42.7] ms | 29.4 [25.2, 34.3] ms |
| Output tok/s | 718.1 [627.6, 821.8] | 2,036.5 [1,982.9, 2,091.6] |
| Pod time, 3 repetitions | up to 18 min | up to 15 min |

The Lab's load generator ran on the pod over loopback, so its TTFT has no network in it;
M4 adds the gateway, mTLS and the RTT. The served config also differs by
`--enable-prompt-tokens-details` (plan §9) and the gateway asks for usage on every chunk
(plan §8). The report names these when a figure misses. The engine's own
`vllm:time_to_first_token_seconds` and `vllm:e2e_request_latency_seconds` over the window
are recorded too, a comparison with no network term.

The generator runs in the `acceptance` container against `http://gateway:8080/v1`, so the
Caddy hop (m3-d measures it) stays out of the gated figure. It shares the t4g.medium's 2
vCPUs and 4 GiB with every service. A run where the client fell behind
(`client_saturated_count` > 0, or send lag p99 above 50 ms) is invalid, not failed. The
driver records per-container CPU (`docker stats`) and the gateway's overhead histogram over
each window, and a window where the gateway or `acceptance` container sat at its CPU limit
is also invalid: a gateway stall would look like a TTFT or TPOT miss. The test tenant (as
M2's `_tenant`, `m2_acceptance.py:98-125`) gets $20 of ledger credit (no real money) and
raised limits (`Db.raise_limits`): the defaults (120 rpm and 16 in flight per org) refuse
the 8B's 133 rpm and the 70B's ~60 streams in flight. The load uses about $2 of credit.

## 6. Cost and cap

Cap **$35** for all of M4, retries and the FP8 smoke runs included, once P5 holds. The
user raised M4's standing approval from $20 on 2026-12-01: first by $5 for C19 on both
models (§9 Q5, $25), then to $35, the $5 for C19 and the rest retry headroom, with the
plan kept to about $25 (the estimate below and the worst case, $23.22, are under $25).
CLAUDE.md's standing approval (`CLAUDE.md:62`) says so from the user's change of
2026-12-01 (PR #37, on `main`); agents run M4 under that text (C0's MANUAL half confirms
it).
Rates from plan §11: 8B $1.10/h, 70B $8.02/h, disk included. Plan
estimate: 8B 1.5 h $1.65 + 70B 1.5 h $12.02 = **$13.67**. At the M4 files'
`max_price_ratio` 1.05 the manager accepts up to about $1.16/h (8B) and $8.42/h (70B,
$7.98 × 1.05 + disk); the worst case below uses those.

| Step (list price unless noted) | 8B | 70B |
|---|---|---|
| Cold start | 3-7 min, $0.06-0.13 | 5.1-13.5 min, $0.68-1.80 |
| C1, C2, C4, C5, C12-C14, C16, C17 | ~18 min, $0.33 | ~18 min, $2.41 |
| C11 | ~2 min, $0.04 | ~2 min, $0.27 |
| C10 (C3, C8, C9, C14's renewal overlapped) | up to 18 min, $0.33 | up to 15 min, $2.01 |
| C10 re-run, each (at most one invalid and one miss) | 18 min, $0.33 | 15 min, $2.01 |
| C19, list to ratio price | 15-20 min at $1.10-1.16/h, $0.28-0.39 | 15-20 min at $8.02-8.42/h, $2.00-2.81 |
| C6 | replacement cold start, $0.06-0.13 | last step, ~1 min, $0.13 |
| C15 | up to 22 min on the replacement, ≤ $0.41 | not run |
| Session, no re-runs | about 78-98 min, $1.43-1.80 | about 56-70 min, $7.50-9.29 |
| Time box | 120 min | 100 min |

The C1-C17 block grew from ~15 to ~18 min for C5b (§4): the engine stops at the cut after
about 4k tokens at most, about 2-3 min at the 70B's ~30 tok/s for one stream, and less on
the 8B. That rests on the rehearsal's gate (§3 step 1: the cut came under 6 MB); without
the cut the 70B would make all 8000 tokens, about 4.5 min and $0.63, and the paid C5b
does not run unless the gate passed. The 70B's box grew from 80 to 100 min to hold C19 and C5b with its two re-runs
(70 + 2 × 15 min); the 8B's 120 min already held its C19 (98 + 18 min with one re-run).
The 8B's C19 already fit under $20; the $5 is what C19 on the 70B needs. P11's gate and
the lost-manager case below are unchanged by it.

**FP8 smoke** (§3 step 3, §9 Q7): `runpod-smoke-fp8`, estimate $0.93, worst case $1.19,
cap $1.25 (`runbook-runpod.md:111`), enforced by `bench plan` and the bench's budget guard.
It runs in the bench account, outside the serving account and its guard, so the serving
files' `monthly_cap_usd` leaves out the caps of two runs, the smoke and at most one retry
(32.5, §3). Each run that got a pod is part of M4's reported spend and of M4-to-date
(§3), the failed one too, so it counts against the $35; a run that only waited for stock
and never got a pod (about $0) is not counted (§3 step 3). Until a run has happened, its
$1.25 cap is held out of M4's open cap (§3: $2.50 before the first run).

**Worst case**, at the ratio's prices: the 8B for its whole box ($2.32, one re-run
included), the 70B for its whole box ($14.03, two re-runs included), two failed 70B
bootstraps of 1200 s each ($5.62; `max_replacements_per_hour: 1` holds the model after the
second), and the FP8 smoke at its cap ($1.25): **$23.22**, $11.78 under the $35 cap and
$1.78 under the $25 plan. A retried smoke adds up to $1.25 more ($24.47). Before the
2026-12-01 decisions it was $19.17 under $20. C19 on the 70B and C5b moved the 70B's box
by 20 min (+$2.81), and the smoke adds $1.25. The $5 was approved for C19; the smoke and
C5b fit in the same $25, and the raise to $35 is retry headroom, not planned spend.

**A slow-download failure** (§3 stop rules, §9 Q9). `serve_engine.sh` measures the
download's rate at the end of every 120 s window from the second on (the larger of the
window's and the attempt's average); when, at that rate, the bytes left (of the
registry's `hf.size_bytes`, 72.7 GB for the 70B FP8) need more than 5/4 of the time to
its deadline less 60 s, it restarts the download once on the other transport and then
fails the start with the measured and needed rates. A 70B pod on a ~6 MB/s host then
fails about 8 min into `serve_engine` (two windows, the restart, two more), about 9-17
min after its create with the image pull: about $1.15-2.40 at the ratio's price instead
of $2.55-2.81 for the full 1200 s. The worst case above still prices each of the two
failed bootstraps at 1200 s ($5.62), and it stays the upper bound: a failure of another
kind costs that, and so does a download somewhat short of the needed rate, which the
5/4 deliberately leaves to run and which then fails at the deadline. A re-run after
such a failure (§3) spends from the same $35 under the same rules.

**Bounds.** The guard refuses a create when month-to-date + listed $/h × `lease_ttl_s` > cap
(`spend.py:56-61`, `manager.py:1099-1110`); at 1200 s it reserves $0.36 (8B) and $2.66
(70B). It reserves the listed GPU price only, without disk (`manager.py:1100`), while the
row's cost adds disk (`manager.py:1304-1306`), so a lost manager costs at most one lease at
the row's price ($0.39 / $2.81 at the ratio). The guard counts this database's rows in this
UTC month (`spend.py:33-36`) and cannot see the FP8 smoke: if a session falls in a later
month than M4's start, that mode's `monthly_cap_usd` is set to 32.5 minus M4's
`serving_pods` spend in earlier months (C0 checks it). The driver's own rule (§3) uses
M4-to-date, the smoke runs included, and counts each create for at least the reaper's
tail (2.5 h, "Lost manager" below). Stop and report before any step that could cross
$35; the driver's `plan` exits 3 instead of starting it, never a higher cap. `plan`
counts the session for at least the reaper's tail, which sets its estimate on both models (8B $2.90, above the box and a
lease, $2.71; 70B $21.05, above $16.84), so fewer steps do not lower `plan`'s estimate;
they still lower each step's need. Shorter steps or fewer load points would help only if
the session's length + `lease_ttl_s` were above the tail; on both models' planned
sessions the tail sets the estimate, so an exit 3 means stop and go to the user. M5's
serving file carries M5's own cap.

**Lost manager before the container starts.** The lease is enforced by `serve_start.sh`'s
watchdog inside the container (`serve_start.sh:58-75`). If the manager or the box is lost
while a pod still pulls the image, nothing on the pod ends it. The serving reaper then
reaps it once it is 2 h old with no lease record (`runpod_reaper_lambda.py`, `SERVING_MIN_AGE` and `LEASE_STALE_AFTER`) on its
15-minute schedule (`reaper_serving.tf:57`), so the first run that may reap it comes up to
2.25 h after the create. A failed run is not retried (`reaper_serving.tf:51`,
`maximum_retry_attempts = 0`): a listing oddity, a call timeout or a Lambda timeout makes
the run raise, and the next scheduled run is the retry. The bound counts one failed run:
up to 2.5 h × $8.42, $21.05 on the 70B, which crosses $35 after more than $13.95 of
earlier spend. Two failed runs in a row are outside it: P1a (reaper errors) reports any
failed run, and after a second the operator terminates the pod by hand. Until 2026-12-04
the bound
for this case was the account balance, held at most at M4's open cap (§3), so M4 as a
whole, the smoke runs included, still ended at or under $35. Since the user's decision of
2026-12-04 (§9 Q8, P5) the balance may be up to $50 and no longer bounds it, so the
driver does (CLAUDE.md: stop before a run that could cross a cap): its per-step rule and
`plan` count each create the driver starts (the wake, the 8B's C6 replacement) for at
least this 2.5 h (§3, "Before each step"; `REAPER_TAIL_S`), so no such create starts
that this case could take past $35. Two kinds of create stay outside that rule, because
the manager starts them on its own and the driver does not price them:

- *A second create after a failed bootstrap.* The driver ends the session (§3), but a
  second create the manager started anyway is not a driver step. The wake fit only if
  M4-to-date + the tail ≤ the open cap, so if the manager is lost before the second pod
  reaches `ssh_online`, M4 ends at most the failed pod's cost over $35: on the 70B a
  wake at the highest M4-to-date the driver allows ($13.95), one failed bootstrap
  (1200 s, $2.81 at the ratio, "Worst case") and the second pod's tail ($21.05), **$37.81**; on the
  8B $0.39 over, $35.39 with both smoke runs. (From the worst case before the 70B,
  $4.82, the 8B's box and two smoke runs, it is $28.68.)
- *A replacement after a ready pod is lost mid-session* (`pod_lost`). The trickle keeps
  the wake alive, and the manager replaces the pod (`max_replacements_per_hour: 1`,
  within its guard). The driver priced the lost pod for its step and a lease, not the
  replacement's tail, so if the manager is lost before the replacement reaches
  `ssh_online`, M4 can end up to that tail over $35 ($21.05 on the 70B, $2.90 on the
  8B).

The backstop for both is the serving balance (at most $50 for all of M4, P5's no
top-up) plus the smoke runs on the bench account (at most $2.50): M4 ends at **$52.50**
at most. Each case needs two events, a failed bootstrap or a lost ready pod, then the
manager or the box lost before the new pod's container starts. The guards against it
are P11, a C0 gate before the 70B session, and the operator, who watches the RunPod
console during the 70B session and terminates by hand any pod not yet at `ssh_online`
if the box is lost. If it happens anyway, record it and report it with the session's
results; up to the $50 balance it is not by itself a reason to stop M4 (the user's answer
of 2026-12-04, §9 Q8, and CLAUDE.md's M4 exception). The driver's rules still hold: once
M4-to-date is above $35, its per-step rule and `plan` refuse any further step that keeps or creates a pod, and going
on past that needs the user's yes. An overrun from any other cause (a create the driver
started) is outside that answer: stop and report to the user.

**AWS side** (Q1's yes, given 2026-12-01; route (b) for Q2): three secret containers,
`poolmgr-runpod-key` (P6), `poolmgr-ssh` (P7) and `poolmgr-lease-writer` (P9, the lease
writer's key): $1.20 a month; the lease writer IAM user (free); the site keys and the
reaper's Lambda runs (free tier). The reaper and P1 alarms stay live after M4 (Q1). This
is AWS spend under Q1's yes and the $75 monthly budget alarm, not under M4's $35, which
covers RunPod. Per use: the t4g.medium runs in unlimited mode
(no `credit_specification`, `ec2.tf`), so C10's sustained CPU may bill surplus credits at
$0.04 per vCPU-hour, under $0.10 for M4; box egress to the pods (request bodies), cents.
The operator records `CPUCreditBalance` and the box's `NetworkOut` at C0 and after C10.

## 7. Driver: `loom-m4-acceptance`

New module `services/devstack/src/loom_devstack/m4_acceptance.py`, script entry in
`services/devstack/pyproject.toml`. Built like `loom-m3-acceptance`: box mode in the
one-shot `acceptance` service, an `--external` mode on the operator's laptop, `--only`,
MANUAL steps that poll up to `--manual-timeout-s` (300 in paid sessions), a JSON report.

```
loom-m4-acceptance plan --phase 8b|70b       # estimate vs M4's open cap (§3); exit 3 = refused
loom-m4-acceptance rehearse                  # mode m3, mock backend, free (§3 step 1)
loom-m4-acceptance run --phase 8b --other-ip <ip> --c3-csr <base64> [--only c1,c4] [--json <path>]
loom-m4-acceptance run --phase 70b --other-ip <ip> --c3-csr <base64> \
    --fp8-smoke <run id> --fp8-smoke-usd <usd> [--only ...] [--json <path>]
loom-m4-acceptance teardown                  # C18's automated half
# laptop, C3: print its public IPv4, make a key in <dir> (0600) and print its CSR
loom-m4-acceptance --external --c3-prepare --c3-dir <dir>
# laptop, C3: check the certificate, probe, delete the key and the certificate
loom-m4-acceptance --external --c3-dir <dir> --pod <ip>:<port> --server-name <pod id> \
    --client-cert <base64>
```

Each session needs its own `--c3-prepare` (a fresh key and CSR): the laptop deletes the key
after the probe. `--fp8-smoke` and `--fp8-smoke-usd` come in pairs, one pair per FP8
smoke run that got a pod, the failed one too (at most two; a run that only waited for
stock is not given, §3 step 3).

Run through `loom-deploy acceptance --driver m4 -- run --phase 8b ...` (P12). It starts the
container detached and follows its log, so a dropped SSM session ends only the follow, not
the driver; the driver handles SIGHUP like SIGTERM (§3). `run` calls `plan` first and
refuses on exit 3. Reports go to `/var/lib/loom/acceptance/m4-<phase>.json`;
`docs/phase1-m4-acceptance.md` is written from them, like
[phase1-m3-acceptance.md](phase1-m3-acceptance.md).

**Secrets.** The `acceptance` container has the docker socket and no AWS credentials or
RunPod key. Anything that needs the manager's key, SSH key, client certificate or a pod
token runs as a stdin-piped stdlib script in the poolmgr container (the `pod_tool`
pattern, `acceptance.py:470-473`): SSH with the manager's key and per-pod `known_hosts`,
mTLS to the proxy with the token in a 0600 temp file (`acceptance.py:1514-1545`), and
`RunpodApi`. C3's signing script runs the same way, with the pod CA (§4, "C3's throwaway
certificate"). No secret goes in argv, `docker inspect` output, the report or stdout; the
pool hash is never printed. C3's CSR and certificate are public and may; the laptop's
key never leaves the laptop.

**Reused.** `acceptance.py`: `Stack`, `Report`, `ItemResult`, `check`, `Db`
(`raise_limits`), `ensure_ready` (with the failed-row stop, §3), `stop_model` (with the
630 s fallback, §3), `wait_replaced`, `sdk_chat`, `sdk_completion`, `canary`, `check_rows`,
`wait_posted`, item a's abort and item d's probe. `m2_acceptance.py`: `_tenant`,
`pod_kill_replaced` (longer stream, C6). `m3_acceptance.py`: `public_stack`, `tls_verify`,
`metric_value`, `wait_for`, MANUAL steps, `--external`, m3-i. Bench: `RunpodApi`,
`runpod_ssh`, `metrics/gpu.py`, `loadgen/arrivals.poisson`, `loadgen/native.run_open_loop`
(it passes no API key today, `native.py:36-58`: the open-loop mode adds one, P12), the
workload profiles and `summarize_run`.

**Tests.** Offline, against fakes (`FakeRunpod`, a fake exec) and the local backend; fast
and deterministic for CI's flake check. No test calls RunPod.

**Layout (PR #39, branch `m4-driver`).** `m4_acceptance.py` holds the CLI, `plan`, C0, the step
order (`STEPS`), `--only` (`select_items`, `DEPENDS`), the session runner, the signal
handlers and the report. `m4_session.py` holds the contract the items follow:
`SessionCtx` with the stop rules as methods (`checkpoint`, `sleep`, `wait_ready`,
`stop_and_wait`, `require_budget`, `manual`), `PoolmgrExec` (the `loom-poolmgr` CLI and
stdin-piped scripts, data in the program text, never in argv), `Trickle`, the budget
arithmetic, and the cap: `M4_CAP_USD` is $35, CLAUDE.md's standing approval as the user
raised it on 2026-12-01 (the plan stays about $25), and the open cap is the rule of PR
#37: $35 − M4-to-date − $1.25 × r, r the FP8 smoke runs still allowed (2 before the
first, so $32.50; `MAX_SMOKE_RUNS`), with the cost of every run that got a pod in
M4-to-date and the serving
files' `monthly_cap_usd` at most 32.5 less earlier months (the committed files hold 32.5).
`SERVING_BALANCE_MAX_USD` is $50, the most C0's MANUAL half accepts for the serving
balance (P5, §9 Q8); the least is the session's `plan` estimate. `REAPER_TAIL_S` (2.5 h:
the reaper's `SERVING_MIN_AGE`, imported from `runpod_reaper_lambda.py`, and two runs of
its 15-minute schedule, `REAPER_FAILED_RUNS_COVERED` = 1) is the least a create counts
for, in `step_need_micros` and `plan` (§6, "Lost manager").
`m4_pod_ops.py` is piped into the poolmgr container (`RunpodApi.list_pods`,
`terminate_pod`, C0's prerequisite booleans, and `lease-check`, the lease writer check of
`infra/aws/platform/README.md`; it prints the caller as `user/loom-poolmgr-lease-writer`,
never the account id). The items are in `m4_items_tls.py` (C1, C2,
C3 and its `--external` side, C17), `m4_items_usage.py` (C4's window, C5a, C5b, C6, C15),
`m4_items_pod.py` (C7, C9, C12, C13, C14 and its renewal half, C16, C18) and
`m4_items_load.py` (C8, C10, C11, C19). Two more scripts are piped into the poolmgr
container, so the CA key, the client certificate, the SSH key, the pod tokens and the
lease writer's credentials stay in it: `m4_tls_ops.py` (C1-C3, C17: TLS probes, the CSR
signing, the proxy log read over SSH from a byte offset) and `m4_pod_checks.py` (C9, C12-C14,
C16, C18: SSH to the pod with the pinned known_hosts, the proxy's and the manager's
metrics, the lease record and prefix, RunPod's GPU runtime); `m4_items_usage.py` and
`m4_items_load.py` pipe their own small scripts (engine counters, lease record, the
overhead probe, TCP connects, the pod's certificate). `SessionCtx.shared` keys beyond
`m4_session`'s list: `c1_stream_usage` (C1 -> C4), `c10_rtt` (C10 -> C8),
`pod_engine_log_bytes` (C13 -> C12). C6 on the 70B sends `loom-poolmgr stop` once the
manager has detected the loss (and on every exit path), not as soon as the stream ends as
§4's table says: a stop drains the ready pod (`manager.py` `_admin_remove`), and a drained
pod found gone records no `pod_lost` (`_lost` sets it only for a ready pod), so the
earlier stop would fail C6's own pass rule. MANUAL steps are answered by a JSON object the
operator writes to `/var/lib/loom/acceptance/manual/<phase>-<step>.json` on the box.
What `loom-deploy acceptance --driver m4` (P12) gives the driver: `--domain`,
`--release`, `--elastic-ip`, a copy of `release.json` in the acceptance directory; the
Lab CSVs at their repository paths under `/app` in the image; the request sets (P13) with
`requests/manifest.json` mapping each file name to its sha256, `requests/sets.json`
(`loom-m4-requests/1`, each phase's file, size, window and repetitions) and
`<workload>-<phase>.jsonl`. `--gateway-url` replaces `https://api.<domain>/v1` (refused by
`run`); a rehearsal on the dev stack is `rehearse --local` (below). Test fakes:
`services/devstack/tests/devstack_m4_driver_kit.py`.

**As built, beyond §3 and §4's text** (review of branch `m4-driver`):

- C0 of a paid session also refuses: no `m4-rehearse.json` for this release, or one with
  an item not PASS (other than a C5b that measured no cut under 6 MB: that switches C5b
  off, §3 step 1), stopped, a local one (below), or one whose `session.gateway_url` is not
  `https://api.<domain>/v1` (`rehearse` refuses `--gateway-url` without `--local`); before
  the 70B, no `m4-8b.json` of this release that passed, or one with an item NOT RUN other
  than C5b switched off by its gate (`passed` counts NOT RUN as passing; a MANUAL step
  that timed out, such as C19 mid-rollover, blocks the 70B: rerun the 8B session), or no
  `started_at` in `m4-start.json`; a request set C10 would refuse (its workload, the
  Lab's 3 repetitions, §5's window, the Lab row's rate: `m4_items_load.check_load_inputs`,
  free, so it fails before a pod exists, not after ~30 min of one); request sets built
  from another commit than the release (`sets.json`'s `source_commit`; C0 checks the sets
  with `m4_requests.verify`, C10 reads them with `m4_requests.load_set`); no `--elastic-ip`.
  `run` refuses `--manual-timeout-s` over 300 (the steps' planned lengths assume it).
- One driver at a time: `run` and `teardown` take an exclusive, non-blocking `flock` on
  `/var/lib/loom/acceptance/m4.lock`. A second `run` after a dropped SSM session would
  otherwise stop the first session's model and terminate its pod. `loom-deploy
  acceptance --driver m4` refuses the dev stack's options after `--` (`--local`,
  `--acceptance-dir`, `--gateway-url`: they move the lock and `m4-start.json`, or skip
  the public URL), and `rehearse --local` stops leftover pods before C0 only when the
  poolmgr runs mock pods and the serving file is not RunPod's.
- The AWS account id is never printed or recorded: every failed script's stderr, item
  note and stop detail passes through `m4_session.redact` (an ARN becomes its resource
  part, any other 12-digit run `<account>`), and the scripts that call S3 or STS report
  an error code or exception type, never botocore's message (it names the caller's ARN
  and the bucket `loom-platform-leases-<account id>`). The lease record's existence comes
  from a list of its exact key: the writer's `ListBucket` is conditional on `s3:prefix`,
  so a get of a missing key may answer 403 rather than 404.
- The exit path stops models only once the session has begun its steps (`ctx.woke`): a
  refused C0 stops nothing (a live row it found is someone else's; `teardown` handles
  it). It saves the report right after the stop.
- `wait_ready` takes the `serving_pods` ids from before the wake request (`before=`): the
  gateway publishes the wake before it answers 503, and the manager inserts the
  `creating` row at once (`manager.py:584-588, 1115-1121`).
- The stop path: the trickle's flag, `docker start` of the poolmgr container (C15 may have
  left it stopped), the wake deleted and `loom-poolmgr stop`, then the join of a trickle
  request in flight and the stop again. A `serving_pods` read that fails is unknown, not
  "none left" (a fresh connection, polling to the deadline); the 630 s fallback
  terminates every `loom-serve-` pod RunPod lists as not TERMINATED and every live row's
  pod id, so a row with no pod id yet is covered.
- **Stop grace.** `loom-deploy acceptance --driver m4` stops the container with a 720 s
  grace (`M4_STOP_TIMEOUT_S`, PR #38). On a signal stop the
  driver's exit path fits it: at most `drain_max_s` + 2 × `reconcile_every_s` (630 s)
  to the fallback terminate, then `SIGNAL_SETTLE_S` (45 s) for the rows, the report saved,
  the tenant revoked; C18 is recorded NOT RUN and left to `loom-m4-acceptance teardown`.
  Only the first signal raises; later ones are recorded and never interrupt a cleanup.
- C7 not PASS with no ready replica ends the session (`error`): every later item's
  requests would wake the model outside `wait_ready`'s rules.
- C5's arithmetic and the cut's log line are M1's helpers from PR #35
  (`acceptance.residual_bound`, `mean_interval`, `engine_prompt_tokens`, `cut_log_fields`),
  not copies.
- **Local rehearsal** (`loom-m4-acceptance rehearse --local`, `loom_devstack/m4_local.py`):
  the rehearsal's items (C0, C7, C1, C4, C5a, C5b, C10 at its low rate, C18's mock half)
  through the same runner on the dev compose stack, run from a checkout like
  `loom-m1-acceptance`: its URLs and database from the `LOOM_*_PORT` variables and
  `COMPOSE_PROJECT_NAME`, the published gateway port for C5 and C10 (Docker's NAT, no
  Caddy), no `release.json`, the local provider under `LOOM_ENV=dev` accepted for the mock
  backend, other orgs' keys noted, mock pods an earlier run left stopped first, and a
  stand-in 8B request set built with `m4_requests.build` from the repository on a
  generated ShareGPT-format file and the bench's `SimpleTokenizer` when `--requests-dir`
  holds none. Reports go to `results/m4-acceptance/` (or `--json`) and say
  `session.local: true`; a paid C0 refuses them, so only the box's rehearsal (§3 step 1)
  gates C5b. First run 2026-12-01 (WSL, a second dev stack next to the user's): passed in
  232 s, the slow reader cut at 3.15-3.32 MB received (gateway log; billed × mean chunk
  bytes within 2%), so under the 6 MB gate; the driver's peak RSS 246 MB. `run` has no
  `--local`. CI's `acceptance` job runs it after `loom-m2-acceptance`.

## 8. What stays manual

- C3 on the laptop (the other IP): before each session `--external --c3-prepare` (its IP,
  a fresh key and the CSR, passed to the box run as `--other-ip` and `--c3-csr`); during
  C10 the probe with the certificate the box run prints; the laptop's report goes into
  the results note.
- C0's balance (≤ $50, P5's backstop, §9 Q8, and ≥ the session's plan), no top-up since
  the $50 funding (P5), and auto-pay and auto-reload check, and before the 70B that P11 is live and the FP8 smoke
  passed; watching the RunPod console during the 70B session, and terminating by hand
  any pod not yet at `ssh_online` if the box is lost (§6, "Lost manager").
- The FP8 smoke (§3 step 3): `bench plan`, then `bench run` of `runpod-smoke-fp8` on the
  release's commit with a clean tree, from the operator's machine with the bench account,
  and its checks per [runbook-runpod.md](runbook-runpod.md), "Smoke test". It runs in US
  datacenters only; a run that got no pod is not one of its two runs (§9 Q9).
- C18's volume check, reaper dry-run invoke, P1a/P1b, the RunPod balance and billing
  (operator's credentials and console). The lease prefix is listed by the driver from the
  poolmgr container with the lease writer's `ListBucket` (P9).
- `CPUCreditBalance` and `NetworkOut` at C0 and after C10.
- Revoking other orgs' API keys before the first session.
- A glance at RunPod's console log for each pod (PID 1's stdout should hold only
  `serve_start` lines), noted in the report.
- Acknowledging H1 during C15.
- C19's runbook steps in both sessions, step 0 (a new CA) before each.
- Before any of it (the cap's change of `CLAUDE.md:62`, §6, is on `main`: PR #37): running the apply and the
  `images` dispatch under the user's yes (Q1, given 2026-12-01), creating the lease writer's key (P9), creating and funding the serving
  account and its two keys (P5).

## 9. Open questions for the user

**Answered by the user, 2026-12-01** (1-7), with a decision (8) and answers (9) of
2026-12-04 added, and applied to §1-§8 above. The answers are the record; the questions
as first asked follow them (8 was the user's own decision, not a question).

1. Yes: one yes for M4's `terraform apply` and `images` dispatch; the reaper and P1
   alarms stay live after M4.
2. (b): the narrow IAM user, its key in Secrets Manager container `poolmgr-lease-writer`.
3. Accepted as written.
4. **Changed: bill what the engine generated.** On a client abort a slow-reading client
   that hangs up must not get the tokens the engine ran ahead with for free ("less holes
   in our billing that can be abused"). As first recorded: "billed completion tokens are
   the engine's counter delta, not what the client saw". That wording cannot be enforced
   literally: the counter is pod-wide, and after the gateway closes the upstream vLLM
   aborts the request without a final usage chunk. The enforceable rule, built on branch
   `m4-abort-billing` (P15): **a stream is billed what the gateway received from the
   engine.** The gateway reads the upstream independently of the client into a backlog of
   at most 256 KiB and never pauses while the upstream is open; a client too far behind is
   cut (`client_too_slow`), which closes the upstream and stops the engine; every end other
   than the client receiving `[DONE]` bills the prompt plus, per choice, the highest running
   count received (the engine's final usage if it arrived). Unbilled is only what the
   engine made after the last event the gateway received: at most n × decode rate ×
   (gateway-to-pod RTT + about one engine step), which the client cannot enlarge; C5
   checks it against a 0.5 s budget. Non-streaming requests and C6 are unchanged. This
   changes contracts §9, `loom_platform`, the gateway and their tests, and M1's abort
   check, in one change. The user is told of the rewording with this spec.
5. **Changed: C19 on both models.** The user approved up to $5 more for it: M4's cap
   became **$25** ($20 + $5 for C19). Later the same day the user raised the cap to
   **$35** ("you can change the spending limit to 25 but im good with spending up to 35"):
   the $5 for C19, the rest retry headroom; the plan stays about $25. §3, §6 and the
   driver's plan move to $35 (worst case $23.22, §6, the FP8 smoke included; $24.47 with
   one smoke retry).
6. **Changed: a real certificate.** C3's probe uses a throwaway client certificate from the
   pod CA, valid about 15 minutes, made for the probe and deleted after it; the gateway's
   own key never leaves the box. The pass rule is unchanged (zero bytes, the refused line).
   As designed (§4, "C3's throwaway certificate"): the laptop makes the key and a CSR, the
   poolmgr container signs it with the pod CA at C3, only the CSR and the certificate
   (both public) cross, and C3 also proves the certificate was valid at the probe.
7. **Changed: add the FP8 smoke.** Run `runpod-smoke-fp8` (about $0.93, bench account)
   before the 70B session, as well as the rehearsal and 8B-first (§3 step 3; counted in
   M4's spend and the cap, §6).
8. **Added 2026-12-04: the serving balance may be up to $50.** The user funded the
   serving account with $50 and decided, verbatim: "can you just allow 50 dollars
   because i put that much in. tell it to keep the cap at 32 or 35 or whatever". So P5's
   balance is at most $50 and is a backstop, no longer held at or under M4's open cap.
   M4's cap stays $35 (CLAUDE.md's standing approval), the serving files'
   `monthly_cap_usd` stays 32.5 with both FP8 smoke caps held out, and the open-cap
   arithmetic (§3) is unchanged; those, the guard and `plan` bound M4's spend. C0's
   MANUAL half takes a balance of at most $50 (`SERVING_BALANCE_MAX_USD`, §7) and at least
   the session's plan; auto-pay and auto-reload must still be off (the user confirmed both off on
   2026-12-04). C18's balance-drop comparison is unchanged. No top-up during
   M4 without the user's yes (P5, C0's `no_top_up`), so $50 bounds the serving spend of
   all of M4, not of each session. The cost: the lost-manager case (§6) is no longer held
   under $35 by the balance. So that no step could cross $35 (CLAUDE.md), the driver's
   per-step rule and `plan` now count each create the driver starts for at least the
   reaper's tail, 2.5 h with one failed reaper run (§3; on the 70B no create once
   M4-to-date is above $13.95). What is left are the creates the manager starts on its
   own, when the manager or the box is then lost before the new pod reaches `ssh_online`
   (§6, "Lost manager"): a second create after a failed bootstrap (M4 up to $37.81 on the 70B, $2.81 over the cap) and a replacement
   after a ready pod is lost mid-session (up to $21.05 over the cap on the 70B, so up
   to the backstop: the $50 balance plus $2.50 of smoke runs, **$52.50**). Each needs
   two failures in one session, and is held under $35 only by P11 and the operator
   watching the console. **Answered 2026-12-04: accepted.** The user, verbatim: "you can
   spend up to 50 dont worry about it. like its ok if it goes a bit over." M4 is still
   planned and guarded at $35 (the driver's rules and the 32.5 guard are unchanged); an
   overrun from these manager-started creates, up to the $50 balance, is accepted and is
   not a reason to stop M4. The operator still watches the console during the 70B session
   and terminates a stranded pod by hand.
9. **Answered 2026-12-04: weight download speed.** After the 2026-12-04 smokes (EU-NL-1
   downloaded at ~6 MB/s; the 70B FP8's 72.7 GB needs ~84-145 MB/s inside the 1200 s
   bootstrap), the user answered the four questions below:
   - (a) The 70B keeps `bootstrap_timeout_s` = `lease_ttl_s` = 1200 (not 1800); both M4
     serving files stay as they are.
   - (b) A session that fails because its pod landed on a slow-downloading host (the
     weights failed too slow or not in time) may be re-run at once under the standing
     $35 approval; after the second such failed bootstrap in M4, stop and ask the user.
     Asked again the same day, the user added a download that stalled through every
     restart (`weight download stalled`) to the same rule and the same limit of two.
     Each re-run still passes C0 and the budget rule (§3); the worst case already prices
     two failed 70B bootstraps (§6).
   - (c) The FP8 smoke (`bench/experiments/runpod-smoke-fp8.yaml`) is pinned to US
     datacenters. A run that never got a pod (it only waited for GPU stock, about $0) is
     not one of the smoke's two allowed runs.
   - (d) M4 stays US-only ([phase1-runpod-plan.md](phase1-runpod-plan.md), decision 7),
     although RunPod listed no US L40S stock on 2026-12-04.

   Built with these answers (PR #67, merged as 076e3db, the M4 release, P16):
   both `serve_engine.sh` and the bench's `start_engine.sh` fail a download early when,
   at its measured rate, its bytes left need more than 5/4 of the time to the start's
   deadline less 60 s, after one restart on the other transport, and their deadline error
   now gives the bytes and the rate (§6, "A slow-download failure"); the FP8 smoke's
   `data_center_ids` and its 30 MB/s download floor, `weights_min_bytes_per_s`, since its
   cold start's deadline does not see the rest of the run (§3 step 3); the slow-download
   re-run rule (§3 stop rules) and CLAUDE.md's clause for it.

The questions as first asked:

1. **One yes for M4's infrastructure.** The prerequisites need one `terraform apply` on
   the live stack and one `images` dispatch. The apply adds two secret containers (P6,
   P7), or three with Q2(b), about $0.80 or $1.20 a month, a new kind of spend; the lease
   route (Q2; with (b) an IAM user); the site keys `elastic_ip` and `lease_bucket`; the
   reaper and P1 alarms live. Per use: CPU surplus credits (under $0.10) and egress
   (cents). M4's standing approval covers RunPod spend only. *Recommendation:* one yes for
   that apply and dispatch, whichever Q2 option is picked, and leave the reaper and P1
   live after M4.
2. **Lease writes under IMDS hop limit 1.** (a) Hop limit 2: every container gets the
   instance role and m3-x changes. (b) A narrow IAM user (`s3:PutObject`, `GetObject`,
   `DeleteObject` on `serving/leases/*` only, `ListBucket` on that prefix), its key
   created by the operator and stored in its own Secrets Manager container
   (`poolmgr-lease-writer`, +$0.40 a month) like the SES SMTP user, rendered 0400 with
   `AWS_SHARED_CREDENTIALS_FILE`. (c) A host-side writer. *Recommendation:* (b), the
   pattern M3 already uses.
3. **The load-test pass rule** (C10's default). TTFT p95 ≤ Lab high + RTT p95 + 10 ms
   (the gateway's overhead budget); TPOT p95 ≤ Lab high (the RTT does not add to
   inter-token time); output tok/s ≥ Lab low; error rate ≤ 1% (the Lab's SLO). Faster than
   the Lab passes. 3 repetitions, as the Lab. A miss is reported with its likely cause and
   re-run once; it does not stop the session. *Recommendation:* accept it.
4. **"Exactly" on a client abort.** *Recommendation:* as M1 and contracts §9: prompt
   tokens equal the counter delta; billed completion tokens lie between what the client
   saw and the engine's delta (the contract's "usage on the last forwarded chunk"); the
   engine may have made a few more after the hang-up, which are reported, not billed.
5. **CA rollover (C19) in M4.** Not in plan §13's row; proposed by
   [m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md). *Recommendation:* yes, on the 8B
   only (≤ $0.37): it is the only live proof of M4-1 before customers.
6. **The other-IP check without a client certificate.** The proxy checks the source
   address before TLS (`proxy.py:238-242`), so a cert-less probe proves what a valid
   certificate would, and no key leaves the box. *Recommendation:* accept it as meeting
   "refuses a request from another IP"; `test_podproxy_proxy.py:193-209` already proves
   the strict form in code.
7. **The smoke rule for M4.** CLAUDE.md asks for the smoke spec on the same commit before a
   real run. M4 has no paid smoke: the free rehearsal covers the driver and control plane,
   and the 8B session is the real-pod smoke for the 70B's shared paths. The 70B-only paths
   (§3 step 2) are not smoked; Lab run 9f0853d7 ran TP=2, NCCL and the FP8 checkpoint
   through the bench. The runbook's `runpod-smoke-fp8` (about $0.93, bench account) would
   cover the FP8 checkpoint load, not the manager. *Recommendation:* accept rehearsal plus
   8B-first as M4's smoke, with the 70B's failed-bootstrap worst case ($5.62) priced in §6.
8. (No question: the user's own decision of 2026-12-04, recorded above as 8.)
9. **Weight download speed** (2026-12-04, after the download analysis). (a) Raise the
   70B's `bootstrap_timeout_s` and `lease_ttl_s` to 1800 (worst case ~$26.02 instead of
   $23.22), only together with an early failure of a download too slow to finish? (b) May
   a session that failed on a slow datacenter be re-run at once under the $35 approval,
   and how many failed bootstraps before asking? (c) Pin the FP8 smoke to US datacenters,
   and does a run that only waited for stock (no pod) count as one of its two runs?
   (d) Keep M4 US-only although US L40S stock was empty on 2026-12-04?
   *Recommendation:* the early failure and the US pin before the release, both M4 files
   at 1200 s with `["US-"]`.
