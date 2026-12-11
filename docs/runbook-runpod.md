# Runbook: Phase 0 GPU runs on RunPod

Operating the Benchmark Lab on RunPod Secure Cloud on-demand pods (`provider.kind:
runpod`): preflight, running, watching spend, incidents and checking teardown. This is
the primary GPU path for Phase 0, because the AWS GPU spot quota is 0 (an increase is
pending with AWS). The `aws_ec2` path is in [runbook.md](runbook.md); its sections on
reproducing and publishing apply here unchanged. The security model is in
[security.md](security.md#runpod-pods-runpod).

Money rails, for reference: $249.75 overall (raised from $149.75 on 2026-11-02), $50 per experiment (`bench/budget.yaml`), and
each experiment's own `budget.max_spend`. RunPod is prepaid with auto-pay off, so the
account balance is the hard ceiling behind them. RunPod has no per-pod spend cap: the
rails are the runner's budget guard, the pod's own TTL watchdog, the scheduled RunPod
reaper Lambda and `bench reap`. How the guard acts is in
[benchmark-lab.md](benchmark-lab.md#budget-rails).

Commands below assume the repo root and the default name prefix `loom-bench`. They read
the API key from `RUNPOD_API_KEY`; never print it.

## 1. Preflight checklist

Run through all of it before every real run.

- [ ] **API key** is found (environment first, then the macOS Keychain, service
  `RUNPOD_API_KEY`):

  ```sh
  uv run python -c "from loom_bench.providers.runpod_api import load_runpod_api_key as k; print('key found' if k() else 'NO KEY')"
  ```

- [ ] **Balance, and nothing already running.** An old pod keeps billing, and a network
  volume bills even when idle:

  ```sh
  curl -s https://api.runpod.io/graphql -H "Authorization: Bearer $RUNPOD_API_KEY" \
    -H 'Content-Type: application/json' \
    -d '{"query":"query { myself { clientBalance pods { id name desiredStatus } networkVolumes { id name size } } }"}'
  ```

  Expect `pods: []` and `networkVolumes: []`. Note `clientBalance` to compare after the
  run.
- [ ] **RunPod secret `hf_token`** exists (console → Secrets; `RunpodSettings.hf_secret_name`),
  and the HF account behind it has accepted the license of gated models (Llama 3.3).
  Pods reference it as `{{ RUNPOD_SECRET_hf_token }}`. The `aws_*` RunPod secrets must
  never be referenced (a validator rejects such a name).
- [ ] **AWS identity for presigning.** The runner uploads job inputs to the bench bucket
  and presigns per-object URLs with the laptop's AWS credentials; pods get no AWS
  credentials. The identity needs `s3:PutObject`/`GetObject` on the bucket. Presigned URLs
  stop working when the signing credentials expire, so short-lived session credentials
  cut them short:

  ```sh
  aws sts get-caller-identity
  ```

- [ ] **Settings** load. Set them as `LOOM_RUNPOD_<FIELD>` environment variables, or in
  a YAML file named by `LOOM_RUNPOD_CONFIG` (environment variables override the file):

  ```sh
  export LOOM_RUNPOD_BUCKET=<bench bucket> LOOM_RUNPOD_OWNER=<your-name>
  uv run python -c "from loom_bench.providers.runpod import load_runpod_settings as s; print(s())"
  ```

  | Field | Default | Notes |
  |---|---|---|
  | `bucket` | required | the bench bucket (`terraform -chdir=infra/aws/bench output -raw bucket`) |
  | `owner` | required | recorded in the pod env as `LOOM_OWNER` |
  | `s3_region` | `us-east-1` | |
  | `name_prefix` | `loom-bench` | pods are named `{prefix}-{experiment[:8]}-{ttl epoch}-{nonce}` |
  | `hf_secret_name` | `hf_token` | names starting with `aws` are rejected |
  | `rest_url`, `graphql_url` | `https://api.runpod.io/v2`, `https://api.runpod.io/graphql` | https only; `rest_url`'s path must be `/v2` |
  | `max_ttl_s` | 28800 (8 h) | the planner refuses a longer host TTL |
  | `wheel_path` | built with `uv build` when unset | |
  | `client_python_url`, `client_python_sha256` | pinned python-build-standalone CPython 3.12 | `runpod_layout.CLIENT_PYTHON_*` |
  | `authorize_account_key` | true | also authorize the account's registered SSH key, for debugging |
  | `poll_interval_s` | 5 | |
  | `job_timeout_s` | 7200 | for request-count jobs |
  | `presign_expiry_s` | 21600 (6 h) | at most 7 days |
  | `pod_ready_timeout_s` | 900 | until the pod is running with an SSH address |
  | `ssh_online_timeout_s` | 600 | until sshd answers |
  | `max_price_ratio` | 1.25 | refuse a pod whose API price is above prices.yaml × this |
  | `capacity_wait_s` | 1800 | how long to keep retrying a create refused for lack of stock (0: fail at once) |
  | `availability_poll_s` | 30 | during that wait, how often to read per-datacenter GPU availability; creates go out only when stock shows |
  | `engine_stall_s` | 600 | fail an engine start whose engine makes no progress for this long before it is healthy (`engine.log` did not grow), or whose first completion does not answer within it. The weights step has its own guard (64 MiB in 120 s, 3 restarts; "An engine start that hangs before the engine prints anything") |

  RunPod's REST API moved to `https://api.runpod.io/v2` (`rest.runpod.io` is gone). Remove
  any old `LOOM_RUNPOD_REST_URL` or `rest_url:` in the config file: a `rest.runpod.io`
  host or a path other than `/v2` is refused when the settings load, before any key is
  read. `bench reap` instead logs a WARNING naming the bad setting and uses the defaults.

- [ ] **OpenSSH** on the laptop (`ssh`, `ssh-keygen`): the runner drives pods over SSH.
- [ ] **Results database** is up and migrated, the same one as every other real run. It
  holds every recorded cent of spend (the overall cap is computed from it):

  ```sh
  docker compose up -d postgres && uv run bench db upgrade
  ```

- [ ] **Clean git tree.** Provenance records the commit and a dirty flag. Commit first.
- [ ] **The smoke test passed on this commit** (see [Smoke test](#smoke-test)) before
  any real sweep: it runs every code path the Qwen sweep uses for about $1.
- [ ] **Plan is under the cap**:

  ```sh
  uv run bench plan bench/experiments/qwen3-8b-vllm-vs-sglang-runpod.yaml   # exit 0 = accepted
  ```

  Check "estimated spend" and "worst case (all hosts to TTL)" against "effective cap".
  The hourly rate per pod is prices.yaml's on-demand price plus container disk; at run
  time the guard accrues the larger of that and the pod's API `cost`. Expected
  today: `runpod-smoke` $1.35 estimate, $2.20 worst case, $2.25 cap (two pods);
  `qwen3-8b-vllm-vs-sglang-runpod` $7.92, $13.21, $15 (two pods, one per engine);
  `llama-3.3-70b-tp4-runpod` $11.73, $17.58, $45;
  `llama-3.3-70b-fp8-tp4-runpod` $11.05, $14.24, $15 (plan it against the real results
  DB: it loads BF16 run cf4d1614's stored samples and reference, and is refused without
  them); `runpod-smoke-fp8` $0.93, $1.19, $1.25. Exit 3 means refused: lower the load
  points or `budget.ttl_minutes`, never the caps.

## 2. Running an experiment

```sh
caffeinate -i uv run bench run bench/experiments/qwen3-8b-vllm-vs-sglang-runpod.yaml   # macOS: keep awake
```

What happens, per engine image (each image gets its own pod):

1. The runner generates an SSH key for this run and creates a Secure Cloud on-demand pod
   (`cloud: SECURE`, no `mounts`, so no volume disk; hosts with CUDA 13.0 or newer, sent
   as `gpu.minCudaVersion`; port 22/tcp; `startSsh: true` when `authorize_account_key`
   is on) from the engine image pinned by digest. RunPod v2 has no spot pods, so every pod
   is on-demand. A pod whose API price (`cost`) is missing, or above prices.yaml ×
   `max_price_ratio`, or whose create answer does not echo the requested GPU type, GPU
   count and cloud, is terminated before any work.
2. The pod's start command arms the TTL watchdog, then installs and starts sshd and
   creates the job user (uid 10001).
3. Over SSH, the engine start downloads weights at the pinned revision with the HF token,
   starts the engine on `127.0.0.1`, waits for one token and checks job isolation
   (`job_isolation ok`). Later cells on the same pod restart the engine (warm); a restart
   onto a checkpoint the pod does not hold yet (the FP8 cell after BF16) downloads it
   first, and checks the ones it holds offline. The engine always runs offline
   (`HF_HUB_OFFLINE=1`): before this rule, runpod-smoke-h100 (`4e50b5a5`) failed at its
   FP8 cell with "weights for RedHatAI/Qwen3-8B-FP8-dynamic ... are not cached".
4. Each load point × repetition runs as `bench job run` in the pod, as the job user;
   inputs and results move through presigned S3 URLs under `runs/<experiment id>/<run id>/`.
   Quality suites run there too, as `bench quality job`.
5. The pod is terminated at the end, also on errors and Ctrl-C.

Exit codes: 0 ok, 1 failed (including every load run failing), 3 refused, 4 stopped
before a step that would pass the cap, 5 hard budget abort, 8 finished but some load runs
or quality evals failed. Run one experiment at a time, as on AWS.

## 3. Monitoring

Spend: the `bench_experiments` and `bench_spend` queries in
[runbook.md](runbook.md#3-monitoring). Progress: the runner's log lines and
`results/<experiment id>/events.jsonl` (`provisioned`, `engine_started` with its stages
and `system` facts, quality, gates). The pod's API price and the prices.yaml rate it was
compared with are in the host's `accrual_basis`; each run's provenance records the
as-run price with basis `observed_api` and the datacenter: the pod's `dataCenterId`,
else the pod's own `RUNPOD_DC_ID`. RunPod v2 has no machine location, so when neither
names a datacenter none is recorded (the old `location:<code>` fallback is gone; stored
runs keep theirs). When the experiment sets `provider.data_center_ids`, a pod placed outside
them is terminated and the run fails (no other pod is created; events `pod_misplaced` and
`pod_terminated`). A running pod with no `dataCenterId` yet is placed by its own
`RUNPOD_DC_ID`, read over SSH before the engine start and any weight download: inside the
list the start goes on (`system.data_center_checked_in_pod`); outside it, unset or not
readable, the pod is terminated and the run fails. A pod placed outside the datacenters a
stock wait aimed at is only logged.

Pod side, while it runs: with `authorize_account_key` on, the create sends `startSsh:
true` and RunPod adds the account's registered SSH keys to the pod, so they can log in as
root (`ssh root@<public ip> -p <mapped port>`; both are on the pod's Connect tab). This
needs keys registered on the account (RunPod console, Settings, SSH public keys); with
none, RunPod silently adds nothing. The runner's own per-run key does not depend on it.
Logs, all lost when the pod is terminated:

- `/var/lib/loom/`: `stages`, `apt.log`, `sshd.log`, `setup.log`, `terminate.log`
- `/var/log/loom/`: `weights.log`, `engine.log`, `nvidia-smi.log` (the last call's stderr)
- `/var/lib/loom/jobs/<run id>/`: `client.log`, `install.log`

The RunPod console (Pods) shows each pod's state, price and container logs.

The GPU record (each load run, AWS and RunPod alike; `run_job.sh`, read by
`loom_bench/metrics/gpu.py`): the run's `gpu.csv` starts with the host's CPU model, the
CUDA version, the pod's datacenter and host variables (an allow-list), and one line per
GPU taken at the job's start (uuid, PCI bus id, name, driver, the power limit, the
enforced and default limits, the max SM and memory clocks, the application clocks and
the ECC mode); then the samples every 1000 ms, now also with the SM and memory clocks,
the temperature and the active clock-lowering reasons. A field the driver does not know
is left out and named (`# loom-gpu-rejected`), never failing the job. The stored
summary's `gpu.gpus[i]` then holds `info.power_limit_w`, `info.ecc_mode`,
`power_cap_share` (the share of the busy seconds, utilization above 0, with the software
power cap active), `slowdown_share` (heat or hardware slowdown), `sm_clock_mean_mhz`,
`sm_clock_p10_mhz` and `mem_clock_mean_mhz` (busy seconds only), `temperature_max_c` and
`power_max_w`;
`gpu.host` the host facts, `gpu.rejected_fields` the refused fields and
`gpu.record_problems` any value that could not be read. Runs stored before 2026-12-10
have none of these (None or empty).

## 4. Incidents

### Hard budget abort (exit 5) or graceful stop (exit 4)

The runner has already terminated every pod and marked the experiment `aborted` with the
reason. Confirm nothing is running (the preflight query), read `abort_reason` and
`spent_micros`, and fix the plan before running again, as in
[runbook.md](runbook.md#hard-budget-abort-exit-5-or-graceful-stop-exit-4).

### A quality eval failed (exit 8)

The experiment keeps going: the other engines still run their load sweeps and evals.
`events.jsonl` has a `quality_failed` event with the error, the experiment's reason counts
the failed evals, and any gate missing a side is stored as `inconclusive` (blocked). The
load results stand; fix the cause (the error usually names a missing module or a harness
failure), prove it with the smoke test, and rerun.

A `divergence_failed` event instead means the eval's task scores were recorded but its
divergence half raised: the gate's divergence check is `inconclusive` (blocked) with the
error, and the reason reads "divergence failed in N of M quality evals". When the load
sweep itself is fine, finish the gate without re-running load: fix the cause, prove it
with the smoke test, then run the quality-only spec (`qwen3-8b-quality-runpod.yaml`
for the Qwen sweep). Its evals and gate land on the sweep's config hashes.

The same spec settles a gate that came back INCONCLUSIVE because the CI crossed a task's
margin. It runs three eval passes per engine (`quality.replicates: 3`), which averages
engine nondeterminism out of the paired comparison (docs/quality-gate.md, "Replicated
passes"). If the reason reads "a real drop (CI below 0)", the drop is measured and more
passes only narrow it. Report it as a regression of that size, not as noise.

### Pod refused for its price

`pod … costs … $/h, above prices.yaml … x 1.25: terminated`. RunPod's price moved. Check
the console price, update `bench/prices.yaml` (and its `last_checked`), plan again.

Two more refusals, both fail closed and terminate the pod before any work: a create answer
with no positive `cost` (after one follow-up read of the pod), and a pod with 2 or more
GPUs whose `cost` × GPU count is under 1.5 × the prices.yaml price. The second guards
against RunPod quoting `cost` per GPU rather than per pod, which no run has shown yet
(the smoke's 1-GPU pods cannot tell). A real price cut of more than 25% on a 2-GPU pod
trips it too: update `bench/prices.yaml`.

### No capacity, or a pod that never comes up

A failed create surfaces as `RunPod POST /pods failed (...)`, with RunPod's `detail`,
`errors` and `code`. If the request failed without a clear answer from RunPod (a 5xx or
no response), the provider terminates any pod created under that name anyway. A 429 is
retried after its `Retry-After` (at most 30 s). RunPod v2 refuses for lack of stock with
a 400 whose `detail` is plain text with no code, and the exact text is not known yet (the
API spec gives no example). The provider reads a 400 as "no stock" only when its `detail`
matches one of `no instances currently available`, `not enough free gpus`, `no longer any
instances`, `could not be placed`, `no capacity`, `insufficient capacity` or `out of
capacity` (`runpod_api._NO_CAPACITY`); then it keeps trying for up to `capacity_wait_s`
(1800 s). Each attempt gets a fresh name and TTL, and nothing is billed while waiting.
Other refusals are not retried: any other 400, 402 (balance), 403, 409 (an account limit
such as `GPU_CONCURRENCY_EXCEEDED`), 413 and 422 fail the run at once. Every 400 on a
create is logged at WARNING with its whole `detail` and `errors`. If a run fails on a 400
that is really a stock refusal, add its text to the pattern.

How it waits: it reads RunPod's per-datacenter GPU availability (GraphQL
`dataCenters.gpuAvailability`) every `availability_poll_s` (30 s). It sends the next
create only when an allowed datacenter shows stock, and aims that create at those
datacenters (`dataCenterIds`). Each change in availability is logged with the time
waited (`RunPod NVIDIA L40S stock: US-TX-3 (waited 312 s)`).

- **A create refused while the same datacenters still show stock** waits out the backoff
  (30, 60, 120, then 240 s) before the next attempt. A datacenter that newly shows stock
  is tried at once.
- **If the availability query fails,** the provider falls back to blind creates on that
  backoff schedule.
- **Why this signal:** on 2026-11-02 the global `gpuTypes.lowestPrice` kept reporting
  L40S "Low" through about 11 h of refused creates, while the per-datacenter list showed
  no stock. The per-datacenter list matched the refusals; the global indicator did not. A pod without an SSH address after `pod_ready_timeout_s` (900 s), or whose
sshd does not answer within `ssh_online_timeout_s` (600 s), fails the experiment and is
terminated. L40S Secure stock varies by datacenter and over the day: retry later, or pin
`provider.data_center_ids` to one with stock.

Multi-GPU pods are scarcer: on 2026-10-07 RunPod listed no 4x L40S Secure stock at all
(1x was "Low"). Before launching `llama-3.3-70b-tp4-runpod`, check it read-only:

```graphql
query { gpuTypes(input: {id: "NVIDIA L40S"}) {
  lowestPrice(input: {gpuCount: 4, secureCloud: true}) { stockStatus uninterruptablePrice }
} }
```

A null `stockStatus` means none is listed; wait for "Low" or better. Then run with
`LOOM_RUNPOD_CAPACITY_WAIT_S=7200`, so a refusal waits up to 2 h rather than 30 min
(nothing is billed while waiting).

### An engine start that hangs before the engine prints anything

On 2026-12-04 the `runpod-smoke` rerun (`bb8c6d53`, 1x L40S Secure) reached SSH,
launched the engine start, and then nothing happened for an hour: no engine output, and
at 759 s of uptime the pod showed CPU and GPU idle. The start's timeout (1800 s ready
plus 3600 s for the download) was longer than the pod's 60 min TTL, so the pod's
watchdog terminated the pod first. The run failed as `HostLost` ("not-found after
3616s") with $1.11 spent and no pod-side log, so which step hung is not known. The
first smoke (`57733138`, another host) did the same steps in about 9 minutes.

Since then no step before the first token can wait forever:

- **`nvidia-smi`** (the host facts, printed first): each call must answer within 120 s
  (`SMI_TIMEOUT_S` in `runpod.py`), or by the start's own deadline if that comes first.
  It runs in the background, so a call stuck in the driver cannot hold the start. The
  error reads `nvidia-smi … did not answer within 120s: the GPU or its driver is hung`
  (`nvidia-smi … not done within the start's Ns` at the deadline), or `nvidia-smi …
  failed` with its stderr.
- **Weights** (the download, or the offline check of held weights): the step is stalled
  when the weights cache (`/opt/loom/hf`) grew by under 64 MiB in 120 s
  (`WEIGHTS_MIN_PROGRESS_BYTES` and `WEIGHTS_STALL_S` in `runpod.py`). With progress
  bars off, a download logs nothing while a large file transfers, but its `*.incomplete`
  blob in the cache grows. The check counts bytes written (`du -sb`) or bytes allocated
  (`du -sB1`), whichever grew more: XFS reserves blocks far past a growing file's end,
  so its block count can stay flat for minutes while data arrives, and a file sized up
  front grows only in blocks. Log lines are not progress. A stalled or failed download
  is restarted up to 3 times (`WEIGHTS_RESTARTS`; "A weight download that trickles"
  below); still stalled after that, the error reads `weight download stalled: under
  67108864 bytes in 120s after 3 restarts`, after `weights.log`'s tail. The offline
  check is never restarted (`cached weights check stalled: under 67108864 bytes in
  120s`).
- **Engine**: as before, no new `engine.log` output for `engine_stall_s` fails the start
  (`engine stalled: …`).
- **First completion** (after `/health` answers): it must answer within
  `engine_stall_s`, or by the start's deadline if that comes first (`first completion
  did not answer within 600s`, or `first completion not done within the start's Ns`),
  after `engine.log`'s tail.
- **The whole start**: the script's own deadline is the start's allowance, or the time
  left to the pod's TTL less 300 s (kept for logs and teardown) and less 60 s, whichever
  is shorter. The runner's timeout is 60 s after the script's deadline, so the script
  fails first, with its log tail (`… not done within the start's Ns`, `engine not
  healthy within the start's Ns`). A start with no time left before its TTL fails
  without running. If the runner's timeout still fires (the script itself wedged, e.g.
  in the job isolation checks after the first token, which the deadline does not
  bound), its error carries the script's stderr tail, and the host facts and stages it
  printed are kept.

The error with its log tail is in the runner's log and in the `engine_start_failed` event
(`error`; `system` holds the host facts, `stages` how far it got). A GPU that does not
answer `nvidia-smi` is a host fault: run again (a new pod usually lands on another
host), and if one datacenter repeats it, leave it out of `provider.data_center_ids`.

### A weight download that trickles

On 2026-12-04 the third `runpod-smoke` run (pod `7q9xg8xwplf4gc`, EU-NL-1, code
`899ab7b` with the guards above) sat in its weight download for about 45 min: the
`snapshot_download` process (~6% CPU) had written 3.85 GB of Qwen3-8B's ~16 GB, its
five `*.incomplete` blobs last modified between 18:13 and 18:40 UTC (the download began
about 18:12), and at 18:50 the cache grew 19,680 bytes in 30 s (656 B/s).
status.huggingface.co showed all systems operational, and a home PC fetched the same
file at about 1.1 MB/s through the Hub's xet bridge (`us.aws.cdn.hf.co/xet-bridge-us`).
The connections were stuck, not the Hub. The stall check then counted any growth as
progress, so the trickle would have run to the start's deadline. The first smoke run
(US-NC-1) downloaded the same ~16 GB within a 9 min cold start.

Now (`start_engine.sh`'s `wait_weights`, the same in the pool manager's
`serve_engine.sh`):

- under 64 MiB in 120 s is a stall: about 0.5 MiB/s, two orders of magnitude under a
  healthy pod's download and well above a trickle. Each transport notices a dead
  connection and retries it in-process (keeping its progress) well inside 120 s: the
  HTTP path reads with a 10 s timeout (`HF_HUB_DOWNLOAD_TIMEOUT`) and resumes up to 5
  times; hf_xet reads with 30 s, which `fetch_weights` sets
  (`HF_XET_CLIENT_READ_TIMEOUT=30s`; hf_xet's default is 300 s, so the guard would kill
  every xet attempt on a dead connection before hf_xet retried it; hf_xet ignores the
  value without its unit). A trickle trips neither timeout;
- a stall kills the download's process group (it runs under `setsid`), logs a line to
  `weights.log` (`loom: weight download stalled: <bytes> bytes in <s>s (<rate> B/s),
  <bytes> bytes in the weights cache; restart 1 of 3`), removes the partial
  `*.incomplete` files and starts the download again on fresh connections. Files
  already complete are kept; partial ones start over, since huggingface_hub resumes
  none after a kill (1.x writes each to a per-process temporary name, and the xet path
  rewrites a file from its start);
- an attempt that exits non-zero is restarted the same way (`loom: weight download
  failed (exit 1); restart 1 of 3`), after a pause of 10 s (a twelfth of
  `WEIGHTS_STALL_S`, counted against the next attempt's window) so a short outage does
  not use up every restart at once. hf_xet gives up after its own retries, and the HTTP
  path gives up on a connection that delivers nothing after about 66 s (six 10 s reads,
  1 s apart), inside the stall window: such a dead connection exits rather than stalls.
  An error no restart fixes is not restarted: the download exits 3 on HTTP 401, 403 or
  404 (a repo, revision or file missing or refused) or with no huggingface_hub to import
  (`loom: HTTP 404: not a transient error, no restart`, then `weight download failed`);
- attempts alternate huggingface_hub's two transports: the first, third, … take the
  image's default (xet), the restarts in between the plain HTTP path
  (`HF_HUB_DISABLE_XET=1`). A fault in one transport is retried on the other, and
  neither is the only one left: in huggingface_hub 1.x the HTTP path refuses a file over
  50 GB, and its speed on a pod is unmeasured (the only figure is 1.1 MB/s on one
  connection from a home PC). Each attempt logs its huggingface_hub and hf_xet versions,
  `HF_HUB_DISABLE_XET` and hf_xet's read timeout as its first `weights.log` line
  (`loom: huggingface_hub …, hf_xet read timeout 0:00:30`); compare the attempts' rates
  in the stall lines to see which transport moves on a given datacenter;
- after 3 restarts (`WEIGHTS_RESTARTS`) still stalled, the start fails (`weight
  download stalled: under 67108864 bytes in 120s after 3 restarts`), about 8 min after
  the first stall began; still failing, `weight download failed` (`… no restart left` in
  `weights.log`). The start's deadline still bounds the whole step, restarts included
  (`weight download not done within the start's Ns`).

If restarts recur on one datacenter, leave it out of `provider.data_center_ids`.

### A weight download too slow to finish

On 2026-12-04 the fourth `runpod-smoke` run (`56630e3b`, EU-NL-1) downloaded at a steady
~6 MB/s: far above the stall guard's floor, so nothing fired, and Qwen3-8B's 16 GB took
46 min; the run then hit its TTL. M4's 70B FP8 (72.7 GB) needs ~84-145 MB/s to fit its
1200 s bootstrap, so a host like that would only fail at the start's deadline, with
neither bytes nor rate in the error. Now `wait_weights` (the same in both scripts) also
checks the download's speed when the start knows the size of what it fetches
(`WEIGHTS_EXPECTED_BYTES`: the registry's `hf.size_bytes` of the checkpoints this start
downloads; 0, the check off, when any is unknown, such as a speculative draft):

- at the end of each 120 s window (`WEIGHTS_STALL_S`) of an attempt from its second on,
  so the first verdict comes 240 s in and a slow start (hf_xet's ramp-up) is never
  judged alone, the rate is the larger of that window's and the attempt's average, so a
  lull after a burst does not read as slow either. A window in which the cache shrank
  (XFS frees a finished file's preallocation; a file removed) gives no verdict, and the
  attempt's average keeps the bytes that landed before it. Bytes done are those in the
  fetched repos' cache folders, so complete files kept from an earlier attempt, or
  already on the pod, count;
- the download is too slow when, at that rate, the bytes left need more than 5/4 of the
  time to the start's deadline less 60 s (`WEIGHTS_ENGINE_ALLOWANCE_S`, kept for the
  engine: under every engine start measured, 80-150 s, so the check errs toward letting
  a download run), or when the rate is under the run's floor (`WEIGHTS_MIN_BYTES_PER_S`,
  the provider spec's `weights_min_bytes_per_s`; none by default, and none in the pool
  manager). A download somewhat short of the needed rate (within the 5/4) is left to
  run, and fails at the deadline if it does not make it;
- the first time, it is restarted like a stall (`loom: weight download too slow: <rate>
  B/s, needs <rate> B/s to finish 60s before the start's deadline; <bytes> of <bytes>
  bytes done; restart 1 of 3`): on the other transport and fresh connections, its
  partial files removed. That restart is one of the 3 (`WEIGHTS_RESTARTS`). Too slow
  again, the start fails at once (`weight download too slow: …; after a too-slow
  restart`); so it does with no restart left (`…; no restart left`) or with under 120 s
  to the deadline less 60 s (`…; too late for a restart`: a restart could neither fetch
  its removed partial files again in time nor be judged). A ~6 MB/s host fails a 70B
  start about 8 min in (two windows, the restart, two more);
- the start's deadline error now says how far the download got (`weight download not
  done within the start's Ns: <bytes> of <bytes> bytes done, <rate> B/s over the last
  <s>s`, or the cache's size when the weights' size is unknown).

The deadline check is per start: it knows the start's deadline, not the work the run
still has after it (the FP8 smoke's warm restart onto its second checkpoint, its jobs).
On a cold start whose deadline the pod's TTL sets, a download slow enough to leave no
time for the rest passes it. A run like that sets a floor instead: `runpod-smoke-fp8`'s
`weights_min_bytes_per_s` is 30 MB/s, a little over the ~25 MB/s its plan needs to
fit its TTL (its yaml has the arithmetic), so a slow host fails it about 8 min into
the download rather than at the TTL. If one datacenter fails this way, leave it out of
`provider.data_center_ids`.

### A multi-GPU engine hangs at start (NCCL peer-to-peer)

RunPod can place a multi-GPU pod's GPUs on both CPU sockets. On 2026-10-08 the first 70B
attempt (`874110b6`, 4x L40S) had GPU0 on socket 0 and GPUs 1-3 on socket 1
(`nvidia-smi topo -m`: SYS between them). `torch.cuda.can_device_access_peer` still said
yes for every pair, but NCCL hung at init: vLLM's last line was `vLLM is using nccl==…`,
until the 1800 s ready timeout. On a pod with the same topology, a 4-rank NCCL
`all_reduce` timed out by default and with `NCCL_SHM_DISABLE=1`, and passed in under a
second with `NCCL_P2P_DISABLE=1`. vLLM TP=4 then came up in 80 s. vLLM itself disables
its custom all-reduce on more than two PCIe-only GPUs, so NCCL is the only P2P user.

So expansion refuses a multi-GPU RunPod cell unless `provider.engine_env` sets
`NCCL_P2P_DISABLE` or `NCCL_P2P_LEVEL`. The value is part of the launch, so of the
config hash. The shipped 70B spec sets `NCCL_P2P_DISABLE: "1"`. Each engine start also
records the GPU topology (`gpu_topology` in `engine_started.system`, or in
`engine_start_failed` when the start fails), so a hang like this can be read from
`events.jsonl`.

### Runner gone, or a stuck pod

- If the runner hangs, press Ctrl-C once: pods are terminated and the experiment is
  marked `failed`.
- If the runner process is gone (laptop slept, crashed), the pod's watchdog terminates it
  at its TTL. Terminate it now instead, from the console (**Terminate**, never **Stop**:
  a stopped pod keeps billing for its disk) or the API:

  ```sh
  curl -s https://api.runpod.io/graphql -H "Authorization: Bearer $RUNPOD_API_KEY" \
    -H 'Content-Type: application/json' \
    -d '{"query":"mutation { podTerminate(input: {podId: \"<pod id>\"}) }"}'
  ```

- A pod stuck before its container starts has no watchdog yet. The scheduled RunPod
  reaper terminates it within 15 minutes of its TTL, once deployed and live
  ([aws-setup.md](aws-setup.md#8-turn-on-the-runpod-reaper)); before its TTL, or without
  the reaper, terminate it from the console or the API as above.

### Orphaned pods

`bench reap` terminates pods both named `loom-bench-…` and carrying env
`LOOM_MANAGED=true`, once past their TTL (env `LOOM_TTL`, else the epoch in the name, else
older than 24 h) or `EXITED` or `ERROR`, plus expired pods recorded in the database. Other pods on
the account are never touched.

```sh
uv run bench reap --dry-run      # what is expired: DB-recorded hosts + managed pods
uv run bench reap                # terminate them
```

Without an API key, `bench reap` prints `No RunPod API key: RunPod pods are not reaped`.
When a terminate fails (after the client's retries), the pod shows `terminate failed`, its
database row stays live, and `bench reap` exits 1 after trying the rest: the pod is still
running, so run it again or terminate it in the console.

**Scheduled RunPod reaper.** The Lambda `loom-bench-runpod-reaper` runs every 15 minutes
from AWS with its own RunPod key from Secrets Manager (setup:
[aws-setup.md](aws-setup.md#8-turn-on-the-runpod-reaper); key and rules:
[security.md](security.md#runpod-pods-runpod)). It is stricter than `bench reap`, because
the account is shared with another project:

- a pod is terminated only when its name is exactly
  `loom-bench-<experiment[:8]>-<ttl epoch>-<6 hex>`, its env has `LOOM_MANAGED=true`, its
  env `LOOM_TTL` (when present) equals the name's epoch, and that TTL has passed. No age
  rule and no `EXITED` or `ERROR` rule: anything else is `bench reap`'s job;
- a network volume is deleted only when named exactly
  `loom-bench-vol-<experiment[:8]>-<ttl epoch>-<6 hex>`, past that TTL and mounted by no
  pod (any pod's `mounts`: `network`, `global` or `external`). A delete refused with 409
  (RunPod keeps volumes younger than 5 minutes) counts as kept for 10 minutes after the
  TTL, then as failed. When the pod listing took more than one page, no volume is deleted
  that run;
- a queued pod (RunPod's deploy queue) with status `QUEUED` and a Loom pod name is
  cancelled, and the run then errors: Loom never queues a pod, so one is a surprise to
  look at. In dry run it is only logged, and every run errors until it is cancelled by
  hand;
- it reads every page of the pod (cluster members included), volume and queued-pod
  listings before acting. When any page fails or looks wrong (a missing or malformed
  `pagination`, a repeated cursor or id, more than 50 pages), a Loom-named pod belongs to a
  cluster, any pod's `mounts` is malformed, a Loom-named resource has an id outside
  `^[a-z0-9][a-z0-9_]{5,63}$`, or more than 10 resources are expired at once, it deletes
  and cancels nothing and the run errors.

What it did, or would do in dry run:

```sh
aws logs tail /aws/lambda/loom-bench-runpod-reaper --region us-east-1 --since 2h
#   reaped pod <id> (loom-bench-…, ttl …) dry_run=False
#   kept <id> (loom-bench-…): LOOM_TTL disagrees with the name     <- needs a look
#   N pods (P pages), N volumes (P pages) and N queued pods (P pages) listed; N Loom-named queued pods; N Loom-named resources kept
aws lambda invoke --region us-east-1 --function-name loom-bench-runpod-reaper \
  --cli-binary-format raw-in-base64-out --payload '{"dry_run": true}' /tmp/rp-reaper.json
```

A run whose log ends in a traceback (`UnsafeToReap`, `ListingError`,
`GET /pods page N failed (…)`) deleted nothing; until the cause is fixed, rely on
`bench reap` and the console. A traceback
ending `failed to reap N` means those deletes failed while the others went through; the
next run retries them. `max_per_run` tripping means more than 10 Loom
resources expired at once: check them with `bench reap --dry-run` before raising
`runpod_reaper_max_per_run`.

Three CloudWatch alarms watch it and mail `ops_email` through the topic `loom-bench-alerts`
([aws-setup.md](aws-setup.md#8-turn-on-the-runpod-reaper)). They exist because the reaper
failed every run from about 2026-11-15, when `rest.runpod.io` went away, and nothing
noticed:

- **`loom-bench-runpod-reaper-errors`**: two failed runs within three 15-minute periods.
  The reaper runs but fails (a timeout counts). Read the log as above: a 401 or 403 means
  the key in `loom/runpod-reaper-api-key` was revoked or lacks a scope; a 404 with "The
  requested path was not found." or `{"message":"Not Found"}` means RunPod moved its API
  again; `UnsafeToReap` or a pagination error means RunPod's answer looked wrong, so check
  the account in the console. Until it is fixed, nothing is reaped: rely on `bench reap`
  and the console. It mails OK after the next clean runs.
- **`loom-bench-runpod-reaper-not-running`**: no run in four 15-minute periods in a row,
  about an hour. The schedule stopped: the EventBridge rule `loom-bench-runpod-reaper` was
  disabled (it keeps mailing until the rule is enabled again, so pause the reaper with
  `runpod_reaper_dry_run = true` instead), or its target, the invoke permission or the
  function was removed, or Lambda throttled it. Check the rule (`aws events describe-rule
  --region us-east-1 --name loom-bench-runpod-reaper`) and re-apply the bench Terraform if
  anything is missing.
- **`loom-bench-runpod-reaper-queued-pod`**: a run logged `Loom never queues`, so it found a
  Loom-named queued pod (status `QUEUED` in RunPod's deploy queue). A live reaper cancelled
  it and that one run failed (the errors alarm needs two, so this alarm exists). Find its
  name in the log (`aws logs tail` above, `Loom-named queued pod <id> (<name>)`) and look
  for what queued it: neither the runner nor the pool manager sends `queue`, so a RunPod
  API change or a hand-made pod with a Loom name is likely. In dry run nothing is
  cancelled: cancel the entry in the console, or every run keeps failing. It mails OK in
  the next quiet 15-minute period.

## 5. Teardown verification

After every real run:

1. The preflight query shows `pods: []` and `networkVolumes: []`.
2. `uv run bench reap --dry-run` lists nothing to terminate, and the RunPod reaper's
   latest log line shows no error (the `aws logs tail` above).
3. The balance drop matches the experiment's `spent_micros` to within a few cents
   (container disk and rounding). Spend made outside the results database lowers
   `overall_cap` by hand (`bench/budget.yaml`).

No network volume is created today (the create body sends no `mounts`; weights are on
the container disk).
When a sweep needs one (about 250 GB, about $17 a month, billed even when idle), create it
only when the sweep starts, in a datacenter with L40S stock, and delete it as soon as the
sweep finishes. Name it with `runpod_reaper_lambda.volume_name` (with a TTL past the
sweep's end), so the scheduled reaper deletes it if you forget; a volume named anything
else is never touched by it.

## Smoke test

`bench/experiments/runpod-smoke.yaml` is the real Qwen3-8B sweep
(`qwen3-8b-vllm-vs-sglang-runpod`) at smoke scale, so every code path the sweep uses runs
once before the sweep pays for hours: both engine images by the same digests (one Secure
1× L40S pod each), the same three workload profiles under the same geometric rate search
(2 points with a 1-step descent, 10 s windows) and the same 3 repetitions, the same
quality subset with every task capped at 4 items (`quality.limit`), divergence capture,
noise floor and scoring on 4 prompts that include the suite's hard prompts (20 and 40,
whose continuations split characters across tokens), and the SGLang-vs-vLLM gate. `max_spend: "$2.25"`, TTL 60 min per
pod (worst case $2.20; SGLang's image pull took 226 s in b97dea4c, so 47 min left ~2 min of margin). The repetitions must match: the pass verdict's CI upper bound
uses t with reps-1 degrees of freedom, and at 2 reps (t ≈ 12.7) smoke 51ad57b0 failed
every first point, so the climb never ran.
`bench/tests/runner/test_plan.py` fails if the smoke and the real spec drift apart. It is
`smoke: true`: left out of default reports and the results site, since its cells share
config hashes with the real ones. The old smoke ran vLLM only with no eval, and the first
8B sweep (058128e9) found the missing lm-eval extra hours in, after $3.39. Smoke 28d301fa
scored divergence on the first 4 prompts only, all ASCII continuations, so it passed while
the second sweep (565b8d3f) then lost SGLang's eval to characters split across tokens on
prompts 20 and 40; the smoke now scores those two.

Before the 70B FP8 run, `runpod-smoke-fp8.yaml` (one 1x L40S pod, about $0.93) runs its
FP8 path: RedHatAI's FP8-dynamic compressed-tensors checkpoint of Qwen3-8B (made the same
way as the 70B's; registry row `qwen3-8b-fp8`, "Qwen3 8B FP8", which the FP8 cell names
with `model:` as the 70B runs name `llama-3.3-70b-instruct-fp8`, so it is served,
eval-suite-matched, gated, recorded and reported under its own id) loaded by the same vLLM
image with no `--quantization` flag, a warm
restart onto it from the BF16 checkpoint, its eval job scoring divergence on the BF16
reference, and its gate, under the 70B FP8 run's load shapes and quality subset
(`phase0-strict`, so `tool_calling_strict` runs on both). Check
both cells' `engine_started` events, `quality` events for both, a `gate` event for
`vllm-fp8` with a measured divergence, and no `quality_failed` or `divergence_failed`.
What it cannot run (TP=4, the stored-baseline gate) is covered by the BF16 70B runs and
offline tests (`bench/tests/runner/test_stored_baseline.py`, `test_fp8_70b.py`).
It runs in US datacenters only (`provider.data_center_ids`, the user's decision of
2026-12-04, M4 spec §9 Q9): on 2026-12-04 two runs of the 8B `runpod-smoke` (4efc4d31
and 56630e3b, not runs of this smoke) landed in EU-NL-1, where downloads ran at ~6 MB/s,
and this smoke's 25.8 GB (both checkpoints) would take about 72 min there, past its
65 min TTL. Its `weights_min_bytes_per_s` (30 MB/s) fails a slow host in the US too,
about 8 min into the download ("A weight download too slow to finish"). The list holds exact ids (the bench has no prefixes): US-MO-1
and US-NC-1, where Secure L40S pods ran, and US-TX-3, US-TX-4 and US-KS-2, which the
RunPod fakes use; add another US id after reading RunPod's per-datacenter stock (the
free GraphQL `dataCenters` availability the provider polls, "No capacity, or a pod that
never comes up"). A run that only waited for stock and got no pod costs about $0 and, in
M4, is not one of the smoke's two runs.

The 70B run is 2x H100 SXM (`llama-3.3-70b-h100-tp2-runpod.yaml`, BF16 reference and FP8
on one pod, TP=2, FP8 gated in-run; approved 2026-10-08 with a $45 cap). It replaces the
FP8 run on 4x L40S (`llama-3.3-70b-fp8-tp4-runpod.yaml`), which is on hold: 4x L40S had no
stock, and its cross-socket host is the known TPOT floor. Run its smoke
`runpod-smoke-h100.yaml` first ($9 cap, about $6.78): it adds the H100 SXM GPU type,
sm_90 FP8 GEMMs, TP=2 with NCCL P2P over NVLink (`NCCL_P2P_LEVEL=NVL`) and
`gpu_memory_utilization: 0.95`, with its FP8 cell selected the run's way (`model:
qwen3-8b-fp8`, a separate registry row, as the run's `model: llama-3.3-70b-instruct-fp8`). Check its `engine_started.system.gpu_topology` shows
`NV*` links between the two GPUs. H100 SXM Secure 2x was "Low" stock on 2026-10-08.

The 70B run (9f0853d7) left FP8's gate inconclusive on the 60-item `tool_calling_strict`
task alone. Its quality-only rerun, `llama-3.3-70b-h100-tp2-quality-runpod.yaml`
(approved 2026-10-09, $22 cap; `bench plan`: 1.27 h, $10.20, worst case $20.04 at a
150-minute TTL; likely ~45 min, ~$6), runs the same two cells on one 2x H100 SXM pod with
`workloads: []`: BF16 cold start and eval job (divergence reference and noise floor), a
warm restart onto the FP8 checkpoint, its eval job, the in-run gate, on tool-calling data
version 2 (135 items; docs/quality-gate.md, "Tool-calling data version 2"). Same config
hashes as 9f0853d7, so its evals and gate land on that run's configs. No smoke is needed
first: every step ran on this hardware in 9f0853d7 and smoke 4680fa3e, a quality-only pod
ran in b1b904dc, and the one combination never run for real (a warm restart onto a
second checkpoint with no load job before it) is covered by the pod simulator
(`bench/tests/runpod/test_runpod_two_checkpoints.py`, `quality_run`).

```sh
uv run bench plan bench/experiments/llama-3.3-70b-h100-tp2-quality-runpod.yaml
LOOM_RUNPOD_CAPACITY_WAIT_S=7200 uv run bench run bench/experiments/llama-3.3-70b-h100-tp2-quality-runpod.yaml
```

Check: both cells' `quality` events name gsm8k, ifeval, tool_calling, tool_calling_strict
and json_schema with tool tasks at version `1+data.2` / `strict.1+data.2` and 135 items,
no `quality_failed` or `divergence_failed` event, and a `gate` event for `vllm-tp2-fp8`.

Ran 2026-10-09 as 9e5f7866: exit 0, every check above held, FP8's gate passed. $3.29 for
24.6 min of pod time (the host had the image cached: BF16 healthy after 4.9 min). Teardown
verified: the pod is gone from the API, no network volume, `bench reap --dry-run` clean.
Launched from a worktree with `--out` set to the main checkout's `results/` and
`LOOM_DATABASE_URL` set to its `results/loom.db`, so results land with the earlier runs.

The Qwen3-8B config sweep (`qwen3-8b-config-sweep-runpod.yaml`, $25 cap, approved
2026-10-09) has its own smoke, `runpod-smoke-8b-sweep.yaml` ($4.25 cap, about $3.20
planned): the sweep's five cells on the same three pods (`host_group` a, b, c, run one
after the other), the chat-sharegpt workload with its pinned dataset download, FP8 KV
caches, `--max-num-batched-tokens 1024` and three replicated phase0-strict passes, at
10 s windows and 4 items per task. What to check after it: each pod's first chat job
logged no `workload dataset checksum mismatch` and
`/opt/loom/data/35f0e213.../ShareGPT_V3_unfiltered_cleaned_split.json` exists once per
pod; the KV-FP8 cells started (`engine_started`, not `engine_start_failed`: on sm_89 vLLM
must pick an attention backend that supports an FP8 cache); every candidate has a gate
decision against `bf16` (inconclusive is expected at 4 items).

Result (2026-10-09, `8bc65cfa`, $1.02 against $3.20 planned, exit 0): passed. Three pods
(`host_group` a, b, c; Secure 1x L40S in SE, SE and US-MO-1) ran one after the other,
23, 21 and 11 minutes; 60 of 60 load runs completed; each pod fetched the ShareGPT file
once (its first chat job took ~48 s, later ones ~29 s for a 10 s window, so no checksum
failure); all five cells started, the KV-FP8 ones too (warm restarts 66 s); five `quality`
events with 3 replicates and all five phase0-strict tasks; the reference held the two
hard prompts; four gates against bf16, inconclusive at 4 items, each with a measured
divergence (KL 0.0026 / 0.0030 / 0.0065 / 0.0047 nats, top-1 98.8 / 98.8 / 95.7 / 97.7%
against a 94.1% limit); no `quality_failed`, `divergence_failed` or failed run; every pod
terminated by the runner, `pods: []`, `networkVolumes: []`, `bench reap --dry-run` clean.
Every step ran well under its planned time (cold start 4.2 min against 11.5, eval
passes 3.5 min against 9.3), so the sweep's per-pod TTLs keep their margin. What it could
not run: a failing load point (every smoke point met the SLO, so no descent, bisection
or overloaded drain), full-length outputs and eval items, and a 7 h pod; those are scale,
not new paths (565b8d3f ran overloaded points and bisection on RunPod, and the
pod simulator runs the sweep's three-pod plan in `bench/tests/runpod/test_runpod_sweep_8b.py`).
Its goodput rows are identical across cells by construction: at a passing open-loop
point throughput is the offered load, and every cell gets the same seeded requests.

The search's failure branches got their own smoke before the sweep,
`runpod-smoke-8b-search-fail.yaml` ($2 cap, $1.54 planned): the sweep's pod a (bf16,
bf16-kv8, same config hashes) on full-length fixed-1k-1k, starting at 3.375 req/s (2.4x
bf16's measured saturation) with the sweep's deepest search (descend 3, max_points 5)
and 45 s windows. Offline first: `bench/tests/runpod/test_runpod_search_fail.py` (every
knee between its floor and start runs all three branches; the spec at test scale on the
pod simulator descends, bisects, cancels stragglers and starts every run on an empty
engine). Result (2026-10-09, `55a6222b`, $1.12, exit 0, one pod in EUR-IS-2, 61 min):
passed. bf16 went 3.375 (fail), 2.25 (fail), 1.5 (fail on the CI upper bound, TPOT p95
44-47 ms), 1.0 (pass), 1.225 (bisection, pass); bf16-kv8 went 3.375 (fail), 2.25 (pass),
2.756 (bisection, fail), 2.49 (fail), 2.367 (pass). At bf16's 3.375 the KV cache filled
(46-59 preemptions, up to 42 waiting) and each run cancelled 13, 34 and 22 stragglers at
the 60 s drain timeout, finishing in 126-156 s; the next run's first request had a 0.10 s
TTFT with nothing waiting (vLLM had dropped the cancelled requests). All 30 runs
completed; the pod was terminated by the runner, `pods: []`, `networkVolumes: []`,
`bench reap --dry-run` clean, and the balance fell $1.11 against $1.12 recorded.

The sweep's follow-up on L40 and RTX 6000 Ada (`qwen3-8b-winner-ada-runpod.yaml`, a
draft) is filled in from the sweep's result before it is planned
([benchmark-lab.md](benchmark-lab.md#qwen3-8b-config-sweep-proposed)). Two things in it
no real run has done yet: pods on those GPU types (`NVIDIA L40`, `NVIDIA RTX 6000 Ada
Generation`, "Low" stock on 2026-10-09) and a stored-baseline gate.

Dependency bugs are caught for free before that: `uv run pytest -m network` (CI job
`pod-client-env`) rebuilds the pods' client environment from `uv.lock` and runs every task
of every eval suite at 2 items against the mock backend.

```sh
uv run bench plan bench/experiments/runpod-smoke.yaml
uv run bench run bench/experiments/runpod-smoke.yaml
```

Checklist:

- [ ] `events.jsonl` has an `engine_started` event with `system.job_isolation == "ok"`
  for both pods (vLLM and SGLang).
- [ ] Each workload ran a second search point (a climb if `lo` passed, a descent if it
  failed), every load run is ok, and the experiment ended `completed` with exit 0 (exit 8
  means a run or an eval failed: read the reason). Goodput may come out empty at smoke
  scale; the search path running is what counts.
- [ ] Both cells have a `quality` event naming gsm8k, ifeval, tool_calling and
  json_schema (tool_calling scored, not rejected), there is no `quality_failed` or
  `divergence_failed` event, `reference_captured` has a `self_divergence`, and SGLang has
  a `gate` event (inconclusive at 4 items is expected).
- [ ] vLLM's `reference.json` holds prompts 20 and 40 (the hard prompts), and SGLang's gate
  reasons give a measured divergence ("KL ... nats, top-1 ...%"), not "not measured: ...".
- [ ] The cold start stages include `pod_created`, `image_pulled`, `sshd_ready`,
  `ssh_online`, `weights_ready`, `engine_healthy` and `first_token`.
- [ ] The run completed, and its `result.json` and `gpu.csv` are under
  `s3://<bucket>/runs/<experiment id>/<run id>/`.
- [ ] Provenance records `cloud: runpod`, `instance_type: l40s-x1`, basis `observed_api`,
  and CUDA and driver versions.
- [ ] The recorded API `cost` matches prices.yaml (within `max_price_ratio`).
- [ ] RunPod v2 checks (the first smoke after the move to `/v2`; from the run's log and
  the DB record): each create answer has an `id` the id check accepts,
  `status` `PROVISIONING`, a positive `cost`, the requested `gpu.id` and `gpu.count`,
  `cloud: SECURE`, a `dataCenterId`, and `mounts` with no `persistent` (a persistent volume
  would bill apart from `cost`: the bench terminates such a pod and fails the run, the
  owner's decision of 2026-12-11, M4 spec §9 answer 20); the SSH address came from
  `runtime.ports`; the terminate answered 204; the engine-start `system` facts include the
  pod's `data_center` and `runpod_pod_id_set` and `runpod_api_key_set` equal to `1` (the
  TTL watchdog needs both variables); any 400 refusal's `detail` is recorded (add it to the
  capacity pattern if it is a stock refusal).
- [ ] While the pods run, a dry-run invoke of the scheduled reaper (Section 4) succeeds and
  its `kept` equals the number of live smoke pods.
- [ ] After the run, its DB accrual matches RunPod's billing records for the two pods
  (`GET https://api.runpod.io/v2/billing/pods`, a free read), as the balance drop did
  before.
- [ ] The pod shows as terminated (gone from the pod list), not exited.
- [ ] Section 5 passes.

Smoke test result after the move to RunPod REST v2 (`docs/runpod-v2-migration-spec.md`
§9 step 7, where each run is recorded in full): four runs on 2026-12-04, $3.87 by the
balance, none a clean pass. 57733138 (6b7128b, US-NC-1, exit 8, $0.70) ran every step,
evals and gate included, but 9 of 36 load reps failed on a runtime gap (fixed by PR #61);
bb8c6d53 (8a97ff5, $1.11) hung in the engine start until the pod's TTL watchdog
terminated it (PR #62, "An engine start that hangs before the engine prints anything");
4efc4d31 (899ab7b, $0.99) met a capacity 400, got EU-NL-1, and its weight download
trickled until the start's deadline (PR #64, "A weight download that trickles");
56630e3b (eb73cb9, $1.11) got EU-NL-1 again, downloaded at about 6 MB/s (weights ready at
46 min), completed 18 load runs and hit its 60-min TTL. No clean pass because L40S stock
was in EU-NL-1 only, where HF downloads do not fit the smoke's TTL (US-NC-1 downloaded
within a 9-min cold start). The user then stopped paying for smokes (2026-12-04). Status
(corrected 2026-12-05): v2 paths exercised one by one; no end-to-end smoke pass yet, so the
first-smoke checklist above has never passed in one run. Never seen live on the final code
(#61-#64, #67): evals, divergence and the gate (run 1 only, before every fix); SGLang on v2
(run 1 only), with the two-pod reaper `kept` check and accrual; #64's download restart
firing; #67's too-slow check; the create answer's `status` `PROVISIONING` and `mounts`
(the bench records neither, nor the `DELETE`'s status, so those checks need a bench change
on the release before any run can show them). The US-pinned `runpod-smoke-fp8` on the M4
release can close the vLLM path only if it passes every check of the list above for its
one pod (the reaper invoke from the PC, `aws.exe` with the admin profile); the SGLang path
stays open until a full `runpod-smoke` passes on the final code. A failure stays a failure.
The whole rule: `docs/runpod-v2-migration-spec.md` §9 step 7.

### Before the FP8 smoke: one L40S smoke that shows a real create answer

The owner's decision of 2026-12-11 (M4 spec §9 answer 20), exact: "PR #145: a create
answer with a persistent volume fails the run, but first run one cheap L40S smoke on that
code to see what a real create answer says, before any FP8 smoke." Since PR #145 the bench
records each create answer's `id`, `status`, `cost`, `gpu`, `cloud`, `dataCenterId` and
`mounts` exactly as RunPod sent them, and each DELETE's status. No run has recorded them
yet.

The run: `runpod-smoke-lab-terms` (one Secure 1x L40S pod, pinned to US-TX-4). It is the
cheapest L40S smoke: `max_spend` $1.00; `bench plan` puts it at about $0.30 and its worst
case (the pod living to its 45 min TTL) at about $0.83, both planner estimates. It runs
from the operator's Linux machine (the operator EC2, CLAUDE.md "No WSL or Docker"), on a
commit that holds PR #145's code, with a clean tree, like every smoke. The owner's words
ask for this run; the operator still confirms the go and the cap before it spends
(CLAUDE.md, "Spending money: ask first"). This run of `runpod-smoke-lab-terms`
(`max_spend` $1.00) is outside the $6.00 Lab-terms approval in the spec's header, so its
$1.00 cap was asked of the owner on its own: in the question form asked at about
2026-12-11T07:47Z and read at about 07:48Z (the PC clock), question (7), the owner chose
"Go, cap $1.00 (Recommended)" (M4 spec §9 answer 20, "The L40S smoke first"). The run
still waits for PR #145's merge.

```sh
git status --porcelain          # must print nothing
git log -1 --format=%H          # a commit with PR #145's code; record it
uv run bench plan bench/experiments/runpod-smoke-lab-terms.yaml   # exit 0; caps shown
uv run bench run bench/experiments/runpod-smoke-lab-terms.yaml
```

If `bench plan` exits 3 naming a refused pod and `--after-refused-pod`, the last RunPod
run had a pod refused before its engine started: tell the owner first (below).

What to read afterwards, from `results/<experiment id>/events.jsonl` (the run prints
`<status> experiment <id>: <n> runs, spent $<x>` at its end):

- `pod_create_answer`: the `answer` object. Read `status`, `mounts`, `cost`, `gpu`,
  `cloud` and `dataCenterId` as answered. The same object is in each run's provenance
  (`price_basis.create_answer`) in the results DB.
- `pod_terminated` with `reason` `teardown` (or `refused at create`): `delete_status`
  (204 expected; 404 with `already_gone` means the pod was gone already), and
  `graphql_fallback` (true: REST refused the key).
- `pod_refused`, if there is one: the pod was refused before its engine started; its
  `reason`, `error`, `lived_s` and `accrued_micros` (the bench's estimate of its cost).
  `reason` `create_failed` is a pod a failed create made anyway (no answer, a 5xx, or a
  2xx the bench cannot use): found by its name, terminated, and counted like any
  refused pod. `excludes` names what the estimate leaves out (a persistent volume's
  charge, below).
- The run's spend: that line's "spent $...", and the experiment's rows in
  `bench_spend`. Compare with RunPod's billing for the pod (`GET
  https://api.runpod.io/v2/billing/pods`, a free read): the bench's figure is an
  estimate, RunPod's billing is the record.

What each answer means:

- `mounts` is `{}`, has no `persistent`, or `persistent` is null: the persistent-volume
  rule did not fire. The FP8 smoke may follow, once its own preconditions hold (M4
  spec §3 step 3).
- `mounts.persistent` names a volume, for a request that asked for none (the bench
  sends no `mounts`): the bench terminated the pod, and the smoke FAILED by the
  owner's rule ("a create answer with a persistent volume fails the run"). That is the
  answer the owner asked to see. Bring it to the owner (the whole `answer`, the
  `pod_refused` event and the cost) before any FP8 smoke: if RunPod adds such a volume
  to every create, the FP8 smoke fails the same way. The bench refuses the next RunPod
  run until `--after-refused-pod <pod id>` is given, which the operator gives only after
  the owner was told. The cost the bench records for that pod is the pod's rate times its
  life only: it leaves out the volume's own charge, which bills apart and for which the
  bench has no price (`excludes: persistent volume charge` in the `pod_refused` event,
  the spend row's basis and `refused-before-engine.json`'s `spent_excludes`). Before the
  owner is told, check in RunPod that the volume is deleted (a network volume can keep
  billing after its pod is gone), and read the volume's charge in RunPod's billing; bring
  both with the rest. M4's driver refuses such a record as `--fp8-smoke-refused`: its
  cost is known to be too low, so the owner decides how it counts.
- `pod_refused` with `stage` `create` and `terminated` false: the bench's terminate of
  the refused pod failed. That pod never became a host, so the run's teardown does not
  know it and nothing tries again: it can keep billing until its TTL watchdog or the
  reaper stops it, and the bench's estimate counts it only up to the failed terminate.
  Check in RunPod that the pod is gone (terminate it by hand if not) and read its charge
  in RunPod's billing; bring both to the owner. M4's driver refuses such a record as
  `--fp8-smoke-refused` for the same reason as a volume's: its cost is known to be too
  low.
- `status`: recorded as answered. Step 7 of the migration spec lists `PROVISIONING`;
  whether another value fails the v2 closing check is still open for the owner.
- `cost`: positive and within `max_price_ratio` of `bench/prices.yaml`'s `l40s-x1`;
  otherwise the price guard refused the pod (`pod_refused`, `reason`
  `price_above_ratio` or `no_price`).
- `dataCenterId`: `US-TX-4` (the pin). Null at create is allowed: the pod's own
  `RUNPOD_DC_ID` is then read before any download. Another datacenter: the pod was
  refused (`misplaced`), with no automatic retry.
- No `pod_create_answer` at all: the run got no pod (it only waited for stock, about
  $0), so nothing was learned; it may be run again.

A pod refused before its engine started (any `pod_refused` event): the run records it
with its cost, and in M4 such an FP8 smoke run is not one of the two runs (M4 spec §3
step 3). Tell the owner before another RunPod pod is created: the next `bench plan` or
`bench run` of any RunPod spec exits 3 until each refused pod is named, after the owner
was told, with `--after-refused-pod <pod id>`. The run records that flag in its events.

Before each FP8 smoke run in M4 (M4 spec §3, stop rules): a refused run is not one of the
two runs, so its cost is not held out of M4's open cap ahead of time. Check first, on the
box, with the record of every smoke run not yet given to the driver, one record per run,
chosen by what the run's directory holds:
- a `refused-before-engine.json` there (the bench writes it only for a run whose pods were
  all refused before any engine started): give that file with `--fp8-smoke-refused`, and
  not the same run's `run-record.json` (the driver refuses that record for such a run, so
  the run is never counted as one of the two);
- otherwise: give the run's `run-record.json` (the bench writes it in the run's directory
  at the end of every run, a run the planner refused too) with `--fp8-smoke-record`.

The driver keeps each run given in `m4-start.json`, so a record is given once:

```sh
loom-m4-acceptance plan --phase 70b --before-fp8-smoke \
    [--fp8-smoke-record <run-record.json> ...] \
    [--fp8-smoke-refused <refused-before-engine.json> ...]
```

It passes (exit 0) only when fewer than two counted runs have run; after a pass, only when
the release on the box (`release.json`) differs from the commit the passed run was made on
(M4 spec §9 answer 21: one more counted run after a pass, only for a new 70B release); and
when M4-to-date (the serving pods since M4's start and every smoke run given, refused ones
too) + $1.25 x the counted runs not yet used is at most M4's cap ($52.50 since
2026-12-11, M4 spec §9 answer 23; $35 before). Exit 3: do not start the smoke; stop and
report to the owner. $1.25 is the smoke's cap and the cap is M4's (both M4 spec §3; the
driver reads it from `M4_CAP_USD`); the check adds no new number. Run the FP8 smoke from a clean checkout of the
box's release commit (the `release` in the box's `release.json`): the driver takes a
run's commit only from a record whose `git_dirty` is false, and a counted run whose
commit is not the release of the start it answered (or that has no clean commit) is
refused, with the next check, the 70B's C0 and `verdict`, until the owner decides.

The release on the box is read only from the acceptance directory's `release.json`; with
that file missing or unreadable the check exits 3 (a typed `--release` never stands in
for it). On exit 0 the driver adds the start it allowed (the release and the time) to its
list in `m4-start.json`, kept for good. Start the run right after it, and give that run's
record to the next check (or to the 70B's C0): until a record of a run that began after
the start is given, the next check, the 70B's C0 and `verdict` are refused. A run that
got no pod (it only waited for stock, or `bench plan` refused it) also writes its record;
give it too: it answers the start and is not counted. One check allows one run, counted
or not: the driver matches each run to the latest start before it, so a second run after
one check (with no check of its own), a run after a refused or no-pod run included, is
refused, whatever order the records are given in. Run the check again before each run. If the bench wrote no record at all, stop and go to the owner. Give each
run once by its record: a run already kept is never replaced by `--fp8-smoke` typing,
and a lower cost never replaces a kept one (refused, exit 3).
Never start an FP8 smoke run without this check, and give every run's record: the
driver's count of two runs, and the rule that a run after a pass needs a new release,
see only the runs whose records it was given.

A failed create whose pod the bench cannot find (`pod_create_unknown` in `events.jsonl`;
the create got no usable answer and the search by the pod's name failed or found no pod):
whether RunPod made a pod is not known, so the bench recorded $0 for it ("unknown pod:
RunPod's billing is the record"). Before the owner is told, check RunPod's pod list for a
pod of that name and RunPod's billing for its charge, and bring both. The next RunPod run
is refused until `--after-refused-pod <pod name>`. M4's driver refuses that run's records.

Smoke test result (redesigned smoke with the hard divergence prompts): pending. Smoke
28d301fa (2026-10-07, ASCII-only divergence prompts) passed every item; the byte-split bug
it could not see is fixed and covered offline since.

Earlier smoke test result (the vLLM-only smoke, 2026-10-06): passed on the second attempt, experiment `17d0cb33`, 1x L40S Secure in US-MO-1. `job_isolation ok` was recorded, the pod terminated, `bench reap --dry-run` was clean, and the DB spend ($0.1506 over both attempts) matched the balance drop ($0.1502). The first attempt failed because pods did not follow the 302 redirect on the client Python download (fixed in 0721077).
