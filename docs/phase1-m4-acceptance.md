# Phase 1 M4 acceptance

**M4 has not passed.** This is the record of a FAILED M4 run on release 24324b4. The paid
8B session of 2026-12-09 (00:13:37Z to 01:23:42Z) failed C10 and C18: the driver exited 1
with 20 items PASS and 2 FAIL. No FP8 smoke ran and no 70B session ran. M4's verdict script
(`loom-m4-acceptance verdict`, 2026-12-09T09:38:01Z) exited 1 with "M4 FAILED": failures
"m4-8b.json: the session did not pass: c10 FAIL; c18 FAIL"; incomplete "no m4-70b.json:
the 70b session has no report" and "m4-start.json records no passed FP8 smoke run (§3 step
3)". The FAIL stands for 24324b4, and no further gate session runs on that release (spec
§3 stop rules; CLAUDE.md, "Re-runs after a FAIL"). M4 to date: $2.4662 by the driver
($2.4413 settled by RunPod) of the driver's $35 cap and the user's $48 for all of M4.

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
files; "not measured" means nobody saw it.

## Stages on release 24324b4

Release `main` 24324b4 (`images` run 47749585308), on the box since the B20 deploy of
2026-12-07 (23:23:47Z to 23:26:06Z, exit 0); M4 used that one deploy and no other. Over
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
only and is in no built release (whether the next release may carry it: the user's answer
of 2026-12-09, about 19:10Z, in "What the next 8B session needs").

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

## Money

| Stage | By the driver | Settled by RunPod |
|---|---|---|
| 076e3db attempts (2026-12-05) | $0.0071 | in the next row's day total |
| 9cf1e8d 8B session (2026-12-05) | $1.2157 | $1.2057 for all of 2026-12-05 (`/v2/billing/pods`, before the 2026-12-09 session) |
| 24324b4 rehearsal (2026-12-08) | $0 | none |
| 24324b4 8B session (2026-12-09) | $1.2434 | $1.2357 |
| FP8 smoke, 70B session | none ran | none |
| Teardown, verdict, every read | $0 | none |
| **M4 to date** | **$2.4662** | **$2.4413** |

Against the driver's built-in cap of $35 (`m4_session.M4_CAP_USD`; open cap after this
session by spec §2 P5's formula: $35 - $2.4662 - 2 x $1.25 = $30.0338) and the user's $48
for all of M4, in their words of 2026-12-05: "i approve up to 48 dollar budget for this
entire section so if somethings need reruns you can go ahead and do them, as long as the
budget stays under that". The manager's spend this month at the end: $2.47
(`loom-poolmgr status`, 09:38:49Z). The serving balance is $47.5586753462; the bench balance
$139.1086478533 (no smoke ran).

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
three is in a built release: the last `images` run is 47749585308 (24324b4), and nothing
was deployed after 24324b4. What the merged C18 code does (spec §4 C18, §9 Q16 and Q17):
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
no fix yet). The gateway fix for the measured cause of C10's rule (b) miss is being worked
on: no product pull request exists, and nothing is measured as a result of it.

Under "Re-runs after a FAIL" (CLAUDE.md) the next 8B session needs: a new release that
changes the product for the measured cause, named before the run (each merge and the
`images` build need the user's own yes), with the pod-side logging the user chose; its own
rehearsal (if #113 is merged, the user's stop above applies to that rehearsal's (b) and
c2 numbers); new operator files for that
release (the run sheet and helpers are pinned to 24324b4); a new pod CA made no earlier
than 2026-12-10 UTC (the CA in use is `Loom pod CA 2026-12-09`, and C19 fails when the
issuer names before and after the switch are equal); the user's go for the paid session;
M4 still within $48 and the driver's $35. No FP8 smoke and no 70B until an 8B session
passes every item, and M4 passes only with one full passing session per model on the
release that ships, then a final teardown after both sessions' C18. Also owed, not made:
the Global Volumes re-read on the RunPod billing page (fact 3 above). None of these has
happened.
