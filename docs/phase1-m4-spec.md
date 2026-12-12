# Phase 1 M4: serving smoke on RunPod (spec)

Results (2026-12-09, and release a0f7154 on 2026-12-10): M4 had not
passed; record of
releases 24324b4 and a0f7154 in [phase1-m4-acceptance.md](phase1-m4-acceptance.md). Releases run:
076e3db (2026-12-05: the first 8B session stopped at C7 with $0 on a 401 from GraphQL; a
later pod failed its
bootstrap on directory permissions, fixed by PR #71), 9cf1e8d (2026-12-05: the 8B session
failed C10 and C11, and no PASS of it carries over) and 24324b4 (rehearsal passed
2026-12-08; the 8B session of 2026-12-09 failed C10 and C18, driver exit 1, 20 PASS and 2
FAIL, C19 PASS by the driver and partly in the record; the teardown's C18 PASS by the
driver and partly in the record (the lease prefix not read at the teardown), and NOT RUN
under C18's rule merged since with PR #109 (§9 Q17);
`loom-m4-acceptance verdict` exited 1, "M4 FAILED"). No FP8 smoke and no 70B session has
run. M4 to date after the 24324b4 session $2.4662 by the driver ($2.4413 settled by RunPod) of $48 (the driver's cap
$35). The FAIL stands for 24324b4; the 8B session after it needed a new release that changes the
product for the measured cause, named before the run (the user's decisions of 2026-12-09:
[PLAN.md](PLAN.md), Decisions, "After the failed 8B on 24324b4 (2026-12-09)"), and a new
pod CA no earlier than 2026-12-10 UTC. The user's decisions of 2026-12-09 that change this
spec are §9 answers 13 to 17, merged with PRs #111, #110 and #109 (the C18 rule of
answers 16 and 17 came after the 24324b4 run, whose FAIL stands). On 2026-12-10 release
a0f7154 (the merge of PR #123, the fix §9 answer 18 names; it carries every PR since
24324b4, 36 in all: 35 merged into `main` and #107, merged into #106's branch; those that
change the product or M4's driver are #123, #111, #110, #109, #113, #92 and #102, the
poolmgr local backend's ports) was deployed in mode m3; its free rehearsal passed by the
driver, but its (b) and c2 forms were 14.502 and 16.163 ms, over C10's paid 10 ms limit,
and the NO-GO at 17:27:07Z names both, and the pair not like-for-like, as its reason. As of about 17:35Z that day no paid
8B had run on it, no 8B gate result existed for a0f7154 and there was no M4 spend that day
([phase1-m4-acceptance.md](phase1-m4-acceptance.md), "Release a0f7154 (2026-12-10)"). Later
that day the box moved to c8g.large and the paid 8B session on a0f7154 (20:09:42Z to
22:20:37Z) FAILED C10 (driver exit 1, 20 PASS, C18 PENDING; M4 to date $3.6251 by the
driver); the FAIL stands for a0f7154, and what the next 8B session needs is in §9
answer 19 and [phase1-m4-acceptance.md](phase1-m4-acceptance.md), "Release a0f7154
(2026-12-10)". On 2026-12-11 the user set M4's driver cap and M4 total to one number,
$52.50, and the serving files' guard to $29.50 (§9 answers 23 and 24; §6), and confirmed
"Re-runs after a FAIL" for M4 (§9 answer 25). The status paragraph below is as of 2026-12-08.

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
stack (`rehearse --local`, passed 2026-12-01; CI runs it on its own stack, as leg
`m4-rehearsal` of job `acceptance-suite`, whose verdict is job `acceptance`).
P1 as written (M3 Stage B) is not met: recorded done on 2026-12-03, it was reopened by the
corrections of 2026-12-05 (B7, B20 and m3-a partly) and 2026-12-06 (B4 FAIL: the RDS
master user secret was readable by `loom-admin`;
[phase1-m3-acceptance.md](phase1-m3-acceptance.md)); m3-a passed on 2026-12-06 (P1a's,
P1b's and H2's ALARM mails arrived), and so did B4 after its fix (PR #81's resource
policy, applied with the user's yes; all 15 secrets refuse both of the user's profiles,
30 of 30), so B7 and B20 remain. On 2026-12-07 the user changed P1 for B7 only: "why
though. can we continue dev assumign b7 behaves? i dont want to wait weeks for this" (P1
as amended by the user: the B1-B26 items must pass, except B7, which may stay partly; the
scope, as the operator told it back to the user the same day, and no wider: M4 may run
before B7 passes; B7 stays recorded as partly until the B7 session actually measures it;
B20 is still required before the paid M4 runs; if B7's measurement later shows a problem,
it is fixed in billing, and M4's results don't change; [PLAN.md](PLAN.md), Decisions, "P1
and B7 (2026-12-07)"). B7's status and what closes it: its row in
[phase1-m3-acceptance.md](phase1-m3-acceptance.md), with no early pass. B20 passed on
2026-12-08 (release 24324b4, mode m3: the rollover under load with both halves read over
the whole window, both positive controls found, and every recreate window's failures
recorded with step and cause), so P1 as amended by the user on 2026-12-07 is met (B7 stays
partly, which that change allows); the next M4 session also still needs M4's other
prerequisites and, since the 9cf1e8d session failed C10 and C11, the rule for re-runs after
a FAIL (§3 stop rules; CLAUDE.md, "Re-runs after a FAIL"). Done since:
P5 (the serving account: funded with $50 by the user, 2026-12-04, §9 Q8; auto-pay and
auto-reload off, confirmed by the user 2026-12-04), P16 (the RunPod REST v2 migration,
added 2026-12-03: merged as PR #53; v2 paths exercised one by one, no end-to-end smoke
pass yet; the US-pinned runpod-smoke-fp8 on the M4 release closes it, held to the original
bar; both reapers' dry-run invokes passed on `/v2`). The M4 release is `main` 076e3db, the
merge of PR #67,
with PRs #61-#67 (P16). Not done: the `images` dispatch that builds 076e3db and the apply,
both under P14's yes; the box rehearsal (§3 step 1), the FP8 smoke (§3 step 3) and both
sessions. M4 runs after
M3 Stage B, from the AWS box (order decided 2026-12-01, [PLAN.md](PLAN.md), "Remaining
Phase 1 order"). The 8B session of 2026-12-05 (release 9cf1e8d) missed C10 and C11; the
user's decision of the same day (§9 Q10) fixed the gateway's connection reuse and changed
how C10 and C11 measure, never loosening a gate: C10 is now judged on two paths on the
same pod (through the gateway and straight to the pod) as well as against the Lab, and C11
on new connections every 20 pairs. The user's rule of 2026-12-05 ("i am very against
having explained misses if the test is not good") and decisions of that day (§9 Q11)
tightened the driver, never loosening a gate: NOT RUN never passes a session (exit 4,
"incomplete", and `loom-m4-acceptance verdict` is M4's pass); a failed rehearsal C5b
blocks the paid sessions; C10 is not re-run after a miss ("A miss is a fail"), a gateway
at its CPU limit is a miss and missing data is invalid; C19, C18, C15, C12 and C3 check
what §4 asks without allowances. Background:
[phase1-runpod-plan.md](phase1-runpod-plan.md) §3-§11 and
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
  the Lab's intervals plus the RTT, and within the gateway's 10 ms of the same requests
  sent straight to the pod in the same session (§9 Q10);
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
| P1 | M3 Stage B done: the box up on a release of `main`, B1-B26 passed; as amended by the user on 2026-12-07 ("why though. can we continue dev assumign b7 behaves? i dont want to wait weeks for this"): the B1-B26 items must pass, except B7, which may stay partly | Met as amended (2026-12-08), not as written (B7 partly): recorded done 2026-12-03, corrected 2026-12-05 (B7, B20, m3-a partly) and 2026-12-06 (B4 FAIL: the RDS master user secret was readable by `loom-admin`); m3-a passed on 2026-12-06, and B4 the same day after its fix (PR #81, applied; all 15 secrets refuse both of the user's profiles, 30 of 30), so B7 and B20 (partly) remained; B20 passed on 2026-12-08 (release 24324b4, mode m3). Under P1 as amended (2026-12-07; the scope, as the operator told it back to the user, and no wider: M4 may run before B7 passes; B7 stays recorded as partly until the B7 session actually measures it; B20 is still required before the paid M4 runs; if B7's measurement later shows a problem, it is fixed in billing, and M4's results don't change): B7's status and what closes it are in its row, with no early pass; with B20's pass P1 as amended is met; the next M4 session also still needs M4's other prerequisites and, since the 9cf1e8d session failed C10 and C11, the rule for re-runs after a FAIL; [phase1-m3-acceptance.md](phase1-m3-acceptance.md), Stage B table; [PLAN.md](PLAN.md), Decisions, "P1 and B7 (2026-12-07)" |
| P2 | M4-1, the pod CA rollover | Done (PR #27); plan §13, "M4 prerequisites from M3" |
| P3 | `openssh-client` in the poolmgr image (`OpenSshExec` runs `ssh`, `cli.py:209`) | Done (PR #30; `services/poolmgr/Dockerfile:17`) |
| P4 | The gateway-to-pod RTT metric in the gateway's Prometheus endpoint | Done (PR #31; `loom_gateway_upstream_rtt_seconds`, `loom_gateway/metrics.py:129-130`) |
| P5 | The RunPod serving account (the user creates it), funded to at most $50 and at least the session's plan (the driver's `plan` estimate, §7, so RunPod does not stop the pods mid-session), with auto-pay and auto-reload off. The user's decision of 2026-12-04 (§9 Q8; the account held $50 then): the balance is a backstop, not the bound on M4's spend. The bounds are M4's open cap (§3: $52.50 since 2026-12-11, §9 Q23, $35 before, − M4-to-date, less $1.25, the FP8 smoke's cap, for each smoke run still allowed; so $50.00 before the first session, which holds out the smoke and one retry), the spend guard (`monthly_cap_usd` exactly $29.50 since 2026-12-11, §9 Q24; 32.5 before) and `plan` (§6, "Bounds"). Until 2026-12-04 P5 asked for a balance of at most M4's open cap, so that the balance was the last hard bound (m4-local-gateway-check.md, change 4); §6, "Lost manager", says what the change costs. No top-up during M4: the account gets no money after its $50 funding of 2026-12-04 without the user's yes, so that $50 bounds the serving spend of all of M4, not of each session (C0's MANUAL half asks, `no_top_up`). The smoke is paid from the bench account and never lowers this balance. Two API keys: the reaper's (`serving-runpod-key`) and the manager's | Done (2026-12-04); user; plan decision 2026-10-31; cap $52.50 since 2026-12-11 ($35 before), §6, §9 Q23; balance up to $50, §9 Q8 |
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
| P16 | The RunPod REST v2 migration merged (`rest.runpod.io` is gone, so every v1 REST call fails; spec [runpod-v2-migration-spec.md](runpod-v2-migration-spec.md)), and dry-run invokes of both reapers pass on `/v2` (its §9 step 4). The M4 release is `main` 076e3db (the merge of PR #67), not the migration's merge commit 137a509. It contains the v2 smoke's fixes #61-#64 (migration spec §9 step 7; #63, the pool manager's stall guards and start deadline, and #64, the download restart, change the pool manager M4 runs, its §9 step 10); the serving balance rule (P5) and the driver's reaper-tail rule (`REAPER_TAIL_S`, §3), PR #65 (d533327); the fakes checked against real, redacted v2 pod JSON, PR #66 (9339357); and the weight download's too-slow check, PR #67 (§9 Q9): `serve_engine.sh` fails a download whose bytes left, at its measured rate, need more than 5/4 of the time to its deadline less 60 s, after one restart on the other transport, with the measured and needed rates, instead of at the deadline (a ~6 MB/s host about 8 min in), and the FP8 smoke is pinned to US datacenters with a 30 MB/s download floor. The `images` dispatch (P14; not run as of 2026-12-04) builds `main` while it is still 076e3db, so a later `main` commit, a docs-only merge included, is not this release; the FP8 smoke runs on 076e3db too (§3 step 3) | PR #53 merged; v2 paths exercised one by one, no end-to-end smoke pass yet; the US-pinned runpod-smoke-fp8 on the M4 release closes it, held to the original bar (smokes 2026-12-04; branch `runpod-api-v2`; migration spec §9; PRs #61-#67) |

## 3. Run sequence

**Serving files.** Two committed templates, `deploy/serving.m4-8b.yaml` and
`deploy/serving.m4-70b.yaml`, each listing **one** model. The other model is then
`not_configured` and no wake can start it (`loom_platform/serving.py:186-188`,
`manager.py:1166-1168`); the spend guard alone would admit both. Both files: provider
`runpod`; `gateway_egress_cidrs: ["<Elastic IP>/32"]`, rendered by `loom-deploy` from the
site key (P10), so no IP is committed; `monthly_cap_usd: 29.5`, the M4 guard of the
user's answer of 2026-12-11 (§9 Q24; `SERVING_GUARD_USD`; C0 refuses any other value, and
any value in a later month after M4 spend in an earlier one, §6). Before 2026-12-11 it was
32.5: M4's $35 cap less two FP8 smoke caps of $1.25, which run in the bench account where
the guard cannot see them;
`max_price_ratio: 1.05` (the default 1.25 admits a 2x H100 SXM at $10.98/h, `serving.yaml:15`,
listed $8.78 with stock "High" in the API read of 2026-12-11, `bench/prices.yaml`; before
2026-12-11 the row was $7.98, stock "Low" on 2026-10-08, and the default admitted $9.98/h);
`max_replacements_per_hour:
1` (the lowest allowed, `serving.py:107` is `PositiveInt`; the manager holds the model at
`crash_loop` after the second failure, `manager.py:1532`); `lease_ttl_s: 1200`;
`bootstrap_timeout_s: 1200`; `idle_stop_s: 600`; `max_replicas: 1`. Why 1200 s: it is above
the slowest 70B cold start estimate (13.5 min, plan §5), a lost manager then costs at most
one 1200 s lease on the 70B instead of an hour, and the guard reserves $2.93 per 70B create
instead of $8.78 ($2.66 instead of $7.98 before 2026-12-11), so a failed 70B bootstrap still
leaves room for one retry
([m4-local-gateway-check.md](m4-local-gateway-check.md), "Why `lease_ttl_s` 1200").
Switching modes is `loom-deploy apply --serving <mode>`, done only after `serving_pods`
shows no live pod.

**Order.**

1. **Rehearsal, free.** The M4 release in mode `m3` (mock backend): `loom-m4-acceptance
   rehearse` runs every step that needs no RunPod (tenant, SDK calls, counters, C5a and
   C5b, C11's probe with its rotations, C10's preflights and one pair of its paths at the
   8B's rate and window on a mock engine set to the 8B's C10 shape (§5, "The rehearsal's
   C10"), report, stop and teardown logic) and records the
   `acceptance` container's peak RSS and the box's free memory. It covers the driver and
   the control-plane paths on the same commit. C5a and C5b run as in §4: through the public
   URL (Docker's NAT, Caddy and both TCP legs, the path the paid runs use), the same request
   (the mock honours `min_tokens` and streams `top_logprobs` up to 20,
   `bench/src/loom_bench/mock/server.py:96,116,623`) and the same `SO_RCVBUF`. For C5b it
   records whether `client_too_slow` fired and the stream bytes the gateway had received
   when it cut (its `stream cut: client too slow` log line, `received_bytes`, contracts §9
   "Stream reading"), which is what the downstream buffers plus the 256 KiB backlog held;
   the completion tokens billed at the cut times the driver's mean bytes per content chunk
   over its first 10 is recorded beside it (never the gate). **Gate for the paid sessions
   (§9 Q11):** the rehearsal's cut fired, at under 6 MB (half of the 70B's ~12 MB stream,
   about 4k tokens at ~1.5 KB each), measured from the gateway's own `stream cut` line;
   the rehearsal's C5b fails otherwise (no line, after three reads of the log, or a cut at
   6 MB or more), and a failed rehearsal C5b blocks both paid sessions until C5b is
   re-planned (a longer stream or a smaller buffer) on a new release and that rehearsal
   passes. There is no switched-off C5b: a paid session reached with the gate off is
   refused at C0. The 70B also needs the 8B's cut under 6 MB from its log. Only the
   gateway-to-pod leg differs on
   a real pod, and the gateway reads it whatever the client does, so the bytes at the cut
   carry over. It is not the runbook's paid smoke
   ([runbook-runpod.md](runbook-runpod.md), "Smoke test"): no pod-side path runs. The
   release is built from a clean commit of `main`; C0 refuses a dirty one. C0 requires
   every rehearsal item (C0, C7, C1, C4, C5a, C5b, C11, C10, C18) in the report and PASS,
   recomputed from the report's items (no exception), so a partial report (`rehearse
   --only ...`) does not open a paid session; a report from before §9 Q10 is for another release and
   fails C0 for that: rehearse again on the new release.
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
   about $0) is not one of the smoke's two runs and adds nothing to M4-to-date. Its
   `run-record.json` (`pods_seen` empty, no spend) is still given to the driver: it
   answers the start the check allowed, and the driver keeps it but does not count it. A run whose pods were all refused before
   any engine started (§9 answer 20: placed outside `data_center_ids`, a placement that
   cannot be read, a persistent volume in the create answer, the price guard, a pod a
   failed create made anyway) is not one
   of the two either, but it is recorded with its cost: the bench writes its
   `refused-before-engine.json` only when the run's own events show a `pod_refused` and no
   `engine_started`, the 70B's C0 takes that file as `--fp8-smoke-refused <path>`, and its
   cost counts in M4-to-date. Such a run is given only by that file: the driver refuses
   the same run's `run-record.json` (its `refused_pods` or `unknown_creates` set and no
   `engine_started_cells`), so which record comes first never decides whether it counts.
   A run without that file counts: it is given as the bench's
   own `run-record.json` (`--fp8-smoke-record`), or, only when the bench wrote no record,
   as `--fp8-smoke <run id> --fp8-smoke-usd <usd>`. After such a run the bench starts no other RunPod pod until the operator, once
   the owner was told, names each refused pod (`bench run ... --after-refused-pod <pod
   id>`). Before any FP8 smoke, one L40S smoke runs on the code of PR #145 (§9 answer 20;
   `runbook-runpod.md`, "Before the FP8 smoke: one L40S smoke that shows a real create
   answer"). It runs the FP8 path the
   70B serves: RedHatAI's FP8-dynamic compressed-tensors checkpoint (made like the 70B's)
   loaded by vLLM v0.30.0 with no `--quantization` flag, and a warm restart onto it
   (`bench/experiments/runpod-smoke-fp8.yaml:1-22`). Pass: the runbook's checks (both
   cells' `engine_started`, `quality` events for both, a `gate` event for `vllm-fp8` with
   a measured divergence, no `quality_failed` or `divergence_failed`). A failed smoke
   stops M4 before the 70B for a re-plan, after which one retry may run (two runs at
   most; §3, stop rules). A smoke failure that leaves no run for a release that needs
   one stops M4, and the operator asks the user (the user's words of 2026-12-11, §9
   answer 26; §3, stop rules). Each run's cost counts in M4-to-date (§6) though the bench
   account pays it; the 70B's C0 takes the id and cost of every run that got a pod.
   **After a pass** (§9 answer 21, the owner's "One more after a pass"): a second counted
   run may start only for a new 70B release, that is, when the release on the box
   differs from the commit the passed run was made on; still two counted runs in all.
   If run 1 fails, run 2 goes to the first 70B and no run is left for a retry. The
   driver decides this from recorded facts only: each counted run's `run-record.json`,
   which the bench writes at the end of every run, gives its id, its cost (the bench's
   recorded spend), the commit it ran on (`git_sha`, taken only when `git_dirty` is
   false) and the facts of the pass rule above, which the driver applies (and also needs
   the run's status `completed`: the operator's reading, at least as strict as the
   runbook's list).
   A passed run whose commit is not recorded, and a run given without its record, let
   no further counted run start (the stricter reading). The 70B's C0 needs a counted run
   recorded as passed on the release's commit; a pass made on another release is not
   this release's smoke. The operator's MANUAL confirmation that the smoke passed on the
   release's commit is still asked, in addition. The driver keeps its own list of the
   smoke runs in `m4-start.json` (§9 answer 21, "The driver's own list of runs"): each
   run is saved when its record is first given, and every start the check allows is kept
   for good; each counted run must have answered its own start (the latest one at or
   before the run's recorded start time) on that start's release, and one start allows
   one run, counted or not; all read the same whatever order the records come in. The two-run count and
   the after-a-pass rule still depend on the operator giving every run's record once: a
   run started without the check, whose record is never given, is not seen.
   Still not smoked through the manager before the 70B: TP=2 and NCCL (`NCCL_P2P_LEVEL`),
   sm_90 FP8 GEMMs, about
   70 GB of weights on a 120 GB disk against the 1200 s bootstrap timeout (~84-145 MB/s
   needed; a host too slow for it now fails early, §3 stop rules and §9 Q9), and H100 SXM
   stock. Lab run 9f0853d7 ran the first two on 2x H100 SXM through the bench, not the
   manager; the 70B's failed-bootstrap worst case is priced in §6.
4. **70B session** in mode `m4-70b`, only if every 8B gate and the FP8 smoke passed, on the
   same release. C6 is its last step and doubles as the teardown.
5. **Final teardown** (C18, §9 Q17): `teardown-money` while the box is still in the M4
   mode (the money step: RunPod's pods, the lease prefix and M4's settled money, within 2 h
   of the last pod), then `loom-deploy apply --serving m3`, then `teardown`: the box rests
   in the mock mode, where no request can wake a paid pod, and C18 checks it and the money
   step's record. Then the console look over M4's billed hours and, at least 25 h after
   the last pod, M4's late re-read (`c18-look --phase teardown`, `--kind look` and
   `--kind late`). Any later real-pod
   serving needs the user's yes or M5's approval. Then the results note
   `docs/phase1-m4-acceptance.md`.

**Steps within a session.** C0 runs first. Then:

- **8B:** wake and cold start (C7); C13, C14; C4 opens its counters, C1, C4 closes them;
  C2; C5; C16; C17; C11 (a counter window: it counts the gateway's new connections); C10
  (its preflights, then each repetition on the direct path and through the gateway, §5)
  with C3, C8, C9 and C14's renewal overlapped; C19; C12; C6
  (the replacement's cold start is a second C7 sample); C15 last; C18.
- **70B:** wake and cold start (C7); C13, C14; C4 with C1; C2; C5; C16; C17; C11; C10 with
  C3, C8, C9 and C14's renewal; C19; C12; C6 last; C18.

C19 comes after C10 in both sessions: C3's throwaway certificate (§4) is signed by the CA
in use before the rollover, and the load test runs on an unchanged trust set. It comes
before C12, so C12's scan covers its light request loop, and before C6, which ends the
pod.

`--only` refuses a selection that leaves out an item it depends on (C4 needs C1, C15
needs C6, C12 needs C13, whose engine.log size it judges growth from, and runs after the
items whose prompts it looks for). An `--only` run is never a passing session: its report
is incomplete (exit 4). Between steps the driver
sends one short canaried request a minute (paused during C4's, C5's and C11's counter
windows and C10's preflights), so
a pause never reaches `idle_stop_s`.

**Never both models, nothing else on the models.** The serving files enforce one model; C0
also refuses a session while any `serving_pods` row is live, or while any org other than
the test tenant holds an unrevoked API key (the M3 acceptance tenants: the operator revokes
them first). From the switch on, nothing else may call a model: not `loom-m1-acceptance`
or `loom-m3-acceptance` (their m3-0 calls both models and would wake a paid pod), not the
playground.

**Stop rules** (the driver enforces them; the spend guard never stops a running pod, plan §5):

- **M4's open cap** is $52.50 (M4's cap since the user's answer of 2026-12-11, §9 Q23,
  one number with the user's M4 total; before it $35, which the user raised from $20 on
  2026-12-01, $5 for C19 on both models and the rest retry headroom, §6) − M4-to-date −
  $1.25 × r, where
  $1.25 is the FP8 smoke's cap (step 3) and r the counted smoke runs not yet used: 2
  before the first (the smoke and one retry), 1 after one counted run, 0 after two. Until
  §9 answer 21 (2026-12-11) r was 0 once a run passed; since then one more counted run may
  start after a pass, for a new 70B release, so its $1.25 stays held out (in the 70B's
  session too) until both runs are used. M4-to-date is every `serving_pods` row's cost since M4's start (the first
  session's first create, recorded in `/var/lib/loom/acceptance/m4-start.json`), not
  month to date (`spend.py:33-36` resets on the 1st), plus the reported cost of every
  FP8 smoke run that got a pod, the failed one too, and of every run whose pods were
  all refused before any engine started (recorded in the same file by the 70B's C0; a
  run that only waited for stock is not one, step 3). Holding
  out the caps of the runs still to come keeps the creates the driver starts, and the
  smoke runs, within the cap (with the per-step rule below, which counts a new pod's reaper
  tail): the bench account pays the smoke, so neither the serving guard nor the serving
  balance sees it. The exceptions are the creates the manager starts on its own, when the
  manager or the box is then lost before the new pod reaches `ssh_online` (§6, "Lost
  manager"): a second create after a failed bootstrap, and a replacement after a ready
  pod is lost mid-session; since 2026-12-11 the serving guard ($29.50, §9 Q24) bounds
  them (§6, "Lost manager"). Example: the 8B session runs under an open cap of $50.00
  and spends s8; the smoke passes at $0.93; before the 70B the open cap is $52.50 − s8 −
  $0.93 − $1.25 = $50.32 − s8 (r = 1: one counted run may still start, for a new
  release). The serving balance (P5, at most $50 since 2026-12-04, §9 Q8) is not part
  of this arithmetic; C0 checks only that it is at most $50 and covers the session's plan.
- **A second FP8 smoke run** (a retry, after a failed first run and its re-plan, step 3)
  adds its reported cost to M4-to-date like the first, and the 70B's C0 takes both runs.
  Its $1.25 was held out from the start (r = 2), so the 8B session could not spend it:
  with runs costing c1 and c2 (each ≤ $1.25), the open cap before the 70B is
  $52.50 − s8 − c1 − c2 ≥ $50.00 − s8. Had only one cap been held out ($51.25), the 8B
  could have spent up to $51.25, and a failed run and its retry would then take M4 past
  $52.50. A third run is not allowed:
  two failed smoke runs stop M4 before the 70B and go to the user. The same holds for a
  second run after a pass (§9 answer 21), which may start only on a new release: its
  $1.25 was held out from the start too. A run that never got a
  pod (it only waited for stock) is not counted (step 3), nor is a run whose pods were all
  refused before any engine started (§9 answer 20), whose cost still counts in
  M4-to-date.
- **A smoke failure that leaves no run for a release that needs one** (the user, typed,
  read at about 2026-12-11T07:56:21Z, item 2, exact: "A smoke failure that leaves no run
  for a release that needs one: stop and ask me."): when a release that needs an FP8 smoke
  run (the 70B's release, a retry's new release included) has none left after a failed
  run, M4 stops and the operator asks the user (§9 answer 26).
- **Before each FP8 smoke run** (§9 answer 20): a refused run is not one of the two, so
  its cost is not held out of the open cap ahead of time, and the number of refused runs
  has no limit of its own (each needs the owner told first). One refused run can cost up
  to the smoke's $1.25 cap (`bench plan`'s `max_spend`). So the 8B may leave M4-to-date
  at $50.00 (the cap less two smoke caps), and one refused run then two counted runs
  would take M4 past $52.50 ($50.00 + 3 × $1.25 = $53.75) before the 70B's C0 refuses.
  The rule: before any FP8 smoke run,
  M4-to-date (the serving pods since M4's start, and every smoke run so far, refused runs
  included) + $1.25 x the counted runs still allowed must be at most the cap ($52.50
  since 2026-12-11; `M4_CAP_USD`); otherwise the
  smoke does not start, and M4 stops and reports to the owner. Also, by §9 answer 21:
  fewer than two counted runs so far, and, after a pass, the release on the box
  (only the acceptance directory's `release.json`, which must agree with `--release` when
  that is given; a typed release never stands in for a missing file) differs from the
  passed run's recorded commit; a counted run given without its record, a pass with no
  recorded commit, a counted run on a passed run's commit that began after that pass, or
  a release that cannot be read stops the smoke too. The driver checks it:
  `loom-m4-acceptance plan --phase 70b --before-fp8-smoke`, given the record of each
  smoke run not yet given to it (`--fp8-smoke-record`, `--fp8-smoke-refused`); exit 3 =
  stop (`before_smoke_check`). It keeps every run given in `m4-start.json`, and on exit 0
  adds the start it allowed (the box's release and the time) to its list of starts, kept
  for good (`M4Start.start_problems`, added after the review of d884ea4). Each start must
  be answered by the record of a run that began at or after it and before the next start
  (a run that got no pod, or whose pods were all refused, answers it too and is not
  counted); each counted run must have answered a start (the latest at or before its
  recorded start time; a run with no recorded start time, or that began before every
  start, cannot be shown to have), its recorded clean commit must be that start's
  release, and one start allows one run, counted or not (the operator's reading, the
  stricter one: a run after a refused or no-pod run needs a new check too). The check, the 70B's C0 and `verdict`
  read these from the whole list, so the answer is the same whatever order the records
  were given in and whichever command saw them first; any problem stops the smoke and
  the 70B's C0 until the owner decides. So the smoke runs from a clean checkout of the
  box's release commit, and each run needs its own check. A run given again whose id is
  already kept is refused (the kept run stays) unless it is the same entry, or a bench
  record replacing a typed `--fp8-smoke` entry at a cost at least as high: a typed entry
  never replaces a run from a bench record, and a lower cost never replaces a kept one.
  Example of the money after a pass on an older release, at the $52.50 cap: run 1 passed
  on release A at $0.93 with $50.32 of serving spend, so M4-to-date is $51.25; + $1.25 x 1
  = $52.50: the run on release B may start; one cent more of serving spend and it may
  not. (At the $35 cap before 2026-12-11 the same example was $0.93 with $32.82 of
  serving spend, M4-to-date $33.75, + $1.25 = $35.00.)
  Who needs it: the owner, whose cap for M4 ($52.50 since 2026-12-11, §9 Q23; $35
  before) must hold by plan. Its numbers are this section's ($1.25, the smoke's cap; the
  cap, `M4_CAP_USD`); none is new. The cost of a counted
  run never breaks it: with M4-to-date + $1.25 x r ≤ the cap before a run of at most
  $1.25, the same holds after it with r − 1.
- Before each step: each live pod's `cost_per_hr_micros` × (the step's planned length,
  MANUAL waits included, + `lease_ttl_s`) must fit in M4's open cap: M4-to-date + it ≤
  cap − $1.25 × r, where r is the counted FP8 smoke runs not yet used (§9 answer 21:
  2 before the first run; 1 after one counted run, passed or failed, since one more may
  still start after a pass for a new 70B release; 0 after two). In the 70B session r is
  1 while a counted run is left after the pass, else 0. At the $52.50 cap (since
  2026-12-11): ≤ $50.00 in an 8B session before any smoke run (r = 2: $52.50 − 2 ×
  $1.25), ≤ $51.25 at r = 1 (in the 70B session, or in an 8B session for a new 70B
  release after one counted run: $52.50 − $1.25), ≤ $52.50 at r = 0. (At the $35 cap
  before 2026-12-11: $32.50, $33.75 and $35.)
  The `lease_ttl_s` term covers a driver or manager that dies mid-step. A step that
  creates a pod (the wake, the 8B's C6 replacement) adds it at the phase's price ceiling
  for at least 2.5 h (`REAPER_TAIL_S`): until its container starts it has no watchdog,
  and a lost manager leaves it to the reaper (§6, "Lost manager"; 2 h, the reaper's
  15-minute schedule and one failed reaper run). So no create the driver starts could be
  taken past the cap by a lost manager: none once M4-to-date is above cap − $1.25 × r −
  the create's tail (each phase's price ceiling × 2.5 h: the 70B's $9.24/h × 2.5 h =
  $23.10, the 8B's $1.16/h × 2.5 h = $2.90). At the $52.50 cap: on the 70B none above
  $29.40 at r = 0 ($52.50 − $23.10) and none above $28.15 at r = 1 ($51.25 − $23.10); on
  the 8B none above $47.10 at r = 2 ($50.00 − $2.90), $48.35 at r = 1 ($51.25 − $2.90)
  and $49.60 at r = 0 ($52.50 − $2.90) (`step_need_micros`, `open_cap_micros`; computed
  from the code's constants). Otherwise
  `loom-poolmgr stop <model>`, wait for no live pod, report, exit. With the 70B up at the
  ratio's price ($9.24/h) this stops the run at M4-to-date of cap − $1.25 × r − 1200 s ×
  $9.24/h ($3.08), less the step: at the $52.50 cap $49.42 at r = 0 and $48.17 at r = 1.
  (Before 2026-12-11, with the $35 cap, the $7.98 row and an $8.42/h ceiling: the 70B's
  tail $21.05, no 70B create above $13.95 at r = 0 or $12.70 at r = 1, no 8B create above
  $29.60 at r = 2, $30.85 at r = 1 and $32.10 at r = 0, and the stop at about $32.19 at
  r = 0 and $30.94 at r = 1.)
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
  70B bootstraps. The stop after the second such failed bootstrap is lifted (the user,
  2026-12-05, §9 Q11: "i approve up to 48 dollar budget for this entire section so if
  somethings need reruns you can go ahead and do them, as long as the budget stays under
  that"): re-runs go on while M4's whole spend stays within the user's total and each
  session within the driver's cap and the guard. Since 2026-12-11 (§9 Q23, Q24) the
  total and the cap are one number, $52.50, and the guard is $29.50 (before: $48, $35 and
  32.5); when the driver refuses a step at its open cap, stop and report (raising it is a
  code change for the user to merge). The manager's `max_replacements_per_hour: 1` still holds the model at
  `crash_loop` after a second failure within the hour, and only `loom-poolmgr reset`
  clears it. Any other failed 70B bootstrap (a timeout of another kind, `price_too_high`,
  `crash_loop`, any other reason) ends the session for a re-plan, as before. A second
  create that started anyway is reported and counted against the cap. Nothing in the
  driver blocks the re-run by itself: `m4-start.json` keeps M4's start, the smoke runs
  and the allowed smoke starts (the 70B's re-run gives the same bench records again,
  `--fp8-smoke-record` and `--fp8-smoke-refused`; each is then the same entry as the one
  kept, so nothing changes; a typed `--fp8-smoke` pair for a run kept from a bench record
  is refused and C0 FAILs, so give the records, not typed pairs), and
  `loom-deploy acceptance --driver m4` moves the failed session's report aside. C0 still
  refuses a live row, a hold or a pod RunPod still lists, and on the 70B it also refuses
  on the smoke runs, as on a first 70B start: a run given again that differs from the one
  kept, an allowed start with no run record after it, a counted run with no allowed start
  before it or on another commit than that start's release, two runs on one start, a
  counted run begun on a passed run's commit after that pass, more than two counted runs,
  and no counted run passed on this release (`M4Start.start_problems`, `order_problems`).
- MANUAL steps in paid sessions wait at most 300 s (`--manual-timeout-s`, 900 in M3,
  `m3_acceptance.py:689`). On timeout the item is recorded NOT RUN and the session goes
  on, but it does not pass: NOT RUN makes the report incomplete (exit 4; §7, §9 Q11), and
  the session is run again. The only item a full session skips by plan is C15 on the 70B,
  recorded `N/A`.
- No capacity costs nothing: the driver waits up to 30 min with the manager's backoff,
  then stops and reports (`SessionStop` `no_capacity`; the driver records the session as
  FAIL). Such a session, with no pod made and $0 spent, may run again on the same release
  (the user's answer of 2026-12-11, §9 Q25: read as "Re-runs after a FAIL"'s pre-defined,
  automatically detected invalid measurement); its stop stays recorded as it is.
- Time boxes from the first create: 8B 157 min, 70B 135 min (§6; the 70B's grew from 80
  min for C19 and C5b, and both grew for §9 Q10's two-path C10: each holds the session's
  steps and one C10 re-run with the slack each box had before, 8B 7140 + 2160 + 120 s,
  70B 5760 + 1890 + 450 s). At the box the driver stops the model, whatever is left.
- **The calendar** (the user, typed, read at about 2026-12-11T07:56:21Z, item 1, exact:
  "The calendar: yes. Plan for the last 70B (a retry included) to be done with every M4
  pod gone before 2027-01-01 00:00Z, and the teardown by 2027-01-03."): M4 is planned so
  that the last 70B session, a retry included, ends with every M4 pod gone before
  2027-01-01 00:00Z, and the final teardown (step 5) is done by 2027-01-03 (§9 answer 26).
  Why the dates (the operator's reasons, given with the proposal): the guard counts only
  the current UTC month (`spend.py:33-36`), so its $49.67 lost-manager bound (§6) holds
  only while all of M4's serving spend is in December; from 2027-01-01 C0 subtracts
  December's M4 serving spend from the guard's ceiling (§6, "Bounds"), so January C0s
  refuse until a code change sets a new guard; and RunPod's per-pod bill reaches about one month back
  only, so C0 and `teardown-money` refuse once M4's baseline (2026-12-05) is out of its
  reach (C0, §4).

## 4. Acceptance items

Box items run from the `acceptance` container through `loom-deploy acceptance` (§7). "Per
model" items run in both sessions. Every item writes its numbers to the JSON report.

| ID | Check | How | Pass | Recorded |
|---|---|---|---|---|
| C0 | Preflight | Driver, before each session | Release is a clean commit of `main`; the mode and the serving file agree (P10) and the file is as §3 with provider runpod and `[<EIP>/32]`; no mock-backend flag; P3-P13 and P15 present; the rehearsal's report for this release exists, from the box through the public URL, every item PASS recomputed from its items, and its C5b cut under 6 MB read from the gateway's log (§3 step 1; no exception, §9 Q11); before the 70B, the 8B's report the same: every 8B item PASS (NOT RUN refuses the 70B), its C5b cut under 6 MB from the log, the same release; the request sets match their sha256; RunPod `list_pods()` empty; `loom-poolmgr status` shows no holds; no other org holds an unrevoked key; the budget rule (§3) holds; `monthly_cap_usd` exactly $29.50 (the user's answer of 2026-12-11, §9 Q24; before it, ≤ 32.5) and ≤ $29.50 − M4's `serving_pods` spend in earlier UTC months (the guard cannot see that, nor the FP8 smoke runs, §6; both checks apply). From the poolmgr container, the lease writer check (`infra/aws/platform/README.md`, "M4", "Live check"): STS `GetCallerIdentity` is the IAM user `loom-poolmgr-lease-writer`, and a put, a list of the prefix showing it, a get, a delete and a second delete of `serving/leases/m4-check` succeed (each failure reported as its error code only). C3's CSR (`--c3-csr`) parses, its self-signature verifies and its key is EC P-256. Before the 70B: `--fp8-smoke-record <run-record.json>` (the bench's own record of the run) given once per counted smoke run that got a pod, the failed one too (refused without one; at most two counted; a run whose record shows it got no pod and spent nothing is taken but not counted, §3 step 3), each recorded in `m4-start.json` with its id, cost, commit, times and pass, and added to M4-to-date; the runs given are kept in `m4-start.json` even when C0 fails (§9 answer 21, the driver's own list); every start the check before a smoke run allowed (all kept) must be answered by the record of a run that began after it, every counted run must have answered its own start on that start's release, one run (counted or not) per start, and a counted run on a passed run's commit that began after that pass is refused (§3, "Before each FP8 smoke run": the same whatever order the records come in); a run given again whose id is already kept is refused unless it is the same entry or a bench record replacing a typed entry at no lower cost; `--fp8-smoke <run id> --fp8-smoke-usd <usd>` only for a counted run the bench wrote no record for (its cost counts; its result, commit and start time are not recorded, so it cannot be matched to an allowed start and C0 refuses until the owner decides). One counted run must be recorded as passed (§3 step 3's pass rule and status `completed`, applied by the driver to the record) on the release's commit (§9 answer 21); a pass on another commit, or with no recorded commit, is refused. A run record is refused when its cost is known to be too low or not known to be complete (as below, and a create whose pod is not known). A run whose pods were all refused before any engine started is given instead as `--fp8-smoke-refused <its refused-before-engine.json>`, once per such run: recorded in `m4-start.json` with each pod's id and reason and added to M4-to-date, but not one of the two (§9 answer 20). Refused: a record that is not the bench's, not of `runpod-smoke-fp8`, does not say that no engine started, names no refused pod, or whose cost leaves something out (`spent_excludes`, a persistent volume's charge), is known to be too low (a pod refused at create that was not terminated) or is not known to be complete (`unknown_creates`: a create whose pod is not known, §9 answer 20); a run given both ways. **Manual:** the operator confirms the driver's $52.50 cap (the user's answer of 2026-12-11, §9 Q23, one number for the driver's cap and the user's M4 total; CLAUDE.md, "Spending money": the answer is 52.50, and anything else is refused; before 2026-12-11 the cap was $35 and the answer 35), auto-pay and auto-reload off and no top-up since the $50 funding (P5; refused otherwise) and, before the 70B, that P11 is live and the FP8 smoke passed on the release's commit (§3 step 3). **The balance** (§9 Q16, rule 6): the driver reads the RunPod serving balance itself, from the poolmgr container (`m4_billing_ops`: GraphQL `clientBalance` and REST `/v2/billing/pods`), and takes it only settled: its drop since M4's baseline equals RunPod's per-pod GPU + disk + CPU bill for every pod created since, within $0.0001, read every minute up to 2 h after M4's last pod was gone (a C0 long after the last session reads once); unsettled, unreadable, or a billed pod no `serving_pods` row holds: refused. Then ≤ $50 (P5's backstop, the user's decision of 2026-12-04, §9 Q8) and ≥ the session's plan (`plan`'s estimate, §7). The first paid C0's balance is recorded in `m4-start.json` as C18's teardown baseline, dated at M4's start (when M4 started earlier with none recorded: the balance at `started_at` from the report of the session that set it, else the operator's `m4_start_balance_usd`, at most $50 and at least today's balance, which the settled read then checks against RunPod's bill; with no baseline at all, M4 has spent nothing and this read is the baseline, recorded as not checked against a bill (`settled: null`): the session's C18 identity checks it). RunPod's per-pod bill answers about one month back only (`metadata.query.startTime`; the driver sends no start), so once M4's baseline is older than that C0 refuses, never passes | Release sha, M4-to-date, balance, free memory, each FP8 smoke run's id and cost, the lease writer as the ARN's resource part (`user/loom-poolmgr-lease-writer`; never the ARN, which holds the account id) |
| C1 | mTLS path through the real gateway, per model | Wake with one request (503 `model_unavailable` + `Retry-After`), wait until ready, then the SDK's four calls (chat and completions, streamed and not) through `https://api.<domain>/v1` | All 200. Pool hash URL is `https://<public_ip>:<mapped 8443>` and `server_name` = pod id, equal to the `serving_pods` row. A TLS connection from the poolmgr container with SNI = pod id sees a certificate whose SAN is the pod id; one expecting another name fails. The proxy logs no peer for accepted connections (`proxy.py:240,262,266` are its only peer lines), so the source address is proven by C2's log lines (the proxy sees the EIP), C13's `allow` file (exactly `<EIP>/32`) and these calls passing that allowlist | Pod id, data center, URL |
| C2 | Refused without our client certificate, per model | From the poolmgr container (the EIP passes the allowlist): TLS with no client certificate; with a certificate from a throwaway CA; with a valid client certificate but no `X-Loom-Pod-Token`. The first two send an HTTP request after the handshake and read until EOF or the alert (TLS 1.3 checks the client certificate after the client's Finished) | No HTTP response in the first two, and the proxy log has `TLS handshake with <EIP> failed` (WARNING, `proxy.py:266`) for each, not the DEBUG close (`:262`); the third gets 403 (`proxy.py:374`) | Log lines (counts only) |
| C3 | Refused from another IP with a valid client certificate, per model (§9 Q6) | **Manual**, overlapped with C10 so it costs no extra pod time; design below the table. Before the session, on the laptop: `loom-m4-acceptance --external --c3-prepare` prints the laptop's public IPv4, makes a fresh EC P-256 key (mode 0600 in `--c3-dir`, never printed) and prints a CSR for it as one base64 line. The operator starts the box run with `--other-ip <ip> --c3-csr <base64>` (no TTY: `compose run -T`, `deploy.py:1995`). At C3 the driver has the poolmgr container sign the CSR with the pod CA (valid 15 min) and prints the certificate as one base64 line, its serial and validity, the pod's `<ip>:<port>` and pod id (never the pool hash: it holds the token). On the laptop: `loom-m4-acceptance --external --c3-dir <dir> --pod <ip>:<port> --server-name <pod id> --client-cert <base64>` checks the certificate, opens TLS 1.3 to the pod with that certificate and key (an HTTP request follows if a handshake completes), then deletes the key and certificate whatever the result; the operator writes its JSON report to the box (`manual/<phase>-c3.json`), which the box run requires; the box run polls the proxy log. Since 2026-12-05 the other-IP host is the operator EC2 instance `loom-m4-operator` (or a laptop); "laptop" below means that host | The whole pass row (§9 Q11): without the other-IP host's report within the wait C3 is NOT RUN, and the session does not pass. Laptop: TCP connects, zero bytes back, no ServerHello, its own `pass`, its `laptop_ip` equal to `--other-ip` (a probe that could not read its address does not pass), key and certificate deleted. Pod log: `refused connection from <laptop IP>: source address not allowed` (`proxy.py:238-240`) inside the probe window, and no `TLS handshake with <laptop IP>` line. Match the laptop's IP: scanners leave refused lines too. The certificate was valid at the probe: the box's check that it chains to the `pod-ca` in use (one of the CAs a pod's `ca.crt` trusts, `proxy.py:143-146`) passed, the laptop's check that it holds the laptop key's public key passed, and the probe time lies within its notBefore-notAfter. The laptop's key file is gone after the probe. The proxy log neither rotated nor the proxy restarted during the probe (a lost `TLS handshake with` line would pass unseen) | Laptop IP, log line time, certificate serial, notBefore, notAfter, probe time, key deleted |
| C4 | Usage equals engine tokens, completed requests, per model | Read `vllm:prompt_tokens_total` and `vllm:generation_tokens_total` through the proxy before and after C1's calls (from the poolmgr container); `wait_posted`. One prompt of at least 64 tokens (vLLM caches whole 16-token blocks) is sent twice, the second non-streamed | Sum of `usage_events` prompt and completion tokens equals each counter delta exactly; no other org's usage in the window. Every streamed chunk carries usage (vLLM 0.30.0 honours `continuous_usage_stats`, plan §8). The repeated prompt's `usage.prompt_tokens_details.cached_tokens` > 0, equals `usage_events.cached_prompt_tokens`, and its cost uses the cached input price (plan §9) | Both deltas, cached tokens |
| C5 | Usage on a client abort, per model, two cases (§9 Q4; P15) | Through the public URL. `R = n × ceil(0.5 s / TPOT) + 1`, TPOT being the driver's mean inter-chunk time over the request's first 10 content chunks, floored at 1 ms (M1's `residual_bound`, `acceptance.py:671-675`; the 0.5 s covers the RunPod-to-AWS RTT plus vLLM's abort). Each case waits for the usage row, the replica's `vllm:num_requests_running` = 0 and the gateway metrics. **C5a, prompt hang-up:** M1 item a part 1a (`acceptance.py:1046-1108`), `min_tokens` 100, `max_tokens` 400; hang up after 10 content chunks. **C5b, slow reader:** M1 item a part 1b's case (`acceptance.py:1175-1328`, which streams 8 choices on the mock) on part 1a's request with one choice, with `min_tokens` = `max_tokens` = 8000 and `top_logprobs` 20 (about 12 MB of stream at ~1.5 KB per token; it must exceed the downstream buffers, Docker's NAT, Caddy and the kernel's autotuned socket buffers of a few MB each, plus the 256 KiB backlog, which nothing proves before the rehearsal: the paid C5b runs only after the rehearsal's cut came under 6 MB, §3 step 1); the driver's socket has `SO_RCVBUF` 4096; it reads 10 content chunks, then stops reading and stays connected, keeping the response's event iterator referenced until the row is in (a dropped iterator is closed, which closes the connection: a hang-up, `client_gone`, as in part 1b's first CI run, `acceptance.py:1223-1227`) | **C5a:** row `aborted`; prompt tokens = prompt delta; client saw ≤ billed completion tokens ≤ generation delta; generation delta − billed ≤ R. **C5b:** the usage row is written while the driver is still connected (the cut); `loom_gateway_stream_aborts_total{reason="client_too_slow"}` +1; row `aborted`; prompt tokens = prompt delta; billed ≥ client saw; generation delta − billed ≤ R; `loom_gateway_unforwarded_completion_tokens_total` > 0. Prompt delta = prompt tokens holds for one choice only: the engine counts the prompt once per sequence (vLLM fans `n` out into child requests; the mock likewise, `sim.py:367`) and billing once, so a case with n choices checks prompt delta = n × billed prompt tokens, as M1's 8-choice part 1b does (`engine_prompt_tokens`, `acceptance.py:678-685`) | Both cases: client count, billed, engine delta, residual (engine delta − billed), unforwarded tokens, TPOT. C5b: bytes received at the cut (the gateway's `stream cut: client too slow` log line, `received_bytes`, contracts §9 "Stream reading"; the only source of the figure: billed × mean chunk bytes is recorded for information and never stands in for it, §9 Q11), against the rehearsal's |
| C6 | Exact usage when the pod is terminated mid-stream, per model | M2's `pod_kill_replaced` (`m2_acceptance.py:236-306`) with a real terminate and a longer stream: `min_tokens` = `max_tokens` = 4000 (under `LOOM_MAX_TOKENS_CAP` 16,384 and the 32,768 context), so it outlasts RunPod's asynchronous stop (M2's 200 tokens end in about 5 s on the 8B). After 10 content chunks the driver calls `RunpodApi.terminate_pod` in the poolmgr container (`runpod_api.py`, `RunpodApi.terminate_pod`: REST `DELETE /v2/pods/{id}`, GraphQL on 401/403). Driver-side stream timeout 660 s (the gateway's upstream read timeout is `request_timeout_s` 600, `routing.py:312-317`). 70B: before the kill the warm loop and trickle stop and the wake key is deleted (a live wake makes the next tick create a replacement, `manager.py:1061-1079`); `loom-poolmgr stop` as soon as the stream ends | Stream ends with an `upstream_lost` error chunk and `[DONE]`; row `aborted` with (prompt, completion) = the last per-chunk usage the client saw; within 2 × `pod_state_every_s` + `reconcile_every_s` + 30 s (105 s; a first miss triggers a GET, `manager.py:775-791`) the row is terminated with `terminated_by='runpod'`, failure `pod_lost`; the pool leaves `ready`. 8B: one request then gets 503 and a replacement becomes ready; `loom-poolmgr reset` after. 70B: no new `serving_pods` row for the model after the kill | Terminate-to-error-chunk time, whether the end was a reset or the read timeout, detection delay, replacement's cold start (8B) |
| C7 | Cold start recorded, per model | `serving_pods.stages` and `ready_at`, `loom_poolmgr_cold_start_seconds` at `http://poolmgr:9102/metrics`, the gateway's `Retry-After` while warming | Recorded, not gated; the pod is ready before `bootstrap_timeout_s` | §5 |
| C8 | Gateway-to-pod RTT recorded, per model | The RTT metric (P4) during C1 and C10's gateway windows (a histogram: quantiles interpolated in its buckets), the direct path's raw per-request and per-connection TCP_INFO min_rtt over C10's direct windows (exact), plus 20 TCP connects from the poolmgr container | Recorded, not gated | p50, p95, data center |
| C9 | GPU metrics recorded, per model | During C10: `nvidia-smi` over SSH every 5 s (bench's `NVIDIA_SMI_ARGS`, `parse_nvidia_smi`), and the RunPod GraphQL pod runtime (`runtime.gpus[].gpuUtilPercent`, `memoryUtilPercent`) every 15 s | `nvidia-smi` parses and shows utilisation > 0 on every GPU under load. The API half is recorded; if its fields do not exist it is recorded as not available (plan §9 said "to verify the fields in M4") | Per-GPU samples, API vs `nvidia-smi`; each sample stamped when its SSH call started (`t_s`) and returned (`t_end_s`), every call listed with both (`smi_calls`, failed ones too; §9 Q13); the pod's log copy at C9's end (§5 "Pod-side records") |
| C10 | Load test against the Lab and against the pod itself, per model (§9 Q3, Q10) | §5: each of the 3 repetitions on two paths, on the same pod, in pairs with the same requests at the same times (gateway, direct; direct, gateway; direct, gateway: never two gateway repetitions in a row): through the gateway from the `acceptance` container, and straight to the pod from the poolmgr container with the manager's client certificate. Both paths' load client is the same program, `m4_c10_direct`, a process of its own for every repetition: on the gateway path a child process of the driver, on the direct path piped into the poolmgr container (c3, §9 Q14). Before any load, a preflight on each path: 3 short streams one after the other, by that same program | G and D: the gateway and direct paths' combined figures. **(c)** the rule of §9 Q3 on the gateway path: TTFT p95 ≤ Lab high + RTT p95 + 10 ms, the RTT term never a value placed inside a histogram bucket (§9 Q11): the smaller of the gateway histogram's interpolated p95 and the exact p95 of its log's raw `upstream_min_rtt_us` (when the log holds every sample the histogram counted) or else that bucket's lower edge; TPOT p95 ≤ Lab high; tok/s ≥ Lab low; errors ≤ 1%. **(a)** D TTFT p95 ≤ Lab high + the exact p95 of the direct connections' min_rtt (the smaller of its per-request and per-connection figures); D TPOT p95 ≤ Lab high; D tok/s ≥ Lab low; D errors ≤ 1%. **(b)** G TTFT p95 ≤ D TTFT p95 + 10 ms. **(c2)**, next to (b), never instead of it (§9 Q14): per request, the time outside the pod round trip = client TTFT − the pod round trip's first byte from the wire (gateway path: the gateway log's `upstream_first_byte_ms` for the request id the gateway answered with; direct path: the direct client's own first byte); each repetition's exact p95, combined over the 3 repetitions as (b) is (geometric mean): G2 ≤ D2 + 10 ms. A measured request (not warm-up, ok, with a first token) without its value on either path makes c2 not run: C10 is then NOT RUN, never a pass, and not re-run. **(r)** per pair, the gateway's new upstream connections in its window ≤ the direct path's + max(5, 2% of the requests). Preflights: each path one connection for its 3 streams, the gateway at most one new upstream connection, TCP_INFO read, `cache_salt` accepted, and on a paid pod the cached prompt tokens reported; on both paths each request's times joined to its bench record, and through the gateway the gateway's request id read for each stream and found in the gateway's log with its `upstream_first_byte_ms` (c2 joins on it); each preflight runs once, and a failed one (a 5xx included) fails C10 before any load. Verdict (§5, §9 Q11): a product event is a miss (the gateway at its CPU limit, "gateway CPU-bound"; a gateway restart or TLS reload in a window; the gateway not answering its metrics page; the pod changed or missing; gateway 5xx over 1%); a rule missed on valid inputs is a miss; otherwise an invalid input (the test client fell behind, send lag, `acceptance` at its CPU limit, a missing measurement, the direct path's like-for-like rules) makes the attempt invalid; else c2 not run makes it not run (C10 NOT RUN); else pass. The `acceptance` container is the driver's, `<project>-m4-acceptance` on the box (`loom-deploy acceptance --driver m4`); under `rehearse --local` the driver runs on the host and its own process's CPU (all threads, per 5 s sample), plus its gateway-path client's CPU slice covering that sample (a child process since §9 Q14), stands in for it, under the same rules. "A miss is a fail" (the user, 2026-12-05): a miss is never re-run; only an invalid attempt is, once; if both attempts are invalid, C10 is "not measured", a failure. The rehearsal gates errors, (r) and the preflights, and records (b); its rule labels (`rules`) never say "pass" for a check it did not make or gate: (a) and (c), with no Lab, read "not measured: no Lab comparison (errors within 1%)" and (b) and c2 "recorded, not gated" (§7); c2's per-request data must still be complete in the rehearsal, else C10 is NOT RUN there too | §5; per path and repetition: new connections, requests, peak in flight, loop lag, cached prompt fraction; the direct path's raw RTT, headers and first-byte times; the gateway's per-request split from its log or "not available"; the paired TTFT differences; each repetition's c2 record (requests measured, joined, missing by reason, exact figures) and the pooled-p95 form of c2 (information, not gated); observations (measured differences only, no inferred cause). Beside the report, the records file `c10/c10-<phase>-<UTC>.json.gz`: every request's client times on both paths and the docker-stats timeline of every container over the whole item (§5) |
| C11 | Gateway p50 added overhead, per model | M1 item d's `overhead_probe.py` in the poolmgr container against the real pod (as m3-d), 400 pairs in 20 epochs of 20 (§9 Q10): each epoch on new connections on both paths (a new direct client; the gateway's pod connection replaced by a hang-up, checked on its connection counter), then 2 unmeasured pairs; which path goes first alternates. A counter window (no trickle). Nothing is subtracted from either path. The probe stops after the first epoch whose rotation was not verified (C11 fails then) | p50 < 10 ms (median of all gateway times − median of all direct times), the gateway's rotation verified in every epoch, the direct path one new connection per epoch | p50, p90, p99 of each path and of the paired difference, the direct connection's min_rtt per epoch, each epoch's p50 overhead, the gateway's overhead histograms and per-request split |
| C12 | No prompt text in any log, per model | Every prompt the driver writes carries a fresh canary (C1-C5, C17, C19's request loop, the trickle, and one request the engine refuses with a 4xx). C10's prompts are the Lab's, unchanged (a canary would change token counts), so the driver also samples 20 distinctive 40-character substrings from the C10 prompts it sent. Over SSH, `grep -r -c -F -f -` with all of them on stdin over `/var/log/loom/*.log`, `/opt/loom/proxy-venv.log`, `/var/lib/loom/*.log` and the `/var/lib/loom/ctl` directory; then M3's container-log scan (m3-i) on the box | 0 matches in every file; the refused request got a 4xx; `engine.log` is not empty and grew from C13's size on this pod (no size from C13: not measured, a failure; `--only` refuses C12 without C13). Only counts and sizes come back, never log text | File sizes, counts |
| C13 | Pod setup (README 1-3), per model | Over SSH: `python3` on sshd's `PATH` and on PID 1's (read with a filter that prints only `PATH=`; `/proc/1/environ` holds the pod-scoped key); `/opt/loom/proxy-venv/bin/loom-podproxy --help` as `loomproxy` (root passes any directory mode); `id loomproxy loomengine`; `stat` of `/etc/loom/proxy/*` and of `/opt/loom`, `/etc/loom`, `/etc/loom/proxy`; `ss -ltnp`; `HF_HUB_OFFLINE=1` in the engine's environ (filtered); the `allow` file | Both `python3`s are CPython 3.12 (the bundle is cp312, `bundle.py:63-72`), or the report says why the difference is harmless; uids 10002/10003; files 600 `loomproxy`; `/etc/loom/proxy` 700 `loomproxy`, `/opt/loom` and `/etc/loom` root's with o+x and no group or other write; engine as `loomengine` on `127.0.0.1:8000` only, proxy on `0.0.0.0:8443`; `allow` holds exactly `<EIP>/32`; `engine.log`'s size is read (C12 judges its growth from it). Implied by readiness, and recorded: `engine_isolation ok` (the bootstrap fails without it: `start_engine` in `bootstrap.py`) and the venv install (the proxy runs from `/opt/loom/proxy-venv`) | Versions, paths |
| C14 | sshd and lease (README 4a-b), per model | Over SSH: `authorized_keys` and `/var/lib/loom/sshd_config`; a throwaway key is refused; read `/run/loom/lease` across one renewal (overlapped with C10); `loom_poolmgr_lease_renewals_total`; the S3 record | One authorized key, the manager's; `PasswordAuthentication no`, `AllowUsers root`; throwaway login exit 255; the epoch moves and equals `serving_pods.lease_until`; renewals `error` stays 0; `serving/leases/<pod id>` has `lease_until` = `serving_pods.lease_until` and is at most `lease_renew_every_s` + `reconcile_every_s` + 30 s (345 s) old (a failed write only logs a warning, `manager.py:1511-1514`, and the live reaper would then reap the pod at 2 h) | Epochs, record age |
| C15 | The pod terminates itself at its lease (README 4c), 8B only, the session's last pod step | On C6's replacement: stop the trickle, delete the wake key, `docker stop` the poolmgr container (as m3-s does with billing, `m3_acceptance.py:399-409`; the `acceptance` image has the docker CLI only, no compose plugin, `Dockerfile:8-10`). Before the stop, from the poolmgr container over the manager's pinned SSH, `m4_pod_checks pod-clock` measures θ = the pod's clock − the box's: six rounds of one line each over one session, the round with the smallest round trip bounding θ in [θ_lo, θ_hi]. With no key in the container, the driver detects the end by TCP connects to the pod's public SSH and 8443 ports every 10 s, then every second from 30 s before the epoch (both ports at once, 1 s timeout), until three rounds in a row are refused or time out. Then `docker start` poolmgr and confirm with `list_pods()` in it. If the pod still answers at lease epoch + 120 s: `docker start` poolmgr, `loom-poolmgr stop`, `RunpodApi.terminate_pod` from the poolmgr container, and C15 fails | The pod is gone at or after its lease epoch, judged in its own time and conservatively (§9 Q11, no fixed allowance): the last answer + θ_lo ≥ the integer epoch the pod holds (a sufficient condition, not a necessary one: a pod that terminated itself within about a second plus the round trip of its epoch can fail it although it acted correctly; such a fail is a fail, never explained away, and the rule changes only to one that measures this at least as strictly); also gone ≥ epoch − 5 s (box time; the old rule's inequality, kept as a necessary condition); gone before epoch + 120 s in box time and gone + θ_hi before it in the pod's. θ not measured: C15 fails. After the restart, adoption marks the row terminated by `runpod` and deletes its lease record; no new pod. H1 fires while poolmgr is down: expected, noted | Lease epoch (and the pod's integer epoch), θ_lo, θ_hi, the round trip, last answer and gone times |
| C16 | Metric names and GPU fields (README 5), per model | `/metrics` through the proxy; `nvidia-smi` over SSH | `vllm:num_requests_running`, `vllm:generation_tokens_total`, `vllm:prompt_tokens_total`, `vllm:num_requests_waiting`, `vllm:time_to_first_token_seconds`, `vllm:e2e_request_latency_seconds` exist; GPU name, count, driver and CUDA version parse and match the pod's `gpu_type_id` and count. The manager checks `engine_isolation` and drops the other `loom-sys` lines (`start_engine` in `bootstrap.py`), so the driver reads gpus, driver and CUDA version itself | KV-cache and prefix-cache metric names present (for M5) |
| C17 | SIGHUP during a stream (README 6), per model | Over SSH read `/opt/loom/proxy-venv.pid` (`serve_bootstrap.sh:132`). A stream with `min_tokens` = `max_tokens` = 2000 (about 50-60 s; the manager pops the command on its next 15 s tick, then delivers over SSH); after 5 chunks `loom-poolmgr rekey --model <m>`. Read the pid file again after `[DONE]` | The stream reaches `[DONE]` with no error, row `ok`; the pid is unchanged and the process alive; `/opt/loom/proxy-venv.log` has `reloaded certificate, key, client CA, token and allowlist` (`proxy.py:545-548`) timed between the stream's first chunk and its `[DONE]`; the manager logs `admin rekey: new server certificate on pod <id>` (`manager.py:1004`; it does not log the proxy's pid: `deliver` in `bootstrap.py`); a fresh TLS connection sees a new serial and `notBefore`; a new request returns 200 | Serials, first chunk, reload and `[DONE]` times |
| C18 | Teardown verified, after each session and in the teardown | `loom-poolmgr stop`, then from the poolmgr container `list_pods()`; `serving_pods`; the lease prefix; the serving balance and RunPod's per-pod bill (`m4_billing_ops`). The teardown is two runs (§9 Q17, D9): `teardown-money` in the M4 mode right after the last session (C18's money step for all of M4), then, after `loom-deploy apply --serving m3`, `teardown` in mode m3 (§3 step 5). **Manual**, at the stop (300 s; in the teardown, at the m3 run): the operator checks network volumes in the RunPod console (`RunpodApi` lists none), invokes the serving reaper with `{"dry_run": true}`, checks P1a/P1b. **Manual, later** (`loom-m4-acceptance c18-look --phase 8b\|70b\|teardown`, §9 Q16 and Q17, D7 and D8): a look at the serving account's billing page once it lists the hours RunPod billed; for the teardown also M4's late re-read (`--kind late`) | Pods `[]` and volumes none (the account is serving only); every row terminated with `terminated_by` and `terminated_at`; no record under `serving/leases/`; the reaper run has no error and 0 targets. **Money** (§9 Q16, D4-D6): the window is this session's C0 (its settled balance) or, for the teardown's money step, M4's baseline (`m4-start.json`). The driver reads every minute until the window is **settled**: the balance's drop equals RunPod's GPU + disk + CPU bill for the window's pods within $0.0001 (two separate RunPod pipelines agreeing; a spend rate of 0 or equal repeated reads are not settlement); still unsettled 2 h after the window's last pod was gone (the latest `terminated_at` of a pod RunPod can bill; a mock-backend row, data center `local`, never moves it, §9 Q17): FAIL, and a read taken after that bound never counts as settled, even when it agrees (its time is taken when the read has returned). On the settled drop: over-count (the driver's accrual − the drop) ≤ max($0.05, 2% of the accrual) (D4), else C18 fails and the accrual is fixed (§9 Q11); under-count (the drop − the accrual) ≤ max($0.005, 0.5%) (D5). A pod RunPod billed in the window that no `serving_pods` row holds fails. Every read's summary and each distinct RunPod answer whole (the per-pod records; no key or token) go into the report. The `earlier_session_lag` line items are retired: every C0 reads a settled balance, so no earlier charge lands in a window. **The look** (D8, "When the page shows the hours", §9 Q17): its answer gives who looked, when, the hourly rows the page showed (each UTC hour start with its Total as shown; never the date picker's range: a row for an hour that starts after the look refuses the answer), and whether a data-transfer line is there. `look_needed` names `hours` (each UTC hour in which RunPod's per-pod records hold an amount, not 0, for the window's pods, with RunPod's bill for that hour, every pod), `not_before` (the settled read) and `from`/`to` (the first such hour and the end of the last). A look decides C18 only if (i) the money half has settled and passed (C18 is `PENDING` only then; the look is from `not_before` on), (ii) every hour in `hours` is among the rows it lists, and (iii) each such hour's Total as shown is within $0.001 of `hours`: then PASS. A look made before the page shows those hours in full (an hour missing, or a Total below the bill by more than $0.001) is "not made yet": it decides nothing and a later look may be made. A Total above the bill by more than $0.001 is a charge the bill does not explain: FAIL, and so is a data-transfer line, on any look after C18. No look, ever: C18 stays `PENDING` and the session is incomplete (exit 4; the 70B's C0 and `verdict` take it as incomplete), never a pass. Every look is kept. **The teardown** (D9, §9 Q17): `teardown-money` (`loom-deploy` refuses it outside the m4 modes) checks no live row, every terminated row marked, RunPod's pods and the lease prefix empty, then the money half over all of M4 (from M4's baseline, the same settled rule, D4, D5 and the 2 h bound D6), and passes or fails; its report `m4-teardown-money.json` is the money step's record. `teardown` in mode m3 checks the mode m3 (else FAIL), no live row, every terminated row marked, and that record: it exists, is the driver's `teardown-money` report of this release and of this M4 start and baseline, passed, saw RunPod's pods and the lease prefix empty, was made after the last `serving_pods` row ended, and no row was created after it or is missing from its window (a row created later makes it stale). A failed record fails C18; none, or one that does not cover the teardown, leaves C18 NOT RUN (never a pass). Then the MANUAL half, and C18 waits `PENDING` for the look over the hours billed in M4's window and for **M4's late re-read**: made at least 25 h after the last pod of the last session was gone (the Global Volumes tab says its usage is billed about a day after it happens: 24 h, plus the page's hour of lag), showing no data-transfer line and no Global Volumes amount in M4's window, and the account balance unchanged from the money step's settled balance to the cent the page shows (the settled balance within half a unit of the last digit shown: the page rounds, it showed $47.56 for 47.5586753462). A late re-read showing any of those charges is a FAIL, whenever it is made after C18; one showing none before the 25 h is "not made yet". The teardown's C18 passes only when a look and the late re-read both passed, and `verdict` checks both again. After the last session the poolmgr runs the mock backend | Spend per session, every read, the settled balance and drop, RunPod's per-pod bill, over- and under-count with their limits, the hours the look needs, each look; for the teardown the money step's record and each late re-read |
| C19 | One pod CA rollover against a real pod, per model (§9 Q5: both models; the user approved $5 more for it, §6) | **Manual**: step 0 of [runbook-pod-ca.md](runbook-pod-ca.md) (make the new CA) is done before each session, free and off the clock: one new CA for the 8B's rollover and another for the 70B's, which starts from the CA the 8B's left in use. Steps 1-3 run in the session, after C10 (§3), while the driver keeps a light canaried request loop running; each `loom-deploy apply` in them passes the session's `--serving m4-<phase>` (P10) | A failed request passes only if it is a 503 `model_unavailable` sent and answered inside its step's measured restart window [S_n, E_n] (§9 Q11; the user chose M4-1's option A on 2026-12-06, §9 Q12) and carrying a `Retry-After` header whose value is an integer of seconds from 1 to 240 (the user, 2026-12-06, §9 Q12: a missing header, a value that is not an integer, 0 or over 240 fails C19, and the failure names the step and the value): S_n the recreated poolmgr container's `StartedAt` (after the step's prompt, a new container), E_n the last pool read before the pod showed up under a new token, plus the gateway's 1 s pool cache (the pool is read every 0.25 s through C19). Anything else fails C19: a failure before step 1 or after the last adoption, a 429, an exception, another code, a 503 outside its window, a 503 inside its window without a valid `Retry-After`, a step whose window was not measured. 30 s of the loop before step 1 and after the last adoption, every request 200, each stretch running on until it also holds 15 requests (slow answers space the sends out: at 0.45 s a send lands every 2.25 s, 14 in 30 s), and failing on its count after 90 s; each window holds a request; the loop never idles over 30 s. Each apply exits 0 with its gate true; the manager adopts the running pod after each restart (no new `serving_pods` row); the pod is re-keyed by the new CA; after the drop the manager trusts one CA (an unread trust fails). B20's logs: no trust marker in any manager's log or the gateway's: each manager's log is read after its step's adoption and again, from its step's prompt, just before the next step's prompt (the first manager's from C19's start), and the last manager's again after the final steady 30 s; a read that fails fails C19 (lines a manager writes between the next prompt and its recreation are not read: compose removes the old container); no gateway `upstream attempt failed` line for the model outside a window (it counts failed attempts, not their TLS reason, until the gateway logs the reason: a follow-up); no `TLS handshake with <EIP> failed` or `reload failed` line in the pod proxy's log, which neither rotated nor restarted | Requests and failures per step with send and answer times and each failure's `Retry-After`, each window, step times, log counts |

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

**C19's restart windows: what the 503s say (2026-12-06, after PR #82's review).** C19
(with PR #82) needs each 503 `model_unavailable` inside a restart window to carry
`Retry-After` with an integer from 1 to 240 s; the check is unchanged here, the product
changed. Before, the recreated manager published the model as `cold` with its
`cold_start_estimate_s` until adoption ended: `Retry-After: 240` on the 8B and 450 on the
70B, which fails C19 on the 70B and tells a client to wait 7.5 minutes for a pod back in
seconds. Now (contracts §10 "Restart gap"): while no manager runs, the hash left behind
still routes to the running pod; from the new manager's first publish until the pod is
adopted the model is `warming` with reason `adopting` and `Retry-After: 15` on both
models, ahead of any hold; the model is published `ready` as soon as its own pod is
adopted. One adoption has 120 s in all (`ADOPTION_DEADLINE_S`), so clients hear 15 s for
at most about that long; a pod not adopted by then is failed. A failed adoption fails C19
anyway (the pod is not adopted); the model then says `cold` with the cold-start estimate.
Why 15 s: the 8B's three C19 restarts on release 9cf1e8d (2026-12-05) took 3.8, 3.4 and
3.1 s from the new manager's first log line to its `adopted pod` line (the manager's log
in CloudWatch). The manager now logs each adoption's time (`adopted pod <id> (<model>) in
<s> s`) and C19 records it per step as `adoption_s` (information; no pass rule reads it).
The 15 s answer was first measured live in the 8B session of 2026-12-09 on release
24324b4 (on the box from 2026-12-07 to 2026-12-10; B20's mock run there had no running
pod to adopt, the mock pods dying with the old manager): all four 503s inside the restart
windows carried
`Retry-After` 15, and the adoptions took 2.5, 2.4 and 2.5 s; that C19 is PASS by the driver
and partly in the record, for the proxy half of the trust scan
([phase1-m4-acceptance.md](phase1-m4-acceptance.md), "C19 in detail").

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
Each sample carries when its SSH call started (`t_s`) and when it returned (`t_end_s`), and
`smi_calls` lists every call with both (a failed one with no samples) and the pod's own
clock just before and after `nvidia-smi` ran (`date +%s.%N` in the same script), so a slow
SSH call shows as a gap instead of hiding inside the 5 s spacing, the pod sampler's lines
(same clock) line up with each call, and `pod_clock_offset` bounds the pod's clock against
the driver's (§9 Q13). Not a pass rule.

**Pod-side records (no gate; §9 Q13).** The user's decision D2 of 2026-12-09: the next 8B
session records on the pod why the engine paused (release 24324b4's session saw two
engine pauses of about 7.5 s and 3.3-4 s in gateway windows G0 and G1, with no engine log
kept). None of this is read by a pass rule, and none of it changes C9's, C10's or C12's.
- **The pod sampler** (`services/poolmgr/src/loom_poolmgr/scripts/pod_sampler.py`),
  started by serve_engine next to the engine as `loomengine`, `nice -n 19`: one JSON line a
  second in `/var/log/loom/podstats/podstats.jsonl` with every line of one long-running
  `nvidia-smi --query-gpu=... -lms 1000` loop since the last (utilisation, memory,
  temperature, power, SM and memory clocks, pstate, the clock event (throttle) reasons
  bitmask; persistence mode once), the engine's own `/metrics` (`vllm:num_requests_running`,
  `_waiting`, `num_preemptions_total`, `kv_cache_usage_perc`, token counters, and the `_sum`
  and `_count` of the TTFT, inter-token, end-to-end, queue, per-request preemption and
  per-step token histograms; with when each scrape started and how long it took; every
  `vllm:` name once), the engine cgroup's `cpu.stat` (`nr_throttled`, `throttled_usec`),
  memory and pressure, the CPU quota and CPU set once, the host's pressure, CPU line and
  load, each engine process's CPU ticks, state, threads, memory and major faults, each of
  their threads that ran, waited or changed (CPU ticks, ns on CPU and ns waiting to run, from
  `schedstat`), and every 5 s the files written under the engine's home and /tmp (compile
  caches). Each line also carries the sampler's own cost: its CPU so far, its ended
  children's and its `nvidia-smi` loop's ticks (`self`), the line's scheduled time
  (`slot`), how late it woke for it (`late_ms`) and how long the line took (`took_ms`), so
  its share of the pod's CPU and of the cgroup's quota can be told apart from the
  engine's. serve_engine says once the first token is served whether it still runs
  (`loom-sys sampler_alive`). At most about 2 x 32 MiB on the pod. What it records
  follows the read-only research on vLLM 0.30.0 pauses of 2026-12-09 (operator notes,
  not in the repository);
  its per-thread `py-spy` dump and `VLLM_GC_DEBUG` are not done (the second changes the
  pinned engine environment: the user's call).
- **The pod's logs on the box**, in `/var/lib/loom/poolmgr/pod-logs` beside the proxy
  logs (`loom_poolmgr.podlogs`): the engine log, the proxy log, the sampler's files and,
  when the pod lets `dmesg` be read, its GPU driver (`NVRM`, `Xid`) lines,
  copied by the driver at the end of C9 and of C12 (C12 is the last item on the 8B's first
  pod before C6 terminates it from outside the manager, which then cannot reach it), and
  by the manager before it terminates a pod it can still reach. A copy is never known to
  be complete (the pod ran on); C9 and C12 record each copy's files, sizes and sha256, and
  a failed copy is a note, never a failure. C9's copy runs after C10 has ended, inside the
  driver's wait for C9 (`manual_timeout_s` + 120 s): it is cut to what is left of that
  wait less 30 s, and not made when too little is left, so it can never make C9 "did not
  return". Only regular files are read (a link, FIFO or device in their place is refused
  and named), each read bounded by its cap. Pods RunPod loses (C6's kill, C15's lease
  end) are not copied by the manager; C15's pod's logs are not copied at all.
- **The gateway's event-loop lag** (`loom_gateway.loop_lag`): one `event loop lag` log
  line every 10 s with the p50, p95 and max of how late a 100 ms sleep woke, when the
  worst tick ended, the process's CPU over the window and its garbage collections; and
  one `gc gen2` line per generation-2 collection (its start on the wall clock, length,
  the collecting thread's CPU time and context switches, counts; fields in
  `docs/runbook-platform.md` §10, "The gateway's garbage-collection lines").

What these read is the 8B's evidence for a cause; C10's verdict stays its pass rules'
(§4). The sampler's 1 s `/metrics` scrape and its `nvidia-smi` loop run on the pod during
C10 too. Its own CPU is recorded in each line; what its scrape costs vLLM's API server
loop (which serves both of C10's paths) is not measured.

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
| Pod time, 3 repetitions on each path (§9 Q10) | up to 36 min | up to 31.5 min |

The Lab's load generator ran on the pod over loopback, so its TTFT has no network in it;
M4 adds the gateway, mTLS and the RTT. The served config also differs by
`--enable-prompt-tokens-details` (plan §9) and the gateway asks for usage on every chunk
(plan §8). The report lists these with a miss as known differences, not as measured
causes. The engine's own `vllm:time_to_first_token_seconds` and
`vllm:e2e_request_latency_seconds` over the window are recorded too; their quantiles are
interpolated inside vLLM's 250-500 ms buckets, so only their means are exact, and no
verdict or cause is drawn from them.

**Two paths (§9 Q10).** The Lab's run came from another host, without our gateway or
network path, so a miss against it alone cannot say whether the gateway costs too much.
Each repetition therefore also runs straight to the pod, in the same session on the same
pod, interleaved in pairs that send the same requests at the same times (gateway,
direct; direct, gateway; direct, gateway: each path has the same mean position as in
direct, gateway; gateway, direct; direct, gateway, so the engine's drift falls on both
paths, though not exactly evenly, and no gateway repetition follows another, see
"Keep-alive on both clients"). The direct path is `m4_c10_direct` piped into the poolmgr container: the
bench's open loop with the manager's client certificate (TLS 1.3, SNI = the pod id, the
pod token), the body the gateway would send for the same request (usage on every chunk,
an explicit `max_tokens`: C0 refuses a set without one), and a fresh `cache_salt` per
repetition so that one path's prompts never warm the engine's prefix cache for the other
(the gateway refuses `cache_salt`; a pod that refuses it fails the preflight). Its
requests bypass the gateway, so they are not billed; their pod time is in the session's
cost. Its transport times each request: TCP_INFO min_rtt of the connection that carried
it (raw samples, so (a)'s RTT term is an exact percentile, not a bucket), the response
headers and the first byte from when it went on the wire. The gateway's own split (its
request log: time to the pod's headers, first byte, first token, pre-dispatch, new
connections, min_rtt) is read for each gateway window by the field names of the release
that fixed its connection reuse, and recorded as "not available" on a release without
them (on the box `docker logs` reads Docker's local cache of the awslogs stream).

**Keep-alive on both clients.** Both paths' clients keep their connections alive (60 s
idle, below the gateway's and the pod proxy's 75 s), as Caddy keeps its connections to the
gateway (32 idle per host by default, so at the 70B's 56-85 streams in flight production
also opens some). Before §9 Q10 the bench closed its connection at `[DONE]`, so every
request paid a new connection; it now reads the body to its end (at most 3 s), and the
Lab's future runs keep idle connections 4 s (below uvicorn's 5 s). C10 records each
path's new connections in each window, the gateway's upstream ones from its connection
counter, and (r) compares them per pair: both pools start cold, see the same arrivals and
keep idle connections 60 s. The direct generator is a new process each repetition; the
gateway's pool idles out (60 s) during the direct repetition before each gateway one
(255 + 60 s or 180 + 90 s), and the first gateway repetition follows only the preflight's
3 streams, one connection. Before the review of 2026-12-05 the order was direct, gateway;
gateway, direct; direct, gateway, so the second gateway repetition began seconds after
the first with its peak pool, while the direct one began cold: not like-for-like for (b)
and (r). The trickle runs during C10 and may keep one gateway connection or add one to the
gateway's count; the slack covers it.

**The verdict (§9 Q11, the user's decisions of 2026-12-05).** Each rule is judged on its
own inputs, in this order:

1. **Product events are misses**, whatever else was measured: the gateway container at its
   CPU limit (3 samples in a row at ≥ 95% of a core: "gateway CPU-bound"; the gateway is
   the thing under test, and a lagging client only lowers its load); the gateway's
   connection counter going back (a restart) or its client certificate changing in a
   window (a TLS reload opens a new pool); the gateway not answering its metrics page (a
   refused, timed-out or broken connection); the ready pod changing or missing within the
   attempt; the gateway's 5xx over 1% of its measured requests; a gateway repetition that
   did not run.
2. **A rule missed on valid inputs is a miss**, whatever is invalid elsewhere: (c) on the
   gateway path's client; (a) on the direct path's; (r) on both connection counts; (b) on
   both clients and the like-for-like rules. A (b) or (r) miss also stands when its only
   invalid inputs make it easier to pass (a direct generator at its CPU limit or whose
   loop lagged more than the gateway client's, a gateway with more cache hits, a direct
   path with more new connections): the miss is then more certain. The direct path's
   other client problems (saturated, send lag, a figure missing, a repetition failed or
   not run) can move D either way: (b) is then invalid, not a miss (rule 3).
3. **Otherwise an invalid input makes the attempt invalid**, the only kind re-run, once.
   The user's list: the test client fell behind (`client_saturated_count` > 0, send lag
   p99 > 50 ms), the `acceptance` container at its CPU limit, a missing stats sample (a
   gateway repetition's docker-stats record must hold every planned sample, each with
   the `gateway` and `acceptance` containers, none more than 10 s from the next). Mapped
   onto it by the implementation, as test-client causes or missing measurements: no
   send-lag samples; a figure the direct script must print missing (saturation count,
   send lag, its start time, its CPU slices and their times, its connection and loop-lag
   figures); the direct generator's CPU slices not covering the window, or 3 slices of
   5 s in a row at a core (its own CPU: the poolmgr container also runs the manager, so
   its `docker stats` is recorded only); the direct path failing (the test instrument: a
   pod that does not answer also fails the gateway path's (c)); the direct path's
   like-for-like rules (loop lag p99 above the gateway client's by more than 1 ms, a
   prefix-cache hit share above 2% or the gateway's above the direct path's by more than
   1 point, the direct path opening more new connections than the gateway + the slack or
   more than 0.25 per request); the gateway's metrics page not read for a client-side
   reason; a figure a rule needs missing on either path (a new-connection count, a
   loop-lag p99, on paid runs the cached prompt share): a rule that cannot be checked is
   never passed.
4. **Otherwise c2 without its per-request data makes the attempt not run** (§9 Q14): C10
   is NOT RUN, never a pass, and not re-run (c2 adds no invalid trigger).
5. Else pass.

So a pass needs every rule passed on valid inputs and no product event: everything the old
rule needed on the same data (the tests check it on 1,536 combinations of raw facts, and
the loop over every sequence of up to three attempts, against a frozen copy of the old
rule). A late start of the direct generator is recorded, not invalid: its window is taken
from its own start. The
pod proxy's upstream pool keeps idle connections httpx's default 5 s (vLLM's own
keep-alive is also 5 s by its documentation, not read on a pod), so the engine can close a
connection just as the pod proxy reuses it. Since the fix for the owner's answer to
question 8 of the direct-path decision (PR #153), which changes the pinned pod proxy
bundle (`config/serving-artifacts.lock`), when a request to the engine fails with a TCP reset or
a broken pipe (httpx's `ReadError`) before the engine's response head is complete, the
pod proxy sends it once more on a new connection, once only;
`test_podproxy_engine_reset.py` reproduces that case with a stand-in engine that resets a
reused connection with the request unread. A reset usually means the engine had not read
the request; if it had (an abortive close, or a reset partway through the response head),
the engine runs it twice. What it costs: a request whose first send succeeds gets no added
work. A request sent once more takes the failed attempt's time plus a new loopback
connection and a full resend; when the second send succeeds it answers 200, not 502, so in
C10 and C11 it shows as a slower success, not as an error. How much slower on a pod is
not measured. Every other failure before the response head (a clean close without a
response, a refused connection, a timeout, or the second attempt failing) still answers
502 (503 on `/health`). What caused
the three 502s of the probe of 2026-12-11 (pod ta27y2xbmrnjqn, release 2bf3a65) is not
measured: the fix covers the reproduced case only, so an occasional 502 from another cause
can still hit either path.

The gateway path's generator runs in the `acceptance` container against
`http://gateway:8080/v1`, so the Caddy hop (m3-d measures it) stays out of the gated
figure; since §9 Q14 as a child process of the driver, not inside it. It shares the box's 2
vCPUs with every service (a t4g.medium, 4 GiB, up to 2026-12-10; a c8g.large since, §9
answer 19). A run where the client fell behind
(`client_saturated_count` > 0, or send lag p99 above 50 ms) or the `acceptance` container
sat at its CPU limit is invalid, not failed; the gateway at its CPU limit is a miss (§9
Q11). The driver records per-container CPU (`docker stats`, every 5 s) and the gateway's
overhead histogram over each window; a missing stats sample makes the attempt invalid. The test tenant (as
M2's `_tenant`, `m2_acceptance.py:98-125`) gets $20 of ledger credit (no real money) and
raised limits (`Db.raise_limits`): the defaults (120 rpm and 16 in flight per org) refuse
the 8B's 133 rpm and the 70B's ~60 streams in flight. The load uses about $2 of credit.

**One client program on both paths (§9 Q14, c3).** Until 2026-12-09 the gateway path's
open loop ran inside the driver's process, next to its observer threads (docker stats,
metrics snapshots, the 1 s checkpoints), while the direct path's ran as its own process.
Now both paths run `m4_c10_direct`, the same program, a new process for every
repetition and preflight: the same bench open loop, the same transport
(`TimingTransport`: when each request went on the wire, its headers, its first byte, its
connection's TCP_INFO min_rtt), the same 60 s keep-alive and pool size, the same pacing
(the arrival schedule from a `start_at_unix` the driver sets) and the same send-lag and
loop-lag accounting. The gateway path's is the driver's child (`python -` with the
program and its data on stdin, the tenant's key in the data, never in argv), with a 10 s
start lead (the direct path keeps its 20 s: its program text goes through `docker exec`
into another container); the lead is counted inside its repetition's 30 s overhead, so
C10's planned length is unchanged (§6). The gateway path's invalid rules are the ones it
had: its client's saturation and send lag, the `acceptance` container's CPU (the child
is in that container's cgroup; under `rehearse --local` its CPU slices are added to the
driver's), the docker-stats record; its CPU slices are recorded only. A client that fails
or prints none of the figures the in-process generator always had fails C10, as that
generator's crash did; it is never an invalid attempt (D3 adds no invalid trigger). So
does a gateway client whose t0 came more than 0.5 s after its planned start: the window's
observer (docker stats, the metrics snapshots behind (r) and (c)'s RTT term, the CPU and
restart checks) is anchored to the planned start, and the in-process generator shared
its t0, so the two could not drift apart before. The order, the windows, the observers
and every other rule are unchanged.

**Rule c2 (§9 Q14).** (b) compares TTFT p95s, which hold the engine's time; c2 compares
the part of each request's TTFT outside the pod round trip. Per request: the client's
TTFT (first content chunk minus the send) minus the pod round trip's first byte, timed
from when the request went on the wire: on the gateway path the gateway's own
`upstream_first_byte_ms` from its request log, joined by the request id the gateway
answers with (`X-Loom-Request-Id`); on the direct path the direct client's first byte
minus its wire time. The requests are those behind the client's TTFT p95 (not warm-up,
ok, with a first token). Each repetition's exact p95 (bench `percentile`), combined over
the repetitions as (b) combines TTFT p95s (bench `log_mean_ci`, geometric mean): gateway
≤ direct + 10 ms. The log is read up to the window's end + the drain + 30 s, so a request
sent in the window and settled in the drain is joined; the gateway split and (c)'s RTT
samples keep the lines settled by the window's end + 30 s, as before. A request id not in
that read is looked for once more in the same range 5 s later (Docker's log copier may
lag): the same evidence read again, not a new measurement. The gateway path's preflight
checks both halves of the join before any load: the client read the gateway's request id
for each of its 3 streams, and each of those ids is in the gateway's log with its
`upstream_first_byte_ms` (an unreadable log, or a release whose gateway does not log the
field, fails C10 there, not after a paid load). c2's inputs'
validity is (b)'s (the same clients, the same pairs): it adds a miss or nothing, never an
invalid attempt; the tests check this over every combination of raw facts. A measured
request without its value on either path (not in the gateway's log, no request id, no
wire or first-byte time) makes c2 not run, and C10 NOT RUN. The report also records the
other aggregation, every repetition's requests pooled into one p95 per path, as
information only (not gated). In the rehearsal c2 is recorded, not gated, as (b); its
data must be complete there too. Applied to the 8B session of 2026-12-09 (release
24324b4) by `scripts/m4_c10_c2_stored_data.py`: its report holds no per-request client
records, so c2's p95 form cannot be computed; the mean form (client TTFT mean minus pod
first-byte mean, gateway minus direct) is 12.15 / 11.13 / 11.16 ms against 10, which is
not c2's verdict. The FAIL of 24324b4 stands.

**What C10 stores.** Beside the report, `c10/c10-<phase>-<UTC>.json.gz` in the
acceptance directory (mode 0600; not `m4-*.json`, which the verdict reads as reports):
every repetition's per-request rows on both paths (send, wire, headers, first byte, first
token, last token, end, prompt, completion and cached tokens, status, HTTP status,
warm-up, new connection, the connection's min_rtt (a duration in ms) when the response
headers arrived (information only, never a rule input; on the gateway path it is the
round trip to the gateway on the Docker bridge, not to the pod; absent from the records
of releases before this field), the request id: the gateway's on its path, the client's
own on the direct path), in ms from the repetition's t0 (the transport's times converted with
the open loop's t0 bounded from the sends, within µs), and the whole item's
`docker stats` timeline of every container on the host (time-stamped CPU % and memory):
the window observers' samples (one every 5 s in each measured window), and between
repetitions (preflights, log reads) a sample every 5 s. A repetition holds the gap
sampler from before its client starts until it exits (a gap sample in flight ends first):
no `docker stats` runs in a repetition's start lead, warm-up or drain, and never two at
once, so C10 adds no load to the box under test beyond the window observer's, as before
2026-12-09. Those spans are listed in the file (`held`): not sampled, by design. No prompt, key or token. The report
holds the file's name, sha256, size and counts; a failed write is noted and leaves the
verdict as it is. Its size is estimated at about 1 MB uncompressed for the 8B's six
repetitions (not measured yet).

**The rehearsal's C10 (§3 step 1).** Free: mock pods on the box, mode `m3`. It exists so
the gateway path can be measured against the direct path at C10's load on the box's own
CPU before a paid session. Since 2026-12-09:

- **Load.** One pair (gateway, then direct) of the 8B set's rep 2, the 8B session's
  pause-free repetition: its own requests at its own arrival times, at the set's rate and
  window (2.213 req/s, 255 s with 45 s of warm-up, 60 s of drain). Before 2026-12-09 the
  rehearsal sent rep 0's first requests at 0.5 req/s for 90 s.
- **Same code as the paid C10.** The same client program on both paths, the same
  preflights, records file, per-request rows, (b) and c2 computation (`m4_c10_judge`).
  Nothing in the paid sessions' C10 changes: no limit, no rule, no invalid trigger.
- **The mock engine at the 8B's C10 shape**, for C10 only. Before C10's preflights the
  driver sets the ready pod's mock engine (`loom_bench.mock`, inside the poolmgr
  container) through `m4_mock_engine` and the mock's `/mock/timing`; after C10, whatever
  the outcome, it reads the step clock's statistics and puts the old timing back. The
  shape comes from the 8B session on 24324b4 (C10 gateway rep 2, the gateway's request
  log, 611 requests): one decode step of 37.75 ms for every running stream (the median
  TPOT), never lengthened by a prefill; each request's first token on the first step
  after a delay of 59.85 ms + 0.076 ms per uncached prompt token (the session's pod
  first-token time fits 116.47 ms + 0.0760 ms per prompt token; the mock adds 1.5 steps
  on average); token counts and arrivals from the requests themselves (rep 2, each
  `max_tokens` with `ignore_eos`). An engine not found, or one that did not take the
  shape, fails C10 before any load (not measured, never a pass).
- **`cache_salt`.** The mock now honours it as vLLM does (the salt goes into the first
  prompt block's hash). Before, it ignored it: the direct repetition, run after the
  gateway one with the same prompts, found them all in the prefix cache and skipped their
  prefill. That is why the rehearsal of 2026-12-08 recorded (b) at 232.7 ms on the
  gateway path against 41.9 ms on the direct path.
- **What it records.** `rehearsal.c10_forms`: the (b) form (each path's TTFT p95 per
  repetition and combined, and the difference) and the c2 form (each path's p95 outside
  the pod round trip per repetition, with its population and joined count, combined, and
  the difference), the pooled c2 form, and the labels. Both forms are "recorded, not
  gated": a rehearsal label never says pass for a check it did not make (PR #92). Whether
  the rehearsal's own verdict should gate them at the paid limits is the user's decision,
  not made here. What the forms do to the paid 8B is set outside this spec, by the user:
  for PR #113 on 2026-12-09, "Record, and stop to ask (Recommended)" ([PLAN.md](PLAN.md),
  Decisions, "After the failed 8B on 24324b4 (2026-12-09)", item (15), not this spec's §9
  answer 15). On 2026-12-10 at about 10:48Z, in standing answers for while they were away
  (about 5 to 6 hours, by the user's note), the user wrote: "Go for the
  paid 8B only if the rehearsal's numbers are at or under 10 ms. Over 10 ms: no paid run;
  continue the gateway fix work in the test rig, merge nothing." ([PLAN.md](PLAN.md),
  Decisions, row "M4 on release a0f7154 (2026-12-10)"). (a) and
  (c) need the Lab: "not measured". With the forms: which attempt they come
  from (`attempt`, from 0), its verdict and invalid reasons; each repetition's loop-lag
  p99, prefix-cache share and mock step clock; and `like_for_like`: what the paid C10's
  like-for-like guards on (b) and c2 (the loop-lag asymmetry, the prefix-cache shares)
  would have said of each pair. The rehearsal does not apply them (they guard (b), which
  it does not gate); a non-empty list means that pair's forms were not like-for-like by
  the paid rule. `mock_engine`: the shape, the timing it replaced, whether it was put
  back, and the step clock's statistics since the last repetition's start (steps, slips,
  the latest and mean lateness of a step's start). Each repetition's own are in its
  `mock_clock`: the driver sets the shape again at each repetition's start (which starts
  the statistics again) and reads them at its end, so a mock that could not hold its
  37.75 ms step on the box shows, per path.
- **Gated as before:** errors, (r), the preflights, the invalid rules and the product
  events (a gateway at its CPU limit is a miss here too). New, rehearsal only: a
  repetition over which the mock engine did not keep the 8B's C10 shape (not reset at its
  start, or not at the shape when read at its end) makes the attempt invalid (re-run
  once; never a pass).
- **Length.** C10's step is planned at 740 s (2 × (255 + 60 + 30) + 20 + 30 s of
  preflights), up from 600 s. The rehearsal's steps total 1760 s; its 3600 s box holds
  them and two C10 re-runs (3240 s).
- **What it cannot show.** The mock is not vLLM: no queueing tail (the fit's residual p95
  is +115 ms), no prefill that lengthens a step, no engine pause, and its tokenizer is
  not Qwen3's. The pod runs on the box, inside the poolmgr container: there is no
  internet round trip (the 8B's was 33-53 ms), and the mock engine, its proxy and the
  direct client share the box's 2 vCPUs with the gateway, which a real pod does not. The
  rehearsal's numbers are a check on the gateway's cost at C10's load, not a forecast of
  the paid C10. A rehearsal never turns a paid FAIL into a pass; the FAIL of C10 and C18
  on 24324b4 stands.

## 6. Cost and cap

**M4's money from 2026-12-11 (§9 answers 23 and 24).** The driver's cap and the user's
total for all of M4 are one number, **$52.50** (`M4_CAP_USD`; they were $35 and $48), and
the M4 serving files' guard is **$29.50** (`monthly_cap_usd`, `SERVING_GUARD_USD`; it was
32.5). Who needs each number, and where it comes from:
- *The cap.* The driver needs it to admit the next session's whole plan on top of
  M4-to-date (C0, and the budget before each step, §3). It comes from the option the user
  chose: "the most the $50 balance plus $2.50 of bench-paid smoke can back". The smoke
  runs count in M4-to-date, but the bench account pays them, so they never lower the
  serving balance: $50 + 2 × $1.25 = $52.50. C0's balance check is unchanged: at most $50,
  at least the session's plan.
- *The guard.* The pool manager needs it: it is the only check on the creates the
  manager starts itself (the second pod after a failed bootstrap, a replacement for a
  lost ready pod), which the driver does not price. It lies between two bounds. At least
  $29.06: a 70B C0 passes only with a balance of at least the 70B's plan, $23.87, so the
  serving spend is then at most $50 − $23.87 = $26.13, and the 70B's wake needs one
  reservation on top, $8.78 × 1200 s / 3600 = $2.9267 (the guard reserves the listed price
  for `lease_ttl_s`, `spend.py`): $29.0567. At most $29.5779: one lost-manager case ends at
  most at the guard + $20.1733 ("Lost manager" below), and (G + $20.1733) × 1.005 ≤ $50
  keeps RunPod's bill inside the $50 balance even 0.5% above the count (C18's limit).
  C0 and the probe refuse a serving file whose guard is not exactly $29.50.
- *What the user accepted with the guard* (the option's description): "Cost: in a narrow
  case (the driver counting over 1.7% more than RunPod bills; measured 0.94%) a 70B start
  could be refused, which is recorded as a FAIL." A 70B wake is refused when the
  month-to-date count is above $29.50 − $2.9267 = $26.5733, and C0 admits a 70B at a bill
  of up to $26.13, so this needs the driver to count more than 26.5733 / 26.13 − 1 = 1.70%
  above RunPod's bill.
- *Looser and stricter.* Looser: the cap, so C0 and each step's budget check now admit up
  to $52.50 of M4 spend where they admitted $35 (the user's raise). Stricter: the guard
  ($29.50 where it was 32.5) and C0's check of it (exactly $29.50, where any value up to
  32.5 passed).
- The paragraphs below keep the figures of their dates. Where they name $35, $48 or 32.5
  as the rule in force, it is the rule before 2026-12-11 unless they say otherwise.

**The user's $48 (2026-12-05, §9 Q11; $52.50 since 2026-12-11, §9 Q23).** "i approve up to 48 dollar budget for this entire
section so if somethings need reruns you can go ahead and do them, as long as the budget
stays under that." The $48 covers all of M4: the FP8 smoke runs on the bench account, the
8B session of 2026-12-05 (release 9cf1e8d) and every re-run. The creates the manager
starts on its own and their accepted overrun stay governed by §9 Q8 as given (the $48
does not reinterpret it). The driver's cap
stayed **$35** (`M4_CAP_USD`) until 2026-12-11, with the serving files' 32.5 guard: the
driver refuses a step before M4-to-date would cross its open cap, and then M4 stops and
reports; raising the driver's cap is a code change for the user to merge. Re-runs within
the user's total ($48; $52.50 since 2026-12-11) need no new ask (this lifts §9 Q9's stop after the second slow-download failure), and a code fix still
stops for the user to merge and build.

The driver's cap: **$52.50** since 2026-12-11 (§9 Q23; it was $35), retries and the FP8
smoke runs included, once P5 holds, the same number as the user's total for M4. Before
that the user raised M4's standing approval from $20 on 2026-12-01: first by $5 for C19 on both
models (§9 Q5, $25), then to $35, the $5 for C19 and the rest retry headroom, with the
plan kept to about $25 (the estimate below and the worst case, $23.22, were under $25
until §9 Q10; the two-path C10 puts the worst case at $28.86, "Worst case" below).
CLAUDE.md's standing approval (`CLAUDE.md:62`) says so from the user's change of
2026-12-01 (PR #37, on `main`); agents run M4 under that text (C0's MANUAL half confirms
it).
Rates from plan §11: 8B $1.10/h, 70B $8.02/h (the 2026-10 accrual; $8.80/h from
2026-12-11, below), disk included. Plan
estimate: 8B 1.5 h $1.65 + 70B 1.5 h $12.02 = **$13.67**. At the M4 files'
`max_price_ratio` 1.05 the manager accepts up to about $1.16/h (8B) and $9.24/h (70B,
$8.78 × 1.05 + disk, rounded up to the cent; `PRICE_CEILING_USD_PER_H`); the worst case
below uses those. Before 2026-12-11 the 70B's row was $7.98 and its ceiling $8.42/h.

**The 70B's price from 2026-12-11.** RunPod's API (a public `gpuTypes` query, no key, at
2026-12-11 06:05:17 UTC) gave $8.78/h for a Secure Cloud 2x H100 SXM pod, stock "High";
`bench/prices.yaml` holds it since. With the 120 GB disk ($0.016439/h) the 70B's list
rate is $8.80/h (it was $8.02/h in plan §11's rates) and its ratio ceiling $9.24/h. The
table's 70B column below and the worst case keep the earlier figures as history; at the
new price they are: cold start $0.75-1.98; C1-C17 block $2.64; C11 $0.59; C10 both paths
$4.62 (and $4.62 for a re-run); C19 $2.20-3.08 (15-20 min at $8.80-9.24/h); C6 $0.15; a
session with no re-runs $10.94-13.05; the plan estimate for 1.5 h, $13.20, so M4's plan
estimate is 8B $1.65 + 70B $13.20 = **$14.85** (it was $13.67, above). The driver's
`plan` for the 70B is $23.87 (9300 s at $9.24/h; it was $21.75), the reaper's tail on
the 70B $23.10 (it was $21.05), and the guard reserves $2.93 per 70B create (it was
$2.66). Not known: whether RunPod's `cost` for a 2-GPU pod is per pod or per GPU
(`docs/runpod-v2-migration-spec.md`, D10); a per-GPU $4.39 is refused by the manager's
"looks per GPU" rule (it refuses below 3/4 of the listed price, $6.585/h).

| Step (list price unless noted) | 8B | 70B |
|---|---|---|
| Cold start | 3-7 min, $0.06-0.13 | 5.1-13.5 min, $0.68-1.80 |
| C1, C2, C4, C5, C12-C14, C16, C17 | ~18 min, $0.33 | ~18 min, $2.41 |
| C11 (20 epochs on new connections, §9 Q10) | ~3 min, $0.06 | ~4 min, $0.53 |
| C10, both paths (C3, C8, C9, C14's renewal overlapped; §9 Q10) | up to 36 min, $0.66 | up to 31.5 min, $4.21 |
| C10 re-run (only after an invalid attempt, at most one; a miss is a fail, §9 Q11; the plan and the boxes still hold two, so no money check is lowered) | 36 min, $0.66 | 31.5 min, $4.21 |
| C19, list to ratio price | 15-20 min at $1.10-1.16/h, $0.28-0.39 | 15-20 min at $8.02-8.42/h, $2.00-2.81 |
| C6 | replacement cold start, $0.06-0.13 | last step, ~1 min, $0.13 |
| C15 | up to 22 min on the replacement, ≤ $0.41 | not run |
| Session, no re-runs | about 97-117 min, $1.78-2.15 | about 75-89 min, $9.96-11.83 |
| Time box | 157 min | 135 min |

The C1-C17 block grew from ~15 to ~18 min for C5b (§4): the engine stops at the cut after
about 4k tokens at most, about 2-3 min at the 70B's ~30 tok/s for one stream, and less on
the 8B. That rests on the rehearsal's gate (§3 step 1: the cut came under 6 MB); without
the cut the 70B would make all 8000 tokens, about 4.5 min and $0.63, and a paid session
does not run at all unless the box's rehearsal C5b passed (C0 refuses, §3 step 1, §9 Q11). The 70B's box grew from 80 to 100 min to hold C19 and C5b with its two re-runs
(70 + 2 × 15 min); the 8B's 120 min already held its C19 (98 + 18 min with one re-run).
§9 Q10 (2026-12-05) grew both boxes again, to 157 and 135 min: C10 runs each repetition on
two paths (36 / 31.5 min an attempt) and C11 runs 20 epochs (3 / 4 min). Each box holds
the session's steps and one C10 re-run with the slack it had before (the driver's steps:
8B 7140 + 2160 + 120 s, 70B 5760 + 1890 + 450 s; before §9 Q10, 8B 6000 + 1080 + 120 s =
120 min and 70B 4650 + 900 + 450 s = 100 min, each holding one re-run, not two). A second
re-run is cut by the box, as before. The 70B keeps its 450 s for its cold start's spread
(C7 is planned at the worst, 13.5 min); a first draft cut it to 150 s to keep the 70B's
`plan` at the reaper's tail ($21.05). With 450 s, the 70B's 135 min and a 1200 s lease
(9300 s) are above the tail (9000 s), so its `plan` estimate is $21.75 ($23.87 from
2026-12-11, at $9.24/h, against a tail of $23.10).
The 8B's C19 already fit under $20; the $5 is what C19 on the 70B needs. P11's gate and
the lost-manager case below are unchanged by it.

**FP8 smoke** (§3 step 3, §9 Q7): `runpod-smoke-fp8`, estimate $0.93, worst case $1.19,
cap $1.25 (`runbook-runpod.md:111`), enforced by `bench plan` and the bench's budget guard.
It runs in the bench account, outside the serving account and its guard, so the serving
files' guard does not see it (until 2026-12-11 the guard, 32.5, was the $35 cap less the
caps of two runs, the smoke and at most one retry). Each run that got a pod is part of
M4's reported spend and of M4-to-date (§3), the failed one too, so it counts against the
cap ($52.50; $35 before 2026-12-11); a run that only waited for stock
and never got a pod (about $0) is not counted (§3 step 3). A run whose pods were all
refused before any engine started is not one of the two runs, but its cost (the bench's
estimate) is part of M4-to-date like any run's (§9 answer 20); it is not held out ahead,
so §3's check before each smoke run keeps the cap (§3, stop rules). Until a run has
happened, its $1.25 cap is held out of M4's open cap (§3: $2.50 before the first run);
since §9 answer 21 that holds after a pass too, while a counted run may still start for a
new 70B release. Refused or
misplaced FP8 smoke pods (the user, typed, read at about 2026-12-11T07:56:21Z, item 3,
exact: "Refused or misplaced FP8 smoke pods: count them in the bench's spend and in my
M4 total, by hand, as you recommended."): each such pod's cost counts in the bench's
spend and in M4's total ($52.50). Before PR #145 merged (2026-12-11T10:33:57Z) neither
counted a pod refused at create by itself: the bench terminated such a pod before it
became a host, so it accrued nothing, and the driver had no input for it. PR #145 adds
both: the bench's refused-pod spend rows (§9 answer 20, "The money") and the driver's
`--fp8-smoke-refused`, which adds the run's cost to M4-to-date. Where the code still does
not count a cost (a persistent volume's own charge, `spent_excludes`; a create whose pod
is not known, `unknown_creates`; C0 refuses both such records), the operator adds it to
both by hand from RunPod's billing (§9 answer 26; the operator's reading of the user's
"by hand"). The recommendation the user's words point to (the operator's, before the
answer): with PR #145 the driver counts them in M4-to-date, and if PR #145 does not
merge, the operator adds them to M4's total by hand.

**Worst case**, at the ratio's prices: the 8B for its whole box ($3.04, one re-run
included), the 70B for its whole box ($18.95, one re-run included), two failed 70B
bootstraps of 1200 s each ($5.62; `max_replacements_per_hour: 1` holds the model after the
second), and the FP8 smoke at its cap ($1.25): **$28.86**; a retried smoke adds up to
$1.25 more ($30.11). With the 8B session of 2026-12-05 already spent (about $1.22, its
C10 and C11 missed, §9 Q10), M4's worst case is **$30.08** ($31.33 with a smoke retry):
$4.92 under the $35 cap the driver enforces (`M4_CAP_USD`; $3.67 with the retry), and above
the ~$25 plan. From 2026-12-11, at the 70B's $9.24/h ceiling: the 70B's box $20.79
(8100 s), two failed 70B bootstraps $6.16 ($3.08 each), so $3.04 + $20.79 + $6.16 +
$1.25 = **$31.24** ($32.49 with a smoke retry); with only the $1.22 of 2026-12-05 spent,
**$32.46** ($33.71). That is not the money actually spent: it leaves out the 8B sessions
of 2026-12-09 and 2026-12-10. With M4 to date as it is, $3.6251 by the driver after
those sessions, the worst case is $3.6251 + $3.04 + $20.79 + $6.16 + $1.25 = **$34.87**,
$0.13 under the $35 cap then in force. With a smoke retry it is $34.87 + $1.25 =
**$36.12**, $1.12 over the $35 cap. The probe pod (cap $2.50, inside M4's $48, §9
answer 19) is also left out of both sums; its spend lands in M4 to date (`m4_probe`), so
with it at its cap the sums are $37.37 and $38.62. The driver refuses to start a step
whose plan would take M4 to date past its cap (C0 and M4's open cap, §3); it does not
stop money already being spent (§6, "Lost manager"). Under the $52.50 cap of 2026-12-11
(§9 Q23) all four sums fit: $17.63, $16.38, $15.13 and $13.88 to spare. The user asked on
2026-12-11 (read at about 06:12:43Z) for one proposal for M4's money as a whole ("the
driver's cap, the monthly guard and my M4 total"); the user's answers to it are §9
answers 23 and 24.
Until
§9 Q10 it was $23.22 ($24.47): the two-path C10 and C11's epochs moved the boxes by 37 and
35 min (+$0.72 and +$4.92). Before the 2026-12-01 decisions it was $19.17 under $20. C19 on
the 70B and C5b moved the 70B's box by 20 min (+$2.81), and the smoke adds $1.25. The $5
was approved for C19; the smoke and C5b fit in the same $25, and the raise to $35 is retry
headroom, not planned spend.

**A slow-download failure** (§3 stop rules, §9 Q9). `serve_engine.sh` measures the
download's rate at the end of every 120 s window from the second on (the larger of the
window's and the attempt's average); when, at that rate, the bytes left (of the
registry's `hf.size_bytes`, 72.7 GB for the 70B FP8) need more than 5/4 of the time to
its deadline less 60 s, it restarts the download once on the other transport and then
fails the start with the measured and needed rates. A 70B pod on a ~6 MB/s host then
fails about 8 min into `serve_engine` (two windows, the restart, two more), about 9-17
min after its create with the image pull: about $1.15-2.40 at the ratio's price instead
of $2.55-2.81 for the full 1200 s (from 2026-12-11, at $8.80-9.24/h: about $1.32-2.62
instead of $2.93-3.08). The worst case above still prices each of the two
failed bootstraps at 1200 s ($5.62; $6.16 from 2026-12-11), and it stays the upper bound: a failure of another
kind costs that, and so does a download somewhat short of the needed rate, which the
5/4 deliberately leaves to run and which then fails at the deadline. A re-run after
such a failure (§3) spends from the same cap under the same rules: $52.50 since
2026-12-11, also the user's total for all of M4 (§9 Q23); before it, $35 within the
user's $48 (§9 Q11).

**Bounds.** The guard refuses a create when month-to-date + listed $/h × `lease_ttl_s` > cap
(`spend.py:56-61`, `manager.py:1099-1110`); at 1200 s it reserves $0.36 (8B) and $2.93
(70B; $2.66 before 2026-12-11). It reserves the listed GPU price only, without disk (`manager.py:1100`), while the
row's cost adds disk (`manager.py:1304-1306`), so a lost manager costs at most one lease at
the row's price ($0.39 / $3.08 at the ratio; $2.81 before 2026-12-11). The guard counts this database's rows in this
UTC month (`spend.py:33-36`) and cannot see the FP8 smoke. C0 and the probe need the
file's `monthly_cap_usd` to be exactly $29.50 (§9 Q24) and at most $29.50 minus M4's
`serving_pods` spend in earlier UTC months. In a later month than M4's first, after M4
spend in an earlier month, both cannot hold, so C0 and the probe refuse until a code
change (the owner's yes) sets a new guard. (Before 2026-12-11 the file had to be at most
32.5 minus that spend.) The driver's own rule (§3) uses
M4-to-date, the smoke runs included, and counts each create for at least the reaper's
tail (2.5 h, "Lost manager" below). Stop and report before any step that could cross
the cap ($52.50; $35 before 2026-12-11); the driver's `plan` exits 3 instead of starting it, never a higher cap. `plan`
counts the session for its box and a lease, but at least the reaper's tail. Since §9 Q10
both boxes and a lease (8B 157 + 20 min, $3.422; 70B 135 + 20 min, $23.87, $21.75 before
2026-12-11) are above the tail ($2.90 and $23.10, $21.05 before 2026-12-11), so the box sets a full session's estimate and a shorter
selection lowers it, never below the tail. An exit 3 means stop and go to the user. M5's
serving file carries M5's own cap.

**Lost manager before the container starts.** The lease is enforced by `serve_start.sh`'s
watchdog inside the container (`serve_start.sh:58-75`). If the manager or the box is lost
while a pod still pulls the image, nothing on the pod ends it. The serving reaper then
reaps it once it is 2 h old with no lease record (`runpod_reaper_lambda.py`, `SERVING_MIN_AGE` and `LEASE_STALE_AFTER`) on its
15-minute schedule (`reaper_serving.tf:57`), so the first run that may reap it comes up to
2.25 h after the create. A failed run is not retried (`reaper_serving.tf:51`,
`maximum_retry_attempts = 0`): a listing oddity, a call timeout or a Lambda timeout makes
the run raise, and the next scheduled run is the retry. The bound counts one failed run:
up to 2.5 h × $9.24, $23.10 on the 70B, which crosses the $52.50 cap after more than
$29.40 of earlier spend (before 2026-12-11, with the $35 cap: 2.5 h × $8.42, $21.05,
and $13.95). Two failed runs in a row are outside it: P1a (reaper errors) reports any
failed run, and after a second the operator terminates the pod by hand. Until 2026-12-04
the bound
for this case was the account balance, held at most at M4's open cap (§3), so M4 as a
whole, the smoke runs included, still ended at or under $35. Since the user's decision of
2026-12-04 (§9 Q8, P5) the balance may be up to $50 and no longer bounds it, so the
driver does (CLAUDE.md: stop before a run that could cross a cap): its per-step rule and
`plan` count each create the driver starts (the wake, the 8B's C6 replacement) for at
least this 2.5 h (§3, "Before each step"; `REAPER_TAIL_S`), so no such create starts
that this case could take past the cap. Two kinds of create stay outside that rule,
because the manager starts them on its own and the driver does not price them:

- *A second create after a failed bootstrap.* The driver ends the session (§3), but a
  second create the manager started anyway is not a driver step.
- *A replacement after a ready pod is lost mid-session* (`pod_lost`). The trickle keeps
  the wake alive, and the manager replaces the pod (`max_replacements_per_hour: 1`,
  within its guard). The driver priced the lost pod for its step and a lease, not the
  replacement's tail.

Since 2026-12-11 the guard bounds one such case (§9 Q24). The manager's create passes
only while the month-to-date count + its reservation (the listed price × 1200 s: $2.9267
on the 70B, $0.3633 on the 8B) is at most $29.50. If the manager is then lost before the
new pod reaches `ssh_online`, the reaper's tail adds at most $23.10 (70B) or $2.90 (8B).
So the month's serving spend ends at most at $29.50 − $2.9267 + $23.10 = **$49.67** on
the 70B ($32.04 on the 8B), and RunPod's bill at most at $49.92 if it bills 0.5% above
the count (C18's limit): inside the $50 balance. With the smoke runs on the bench
account (at most $2.50), M4 ends at most at $52.17, inside the $52.50. A run whose pods
were all refused before any engine started (§9 answer 20) is not one of those two runs
and has no count limit of its own, and its cost is on top: with refused runs costing R in
all, M4 ends at most at $52.17 + R. The check before each FP8 smoke run (§3) keeps
M4-to-date + $1.25 × r within the cap when each smoke run starts, but the guard does not
see the bench account, so it does not lower this bound (the operator's reading, written
when PR #150 took in PR #145; no new limit). In December the
month-to-date count is M4's serving spend: the serving account billed no pod from
2026-11-10 until M4's start on 2026-12-05. This bound holds only while all of M4's serving
spend is in one UTC month (the guard counts only this month, `spend.py:33-36`; a create
after midnight UTC sees the new month's count only); the user's calendar of 2026-12-11
(§3, "The calendar"; every M4 pod gone before 2027-01-01 00:00Z) plans M4 inside December.
(Before 2026-12-11, under the 32.5
guard, the $35 cap, the $7.98 row and an $8.42/h ceiling: on the 70B a wake at the
highest M4-to-date the driver allowed, $13.95, one failed bootstrap, $2.81, and the
second pod's tail, $21.05, gave **$37.81**, $2.81 over $35; a lost replacement could add
its whole tail over the cap, $21.05; on the 8B $0.39 over, $35.39 with both smoke runs.)

Two such cases in one month, or two failed reaper runs in a row, are outside that
bound. The backstop for them is the serving balance (at most $50 for all of M4, P5's no
top-up) plus the smoke runs on the bench account (at most $2.50): M4 ends at **$52.50**
at most, if RunPod stops the pods at a $0 balance (not known; nothing has measured it).
Each case needs two events, a failed bootstrap or a lost ready pod, then the
manager or the box lost before the new pod's container starts. The guards against it
are P11, a C0 gate before the 70B session, and the operator, who watches the RunPod
console during the 70B session and terminates by hand any pod not yet at `ssh_online`
if the box is lost. If it happens anyway, record it and report it with the session's
results; up to the $50 balance it is not by itself a reason to stop M4 (the user's answer
of 2026-12-04, §9 Q8, and CLAUDE.md's M4 exception). The driver's rules still hold: once
M4-to-date is above its cap ($52.50; $35 before 2026-12-11), its per-step rule and `plan` refuse any further step that keeps or creates a pod, and going
on past that needs the user's yes. An overrun from any other cause (a create the driver
started) is outside that answer: stop and report to the user.

**AWS side** (Q1's yes, given 2026-12-01; route (b) for Q2): three secret containers,
`poolmgr-runpod-key` (P6), `poolmgr-ssh` (P7) and `poolmgr-lease-writer` (P9, the lease
writer's key): $1.20 a month; the lease writer IAM user (free); the site keys and the
reaper's Lambda runs (free tier). The reaper and P1 alarms stay live after M4 (Q1). This
is AWS spend under Q1's yes and the monthly budget alarm ($75; $108 with the c8g.large
box, M3 spec §14), not under M4's cap ($52.50 since 2026-12-11, §9 Q23), which
covers RunPod. Per use, up to 2026-12-10: the t4g.medium runs in unlimited mode
(no `credit_specification`, `ec2.tf`), so C10's sustained CPU may bill surplus credits at
$0.04 per vCPU-hour, under $0.10 for M4. Since 2026-12-10 the box is a c8g.large (§9
answer 19), at about $33.69 a month more by list price (an estimate). Box egress to the
pods (request bodies): cents.
The operator records `CPUCreditBalance` and the box's `NetworkOut` at C0 and after C10.

## 7. Driver: `loom-m4-acceptance`

New module `services/devstack/src/loom_devstack/m4_acceptance.py`, script entry in
`services/devstack/pyproject.toml`. Built like `loom-m3-acceptance`: box mode in the
one-shot `acceptance` service, an `--external` mode on the operator's laptop, `--only`,
MANUAL steps that poll up to `--manual-timeout-s` (300 in paid sessions), a JSON report.

```
loom-m4-acceptance plan --phase 8b|70b       # estimate vs M4's open cap (§3); exit 3 = refused
loom-m4-acceptance plan --phase 70b --before-fp8-smoke [--fp8-smoke-record <path> ...] \
    [--fp8-smoke-refused <path> ...]         # before each FP8 smoke run (§3); exit 3 = stop
loom-m4-acceptance rehearse                  # mode m3, mock backend, free (§3 step 1)
loom-m4-acceptance run --phase 8b --other-ip <ip> --c3-csr <base64> [--only c1,c4] [--json <path>]
loom-m4-acceptance run --phase 70b --other-ip <ip> --c3-csr <base64> \
    --fp8-smoke-record <run-record.json> [--fp8-smoke-refused <path>] \
    [--only ...] [--json <path>]
loom-m4-acceptance teardown-money            # C18's money step, in the M4 mode (§9 Q17)
loom-m4-acceptance teardown                  # C18 in mode m3, after the switch
loom-m4-acceptance c18-look --phase 8b|70b|teardown [--kind look|late]
    # C18's later console look (§9 Q16, Q17); --kind late: M4's late re-read (teardown)
loom-m4-acceptance verdict                   # M4's verdict from the reports (§9 Q11)
# laptop, C3: print its public IPv4, make a key in <dir> (0600) and print its CSR
loom-m4-acceptance --external --c3-prepare --c3-dir <dir>
# laptop, C3: check the certificate, probe, delete the key and the certificate
loom-m4-acceptance --external --c3-dir <dir> --pod <ip>:<port> --server-name <pod id> \
    --client-cert <base64>
```

Each session needs its own `--c3-prepare` (a fresh key and CSR): the laptop deletes the key
after the probe. `--fp8-smoke-record` takes the bench's `run-record.json` of each counted
FP8 smoke run that got a pod, the failed one too (at most two counted; a run whose record
shows it got no pod is taken but not counted, §3 step 3): the driver reads the run's id,
cost, commit, times and pass from it (§9 answer 21) and keeps it in `m4-start.json`, a
failed C0 too. `--fp8-smoke` and `--fp8-smoke-usd` come in pairs, one pair per
counted run the bench wrote no record for; such a run counts in the money, lets no
further counted run start, and (with no recorded start time) cannot be matched to the
start the check allowed, so C0 refuses until the owner decides; it never replaces a run
already kept from a bench record. `--fp8-smoke-refused` takes the bench's
`refused-before-engine.json` of a run whose pods were all refused before any engine
started, once per such run: its cost counts in M4-to-date, and it is not one of the two
(§9 answer 20). Such a run is given only by that file: its `run-record.json` given with
`--fp8-smoke-record` is a usage error, so the order the two records come in cannot make it
counted. A record that is not the bench's, not of `runpod-smoke-fp8`, or does not
say that no engine started is a usage error.

**Exit codes** (§9 Q11). 0: every item of the phase PASS (C15 on the 70B is the one
planned `N/A`) and no stop rule fired; 1: an item failed or a stop rule fired (a signal
stop included); 2: a usage error; 3: `plan` refused; 4: incomplete, nothing failed but an
item is NOT RUN (a MANUAL step's timeout, C19 left mid-rollover, C3 without the other-IP
host's report), PENDING (C18 before its console look, or the teardown's before its late
re-read, §9 Q16, Q17), an unplanned `N/A`, or missing (an `--only` run): never a pass. The
report records `passed`, `complete`, `not_run`, `pending` and `missing`. `c18-look` exits
with the report's code after the look (2 when its C18 cannot take it);
`loom-deploy acceptance --driver m4 -- c18-look --phase P [--kind late]` runs it in any
mode and keeps each look's record in `m4-c18-look-P.json` (`m4-c18-look-teardown-late.json`
for the late re-read). `loom-deploy` runs `teardown-money` only in an m4 mode (§9 Q17).
`teardown` in an m4 mode exits 1 by design (C18 checks the mode m3): run it again after
`loom-deploy apply --serving m3`.

**C10's rule labels.** Each C10 attempt in the report has `rules`, one label per rule:
"pass", "miss", "invalid", or in the rehearsal one of the labels below. In `rules`, a
check that was not made or not gated never says "pass". In the rehearsal (no Lab), (a)
and (c) with no miss and no invalid input read "not measured: no Lab comparison (errors
within 1%)": only their error rates were checked. (b) with no invalid input reads
"recorded, not gated" (`gates.b` keeps its value, bound, `pass` and `gated: false`), or
"not recorded: no TTFT on a path (not gated)" when a path had no TTFT and `gates.b` is
absent. c2 (§9 Q14) is labelled as (b) in the rehearsal ("recorded, not gated"), and
anywhere it could not be computed "not run: per-request data missing or not joined (never
a pass)". This "not measured" is a rule's label, not C10's "not measured" outcome (§4).
Labels only: the verdict, the exit code and the gates are as before, and a paid
session's labels are unchanged (`m4_c10_judge.rule_labels`; PLAN.md, Decisions, "C10
rehearsal labels (2026-12-08)").

**M4's verdict.** M4 passes only when `loom-m4-acceptance verdict` exits 0 (`loom-deploy
acceptance --driver m4 -- verdict`, any serving mode; report `m4-verdict.json`, quoted in
the acceptance record). It reads only the reports: `m4-rehearse.json` (`check_rehearsal`),
`m4-8b.json` and `m4-70b.json` (each recomputed from its items, its C5b cut under 6 MB
from the gateway's log; the 70B's own report is re-checked, not only the 8B's before the
70B), all of one release, the last `m4-teardown.json` (C18 PASS in mode m3, its C18 checked
after both sessions' own C18, and its balance window starting at `m4-start.json`'s
baseline: a teardown run before the 70B, or left from an earlier attempt, is no evidence of
the last one, exit 4; its C18 holds the money step's record and a passed late re-read made
at least 25 h after the last pod was gone, §9 Q17, else exit 4), and `m4-start.json` (M4's start, a passed FP8 smoke run). Exit 0
passed, 1 failed, 4 incomplete. It records the deploy's current release beside the reports' (a later apply
does not fail it).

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
`RunpodApi`. C15's clock offset (`m4_pod_checks pod-clock`: one SSH session, six
request/answer rounds, `date +%s.%N` on the pod) runs the same way. C3's signing script runs the same way, with the pod CA (§4, "C3's throwaway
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
arithmetic, and the cap: `M4_CAP_USD` is $52.50, the user's answer of 2026-12-11 (§9
Q23; it was $35, CLAUDE.md's standing approval as the user raised it on 2026-12-01), and
the open cap is the rule of PR #37: $52.50 − M4-to-date − $1.25 × r, r the counted FP8
smoke runs not yet used (2 before the first, so $50.00; `MAX_SMOKE_RUNS`; a pass no
longer sets r to 0, §9 answer 21), with the cost of every run that got a pod in
M4-to-date; `SERVING_GUARD_USD` is $29.50 (§9 Q24), and the serving files'
`monthly_cap_usd` must equal it and be at most it less M4's spend in earlier months (the
committed files hold 29.5).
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
`m4_items_pod.py` (C7, C9, C12, C13, C14 and its renewal half, C16), `m4_c18.py` (C18,
C0's settled balance and `c18-look`; its RunPod reads are the piped `m4_billing_ops.py`,
the balance and `/v2/billing/pods` with the manager's key, numbers as RunPod's exact text) and
`m4_items_load.py` (C8, C10, C11, C19; C10's verdict is `m4_c10_judge.py`, pure functions
of what an attempt measured). Three more scripts are piped into the poolmgr
container, so the CA key, the client certificate, the SSH key, the pod tokens and the
lease writer's credentials stay in it: `m4_tls_ops.py` (C1-C3, C17: TLS probes, the CSR
signing, the proxy log read over SSH from a byte offset) and `m4_pod_checks.py` (C9, C12-C14,
C16, C18: SSH to the pod with the pinned known_hosts, the proxy's and the manager's
metrics, the lease record and prefix, RunPod's GPU runtime) and `m4_c10_direct.py` (C10's
load client, both paths since §9 Q14: a repetition, the preflight, and the stop: the
driver runs it on any exit during a repetition, a signal, the time box or a failed exec,
since killing `docker exec` would leave the generator running; it also stops at its own
deadline and on a stop marker, and signals only a process whose command line holds its
run id; on the gateway path the driver runs the same program as its own child process); `m4_items_usage.py` and
`m4_items_load.py` pipe their own small scripts (engine counters, lease record, the
overhead probe, TCP connects, the pod's certificate). `SessionCtx.shared` keys beyond
`m4_session`'s list: `c1_stream_usage` (C1 -> C4), `c10_rtt` (C10 -> C8),
`c10_direct_rtt` (C10 -> C8: the direct path's raw min_rtt per window; `c10_windows` holds
both paths' windows, for C9), `c10_requests`, `c10_timeline` and `c10_oop_values` (C10's
own: the per-request rows, the docker-stats timeline and c2's values, for its records
file),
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
`services/devstack/tests/devstack_m4_driver_kit.py`, and C10's
`services/devstack/tests/devstack_m4_c10_kit.py`.

**As built, beyond §3 and §4's text** (review of branch `m4-driver`):

- C0 of a paid session also refuses: no `m4-rehearse.json` for this release, or one with
  an item not PASS (recomputed from its items; no exception, §9 Q11), its C5b cut not
  under 6 MB from the gateway's log, stopped, a local one (below), or one whose
  `session.gateway_url` is not `https://api.<domain>/v1` (`rehearse` refuses
  `--gateway-url` without `--local`); the C5b gate off (no paid session runs without
  C5b); before the 70B, no `m4-8b.json` of this release, of the 8B phase and model, with
  every 8B item PASS and its cut under 6 MB (any NOT RUN, such as C19 mid-rollover,
  blocks the 70B: rerun the 8B session), or no `started_at` in `m4-start.json`; a request set C10 would refuse (its workload, the
  Lab's 3 repetitions, §5's window, the Lab row's rate: `m4_items_load.check_load_inputs`,
  free, so it fails before a pod exists, not after ~30 min of one); request sets built
  from another commit than the release (`sets.json`'s `source_commit`; C0 checks the sets
  with `m4_requests.verify`, C10 reads them with `m4_requests.load_set`); no `--elastic-ip`.
  `run` refuses `--manual-timeout-s` over 300 (the steps' planned lengths assume it).
- One driver at a time: `run`, `teardown-money`, `teardown` and `c18-look` take an exclusive, non-blocking `flock` on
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
  the tenant revoked; C18 is recorded NOT RUN and left to `loom-m4-acceptance
  teardown-money` (in the same mode) and `teardown`.
  A signal stop is a stop: the session exits 1 and does not pass. Only the first signal
  raises; later ones are recorded and never interrupt a cleanup.
- C7 not PASS with no ready replica ends the session (`error`): every later item's
  requests would wake the model outside `wait_ready`'s rules.
- C5's arithmetic and the cut's log line are M1's helpers from PR #35
  (`acceptance.residual_bound`, `mean_interval`, `engine_prompt_tokens`, `cut_log_fields`),
  not copies.
- **Local rehearsal** (`loom-m4-acceptance rehearse --local`, `loom_devstack/m4_local.py`):
  the rehearsal's items (C0, C7, C1, C4, C5a, C5b, C11 with its rotations, C10's
  preflights and its one pair at the 8B's rate and window on the mock's C10 shape (§5),
  C18's mock half)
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
  `--local`. CI runs it on its own freshly built stack, as leg `m4-rehearsal` of job
  `acceptance-suite` (in parallel with M1's and M2's legs); job `acceptance` fails unless
  every leg passed.

## 8. What stays manual

- C3 on the other-IP host (the operator EC2 instance `loom-m4-operator`, or a laptop):
  before each session `--external --c3-prepare` (its IP, a fresh key and the CSR, passed
  to the box run as `--other-ip` and `--c3-csr`); during C10 the probe with the
  certificate the box run prints; its JSON report is handed to the box run (written to
  `manual/<phase>-c3.json` while it waits, required: without it C3 is NOT RUN) and goes
  into the results note.
- C0's no top-up since the $50 funding (P5), and auto-pay and auto-reload check (the
  balance itself the driver reads, settled, §9 Q16), and before the 70B that P11 is live and the FP8 smoke
  passed; watching the RunPod console during the 70B session, and terminating by hand
  any pod not yet at `ssh_online` if the box is lost (§6, "Lost manager").
- The FP8 smoke (§3 step 3): `bench plan`, then `bench run` of `runpod-smoke-fp8` on the
  release's commit with a clean tree, from the operator's machine with the bench account,
  and its checks per [runbook-runpod.md](runbook-runpod.md), "Smoke test". It runs in US
  datacenters only; a run that got no pod is not one of its two runs (§9 Q9).
- C18's volume check, reaper dry-run invoke and P1a/P1b at the stop (operator's
  credentials and console), and later its console look at the billing page, once the
  money half has settled (`c18-look`, §9 Q17, D8): the hourly rows the page listed, with
  each Total as shown, and whether a data-transfer line is there; for the teardown also
  M4's late re-read, at least 25 h after the last pod (`c18-look --kind late`). The
  look may be the operator's own read of the console in the user's Chrome (the user,
  2026-12-09, §9 Q17); the record says who looked. The balance and RunPod's per-pod bill
  are read by the driver; the lease prefix is listed by the driver from the poolmgr
  container with the lease writer's `ListBucket` (P9).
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
2026-12-04, decisions (10, 11) of 2026-12-05, a decision (12) of 2026-12-06,
decisions (13 to 17) of 2026-12-09, records (18, 19) of 2026-12-10 and decisions (20 to
26) of 2026-12-11 added, and applied
to §1-§8 above. The answers are the record; the questions as first asked follow them (8,
10 and 11 were the user's own decisions, not questions; 12 was asked in
[m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md) and 13 to 17 in the question form,
so they are not in that list; 18 and 19 are records, not questions; 20 to 26 are the
user's typed decisions and question-form answers, each quoted with its question there; 20
and 21 came with PR #145, 22 to 26 with PR #150). Answer 3 was changed
by decision 11. Answer 13's "no separate diagnostic pod run" was changed by the user's
answer recorded in 19 (2026-12-10: the probe pod).

1. Yes: one yes for M4's `terraform apply` and `images` dispatch; the reaper and P1
   alarms stay live after M4.
2. (b): the narrow IAM user, its key in Secrets Manager container `poolmgr-lease-writer`.
3. Accepted as written. **Changed 2026-12-05: "A miss is a fail."** (the user, decision
   11). The re-run once after a miss (best of two) is gone: a valid miss fails C10 at
   once. Only an attempt made invalid by the test client or a missing measurement is
   re-run, once (§5, §9 Q11); if both attempts are invalid C10 is "not measured", a
   failure. PR #73's first version kept the re-run once after a miss; this removes it.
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
   M4-to-date is above $13.95 at r = 0, or $12.70 at r = 1, at the $35 cap before
   2026-12-11; r = 1 after a pass since §9 answer 21). What is left are the creates the manager starts on its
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
   and terminates a stranded pod by hand. (Changed on 2026-12-11 by answers 23 and 24: the
   cap is $52.50 and the guard $29.50; the balance and this acceptance stand as given.
   The figures above are those of 2026-12-04, at the $35 cap, the 32.5 guard and the
   $7.98 row. From 2026-12-11, at the $8.78 row and the $9.24/h ceiling: on the 70B no
   create the driver starts once M4-to-date is above $29.40 ($52.50 − $23.10) at r = 0,
   or $28.15 ($52.50 − $1.25 − $23.10) at r = 1, and the guard holds one lost-manager
   case to at most $49.67 counted; §6, "Lost manager".)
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
     **The limit of two is lifted by decision 11 (2026-12-05):** re-runs go on within the
     user's $48 for M4 and the driver's $35 cap ($52.50 for both since 2026-12-11, answer
     23).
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
10. **Decided 2026-12-05: fix the gateway, and make C10 and C11 measure the right thing,
    never looser.** The 8B session on release 9cf1e8d missed C10 (TTFT p95 504-1090 ms
    against about 410 ms) and C11 (12.2 ms against 10 ms). The free investigation found a
    gateway bug: it opened a new TCP and TLS connection to the pod for every streamed
    request (3,433 connections for 3,438 streams, about 65-75 ms each and exposure to 1-2 s
    connect stalls), because it closed the upstream at `[DONE]` before the body's end and
    kept idle connections only httpx's 5 s. It also found the tests weak: C10's baseline
    was a Lab run on another host without our gateway or network path, its RTT term was
    read from an interpolated histogram bucket (39 ms against a real 29-34 ms), and C11
    compared two single connections whose routes differed by several ms. The user is
    "very against having explained misses if the test is not good": no gate is waived or
    loosened. Decided:
    - **The product fix** (branch `fix-gateway-conn-reuse`): after `[DONE]` the gateway
      reads the upstream body to its end and keeps the connection (idle 60 s), with a test
      that counts upstream connections, and logs each request's upstream split (time to
      the pod's headers, first byte, first token).
    - **C10 on two paths** (§4, §5): each repetition also runs straight to the pod from the
      poolmgr container, interleaved on the same pod. Gates: (c) the old rule unchanged,
      (a) the direct path against the Lab with its RTT from raw samples, (b) the gateway
      path within 10 ms of the direct path (§5's meaning of the "+10 ms"), (r) the
      gateway reusing its connections as the direct client does. Preflights catch a
      deterministic defect before any load. The bench client's own close at `[DONE]` is
      fixed the same way, so both paths are like-for-like.
    - **C11 on new connections** every 20 pairs on both paths, verified on the gateway's
      connection counter; the p50 limit is unchanged and nothing is subtracted; p99 is
      reported.
    - **No cause from an interpolated bucket**: the driver's "the engine, not the network"
      note is gone; a miss lists measured differences only.

    **Why the new C10 is never looser than the old one.** On the same data, a pass needs
    everything the old rule needed: the old rule (c) is checked first after §5's old
    invalid rules, which are unchanged. An attempt the old rule called invalid is invalid,
    and one it called a miss is a miss: the invalid rules added for the direct path come
    after (c), so they cannot turn an old miss into a re-run. (Decision 11 replaced this
    order and the re-run budget: a miss is not re-run at all, and each rule is judged on
    its own inputs; §5.) (a) and (b) alone would allow
    the gateway path Lab high + R_raw + 10 ms, looser than the old bound when the raw RTT
    term is above the histogram's; keeping (c) removes that case. TPOT, tok/s and errors
    are gated on both paths. C11 keeps its limit and adds two conditions.

    **What changes in what is measured, for the user's yes.** The theorem is about the
    judging on the same data; three things change the data itself. (1) The bench client
    now keeps its connection to the gateway (`http://gateway:8080`, plain TCP on the
    Docker bridge), where it opened one per request before. In production the gateway's
    client is Caddy, which keeps its connections (32 idle per host by default, so at the
    70B's 56-85 streams in flight it also opens some), so the old figure carried a test
    artifact; the investigation measured the client-to-gateway leg at 8-21 ms at p95 in
    the good reps, and part of that may have been this connect. This is the one change
    that can make a figure from the same product lower; C10 records the client's new
    connections per window and the client-to-gateway leg (the client's TTFT p95 less the
    gateway's own, from its log) so the change is visible. The alternative, one connection
    per request on the gateway path only, would make (b) compare a client handshake
    against none. (2) The gateway's pool starts cold at each gateway repetition (it idles
    out during the direct one before it; no gateway repetition follows another), which
    counts against the gateway, as the direct generator's cold start counts against it.
    (3) The gateway's own fix. **The user's yes on (1)** was given on 2026-12-07 (at
    00:01:12Z on 2026-12-08, "Yes, approve (1)", with B20's delivery-control answer;
    [PLAN.md](PLAN.md), Decisions, "B20 delivery control and C10's client connection
    (2026-12-07)"): the bench client keeps its connection to the gateway.

    **Not adopted, for the user to choose.** (b) compares the means of 3 repetitions' p95s
    per path, and a repetition's p95 varies by about ±10-15 ms, so a true 0 ms overhead
    can occasionally miss and a true 15 ms one occasionally pass; (c) bounds the second
    case as before. The report gives each pair's TTFT difference. A stricter (b), "every
    pair within 10 ms" or "the interval's high within 10 ms", is possible; it would likely
    fail a gateway whose true overhead is about 5 ms.

    **Expected result.** The fix removes the handshakes; the rest of the old gap (the pod
    proxy hop, the gateway's tail under load, possibly the engine) was never split out.
    (a) leaves no room for the pod proxy hop, so the most likely outcome of the paid 8B
    re-run is a clean result on (b) and (r) and possibly a miss on (a), now attributable.
    The FP8 smoke and the 70B still need every 8B gate passed (§3).

    **Time and cost.** C10 runs about twice as long (36 / 31.5 min an attempt), C11 3 / 4
    min (it stops at the first unverified rotation, so a gateway that keeps hung-up
    connections costs at most one rotation window, 60 s, more); the boxes are 157 and 135
    min; `plan` is $3.422 (8B) and $21.75 (70B; $23.87 from 2026-12-11, §6); M4's worst case is $30.08 with the
    2026-12-05 session spent, under the $35 cap (§6). Before the
    paid 8B re-run: the gateway fix merged first (done: PR #72, c501e90, on `main`
    2026-12-05; the rehearsal's C10 preflight fails on a gateway that does not reuse its
    connections, correctly), a new release, the `images` dispatch (the user's yes), and a fresh rehearsal on it (C0
    requires every rehearsal item in its report and passed, C10's two paths and C11
    included).
11. **Decided 2026-12-05: no explained misses; a miss is a fail; $48 for M4.** The user's
    rule: "i am very against having explained misses if the test is not good." A test
    may change only to measure the right thing at least as strictly: never waive, never
    accept a miss by explanation, never raise a limit because a run missed it, never let
    NOT RUN, invalid or missing data count as a pass. The user's decisions, in their
    words where they gave them:
    - **C10: "A miss is a fail".** Answer 3's re-run after a miss is gone. Re-runs only
      for an invalid measurement caused by the test client: the client fell behind, send
      lag, the `acceptance` container at its CPU limit, a missing stats sample. A gateway
      at its CPU limit is a miss, with the cause "gateway CPU-bound". (The implementation
      maps further reasons onto "test client or missing measurement", §5 step 3: no
      send-lag samples, a direct-script figure missing, the generator's CPU slices not
      covering the window, the direct path failing, the direct path's like-for-like
      rules, a metrics read failing on the client's side. These are the implementer's
      mapping, not the user's words. For (b), which compares the two paths, only the
      direct generator at its CPU limit, or its loop lagging more than the gateway
      client's, is known to make D slower: a (b) miss with only those stands; with any
      other direct-path client problem, D can move either way, so (b) is invalid.) Product events, a gateway that does not answer its
      metrics page among them, are misses.)
    - **M4's budget: $48.** "i approve up to 48 dollar budget for this entire section so
      if somethings need reruns you can go ahead and do them, as long as the budget stays
      under that." It covers all of M4 (§6). The driver keeps its $35 cap and the 32.5
      guard; when it refuses at its cap, M4 stops and reports. (Changed on 2026-12-11 by
      answers 23 and 24: the total and the cap are one number, $52.50, and the guard is
      $29.50.) Re-runs within $48 need no
      new ask, which lifts answer 9(b)'s stop after the second slow-download failure. A
      code fix still stops for the user to merge and build. Decision 8 (the manager's own
      creates may overrun up to the $50 balance) stands as given; both decisions are
      quoted, neither reinterprets the other.
    - **C19 (M4-1's option A, restart gaps, or B, zero downtime): not chosen** that day
      (decided 2026-12-06: A, Q12 below). The tightening that holds under both: a C19
      client failure passes only if it is a 503 `model_unavailable` inside a measured
      manager-restart window (manager start to adoption done, §4 C19); anything else
      fails C19.

    How each gate changed, every one at least as strict on the same data (the PR's tests
    fail on the old code for each):

    | Gate | Before | Now |
    |---|---|---|
    | Session pass | Every item PASS or NOT RUN | Every item of the phase PASS (C15 on the 70B the one planned N/A); NOT RUN, missing or `--only`: exit 4, never a pass; `verdict` re-checks every report, the 70B's included |
    | C5b gate | A failed rehearsal C5b switched the paid C5b off (NOT RUN, passing) | It blocks both paid sessions until re-planned and rehearsed clean; the cut's bytes only from the gateway's log; no line or a cut at 6 MB fails C5b |
    | C10 re-runs | One after a miss and one after an invalid attempt; the last valid decides | One, only after an invalid attempt; the first valid decides (`c10_outcome`, tested over every sequence against the old loop) |
    | C10 `acceptance` container | Matched only `-acceptance-`: the box's `loom-m4-acceptance` was never seen (its CPU rule never applied) | Matched by its box name too; a sample without it is missing (invalid); under `--local` the driver's own CPU |
    | C10 gateway CPU | Invalid (re-run) | A miss |
    | C10 missing data | A missing stats sample a note; a missing send lag read as 0 | Invalid (never a pass) |
    | C10 (c)'s RTT term | Interpolated inside a histogram bucket | At most that: the log's raw p95, or the bucket's lower edge |
    | C10 preflights | A failed path tried once more | Once |
    | C19 | Failed only on trust markers in the final manager's log | Only a 503 inside a measured restart window passes; 30 s and 15 requests steady before and after; every manager's log, each read after its adoption and again before the next prompt, the last after the final steady stretch; the gateway's upstream failures; the pod proxy's log |
    | C18 | Any listed line items passed any gap | Typed, priced, bounded by an earlier session's recorded shortfall less every other report's claims (moved-aside ones included); the gap must close; none in the teardown, whose base is the balance at M4's start |
    | Verdict's teardown | Any `m4-teardown.json` with C18 PASS in mode m3 | Also checked after both sessions' C18 and reconciled from M4's baseline; else exit 4 |
    | C12 | No C13 size or a refused request not refused: notes | Both are failures; C12 needs C13 |
    | C15 | Gone ≥ epoch − 5 s (a fixed allowance), judged on the first refused round | The last answer + θ_lo ≥ the pod's epoch, θ measured over SSH; the old inequality kept |
    | C3 | Passed on the box half alone; a report without its IP accepted | The other-IP host's report required, with its IP = `--other-ip`; a rotated proxy log fails |

    Follow-up, not in this change (it needs `services/gateway`): put the TLS reason into
    the gateway's `upstream attempt failed` line; until it lands, C19 counts the failed
    attempts outside a window, not their reasons.
12. **Decided 2026-12-06: M4-1 option A, B scheduled; C19 checks `Retry-After`.**
    - **Option A.** The user's words: "A but add this to a later phase/milestone so it
      happens (B)". M4 runs the rollover with A's three manager-restart gaps, and C19's
      floor stays as Q11 wrote it: a failed request passes only as a 503
      `model_unavailable` inside a measured restart window. B (`loom-poolmgr
      reload-pki`, [m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md), "Decision for
      the user") is planned for M5 ([PLAN.md](PLAN.md), Decisions, "C19 / M4-1 option
      (2026-12-06)"; [issue #80](https://github.com/arulster17/loom/issues/80)); once it
      ships, the rollover check allows no failed request.
    - **A stricter C19 (approved by the user the same day).** Each 503
      `model_unavailable` inside a measured restart window must carry `Retry-After` with
      an integer of seconds, 1 ≤ value ≤ 240 (`Retry-After` tells a client how long to
      wait before it tries again). A missing header, a value that is not an integer (an
      HTTP date included), 0, or a value over 240 fails C19; the failure names the step
      and the value (§4 C19; `m4_items_load.retry_after_problem`). The request loop
      records each failure's header as sent.
    - **What the gateway sends** (read from the code on 2026-12-06). On release
      9cf1e8d, the one on the box, during a restart window the new manager publishes the
      pool as `cold` (the pod is not yet routable, nothing is creating, no hold), with
      `retry_after_s` = the model's `cold_start_estimate_s` (`manager.py`,
      `_pool_state`), and the gateway sends that value (`routing.py`,
      `check_routable`). In the M4 serving files that is 240 for the 8B
      (`deploy/serving.m4-8b.yaml`), inside the limit, and **450 for the 70B**
      (`deploy/serving.m4-70b.yaml`), over it: on that release C19 fails on the 70B. A
      hold (`unavailable`, 300 s) would fail it on either model. The product fix is PR
      #84 (§4, "C19's restart windows"): while a restarted manager adopts a `ready` pod
      the pool says `warming` with reason `adopting` and `Retry-After: 15` on both
      models, for at most the 120 s adoption deadline; a failed adoption or a true cold
      pool keeps the cold-start estimate. The limit is not raised. When this was
      written (2026-12-06) the fix was on no release yet. Since: release 24324b4 contains
      it (on the box from 2026-12-07 to 2026-12-10; so does a0f7154, on the box from then),
      and the 8B session of 2026-12-09 measured it live in C19 (`Retry-After` 15 on all
      four in-window 503s;
      [phase1-m4-acceptance.md](phase1-m4-acceptance.md)). A 70B session on 9cf1e8d or
      any release without the fix still fails C19.
      Lowering the 70B's `cold_start_estimate_s` is not a fix: a real 70B cold start
      takes 5-13.5 min ([phase1-runpod-plan.md](phase1-runpod-plan.md) §11), so a cold
      wake would then be told to retry too soon.
13. **Decided 2026-12-09 (D2): engine pause evidence, "Next full 8B session
    (Recommended)".** After the 8B session on release 24324b4 failed C10 and C18
    (2026-12-09 00:13Z to 01:23Z), with two engine pauses in gateway windows and no
    engine log kept, the user chose, in the question form, about 09:25Z: the next gate
    session runs on a release with a gateway fix (the measured cause, named before the
    run) plus logging on the pod; no separate diagnostic pod run. If the pause comes
    back, C10 fails again. Applied in §5 ("GPU (C9)", "Pod-side records"): the pod
    sampler, the engine and proxy logs and the sampler's files copied to the box (by the
    driver at the end of C9 and C12, by the manager before a termination it can reach),
    the gateway's event-loop lag line, and C9's samples stamped after their SSH call as
    well as before. They change no pass rule, no limit and no item's verdict, and they
    do nothing to the stored data of the 24324b4 session (its FAIL of C10 and C18
    stands). The gateway fix itself is a separate change. Changed on 2026-12-10 by the
    user's answer recorded in 19: its "no separate diagnostic pod run" no longer holds
    (the probe pod, cap $2.50 inside M4's $48).
14. **Decided 2026-12-09 (about 09:25Z), after the 8B session on release 24324b4 failed
    C10: C10's test (D3).** Chosen by the user in the question form, at the same time as
    D2 (answer 13); the option label as given.
    - **D3, the C10 test: "Both c3 and c2 (Recommended)".** c3: the gateway path's load
      client runs as its own process, the same program as the direct path's. c2: an
      extra rule next to (b), never replacing it: the time outside the pod round trip on
      the gateway path must be within 10 ms of the direct path's at p95. Rules (a), (b)
      and (c) stay as they are. Applied in §4 C10 and §5 ("One client program on both
      paths", "Rule c2", "What C10 stores"): both are at least as strict as before. c3
      adds no invalid trigger and changes none: the gateway path keeps its own invalid
      rules (its client's saturation and send lag, the `acceptance` container's CPU, the
      docker-stats record), and its client failing, printing no figure or starting more
      than 0.5 s after its planned start fails C10. c2
      adds a miss or nothing: its inputs' validity is (b)'s, and missing per-request data
      makes it not run (C10 NOT RUN), never a pass and never a re-run. c2 combines the
      repetitions as (b) does (the geometric mean of each repetition's p95); the other
      aggregation, every request pooled into one p95 per path, is recorded only. Neither
      is stricter in general: which one is depends on the data (a question for the
      user, not decided here). On the stored data of the 24324b4 session c2's p95 form
      cannot be computed (no per-request client records); the mean form is 12.15 /
      11.13 / 11.16 ms against 10 (`scripts/m4_c10_c2_stored_data.py`), which is not a
      c2 verdict. The FAIL of C10 (and of C18) on 24324b4 stands: nothing here touches
      it.
    - **What D2 (answer 13) means for C10.** The next gate session's gateway fix is for
      the measured cause (the gateway path's time outside the pod round trip, 11.1-12.2
      ms over the direct path's at the mean in every pair), named before the run as the
      re-run rule asks. The engine pause's cause is not known; it may come back in that
      session, and if it does, C10 fails again ((c) keeps counting it: it is on the
      customer's path).
15. **Decided 2026-12-09: a new release.** After the 8B session on 24324b4 failed C10 and
    C18 (2026-12-09), the user chose "Allow a new release (Recommended)" (D1, the question
    form, about 09:25Z): fix pull requests may be written for a new release from `main`;
    each merge and the `images` build still need the user's own yes. The question was
    asked because of the user's decision of 2026-12-08 (no build or deploy before M4 is
    done, M4 on 24324b4) and because every fix of this diagnosis changes the devstack
    image. The FAIL of C10 and C18 on 24324b4 stands; under "Re-runs after a FAIL" the next
    8B session runs on a release that changes the measured cause.
16. **Decided 2026-12-09: C18's money check on a settled balance, and a later console
    look.** On 2026-12-09 the operator read the balance 93 s after the last pod was gone,
    while $0.0449 of the session's charge had not yet been taken from it; C18 failed on
    that read (drop $1.1908 against the accrual $1.2434). Three later reads gave the
    settled drop $1.2356692204, and RunPod's per-pod bill reached it only by 02:40:20Z,
    78 min after the stop. The console look at the billing page could not show the
    session's hours at C18 or 78 min later. The user's answers, each chosen in the
    question form about 09:25Z, with the option labels as given:
    - **D4, over-count side** (the driver counted more than RunPod charged): "Keep
      max($0.05, 2%) (Recommended)".
    - **D5, under-count side** (RunPod charged more than the driver counted): "max($0.005,
      0.5%) (Recommended)". Tighter than before, when one limit of max($0.05, 2%) held on
      both sides.
    - **D6, not settled**: "FAIL after 2 hours (Recommended)". Settled means the balance's
      drop equals RunPod's own per-pod bill within $0.0001; still unsettled 2 hours after
      the last pod is gone is a FAIL.
    - **D7, the data-transfer half**: "Later look + money identity (Recommended)". The
      console look at the RunPod billing page is made later, when the page shows the
      session's UTC day, and C18's verdict waits for it; the money identity (balance drop
      = per-pod bill) is added as a second check, never a replacement. Both must be clean
      for a pass.

    Built (§4 C0 and C18, §7; `m4_c18.py`, `m4_billing_ops.py`): (1) the driver reads the
    balance itself through RunPod's API (the operator no longer types it); (2) settled as
    D6 says, two separate RunPod pipelines agreeing (a spend rate of 0 or equal repeated
    reads are not settlement); (3) the driver reads every minute until settled, at most 2 h
    after the last pod is gone (its latest `terminated_at`, the manager's record, a few
    seconds after RunPod's own end: the driver reads no RunPod end time), then FAIL; a
    read taken after that bound never counts as settled, even when it agrees, so a C18
    that starts more than 2 h after its window's last pod cannot pass; (4) D4; (5) D5;
    (6) C0 reads a settled balance the same way (against M4's baseline; there the bound
    only ends the wait, since C0 needs a settled base, not a timely one), and refuses an
    unsettled one; with no baseline at all (M4 not started) its one read is recorded as
    not checked and C18's identity checks it; (7) the
    `earlier_session_lag` line items are retired, since both C0 and C18 now read settled
    balances. The full RunPod answers (the per-pod records, no key or token) go into the
    report. C18 then ends `PENDING`, never a pass, and `loom-m4-acceptance c18-look` takes
    the look's answer and writes PASS or FAIL. As first built, D7's "when the page shows
    the session's UTC day" was read as the whole UTC day (a look counted only from that
    day's end plus the page's hour of lag); the user's D8 replaced that (17). The 70B
    session and the teardown use the same rule.

    **Why it is at least as strict.** The over-count limit is unchanged; the under-count
    limit is tighter; an unsettled balance never passes (before, a read at any moment was
    judged as it stood); the identity adds a check that fails on any charge outside the
    per-pod bill, a data-transfer charge included; the look keeps its pass rule and moves
    only in time (17). Line items are gone, so no gap can be explained away. On the
    2026-12-09 session's stored reads the rule settles at 02:40:20Z (gap 6.2e-9, 78.3 min
    after the last pod, inside the 2 h bound), with the accrual $0.0077 above the drop
    (within $0.05) and RunPod charging nothing above it: the money half would pass. The
    looks on the corrected rule: 17. The recorded FAIL of C18 (and of C10) on 24324b4
    stands: a later judgement or look never turns a recorded FAIL into a pass ("Re-runs
    after a FAIL"). The accrual gap (the driver 0.6% to 1.4% high, the safe side) is not
    changed: the user kept the over-count limit.
17. **Decided 2026-12-09: who looks, when the look counts, M4's late re-read, and the
    teardown's money before the switch.** Three answers in the question form, with the
    option labels as given:
    - **Who makes the look** (about 11:01Z): "Yes, for all M4 checks (Recommended)" (option
      text: "My read of the billing page in your Chrome counts as the C18 look for today's
      teardown and for every later M4 session and teardown, until you say otherwise. Chrome
      and the PC must be on and signed in at those times."). The look and the late re-read
      may be the operator's own read of the RunPod console in the user's Chrome; each
      record says who looked (`looked_by`). This answer came after the teardown's look of
      09:36Z and after that teardown's driver had written PASS on the old rule.
    - **D8, look timing** (about 11:15Z). Asked: C18's later look counted only after the
      session's whole UTC day had ended plus 1 hour, so a session at 00:15 UTC would wait
      about 25 hours, and the 70B and the FP8 smoke with it. The user chose "When the page
      shows the hours (Recommended)" (option text: "The look counts once the page lists
      every hour RunPod billed for the session, each hour's total matching RunPod's own bill
      within $0.001, after the money has settled. Usually 1 to 9 hours. M4's final teardown
      adds one re-read a day later for items that post late (Global Volumes).").
    - **D9, teardown money** (about 11:15Z). Asked: the teardown runs with the box in mock
      mode, where the driver has no RunPod key, so C18 cannot read the balance there. The
      user chose "Check money before the switch (Recommended)" (option text: "The driver
      makes the settled money check while the box is still in M4 mode, then the box goes to
      mock mode and the teardown checks nothing is live. A driver change only.").

    Built (§3 step 5, §4 C18, §7, §8; `m4_c18.py`, `m4_acceptance.py`, `deploy.py`; no
    secret, key, Terraform or deploy-config change):
    1. **The look (D8).** A look decides C18 only if (i) the money half has settled and
       passed (C18 is `PENDING` only then, and the look is from the settled read on); (ii)
       it lists the hourly rows the page showed (UTC hour start and Total as shown, never
       the date picker's range: a row for an hour that starts after the look refuses the
       answer), and every hour for which RunPod's per-pod records hold an amount (not 0)
       for the window's pods is among them; (iii) each such hour's Total is within $0.001
       of RunPod's bill for that hour (every pod). Then PASS. A look before the page shows
       those hours in full (an hour missing, or a Total below the bill by more than $0.001)
       is "not made yet": it decides nothing, and a later look may be made. A Total above
       the bill by more than $0.001 is a charge the bill does not explain: FAIL, and so is
       a data-transfer line, on any look after C18. The first build's "mismatch" is mapped
       onto these two (below: not made yet; above: FAIL), with no third outcome that could
       pass; "refused" (an incomplete answer) decides nothing. No look, ever: C18 stays
       `PENDING` and the session is incomplete, never a pass.
    2. **M4's late re-read (D8).** A named part of the teardown's C18, which passes only
       when a look and the late re-read both passed (`c18-look --phase teardown --kind
       late`; `verdict` checks it again). It counts only if made at least 25 h after the
       last pod of the last session was gone (the Global Volumes tab says its usage is
       billed about a day after it happens: 24 h, plus the page's stated hour of lag), and
       shows no data-transfer line and no Global Volumes amount in M4's window, and the
       account balance unchanged from the money step's settled balance to the cent the page
       shows (the settled balance within half a unit of the last digit shown; the page
       rounds: on 2026-12-09 it showed $47.56 for 47.5586753462, which a cut would show as
       $47.55). A late re-read that shows a charge, or a changed balance, is a FAIL
       whenever it is made after the teardown's C18; one that shows none before the 25 h is
       "not made yet".
    3. **The teardown's money before the switch (D9).** `loom-m4-acceptance
       teardown-money`, its own recorded step (`m4-teardown-money.json`), runs while the box
       is still in an M4 mode (`loom-deploy` refuses it in any other mode; it checks the
       serving mode itself too): the stop, no live row, every terminated row marked,
       RunPod's pods and the lease prefix empty, then the settled money check for M4's
       whole window from `m4-start.json`'s baseline, with the same settled rule, limits D4
       and D5 and the 2 h bound D6, the driver reading the balance and the per-pod bill
       itself. The 2 h bound means it must start within 2 h of the last pod of the last
       session (the 70B's own C18 settles within that bound; run it right after); started
       later, no read counts and it fails, and the teardown then has no passed money step.
       The bound runs from the last pod RunPod can bill: a `serving_pods` row of the mock
       backend or the local provider (data center `local`, or a pod id `local` + 12 hex
       digits; either mark is enough) never moves it, so a rehearsal in mode m3 after the
       last session cannot make a late `teardown-money` pass (the record lists the window's
       mock rows under `mock_rows`). The same holds for every C18 money half and C0's wait.
       The late re-read's 25 h (2) runs from the later of that pod and the last row of any
       kind, which can only make it later.
       `teardown` in mode m3 then checks: mode m3; no live row; every terminated row has
       its `terminated_by` and `terminated_at`; the money step's record exists, is the
       driver's `teardown-money` report of this release and of this M4 start and baseline,
       passed, saw RunPod's pods and the lease prefix empty, and was made after the last
       pod row ended; and no `serving_pods` row was created after it or is missing from its
       window (a later row makes it stale). A failed record fails C18; none, or a record
       that does not cover the teardown, leaves C18 NOT RUN (never a pass). The teardown's
       look follows 1 for the hours billed in M4's window. The m3 run no longer takes
       RunPod's pods and the lease prefix from an earlier session's C18.

    **Why it is at least as strict.** Against 16 as first built: the look's pass rule is
    the same (every billed hour shown, each Total within $0.001, no data-transfer line) and
    may now be met before the UTC day ends (the user's choice); a Total above the bill is
    now a FAIL, not a `PENDING` "mismatch"; the late re-read adds a check a day later; the
    teardown's money is now checked (before: NOT RUN) and its RunPod and lease listings are
    made right before the switch, not taken from an earlier session's C18.

    **The stored data on the corrected rule.** The recorded FAIL of 24324b4 (C10 and C18,
    2026-12-09) stands whatever the corrected rule says.
    - The 8B session (window from C0 at 00:14:10Z, its last pod gone 01:21:59.68Z): the
      money half settles on the 02:40:20Z read (16). Its looks: 01:23:05Z and 02:39:29Z
      were before the settled read and listed none of the session's hours, 02:50:20Z
      listed none either: each "not made yet". At 09:30:30Z (`console-c18-look3.txt`) the
      page listed 00:00Z $0.824 and 01:00Z $0.412, and no data-transfer line. RunPod's
      per-hour bills are known from the first stored bill body that was not cut
      (`teardown-1/balance-v2-first.capture.json`, read 11:19:39Z): 00:00Z 0.8244366, 01:00Z
      0.4112326, both within $0.001 of the page. So this look meets (i)-(iii) and would
      have passed C18. Not known: the per-hour split at the settled read itself (the
      02:40:20Z body was cut at 800 characters); the 11:19Z split sums to the 02:40:20Z
      session sum within 1e-15, so it is inferred, not read.
    - The teardown of 2026-12-09 (09:35Z, mode m3, the old code, recorded PASS by the old
      rule; M4's verdict exited 1 on the 8B's FAIL): no money step was made in an M4 mode
      (the box went to m3 at 02:41Z, 79 min after the last pod, with no driver money
      step), and its own read at 09:36:41Z came 8 h 15 min after the last pod, past the 2 h
      bound. On the corrected rule its C18 is NOT RUN: not a pass. What can be computed: at
      02:40:20Z (mode m4-8b, an operator script's read, 78.3 min after the last pod) M4's
      window was settled (gap 9.7e-9) with the accrual $0.0249 above the drop (within
      $0.05); that read listed no lease prefix and is no money step. Its look at 09:36:06Z
      listed M4's five billed hours (2026-12-05 08:00Z $0.007, 13:00Z $0.822, 14:00Z
      $0.377; 2026-12-09 00:00Z $0.824, 01:00Z $0.412), each within $0.001 of the 11:19Z
      per-hour bill, and no data-transfer line: (ii) and (iii) hold, (i) does not, so it
      decides nothing. Its late read at 10:55:07Z (`console-c18-late.txt`) came 9 h 33 min
      after the last pod, before the 25 h mark (2026-12-10T02:21:59Z): "not made yet". It
      showed no data-transfer line, no Global Volumes row and $47.56, the API balance
      47.5586753462 to the cent, so no FAIL either. Not known: whether Global Volumes posts
      anything for 2026-12-09 (a re-read after 2026-12-10T02:22Z would show it), and the
      2026-12-05 sessions' per-hour bills at their own settled reads (none stored within
      2 h).

    **For the user.** The 25 h is the page's own "about a day" plus its hour of lag; the
    user may set it longer (never shorter). The money step's 2 h bound (D6, as the
    question named it) makes `teardown-money` a step to run right after the last session.
18. **Recorded 2026-12-10: the gateway fix named for C10's measured cause.** A record,
    not a user decision: answers 13 to 15 ask that the next 8B session run on a release
    whose fix for the measured cause is named before the run. This names it. Merging it
    and building the release still need the user's yes (15).
    Added later: on 2026-12-10 PR #123 merged at 11:29:33Z as a0f7154, and `images` run
    48535970988 built it ("Since (2026-12-10)" below).
    - **The measured cause.** On release 24324b4 (2026-12-09) C10 missed rule (b): the
      gateway path spent 11.1-12.2 ms more than the direct path outside the pod round trip
      at the mean, in every pair (14). A CI profile of the gateway under C10's load shape
      (harness `scripts/gw_profile`, draft PR #108) put about 98% of the gateway's CPU in
      per-chunk relay work on its one event loop, its own time per request growing with
      how busy that loop is. Reading from the pod (anyio, httpcore, h11, TLS in Python)
      was about 30% of it.
    - **The fix: PR #123, "gateway: cheaper relay per chunk (the named fix for C10 rule
      (b))".** The gateway's upstream pool reads pods through `loom_gateway.upstream_net`:
      httpcore over the event loop's own transports, TLS in the loop's SSL transport
      (uvloop's in production), no anyio cancel scope or Python TLS per read. A read of
      data already received still takes a loop turn once the reads since the last turn
      would pass 64 KiB, the bound anyio's reads gave, which the stream cut
      (`client_too_slow`) relies on. The wire contract is unchanged (§9 of
      [phase1-contracts.md](phase1-contracts.md), "Transport": TLS 1.3, HTTP/1.1, the same
      pool, timeouts and keep-alive), and so are the request log's timing fields. Three
      candidates were measured; only this one's gain was confirmed by an independent
      re-computation from the raw runs. The other two (per-chunk SSE and JSON fast paths,
      draft PR #120; a garbage-collector freeze and two gateway processes, draft PR #118)
      were not shown beyond the same-code noise and are not in it.
    - **The target, stated before any fix** (the profile's results, section 9): in the
      harness at `pinned-burn-2x` (twice C10's rate, a 25% CPU burner beside the gateway)
      on a Neoverse N2 runner, the c2-form gap (p95 of the time outside the pod round
      trip, gateway path minus direct path) at most 5.0 ms in every candidate run of a
      same-job A/B, against 11.1-13.9 ms on 24324b4's code.
    - **Measured** (workflow `gw-profile`, job `ab`, draft PR #124; base `main` d3f39f2,
      candidate `main` plus PR #123 at 76340aa, the final code; order base, candidate,
      candidate, base; every run valid). Three runs, six jobs: 48460260654 and 48460264557
      (both settings on N2), 48460262636 (`pinned` on N2, `pinned-burn-2x` on V3, not
      comparable to the target). `pinned-burn-2x`, the two N2 jobs, base mean -> candidate
      mean (candidate runs):

      | Job (run) | c2-form gap, ms | gateway CPU, % of a core | own p95 / p50, ms | loop lag p95, ms |
      |---|---|---|---|---|
      | 48460260654 | 14.39 -> 9.99 (9.78, 10.19) | 30.75 -> 24.20 | 11.94 -> 7.81 / 4.15 -> 2.91 | 3.10 -> 1.62 |
      | 48460264557 | 12.16 -> 8.96 (9.21, 8.72) | 27.75 -> 22.70 | 10.13 -> 7.14 / 3.78 -> 2.74 | 2.74 -> 1.49 |

      The (b) form there (one pair, noisy: up to 7 ms between runs of the same code) went
      9.11 -> 9.54 and 5.02 -> 6.11 ms. At C10's own rate (`pinned`), three N2 jobs: c2
      7.52 -> 5.55 (5.73, 5.38), 7.16 -> 5.57 (5.51, 5.62) and 8.83 -> 6.28 (6.73, 5.83)
      ms; gateway CPU 15.70 -> 12.45, 14.65 -> 12.05 and 17.55 -> 13.35%; own p95 6.55 ->
      4.43, 5.59 -> 4.57 and 7.07 -> 5.10 ms. The same-code A/A noise on N2 (the harness
      README) was up to 1.7 ms of c2 and 4.1 points of CPU at `pinned-burn-2x`, 0.74 ms of
      c2 at `pinned`: every c2, CPU and own-time gain above is larger. The longest gen-2
      collection (2x: 84.8 -> 74.4 and 61.1 -> 58.9 ms) is within the same-code spread.
      An earlier head (a4aa897, without the 64 KiB turn) measured the same in three N2
      jobs at 2x (runs 48448383330, 48448383988, 48448388197): c2 7.31-10.29 ms per
      candidate run.
    - **The target is NOT met.** The final code's candidate runs at `pinned-burn-2x` on
      N2 were 8.72 to 10.19 ms: 3.7 to 5.2 ms over 5.0 in every run. Even at C10's own
      rate, with the gateway at 12-13% of an N2 core, c2 was 5.38 to 6.73 ms. So, by these
      runs (an estimate, not measured), meeting the target at `pinned-burn-2x` would need
      the gateway's CPU per chunk cut by about half again. What is left in the candidate's
      profile at 2x (py-spy self time, the two N2 jobs): sending to the client 25-26%, the
      event loop's C code 25-27%, the SSE parse and rewrite 14-15%, httpcore and h11 about
      14%, the stream relay and asyncio hand-offs about 14%. The first two hold the
      socket writes and reads, which no Python change removes.
    - **What the runner cannot show.** When this was written, and for a0f7154's rehearsal
      below, the box was a Neoverse N1 (t4g.medium), slower per core than N2, and its
      gateway shared 2 vCPUs with the pool manager, billing, web,
      Prometheus, Grafana and the host agents; the harness stands in for those with a 25%
      CPU burner only. Its network to the pod is the internet (33-53 ms round trips), not
      loopback with a fixed 34 ms. How much of the runner's gain the box gets is not known
      (there is no box number at the rehearsal's C10 shape for 24324b4's code: 24324b4
      cannot run PR #113's rehearsal). Whether its c2 or (b) gap would be
      within 10 ms was not known when this was written: no mock rehearsal at C10's shape
      existed on the box then (the profile's results, section 9). By about 17:35Z on
      2026-12-10 one had run, and both its forms were over 10 ms ("Since (2026-12-10)"
      below).
    - **What this record is not.** It is no prediction that the next paid 8B session
      passes C10. That session is judged by C10's own rules, (b) and c2, and a miss is a
      FAIL. The FAIL of C10 and C18 on 24324b4 stands.
    - **Since (2026-12-10).** PR #123 merged as a0f7154, and that release's free
      rehearsal on the box (mode m3, mock pod, C10's shape) recorded, not gated, a (b)
      form of 14.502 ms and a c2 form of 16.163 ms, with the pair not like-for-like by the
      paid rule. Both are over 10 ms; the NO-GO at 17:27:07Z names them, and the pair not
      like-for-like, as its reason, and
      no paid 8B had run on a0f7154 by about 17:35Z that day
      ([phase1-m4-acceptance.md](phase1-m4-acceptance.md), "Release a0f7154
      (2026-12-10)"). There is no box number at the rehearsal's C10 shape for 24324b4's
      code to compare: 24324b4 cannot run this rehearsal (PR #113, which adds it, came
      after 24324b4). The box numbers that exist for 24324b4 come from other setups (the
      paid 8B on a real pod, and the 2026-12-08 rehearsal's older shape), so they are not
      comparable with a0f7154's rehearsal.
19. **Recorded 2026-12-10: after the 8B session on a0f7154 failed C10.** A record of the
    user's answers and of the fix named before the next run; it changes no pass rule and
    no limit. Results: [phase1-m4-acceptance.md](phase1-m4-acceptance.md), "The box-type
    trial (2026-12-10, free)" and "The 8B session on a0f7154 (2026-12-10, paid)".
    - **What happened.** The user's words of about 18:15Z, typed: "i want you to try m8g
      medium and if that doesnt work then c8g large. i approve whatever terraform stuff."
      The box moved from t4g.medium to m8g.medium and then to c8g.large in a free trial
      (18:42:41Z to 19:52:11Z). The user's words of about 19:44:46Z, typed: "yes on keeping
      c8g large for now. and yes on the paid run. C0 confirmation still holds, no auto pay
      or auto reload or top up as of this moment. is that all thats needed?" The paid 8B
      session on a0f7154 (20:09:42Z to 22:20:37Z, on c8g.large) FAILED: driver exit 1, 20
      items PASS, C10 FAIL, C18 PENDING (its console look not made). C10: (c) gateway TTFT
      p95 727.787 > 402.058 ms and TPOT p95 45.277 > 42.681 ms; (a) direct TTFT p95
      408.818 > 391.954 ms; (b) 727.787 > 418.818 ms; c2 9.528 <= 11.743 ms and (r) held;
      C11 4.454 ms. The FAIL stands for a0f7154.
    - **The measured causes, from the read-only diagnosis** (`m4ops/m4-a0f7154/evidence/
      8b-2/diag/DIAGNOSIS.md`; not a verdict). The engine stopped five times in C10, about
      2.5 to 6.8 s each, while it compiled vLLM 0.30.0's Triton sampling kernels
      (`_topk_topp_kernel`, the three `_topp_sb_*` split kernels, `_gumbel_sample_kernel`),
      each stop starting when the driver's once-a-minute sampled trickle request reached
      the pod during greedy load; `_topk_log_softmax_kernel` compiled earlier, at 20:22:13Z
      on C5b's logprobs request, outside the stops; vLLM 0.30.0's V2 model runner registers
      no warm-up for these kernels ("JIT kernel warmup finished in 0.00s"), and, read from
      code (not seen on a second pod), every pod starts with an empty compile cache. With
      no stop in any direct repetition, rule (a) still missed by 16.9 ms; no product fix
      for that part is known.
    - **The user's answers** (question form, read at about 23:34:04Z;
      `m4ops/m4-a0f7154/evidence/8b-2/user.txt`, its last section), exact: (1) "Build all
      of it now (Recommended)", for the fix of the engine stops (three pod changes: a
      pre-compile plugin, a warm-up and a must-be-clean probe before ready, a compile guard
      after ready; and more host records in the pod sampler); (2) "Both runs
      (Recommended)", for paid measurements before another full 8B session (option text:
      "Bench run first (about $1-1.50 with its smoke, cap $3, bench budget), then the probe
      pod (about $1.10, cap $2.50, inside M4's $48). Recommended because the bench run is
      the only one that separates a slow host from what our pod adds, and the probe is the
      only one that proves the freeze fix before a gate session."; the probe pod in it
      changes answer 13's "no separate diagnostic pod run", as the form's text for the
      option "Only the probe pod" said: "Reverses your 2026-12-09 choice of no separate
      diagnostic pod"); (3) "Yes, switch to m3
      now (Recommended)" (the box is in mode m3 since its poolmgr start at
      23:34:46.029Z); (4) "Write now, merge when green (Recommended)", for this record.
    - **The fix named before the next run.** For the engine stops: the work on branch
      `pod-freeze-fix`, PR #141 ("pod: compile the sampler kernels before ready (vLLM
      plugin, warm-up and probe, compile guard)"), opened on 2026-12-11 at 00:18:35Z. When
      this was written it was open, not merged, not in a release and not measured. For
      rule (a)'s miss without a stop, no fix is named.
    - **The box.** The decision the box's move changes: M3 spec §15 D3, "Instance
      architecture": "Keep `t4g.medium` (arm64), as plan §3." §5's and §6's statements
      about the t4g.medium hold up to 2026-12-10, as marked there.
20. **Decided 2026-12-11: a pod refused before its engine starts (PR #145).** The owner's
    message, read at about 2026-12-11T06:04:19Z (the PC clock), one pasted block of six
    numbered decisions with no other words; its item 4, exact: "PR #145: a create answer
    with a persistent volume fails the run, but first run one cheap L40S smoke on that
    code to see what a real create answer says, before any FP8 smoke. A pod refused before
    the engine starts is not one of the two FP8 smoke runs; record it with its cost and
    tell me before creating another. No automatic retry of a misplaced pod. Yes, count
    refused pods' money in the bench's spend." This changes §3 step 3 and answer 9(c),
    which kept out of the two runs only "a run that never got a pod". How PR #145 builds
    it (the operator's reading, not the owner's words):
    - **A persistent volume fails the run.** A create answer whose `mounts.persistent`
      names a volume: the pod is terminated, the run fails, and its `pod_refused` event
      names the volume (`reason` `persistent_volume`).
    - **The money.** Every pod the bench creates and refuses before its engine starts is
      in the bench's spend (`bench_spend`, which `max_spend`, the overall cap and the
      next `bench plan` read): at create, one row of the pod's rate (as any pod is
      accrued: the larger of its API `cost` and `bench/prices.yaml`, plus its disk) times
      its life, from just before the create to the terminate's answer; at start (the
      placement read in the pod), the pod is a host already and its own rows count it,
      so its refusal row holds 0. "At create" includes a pod a failed create made anyway
      (no answer, a 5xx, or a 2xx the bench cannot use), which the bench finds by its
      name and terminates (`reason` `create_failed`). An estimate: RunPod's billing is
      the record. For a persistent volume the estimate is known to leave out the
      volume's own charge, which bills apart and has no price in the bench: the event,
      the spend row and the record say so (`excludes`, `spent_excludes`); before the
      owner is told, the operator checks in RunPod that the volume is deleted and reads
      its charge in RunPod's billing; M4's C0 refuses such a record (its cost is known to
      be too low), so the owner decides how it counts. C0 refuses a record for the same
      reason when a pod refused at create was not terminated (its terminate failed,
      `terminated` not true): no teardown knows that pod, it can bill until its TTL
      watchdog or the reaper stops it, and the bench accrued it only up to the failed
      terminate. Each kept pod's `terminated` goes into `m4-start.json`.
    - **A create whose pod is not known** (added after review; the owner's answer in the
      question form read at about 2026-12-11T07:48Z, the option chosen: "Fix, then merge
      (Recommended)", to the question "PR #145 (bench: refused pods' money counted, the
      FP8 smoke count, your item 4 recorded) is green and reviewed with one finding left:
      a pod made by a failed create can go uncounted when the bench cannot find it (rare;
      up to about $1.18). It changes how M4 counts smoke runs, so it needs your own yes.
      Merge it?"; the option's description: "A worker fixes the finding: such a create is
      recorded and holds the next RunPod run until you are told."). When a create gets no
      usable answer and the search by its name raises or finds no pod, the bench cannot
      know whether RunPod made a billed pod. It records `pod_create_unknown` (the pod's
      name, the create's status and error, the search's error or "found no pod"), one
      spend row of $0 with the note "unknown pod: RunPod's billing is the record", and
      holds the next RunPod run until the pod's name is given with `--after-refused-pod`.
      Before that, the operator checks RunPod's pod list for a pod of that name and
      RunPod's billing for its charge, and tells the owner. Both of the run's records
      list it (`unknown_creates`), and M4's driver refuses such a record (as for
      `terminated: false`): its cost is not known to be complete.
    - **Not one of the two runs, decided by recorded facts.** The bench writes
      `refused-before-engine.json` only when the run's own events show a `pod_refused`
      (or a `pod_create_unknown`) and no `engine_started`; the 70B's C0 takes it as
      `--fp8-smoke-refused`, keeps it in `m4-start.json` with each pod's id and reason,
      adds its cost to M4-to-date and does not count it in `MAX_SMOKE_RUNS`. Without
      that file the run counts (given as `--fp8-smoke-record`, answer 21). `MAX_SMOKE_RUNS` (2), the $1.25 smoke cap, the $35 and
      the $48 are unchanged by PR #145 (PR #150 then made the cap and the total one
      number, $52.50, answer 23).
    - **Tell the owner before another.** After a RunPod run with a refused pod, `bench
      plan` (so `bench run` and `bench reproduce` too) refuses the next RunPod run, exit
      3, until each refused pod is named with `--after-refused-pod <pod id>`. Who needs
      it: the owner, who asked to be told before money goes to another pod. The flag is
      the operator's statement that the owner was told; the bench cannot check that,
      and records it in the run's events (`after_refused_pods`). It holds every RunPod
      run, not only the FP8 smoke (the operator's reading; the stricter one).
    - **No automatic retry.** A misplaced pod ends the provision; no other pod is created
      (a test counts exactly one create).
    - **The cap still holds by plan** ($35 when PR #145 was written; $52.50 since answer
      23; the check reads `M4_CAP_USD`). Refused runs are not held out of M4's open cap,
      so before each FP8 smoke run the driver checks M4-to-date + $1.25 x the counted
      runs still allowed ≤ the cap (§3, stop rules, "Before each FP8 smoke run").
    - **The L40S smoke first.** `runpod-smoke-lab-terms` (one Secure 1x L40S pod,
      `max_spend` $1.00) on a commit with PR #145's code, before any FP8 smoke: the
      steps and what each answer means are in `runbook-runpod.md`, "Before the FP8
      smoke: one L40S smoke that shows a real create answer". If its create answer names
      a persistent volume, that smoke fails by the rule above, and that answer goes to
      the owner before any FP8 smoke. Its cap: the owner's answer in the question form
      asked at about 2026-12-11T07:47Z and read at about 07:48Z (the PC clock), to the
      question "Your item 4 asked for one cheap L40S smoke on PR #145's code before any
      FP8 smoke, to see what a real create answer says. The spec is
      runpod-smoke-lab-terms: one L40S pod, cap $1.00 from the bench budget (planner
      estimate $0.30, worst case $0.83). It runs on the operator EC2 after #145 merges.
      Go, with that cap?", the option chosen: "Go, cap $1.00 (Recommended)". It still
      waits for PR #145's merge; this PR runs nothing and changes no cap.
21. **Decided 2026-12-11: one more FP8 smoke run after a pass (PR #145).** The owner's
    answer in the question form asked at about 2026-12-11T07:47Z and read at about
    07:48Z (the PC clock), the option chosen: "One more after a pass (Recommended)", to
    the question "A 70B retry after a failed 70B runs on a new release, and that release
    needs its own FP8 smoke run. As PR #145 is built, no FP8 smoke may start once one has
    passed, so the retry your $52.50 cap covers could not run. What should the FP8 smoke
    rule be?"; the option's description, exact: "A second counted run may start after a
    pass, only for a new 70B release; still two runs in all. Costs nothing beyond what
    $52.50 already prices. If run 1 fails, run 2 goes to the first 70B and no retry is
    left. It changes the recorded smoke rule in #145. Recommended because without it the
    70B retry you chose to cover cannot run at all." This changes §3 step 3 and the stop
    rules, which allowed no run once one had passed. How PR #145 builds it (the
    operator's reading, not the owner's words):
    - **The rule, by recorded facts only.** Before each FP8 smoke run
      (`plan --before-fp8-smoke`): fewer than `MAX_SMOKE_RUNS` (2) counted runs so far;
      and, if a counted run passed, the release on the box differs from the commit that
      run was made on. A refused run (answer 20) uses no run.
    - **Where the facts come from.** The bench writes `run-record.json` at the end of
      every run: its id, `git_sha` and `git_dirty` (the bench's `git_info`, the values its
      provenance carries), its status, its recorded spend, and the facts of §3 step 3's
      pass rule (which cells' engines started, which have a `quality` event, the `gate`
      events with their reasons, `quality_failed`, `divergence_failed`). The driver takes
      it as `--fp8-smoke-record` and applies the pass rule itself, plus the status
      `completed`. The commit counts only when the tree was clean. The facts of each run
      are never the operator's typing: a run given as `--fp8-smoke <run id>
      --fp8-smoke-usd <usd>` (no record) counts, but its result and commit are not
      recorded, so it lets no further counted run start and cannot be the 70B's smoke.
      The release on the box comes only from the acceptance directory's `release.json`
      (a typed `--release` must agree with it and never stands in for it).
    - **The driver's own list of runs** (added after the review of ad11717). Which runs
      exist is not a fact the bench can hand over by itself: a run whose record is never
      given would be missed. So the driver keeps its own list in `m4-start.json`. Each
      run is saved when its record is first given, by the check before a smoke run or by
      the 70B's C0 (a failed C0 too); later checks need no record again. When the check
      exits 0 it also adds the start it allowed (the box's release and the time) to the
      list of starts in `m4-start.json`, kept for good (added after the review of d884ea4:
      round 7 dropped a start once a record answered it, so a record given later was never
      compared with it). The next check, the 70B's C0 and `verdict` are refused until a
      run record (`run-record.json` or `refused-before-engine.json`) of a run that began
      at or after that time (and before the next start) is given; with no such record
      (the bench wrote none), the operator goes to the owner.
      A run's record now carries its `started_at` and `ended_at`, and `pods_seen`: a run
      that got no pod and spent nothing (it only waited for stock, or the bench's planner
      refused it, for which the bench now also writes a record) answers its start and is
      not one of the two. C0, the check and `verdict` also refuse a counted run on the
      commit of a passed run that began after that pass (or when either start time is
      not recorded). Each counted run is matched to the start it answered, the latest
      start at or before its recorded start time, and its recorded clean commit must be
      that start's release (added after the review of 9d6cca0). Otherwise a smoke run from
      a checkout at another commit C, while the box stays on release A, would read as a
      pass on an older release and allow a second counted run on A. A counted run with no
      recorded start time or no start before it, and a second run on one start, counted
      or not (started without its own check; one run of any kind per start is the
      operator's reading, the stricter one), are refused too (added after the review of
      d884ea4). All of this is read from the whole list of runs and starts, so the answer
      does not depend on the order the records are given in, nor on which command (the
      check, the 70B's C0, `verdict`) sees them first; each problem stays, and the next
      check, the 70B's C0 and `verdict` are refused until the owner decides. A run given
      again whose id is already kept is refused, and the kept run stays, unless it is the
      same entry or a bench record that replaces a typed `--fp8-smoke` entry at a cost at
      least as high (added after the review of d884ea4, where a typed cost of $0 had
      replaced a recorded $1.20). A run whose pods were all refused before any engine
      started has two bench records with one id (`refused-before-engine.json` and
      `run-record.json`); the driver takes it only by the first, and refuses the
      `run-record.json` of such a run (`refused_pods` or `unknown_creates` set, no
      `engine_started_cells`), so the order the two are given in cannot make it one of
      the two runs (added after the review of 0a79936, where the run-record given first
      made it a counted, failed run). What
      this still depends on, plainly: the driver sees only the runs
      whose records are given to it. If the operator starts a run without the check and
      then never gives that run's record, the driver cannot see it. Starting a run
      without the check is against the runbook; giving every record is the operator's
      duty, and the PR text says so.
    - **Stricter than before, for the 70B's C0.** C0 now needs a counted run recorded as
      passed on the release's commit (the spec's "on the M4 release's commit", which only
      the operator's MANUAL answer checked before); the MANUAL answer is still asked. A
      pass with no recorded commit allows no second run and is not this release's smoke.
      `verdict` asks the same of `m4-start.json`.
    - **The money.** Nothing changes in the caps here: `MAX_SMOKE_RUNS` 2, the $1.25 smoke
      cap, `M4_CAP_USD` (PR #150 changes it to $52.50, answer 23). Since one counted run
      may still start after a pass, r (§3, the open cap) is now the counted runs not yet
      used, so after a pass with one run used $1.25 stays held out, in the 70B's session
      too: there the open cap is the cap − M4-to-date − $1.25. Before a second run on a
      new release, §3's check still needs M4-to-date + $1.25 ≤ the cap (a test shows the
      arithmetic at $52.50: $51.25 + $1.25 = $52.50 may start, $51.26 may not; at the $35
      cap this was written for: $33.75 + $1.25 = $35.00 may start, $33.76 may not).

22. **Decided 2026-12-11: the 70B's price row.** The user's message, read at about
    2026-12-11T06:04:19Z, decision 1, exact: "70B price row: yes, update it to RunPod's real
    price for 2x H100 SXM. Read the price from the API, show me the number and what it does
    to the 70B's budget, and put it in the release the next 8B runs on." The API read
    (2026-12-11T06:05:17Z, a public `gpuTypes` query, no key): $8.78/h for a Secure Cloud
    2x H100 SXM pod, stock "High" (it was $7.98/h, read 2026-10-08). `bench/prices.yaml`
    holds it since (PR #150). What it does: the 70B's price ceiling $9.24/h (it was
    $8.42/h), its `plan` $23.87 (it was $21.75), the reaper's tail on the 70B $23.10 (it
    was $21.05), the guard's reservation per 70B create $2.9267 (it was $2.66) (§6).
23. **Decided 2026-12-11: M4's driver cap and the user's M4 total, one number, $52.50.**
    The user's answer in the question form (asked at about 07:29Z, read at about
    07:46Z). The question, exact: "M4's driver cap and your M4 total (one number for both;
    today $35 and $48). The 70B now plans $23.87 at RunPod's new price, so under $35 no 70B
    retry fits. Which number?" The option chosen: "$52.50 (Recommended)". Its description,
    exact: "Covers your whole list at the high estimates: one 70B, both FP8 smoke runs,
    one 70B retry on a new release (with its own 8B), and 2 more 8B tries before the
    first 70B. No top-up. Thin margins if all costs are high: $0.32 on the cap, $0.23 on
    the balance. Up to $4.50 more than today's $48. Recommended because it is the only
    option that covers the list, and the most the $50 balance plus $2.50 of bench-paid
    smoke can back." So `M4_CAP_USD` is $52.50 (it was $35 from 2026-12-01) and the
    user's total for all of M4 is $52.50 (it was $48 from 2026-12-05, answer 11). C0's
    MANUAL `cap_usd` answer is 52.50. The serving balance check is unchanged (at most $50,
    at least the session's plan). Answer 8's acceptance and answer 11's other parts stand
    as given. Note by the operator, not the user's words, recorded with the answers: as
    PR #145 was built, no FP8 smoke may start once one has passed, so the "one 70B retry
    on a new release" in the description needed a further rule change, which the user
    was asked next. The user's answer is answer 21 ("One more after a pass
    (Recommended)"), built and merged with PR #145. How it works at $52.50 (the operator's
    check, from the driver's formulas): the second run's $1.25 stays held out after a
    pass (r = 1), so before the first 70B the driver needs M4-to-date + $1.25 + the 70B's
    plan $23.87 ≤ $52.50, that is M4-to-date ≤ $27.38 (≤ $28.63 had r been 0); the 70B
    retry runs at r = 0 either way, so its check (M4-to-date ≤ $52.50 − $23.87 = $28.63)
    is the same as without the hold. The $1.25 held earlier is the money the second run
    then spends, so the hold takes nothing from the list the cap was chosen to cover.
24. **Decided 2026-12-11: the serving guard, $29.50, checked by C0.** The same form. The
    question, exact: "The pool manager's monthly spend guard (today 32.5). It is the only
    code that stops pods the manager creates on its own. Which value?" The option chosen:
    "$29.50, checked by C0 (Recommended)". Its description, exact: "Admits every pod your
    list needs. A lost manager after its own second pod then ends at $49.67 at most,
    inside the $50 balance. Cost: in a narrow case (the driver counting over 1.7% more
    than RunPod bills; measured 0.94%) a 70B start could be refused, which is recorded as
    a FAIL. Recommended because it is the only value that keeps the lost-manager case
    inside the money in the account." So both M4 serving files hold `monthly_cap_usd:
    29.5`, `m4_session.SERVING_GUARD_USD` is $29.50, and C0 and the probe refuse a
    serving file whose guard is not exactly $29.50, or is above $29.50 less M4's spend in
    earlier UTC months (both checks apply; before, any guard up to 32.5 less that spend
    passed). Where the number comes from: §6, "M4's money from 2026-12-11" and "Lost
    manager".
25. **Decided 2026-12-11: "Re-runs after a FAIL" confirmed for M4; a no-capacity stop.**
    The user's message, read at about 06:04:19Z, decision 3, exact: `"Re-runs after a
    FAIL": confirmed as written in CLAUDE.md, for M4.` So that rule (CLAUDE.md,
    "Acceptance gates: no explained misses", "Re-runs after a FAIL"), until then the
    operator's reading, is the user's rule for M4, as written. The user's answer in the
    second question form (asked at about 07:47Z, read at about 07:48Z). The question,
    exact: "If a paid 8B or 70B session stops because RunPod has no capacity (no pod made,
    $0), the driver records the session as FAIL. May the same release run again, or does
    it need a new release like any other FAIL?" The option chosen: "Same release may
    re-run (Recommended)". Its description, exact: "Read as the rule's own clause: a
    pre-defined, automatically detected invalid measurement. Nothing was measured and
    nothing was spent. The stop stays in the record as it is. Recommended because no
    release 'that changes the product for the measured cause' can be named when nothing
    was measured." So a paid session that stops on `no_capacity` (§3, "No capacity"),
    with no pod made and $0 spent, may run again on the same release; its stop stays
    recorded as it is. No code changed for it: the driver does not refuse a session on a
    release whose earlier session failed (C0 refuses a live row, a hold, a pod RunPod
    still lists, and the money and report checks of §4), so the rule is the operator's to
    follow.
26. **Decided 2026-12-11: the calendar, a smoke failure that leaves no run, refused or
    misplaced smoke pods, and the 70B's customer price.** The user's typed message, read
    at about 2026-12-11T07:56:21Z, items 1 to 4, exact:
    - 1: "The calendar: yes. Plan for the last 70B (a retry included) to be done with
      every M4 pod gone before 2027-01-01 00:00Z, and the teardown by 2027-01-03." So §3,
      "The calendar".
    - 2: "A smoke failure that leaves no run for a release that needs one: stop and ask
      me." So §3, stop rules, and §3 step 3.
    - 3: "Refused or misplaced FP8 smoke pods: count them in the bench's spend and in my
      M4 total, by hand, as you recommended." So §6, "FP8 smoke".
    - 4: "The 70B's customer price: I decide after M4. Record that the row is under my
      20% rule until then; change nothing now." So `config/models.yaml` records it
      beside the 70B FP8 row and in its header, with the arithmetic: the row's cost at
      the SLO, measured at $8.0156/h, is about $0.5230 / $0.7299 per 1M input / output at
      $8.8156/h ($8.78 + the 260 GB disk), so its prices ($0.571 / $0.797) are about cost
      plus 9.2% on each side. No price changed.
    Items 5 and 6 of the same message are operator actions, not rules for M4 (recorded in
    `docs/PLAN.md`, Decisions, "Money and rules after the price change (2026-12-11)").
    Nothing in this answer changes a limit, a price or the driver's code.
27. **Recorded 2026-12-12: rule (a) after the Lab-terms draws and the probe.** A record;
    it changes no pass rule and no limit. Four bare pods on the Lab's terms on 2026-12-11
    gave TTFT p95 geometric means 362.181 / 351.249 / 367.015 / 342.373 ms against the
    Lab's 338.9468 (high 360.854), read by their before-the-run note as bands C / B / C /
    A (`m4ops/m4-a0f7154/evidence/w3-lab-terms/`). The probe of 2026-12-11 on 2bf3a65
    (attempt 1, pod ta27y2xbmrnjqn, US-MO-1; `m4ops/m4-2bf3a65/evidence/probe-1/`): the
    freeze fix OPEN as the kit printed it (the compile guard's watch through the end of
    step (c) not shown; 3 of 15505 sweep requests answered 502); the sampler's TTFT and
    TPOT bands (A). The user's answer (a pasted block in the operator session, at
    2026-12-12T01:34:30Z), exact: "My answers to the direct-path decision: 1. Rule (a):
    unchanged, plus the RTT field in the records. Merge #151 when it is green and
    reviewed. 2. Speed check: not now. 3. Reading 1, used once. No correction of rule (a)
    is named. 4(iv). The OPEN result: Not held. 6. More draws: not now. Engine or config
    work: not now. The two free reads: after M4. 8. The pod proxy's 502: fix it in the
    next release. Item 5 is moot after the probe, so "do not build the next release until
    I have answered item 5" no longer blocks the next release.". Recorded: C10 rule (a),
    its code and the Lab row are unchanged. The C10 records hold each request's connection
    min_rtt (ms) at its response headers (direct path: the round trip to the pod; gateway
    path: the Docker-bridge round trip to the gateway, not to the pod), information only.
    How "Re-runs after a FAIL" (M4 spec §9 item 25, `main` f2234985) applies to rule (a)'s
    miss of 2026-12-10: reading 1, "3. Reading 1, used once. No correction of rule (a) is
    named.": the next counting 8B may run on a release that changes the product for the
    FAIL's measured cause (the engine freezes, #141); rule (a) is measured again there.
    Used once: after a second rule (a) miss with no measured cause, no counting 8B runs
    until a release changes the product for a measured cause of it, or rule (a) is
    corrected to measure the right thing at least as strictly. Whether a correction
    measures the right thing is the user's own decision, recorded by name, never the
    operator's reading. Corrections of rule (a) the user judges, by name, to measure the
    right thing at least as strictly: none, "No correction of rule (a) is named.". The
    probe of 2026-12-11 on 2bf3a65 (attempt 1) read the freeze fix OPEN, as the kit
    printed it, and the sampler's TTFT and TPOT bands (A) (BEFORE-PROBE §3). OPEN, and any
    print that is not one of BEFORE-PROBE §2's readings, is never "shown" and holds a
    counting 8B until the user decides that case (the operator's reading, not the user's
    words). For this OPEN: not held: the next counting 8B does not wait for a second
    probe; this OPEN stays OPEN in the record and is never read as shown, "4(iv). The OPEN
    result: Not held.". A fix for the pod proxy's 502 in the case a free CI test
    reproduces (the probe's three 502s, 3 of 15505 sweep requests; their cause not
    measured, and the fix may not remove them) goes into the next release, "8. The pod
    proxy's 502: fix it in the next release.". The cases the probe did not give (freeze
    fix "shown", "not shown" or "not measured", or no probe result; a sampler band (B),
    (C) or "not measured") have no answer here (the operator's reading, not the user's
    words). The FAILs of 2026-12-09 and 2026-12-10 stand.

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
10. (No question: the user's own decision of 2026-12-05, recorded above as 10.)
11. (No question: the user's own rule and decisions of 2026-12-05, recorded above as 11.)
