# Phase 1 M4 acceptance

**M4 has not passed.** This is the record of two FAILED M4 8B sessions: on release 24324b4
(2026-12-09) and on release a0f7154 (2026-12-10). The paid
8B session of 2026-12-09 (00:13:37Z to 01:23:42Z) failed C10 and C18: the driver exited 1
with 20 items PASS and 2 FAIL. No FP8 smoke ran and no 70B session ran. M4's verdict script
(`loom-m4-acceptance verdict`, 2026-12-09T09:38:01Z) exited 1 with "M4 FAILED": failures
"m4-8b.json: the session did not pass: c10 FAIL; c18 FAIL"; incomplete "no m4-70b.json:
the 70b session has no report" and "m4-start.json records no passed FP8 smoke run (§3 step
3)". The FAIL stands for 24324b4, and no further gate session runs on that release (spec
§3 stop rules; CLAUDE.md, "Re-runs after a FAIL"). M4 to date after it: $2.4662 by the
driver ($2.4413 settled by RunPod) of the driver's $35 cap and the user's $48 for all of M4.

On 2026-12-10 up to about 17:35Z: release a0f7154 (the
merge of PR #123, the gateway fix named for C10's rule (b) miss; it carries every PR since
24324b4) was built and deployed in mode m3, its release log scan passed, and its free
rehearsal passed by the driver, but the rehearsal's (b) form was 14.502 ms and its c2 form
16.163 ms, over C10's paid 10 ms limit; the NO-GO at 17:27:07Z names both, and the pair
not like-for-like, as its reason.
**No paid 8B had run on a0f7154 by then**, so no 8B gate result existed for it: its
rehearsal's passes, the C5b cut among them (spec §3 step 1's gate for the paid sessions),
are not 8B session results. No M4 spend that day up to then; M4 to date was unchanged.
Section "Release a0f7154 (2026-12-10)".

Later on 2026-12-10: the box was moved from t4g.medium to c8g.large, by way of
m8g.medium, in a free trial
(18:42:41Z to 19:52:11Z), whose three rehearsals on c8g.large had both forms at or under
10 ms. **The paid 8B session on a0f7154 (20:09:42Z to 22:20:37Z, on c8g.large) FAILED:**
the driver exited 1 with 20 items PASS, C10 FAIL and C18 PENDING (its console look not
made). C10: gateway TTFT p95 727.787 > 402.058 ms and TPOT p95 45.277 > 42.681 ms (rule
(c)), direct TTFT p95 408.818 > 391.954 ms (rule (a)) and gateway 727.787 > direct 408.818
+ 10 ms (rule (b)); c2 and (r) held; C11 4.454 ms. The FAIL stands for a0f7154. No FP8
smoke and no 70B ran. M4 to date: $3.6251 by the driver ($3.5914 settled by RunPod) of
the driver's $35 cap and the user's $48. The box went back to mode m3 at 23:34:46Z.
Sections "The box-type trial (2026-12-10, free)" and "The 8B session on a0f7154
(2026-12-10, paid)".

M4 is the first real-pod serving run: one Qwen3-8B pod, then one Llama 3.3 70B FP8 pod,
each through the real gateway on the M3 box, with the FP8 smoke between them
([phase1-m4-spec.md](phase1-m4-spec.md); §3 order and stop rules, §4 items C0-C19, §6
money, §7 driver, §9 the user's answers). The earlier releases' attempts (076e3db and
9cf1e8d, 2026-12-05) are kept below, with their failures.

Evidence: the driver's reports (`/var/lib/loom/acceptance/` on the box, copied to the
operator's folder `m4ops/m4-24324b4/evidence/` on the PC: `rehearsal-1/`, `8b-1/`,
`teardown-1/`), the read-only diagnosis (`m4ops/m4-24324b4/analysis-8b-1/`,
`DIAGNOSIS-SUMMARY.md`) and the user's words with their times (`8b-1/user.txt`,
`teardown-1/user.txt`). Reports: `m4-rehearse.json` sha256 43542a18...16f4cbe8,
`m4-8b.json` 2acb8db6...b6b28753, `m4-teardown.json` dff0ec8c...946325d6, `m4-verdict.json`
700f4245...b5caf874, `m4-start.json` bef980cc...fc916491. Every number below is from those
files, except those about 2026-12-10 (release a0f7154): they are from the operator's folder
`m4ops/m4-a0f7154/evidence/` (section "Release a0f7154 (2026-12-10)", with its report's
sha256), and the merge and run times from GitHub, except some of the user's words of that
day and their times, and the operator's answer of about 17:35Z with the state it records,
which that section says come from the operator's session notes. The box-type trial and
the 8B session on a0f7154 rest on the same folder: `trial-m8g-medium-0/` to
`trial-c8g-large-3/`, the trial run sheet `m4ops/m4-a0f7154/trial/TRIAL-RUNSHEET.md`, and
`8b-2/` (report `m4-8b.json` sha256 fdde32f4...78073d0f; `user.txt`, `times.txt`,
`gonogo.md`, `check.txt`, `switch-m3.txt`; the read-only diagnosis `diag/DIAGNOSIS.md`),
as each section names.
"Not measured" means nobody saw it.

## Stages on release 24324b4

Release `main` 24324b4 (`images` run 47749585308), on the box from the B20 deploy of
2026-12-07 (23:23:47Z to 23:26:06Z, exit 0) until a0f7154's deploy of 2026-12-10 (11:52:17Z
to 11:54:37Z); M4's stages on 24324b4 used that one deploy and no other. Over
9cf1e8d it adds PR #72 (the gateway reuses pod connections: the product change for C10's
and C11's measured cause on 9cf1e8d, a new TCP and TLS connection per stream), PR #73 (the
driver tightened: NOT RUN fails a session, no re-run after a miss, C3 needs the other-IP
host's report; C5b, C12, C15, C18 and C19 tightened; the bench client keeps its connection
to the gateway, spec §9 Q10 (1)), PR #79 (bench quality gate), PR #82 (C19 option A,
`Retry-After` an integer of 1-240 s), PR #83 (the gateway logs the TLS reason; trust probe)
and PR #84 (a restarted manager answers `warming` / `adopting` with `Retry-After` 15).

| Stage | When (UTC) | Result | Cost |
|---|---|---|---|
| Rehearsal (mode m3, mock pod) | 2026-12-08 02:47:41Z to 02:53:54Z | pass (driver exit 0; C10's labels below its table) | $0 |
| 8B session, attempt 1 (mode m4-8b) | 2026-12-09 00:13:37Z to 01:23:42Z | FAIL: C10 and C18 (driver exit 1) | $1.2434 by the driver; $1.2357 settled by RunPod |
| FP8 smoke (bench account) | none | not run: spec §3 allows it only after every 8B gate passed | $0 |
| 70B session | none | not run: spec §3 needs every 8B gate and the FP8 smoke passed | $0 |
| Teardown (mode m3) | 2026-12-09 09:35:08Z to 09:36:51Z | partly: its C18 PASS by the driver (exit 0), but the lease prefix was not read at the teardown and the network volumes came from the API, not the console; not M4's final teardown (below); NOT RUN under C18's rule merged since with PR #109 (spec §9 Q17) | $0 |
| Verdict (`loom-m4-acceptance verdict`) | 2026-12-09 09:38:01Z | FAIL: "M4 FAILED (exit 1)" | $0 |

## The rehearsal (2026-12-08, free)

Mode m3, mock pod `local56a6e50e48bb`, run 02:47:41Z (start of the follower) to 02:53:54Z,
driver exit 0, $0. Two independent readers (workflow run `wf_a2e5afda-5b2`) gave every item
PASS with no evidence missing.

| Item | Driver | Result | Numbers (`m4-rehearse.json`) |
|---|---|---|---|
| C0 | PASS | pass | plan $0 (2,820 s); M4 to date $1.2228, open cap $31.2772 of $35; acceptance container peak 195 MB, box free 2.36 GB |
| C7 | PASS | pass | wake 503 `model_unavailable`, `Retry-After` 240; ready after 27.0 s |
| C1 | PASS | pass | four SDK calls; TLS 1.3; wrong name refused |
| C4 | PASS | pass | usage prompt 559 = engine 559, completion 120 = 120, 6 requests, 0 streamed chunks without usage |
| C5a | PASS | pass | residual 0 tokens (bound 80); billed prompt 38 = engine 38; `aborted` |
| C5b | PASS | pass | `client_too_slow` fired; cut at 698,174 bytes from the gateway's own `stream cut` line, under 6 MB (spec §3 step 1's gate for the paid sessions); billed 394 = engine 394 |
| C11 | PASS | pass | overhead p50 6.62 ms; 20 epochs, 20 gateway rotations verified, 20 direct new connections |
| C10 | PASS | pass (the checks the rehearsal's rule names; its (a), (b), (c) labels: below) | 0.5 req/s, one 90 s repetition per path; 43 ok, 0 errors on each path; gateway 5xx rate 0; (r) held |
| C18 | PASS | pass | 31 rows, 0 live, session spend $0, stop after 35.5 s |

The rehearsal's C10 rule labels, as the user decided on 2026-12-08 (about 03:35Z, option 1;
[PLAN.md](PLAN.md), Decisions, "C10 rehearsal labels (2026-12-08)"): the report labels (a),
(b) and (c) "pass", but a rehearsal has no Lab comparison, so **(a) and (c) are not
measured** (they checked only their error rates, 0 on both paths), and **(b) is recorded,
not gated**: gateway TTFT p95 232.709 ms against a bound of 41.855 ms (direct 31.855 ms +
10), `pass` false, `gated` false (the mock ignores `cache_salt`). None of the three is a
pass. The label fix (PR #92, merged into `main` as 5a7a80f on 2026-12-08) changes labels
only; it was in no built release until a0f7154 (2026-12-10; "Release a0f7154
(2026-12-10)").

## The 8B session on 24324b4 (2026-12-09, paid)

The user's go: "Go: start now", chosen in the question form at about 00:12:34Z (the
question named the run, about 2.5-3 h, worst case $3.50). The box was switched to mode
m4-8b at 00:12:42Z (apply exit 0) and the driver started at 00:13:37Z (report
`started_at` 00:13:44Z). P1 as the user amended it on 2026-12-07, in their words: "why
though. can we continue dev assumign b7 behaves? i dont want to wait weeks for this" (M4 may
run before B7 passes; B7 stays partly; B20 still had to pass). B20's row on `origin/main`
read pass before the start (`b20-row-1.txt`). Spec §9 Q10 (1), the bench client keeping its
connection to the gateway, has the user's "Yes, approve (1)" (2026-12-08 at 00:01:12Z,
quoted from `origin/main` 73fd601 read at 2026-12-08T03:46:53Z; [PLAN.md](PLAN.md),
Decisions, "B20 delivery control and C10's client connection (2026-12-07)"). Two pods:
`1do565kq537qd6` (US-TX-3, 1x L40S, $1.1010/h, created 00:14:19Z, terminated by C6) and its replacement `kplte6jirp1m85` (US-MO-1, gone
at its lease at 01:21:59.68Z in C15). No failed bootstrap. The report: `passed` false,
`complete` true, `not_run` [], `missing` []. Two independent readers (`8b-1/stage-8b-result.json`)
each gave FAIL; their combined stage verdict is INCOMPLETE, `failure_kind` `gate_failed`.

The driver's verdict and the record's verdict per item. They differ for C19 (partly) and C8
(the driver writes PASS; C8 has no pass rule, so the record writes "recorded, not gated").

| Item | What (spec §4) | Driver | Result | Numbers (`m4-8b.json`) | Seconds |
|---|---|---|---|---|---|
| C0 | Preflight and the MANUAL confirmations | PASS | pass | release 24324b4; plan $3.4220 (9,420 s); M4 to date $1.2228, open cap $31.2772 of $35; `cap_usd` 35; serving balance $48.7943445666 (00:14:10Z), between the plan and $50; 0 RunPod pods; lease writer put, list, get, delete ok, a put outside its prefix `AccessDenied`. `auto_pay_off`, `auto_reload_off`, `no_top_up` true on the user's words of 2026-12-08 at 07:29Z ("no top up or recharge and i didnt add anything") and 07:34:21Z ("wait im telling u rn that those things are off and i wotn turn them on"), given 16.7 h before the prompt and labelled in `user.txt` as this session's confirmation; the operator's console read at 00:07:56Z showed "Auto-Pay Disabled" | 34.2 |
| C7 | Cold start | PASS | pass | wake 503 `model_unavailable`, `Retry-After` 240; ready after 191.0 s (estimate 240 s); create to first token 186.1 s; stages: running 12.0, ssh online 22.8, weights 48.9, engine healthy 186.1 s; all 8 stages present | 191.4 |
| C13 | Pod setup (README 1-3) | PASS | pass | CPython 3.12.3 on sshd's and PID 1's PATH; uids loomproxy 10002, loomengine 10003; proxy files 0600 loomproxy; `/etc/loom` 0711, `/opt/loom` 0755; the allowlist one /32 address | 1.1 |
| C14 | sshd and lease (README 4a-b) | PASS | pass | 1 authorized key, the manager's; password and keyboard-interactive login off; a throwaway login refused (rc 255); lease record = pod epoch 1796776482 | 2.9 |
| C1 | mTLS path, the SDK's four calls | PASS | pass | wake 503 with `Retry-After` 240; four calls answered; TLS 1.3; wrong name refused; usage on every streamed choice chunk (24 of 24, 25 of 25); the repeat call cached 112 prompt tokens | 3.4 |
| C4 | Usage equals the engine's tokens | PASS | pass | prompt 567 = engine 567; completion 120 = engine 120; 6 requests; cached tokens billed 128 = 128; 0 other orgs' rows; 0 streamed chunks without usage | 31.2 |
| C2 | Refused without our client certificate | PASS | pass | no certificate: 0 bytes, EOF; throwaway CA: 0 bytes, EOF; no token: 403; 2 handshake-failed lines in the proxy log, not rotated | 2.5 |
| C5a | Usage on a client hang-up | PASS | pass | residual 1 token (bound 25); billed prompt 38 = engine 38; `aborted`; engine idle 2.2 s after | 7.5 |
| C5b | Usage on a slow-reader cut | PASS | pass | `client_too_slow` fired; cut at 634,814 bytes (gateway log), under 6 MB; billed completion 326 against engine 327 (residual 1, bound 30); billed prompt 36 = 36 | 14.7 |
| C16 | Metric names and GPU fields (README 5) | PASS | pass | `/metrics` 200; the 6 required vLLM metrics present (118 vLLM metric names); L40S, driver 595.112.07, CUDA 13.2, matching `gpu_type_id` | 1.8 |
| C17 | SIGHUP during a stream (README 6) | PASS | pass | 2,000 of 2,000 tokens across the re-key; proxy pid 4532 before and after; serial changed; 1 reload; the request after got 200 | 46.6 |
| C11 | Gateway p50 added overhead < 10 ms | PASS | pass | 400 pairs in 20 epochs: direct p50 70.398 ms, gateway p50 76.875 ms, overhead p50 **6.477 ms**; gateway p99 92.201 minus direct p99 88.029 = 4.172 ms (the paired differences' p99 is 20.596 ms); 20 of 20 gateway rotations verified; 20 direct new connections | 86.2 |
| C10 | Load test against the Lab | FAIL | FAIL | one valid attempt: gateway TTFT p95 **430.418 > 423.218 ms** and TPOT p95 **45.828 > 42.681 ms** (rule c); gateway TTFT p95 **430.418 > direct 392.989 + 10 = 402.989 ms** (rule b); rule (a), the direct path, and rule (r) held. "C10 in detail" below | 1,702.1 |
| C3 | Refused from another IP with a valid client certificate | PASS | pass | from the operator EC2 at 54.205.174.42 (equal to `--other-ip`); probe 00:21:04.66Z inside the certificate's validity (00:19:46Z to 00:35:46Z); TCP connected, 0 bytes back, no ServerHello; the pod's log: 1 `refused` line at 00:21:04.715Z, 0 handshake lines; key and certificate deleted on the host | 26.4 |
| C8 | Gateway-to-pod RTT (recorded, not gated) | PASS | recorded, not gated (no pass rule) | before C10: p95 39.988 ms (n 491); during C10: gateway histogram p95 53.059 ms (n 1,417), the gateway log's raw p95 52.364 ms, direct raw per-connection min_rtt p95 47.837 ms; TCP connect p50 36.98 ms | 1,702.7 |
| C9 | GPU metrics | PASS | pass (rule: `nvidia-smi` parses and shows utilisation > 0 on every GPU under load) | 342 nvidia-smi samples, 0 errors, 252 under load; under load GPU util mean 99.21%, memory peak 41,511 of 46,068 MiB, power mean 312.4 W; the API half, recorded: the RunPod API's util mean 100% | 1,706.2 |
| C14 (renewal) | Lease renewal across C10 | PASS | pass | the lease epoch moved by 300 s after 250.9 s; 3 renewals ok, 0 errors; record = epoch 1796777089 | 254.8 |
| C19 | One pod CA rollover (runbook steps 1-3) | PASS | partly: the proxy half of the runbook's trust scan was not read over the whole window, and no longer can be | every check the driver names held: 4 failed requests of 187, each a 503 `model_unavailable` with `Retry-After` 15 inside its step's manager-restart window; adoption 2.5, 2.4, 2.5 s. "C19 in detail" below | 403.9 |
| C12 | No prompt text in any log | PASS | pass | the refused request got 400; 258 patterns: 0 matches in the pod's files (`engine.log` 533,152 bytes, from 23,445 at C13) and 0 in 28,765 lines of 9 containers | 1.9 |
| C6 | Exact usage when the pod is terminated mid-stream | PASS | pass | error chunk 1.4 s after the terminate, `upstream_lost`; billed 35 / 73 = the client's last usage; detected in 16.2 s (window 105 s); row `terminated`, `runpod`, `pod_lost`; then 503; replacement `kplte6jirp1m85` ready after 545.3 s (running 296.5 s, weights 420.2 s; the second C7 sample) | 564.5 |
| C15 | The pod terminates itself at its lease (README 4c) | PASS | pass | pod `kplte6jirp1m85`; lease epoch 01:21:36Z; clock offset measured (6 rounds); last answer 01:21:58.649Z; gone at 01:21:59.68Z, 23.7 s after the epoch; poolmgr down 998.6 s; 0 RunPod pods, no lease record | 1,007.3 |
| C18 | Teardown verified | FAIL | FAIL; its data-transfer check was not made inside the session | money: \|balance drop 1.1908 - spend 1.2434 - line items 0\| = 0.0526 > $0.05. "C18 in detail" below | 89.6 |

### C10 in detail

Workload `chat-sharegpt` at the Lab's rate 2.2134 req/s, three repetitions per path (each a 255 s
run: a 45 s warm-up, then a 210 s measured window), run in the order G0, D0, D1, G1, D2, G2 (G through the gateway, D
straight to the pod from the poolmgr container). The Lab bounds (`reports/8b-config-sweep-v1/leaderboard.csv`,
bf16): TTFT p95 high 360.854 ms, TPOT p95 high 42.6806 ms, tokens/s low 627.5736. One
attempt (`reason` first), valid: `invalid_reasons` [], `product` [] (no gateway restart,
no CPU limit, 0 unsent, error rate 0 on both paths). The user's words of 2026-12-05: "A
miss is a fail": no re-run was made or allowed.

| Rule | Value | Bound | Verdict |
|---|---|---|---|
| (c) gateway TTFT p95 | 430.418 ms | 423.218 (Lab high + the gateway log's raw RTT p95 52.364 + 10) | miss |
| (c) gateway TPOT p95 | 45.828 ms | 42.681 | miss |
| (c) gateway tokens/s | 718.146 | ≥ 627.574 | held |
| (a) direct TTFT p95 | 392.989 ms | 408.691 (Lab high + direct raw RTT p95 47.837) | held |
| (a) direct TPOT p95 | 41.011 ms | 42.681 | held |
| (b) gateway TTFT p95 against direct | 430.418 ms | 402.989 (direct + 10) | miss (gated) |
| (r) new upstream connections per pair | gateway 20 / 8 / 6, direct 21 / 7 / 7 | direct + max(5, 2% of requests) | held |

Per repetition, client TTFT p95 through the gateway 439.181 / 455.974 / 398.187 ms and
direct 394.516 / 398.295 / 386.253 ms; the gateway's own TTFT p95 from its log 427.0 /
445.7 / 393.55 ms (the client-to-gateway leg 12.2 / 10.3 / 4.6 ms). Against 9cf1e8d
(2026-12-05): gateway TTFT p95 653.5 and 627.5 ms then, 430.418 ms now; C11 12.2 ms then,
6.477 ms now.

What the read-only diagnosis measured (`analysis-8b-1/DIAGNOSIS-SUMMARY.md`; facts, no
verdict changes): the engine paused twice, both times inside gateway windows (G0: about
7.5 s from 00:21:50Z; G1: about 3.3 to 4 s from 00:37:57Z); every stream stopped during
each pause, and the GPU read 0% inside the first. These pauses account for the TPOT miss
and most of the TTFT gap in repetitions 0 and 1. Separately, the gateway path spends 11.1
to 12.2 ms more than the direct path outside the pod round trip, at the mean, in every
pair: that alone is over rule (b)'s 10 ms budget even without a pause, so the pauses
explain no part of the (b) miss away, and the FAIL stands. Not measured: why the engine paused (no engine log was kept and the pods are gone),
and whether the gateway's extra time is its own code or CPU contention on the 2-vCPU box.
No product change can be named for the pauses from this data.

A reader's doubt about the test, and what the later diagnosis found: in each repetition
the gateway and direct tokens/s are equal (707.619, 686.3, 762.648), and their geometric
mean and interval equal the Lab's (718.146, 627.574 to 821.789). The diagnosis
(`DIAGNOSIS-SUMMARY.md` §3; `diagnosis-parts.json`) found the check coarse, not a
throughput measurement, but able to fail without an error, through missing usage or
shorter generation. It does not cause this FAIL.

Spec §6 has the operator record the box's `CPUCreditBalance` and `NetworkOut` at C0 and
after C10: neither was read during the session. A later read-only read (about 09:31Z,
`analysis-8b-1/box-cpu/results.md`) shows the credit balance at 568.7 to 576 of 576 through
the session, `unlimited` mode, and a highest 1-minute CPU of 38.66% of the instance from
00:20Z to 00:50Z; `NetworkOut` was not read.

### C18 in detail

The driver's half at 01:22:11.6Z: 0 pods (the driver, and RunPod at 01:23:33Z and
01:26:36Z), 33 `serving_pods` rows all terminated, lease keys [], 0 network volumes;
reaper dry run 01:22:30Z, 0 targets, no error; P1a and P1b OK at 01:22:38Z. Money: the
balance went from $48.7943445666 (C0) to $47.6035642712 (read at 01:23:33Z, 93 s after the
last pod was gone): drop $1.1908 against the driver's spend $1.2434, gap 0.0526 > the $0.05
limit (max($0.05, 2% of spend)). FAIL, recorded at 01:23:42Z. Later reads: $47.5586753462
at 01:26:36Z (drop $1.2357); RunPod's per-pod bill (`/v2/billing/pods`) for the session's
two pods $1.2356692, so on settled data the driver counted $0.0077 (0.63%) more than RunPod
charged. The later reads change no verdict: the FAIL stands for 24324b4. The diagnosis's
reading: the balance was read before RunPod had posted the session's last charges. C18's
rule was changed after this run (PR #109, merged 2026-12-09 as 0c11be8; spec §9 Q16 and
Q17): the spec works the stored data through on the new rule ("The stored data on the
corrected rule"), and the recorded FAIL of C18 on 24324b4 stands whatever that gives.

The data-transfer check was not made on the session's lines inside the session. The user
chose on 2026-12-08 (about 08:18:07Z) that the operator's read of the billing page replaces
the user's look ("Yes, your read replaces mine") and to "Add a second, later read
(Recommended)", with C18 a pass in the record only if both reads are clean. The console
reads, each by the operator (Claude, the main session) in the user's Chrome, read only:

| Check | When (UTC) | What it showed |
|---|---|---|
| Look inside C18's wait (`look-c18.json`) | 01:23:05Z to before 01:23:33Z | no row of the session: the page is "1 hour behind" and its last hourly row was Dec 5, 6:00 AM PST; balance $47.60 |
| Second read, 75-90 min after the stop (`console-c18-late.txt`) | 02:39:29Z to 02:50:20Z | no row of the session: Dec 9 could not be chosen in the date picker, "Today" (Dec 8) showed no rows; balance $47.56. Why the hours were absent is not established |
| Third read, outside the wait (`console-c18-look3.txt`) | 09:30:30Z to 09:32:00Z | the session's two hours: Dec 8 4:00 PM PST $0.824 (GPU cloud $0.816, Storage $0.008) and 5:00 PM PST $0.412 ($0.408, $0.004); Daily Dec 9 $1.236; no tab, column or row for data transfer, egress, network or bandwidth. It changes no verdict |

### C19 in detail

The first live measurement of PR #84. The rule is option A, the user's choice of
2026-12-06: "A but add this to a later phase/milestone so it happens (B)". Under A a client
failure passes only as a 503 `model_unavailable` inside a measured manager-restart window
(manager start to adoption done), and each such 503 must carry `Retry-After` with an
integer of seconds from 1 to 240 (the user's yes, 2026-12-06; spec §4 C19, §9 Q12); any
other failure fails C19. B (zero-downtime rollover, no failed request allowed) is planned
for M5 ([issue #80](https://github.com/arulster17/loom/issues/80)). Before: the pod's certificate from `Loom pod CA
2026-12-08` (3bfca413), the only CA. New CA `Loom pod CA 2026-12-09` (ad759c78), made on a
later UTC day than the CA in use. Steps, from the report's manual list (prompt
`started_at` to `answered_at`): 1 add 00:49:43.08Z to 00:51:09.30Z (86.2 s); 2 switch
00:51:10.55Z to 00:53:06.83Z (116.3 s); 3 drop 00:53:08.08Z to 00:55:21.77Z (133.7 s).
The operator saw the prompts at 00:49:55Z, 00:51:19Z and 00:53:19Z (`times.txt`), and the
helper ran 63, 95 and 115 s (`c19-step1.txt` to `c19-step3.txt`). Each apply
exited 0 with its gate true (the operator's helper, fixed on 2026-12-08, reads every check
of the runbook's Gate sentences but P3's, which is read later); step 2's apply was first
refused twice and step 3's three times by `loom-deploy`'s designed 120 s waits (exit 2),
then applied. Manager-restart windows: 00:50:22.20Z to 00:50:29.48Z, 00:52:44.79Z to
00:52:51.97Z, 00:55:07.03Z to 00:55:14.13Z; adoption 2.5, 2.4 and 2.5 s; 0 new pod rows.
Requests: 187 sent, 183 ok; the 4 failures (2 in step 1, 1 each in steps 2 and 3) were each
a 503 `model_unavailable` with `Retry-After` 15, sent and answered inside its step's
window; the steady stretches before step 1 and after the last adoption 15 of 15 and 15 of
15; longest idle 3.2 s. Trust failures: 0 in the manager's log at each step and rescan, 0
on the gateway, 0 gateway upstream failures. The pod's proxy log, read once at C19's end
(00:55:55Z): 0 handshake lines, 0 reload failures, pid 4532, not rotated. End state: 1 CA,
`Loom pod CA 2026-12-09`, signer.

P3: read at 02:05:40Z, 70 min after step 3 (`alarm-p3-after.txt`): P3 OK with no state
change since 2026-12-02 (none since the session's start); G3 OK. The CA-expiry metric has
a data point in every 5-minute bucket from 00:00Z to 02:00Z but 01:05Z, 01:10Z and 01:15Z,
which fall inside C15's poolmgr stop (the operator's reading, not a separate measurement),
and shows the new CA's validity from the 00:55Z bucket on.

Why "partly": the runbook's trust scan ([runbook-pod-ca.md](runbook-pod-ca.md), "Trust
scan, every rollover") covers the proxies over the whole window, to the scan after step 3
(about 01:26Z). Pod `1do565kq537qd6`'s proxy log after 00:55:55Z, up to its terminate in
C6, and the replacement `kplte6jirp1m85`'s whole proxy log were never read for TLS
handshake lines, and both pods are gone (`proxy-half-not-measured.txt`, 01:37:38Z). So the
proxy half is not measured for that span, and C19 is partly in the record.

## Teardown (2026-12-09, free)

The box was switched to mode m3 from 02:40:58Z (`switch-m3.txt`: apply exit 0, poolmgr
`StartedAt` 02:41:30Z; the end time 02:41:44Z is from the operator's `times.txt` only;
signer ad759c78).
The teardown was held until the user chose, at about 09:25Z, "Now, if the page shows the
hours (Recommended)" (the operator first reads the billing page; it runs only if the
session's hours show). The operator's read at about 09:30Z to 09:32Z showed them, and the
teardown driver ran 09:35:08Z to 09:36:51Z, exit 0.

| Item | Driver | Result | Numbers (`m4-teardown.json`) |
|---|---|---|---|
| C18 (teardown) | PASS | partly: PASS by the driver, but the `serving/leases/` prefix was not read at the teardown (the driver took `m4-8b.json`'s 01:22:11Z read; facts 5 and 8 below), and the network volumes came from the API, not from the console the spec's C18 names; not M4's final teardown; NOT RUN under C18's rule merged since with PR #109 (spec §9 Q17) | 33 rows, 0 live; volumes 0 (the API's `/v2/network-volumes` [] at 09:36:41Z); reaper dry run 09:36:06Z, 0 targets; P1a and P1b OK 09:36:17Z; balance $47.5586753462 (09:36:41Z); drop since the baseline ($50 at 2026-12-05T07:50:53Z) $2.4413 against the serving spend since then $2.4661: gap -0.0248 (the driver counted more), within $0.05; line items 0; console look 09:36:06Z to 09:36:40Z inside the wait: the hours of both M4 sessions, each with GPU cloud and Storage amounts and no data-transfer line |

Facts the two readers of the teardown (run `wf_dc08b6e1-88d`, about 11:00Z) found (1 to
7), and one the record's own fact-check found (8); none changes the driver's verdict, and
none is explained away:

1. This cannot be M4's final teardown: the pass rule wants it after both sessions' C18,
   and no 70B ran. A later teardown is needed after any future sessions.
2. The user's confirmation for the operator's look: on 2026-12-08 the user's answer ("Yes,
   your read replaces mine") was asked about the 8B session's C18. For the teardown the
   user chose "Now, if the page shows the hours (Recommended)" at about 09:25Z. At about
   11:00:52Z the user chose "Yes, for all M4 checks (Recommended)" (the operator's read
   counts as the C18 look for this teardown and every later M4 session and teardown, until
   the user says otherwise). That confirmation came after the teardown's look (09:36Z) and
   after the driver's PASS.
3. The Global Volumes tab says its usage is billed about a day late, so for 2026-12-09
   UTC it is not yet evidence (0 network volumes by the API). A re-read after
   2026-12-10T08:00Z is planned and not made.
4. `m4-start.json` (box mtime 2026-12-09T00:14:19Z): `started_at` and the balance
   baseline 2026-12-05T07:50:53.978778Z, baseline $50, `fp8_smoke` [], `fp8_smoke_passed`
   false.
5. In mode m3 the teardown did not list RunPod's pods or the lease prefix itself
   (`runpod_pods` null, `lease_keys` null): it took them from `m4-8b.json`'s C18 at
   01:22:11Z, an item that is FAIL on money though its pod and lease lists were empty.
   Independent read: serving `/v2/pods` [] at 09:36:41Z. The `serving/leases/` prefix was
   not read again at the teardown, by the driver or anyone else.
6. A later read at 10:55:07Z to before 10:56:39Z (79-81 min after the look) showed the
   page unchanged: no new row, no data-transfer line. Its two billing screenshots are
   byte-identical to the first look's; they are separate captures of an unchanged page
   (the capture tool's own files, times and hashes are listed in
   `console-c18-late-screenshots.txt`), and the late read's rows rest on its page text.
7. `m4-teardown.json`'s own `release` field is null and its `model` field reads
   `llama-3.3-70b-instruct-fp8`; the verdict reads neither.
8. The teardown's "volumes 0" rests on the API (`/v2/network-volumes` [] at 09:36:41Z,
   `balance-c18.txt`) and the billing page's Storage and Global Volumes tabs. The spec's
   C18 has the operator check network volumes in the RunPod console; the teardown's look
   (`look-c18-td.json`) read the billing page only and did not open the console's volume
   page (the 8B session's look did: its Create volume start page, no list of volumes).

Money identity on settled data: the drop $2.4413246538 equals RunPod's `/v2/billing/pods`
total $2.441324644 within $0.00000001. Operator EC2 at 09:37:42Z: no `op` processes,
`~op/loom` at 24324b4 with a clean tree, bench account 0 pods and 0 volumes, bench balance
$139.1086478533, no probe key left in the C3 folders, no FP8 smoke logs. Box at 09:38:49Z:
release 24324b4, mode m3, trust bundle 1 CA `Loom pod CA 2026-12-09` (ad759c78, signer,
expires 2028-12-08Z), 0 live pod rows, `pod-ca-next` empty, no in-progress marker. The
operator EC2 `i-0afd71bb126207128` is still running (to delete after M4, which is not done).

## Release a0f7154 (2026-12-10)

This section records 2026-12-10 up to about 17:35Z. The day's later events are in the
sections "The box-type trial (2026-12-10, free)" and "The 8B session on a0f7154
(2026-12-10, paid)" below. **No 8B session had run on a0f7154 by about 17:35Z.** So no 8B gate
result existed for this release: the rehearsal's passes below, its C5b cut among them
(spec §3 step 1's gate for the paid sessions), are not 8B session results. The FAIL of
24324b4 stands. No M4 spend on 2026-12-10 up to then, and M4 to date was unchanged:
$2.4662 by the driver, the sum of its figures per stage ("Money": $0.0071 + $1.2157 +
$1.2434; $2.4413 settled). The
rehearsal's own C0 recount read $2.4661 (below).

Evidence: the operator's folder `m4ops/m4-a0f7154/evidence/` on the PC: `deploy-1/`,
`scan-1/`, `rehearsal-1/`, `8b-1/gonogo-result.txt` and some of the user's words with their
times (`user-c0.txt`: about 10:55:07Z and 16:46:09Z; `user-g13f.txt`: about 16:30:40Z;
`scan-1/notes.txt`: about 16:42:59Z; `8b-1/gonogo-result.txt`: the 10 ms answer of about
10:48Z). The user's other words in the list "The user's words on 2026-12-10" and their
times are not in that folder or on GitHub: they come from the operator's session notes on
the PC (its memory note `standing-answers-2026-12-10.md` and its handoff
`.claude/m4-8b-handoff-9.md`) and, for some of the answers of about 10:48Z, the operator's
run sheet `m4ops/m4-a0f7154/RUNSHEET.md`, as the list "The user's words on 2026-12-10" says
for each. The operator's answer of about 17:35Z and the state it records come from that
handoff.
Report `m4-rehearse.json` sha256 2cc89a96...93c905a6.

**The release.** `main` a0f71542c4c7eebc3eb137ea244796bf676a2cd7, the merge commit of PR
#123 (2026-12-10T11:29:33Z). `images` run 48535970988, dispatched from `main` at 11:29:56Z,
green at 11:34:51Z. It carries every PR merged since 24324b4, 36 in all, from #85 to #133:
the 35 that `git log 24324b4..a0f7154 --first-parent` shows, merged into `main`, and #107,
merged on 2026-12-09 (19:51:59Z) into #106's branch `diag-gc-pauses`, which reached `main`
only through #106's merge (281b730), so a first-parent log does not show it. The
operator's list `deploy-1/prs-carried.txt` has only the 35 and misses #107. Each merge's
diff was read. Those that change the product (code or config in the images or on the box)
or M4's driver, gates or rehearsal, seven in all:

- PR #123, "gateway: cheaper relay per chunk (the named fix for C10 rule (b))" (product:
  the gateway's upstream read and relay path): the fix named before the run for the
  measured cause of C10's rule (b) miss
  ([phase1-m4-spec.md](phase1-m4-spec.md) §9 answer 18). Three wording-only points on its
  module docstring, from its fourth review, are recorded in its PR comment 7584226741 and
  not applied.
- PR #111 (product and driver: the gateway's loop-lag metric, the pool manager's pod logs
  and pod sampler, the pod's engine script; the driver's pod checks; the pod and the
  gateway record why the engine paused; spec §9 Q13).
- PR #110 (driver: C10's c3 and c2, and the bench's stream client the load uses; Q14).
- PR #109 (driver: C18's settled money check, later look and teardown money before the
  switch, and `loom-deploy`'s two new M4 commands for them; Q15 to Q17).
- PR #113 (driver and the bench's mock engine, which the box's m3 mock pods run: the free
  rehearsal runs C10 at the 8B's rate, window and shape on the mock; the mock's new timing
  options are off unless set).
- PR #92 (driver: the rehearsal's C10 rule labels).
- PR #102, "poolmgr: the local backend holds its ports; a guard against pick-and-close port
  helpers" (product: the pool manager's local backend, which runs the box's m3 mock pods,
  keeps each pod's two ports reserved from create until the pod is dropped). Its own PR
  body said: "This changes product code: after merge it is not built (`images`) or
  deployed until M4 is done." It merged on 2026-12-08 (23:55:32Z) and was built and
  deployed on 2026-12-10, with M4 not done.

The other 29 PRs change only tests, CI, docs or the operator's scripts; none of them
changes what the box runs. Five of them touch files that are in the images' source tree
but run only in tests or in the dev stack's M1 and M2 suites: #99 and #121 (the tests'
port helper), #106 and #107 (the tests' garbage-collection plugins, and #107's moto-cache
plugin, which reached `main` in #106's merge), and #121 and #122 (the M1 and M2
acceptance suites, whose changed parts M4 does not call). #98 changes how `images` fetches
the pod proxy bundle's wheels (with retries), not the bundle, which is still checked against
`config/serving-artifacts.lock`. M4's spec, its prerequisites (B4, B7 and B20 of P1) or
its record are the subject of #85, #87, #88, #91 and #112. #87 and #88 change docs
only; #85, #91 and #112 change docs and the records-honesty test
(`services/devstack/tests/test_devstack_records_honest.py`). #121 also edits M4's spec, in
two passages that say where CI runs the local rehearsal (leg `m4-rehearsal` of job
`acceptance-suite`).

| Stage | When (UTC) | Result | Cost |
|---|---|---|---|
| Deploy (mode m3) | 2026-12-10 11:52:17Z to 11:54:37Z | done: apply exit 0 | $0 |
| Release log scan | 2026-12-10 16:37Z | pass: 0 hits in both log groups, the control request found | $0 |
| Rehearsal (mode m3, mock pod) | 2026-12-10 17:11:42Z to 17:24:19Z | pass by the driver (exit 0) and `check-report.py`; its (b) and c2 forms over 10 ms, recorded, not gated (below) | $0 |
| 8B session | none up to about 17:35Z | not run: NO-GO at 17:27:07Z, (b) and c2 over 10 ms and the pair not like-for-like | $0 |
| Box-type trial (mode m3, mock pod) | 2026-12-10 18:42:41Z to 19:52:11Z | recorded, not gated: m8g.medium 1 rehearsal, its forms invalid (pair not like-for-like) with c2 14.223 ms; c8g.large 3 rehearsals, both forms at or under 10 ms in each; the box kept on c8g.large | $0 at RunPod |
| 8B session (mode m4-8b, c8g.large) | 2026-12-10 20:09:42Z to 22:20:37Z | FAIL: C10; C18 PENDING, its console look not made (driver exit 1) | $1.1590 by the driver; $1.1500 settled by RunPod |
| FP8 smoke, 70B session | none on 2026-12-10 | not run: spec §3 needs every 8B gate passed first | $0 |
| Switch to mode m3 | 2026-12-10 23:34:21Z to 23:34:58Z | done: apply exit 0, poolmgr started 23:34:46.029Z | $0 |

**Deploy.** Run Command 7b3b81fe-8ddb-4d7a-a77c-db9d54afa3e6, sent 11:52:09Z; the apply
ran 11:52:17Z to 11:54:37Z, exit 0, from 24324b4. After it: every service at a0f7154, all
8 containers healthy on the manifest's images, serving mode m3, trust bundle 1 CA `Loom
pod CA 2026-12-09` (ad759c78, signer), 0 live pods, `pod-ca-next` empty, the site's sign-in
page 200. The operator EC2's `~op/loom` moved to a0f7154 with a clean tree (11:55:21Z). A
script to roll the box back to 24324b4 was written and not run (it needs the user's yes).

**Release log scan** (the CloudWatch scan [runbook-platform.md](runbook-platform.md) §5
requires on every release before an acceptance session): PASS at 16:37Z. Window from
16:29:58.919Z; in both log groups 0 events for the canaries, the prefixes, the completion
fragment, the key and its secret half; 50 or more unfiltered events in each group; the
control request (6f382e39-ba3a-41d9-94c7-21193dd92e21) found, status ok. The user made the
test-org key and saved it at the PC (file time 16:30:13Z); it never passed through the
conversation. Its file was removed at 16:37:39Z, and the user revoked the key: "revoked.
anything else blocking the 8b run" (about 16:42:59Z).

### The rehearsal on a0f7154 (free)

Mode m3, mock pod `local002597f4aa14`. The scan's own mock pod idle-stopped first (draining
from 17:10:46Z, drained and terminating at 17:11:01Z, by the manager's log), since the
rehearsal needs 0 live pods. Start sent at 17:11:35Z, report `started_at` 17:11:42Z,
driver exit 0 at 17:24:19Z, $0. The report:
`passed` true, `complete` true, `not_run` [], `pending` [], `missing` [].
`check-report.py rehearse` (the operator's reader, rules from the release's own
`m4_acceptance.py`) exited 0: every item PASS by the driver's rules.

| Item | Driver | Result | Numbers (`m4-rehearse.json`) |
|---|---|---|---|
| C0 | PASS | pass | release a0f7154; plan $0 (3,240 s); M4 to date $2.4661 in the report, open cap $30.0339 of $35 (the driver's recount from every pod row since M4's start, as the 2026-12-09 teardown's driver also read; the $2.4662 elsewhere in this record adds the driver's figures per stage in "Money", each to $0.0001; the operator's reading: the $0.0001 between them is that rounding); acceptance container peak 197 MB, box free 2.44 GB |
| C7 | PASS | pass | wake 503 `model_unavailable`, `Retry-After` 240; ready after 26.2 s |
| C1 | PASS | pass | four SDK calls; TLS 1.3; wrong name refused; usage on every streamed choice chunk (24 of 24, 25 of 25); the repeat call cached 112 prompt tokens |
| C4 | PASS | pass | usage prompt 559 = engine 559, completion 120 = 120, 6 requests, 0 other orgs' rows, 0 streamed chunks without usage |
| C5a | PASS | pass | residual 0 tokens (bound 81); billed prompt 40 = engine 40; `aborted` |
| C5b | PASS | pass | `client_too_slow` fired; cut at 704,344 bytes from the gateway's log, under 6 MB; billed 397 = engine 397 |
| C11 | PASS | pass | overhead p50 **6.348 ms** (direct 11.924, gateway 18.272); 400 pairs in 20 epochs, 20 gateway rotations verified, 20 direct new connections |
| C10 | PASS | pass (the checks the rehearsal's rule names; its labels and the 10 ms forms: below) | chat-sharegpt at 2.2134 req/s, one repetition per path (255 s: 45 s warm-up, 210 s window); 490 ok, 0 errors on each path; (r) held |
| C18 | PASS | pass | 35 rows, 0 live, session spend $0, stop after 22.5 s |

A rehearsal's C18 has no RunPod list, lease prefix, MANUAL, money or look half (the
report's note). C10's labels: (a) and (c) "not measured: no Lab comparison (errors within
1%)"; (b) and c2 "recorded, not gated". None of the four is a pass. The mock pod ran the
8B's C10 shape on the box's own CPU, with no internet round trip; it is not vLLM.

**The 10 ms forms.** The rehearsal's (b) form and c2 form, the two that item (15) of
`docs/PLAN.md`'s row "After the failed 8B on 24324b4 (2026-12-09)" names, and the two the
NO-GO checked. Both were over 10 ms:

| Form | Gateway path | Direct path | Difference | The rule's 10 ms |
|---|---|---|---|---|
| (b): client TTFT p95 | 312.22 ms | 297.718 ms | **14.502 ms** | over |
| c2: out-of-pod p95 (490 of 490 joined on each path) | 21.343 ms | 5.18 ms | **16.163 ms** | over |

The pair is also not like-for-like by the paid rule: the direct client's loop lag p99
9.469 ms is more than the gateway client's 7.981 ms + 1 ms. That lean makes (b) easier for
the gateway path. The prompt-cache share was 0.0042 on both paths. c2 pooled (information
only): gateway p50 8.743, p95 21.343, p99 44.83 ms; direct p50 1.454, p95 5.18, p99 11.317
ms. The operator's `rehearsal-forms.py` exited 2 ("RESULT: exit 2 (missing or invalid): NO
paid run."): on
the strict reading the pair is invalid, and both forms are over 10.0 ms in any case.

CPU, % of a core (mean / max over 42 samples per repetition; none at its limit):

| Container | Gateway repetition | Direct repetition |
|---|---|---|
| `loom-gateway-1` | 23.7 / 59.0 | 5.5 / 38.8 |
| `loom-poolmgr-1` (hosts the mock pod) | 27.6 / 45.0 | 42.9 / 76.5 |
| `loom-m4-acceptance` (the driver) | 16.0 / 24.4 | 0.2 / 0.5 |

What this rehearsal does not show. The mock pod and both load clients share the box's 2
vCPUs with the gateway, so the operator reads it as harder for the gateway path than a
paid run, where the pod is elsewhere; how much harder is not measured. There is no
"before" number on the box: 24324b4 cannot run this rehearsal (PR #113, which adds it,
came after 24324b4). So how much #123 changed the box's gap is not measured. The CI
harness numbers for #123 (spec §9 answer 18) come from another machine and another load.

**The NO-GO.** Written 2026-12-10T17:27:07Z (`8b-1/gonogo-result.txt`): no paid 8B on
a0f7154 in that window. Its reason: both forms over 10.0 ms and the pair not
like-for-like; it quotes the user's answer of about 10:48Z on 10 ms. Not done: no new pod
CA made, no switch to m4-8b, no C3 prepare,
no money spent. The box at 17:26:29Z: release a0f7154, mode m3, 0 replicas on both models,
trust bundle 1 CA `Loom pod CA 2026-12-09` (ad759c78, signer). The user was shown the
numbers.

### The user's words on 2026-12-10

Exact text, in time order; times are when the operator read them. The list holds the
user's words about M4 and the release that the M4 operator session (the session that ran
this release's merge, build, deploy, scan and rehearsal) received on 2026-12-10 up to
about 17:35Z, as that session's notes and the evidence record them. Later words, and the
user's words to other sessions, are not in it. Where an item names no file, its words and
time are in the operator's memory note `standing-answers-2026-12-10.md` only.

- Just before about 10:48Z (no time of its own recorded), a message the operator read
  from a screenshot of text and took as the user's: "Skip the long handoff. Update #123
  with main, get a fresh review, and tell me when it's ready for my merge yes. Then ask me
  for the images yes."
- About 10:48Z, standing answers for the time the user was away (about 5 to 6 hours, by
  the user's note). All six are in the memory note. The fourth answer and its time are
  also in `8b-1/gonogo-result.txt` and in the handoff `.claude/m4-8b-handoff-9.md`. The
  operator's run sheet `m4ops/m4-a0f7154/RUNSHEET.md` (written that day; it dates them
  about 10:48Z) also quotes exactly the third to sixth answers and part of the second
  ("List the PRs it carries in your report"):
  - "Yes: merge #123 when CI is green and the fresh review has no finding open."
  - "Yes: the images build from main after that merge. List the PRs it carries in your
    report."
  - "Yes: deploy, new pod CA, operator files, and the free rehearsal on the box."
  - "Go for the paid 8B only if the rehearsal's numbers are at or under 10 ms. Over 10 ms:
    no paid run; continue the gateway fix work in the test rig, merge nothing."
  - "After the 8B: stop and report. No FP8 smoke, no 70B until I'm back."
  - "Anything not covered here: stop and wait for me."
- About 10:55:07Z (`user-c0.txt`): "For C0: I just checked the RunPod serving account.
  Auto-pay is off, auto-reload is off, and there has been no top-up since the $50 funding
  on 2026-12-04. Use this for the 8B's C0."
- About 11:18:10Z, on PR #123's review loop: "Wording-only points on comments don't block
  the merge. Record them and merge once CI is green" (memory note).
- About 16:30:40Z (`user-g13f.txt`): "yes for 2. did the key work". Question 2, asked at
  about 11:47Z and again at about 11:57Z, without naming one session: may the operator's
  read of the RunPod console's network-volumes page in the user's Chrome count for C18's
  volume check?
- About 16:42:59Z (`scan-1/notes.txt`), after the release log scan: "revoked. anything
  else blocking the 8b run".
- About 16:46:09Z (`user-c0.txt`), after the operator asked whether anything had changed
  since the 10:55Z confirmation: "i reconfirm the auto pay/reload off and no top up."
- After the NO-GO (17:27:07Z), shown the numbers: "whyd we pick 10ms. can we fix this"
  (in the handoff only, which records no time for these words).

What happened, with times: three wording points from #123's fourth review were recorded
in PR comment 7584226741 (11:18:56Z) and not applied; #123 merged at 11:29:33Z as a0f7154;
`images` run 48535970988 ran 11:29:56Z-11:34:51Z; the deploy's apply ran 11:52:17Z to
11:54:37Z; the scan key's file time is 16:30:13Z and the scan passed at 16:37Z; the
rehearsal ran 17:11:42Z-17:24:19Z; the NO-GO was written at 17:27:07Z; no new pod CA was
made. The two C0 confirmations were for an 8B session that had not started by about
17:35Z. Up to about 17:35Z no gateway work had started after the NO-GO (the gateway
drafts' last commits are from before it), and nothing had been merged into `main` after
a0f7154.

At about 17:35Z the operator answered that 10 ms is the plan's own gateway promise
([PLAN.md](PLAN.md), Stack table: "p50 overhead well under 10 ms. Revisit Go if the
overhead test fails"), used by C11, C10's rule (b), c2 and the rehearsal rule, and put
three ways forward to the user: (1) more gateway code changes measured in the CI A/B rig
(draft PRs #108 and #120); (2) a bigger or faster box (a monthly cost and a `terraform
apply`; a price first); (3) the hot path in a faster language (the plan's "revisit Go").
The operator suggested starting (1) and pricing (2) at the same time. As of about 17:35Z
the user had not chosen one, and no limit was changed.

## The box-type trial (2026-12-10, free)

The user's words, typed, at about 18:15Z (quoted in the trial run sheet
`m4ops/m4-a0f7154/trial/TRIAL-RUNSHEET.md` and in `8b-2/user-session-1.txt`): "i want you
to try m8g medium and if that doesnt work then c8g large. i approve whatever terraform
stuff."

What happened (evidence `trial-m8g-medium-0/` to `trial-c8g-large-3/`). Each switch was a
`terraform apply` of the variable `instance_type` (an in-place stop and start of the same
instance, `i-07bd480ac77b290a8`), then a same-release apply of a0f7154 in mode m3, then a
read of the site:

| Step | t4g.medium to m8g.medium | m8g.medium to c8g.large |
|---|---|---|
| `terraform apply` sent | 18:42:41Z | 19:05:32Z |
| The apply | "Modifications complete after 34s", exit 0 at 18:43:21Z | "Modifications complete after 44s", exit 0 at 19:06:21Z |
| The instance's new launch time | 18:43:07Z | 19:06:07Z |
| First read with both status checks `ok` | 18:47:28Z | 19:09:00Z |
| Same-release apply of a0f7154, mode m3 | 18:47:43.692Z to 18:48:51.729Z, exit 0 | 19:09:23.077Z to 19:10:29.869Z, exit 0 |
| Site read | 18:49:17Z: sign-in page 200, `hooks.` health 200 | 19:10:51Z: sign-in page 200, `hooks.` health 200 |

Two later plans each said "No changes": at 19:11:23Z (`trial-c8g-large-0/plan-after.txt`,
the run sheet's step C5, which names `-var instance_type=c8g.large`) and at 19:45:03Z
(`plan-tfvars.txt`).
`infra/aws/platform/variables.tf` still has the default `t4g.medium`; by the operator's
notes, a line in the gitignored `terraform.tfvars` on the PC keeps the box on c8g.large.
The site's downtime in each switch by the Route 53 health check was not read. Alarms in
ALARM state, as read in the trial's five `alarms-*.txt` files and two `h2-1.txt` files
(an `h2-1.txt` file holds no time of its own; its time below is the file's modification
time): D1 (root disk, since 11:54:07Z) only at 18:42:04Z (`trial-m8g-medium-0/alarms-0.txt`);
D1 and S5 (retry job stopped, since 18:44:47Z) at 18:47:36Z by the file's modification time
(`trial-m8g-medium-0/h2-1.txt`); D1, H3 (webhook unreachable, since 18:49:19Z) and S5
(since 18:44:47Z) at 18:49:38Z (`trial-m8g-medium-0/alarms-1.txt`); D1 only at 19:04:57Z
(`trial-c8g-large-0/alarms-0.txt`); D1 and S5 (since 19:06:47Z) at 19:09:11Z by the file's
modification time (`trial-c8g-large-0/h2-1.txt`); D1 only at 19:11:24Z
(`trial-c8g-large-0/alarms-1.txt`) and at 19:53:48Z (`trial-c8g-large-3/alarms-end.txt`).

The rehearsals (mode m3, mock pod; the forms recorded, not gated; read by the operator's
`rehearsal-forms.py`, whose exit 0 means both forms valid and at or under 10.0 ms). In
every run the driver exited 0, `check-report.py` exited 0, and c2 joined 490 of 490
requests on each path:

| Type, run | Start sent; driver exit | (b) form, gateway - direct | c2 form, gateway - direct | C11 overhead p50 | `rehearsal-forms.py` |
|---|---|---|---|---|---|
| m8g.medium, 1 (the release's rehearsal 2) | 18:50:22Z; 19:02:08Z | 4.623 ms (296.949 - 292.326) | 14.223 ms (15.747 - 1.524) | 5.314 ms | exit 2: "INVALID: pair rep 2 not like-for-like by the paid rule (strict reading)" (the direct client's loop lag p99 7.056 ms > the gateway client's 5.73 ms + 1 ms) |
| c8g.large, 1 (rehearsal 3) | 19:12:05Z; 19:24:08Z | 4.674 ms (290.481 - 285.807) | 6.92 ms (8.646 - 1.726) | 4.019 ms | exit 0 |
| c8g.large, 2 (rehearsal 4) | 19:26:26Z; 19:38:10Z | 5.513 ms (290.028 - 284.515) | 7.706 ms (9.407 - 1.701) | 4.043 ms | exit 0 |
| c8g.large, 3 (rehearsal 5) | 19:40:21Z; 19:52:11Z | 3.817 ms (289.673 - 285.856) | 6.93 ms (8.774 - 1.844) | 4.06 ms | exit 0 |

Reports `m4-rehearse.json`: m8g.medium run 1 sha256 dddad3a7...cece993d; c8g.large runs 1
to 3 0c784974...fb0a9fa1, c23d023b...9fa73a12, c4e6b331...b872821c. No paid run and no RunPod
money in the trial. List prices in the run sheet (an estimate, not a bill): t4g.medium
$0.0336 an hour (the run sheet gives no monthly figure for it; $0.0336 x 730 h = $24.53 a
month, computed here), m8g.medium $8.23 a month more, c8g.large $58.22 a month ($0.07975 an
hour), $33.69 a month more than t4g.medium. The trial's own instance hours were not priced.

The user's words after the operator showed the m8g.medium run and c8g.large's runs 1 and 2
(run 3 was running), typed, read at about 19:44:46Z (`8b-2/user-session-1.txt`): "yes on
keeping c8g large for now. and yes on the paid run. C0 confirmation still holds, no auto
pay or auto reload or top up as of this moment. is that all thats needed?" The operator's
question before it, as that file records it: keep c8g.large "(+$33.70 a month, about $102
in total, over the $75 budget, reversing the earlier Keep t4g.medium)", and run the paid
8B on it. The decision it changes: M3 spec §15 D3, "Instance architecture": "Keep
`t4g.medium` (arm64), as plan §3." The $75 monthly budget (M3 spec §15 D12) and its alarm
are not changed by this record; they are the user's decision.

At about 19:47:12Z, in the question form (`8b-2/user-session-1.txt`): "Yes, your read
counts (Recommended)" (the operator's read of the RunPod console's network-volumes page
for C18's volume check) and "Yes, keep them (Recommended)" (copy the 8B's pod logs into a
kept folder on the box). At about 19:48Z, typed (handoff `.claude/m4-8b-handoff-10.md`):
"actually. pause after this rehearsal and give me a handoff to continue the work so i can
clear this session . i can re-approve whatever is needed in the new session". The paid 8B
did not start in that session; the next session asked for every answer again (below).

## The 8B session on a0f7154 (2026-12-10, paid)

The user's answers in the question form of a new operator session (sent at about
19:59:50Z, read at about 20:01:30Z; `8b-2/user.txt`), each an option chosen:

- The go: "Go when checklist is all yes (Recommended)". The question named the box
  (c8g.large), about $1.25 expected, the driver's estimate $3.42 and M4 so far $2.47 of
  $48.
- C0: "Yes, all three hold as of now" (auto-pay off, auto-reload off, and no top-up since
  the $50 funding on 2026-12-04).
- Three boxes to tick; the answer, exact: "what do you think on the 3rd one. im
  confused,My volumes-page read counts,Keep the pod logs". The third box, "2.4661 counts
  as the money line", was not ticked.
- PR #135, in the same form: "why did a docs change need 9 reviews?"

In a second form, read at about 20:04:30Z: "Yes, 2.4661 counts (Recommended)" (the
driver's plan printed M4 to date $2.4661; the go/no-go form expected $2.4662) and, for
PR #135, "Cut to quotes and facts, then merge (Recommended)".

Before the run: `before.txt` (20:04:48Z) names PR #123, in a0f7154, as the product change
for C10's measured cause on 24324b4, and names the box type, c8g.large (the 24324b4
session ran on t4g.medium). The go/no-go form `gonogo.md`: every line "yes" but two, G10 "yes (by
the user's answer on 2.4661)" and G13c "covered" ("covered by the 2026-12-09 decision
(billing page look); not a GO condition"); GO written at 20:08:17Z. New pod CA `Loom pod CA 2026-12-10` (sha256 b6c44cb8..., not after
2028-12-09T20:07:47Z) made at 20:07:47Z. Switch to mode m4-8b sent 20:08:52Z, box exit 0
at 20:09:26Z. Driver started 20:09:42Z (report `started_at` 20:09:46Z); C0 answered at
20:10:16Z; driver exit 1 at 22:20:37Z. Two pods, both US-TX-4:
`qou60t81wen57s` (1x L40S, $1.1010/h, created 20:17:46Z, ready 20:21:10Z, terminated by C6)
and its replacement `c58cewx6pkmyxh` (gone at its lease at 21:20:52.743Z, in C15; RunPod's
bill for it $0.3861 for 1,262.918 s, `balance-end.txt`; its GPU type and price are not in
the evidence). The wake's 503
was at 20:10:16Z (the report's `first_create_at` 20:10:16.324Z), 7 min 30 s before
`qou60t81wen57s` was created; the report's `session.creates` reads 6. What happened in
between is not in the report. The pool manager's log as pulled from CloudWatch,
`8b-2/diag/cw/poolmgr_wide.json` (the file holds no capture time; its modification time is
22:43:41Z), shows "creating loom-serve-qwen3-8b-... for qwen3-8b" at 20:10:16.332Z,
20:10:46.352Z, 20:11:46.391Z and 20:13:46.494Z, each followed within a second by "no
capacity for qwen3-8b: no US- datacenter lists NVIDIA L40S in stock"; then "creating
loom-serve-qwen3-8b-1796933866-8ea039 for qwen3-8b" at 20:17:46.683Z, followed at
20:21:10.141Z by "pod qou60t81wen57s (qwen3-8b) ready 203 s after its create"; and the C6
replacement's create at 20:59:47.192Z: 6 creates in all. The report: `passed` false, `complete` false, `not_run` [],
`pending` ["c18"], `missing` []. `check-report.py 8b` (rules from the release's own
`m4_acceptance.py`) exited 1: "the session did not pass: c10 FAIL" and "the session is
incomplete: c18 PENDING".

| Item | What (spec §4) | Driver | Result | Numbers (`m4-8b.json`) | Seconds |
|---|---|---|---|---|---|
| C0 | Preflight and the MANUAL confirmations | PASS | pass | release a0f7154; plan $3.4220 (9,420 s); M4 to date $2.4661, open cap $30.0339 of $35; serving balance $47.5586753462 at 20:10:16Z, its drop since the $50 baseline equal to RunPod's bill within $0.00000001; 0 RunPod pods; lease writer put, list, get, delete ok, a put outside its prefix `AccessDenied`; `auto_pay_off`, `auto_reload_off`, `no_top_up` true on the user's answer read at about 20:01:30Z | 29.9 |
| C7 | Cold start | PASS | pass | wake 503 `model_unavailable`, `Retry-After` 240 at 20:10:16Z; ready 654.0 s after the wake; pod created 20:17:46Z; create to first token 200.9 s; stages: running 22.4, ssh online 23.0, weights 42.9, engine healthy 200.8 s; all 8 stages present | 654.2 |
| C13 | Pod setup (README 1-3) | PASS | pass | CPython 3.12.3 on sshd's and PID 1's PATH; uids loomproxy 10002, loomengine 10003; proxy files 0600 loomproxy; `/etc/loom` 0711, `/opt/loom` 0755; the allowlist one /32 address | 1.0 |
| C14 | sshd and lease (README 4a-b) | PASS | pass | 1 authorized key, the manager's; password and keyboard-interactive login off; a throwaway login refused (rc 255); lease record = pod epoch 1796935089 | 2.2 |
| C1 | mTLS path, the SDK's four calls | PASS | pass | wake 503 with `Retry-After` 240; four calls answered; TLS 1.3; wrong name refused; usage on every streamed choice chunk (24 of 24, 25 of 25); the repeat call cached 112 prompt tokens | 2.7 |
| C4 | Usage equals the engine's tokens | PASS | pass | prompt 571 = engine 571; completion 120 = engine 120; 6 requests; cached tokens billed 128 = 128; 0 other orgs' rows; 0 streamed chunks without usage | 51.5 |
| C2 | Refused without our client certificate | PASS | pass | no certificate: 0 bytes, EOF; throwaway CA: 0 bytes, EOF; no token: 403; 2 handshake-failed lines in the proxy log, not rotated | 1.8 |
| C5a | Usage on a client hang-up | PASS | pass | residual 1 token (bound 25); billed prompt 35 = engine 35; `aborted`; engine idle 1.3 s after | 4.7 |
| C5b | Usage on a slow-reader cut | PASS | pass | `client_too_slow` fired; cut at 632,358 bytes (gateway log), under 6 MB; billed completion 321 against engine 322 (residual 1, bound 20); billed prompt 36 = 36 | 11.7 |
| C16 | Metric names and GPU fields (README 5) | PASS | pass | `/metrics` 200; the 6 required vLLM metrics present (118 vLLM metric names); L40S, driver 595.112.07, CUDA 13.2 | 1.2 |
| C17 | SIGHUP during a stream (README 6) | PASS | pass | 2,000 of 2,000 tokens across the re-key; proxy pid 4532 before and after; serial changed; 1 reload; the request after got 200 | 45.9 |
| C11 | Gateway p50 added overhead < 10 ms | PASS | pass | 400 pairs in 20 epochs: direct p50 65.727 ms, gateway p50 70.181 ms, overhead p50 **4.454 ms**; 20 of 20 gateway rotations checked by the driver; 20 direct new connections | 78.2 |
| C10 | Load test against the Lab | FAIL | FAIL | one valid attempt: gateway TTFT p95 **727.787 > 402.058 ms** and TPOT p95 **45.277 > 42.681 ms** (rule c); direct TTFT p95 **408.818 > 391.954 ms** (rule a); gateway **727.787 > direct 408.818 + 10 = 418.818 ms** (rule b); c2 and (r) held. "C10 in detail (a0f7154)" below | 1,732.5 |
| C3 | Refused from another IP with a valid client certificate | PASS | pass | from the operator EC2 at 54.205.174.42 (equal to `--other-ip`); probe 20:24:45.316Z inside the certificate's validity (20:23:29Z to 20:39:29Z); TCP connected, 0 bytes back, no ServerHello; the pod's log: 1 `refused` line at 20:24:45.361Z, 0 handshake lines; key and certificate deleted on the host | 24.6 |
| C8 | Gateway-to-pod RTT (recorded, not gated) | PASS | recorded, not gated (no pass rule) | before C10: histogram p95 39.5 ms (n 491); during C10: gateway histogram p95 39.49 ms (n 1,417), the gateway log's raw p95 31.204 ms, direct raw per-connection min_rtt p95 31.1 ms; TCP connect p50 30.942 ms | 1,733.3 |
| C9 | GPU metrics | PASS | pass | 348 nvidia-smi samples, 0 errors, 252 under load; under load GPU util mean 98.81%, memory peak 41,527 of 46,068 MiB, power mean 320.74 W; the RunPod API's util mean 98.81% | 1,736.9 |
| C14 (renewal) | Lease renewal across C10 | PASS | pass | the lease epoch moved by 300 s after 227.7 s; 3 renewals ok, 0 errors; record = epoch 1796935696 | 230.4 |
| C19 | One pod CA rollover (runbook steps 1-3) | PASS | partly: the proxy half of the runbook's trust scan was not read over the whole window, and no longer can be | 4 failed requests of 167, each a 503 `model_unavailable` with `Retry-After` 15 inside its step's manager-restart window; adoption 2.1, 2.1, 2.0 s. "C19 in detail (a0f7154)" below | 357.5 |
| C12 | No prompt text in any log | PASS | pass | the refused request got 400; 238 patterns: 0 matches in the pod's files (`engine.log` 714,404 bytes) and 0 hits in 13,890 lines of 9 containers | 2.2 |
| C6 | Exact usage when the pod is terminated mid-stream | PASS | pass | error chunk 1.4 s after the terminate, `upstream_lost`; billed 39 / 76 = the client's last usage; detected in 21.0 s (window 105 s); row `terminated`, `runpod`, `pod_lost`; then 503; replacement `c58cewx6pkmyxh` ready after 215.2 s | 238.3 |
| C15 | The pod terminates itself at its lease (README 4c) | PASS | pass | pod `c58cewx6pkmyxh`; lease epoch 21:20:26Z; clock offset measured (6 rounds); last answer 21:20:51.712Z; gone at 21:20:52.743Z, 26.7 s after the epoch; poolmgr down 1049.9 s; 0 RunPod pods, no lease record | 1,055.1 |
| C18 | Teardown verified | PENDING | partly: `PENDING` by the driver; its console look (step L) not made | money settled: balance drop 1.1500297056 against RunPod's bill 1.1500296933 and the driver's spend 1.1590. "C18 in detail (a0f7154)" below | 3,577.2 |

### C10 in detail (a0f7154)

Workload `chat-sharegpt` at the Lab's rate 2.2134 req/s, three repetitions per path (each
255 s: a 45 s warm-up, then a 210 s measured window), in the order G0, D0, D1, G1, D2, G2
(G through the gateway, D straight to the pod). The Lab bounds
(`reports/8b-config-sweep-v1/leaderboard.csv`, bf16): TTFT p95 high 360.854 ms, TPOT p95
high 42.6806 ms, tokens/s low 627.5736. One attempt (`reason` first), valid:
`invalid_reasons` [], `product` [] (errors 0 on both paths, gateway 5xx rate 0, no
container at its CPU limit, 0 unsent). No re-run was made: the user's words of 2026-12-05,
"A miss is a fail".

| Rule | Value | Bound | Verdict |
|---|---|---|---|
| (c) gateway TTFT p95 | 727.787 ms | 402.058 (Lab high + the gateway log's raw RTT p95 31.204 + 10) | miss |
| (c) gateway TPOT p95 | 45.277 ms | 42.681 | miss |
| (c) gateway tokens/s | 718.146 | ≥ 627.574 | held |
| (a) direct TTFT p95 | 408.818 ms | 391.954 (Lab high + direct raw RTT p95 31.1) | miss |
| (a) direct TPOT p95 | 42.522 ms | 42.681 | held |
| (a) direct tokens/s | 718.146 | ≥ 627.574 | held |
| (b) gateway TTFT p95 against direct | 727.787 ms | 418.818 (direct + 10) | miss (gated) |
| c2 out-of-pod p95, gateway against direct | 9.528 ms | 11.743 (direct 1.743 + 10) | held (gated) |
| (r) new upstream connections per pair | gateway 21 / 5 / 7, direct 21 / 5 / 7 | direct + max(5, 2% of requests) | held |

Per repetition (pairs 0, 1, 2; the measured windows G0 20:25:27.943Z, D0 20:30:21.432Z,
D1 20:35:14.946Z, G1 20:39:56.824Z, D2 20:44:51.099Z, G2 20:49:33.605Z, each 210 s):

| Pair (repetitions) | Gateway TTFT p95 | Direct TTFT p95 | Gateway - direct | Gateway TPOT p95 | Direct TPOT p95 | c2 gateway / direct p95 |
|---|---|---|---|---|---|---|
| 0 (G0, D0) | 2,306.277 ms | 409.549 ms | 1,896.728 ms | 50.277 ms | 42.564 ms | 13.874 / 2.21 ms |
| 1 (G1, D1) | 413.556 ms | 412.63 ms | 0.926 ms | 42.865 ms | 41.942 ms | 7.356 / 1.541 ms |
| 2 (G2, D2) | 404.173 ms | 404.318 ms | -0.145 ms | 43.068 ms | 43.069 ms | 8.476 / 1.555 ms |

The gateway's own TTFT p95 from its log: 2,302.45 / 411.45 / 402.3 ms. Requests per pair
464, 452 and 490 on each path. Gateway container CPU, mean / max % of a core: 11.5 / 34.5,
10.6 / 30.3 and 10.7 / 32.9 in G0, G1 and G2. The engine's own TTFT p95: 2,223.077 ms in
G0; 438.506, 433.333 and 428.343 ms in D0 to D2; 432.63 and 432.143 ms in G1 and G2.

### C18 in detail (a0f7154)

The driver's half at 21:21:00Z: 45 `serving_pods` rows, none live, RunPod pods [], lease
keys []. The MANUAL half: the operator's read of the RunPod console's network-volumes page
in the user's Chrome at about 21:22Z (signed in, balance shown $46.44, its Create volume
start page with no list of volumes; `console-volumes-c18.txt`), cross-checked by the API
(`/v2/network-volumes` and `/v2/pods` 0 at 21:21:31Z); reaper dry run at 21:21:26Z:
status 200, no function error, reaped 0; P1a and P1b OK at 21:21:30Z. Money: settled at
22:20:37.344Z, 3,580.3 s after the last pod (deadline 23:20:57Z): balance $47.5586753462
(C0) to $46.4086456406, drop $1.1500297056, RunPod's bill for the window's two pods
$1.1500296933; the driver's spend $1.1590. The look the driver asks for (`look_needed`):
from 22:20:37Z on, the billing page's hours 2026-12-10T20:00Z (RunPod's bill
$0.762986) and 21:00Z ($0.387043), each Total, and whether a data-transfer line shows,
recorded with `loom-m4-acceptance c18-look --phase 8b`. That look (step L) was not made by
the end of this record, so C18 stays `PENDING`, never a pass.

### C19 in detail (a0f7154)

Option A, the user's choice of 2026-12-06 ("C19 in detail" above has the rule). Before:
the pod's certificate from `Loom pod CA 2026-12-09`, the only CA. New CA `Loom pod CA
2026-12-10` (b6c44cb8), made at 20:07:47Z. Steps (prompt `started_at` to `answered_at`):
1 add 20:53:56.708Z to 20:54:50.235Z; 2 switch 20:54:51.137Z to 20:56:47.046Z; 3 drop
20:56:47.962Z to 20:58:50.193Z. Each apply exited 0 with its gate true. Manager-restart
windows: 20:54:22.700Z to 20:54:27.872Z, 20:56:24.821Z to 20:56:30.101Z, 20:58:41.949Z to
20:58:47.225Z; adoption 2.1, 2.1 and 2.0 s; 0 new pod rows. Requests: 167 sent, 163 ok;
the 4 failures (1 in step 1, 1 in step 2, 2 in step 3, sent at 20:54:26.616Z,
20:56:28.846Z, 20:58:44.203Z and 20:58:46.226Z) were each a 503 `model_unavailable` with
`Retry-After` 15, inside its step's window; the steady stretches before step 1 and after
the last adoption 15 of 15 and 15 of 15; longest idle 2.884 s. Trust failures: 0 in the
manager's log at each step and rescan, 0 on the gateway, 0 gateway upstream failures, as
the driver counts them. The pod's proxy log, read by the driver at C19's end: 0 handshake
lines, 0 reload failures, pid 4532, not rotated. End state: 1 CA, `Loom pod CA
2026-12-10`, signer.

After the driver exited (`times.txt`, `trust-probe.txt`, `trust-scan.txt`):

- P3, read at 22:01:43Z to 22:01:49Z, about 63 min after step 3: P3 OK with no state
  change since 2026-12-02, G3 OK; the CA-expiry metric shows the old CA at the 20:55Z
  point and the new CA from the 21:00Z point, and has no points for 21:05Z to 21:15Z (C15
  stopped the manager, poolmgr down 1049.9 s).
- The trust probe, sent at 22:24:30.860Z (`request_id` trust-probe-d92eea566c2d), to the
  gateway container started at 20:09:06.546Z: its line has `"probe":true`,
  `"tls":"verify_failed"`, `"tls_reason":"CERTIFICATE_VERIFY_FAILED"`.
- The trust scan, made at about 22:26Z to 22:27Z, every search exit 0. Gateway: the trust
  filter found 1 event, the probe's; `CERTIFICATE_VERIFY_FAILED` 1, the probe's; the other
  three markers 0; TLS failures that are not trust failures 0; the reload line 3 events
  (20:54:44.970Z, 20:56:45.338Z, 20:58:46.816Z), one per step. Manager streams: 0 for each
  of the four markers. The whole log group: for `CERTIFICATE_VERIFY_FAILED` the probe's
  line and one other event, and for each of the other three markers one event; that event
  is the driver's own C19 result line (`PASS (357.5 s) {...}`), which holds the four
  marker names as JSON keys with count 0. The run sheet's rule reads "the whole group only
  the probe's". Recorded as found (`times.txt`, A3).
- The pod's proxy log (`podlogs/c12-proxy.log.gz`, C12's copy, lines from 20:18:13Z to
  20:59:23Z): 5 `TLS handshake with ... failed` lines, at 20:21:15.206Z, 20:22:06.021Z,
  20:22:06.155Z, 20:22:25.517Z and 20:23:10.372Z, and 1 `refused connection` line at
  20:24:45.361Z (C3's probe). C19's window, from step 1's prompt to step 3's answer, was
  20:53:56Z to 20:58:50Z: none of the five is in it.

Why "partly" in the record: the runbook's trust scan
([runbook-pod-ca.md](runbook-pod-ca.md), "Trust scan, every rollover") reads each pod
proxy's handshake lines over the whole window, which "runs from the rollover's start
(before step 1's put) to the end of the scan after step 3", and says "A pod terminated
before its log was read over the whole window (a replacement, a teardown, a restart)
leaves the proxy half unmeasured". Pod `qou60t81wen57s`'s proxy log was read up to
20:59:23Z, and the pod was terminated in C6 after that; its replacement `c58cewx6pkmyxh`
(C6 to C15) has no proxy log in the box's archive (`session-logs-pods.txt`: 6 files, all
the driver's C9 and C12 copies of `qou60t81wen57s`), and its log was not read; the scan
after step 3 was at about 22:26Z.

### After the session (a0f7154)

All in `times.txt` and the files it names:

- From 22:10:28Z, while the driver was still settling C18's money, the operator made
  read-only box calls (peek, a copy of C10's records file, session-logs reads): a
  departure from the run sheet's "no box call while a driver runs", made after the last
  MANUAL prompt was answered; none of them signalled the driver, switched modes or
  applied anything (`times.txt`).
- 22:12:35Z: C10's records file copied to the PC with its sha256 checked (the report's
  `records_file.sha256`), `loom_sk_` count 0 (decompressed).
- 22:24Z (22:24:03Z and 22:24:22Z): the report and the run log copied to the PC with their
  sha256 checked, `loom_sk_` count 0 in each; `check-report.py 8b` exit 1.
- 22:24:58Z: the pod logs copied into a kept folder on the box,
  `/var/lib/loom/evidence-8b-a0f7154-1`, 6 of 6 files, each sha256 OK (`keep-podlogs.txt`).
  The archive holds no file of `c58cewx6pkmyxh` and no manager copy at termination for
  `qou60t81wen57s`.
- The session's log scan, its `loom_sk_` part (A6): 0 events in `/loom/platform` and in
  `/loom/platform/prometheus` since 20:10:16Z (`session-scan-key.txt`).
- 22:34:35Z (`status-end.txt`): release a0f7154, mode m4-8b, 0 live pods, trust bundle 1
  CA `Loom pod CA 2026-12-10` (b6c44cb8, signer), `pod-ca-next` empty, no follower, no
  in-progress marker, the manager's "spend this month: $3.63 of the $32.50 cap" (and at
  22:21Z, `peek-end.txt`: no driver container). Orgs with unrevoked keys 0. RunPod API: 0 pods, 0 network volumes, balance
  $46.4086456406; RunPod's per-pod bill since the baseline $3.5913543375 (9 rows, 7
  pods). The box: c8g.large, running since 19:06:07Z (`inst-end.txt`).
- The gateway's `event loop lag` lines since 20:10:16Z (`session-logs-lag.txt`, 867
  lines): `lag_p95_ms` at most 1.0, `lag_max_ms` at most 55 (at 20:52:27.561Z),
  `cpu_pct` at most 11.17.

Not made by the end of this record: C18's console look (step L, above); the session log
scan's prompt and completion fragment search (no tool for it in the operator's kit;
`times.txt`, A6); a `teardown-money` run (its 2 h after the last pod ended at 23:20:57Z).

The switch back to mode m3 (`switch-m3.txt`; the user's answer (3) below): sent at
23:34:21Z; before it: release a0f7154, mode m4-8b, 0 live pods, trust bundle 1 CA `Loom
pod CA 2026-12-10`; apply exit 0, poolmgr started at 23:34:46.029Z; after it: mode m3,
the same trust bundle, `qwen3-8b` and `llama-3.3-70b-instruct-fp8` cold, "spend this
month: $3.63 of the $100.00 cap (4%)"; the box returned at 23:34:58Z, exit 0.

### What the read-only diagnosis measured (not a verdict)

From `8b-2/diag/DIAGNOSIS.md`, its MEASURED statements only; it changes no verdict, and
the FAIL stands.

- Five engine stops in C10, about 2.5 to 6.8 s each, about 19 s in all: three in G0's
  measured window, one in G1's warm-up and one in G1's drain. In each, vLLM's
  generated-token counter stayed flat while requests were running, the GPU read 0%, new
  Triton kernel files appeared on the pod, and a `ptxas` process was in the pod's process
  list. Each began when the driver's once-a-minute "trickle" request reached the pod
  proxy. No new kernel file appeared in any direct repetition or in G2.
- The engine log warns "Triton kernel JIT compilation during inference" at 20:22:13
  (`_topk_log_softmax_kernel`, C5b's logprobs request) and at 20:25:37 to 20:25:40, inside
  the first stop (`_topk_topp_kernel`, `_topp_sb_stats_kernel`, `_topp_sb_step_kernel`,
  `_topp_sb_mask_kernel`, `_gumbel_sample_kernel`). The trickle sets no sampling fields,
  so it is sampled with the model's defaults (temperature 0.6, top_k 20, top_p 0.95);
  every C10 load request is greedy.
- In vLLM 0.30.0's source, the V2 model runner registers no warm-up for these kernels;
  the engine log shows "Using V2 Model Runner" and "JIT kernel warmup finished in 0.00s".
  The pod is created with no volume besides the container disk (read from code), so every
  new pod starts with an empty compile cache.
- With no compile in any direct repetition, rule (a) still missed by 16.9 ms (direct TTFT
  p95 409.549 / 412.63 / 404.318 ms against 391.954). The diagnosis names no measured
  product fix for this part.

### The user's answers after the session (about 23:34Z)

In the question form of a new operator session (session 491744b1, after the user's
"/clear"), answers read at about 23:34:04Z (`8b-2/user.txt`, its last section), each an
option chosen:

1. To "The failed 8B of 2026-12-10 froze five times because vLLM compiles sampling code
   mid-traffic (a real customer-facing defect). Build the fix now? It is free: workers and
   CI only, merged under the standing merge rule; any paid proof is asked separately.":
   "Build all of it now (Recommended)" (its description: "Three pod PRs (pre-compile
   plugin, warm-up plus a must-be-clean probe before ready, compile guard after ready)
   plus extra host records in the pod sampler. About 4 days of worker effort run in
   parallel (estimate), $0. Recommended because every later step needs it and nothing else
   depends on your other answers. Every cold start grows an estimated 3-4 min.").
2. To "The direct-path rule missed by 16.9 ms with no freeze, and no product fix for it is
   known. Which paid measurements may run before another full 8B session? Your answer is
   the go and the cap for each run chosen; all numbers are estimates.": "Both runs
   (Recommended)" (its description: "Bench run first (about $1-1.50 with its smoke, cap $3,
   bench budget), then the probe pod (about $1.10, cap $2.50, inside M4's $48). Recommended
   because the bench run is the only one that separates a slow host from what our pod
   adds, and the probe is the only one that proves the freeze fix before a gate
   session."). The probe pod in it changes the user's 2026-12-09 choice of "no separate
   diagnostic pod run" ([phase1-m4-spec.md](phase1-m4-spec.md) §9 answer 13), as the
   form's text for the option "Only the probe pod" said: "Reverses your 2026-12-09 choice
   of no separate diagnostic pod".
3. To "The box is still in serving mode m4-8b from the failed session (0 pods, 0 API
   keys). Switch it back to m3 now?": "Yes, switch to m3 now (Recommended)". It was done at
   23:34:21Z to 23:34:58Z (above).
4. To "The record of the box trial and of this failed 8B is owed (acceptance record, PLAN,
   M4 spec, CLAUDE.md). CLAUDE.md on main still describes the 24324b4 session as the
   latest. Write it now, and how should it merge?": "Write now, merge when green
   (Recommended)" (its description: "One docs PR written as your quotes with times plus
   checkable facts. Merged without asking again once CI is green and a fresh review has
   no finding. Recommended because main's CLAUDE.md is two sessions stale and other
   sessions read it. Costs one CI run (about 16 min) and a small follow-up PR when the C18
   look lands."). This record is that PR.

## Money

| Stage | By the driver | Settled by RunPod |
|---|---|---|
| 076e3db attempts (2026-12-05) | $0.0071 | in the next row's day total |
| 9cf1e8d 8B session (2026-12-05) | $1.2157 | $1.2057 for all of 2026-12-05 (`/v2/billing/pods`, before the 2026-12-09 session) |
| 24324b4 rehearsal (2026-12-08) | $0 | none |
| 24324b4 8B session (2026-12-09) | $1.2434 | $1.2357 |
| a0f7154 deploy, release scan and rehearsal (2026-12-10) | $0 | none |
| Box-type trial rehearsals (2026-12-10, mock) | $0 | none |
| a0f7154 8B session (2026-12-10) | $1.1590 | $1.1500 |
| FP8 smoke, 70B session | none ran | none |
| Teardown, verdict, every read | $0 | none |
| **M4 to date** | **$3.6251** (the driver's $2.4661 at this session's C0 plus $1.1590; the rows above add to $3.6252) | **$3.5914** |

Against the driver's built-in cap of $35 (`m4_session.M4_CAP_USD`; open cap after the
24324b4 8B session of 2026-12-09, unchanged up to about 17:35Z on 2026-12-10, by spec §2
P5's formula:
$35 - $2.4662 - 2 x $1.25 = $30.0338) and the user's $48 for all of M4, in their words of
2026-12-05: "i approve up to 48 dollar budget for this entire section so if somethings
need reruns you can go ahead and do them, as long as the budget stays under that". The
driver's own plan at the a0f7154 session's C0 printed open cap $30.0339 (M4 to date
$2.4661). After that session, by the same formula, $35 - $3.6251 - 2 x $1.25 = $28.8749
(computed here, not printed by the driver). The manager's spend this month at the end of
the 2026-12-09 teardown: $2.47 (`loom-poolmgr status`, 2026-12-09T09:38:49Z); on
2026-12-10, "$3.63 of the $32.50 cap" at 22:34:35Z (mode m4-8b) and "$3.63 of the $100.00
cap (4%)" after the switch to mode m3 (23:34:58Z). The serving balance as read on
2026-12-09: $47.5586753462; the bench balance read on 2026-12-09 (09:37:42Z):
$139.1086478533 (no smoke ran). On 2026-12-10 (the rehearsals' C18 has no money half),
before the 8B session's C0: the console's Billing page read "Account balance $47.56"
(the operator's look at about 17:37:30Z-17:39:00Z,
`m4ops/m4-24324b4/evidence/teardown-1/console-global-volumes-reread.txt`), and an API read
at 20:02:40Z gave clientBalance 47.5586753462 (`m4ops/m4-a0f7154/evidence/8b-2/
balance-0.txt`; its check against the per-pod bill, `balance-precheck.txt`: "RESULT:
consistent"); the serving balance was $47.5586753462 at C0 (20:10:16Z) and $46.4086456406 settled (22:20:37Z); its drop since
the $50 baseline, $3.5913543594, and RunPod's per-pod bill since the baseline,
$3.5913543375 (9 rows, 7 pods; `balance-end.txt`), differ by less than $0.0000001. No bench
balance read is in this record's 2026-12-10 evidence.

## The RunPod REST v2 status

No FP8 smoke ran, so none of the v2 checks of
[runpod-v2-migration-spec.md](runpod-v2-migration-spec.md) §9 step 7 was made by M4: no
create answer's `status` and `mounts`, no `DELETE` status, no billing comparison of a
smoke. The v2 vLLM path stays open (the US-pinned `runpod-smoke-fp8` on an M4 release can
close it only by passing every v2 check of §9 step 7), and the SGLang path stays open in
any case (a full `runpod-smoke` on the final code). A closing run first needs a bench
change, on the release that run uses: the bench records neither the create answer's
`status` and `mounts` nor the `DELETE`'s status (§9 step 7). No end-to-end smoke pass yet.

## Earlier attempts, kept

- **Release 076e3db (2026-12-05).** After M4's platform apply (serving reaper live, dry
  run off; a live invoke reaped 0), the first 8B session stopped at C7 with $0 spent: the
  serving manager's key got 401 on GraphQL (new keys followed). A later 8B attempt's pod
  failed its bootstrap on the real pod: `env: '/opt/loom/proxy-venv/bin/loom-podproxy':
  Permission denied` / `loom-error the proxy exited at start` (`serve_bootstrap` made
  `/opt/loom` and `/etc/loom` 0700 under `umask 077`); fixed by PR #71 (release 9cf1e8d).
  M4 to date after 076e3db: $0.0071.
- **Release 9cf1e8d (2026-12-05).** The box rehearsal and the 8B session reported 20 of
  22 items PASS by the 9cf1e8d driver, whose pass rules the 2026-12-05 gate-loosening
  audit found loose (NOT RUN counted as a pass, C19's client failures never failing it, a
  failed C5b rehearsal switching C5b off, among others). C10 failed (TTFT p95 653.5 ms,
  then 627.5 ms on its re-run, against 410 ms) and C11 failed (p50 added overhead 12.2 ms
  against < 10 ms); both FAILs stand for 9cf1e8d. No PASS from that session carries over:
  it ran with P1 unmet in hindsight, and its C19 answers came from the operator's helper
  `c19.py`, whose gate read only `loom-poolmgr status`, the manager log and the gateway
  reload line, and not every check the runbook's Gate sentences name: not the gateway
  client-certificate metric (step 2), nor the apply's one-CA line and the manager's
  CA-expiry metric (step 3) (the helper's per-step table in `m4ops/m4-24324b4/helper-fixes-8b-1.md`;
  fixed on 2026-12-08 before the 24324b4 session). Its rollover left `Loom pod CA
  2026-12-05`. Session $1.2157; M4 to date $1.2228.

## What the next 8B session needs

The user's decisions of 2026-12-09 (about 09:25Z, each chosen in the question form;
[PLAN.md](PLAN.md), Decisions, "After the failed 8B on 24324b4 (2026-12-09)"): "Allow a new
release (Recommended)"; "Next full 8B session (Recommended)" for the engine-pause evidence;
"Both c3 and c2 (Recommended)" for C10's test; for C18 "Keep max($0.05, 2%)
(Recommended)" on the over-count side, "max($0.005, 0.5%) (Recommended)" on the
under-count side, "FAIL after 2 hours (Recommended)" when not settled, and "Later look +
money identity (Recommended)" for the data-transfer half; and "Now, if the page shows the
hours (Recommended)" for the held teardown. At about 11:00:52Z, on who makes the C18
look: "Yes, for all M4 checks (Recommended)" (fact 2 of the teardown above). At about
11:16Z, two more: (D8) the later look's timing, "When the page shows the hours
(Recommended)" (option text: the look counts once the page lists every hour RunPod billed
for the session, each hour's total matching RunPod's own bill within $0.001, after the
money has settled; M4's final teardown adds one re-read a day later for items that post
late, such as Global Volumes); and (D9) the teardown's money check, "Check money before the
switch (Recommended)" (option text: the driver makes the settled money check while the box
is still in M4 mode, then the box goes to mock mode and the teardown checks nothing is live;
a driver change only). At the same time (about 11:16Z) the user chose "Merge all three, in
order (Recommended)" for #111, #110 and #109, each brought up to date with green CI before
its merge (nothing built or deployed by it). At about 19:10Z, three more answers in the
question form: (1) this record, PR #112: "Yes, when green (Recommended)" (it may be merged
once up to date with `main` and CI green; it builds and deploys nothing); (2) PR #92 in
the next release: "Yes, carry #92 (Recommended)" (a new release from `main` may carry #92,
the C10 rehearsal label fix; this settles, for #92, the user's words of 2026-12-08, about
03:35Z: "Go with option 1. Also open a PR now that fixes the label. I'll merge it, but
don't deploy it until M4 is done."; the `images` build of that release still needs the
user's own yes); (3) PR #113 (the free rehearsal runs C10 at the 8B's rate, window and
shape on the mock): "Record, and stop to ask (Recommended)" (as the session's notes record
it: it may be merged as built when green; if the rehearsal's (b) or c2 number is over its
paid 10 ms limit, the paid 8B does not start, and the operator stops and shows the user
the numbers first). The operator EC2 as a test bed for the gateway was asked the same
time; the user asked "why do this", the operator explained and recommended skipping it, and
it is not approved: the instance is not changed unless the user says yes.

Spec §9 holds these decisions: Q13 (D2) merged with PR #111 (06e766f, 2026-12-09
11:16:19Z); Q14 (D3, C10's c3 and c2) with PR #110 (d8297be, 12:26:29Z); Q15 (D1), Q16
(D4 to D7) and Q17 (who looks, D8, D9) with PR #109 (0c11be8, 19:41:25Z). None of the
three was in a built release on 2026-12-09; all three are in release a0f7154 (`images` run
48535970988), deployed in mode m3 on 2026-12-10 ("Release a0f7154 (2026-12-10)" above).
What the merged C18 code does (spec §4 C18, §9 Q16 and Q17):
the driver reads the serving balance and RunPod's per-pod bill itself and judges only a
settled balance (the drop equal to the per-pod bill within $0.0001), reading every minute
for at most 2 h after the window's last billable pod is gone, else FAIL; over-count at most
max($0.05, 2%), under-count at most max($0.005, 0.5%); C18 then ends `PENDING`, never a
pass, until `loom-m4-acceptance c18-look` records a look that lists every hour RunPod
billed for the window, each Total within $0.001 of the bill, and no data-transfer line;
the teardown is `teardown-money` in an M4 mode right after the last session, then
`teardown` in mode m3, and its C18 also needs M4's late re-read, made at least 25 h after
the last pod of the last session was gone. These rules came after this run: the FAIL of
C10 and C18 on 24324b4 stands, and under them this teardown's C18 is NOT RUN, not a pass,
since no money step was made in an M4 mode (spec §9 Q17, "The stored data on the corrected
rule").

Open on GitHub when read (2026-12-09 about 19:45Z): PR #113 (`m4-rehearsal-c10-shape`),
draft PR #108 (`gw-profile-c10`, the gateway profile harness; measurement only) and issue
#114 (a flaky test seen on CI run 48277403697,
`test_poolmgr_mgr_health.py::test_bootstrap_timeout_fails_only_after_bootstrap_timeout_s`;
no fix yet). The gateway fix for the measured cause of C10's rule (b) miss was then being
worked on, with no product pull request. Since: PR #113 merged on 2026-12-09 (3424aba,
22:32:31Z); on 2026-12-10 issue #114 closed (03:03:52Z), and the gateway fix is PR #123,
merged as a0f7154; up to about 17:35Z that day it was measured on the box only by that
release's free rehearsal (over 10 ms, above). Open drafts at about 17:35Z, measurement
only: #108 (the harness), #118, #119 and #120 (candidates) and #124 (the A/B of #123).

Under "Re-runs after a FAIL" (CLAUDE.md) the 8B session after 24324b4 needed: a new release that
changes the product for the measured cause, named before the run (each merge and the
`images` build needed the user's own yes; merges: "Merging into `main`" in CLAUDE.md, since
2026-12-09), with the pod-side logging the user chose; its own rehearsal (#113 merged on
2026-12-09; the user's stop above was about that rehearsal's (b) and c2 numbers); new
operator files for that release (on 2026-12-09 the run sheet and helpers were pinned to 24324b4); a
new pod CA made no earlier than 2026-12-10 UTC (the CA in use at about 17:35Z on 2026-12-10 was `Loom pod CA 2026-12-09`,
and C19 fails when the issuer names before and after the switch are equal); the user's go
for the paid session;
M4 still within $48 and the driver's $35. No FP8 smoke and no 70B until an 8B session
passes every item, and M4 passes only with one full passing session per model on the
release that ships, then a final teardown after both sessions' C18. Also owed then, not made:
the Global Volumes re-read on the RunPod billing page (fact 3 above). None of these had
happened on 2026-12-09. As of about 17:35Z on 2026-12-10: release
a0f7154 was the new release, with PR #123 named before the run (spec §9 answer 18); its
rehearsal had run, its (b) and c2 forms were over 10 ms, and no paid 8B had started on it
(NO-GO at 17:27:07Z); its operator files existed (`m4ops/m4-a0f7154/`). Not done by then:
a new pod CA, the user's go for a paid session, any paid session, and the Global Volumes
re-read.
The user had not chosen a way forward after the over-10 ms rehearsal ("The user's words
on 2026-12-10" above).

After the 8B session on a0f7154 (2026-12-10). Later that day the box moved to c8g.large,
a new pod CA was made, the user gave the go, and the paid 8B on a0f7154 ran and FAILED
C10 (above). The FAIL stands for a0f7154. Under "Re-runs after a FAIL" the next 8B
session needs, as before: a new release that changes the product for the measured cause,
named before the run (merges: "Merging into `main`" in CLAUDE.md; the `images` build
needs the user's own yes); its own rehearsal; new operator files for that release; a new
pod CA made later than 2026-12-10 UTC (the CA in use is `Loom pod CA 2026-12-10`); the
user's go for the paid session; M4 within $48 and the driver's $35; no FP8 smoke and no
70B until an 8B session passes every item. Named on 2026-12-10 for the next run, for
the engine stops of the diagnosis: the work on branch `pod-freeze-fix`, PR #141 ("pod:
compile the sampler kernels before ready (vLLM plugin, warm-up and probe, compile
guard)", opened on 2026-12-11 at 00:18:35Z; when this was written it was open, not merged,
not in a release, not measured;
[phase1-m4-spec.md](phase1-m4-spec.md) §9 answer 19).
For rule (a)'s miss without a stop, no product fix is known. The user approved two paid
measurements before another full 8B session (answer 2 above: a bench Lab-terms run, cap
$3 from the bench budget, then a probe pod, cap $2.50 inside M4's $48). Also owed, not
made: C18's console look for the a0f7154 session (step L); the session log scan's prompt
and completion fragment search. The Global Volumes re-read on the RunPod billing page,
not made as of about 17:35Z (above), was made at about 17:37:30Z-17:39:00Z on 2026-12-10
(the operator's read-only look in the user's Chrome;
`m4ops/m4-24324b4/evidence/teardown-1/console-global-volumes-reread.txt`): the Summary's
"Global volumes" column was $0 on every day from Dec 1 to Dec 10, and the Global Volumes
tab had no rows for Dec 1 to 10 or for Dec 9 alone (Daily; its Hourly view was not read,
the tab offering only Daily, Weekly and Monthly; "IOPS billed separately", in the tab's
note, was not looked for).
