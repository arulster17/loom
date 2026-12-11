# loom-poolmgr: the pool manager

One process next to the gateway that creates, bootstraps, health-checks, drains and
terminates serving pods, and writes `loom:pool:<model>` exactly as the gateway reads it
(docs/phase1-contracts.md §10). Spec: [docs/phase1-m2-spec.md](../../docs/phase1-m2-spec.md).
M2 built and proved it offline (fakes, and the local backend in compose); M4 runs it on
RunPod for the first time.

What it is configured by:

- `config/models.yaml`: what is served (GPU type and count, engine launch, price);
- `config/serving.yaml` (`loom_platform.serving.load_serving`): how (provider, spend cap,
  placement, network, lifecycle, health and capacity timings, per model replicas,
  `idle_stop_s`, `cold_start_estimate_s`, `engine_env`). The committed file is the compose
  default, `provider: local`; production's (`provider: runpod`) is deployed in M3.

## Run

```bash
docker compose up -d --build --wait               # the whole stack: poolmgr on the local backend
docker compose exec poolmgr loom-poolmgr status   # pools, pods, month-to-date spend
docker compose exec poolmgr loom-poolmgr warm qwen3-8b
```

Models start cold: the first request gets 503 `model_unavailable` with `Retry-After` and
wakes the model; the manager starts a pod and publishes `warming`, then `ready` (about 30
to 40 s locally: `LOOM_POOLMGR_LOCAL_COLD_START_S`, 20 s, plus the bootstrap). A model
without demand for its `idle_stop_s` (compose: `LOOM_POOLMGR_IDLE_STOP_S`, 600 s) is
drained back to cold. Demand is a wake key, a request in flight, or a change in
`loom:pool:<model>:last_request`, which the gateway stamps whenever it settles a request
for the model (not the usage stream: billing trims it too soon). A restarted manager
adopts running pods (RunPod; the local backend's pods die with the container): until a
model's pod is re-keyed and probed the model says `warming` with reason `adopting` and a
15 s `Retry-After`, never its cold-start estimate (docs/phase1-contracts.md §10, "Restart
gap"). An adoption has 120 s in all (3-4 s measured); a pod not adopted by then is failed
and replaced, and only then does the model say `cold`.

Outside compose: `uv run loom-poolmgr run` with `LOOM_ENV=dev`, `LOOM_DATABASE_URL`
(migrated with `uv run loom-migrate`) and `LOOM_REDIS_URL`. In dev without a CA, SSH key
or lease bucket it generates a CA and key in its state directory and keeps lease records
in memory.

**Single writer.** `run` takes the Postgres advisory lock `hashtext('loom-poolmgr')` and
exits 1 if another manager holds it. Never run poolsim (compose profile `poolsim`) against
the same Redis: both write the pool hashes.

**The image** (`Dockerfile`) installs `openssh-client` (bookworm's OpenSSH 9.2, amd64 and
arm64). With `provider: runpod` the manager bootstraps each pod over SSH: `OpenSshExec`
runs `ssh` (`bench/src/loom_bench/providers/runpod_ssh.py:136`). That is the only program
it starts besides its own Python. Its dev key comes from `cryptography`
(`manager.py:213`), not `ssh-keygen`. It runs as root, so ssh finds its passwd entry, and
accepts a key file of mode `0600` or `0400`. `tests/test_poolmgr_image_ssh.py` pins this.
It scans `loom_poolmgr` and the `loom_bench` and `loom_platform` modules it imports by name:
a new process start there fails it until the Dockerfile installs the program and the test
lists it. Its `ssh -G` option check runs the host's ssh (9.6 on CI), not the image's.

### The local backend (`provider: local`, compose, dev only)

Each "pod" is a subprocess pair inside the poolmgr container: the bench mock engine
(`python -m loom_bench.mock`) on a loopback port and a real `loom-podproxy` in front of
it, with the server certificate, token and allowlist the manager delivers (written as
files instead of over SSH). The create, health, drain, idle and pool-hash code is the
same as for RunPod; only `LocalServing` (the provider) and `LocalPodExec` (instead of
SSH) differ. In compose the proxies listen on all interfaces and are advertised at
`https://poolmgr:<port>` (`LOOM_POOLMGR_LOCAL_HOST`), their certificates signed by the
dev CA in `.dev/certs` (the one the gateway trusts), and admit only the compose subnet
(`LOOM_POOLMGR_ALLOW_CIDRS`). The pods die with the container; a restarted manager marks
their rows terminated and starts over.

A pod's directory (`$LOOM_POOLMGR_STATE_DIR/pods/<pod id>`) goes with the pod, but its
proxy's log does not: when the manager terminates a local pod (a drain, a replacement, or
its own shutdown), it stops the proxy, appends one last line of its own (`proxy stopped;
log archived by the manager`) and moves `proxy.log` to
`$LOOM_POOLMGR_STATE_DIR/pod-logs/<UTC time>Z-<pod id>-proxy.log` (mode 0600). On the box
that is `/var/lib/loom/poolmgr/pod-logs`, a host directory that outlives the container.
The newest 200 files within 256 MiB are kept. A log that cannot be moved keeps its pod
directory instead. Its shutdown stops all pods at once, inside compose's
`stop_grace_period` (60 s on the box). If it is killed first, the next manager, once it
holds its lock, archives the logs left behind with a different last line (`found at the
manager's start; the manager did not stop this proxy`): kept, not known to be complete.
Acceptance B20 reads these files (`docs/runbook-pod-ca.md`).

The engine's log goes the same way (M4 decision D2, 2026-12-09): `engine.log` moves to
`pod-logs/<UTC time>Z-<pod id>-engine.log` at the same moment, ended by `engine stopped;
log archived by the manager` (or `... did not stop this engine` for a leftover).
Retention is per kind: engine logs never push out proxy logs.

With `provider: runpod` the manager fetches a pod's files over SSH before it terminates a
pod it can still reach (a drain, a failure, an admin stop; never a pod RunPod already
lost): `/var/log/loom/engine.log`, the proxy's `/opt/loom/proxy-venv.log` and the pod
sampler's `podstats.jsonl` (below) and `sampler.log`, and, when `dmesg` can be read there,
its `NVRM` / `Xid` lines, into the same archive as
`<UTC time>Z-<pod id>-{engine,proxy,sampler,kernel}.log` and `-podstats.jsonl`, each ended by a
line saying the file was fetched while the pod ran on (so never known to be complete) and
how many bytes were kept (`loom_poolmgr.podlogs`: the engine log keeps its first 2 MiB
and last 30 MiB, the proxy log 1 and 15 MiB). The fetch is a task the tick never waits
for; it takes at most 60 s (`POD_LOGS_TIMEOUT_S`), and until it ends the pod's
termination waits. The M4 driver makes the same copies at the end of C9 and C12, named
`<UTC time>Z-<pod id>-m4-c9-...` and `-m4-c12-...`. Only regular files are read: a link,
FIFO or device where a log should be is refused (`loom-log-refused`, a problem in the
mark), and every read is bounded by `head -c` at its cap, so the output never depends on
what the engine uid put in its own directory.

**The pod sampler** (`scripts/pod_sampler.py`, M4 D2). serve_engine starts it next to
the engine, as `loomengine`, `nice -n 19` (and `ionice -c 3`), in its own session; it
exits when the engine does and never fails the start (`loom-sys sampler started <pid>` or
`loom-sys sampler none: <why>`; after the first token, `loom-sys sampler_alive yes` or
`no: ...`). Once a second it writes one JSON line to
`/var/log/loom/podstats/podstats.jsonl`: every line one long-running
`nvidia-smi --query-gpu=... -lms 1000` printed since the last (per GPU utilisation,
memory, temperature, power, SM and memory clocks, pstate, the clock event reasons
bitmask), the engine's `/metrics` (running and waiting requests, preemptions, KV cache
use, token counters, the latency and per-step histograms' sums and counts; with the
scrape's start and duration, from a thread of its own so a stalled HTTP side shows as a
long scrape, not a missing line), the engine cgroup's `cpu.stat` (`nr_throttled`,
`throttled_usec`), memory and pressure files, the host's pressure, `/proc/stat` CPU line
and load, each engine process's CPU ticks, state, threads, memory and major faults, the
threads that ran, waited or changed (`schedstat`: time on CPU and waiting to run), and
every 5 s the files written under the engine's home and /tmp (compile caches). Its first
lines also give the CPU quota and set, the GPUs' persistence mode and every `vllm:` metric
name. Each line also gives the sampler's own cost (`self`: its CPU so far, its ended
children's, its `nvidia-smi` loop's ticks; `slot`, `late_ms`, `took_ms`: its schedule, how
late it woke and how long the line took). Past 32 MiB the file becomes
`podstats.jsonl.1` (the older one dropped). Nothing is fsynced. It reads `/metrics` once
a second over loopback, which vLLM answers on its API server's event loop; what that
costs the engine is not measured.

**The traffic warm-up and compile probe** (`scripts/pod_warmup.py`; part 2 of the fix for
the C10 FAIL of 2026-12-10, where vLLM 0.30.0 stopped to compile sampling kernels the first
time a sampled request ran beside a greedy one). After the isolation checks, serve_engine
runs it twice as `loomengine`, straight to the engine on loopback, before the pod can be
ready. `warm` sends the sampled mix beside a running greedy stream (each item must be shown
to share the engine's batch with it), every logprobs class, and each other sampling field
the gateway lets through; then stage `traffic_warm`. `probe` sends rounds of customer-like
requests and must compile nothing: no file under the engine's home or `/tmp` new or changed
(but vLLM's `usage_stats.json`), no compiler process in the engine's session, no "during
inference" JIT monitor line; then stage `compile_probe`. It is never retried. A failure
fails the start (`loom-error compile after warm-up: ...`, `... could not show
co-scheduling: ...`, `... engine error: ...`). Its records go to
`/var/log/loom/warmup.jsonl` and its progress to `/var/log/loom/warmup.log` (root's files);
it never writes a prompt or a completion's text. The local backend's mock engine compiles
nothing: it reports both as `not measured: mock engine`, never as passed.

**The compile guard** (`scripts/pod_compile_guard.py`; part 3 of the same fix; measurement
only, it never fails the start). Started last, once the probe is clean, as `loomengine` at
nice 19, from the probe's own mark (files since just before the probe's first look, the
engine log from the probe's end). It writes a `sign` line to
`/var/log/loom/compile-guard/compile-guard.jsonl` for a new file under the engine's home or
`/tmp`, a compiler process in the engine's session, or a JIT monitor or Triton autotuning
line; it asks the engine nothing and never runs nvidia-smi (a running engine whose token
counter stays flat while every GPU is at 0% is read from the sampler's lines, by
`podlogs.compiles_after`). Its cost on the engine is not measured. The pod-log
fetch brings that file and `warmup.jsonl` back (`-compile-guard.jsonl`, `-warmup.jsonl`).
The pod sampler pauses on SIGUSR1 and resumes on SIGUSR2; its pid is in
`/var/log/loom/sampler.pid`.

## CLI

Admin commands act on the running manager's Postgres and Redis; `drain`, `stop`, `reset`,
`rekey` and `local-capacity` are queued on `loom:poolmgr:admin` and applied on its next tick.

| Command | Does |
|---|---|
| `loom-poolmgr run` | The service |
| `loom-poolmgr status` | Per model: pool state, reason, pods with state, age, price, lease; month-to-date spend against the cap. With the CA set: the trust bundle (`trust bundle: 2 CAs, rollover in progress` during a rollover) and, under each ready pod, its certificate's issuer, issue time and expiry |
| `loom-poolmgr warm <model>` | `request_wake` (pre-warm), as the gateway's 503 does |
| `loom-poolmgr drain <pod id>` | Drain and terminate one pod |
| `loom-poolmgr stop <model>` | Drain and terminate all of a model's pods; it stays `cold` (wakes still start it) |
| `loom-poolmgr reset <model>` | Clear `crash_loop` / `spend_cap` / `price_too_high` holds (and the crash-loop count) |
| `loom-poolmgr rekey [--model M]` | Re-issue every ready pod's server certificate now (all models, or one): the renewal path, run at once. Pods keep their tokens and stay in routing |
| `loom-poolmgr new-ca --out DIR` | A new pod CA, any environment, named `Loom pod CA <YYYY-MM-DD>` (UTC): `ca.crt`, `ca.key` and the manager's client certificate from it (`loom-poolmgr.crt`/`.key`, valid as long as the CA), keys 0600. Refuses to overwrite a CA. See [docs/runbook-pod-ca.md](../../docs/runbook-pod-ca.md) |
| `loom-poolmgr issue-ca --out DIR` | Dev only: a CA plus manager and gateway client certificates |
| `loom-poolmgr local-capacity off\|on` | Dev only, `provider: local` only: `off` makes every create fail for capacity (the acceptance's no-capacity switch) |

## Settings

`LOOM_*` (the platform's `PlatformSettings`, `LOOM_ENV`, `LOOM_DATABASE_URL`,
`LOOM_REDIS_URL`, `LOOM_MODELS_YAML`) plus:

| Variable | Default | What |
|---|---|---|
| `LOOM_POOLMGR_SERVING_YAML` | `LOOM_SERVING_YAML`, else `config/serving.yaml` | The serving config |
| `LOOM_POOLMGR_CA_CERT`, `LOOM_POOLMGR_CA_KEY` | none | The Loom pod CA: issues pod server certificates (SAN = pod id) |
| `LOOM_POOLMGR_CA_BUNDLE` | none (the signing CA alone) | M4-1: the trust bundle, one or more CA certificates (PEM): the CAs the manager trusts for pods and sends as each pod's `ca.crt`. Must hold the signing CA and only CA certificates (else the manager exits 2); an expired CA is a warning. On the box `loom-deploy` renders it from `pod-ca` + `pod-ca-next` ([docs/runbook-pod-ca.md](../../docs/runbook-pod-ca.md)) |
| `LOOM_POOLMGR_CLIENT_CERT`, `LOOM_POOLMGR_CLIENT_KEY` | none | The manager's client certificate (signed by that CA), for health checks and probes |
| `LOOM_POOLMGR_SSH_KEY` | none | The private key serving pods authorize (`<key>.pub` next to it) |
| `LOOM_POOLMGR_LEASE_BUCKET` | none | S3 bucket of the lease records (`serving/leases/<pod id>`), read by the reaper's serving rule |
| `LOOM_POOLMGR_PROXY_BUNDLE` | none | The `loom-podproxy-bundle` tarball; its sha256 must match `config/serving-artifacts.lock` |
| `LOOM_POOLMGR_METRICS_PORT` | 9102 | Prometheus (0 = none); served once the lock is held and adoption is done |
| `LOOM_POOLMGR_STATE_DIR` | dev: a temporary directory | known_hosts per pod (must survive a restart), and in dev a generated SSH key and CA |
| `LOOM_POOLMGR_LOCAL_COLD_START_S` | 20 | `provider: local`: seconds before a local pod is `RUNNING` |
| `LOOM_POOLMGR_LOCAL_HOST` | `127.0.0.1` | `provider: local`: where the gateway reaches the local pods |
| `LOOM_POOLMGR_ALLOW_CIDRS` | empty | Dev and `provider: local` only: CIDRs added to the local pods' allowlist |
| `LOOM_POOLMGR_IDLE_STOP_S` | unset | Dev only: replaces every model's `idle_stop_s` |
| `LOOM_POOLMGR_MOCK_BACKEND` | unset | Outside dev: `true` permits `provider: local` (not `runpod`) and private (RFC 1918) `LOOM_POOLMGR_ALLOW_CIDRS`, and lifts the SSH key, lease bucket and proxy bundle requirements; the CA and client certificate stay required. Warns at start; exports `loom_poolmgr_mock_backend 1`. M4 removes it |
| `LOOM_POOLMGR_GATEWAY_CERT_DIR` | none | Where the manager writes the gateway's client certificate (`loom-gateway.pem`: key and certificate, mode 0400, renamed into place): at start unless the file holds a current one (loads, issued by this CA, 6 days or more left), then every 24 h; 7-day validity |
| `RUNPOD_API_KEY` | none | `provider: runpod`: the serving account's key |

Outside `LOOM_ENV=dev` it refuses to start without the CA, the client certificate, the
SSH key, the lease bucket, the proxy bundle, the state directory and a non-empty
`gateway_egress_cidrs`; it refuses `provider: local|fake` and the dev-only variables
(`LOOM_POOLMGR_MOCK_BACKEND` lifts the provider, SSH key, lease bucket, bundle and
private-`ALLOW_CIDRS` rules, below).
With `provider: runpod` the proxy bundle and the lease bucket are required in dev too
(the placeholders are for `local` only, so no paid pod is bootstrapped with them). It
also refuses to start when the CA expires within `server_cert_renew_before_s`, and logs
an error (without re-keying) if the CA gets that close while it runs. Local pods have no
price: no price check and nothing accrues to the month's spend.

Metrics: `loom_poolmgr_pods{model,state}`, `loom_poolmgr_cold_start_seconds{model,stage}`,
`loom_poolmgr_creates_total{model,result}`, `loom_poolmgr_replacements_total{model,why}`,
`loom_poolmgr_lease_renewals_total{result}`, `loom_poolmgr_spend_month_micros`,
`loom_poolmgr_spend_cap_micros`, `loom_poolmgr_reconcile_seconds`,
`loom_poolmgr_orphans_terminated_total`, and from M3:

- `loom_poolmgr_ca_expiry_seconds`: seconds until the pod CA's `notAfter`, set at start and
  each tick (alarm P3 below 30 days; the refusal at `server_cert_renew_before_s` stays);
- `loom_poolmgr_pool_reason{model,reason}`: 1 for each model's current pool `reason`
  (`crash_loop`, `spend_cap`, `price_too_high`, `not_configured`, `no_capacity`), 0 for the
  others, rewritten each tick (alarm P2b reads `spend_cap`);
- `loom_poolmgr_mock_backend`: 1 with `LOOM_POOLMGR_MOCK_BACKEND`, else 0.

and from M4 `loom_poolmgr_adoption_seconds{model,result}` (`ok`, `failed`): one pod's
adoption by a restarted manager, also logged as `adopted pod <id> (<model>) in <s> s`.

Every `creates_total{model,result}` and `pool_reason{model,reason}` series of the models the
manager serves exists at 0 from start, so the alarms never see a missing series.

## A bootstrap that hangs

`bootstrap_timeout_s` runs from the create (the row's `created_at`). `serve_engine` gets
what is left of it when the manager renders it (after SSH, the lease and
`serve_bootstrap`), less 120 s (`ENGINE_SCRIPT_MARGIN_S` in `bootstrap.py`), as its own
deadline `START_TIMEOUT_S`, so a start that hangs fails on the pod, with its log tail,
before the manager's deadline ends it with none. The script counts from when it starts on
the pod, so the margin covers a launch call that hangs to its 60 s SSH timeout and is
retried, the script's overrun past its deadline (up to 15 s) and the poll that sees it
exit. A failure the script reported and the manager read after its deadline anyway (a
slower poll) still keeps its reason and log. With 120 s or less left before
`serve_engine`, the bootstrap fails (`BootstrapTimeout`) without starting it. On the pod
(bench smoke bb8c6d53 hung silently before its engine started; PR #62 gives the bench's
`start_engine` the same guards):

- each `nvidia-smi` call (the host facts, first) must answer within 120 s
  (`SMI_TIMEOUT_S`): `nvidia-smi … did not answer within 120s: the GPU or its driver is
  hung`, or `nvidia-smi … failed` with its stderr;
- the weight download is stalled when the weights cache grew by under 64 MiB in 120 s
  (`WEIGHTS_MIN_PROGRESS_BYTES`, `WEIGHTS_STALL_S` in `bootstrap.py`, the bench's
  numbers): bytes written (`du -sb`) or allocated (`du -sB1`), whichever grew more; log
  lines do not count. A trickle is a stall: bench smoke run 3 (2026-12-04) sat on stuck
  connections that delivered 656 B/s, which the old any-growth check took for progress.
  A stalled download's process group is killed, its partial `*.incomplete` files are
  removed (huggingface_hub resumes none after a kill), and it starts again on fresh
  connections, up to 3 times (`WEIGHTS_RESTARTS`). An attempt that exits non-zero is
  restarted too, after a 10 s pause (`loom: weight download failed (exit 1); restart 1
  of 3`), unless its error is lasting (HTTP 401, 403 or 404, or no huggingface_hub: the
  download exits 3 and the start fails at once). Attempts alternate the xet transport
  and the plain HTTP path (`HF_HUB_DISABLE_XET=1`), and hf_xet reads with a 30 s timeout
  (`HF_XET_CLIENT_READ_TIMEOUT=30s`; its default, 300 s, outlasts the stall window), so
  each transport retries a dead connection itself first. `weights.log` gets a line per
  stall (`loom: weight download stalled: <bytes> bytes in <s>s (<rate> B/s), <bytes>
  bytes in the weights cache; restart 1 of 3`) and, from each attempt, the
  huggingface_hub and hf_xet versions and hf_xet's read timeout. Still stalled after the
  third restart: `weight download stalled: under 67108864 bytes in 120s after 3
  restarts`. A download that keeps landing 64 MiB every 120 s (a 70B shard
  at any healthy speed) is never stalled. It can still be too slow: at the end of each
  120 s window of an attempt from its second on (so a slow start is never judged alone),
  when the bytes left of the row's `hf.size_bytes` (`WEIGHTS_EXPECTED_BYTES`) need more
  than 5/4 of the time to the start's deadline less 60 s (`WEIGHTS_ENGINE_ALLOWANCE_S`,
  kept for the engine) at the larger of the last window's and the attempt's rate, the
  download is restarted once on the other transport (one of the 3), then fails the start
  (`weight download too slow: <rate> B/s, needs <rate> B/s …; <bytes> of <bytes> bytes
  done; after a too-slow restart`). With under 120 s to the deadline less 60 s it fails
  at once (`…; too late for a restart`). A window in which the cache shrank gives no
  verdict. A ~6 MB/s host (EU-NL-1, 2026-12-04) fails M4's 70B about 8 min into
  `serve_engine` instead of at its deadline. The deadline's error gives the bytes and the
  rate too (`weight download not done within the start's Ns: <bytes> of <bytes> bytes
  done, <rate> B/s over the last <s>s`);
- the engine: no new `engine.log` output for `bootstrap_stall_s` (`engine stalled …`), not
  healthy by the deadline, or a first completion with no answer within
  `bootstrap_stall_s`.

The row's `failure` reads `bootstrap: EngineStartFailed: serve_engine exited 1: <reason>;
log: <the log tail's end>` (500 characters, the reason first), and the manager logs the
whole stderr tail at ERROR (`pod <id> (<model>) serve_engine stderr:`). It is a bootstrap
failure like any other: the pod is terminated and counted toward
`max_replacements_per_hour` (`crash_loop` past it), and a replacement needs demand and
passes the spend guard. With M4's settings (1200 s), a download that stops at its first
byte, on a pod whose `serve_engine` starts 300 s after the create (SSH, the lease and
`serve_bootstrap` together), fails after its 3 restarts, about 800 s after the create
(4 stall windows of 120 s), instead of at 1200 s with no log; time spent before
`serve_engine` moves that later one for one. Steps
the script does not bound (the isolation checks after the first token), and a start still
running at the manager's deadline (SSH slower than the margin: two hung launch calls),
still end at `bootstrap_timeout_s` as `BootstrapTimeout`.

## The mock backend outside dev (M3)

The M3 box has no GPUs: it runs `provider: local` (the bench mock behind `loom-podproxy`,
as in compose) with `LOOM_ENV` unset, so every production check stays on, and
`LOOM_POOLMGR_MOCK_BACKEND=true` to allow what dev-only rules would refuse. The flag is
refused with `provider: runpod`. Its serving file is `deploy/serving.m3.yaml` (the serving
mode `m3`; M4's modes `m4-8b` and `m4-70b` run provider runpod without the flag,
`docs/runbook-platform.md` §13). The manager
still requires the CA, its client certificate and `LOOM_POOLMGR_STATE_DIR`.

## Certificates

- **Pod server certificates** (`server_cert_days`) are renewed near expiry over SSH and
  re-issued at once by `rekey`. Each delivery (bootstrap, renewal, `rekey`, adoption) also
  sends the pod's `ca.crt`: the trust bundle (`LOOM_POOLMGR_CA_BUNDLE`), else the signing
  CA. `loom-poolmgr status` shows, under each ready pod, who issued the certificate its
  proxy presents, when, and whether that is the manager's CA (it connects with
  the manager's client certificate, so run it where `LOOM_POOLMGR_CLIENT_CERT`/`_KEY` and
  `LOOM_POOLMGR_CA_CERT` are set and the pods are reachable).
- **The gateway's client certificate** (`clientAuth`, 7 days) is written to
  `LOOM_POOLMGR_GATEWAY_CERT_DIR/loom-gateway.pem`: at start unless the file already holds
  a current one (key and certificate load together, signed by the CA in use, 6 days or more
  left), then every 24 h by the manager's clock. The file is written under a temporary name
  with mode 0400, owned by the directory's owner (so the gateway's uid can read it), and
  renamed into place. A failed write is logged and retried on the next tick; at start it
  stops the manager. The gateway reloads it, and `LOOM_POD_CA_CERT`, every
  `LOOM_GATEWAY_CERT_CHECK_S` (default 60 s).
- **A new CA** is a runbook: [docs/runbook-pod-ca.md](../../docs/runbook-pod-ca.md).

## Tests and acceptance

- `uv run pytest -q -n auto services/poolmgr/tests` (Linux: the gateway loop tests import
  the gateway, which needs `fcntl`; Postgres and Redis must be reachable). They run the
  manager against `FakeRunpod` plus `FakeServingExec` and a fake clock, with real
  `loom-podproxy` processes in front of the mock engine.
- `uv run loom-m2-acceptance --json /tmp/m2.json` against the compose stack: cold start
  and wake, an engine killed mid-stream and the pod replaced, no capacity, the spend cap,
  and an idle stop (about 20 minutes, most of it the 600 s idle wait).
  `uv run loom-m1-acceptance` drives the same stack with the manager in the loop.

## What M4 must check on a real pod

M2 never touched RunPod. The serve scripts were written against the bench's `pod_start.sh`
and `start_engine.sh` and the pinned image (`vllm/vllm-openai:v0.30.0` by digest in
`config/models.yaml`), but these can only be verified on a pod, in M4's smoke, before any
serving:

1. **Proxy venv install.** The image's `python3` can run `python3 -m venv --without-pip
   /opt/loom/proxy-venv` (the `venv` module and `ensurepip`-less venvs present) and
   `python3 -m pip --python /opt/loom/proxy-venv/bin/python install --no-index
   --find-links` from the shipped bundle; the bundle's wheels match the image's Python
   version and platform; `loom-podproxy --help` runs from the venv. **Two different
   `python3`s:** `serve_bootstrap` runs over SSH and finds `python3` on sshd's session
   `PATH`, while `serve_engine` resolves it on PID 1's `PATH` (the image's environment,
   which may put a venv first). Check both on the pinned image: which interpreter each
   finds, that the bootstrap one has `venv` and `pip`, and that they agree or the
   difference is harmless.
2. **Users and isolation.** `useradd` exists and uids for `loomproxy` / `loomengine` are
   free; `/etc/loom/proxy/*` is 0600 `loomproxy` in `/etc/loom/proxy` (0700
   `loomproxy`); the parents `/etc/loom` (0711) and `/opt/loom` (0755, the venv and the
   weights) are root's and passable by both uids (`serve_bootstrap` sets them on every
   run: under its `umask 077` a plain `mkdir` left them 0700 and failed the M4 8B
   bootstrap on 2026-12-05; `test_poolmgr_scripts_pod_root.py`, CI job `pod-scripts`,
   now runs both scripts as root with the real uids); `serve_engine`'s check that
   `loomengine` cannot read `/etc/loom/proxy/*` or `/proc/1/environ` passes (it prints
   `loom-sys engine_isolation ok`); the engine runs as `loomengine` bound to
   `127.0.0.1:8000` with `HF_HUB_OFFLINE=1` after the download. Its cwd is its home,
   `/var/lib/loom/engine-home` (0700 `loomengine`), entered with `env -C` (coreutils
   8.28+) after `setpriv` has dropped root; root's own steps, the weights step's Python
   included, run from `/`, never from a directory `loomengine` can write.
3. **Ports.** RunPod maps `8443/tcp` publicly (`public_port(pod, 8443)`, read from the
   pod's `runtime.ports` on `GET /v2/pods/{id}`, since listings carry no ports) next to
   `22/tcp`, on the same IP (a ready pod's read can lack a usable 22/tcp for a while, as
   in smoke 57733138: if adoption's read of a RUNNING pod has no endpoints, adoption uses
   the row's stored address and proves it by the re-key; a pod that is not RUNNING still
   fails adoption; docs/runpod-v2-migration-spec.md D4 "Runtime gaps");
   the proxy's allowlist (`gateway_egress_cidrs`) sees the control plane's egress IP as
   the source address (no NAT in between); the gateway and the manager reach
   `https://<ip>:<mapped 8443>` with `server_name` = the pod id.
4. **Watchdog and lease.** `serve_start.sh` as the start command: sshd starts key-only
   with only `LOOM_SSH_PUBKEY` authorized; `/run/loom/lease` renewals move the deadline;
   the pod terminates itself at the lease (pod-scoped `RUNPOD_API_KEY`), and on a setup
   failure.
5. **Metrics fields.** The vLLM `/metrics` names the health and drain rules read
   (`vllm:num_requests_running`, `vllm:generation_tokens_total`) exist under these names
   in the pinned version, through the proxy; `nvidia-smi` fields `serve_engine` records
   (GPU name, driver, CUDA version) parse.
6. **SIGHUP on the pod.** A certificate renewal over SSH reaches the running proxy
   (`loom-proxy reloaded <pid>`) while a stream stays open.
7. **RunPod v2 create.** `POST /v2/pods` accepts the serving pod's body (201, not a 400 or
   422: ports `22/tcp` and `8443/tcp`, `gpu.minCudaVersion`, `dataCenterIds`), and the
   answer has a positive `cost`, the requested `gpu.id`, `gpu.count` and `cloud`, and a
   US `dataCenterId`. On the first 2x H100 pod, whether `cost` is per pod or per GPU
   ([runpod-v2-migration-spec.md](../../docs/runpod-v2-migration-spec.md), D10).
