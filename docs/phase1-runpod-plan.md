# Phase 1 on RunPod: serving plan (draft for approval)

Status: draft, 2026-10-11. Nothing here is built, deployed or paid for. Phase 1 stays
paused until the user accepts Phase 0 ([PLAN.md](PLAN.md)); this plan is what Phase 1
builds once it resumes.

The user decided on 2026-10-11 that the Phase 1 MVP serves from RunPod and AWS stays the
second cloud ([PLAN.md](PLAN.md), "Pricing and Phase 1 serving cloud"). The build brief
(§8) assumed AWS first: EKS, a Helm chart, one Deployment per model per cloud, KEDA,
retry on the other cloud. This document says how Phase 1 works on RunPod instead, what
that costs, which of the brief's security requirements (§12) it meets differently, and
what needs a decision from the user.

Already decided and not reopened here: FastAPI + uvloop gateway, the PLAN.md ledger
draft, Stripe test mode with a user-created account (local stub until keys exist), and
the prices in `config/models.yaml` (`qwen3-8b` BF16 $0.077 / $0.368 per 1M input /
output on 1x L40S; `llama-3.3-70b-instruct-fp8` $0.571 / $0.797 on 2x H100 SXM, TP=2,
RunPod only).

## 1. The plan in brief

- **Control plane on AWS** (`us-east-1`): one small EC2 instance runs the gateway,
  billing worker, web app, Redis, Prometheus and Grafana under Docker Compose, behind
  Caddy for TLS; Postgres is a small RDS instance. About $69 a month (M3 spec §14, recounted 2026-12-02; this plan's first estimate was $50).
- **GPU replicas on RunPod Secure Cloud on-demand pods**, one pod per replica, created
  and replaced by a **pool manager** that runs next to the gateway and reuses the bench
  RunPod provider (API client, pod creation, SSH bootstrap, engine start, watchdog,
  reaper).
- **The gateway reaches pods over the internet with mutual TLS.** RunPod pods cannot
  join an AWS private network, so each pod runs a small TLS proxy on one exposed TCP
  port that accepts only the gateway's client certificate (from Loom's own CA) and
  forwards to vLLM on `127.0.0.1`. The engine is never reachable directly, and RunPod's
  public HTTP proxy is not used.
- **No autoscaling in the MVP.** Each model has a fixed replica count (1 to start).
  Cold starts measured on RunPod are 2.7 to 7 minutes for the 8B and an estimated 5 to
  13.5 minutes for the 70B FP8, too slow to scale on demand per request.
- **Always-on costs real money:** $804 a month for the 8B, $5,851 for the 70B FP8, $6,655
  for both, at our measured hourly rates. At our prices, an always-on replica only
  breaks even when it is busy about 68% (8B) and 80% (70B) of the time. So the plan
  offers three availability modes and recommends starting with both models warmed on
  demand (scale to zero) until there are users (open question 1).
- **Weights** download from Hugging Face at the pinned revision onto the pod's container
  disk, as the bench does today. A network volume is the later option for faster warm
  starts and is measured before it is used.
- **Five milestones**, the first three free: local platform on the mock backend, the pool
  manager against a fake RunPod, the AWS control plane, a paid serving smoke (cap $52.50
  since 2026-12-11, the user's answer of that day; $35 from 2026-12-01, $20 before), and
  go-live in the chosen mode (cap $35 for the acceptance
  window).

## 2. What changes from the brief

| Brief (§5.3, §8.2, §8.4) | This plan | Why |
|---|---|---|
| EKS cluster with CPU and GPU node pools, shared Helm chart | Control plane on one EC2 instance with Docker Compose (Terraform); GPU replicas are RunPod pods driven by the pool manager | No GPU nodes on AWS today (P quota 0, one g6e.xlarge of G quota). An EKS control plane alone is $73 a month and adds nothing when GPUs are elsewhere. The Helm chart comes with AWS as the second cloud (Phase 2). |
| One Deployment per model per cloud | One pool per model on RunPod, `min_replicas` pods each | Same idea, run by the pool manager instead of Kubernetes |
| KEDA / HPA autoscaling on queue metrics | Fixed replica count per model; scale-out alert when the queue grows; optional warm-on-demand (scale to zero) | Cold starts of minutes, scarce 2x H100 stock, no traffic yet ([section 5](#5-replica-lifecycle)) |
| GPU pods on private networks, network policies + mTLS | Public pod IP, but only an mTLS proxy port and key-only SSH are exposed; engine on loopback | RunPod has no private link to AWS ([section 4](#4-gateway-to-pods-the-secure-path)) |
| Retry once on the other cloud if no tokens were streamed | Retry once on another replica of the same model, same rule | One cloud in the MVP. The 8B can get an AWS g6e.xlarge fallback pool in Phase 2. |
| Weights on a persistent volume / object storage | Hugging Face download to container disk per pod; network volume later | Measured download times are small next to the engine start ([section 6](#6-weights)) |
| Postgres on RDS, Redis | Same: RDS PostgreSQL; Redis on the control-plane instance (AOF on) | ElastiCache would double the Redis cost for a single small node |
| Secrets in AWS Secrets Manager | Same for the control plane; pods hold only what RunPod injects and a per-pod TLS key | [Section 10](#10-security-deltas-against-12) |
| Deploy to AWS: both models live, Stripe test mode | Control plane on AWS, both models live on RunPod, Stripe test mode | The 2026-10-11 decision |

## 3. Where things run

```
clients (SDK, curl, browser)
        |  HTTPS (Caddy, Let's Encrypt)
        v
AWS us-east-1, one EC2 instance (t4g.medium) ----------------------------+
|  Caddy -> web (Next.js) / gateway (FastAPI) / Grafana (admin only)      |
|  billing worker, pool manager, Redis (AOF), Prometheus                  |
+--------------------------------------------------------------------------+
        |  TLS (rds.force_ssl)              |  mTLS over the internet, HTTP/1.1
        v                                   |  keep-alive, pooled connections
RDS PostgreSQL (db.t4g.micro)               v
                               RunPod Secure Cloud pods (US datacenters)
                               +---------------------------------------+
                               | pod proxy :8443 (mTLS, IP allowlist)   |
                               |   -> vLLM on 127.0.0.1:8000            |
                               | sshd (key-only; bootstrap, lease)      |
                               | lease watchdog (self-terminate)        |
                               +---------------------------------------+
```

| Component | Where | Monthly cost (us-east-1 list prices, check at apply time) |
|---|---|---|
| Gateway, billing worker, web app, pool manager, Redis, Prometheus, Grafana, Caddy | One EC2 `t4g.medium` (2 vCPU, 4 GiB, Graviton), Docker Compose, 30 GB gp3 | $24.53 instance + $2.40 disk + $3.65 public IPv4 |
| Postgres | RDS PostgreSQL `db.t4g.micro`, single-AZ, 20 GB gp3, 7-day automated backups | $11.68 + $2.30 storage |
| Secrets (RunPod key, CA key, Stripe keys, Auth.js secret, SSH key) | AWS Secrets Manager, ~6 secrets | $2.40 |
| Logs, alarms, DNS zone, S3 (leases, backups) | CloudWatch, Route 53, S3 | ~$3 |
| **Total** | | **about $50** |

M3 spec §14 re-costs this with all its secrets, alarms, custom metrics and the health check: about $69 a month (recounted 2026-12-02; first about $63).

Choices and their trade-offs:

- **One instance, not a cluster.** It is a single point of failure: if it dies, the API
  is down until Terraform and Compose bring a new one up (about 15 minutes, plus the
  RDS data survives). Accepted for an MVP with no customers. Redis keeps an append-only
  file on the instance's disk, so a reboot loses at most a second of usage events; the
  ledger balance is reconciled from Postgres every minute anyway.
- **RDS rather than Postgres on the instance**: the ledger is money, and point-in-time
  recovery is worth $14 a month.
- **Upgrade path**: if memory use passes 75%, move to `t4g.large` (+$24.50). Phase 2
  moves the control plane onto the Helm chart when AWS GPUs arrive.
- **Rejected**: the control plane on RunPod CPU pods (no managed Postgres, no secret
  store, the shared account); Vercel or Fly.io for the web app (new accounts, and the
  database would need a public endpoint).
- **Data transfer is a real cost**: AWS bills $0.09 per GB out to the internet. A
  streamed chat chunk is about 200 bytes per output token, so streaming costs about
  $0.018 per 1M output tokens, 4.9% of the 8B output price and 2.3% of the 70B's. Phase
  0's cost model leaves this out; the Phase 1 cost per 1M served includes it. RunPod's
  pricing lists no data-transfer fees (to verify in M4).

## 4. Gateway to pods: the secure path

RunPod offers two ways in to a pod: its HTTP proxy (`https://<pod id>-<port>.proxy.runpod.net`)
and exposed TCP ports on the pod's public IP (what the bench uses for SSH). Neither is
private.

| Option | Auth | TLS | Problems | Verdict |
|---|---|---|---|---|
| RunPod HTTP proxy + bearer token | Shared token only; anyone who learns the URL can try it | Ends at RunPod's edge, plain HTTP inside RunPod | Public URL; RunPod documents a ~100 s connection timeout on the proxy (to verify), which long non-streamed 70B requests can exceed | Rejected |
| TCP port straight to vLLM with `--api-key` | Bearer token | None | Prompts in clear text over the internet; the key on vLLM's command line is world-readable in the pod (`/proc/<pid>/cmdline`) and changes the benchmarked launch | Rejected |
| **TCP port to an in-pod mTLS proxy** | Client certificate from Loom's CA, plus source-IP allowlist | Ours, end to end, TLS 1.3 | One more process in the pod; Loom runs a small CA | **Chosen** |
| RunPod private networking between pods, gateway on RunPod | Network isolation | Optional | Does not reach AWS; would move Postgres and secrets onto RunPod | Rejected |

How it works:

1. **CA.** A private CA whose key lives in Secrets Manager, readable only by the
   control-plane instance role. The pool manager issues each new pod a server
   certificate (subject alternative name = the pod id, 7-day validity) and the gateway a
   client certificate (7-day validity, rotated daily).
2. **Pod start.** The pod is created with port `8443/tcp` and `22/tcp` exposed. Its start
   command (based on the bench's `pod_start.sh`) arms the lease watchdog, starts sshd
   (key-only, root only, no forwarding) and fetches the proxy binary, a pinned
   single-binary reverse proxy (Caddy) checked against its sha256 as the bench checks its
   client Python today.
3. **Bootstrap over SSH.** The pool manager connects with its own key (from Secrets
   Manager; the account key is not authorized on serving pods) and, on SSH stdin as the
   bench sends presigned URLs, delivers the server key and certificate, the CA
   certificate and the gateway's egress IP. They land in a directory only the proxy user
   (a separate uid) can read; never in the pod environment, which anyone with the
   account API key can read, and never on a command line.
4. **Engine.** The same `start_engine.sh` path as the bench: weights at the pinned
   revision, engine offline (`HF_HUB_OFFLINE=1`), bound to `127.0.0.1:8000`, launched
   from the registry row with the benchmarked flags, so the served config hash is the
   Lab's (plus the one reporting flag in [section 9](#9-observability)).
5. **Proxy.** Listens on 8443, requires a client certificate signed by Loom's CA,
   rejects any source address other than the gateway's Elastic IP, forwards only `POST
   /v1/chat/completions`, `POST /v1/completions`, `GET /v1/models`, `GET /health` and
   `GET /metrics`, flushes every streamed chunk immediately, logs no request bodies.
6. **Gateway.** Connects to `<public ip>:<mapped port>` (read from the RunPod API's
   `runtime.ports` on `GET /v2/pods/{id}`, as `runpod_api.public_ssh` reads the SSH
   mapping; listings carry no ports), verifies the server certificate
   against the CA **and** that its name is the expected pod id, and keeps pooled
   HTTP/1.1 keep-alive connections (the proxy offers only `http/1.1`): one per concurrent
   request, kept 60 s idle, under the proxy's 75 s idle timeout (decided 2026-12-05 with
   the fix for streams, which until then opened a new connection each: contracts §9
   "Transport"). A request after a longer idle gap pays a new TCP connect and TLS
   handshake; `loom_gateway_upstream_connect_seconds` shows the cost.

The gateway also adds a random per-pod request token header that the proxy checks.
It costs nothing and keeps a mis-issued client certificate from being enough on its own.

What stays exposed: a TLS handshake on 8443 and an SSH banner on 22 at each pod's public
IP. Both refuse anyone without our keys; a flood on either can still degrade that pod
(the gateway then routes around it, [section 8](#8-failure-handling)).

**Latency.** A pod in a different region adds its network round trip to time to first
token. The bench's pods landed in Sweden, Iceland and Missouri. Serving pods are pinned
to US datacenters (`dataCenterIds`), which narrows stock (open question 7). The brief's
"p50 gateway overhead < 10 ms" is measured as time spent inside the gateway; the
gateway-to-pod round trip is reported next to it, not hidden in it. The gateway exports
the round trip as `loom_gateway_upstream_rtt_seconds{model, replica}` (the kernel's
minimum TCP RTT of the connection, Linux `TCP_INFO` min_rtt: a floor, no queueing) and
new-connection setup as `loom_gateway_upstream_connect_seconds{model, replica, phase}`
(`tcp`, `tls`); contracts §9 "Network timing". `tls` is wall time on the gateway's event
loop, so it also holds the loop's delay and the pod proxy's handshake work. Read the
relay check at low load (before the load window, or from the fastest `tls` samples, not
p50 under load): if `tls` minus RTT is still well above a few ms, the TCP peer may be a
RunPod relay rather than the pod, and the low-load `tls` time is the upper bound to
report. Neither has been measured on real pods yet (M4 does).

## 5. Replica lifecycle

### States

`creating` (RunPod create, waits out "no capacity" with the bench's backoff) ->
`bootstrapping` (SSH up, certificates in, weights, engine start) -> `ready` (health and a
one-token probe passed: in routing) -> `draining` (out of routing, in-flight streams
finish, at most 10 minutes) -> `terminated` (always terminate, never stop: a stopped pod
keeps billing for its disk).

The pool manager reconciles every 15 seconds: for each model, desired replicas (from
`config/serving.yaml` and the availability mode) against pods it owns. Pods are cattle:
a broken pod is replaced, not repaired.

### Health checks

| Check | How often | Unhealthy when | Action |
|---|---|---|---|
| Pod state (RunPod API, `pod_loss()` from the bench) | 30 s | `EXITED`, `ERROR`, `TERMINATED` or gone | Out of routing at once; replace |
| Proxy + engine `GET /health` | 10 s | 3 failures in a row (30 s) | Out of routing; replace if not back within 2 min |
| Engine progress (`/metrics`) | 10 s | requests running but no new tokens for 60 s | Out of routing; replace |
| Live traffic (gateway) | per request | 3 connect errors or 5xx in a row | Circuit open for 30 s, then one probe |
| Bootstrap | once | no first token within the stall limits the bench uses (`engine_stall_s` 600 s, ready timeout) | Terminate; create a new pod |

### Restarts and runaway spend

- A container restart (RunPod host maintenance, a crashed PID 1) loses the engine. The
  manager sees the health check fail and replaces the pod.
- **Lease watchdog instead of a fixed TTL.** Bench pods die at an absolute TTL; serving
  pods must run indefinitely, but must not bill forever if the control plane dies. Each
  pod starts with a lease 60 minutes ahead (`LOOM_LEASE_EPOCH` in its env); the manager
  renews it over SSH every 5 minutes. A pod whose lease has passed terminates itself
  with the pod-scoped key RunPod injects (the bench's watchdog code). So a dead control
  plane costs at most one hour of GPU time per pod: $1.10 for the 8B, $8.02 for the 70B
  (the 2026-10 accrual; $8.80 at the 2026-12-11 price, §11).
- **Reaper.** The scheduled RunPod reaper Lambda gets a serving rule: terminate a pod
  named `loom-serve-<model>-<created epoch>-<6 hex>` with `LOOM_MANAGED=true` when the
  manager has not written its lease record (`s3://<bucket>/serving/leases/<pod id>`) for
  2 hours. It covers a pod stuck before its container starts, which has no watchdog.
  The existing fail-closed rules (exact names, at most 10 per run, nothing deleted on a
  bad listing) stay.
- **Spend guard.** `config/serving.yaml` sets a monthly serving cap and a hard maximum of
  pods per model. The manager refuses to create a pod that would cross the cap, alerts
  at 50%, 80% and 100%, and refuses any pod whose API price is above `bench/prices.yaml`
  x 1.25 (the bench's `max_price_ratio`). It never terminates a healthy serving pod
  because of the cap; that is an admin action.

### Autoscaling: not in the MVP

| | Why not now | What instead |
|---|---|---|
| Scale out on queue depth | A new 8B replica takes 3 to 7 minutes and a 70B 5 to 13.5; 2x H100 SXM stock was "Low" whenever we looked; there is no traffic to scale for | Alert when `vllm:num_requests_waiting` stays above 0 for 5 minutes or a replica runs at its measured goodput (8B: 2.2 req/s on chat; 70B FP8: 2 req/s on 1k/1k); the admin raises the replica count |
| Scale to zero | Possible, as the warm-on-demand mode below | Per-model idle timeout, opt-in ([section 11](#11-what-it-costs)) |

Real autoscaling (KEDA on the Helm chart, warm pools) is Phase 3's.

### Cold starts we measured on RunPod

From `bench_cold_starts` in the results database (time from the create call to the first
token):

| Model and hardware | Measured | Parts |
|---|---|---|
| Qwen3-8B BF16, 1x L40S, engine image already on the host | 2.7 to 3.7 min (162-221 s, median 179 s, 9 pods) | pod + SSH 14-38 s, weights 20-110 s, engine start 80-150 s |
| Same, image not on the host | 4.1 to 7.0 min (245-421 s, median 353 s, 14 pods) | adds a 2 to 3.5 min image pull (vLLM image 8.7 GB compressed) |
| Llama 3.3 70B FP8, 2x H100 SXM, TP=2 | Not measured directly; estimated **5.1 to 7.5 min**, up to **13.5 min** on a slow host without the image | pod + SSH 15-36 s (images were cached on both H100 hosts), FP8 weights (72.7 GB) 156-277 s measured as warm restarts (9f0853d7, 9e5f7866), engine start 133-139 s |
| Llama 3.3 70B BF16 (reference, not served), same pod | 4.9 min (9e5f7866) and 16.5 min (9f0853d7) | weights 141 GB in 135 s and 826 s: download speed varies 6x between hosts |

These are what a customer would wait for the first request after scale-to-zero, and what
a replacement after pod loss takes.

## 6. Weights

| Option | Time per start (measured) | Running cost | Catch |
|---|---|---|---|
| **Hugging Face download to container disk** (bench today) | 8B (16.4 GB): 20-110 s. 70B FP8 (72.7 GB): 156-277 s | Container disk $0.10 per GB-month while the pod runs (120 GB: $0.016/h). GPU time while downloading: up to $0.04 per 8B start, $0.35-0.62 per 70B start | Hugging Face is a dependency for every new pod; an outage blocks replacements (running pods are unaffected) |
| RunPod network volume | Not measured | $0.07 per GB-month, billed always: 100 GB for both models is about $7 a month | Every pod is tied to the volume's datacenter, which then must stock both 1x L40S and 2x H100 SXM; read speed from it into vLLM unmeasured |
| Our own S3 mirror | Not measured | S3 egress $0.09/GB: $1.48 per 8B start, $6.54 per 70B start | The most expensive; Hugging Face is free |
| Weights baked into the image | The 8.7 GB vLLM image already takes 2-3.5 min to pull when uncached | Registry storage | A ~80 GB 70B image would pull slower than downloading the weights |

**Recommendation:** Hugging Face to container disk for the MVP. It is the tested path and
costs nothing when no pod runs. Both served checkpoints are ungated (`Qwen/Qwen3-8B` and
`RedHatAI/Llama-3.3-70B-Instruct-FP8-dynamic`), so **serving pods need no Hugging Face
token at all**. Revisit a network volume if warm-on-demand becomes the default mode:
first a small measured run (create a volume in a datacenter with both stocks, time a
cold start from it, delete it), as the runbook's volume rule requires.

## 7. Routing

- **Pool per model**, from `config/models.yaml`. Only `ready` replicas are candidates.
- **Least in-flight**: the gateway counts its own open requests per replica (exact with
  one gateway instance) and picks the fewest, breaking ties on `vllm:num_requests_waiting`
  scraped every 5 s. A replica at its measured goodput with requests waiting is skipped
  while another has room.
- **No replica ready**: 503 (see below). The gateway never queues requests itself.
- Prefix-cache-aware routing (same prefix, same replica) is Phase 3.

With one replica per model, routing is trivial; it is built for N because replacing a pod
briefly runs two.

## 8. Failure handling

The request lifecycle stays the brief's (§5.2): authenticate, reserve credits, route,
stream, settle, usage event. On RunPod:

| What fails | Client sees | Retry | Billing |
|---|---|---|---|
| No ready replica (pool empty, warming, all circuits open) | 503 `model_unavailable`, OpenAI-shaped, `Retry-After` (cold: the model's cold-start estimate; warming: what is left of it, at least 15 s; while a restarted manager adopts a running pod: 15 s, contracts §10 "Restart gap") | No | Reservation released; nothing billed |
| Connect error, TLS failure, timeout or 5xx **before the first byte** is sent to the client | Nothing, if the retry works | **Once**, on a different replica of the same model; with no other replica, 503 | Billed once, for the request that succeeded |
| Pod lost **mid-stream** | The stream ends with an OpenAI-shaped error chunk (`server_error`, `upstream_lost`) and `[DONE]` | Never: tokens were already sent | Prompt tokens plus the completion tokens received from the engine (contracts §9 "Stream reading") |
| Pod lost during a non-streamed request | 502 `upstream_lost` | Once if nothing was returned and it is still within the timeout budget | Nothing (the client got nothing) |
| Client disconnects | (gone) | No | The gateway closes the upstream connection, vLLM aborts the request; billed for tokens generated so far |
| 4xx from the engine (bad schema, context too long) | The engine's error, passed through | Never | Nothing |
| RunPod API down | Nothing while pods are healthy | | Replacements wait; alert |
| Hugging Face down | Nothing while pods are healthy | | New pods cannot start; alert |
| RunPod balance runs out | RunPod stops the pods: 503 for everything | | Prevented by open question 3 |

**Exact token counts on aborts.** The gateway asks vLLM for usage on every chunk
(`stream_options: {include_usage: true, continuous_usage_stats: true}`) and strips it
from what the client receives unless the client asked for usage. Then the token count for
a stream cut at any point is the engine's own, not an estimate, which is how "usage in
the DB matches engine-reported tokens exactly" holds for aborted streams too. M4 checks
that vLLM 0.30.0 honours it. The gateway reads the engine independently of the client
and bills every chunk it received, not only those the client read; a client that falls
more than 256 KiB behind is cut, which stops the engine (the user's M4 decision Q4,
contracts §9 "Stream reading"). What stays unbilled is only what the engine makes after
the gateway's last read, until it aborts (about one round trip and one step).

## 9. Observability

| Metric | Source | Notes |
|---|---|---|
| Requests/s, errors by code, gateway overhead p50/p99, gateway-to-pod RTT | Gateway (Prometheus client) | Overhead and RTT reported separately. RTT: `loom_gateway_upstream_rtt_seconds` (kernel min_rtt, a floor) and `loom_gateway_upstream_connect_seconds` (new connections, `tcp`/`tls`; `tls - rtt` at low load is the relay check) |
| TTFT, TPOT, end-to-end latency per model and replica | Gateway timings, and vLLM's `vllm:time_to_first_token_seconds` / `vllm:e2e_request_latency_seconds` histograms | Compared with the Lab's measured percentiles at the same load |
| Running and waiting requests, KV-cache use, preemptions, prefix-cache hit rate, prompt and generation token counters | vLLM `/metrics` through the proxy, scraped every 15 s | The same metrics the Lab records server-side |
| GPU utilisation and memory | RunPod API pod runtime (per-GPU utilisation, as the console shows) | No exporter in the pod; to verify the fields in M4 |
| Replica states, cold-start stages, pod hourly price | Pool manager | Stages named as the bench's (`pod_created` ... `first_token`) |
| **Cost per 1M tokens served** per model | (pod-hours x the pod's API `cost` + streaming egress) / tokens billed in `usage_events`, per hour and per day | Next to the Lab's prediction at SLO (8B: $0.1032 per 1M blended on chat; 70B FP8: $0.546 at 1k/1k). Their ratio is the **effective utilisation**, the number that says whether the prices hold |
| Token reconciliation | Hourly: sum of `usage_events` tokens against the vLLM counters' increase | Must match exactly; any gap alerts |
| RunPod spend | Pool manager accrual against the RunPod balance | Only exact with a RunPod account Loom does not share (open question 2) |

Logs are structured JSON, never prompts or completions. vLLM's own log stays on the pod
and is lost with it; M4 checks it holds no prompt text with the served flags. Grafana is
reachable only through Caddy with admin auth.

**Cached tokens.** The API must return `cached_tokens` in `usage` (§8.1). vLLM reports
them only with `--enable-prompt-tokens-details`, which changes the launch and so the
config hash, but not the outputs. The plan adds the flag and records the served config's
own hash; M4's load test confirms the latency matches the Lab's row. Billing is not
affected (cached input is priced as input).

## 10. Security deltas against §12

| §12 requirement | On RunPod | How it is closed | What remains |
|---|---|---|---|
| GPU pods on private networks, only the gateway reaches them, mTLS, no public inference endpoint | Pods have public IPs; no private link to AWS | Engine on loopback; only the mTLS proxy and key-only SSH are exposed; client certificate + IP allowlist + per-pod token; no RunPod HTTP proxy port | Ports answer a TLS handshake or an SSH banner to the internet |
| TLS everywhere | | Client to Caddy (Let's Encrypt), gateway to pods (mTLS, server identity pinned to the pod id), gateway to RDS (`rds.force_ssl`); Redis on loopback | SSH host keys are trusted on first use, as in the bench |
| Secrets only in Secrets Manager; least-privilege IAM | RunPod injects a pod-scoped `RUNPOD_API_KEY` into every pod; RunPod account keys cannot be limited to some pods; the account is shared with another project | Serving pods hold no Hugging Face token (ungated checkpoints) and no AWS credentials; the TLS key arrives over SSH into a file only the proxy user reads; the manager's RunPod key and the CA key in Secrets Manager, readable only by the instance role; a separate RunPod account for production (open question 2) | The pod-scoped key (the watchdog needs it) |
| Pin revisions and image digests; scan images; no `trust_remote_code` | | Already enforced by the registry; the proxy binary is pinned by sha256; add a scan of the pinned vLLM digest (Trivy or Grype) to CI | Upstream image contents |
| No prompt/completion logging | Engine and proxy logs on the pod | Proxy logs no bodies; M4 checks the engine log | RunPod's hosts see prompts in memory: RunPod is a subprocessor (open question 9) |
| Engine isolation (bench: engine runs as root, accepted for Phase 0) | | Run vLLM as a non-root user on serving pods, so an engine compromise cannot read the TLS key or the pod key (the PLAN.md follow-up, required before public signups) | |
| Rate limits, caps, atomic reservation, Stripe webhooks, org-scoped queries, cross-tenant tests, RLS, abuse controls, audit log | Unchanged: all in the gateway, billing worker and Postgres | As the brief says | |

## 11. What it costs

### Always on (24/7)

Measured hourly rates: RunPod's API price (`costPerHr` in v1, `cost` in v2) plus container disk, as accrued in the
real runs (1x L40S in 7a8237d0, 80 GB disk; 2x H100 SXM in 9f0853d7, 260 GB disk).

| | Per hour | Per day | Per month (730 h) |
|---|---|---|---|
| Qwen3-8B, 1x L40S | $1.10 | $26.42 | $803.70 |
| Llama 3.3 70B FP8, 2x H100 SXM | $8.02 | $192.37 | $5,851.40 |
| **Both models** | **$9.12** | **$218.80** | **$6,655.10** |
| Control plane on AWS | ~$0.094 | ~$2.25 | ~$69 (M3 spec §14; ~$68 since 2026-12-02, H1 without `up`) |

The 70B pod only needs about 120 GB of disk for the FP8 checkpoint (to $5,837 a month):
the disk is not where the money is.

The table above is the accrual measured in 2026-10 (9f0853d7, at the 2x H100 SXM's then
list price of $7.98/h). RunPod's API gave $8.78/h for that pod on 2026-12-11
(`bench/prices.yaml`). At that price the 70B costs $8.82/h with 260 GB of disk
(8.78 + 0.0356; $6,435.40 a month) or $8.80/h with 120 GB (8.78 + 0.0164; $6,421.40 a
month). The other 70B figures in this section (break-even, modes, warm-ups) are at the
2026-10 rate and are not recomputed here; the milestone rows below give both.

**When it pays for itself.** Prices are cost-plus 20% on the cost at SLO assuming the
replica is busy every second. At those prices:

| | Capacity per replica at SLO | Revenue when fully busy | Breaks even at | Tokens a month to break even |
|---|---|---|---|---|
| 8B (chat mix, ~74% input) | ~10.7M tokens/h (2.2 req/s) | ~$1.63/h | ~68% busy | ~5.3 billion |
| 70B FP8 (1k/1k mix) | ~14.7M tokens/h (2 req/s) | ~$10.04/h | ~80% busy | ~8.6 billion |

With no customers, an always-on replica is a pure cost.

### The three availability modes

| Mode | Base cost a month | First request after idle | Fits |
|---|---|---|---|
| **A. Warm on demand** (scale to zero, both models): a request to a cold model returns 503 with `Retry-After` and starts a pod; idle for 30 min, the pod is terminated; the admin can pre-warm | ~$0 + per-use | 8B 3-7 min, 70B 5-13.5 min | Private preview, demos, the M5 acceptance |
| **B. 8B always on, 70B on demand** | $804 | 8B instant; 70B 5-13.5 min | First invited users |
| **C. Both always on** | $6,655 | Instant | Paying traffic near the break-even rates above |
| (B or C on a schedule, e.g. 12 h on weekdays, 264 h) | 8B $291, 70B $2,116 | Instant inside the window | A known user base in one time zone |

**What a warm-up costs** in mode A: the cold start plus the idle timeout, billed at the
pod rate.

| | Cold start only | Each wake with a 30-min idle timeout |
|---|---|---|
| 8B | $0.05-0.13 | ~$0.60-0.68 |
| 70B FP8 | $0.68-1.80 | ~$4.70-5.80 |

Scale-to-zero is cheap for the 8B and costs about $5 per wake for the 70B. A stopped pod
kept as a warm spare is not an option: it keeps billing for its disk and RunPod can hand
its GPU to someone else in the meantime.

### Paid steps in the milestones

| Step | Estimate | Proposed cap |
|---|---|---|
| M4 serving smoke: 8B pod ~1.5 h, then 70B FP8 pod ~1.5 h | $1.65 + $12.02 = $13.67 (2026-10 rate); $1.65 + $13.20 = $14.85 at the 2026-12-11 price (70B 1.5 h at $8.80/h) | $52.50 since 2026-12-11 (the user's answer of that day: one number for the driver's cap and M4's total; [phase1-m4-spec.md](phase1-m4-spec.md) §6, §9 answer 21); before it $35 (was $20; the user raised it on 2026-12-01, $5 of it for the CA rollover check C19 on both models and the rest retry headroom; worst case $23.22 with the FP8 smoke) |
| M5 acceptance window: both models up ~3 h | $27.35 (2026-10 rate); about $29.69 at the 2026-12-11 price (3 h x ($1.1010 + $8.7964)/h; 8B $1.09 + 80 GB disk, 70B $8.78 + 120 GB disk), still under $35 | $35 |
| After M5 | the chosen mode, plus ~$69 a month for AWS (M3 spec §14) | the serving cap in `config/serving.yaml` |

## 12. Reused from the bench RunPod provider

| Bench piece | Reuse | Change |
|---|---|---|
| `runpod_api.RunpodApi` (REST + GraphQL, key redaction, no-capacity detection, terminate) | As is | |
| `RunpodProvider.pod_body`, naming, `_create` cleanup after an ambiguous create, capacity backoff, the `max_price_ratio` refusal | Pod creation for replicas | Prefix `loom-serve`; ports `22/tcp`, `8443/tcp`; no HF secret; `dataCenterIds` from `config/serving.yaml` |
| `pod_start.sh` (watchdog, sshd, `sleep infinity`) | Start command | Lease file instead of an absolute TTL; fetch and verify the proxy binary |
| `start_engine.sh` (pinned weights, offline engine on loopback, stall detection, isolation checks, GPU topology, NCCL env) | Engine start | No job user; the isolation check covers the proxy user; engine as non-root |
| `runpod_ssh` (`OpenSshExec`, key generation, detached scripts over stdin) | Bootstrap, certificate delivery, lease renewal | A long-lived manager key from Secrets Manager; `authorize_account_key` off |
| `pod_loss()` | Health loop | |
| `engines.py` argv rendering from the registry | Same served flags as the Lab, so the served config is traceable to its benchmark row | Adds `--enable-prompt-tokens-details` |
| `runpod_reaper_lambda.py` | Second backstop | A serving rule keyed on the S3 lease record |
| Mock backend, SSE client (`client/openai_stream.py`), load generator | M1 backend; gateway load test | |
| Test fakes (`bench/tests/runpod/fakes.py`: `FakeRunpod`, `FakePodExec`) | M2's offline tests of the manager | |
| Not reused | Presigned-URL jobs, the job user, eval jobs, the experiment budget guard (replaced by the serving spend guard) | |

`config/models.yaml` stays the source of truth for what is served and at what price.
Deployment knobs (availability mode, replica counts, idle timeouts, datacenters, the
monthly cap) go into a new `config/serving.yaml`, because the registry's `scaling` field
is part of every benchmark config hash and changing it there would move them.

## 13. Milestones and acceptance

Each milestone ends with a stop for the user's go-ahead before the next paid one.

**Order from 2026-11-30 ([PLAN.md](PLAN.md), "Remaining Phase 1 order"):** a free check
whether M4 can run against a gateway on the user's machine comes first. If it can, M4
runs before M3 Stage B; if not, the order stays M3 → M4 → M5. The site stays up after
M3 Stage B (no teardown). M4 and M5 have the user's standing approval within their caps
(CLAUDE.md, "Spending money: ask first").
The check's result: [m4-local-gateway-check.md](m4-local-gateway-check.md) (works with
changes). **The user chose M3 Stage B first (2026-12-01)**, so the order is M3 Stage B →
M4 → M5, with M4 run on the AWS box; the home variant is not built.

| # | What | Paid? | Acceptance (§8.4 item in brackets) |
|---|---|---|---|
| M1 | Platform locally on the mock: gateway, billing worker, web app, Postgres, Redis, mock backend behind a local mTLS pod proxy, all in `docker compose up` | No | Sign up, free $5, create key, chat in the playground, call with the OpenAI Python SDK, see usage and balance drop [deliverable 1]; mock backend [deliverable 2]; unit tests for pricing, ledger, rate limiter, key hashing, reserve/settle; integration test request to usage to ledger including an aborted stream; cross-tenant tests; load test reporting TTFT and tokens/s [deliverable 4]; SDK unchanged, revoked key fails within 5 s, documented worst-case overshoot under concurrent load, gateway p50 overhead < 10 ms [acceptance] |
| M2 | Pool manager offline: lifecycle, health checks, lease watchdog, reaper serving rule, spend guard, routing, retry and 503 rules | No | Against `FakeRunpod` and `FakePodExec`: create, bootstrap, ready, drain, replace; lease expiry terminates; reaper ignores bench pods and the other project's; pod killed mid-stream bills exactly the streamed tokens; retry happens only before the first byte; no replica gives 503 with `Retry-After` |
| M3 | AWS control plane: Terraform (`infra/aws/platform`: VPC, EC2, RDS, Secrets Manager, IAM, alarms), Compose deploy, domain and TLS, Stripe test webhooks; backend still the mock | ~$69/month from apply (spec §14) | M1's flow on the public URL; Stripe test checkout posts a ledger credit idempotently; revoked key within 5 s and p50 overhead < 10 ms re-measured on the deployed box [acceptance] |
| M4 | Serving smoke on RunPod: one 8B pod, then one 70B FP8 pod, through the real gateway | Cap $52.50 since 2026-12-11 (the user's answer of that day; M4 spec §9 answer 21); before it $35 (2026-12-01: $20 + $5 for C19 + retry headroom; plan about $25) | mTLS path works and refuses a request without our client certificate and from another IP; usage equals the engine's tokens exactly, including a client abort and a pod terminated mid-stream [acceptance]; cold start, gateway-to-pod RTT and GPU metrics recorded; load test through the gateway at the Lab's goodput reports TTFT and tokens/s within the Lab's intervals plus the RTT [deliverable 4]; engine log holds no prompt text; teardown verified |
| M5 | Go-live in the chosen mode (invite-only preview unless decided otherwise); zero-downtime pod CA rollover (M4-1 option B, `loom-poolmgr reload-pki`; user, 2026-12-06; [issue #80](https://github.com/arulster17/loom/issues/80)) | Cap $35 for the window, then the mode's cost | Both models live, Stripe test mode [deliverable 3]; dashboards show cost per 1M served next to the Lab prediction; the M4 checks pass again on both models, and the pod CA rollover (C19) with no failed request; a written acceptance note like `phase0-acceptance.md` |

**M4 spec (draft, 2026-12-01; the user's answers to its §9 applied the same day):**
[phase1-m4-spec.md](phase1-m4-spec.md): prerequisites, serving modes (the box rests in the
mock mode after M4), run sequence and stop rules, acceptance items C0-C19, the load test
against the Lab's rows, cost under the cap ($35 then, worst case $23.22, the FP8 smoke
included; $52.50 since 2026-12-11, its §6), the driver `loom-m4-acceptance` (not built), and the user's answers to its
questions.

**M2 status (2026-11-16; merged into `main` the same day, PR #8):** built on branch `phase1-m2-pool` to
[phase1-m2-spec.md](phase1-m2-spec.md): `services/poolmgr` (lifecycle, health rules,
leases and the pod watchdog, spend guard and alerts, restart and adoption), the reaper's
serving rule, the pod proxy's SIGHUP reload and pinned bundle (it, not Caddy, runs on
pods), `config/serving.yaml`, and a `local` backend so `docker compose up` runs the real
manager instead of poolsim. Proved against `FakeRunpod` and `FakeServingExec` with a fake
clock, with the gateway in the loop (items 20-22), and on the compose stack:
`loom-m1-acceptance` passes all items with the manager writing the pools, and
`loom-m2-acceptance` checks cold start, a pod killed mid-stream and replaced, no
capacity, the spend cap and an idle stop. Deltas from this plan: the per-replica circuit
breaker of §5 (3 errors in 30 s) is not built, the manager's health rules plus the
gateway's 10 s per-request penalty cover it; the tie-break on
`vllm:num_requests_waiting` (§7) is deferred to Phase 3, moot at one replica per model.
What M4 must check on a real pod is listed in `services/poolmgr/README.md`. CI's first run
of the M2 acceptance found the manager blind to requests on a ready model (billing trims
the usage stream before the manager reads it); the gateway now stamps
`loom:pool:<model>:last_request` in `settle.lua` instead (spec §11 "Fixed after CI").
The branch review found no M2 blockers; its M3 prerequisites are P1-P4 below. Before M3
started, the review follow-ups below due in M3 were fixed ([m3-review-fixes-spec.md](m3-review-fixes-spec.md); merged into `main`, PRs #12-#14).

**M3 status (2026-11-20): Stage A built and merged into `main`** on branch `phase1-m3` to
[phase1-m3-spec.md](phase1-m3-spec.md), approved by the user on 2026-11-18 with the
decisions of its §15. Stage A (free: code, tests, runbooks, Terraform up to `terraform
plan`) was built in four areas and merged into `phase1-m3` on 2026-11-19: Terraform
(`infra/aws/platform`, `infra/aws/state`); deploy tooling (`loom-deploy`,
`deploy/compose.prod.yml`, Caddy, the acceptance driver `loom-m3-acceptance`); Stripe test
mode (webhooks, `resolve`, migration 0012); and the pod PKI (CA expiry gauge, gateway
client-certificate rotation, `rekey`, `new-ca`). It is tested offline: Terraform under
`mock_provider`, the production stack run locally (A15), no AWS or Stripe calls. A28
(`terraform plan` with the user's read-only credentials, spec §5.5 and §13) passed on
2026-12-01 ([phase1-m3-acceptance.md](phase1-m3-acceptance.md)).
The final verification at the branch head passed (2a2c23e) and Stage A was merged into
`main` on 2026-11-20 (PR #15, merge commit eabdc7e, every CI job passing). Stage B
(`terraform apply`, DNS, deploy, the live acceptance B1-B26, teardown) has the user's yes
(2026-12-02) with its cap ($25 over a 14-day window; a $75 a month AWS budget). The spec's
estimate of the running cost is about $69 a month (its §14, recounted on 2026-12-02 after
the CloudWatch metrics trim; first about $63). Stage B ran by 2026-12-03: B7 and B20 were
partly (corrected 2026-12-05: each row names a check its pass rule needs that was not made,
and what closes it), and B7 still is; B20 passed on 2026-12-08 on release 24324b4 in mode
m3 (the rollover under load with both halves read over the whole window and both positive
controls found); B10-B19's m3-a, partly from 2026-12-05, passed on 2026-12-06 (P1a's,
P1b's and H2's ALARM mails arrived after the operator set each to ALARM with the user's
yes), and B4, partly from 2026-12-05, failed on 2026-12-06 (the RDS-managed master user
secret was readable by `loom-admin`) and passed the same day after its fix (PR #81, a
resource policy on that secret, applied with the user's yes; all 15 secrets refuse both of
the user's profiles, 30 of 30), so M4 spec §2's P1 ("B1-B26 passed") as written is not
met while B7 is partly. On 2026-12-07 the user changed P1 for B7 only: "why though. can
we continue dev assumign b7 behaves? i dont want to wait weeks for this" (P1 as amended:
the B1-B26 items must pass, except B7, which may stay partly; the scope, as the operator
told it back to the user the same day, and no wider: M4 may run before B7 passes; B7 stays
recorded as partly until the B7 session actually measures it; B20 is still required before
the paid M4 runs; if B7's measurement later shows a problem, it is fixed in billing, and
M4's results don't change; [PLAN.md](PLAN.md), Decisions, "P1 and B7 (2026-12-07)"). B7's
status and what closes it: its row in [phase1-m3-acceptance.md](phase1-m3-acceptance.md),
with no early pass. B20 passed on 2026-12-08 (release 24324b4, mode m3), so P1 as amended
by the user on 2026-12-07 is met (B7 stays partly, which that change allows); the next M4
session also still needs M4's other prerequisites and, since the 9cf1e8d session failed
C10 and C11, the rule for re-runs after a FAIL (CLAUDE.md, "Re-runs after a FAIL"). The
other Stage B items passed (B22 is keep: the site stays up with no teardown); the cost
check corrected §14 to about $68 a month; results are in
[phase1-m3-acceptance.md](phase1-m3-acceptance.md).
P1-P4 below are done in M3 (spec §5.3, §6.6, §7): P1 by the alarms
`loom-platform-p1a-serving-reaper-errors` and `loom-platform-p1b-serving-reaper-not-running`
and the reaper role's `s3:ListBucket` on the lease bucket (with `s3:GetObject` on `serving/leases/*` only); P2 by the alarms
`loom-platform-p2a-spend-cap-refusal` and `loom-platform-p2b-model-held-at-cap` (the second
reads the new gauge `loom_poolmgr_pool_reason`); P3 by the gauge
`loom_poolmgr_ca_expiry_seconds`, the alarm `loom-platform-p3-pod-ca-near-expiry` at 30 days
and `docs/runbook-pod-ca.md`; P4 by `loom-deploy`, which deploys the gateway before the
manager and refuses a manager newer than the gateway (also with `--only poolmgr`), and
the runbook. The CA rollover in M3 is not zero downtime: requests can fail for minutes
while the pool manager re-keys the pods. M4-1 (below, done) removes the trust failures.
What Stripe live mode needs on top of M3 is listed under "Live-mode prerequisites" below.

### Follow-ups from the M1 pre-merge review (2026-11-15)

A third review of the M1 code before it merged into `main` found no M1 blockers. These
must be fixed (each with a regression test) before the milestone named, because they
only matter once there is a public URL, real users or real money.

| # | Area | Defect | Fix direction | Before |
|---|---|---|---|---|
| R1 | gateway | After the stream deadline, `_pump` (`proxy.py`) writes the error chunk and the final send with no time bound; a client that stops reading blocks settle indefinitely while the reservation expires at 660 s, so delivered tokens go unbilled | Settle before the trailing writes, or bound them like `_send_shutdown` (1 s) **Fixed 2026-11-17** (branch `fix-m3-gateway`): a stream cut at the deadline settles (aborted, tokens forwarded) and releases before its trailing writes, which are bounded together at 1 s. | M3 |
| R2 | gateway | A `reserve` whose reply is lost (Redis socket timeout) answers 503 "nothing reserved", but the script can still run when Redis recovers and nothing releases it: a 3 s Redis stall can hold keys and orgs at their concurrency and balance limits for ~11 min | Best-effort, idempotent `release` on a Redis error from reserve; also answer a Postgres error in `load_from_postgres` with 503, not 500 **Fixed 2026-11-17** (branch `fix-m3-gateway`): a Redis error from reserve starts a background release (retried with backoff for the reservation grace) that also marks the request id done so a late reserve is refused, and a Postgres error while loading the balance answers 503 `balance_unavailable`. | M3 |
| R3 | gateway | A non-streaming request cut at the timeout bills $0, and the allowlist lets a client force maximum work (`n=16`, `max_tokens` 16,384, `ignore_eos`, `min_tokens`): free GPU time for a funded key | User decision: bill the reservation (or an elapsed-time estimate) on a non-stream timeout, or refuse `ignore_eos`/`min_tokens`/large `n × max_tokens` without streaming **Fixed 2026-11-17** (branch `fix-m3-gateway`): a non-streaming request cut at the timeout is billed an estimate (`LOOM_TIMEOUT_BILL_TOKENS_PER_S` tokens per second per sequence, clamped to the reservation) and the 502 carries the cost headers. | M3 |
| R4 | gateway | A non-streaming response whose settle is slow near the deadline is charged `ok` but answered 502; a retrying client pays twice | Do not turn a settled request into a 502 **Fixed 2026-11-17** (branch `fix-m3-gateway`): the deadline is switched off once the engine body is read, so a slow settle still answers 200. | M3 |
| R5 | billing | The `redis_behind` heal (`reconcile.py`) reads Redis `usage`, then INCRBYs: two workers reconciling at once both heal, leaving a permanent over-count (balance understated) | Compare-and-heal atomically in Lua, or one elected reconciler. **Fixed 2026-11-17** (branch `fix-m3-billing`): the heal is one Lua call that adds the missing amount only while the org's Redis `usage` is still below the Postgres total the run read, so racing reconcilers heal a drift once in total. | M3 |
| R6 | billing | The drift check, and so the heal, runs only when the whole usage stream is consumed, which under steady traffic is almost never; "heals within a minute" after Redis loss fails under load | Heal `redis_behind` without requiring `drained` (P ≤ U2 holds anyway); poll briefly instead of skipping for the other direction. **Fixed 2026-11-17** (branch `fix-m3-billing`): `redis_behind` is checked and healed every run, and `missing_in_postgres` waits up to `LOOM_RECONCILE_DRAIN_WAIT_S` (2 s) for the consumer before it is skipped for the minute. | M3 |
| R7 | billing | `loom_org_credit_total` / `loom_org_credit_version` (and the webhook lookups by `kind`+`org_id`+`external_ref`) scan every usage transaction of the org on each call (every loaded org, every minute) | Partial index on `ledger_transactions (org_id) WHERE kind <> 'usage'`, plus a credit rollup or a partial index on entries | M5 |
| R8 | billing / ops | Append-only and zero-sum triggers can be disabled or replaced by the table owner, and every service connects as the owner (superuser in compose) | Separate migrator/owner role from a runtime role with INSERT/SELECT and EXECUTE only; `production_problems` checks it; correct contracts §3. **Fixed 2026-11-17** (branch `fix-m3-billing`): migration 0011 grants the services' privileges (only `SELECT`/`INSERT` on the append-only tables) to a `NOLOGIN` group role whose member `loom_app`, created by `loom-migrate`, is what every compose service connects as, and outside dev each Python service exits 2 when its role is a superuser, owns a table, or uses the compose dev password. | M3 |
| R9 | billing | A non-UTF-8 stream field fails decoding before `process()`, never reaches the dead-letter path, and wedges the consumer (stream grows under `noeviction`) | Decode inside `process`, dead-letter on failure. **Fixed 2026-11-17** (branch `fix-m3-billing`): entries are decoded one by one in `process`, and one that is not UTF-8 is copied to the dead-letter stream with its bytes and `dead_reason`, acked, and passed over. | M3 |
| R10 | billing | Posted `usage_events` rows can still be updated (clearing `ledger_transaction_id` re-debits them); key spend usage is not healed after a Redis reload | Trigger forbidding changes once posted; heal key usage like org usage | M5 |
| R11 | web | The magic-link limit runs only in the app's server action; Auth.js's own `POST /api/auth/signin/nodemailer` sends mail unchecked (inbox flooding, SMTP quota) | Check the limit where Auth.js sends (`signIn` callback on `verificationRequest`, or a wrapped `sendVerificationRequest`). **Fixed 2026-11-17** (branch `fix-m3-web`): the limit is checked in a wrapped `sendVerificationRequest` of the Nodemailer provider, so the form and a direct `POST /api/auth/signin/nodemailer` share one per-email and per-IP budget, each send counted once (the action no longer counts). | M3 |
| R12 | web | Admin credit adjustments are keyed by a new audit id, so a resubmit or a second tab posts the credit again | A per-form token as the ledger idempotency key. **Fixed 2026-11-17** (branch `fix-m3-web`): the adjust-credits form carries a per-render UUID `form_token` and the posting is keyed `admin:adjust:<token>`, so a resubmit or a second tab posts one transaction and one audit row, and a token reused for another org or amount is refused. | M3 |
| R13 | web | Signing out through Auth.js's own endpoint skips revoking playground keys | Revoke in `events.signOut`. **Fixed 2026-11-17** (branch `fix-m3-web`): the adapter's `deleteSession` now returns the deleted session, so `events.signOut` knows the user and revokes their playground keys on every sign-out. | M3 |
| R14 | web | No upper bound on a key's spend limit (bigint overflow shows "Something went wrong") | Bound it. **Fixed 2026-11-17** (branch `fix-m3-web`): a spend limit above $1,000,000 (10^12 micros) is refused with a message naming the bound, by the API keys action and by the data layer. | M3 |
| R15 | tests / CI | The suite is flaky in CI: the same commit passed and failed `bench` 15 minutes apart (PR #1). `services/gateway/tests/test_gateway_api.py::test_503_pool_states` takes the first message on the shared `loom:pool:wake` channel, which a parallel test's wake can be; `bench/tests/runner/test_quality_e2e.py` (and earlier `test_stored_baseline.py`, partly fixed in 16292fa) expects a borderline cell to `pass` the gate on simulated noisy output, and some runs land just past the margin (`review`), after which the rest of the xdist group fails on its stored rows | Wait for the message naming this test's model; make the e2e quality fixtures deterministic (or give the pass cell a clear margin) so the outcome cannot flip; make dependent tests not cascade; then run CI repeatedly (e.g. 10x) to confirm no flakes remain. **Mostly fixed 2026-11-15** (PRs #5, #6): the mock's logprob jitter is keyed by content instead of arrival order, so the quality gate outcomes are deterministic (`test_h100_70b`'s FP8 cell moved to a clear pass margin); the wake tests wait for their own model's message; the podproxy and mock-server client-abort tests run the mock in real time so the request is still running when checked. Not done: the dependent tests in `test_quality_e2e` still cascade (moot while the outcome is deterministic), and CI was not run 10x. **Replaced 2026-11-16** by flake tooling instead of re-running CI: the PR job `flake-check` repeats the tests a PR adds or changes 20 times under CPU load and fails on mixed results; the weekly workflow `flake-hunt` runs the full suite 3 times in shuffled order and keeps the `flaky-tests` issue up to date. **Tightened 2026-12-05** (gate audit 2.13-2.15): flake-check fails, never warns, on any failed run, on a test that ran fewer than 20 times (a skip is not a run; a selected test no JUnit file holds ran 0 times), on fewer than 10 sessions' files, on a session at its time limit, and when no changed test in scope ran; the fix for a PR too big for the limit is more sessions or a split, never fewer runs. Timing benchmarks (marker `perf`) run alone, one measurement each. `services/poolmgr/tests/test_poolmgr_mgr_capacity.py::test_no_capacity_backs_off_while_woken`, deleted in PR #21 (81d4e21) after a CI failure, is restored with every assertion unchanged; the failure was the pool manager's (a stale pool-hash write landing after a newer one), fixed in the same change (issue #76). `bench/tests/runpod/test_runpod_search_fail.py::test_each_cell_descends_from_its_failing_start_then_bisects` failed 2026-10-11 and 2026-11-15 on `merge-phase1-m1`: a point below `KNEE` (1.66 req/s, fast engine) sometimes missed the SLO, so the search history differed from the expected trajectory. **Fixed 2026-11-15** (PR #7): the verdict is the upper end of a log-scale 95% interval over 3 repetitions (t = 4.3), so one repetition whose p95 TTFT a CPU stall lifts from ~20 ms to ~185 ms (or TPOT from ~12 ms to ~27 ms) fails a fast point; a 0.3 s stall injected into one repetition gave 1708 ms against 1000 and the same failure. A wider latency margin only raises the stall needed. The overloaded points fail because no measured request completes before the drain (no check has data), so the test-scale SLO now keeps only the spec's error-rate bound and no verdict depends on CPU timing. The test also checks why each point got its verdict, and a failure lists every point's SLO checks. While checking the fix under load, the same file's `test_an_overloaded_point_drains_then_cancels_its_stragglers` failed once: a fast run had a request cancelled at the drain, because each mock step is a real sleep that ends late under load. Test-scale requests now have 40 output tokens instead of 80, and overloaded steps take 200 ms, so an overloaded request still needs 8 s. Not reproduced without injection: 11 runs of the old test under contention (`-n auto` of `bench/tests` plus CPU hogs, 5 of them on 4 CPUs) passed, with fast-point TTFT CI bounds up to 273 ms (~30 ms idle). After the fix the whole file passed 44 runs in a row under the same load (24 alongside `-n auto`, 20 on 4 CPUs with CPU hogs) | M2 (rest: before M3) |

Policy questions from the same review, for the user before M3: whether
`LOOM_ADMIN_EMAILS` should grant admin outside dev (today it grants in prod too and never
revokes, and Google linking is on by default), and whether admins may approve or credit
their own org outside dev. **Decided 2026-11-17** by the user: `LOOM_ADMIN_EMAILS` grants
admin only with `LOOM_ENV=dev`, and outside dev an admin cannot approve or credit an org
they belong to. **Done 2026-11-17** (branch `fix-m3-web`): outside dev the list grants
nothing at sign-in and the web app warns at startup if it is set (admins already granted
keep the role; the first production admin is granted with SQL, contracts §4), and the
admin actions and the data layer refuse an admin approving or crediting their own org.

### M3 prerequisites from the M2 review (2026-11-16)

The M2 spec fails closed or refuses in places where nothing tells a person, and the
manager now depends on the gateway's `settle.lua`. P1-P3 need an alarm (and, for the CA, a
runbook) in M3's Terraform, and P4 a deploy-order rule, before the serving reaper and the
manager run against the real RunPod account.

| # | From (M2 spec) | Gap | M3 work |
|---|---|---|---|
| P1 | §6 reaper serving rule, §11 (fail closed on S3) | Any S3 error other than a missing key (a missing bucket, a role without `s3:ListBucket`) makes every reaper run raise and delete nothing, so the second backstop is off with no other sign | CloudWatch alarm on the reaper Lambda's `Errors` (any in an hour) and on missing `Invocations` (no run in 2 schedule periods), to the ops address; give the role `s3:ListBucket` **Done in M3 (2026-11-19)**: alarms P1a and P1b (spec §5.3) to `loom-platform-alerts`; the reaper role has `s3:ListBucket` on the lease bucket and `s3:GetObject` on `serving/leases/*` only (spec §5.2); the P1 alarms' actions follow `serving_reaper_enabled` (spec §5.3, checked by §13 A8), so they stay off until M4 turns the reaper on (spec §2, §5.2) |
| P2 | §5 spend guard, §11 (refusal signal) | A create refused at the monthly cap writes no `serving_spend_alerts` row: only an error log line and `loom_poolmgr_creates_total{result="spend_cap"}`. The model stays `unavailable` until an admin `reset` | Alert on any increase of that counter (and on the pool `reason` `spend_cap` lasting more than 5 minutes) through whatever M3 uses to scrape port 9102 **Done in M3 (2026-11-19)**: the CloudWatch agent scrapes the services; alarms P2a (counter) and P2b (new gauge `loom_poolmgr_pool_reason`, 5 minutes) (spec §5.3, §7) |
| P3 | §5 certificates, §11 (CA near expiry) | The manager refuses to start once the pod CA is within `server_cert_renew_before_s` (2 days) of expiry, and only logs an error while running; nothing warns earlier | Expose the CA's expiry (a gauge such as `loom_poolmgr_ca_expiry_seconds`, or a scheduled check of the certificate in Secrets Manager) and alarm 30 days ahead; write `docs/runbook-pod-ca.md`: issue the new CA, have the gateway trust old and new during the rollover, restart the manager, let it re-key every pod, then drop the old CA **Done in M3 (2026-11-19)**: gauge `loom_poolmgr_ca_expiry_seconds`, alarm P3 at 30 days, `docs/runbook-pod-ca.md`, plus `rekey`, `new-ca` and the gateway client-certificate rotation (spec §7). The rollover is not zero downtime in M3; **M4-1 (done, `docs/m4-1-ca-rollover-spec.md`)** makes it trust-safe: no request fails for a trust reason, with the manager-restart gap of each of its three deploys |
| P4 | §11 "Fixed after CI" (`last_request` stamps) | The manager's only signal that a ready model is in use, besides requests in flight at a tick, is the stamp the new `settle.lua` writes. A gateway still on the old script writes none, so a manager deployed first would drain models in use | Deploy the gateways before or together with the manager, never the manager alone first; say so in the M3 deploy runbook **Done in M3 (2026-11-19)**: `loom-deploy` deploys the gateway before the manager and refuses a manager newer than the gateway (spec §6.6); the runbook says so |

### Live-mode prerequisites (from the M3 spec, 2026-11-18)

Phase 1 stays in Stripe test mode. Everything below is required before live mode. Copied
from [phase1-m3-spec.md](phase1-m3-spec.md) §8.13; the section numbers, traces (T) and
decisions (D) in it are the M3 spec's.

| # | Prerequisite | Why live mode needs it | Why test mode does not |
|---|---|---|---|
| LM1 | An Events-API sync (or an equivalent) of deliveries Stripe gave up on (D15, §8.12) | A missed delivery is a real customer's payment, refund or dispute; while it waits for the operator, a customer is short of credit or keeps credit they were refunded, and the failures H3 cannot see (endpoint disabled in Stripe, certificate) and events past the resend limit lose money | The operator is the only payer; a missed event costs a delay, and the alarms and the runbook resend cover it |
| LM2 | A Loom-only live account, or foreign-event handling again (cut with D4) | Events of other products on a shared account would arrive as stuck clawbacks and checkouts for an admin to resolve by hand | The sandbox is Loom's alone (D4) |
| LM3 | Payload sanitising, or a store for the raw body, so every signed event can be stored (removed in round 18) | Live payloads carry customer-entered text (names, addresses, custom fields) that may hold characters `jsonb` refuses; such an event gets 503 on every attempt and is lost when Stripe gives up (§8.10) | Payloads come only from the operator's own test payments |
| LM4 | Telling transient failures from handler failures: a lock or statement timeout, deadlock or lost connection answered 503 without `last_error` and without S4 (the SQLSTATE classification and failure identity removed in round 18, or a simpler equivalent) | At live volume transient lock waits happen; each would raise a false S4 and S2c, and S4 would stop meaning "a handler bug" | A few deliveries a day; a false S4 is rare and the runbook covers it (§8.10) |
| LM5 | A re-run policy for a backlog: back-off for failing events and an order that neither starves old events nor delays new ones (the back-off and the step tiers removed in round 18) | A live backlog of stuck events grows; re-running all of them every minute costs a transaction each, and past 500 the oldest are never re-run (T21) | The backlog is the operator's own test events, resolved by hand |
| LM6 | Disputes and refunds: a won dispute reinstated automatically (D5) with the won-then-refunded case (T18) handled, and a refund that later fails (`charge.refund.updated`) handled | Real money moves both ways; the hand adjustments of §8.10 do not scale and are easy to miss | Test disputes and refunds are the operator's own, adjusted by hand |
| LM7 | Lift the live-mode refusals deliberately (`sk_live_`/`rk_live_`, `livemode: true` -> 400) in a reviewed change, with a restricted live key (Checkout Sessions write, plus Events read for LM1) and a live endpoint and secret | Billing refuses live keys and live events today (§8.1) | Not used |
| LM8 | Decide the public API key prefix and header names (`loom_sk_`, `X-Loom-*`, `LOOM_API_KEY` in the playground snippet): a contracts change with a transition for issued keys (§6.11) | Paying customers write these names into their code; changing them later breaks their integrations | M3 keeps the `loom` wire names; testers are few and known |
| LM9 | Secrets as files only (no secret in a container's environment) | `loom-deploy` puts the secrets that have no `*_FILE` form in env files (§6.12), and Docker keeps a container's environment in its on-disk configuration under `/var/lib/docker`, outside the tmpfs: it outlives a reboot and anyone with root or the docker socket can read it | Accepted for M3 (user, 2026-11-19): test-mode keys only, and only the operator reaches the box |
| LM10 | Boot-time apply (a systemd unit that runs `loom-deploy apply` for the current release at boot) | A reboot or an EC2 recover (H2) empties the tmpfs `/run/loom`, so the services come back without their secret files and stay down until the operator runs `apply` (§6.3): customers would wait for a human | The operator is the only user; H1 and H3 page, and the runbook step (§6.3) brings the stack back |
| LM11 | Review the trivy acceptances (open egress, customer-managed keys, flow logs): every finding pinned per resource in `.github/terraform/trivy-findings.json`, both the 13 the user accepted for M3 and the M4 resources muted since without the user's review (gate audit 2.18), each with its reason in `infra/aws/platform/README.md` "Accepted findings" | Live mode holds customers' data and money: open egress lets a compromised container send data anywhere, AWS-managed keys cannot be scoped or revoked apart from the account, and without VPC flow logs or bucket access logs an incident leaves no network or access record | Accepted for M3 (user, 2026-11-19): test-mode data only, one operator, one account |

Considered and **not** required for live mode: the 6 s deadline with its cancelled task (an
answer Stripe stopped waiting for and a 503 are the same failed delivery to Stripe, and L1
makes a late COMMIT safe); the 3-consecutive-stops rule (the error store's own failure is
the stop signal); the `IMMEDIATE`/`DEFERRED` pair (`loom_post_transaction` checks before
it inserts); `DuplicatePurchase` (the L3 index with the 500 path suffices, and LM4 would
treat the race as transient anyway).

### M4 prerequisites from M3 (2026-11-19)

Accepted for M3 by the user and required before real pods serve customers in M4. The
section numbers are the M3 spec's.

| # | Prerequisite | Why M3 does without it |
|---|---|---|
| M4-1 | Zero-downtime pod CA rollover (§7): the pods' client-trust bundle holds the old and the new CA during a rollover (a pod setting the manager passes at bootstrap and re-key); `loom-deploy` renders the gateway's and the pods' bundles from `pod-ca` and `pod-ca-next`; a `pod-ca-next` secret container in §5.2 with the instance role's read (§5.6) | In M3 the gateway trusts only the CA `pod-ca` holds and a pod only the CA that signed it, so from the deploy that switches the CA requests can fail until the pool manager has re-keyed every pod and the gateway has loaded its new certificate (minutes, longer with more pods); the runbook says so (roll over at low traffic; scaling the pool down first shortens the outage) and B20 records it. The M3 box runs mock pods for one operator. **Done (2026-11-30): `docs/m4-1-ca-rollover-spec.md`; no trust failures, three manager-restart gaps.** `LOOM_POOLMGR_CA_BUNDLE` is each pod's `ca.crt`; `loom-deploy` renders the bundle from `pod-ca` and `pod-ca-next` and keeps the steps in order; `pod-ca-next` is in `infra/aws/platform/secrets.tf`; runbook `docs/runbook-pod-ca.md`; B20 reworded. Real zero downtime (the manager reloading its CA files without a restart) is the user's option B in that spec; the user chose A for M4 on 2026-12-06 and scheduled B for M5 ([PLAN.md](PLAN.md), Decisions, "C19 / M4-1 option (2026-12-06)"; [issue #80](https://github.com/arulster17/loom/issues/80)) |

## 14. Risks

- **2x H100 SXM stock** has been "Low" each time we checked. If the 70B pod is lost and
  none is available, the 70B returns 503 until stock returns; there is no benchmarked
  fallback hardware (4x L40S FP8 is on hold). The status shows on `/v1/models` and the
  Models page.
- **Cold starts vary 2-6x between hosts** (image cache, download speed), so `Retry-After`
  values are estimates.
- **One control-plane instance** is a single point of failure (accepted for the MVP).
- **Prices assume full utilisation.** Real cost per 1M served will be higher until
  traffic arrives; the dashboard makes that visible rather than hiding it.

## 15. Open questions for the user

**Decided 2026-10-31** ([PLAN.md](PLAN.md#decisions-so-far)): 1 on demand (always-on comes back with outside users); 2 yes, the user creates the account; 7 yes; 8 manual admin approval of every signup at first, open signups later. New: when no GPU of the model's own config can be had, no fallback to other GPU types: the request is declined with a clear "model temporarily unavailable" error. **Decided 2026-11-18** by the M3 spec's D16 ([PLAN.md](PLAN.md#decisions-so-far)): 4 approve the AWS control plane as in spec §14 at Stage B (with the Stage B yes); 5 replaced: the product name and the domain are not decided, each is one setting (spec §6.11), and the user registers the domain before Stage B; 6 SES in the same account, production access requested once the domain is verified. Still open: 3, 9, 10.

Each needs an account, money or a hard-to-reverse choice.

1. **Availability mode** (money). A: both on demand, ~$0 base; B: 8B always on, $804 a
   month; C: both always on, $6,655 a month. **Recommendation: A** through M5 and any
   private preview; switch to B when the first outside user is invited; C only when
   traffic approaches the break-even rates. Set the monthly serving cap with it
   (suggested: $100 in mode A).
2. **A separate RunPod account for production serving** (account). The current account
   is shared with another project, and RunPod API keys cannot be limited to some pods:
   Loom's manager key could terminate the other project's pods and the reaper has to
   rely on naming rules alone; spend cannot be reconciled exactly. **Recommendation:
   yes**, a new RunPod account (or team) used only for serving; the bench keeps the
   current one. The user creates it and puts its key in Secrets Manager.
3. **RunPod billing for production** (money). The bench account is prepaid with
   auto-pay off; when a balance runs out RunPod stops the pods, which for serving means
   an outage. **Recommendation:** prepaid with at least two months of the chosen mode's
   cost, auto-pay on with a monthly limit at the serving cap, and a low-balance alarm at
   two weeks of runway.
4. **AWS control plane** (money, infra). About $63 a month (M3 spec §14's first count;
   about $69 since 2026-12-02): `t4g.medium`, RDS `db.t4g.micro`, in `us-east-1`, in the existing AWS account under its own VPC, tags
   and Terraform state. **Recommendation: approve as described** at M3 Stage B, with the Stage B yes (M3 spec §15 D16).
5. **Domain** (account, money). Needed for TLS, OAuth redirects and Stripe. The product
   name and the domain are not decided; each is one setting (M3 spec §6.11, §15 D16).
   **Recommendation:** the user registers the domain (Route 53 is simplest with this
   setup) before M3 Stage B; nothing in Stage A needs it.
6. **Google OAuth client and email sending** (accounts). Auth.js needs a Google OAuth
   client (the user creates it in Google Cloud) and an email sender for verification
   and low-balance mail. **Recommendation:** Amazon SES in the same AWS account; the user
   requests production access, which AWS reviews (a few days).
7. **US datacenters only for serving pods** (latency, data location). **Recommendation:
   yes**: lower time to first token from `us-east-1` and one place to name in the
   privacy policy, at the cost of fewer GPUs to choose from. Revisit if stock blocks M4.
8. **Who can sign up in Phase 1** (money, abuse). Open signups with $5 free credit invite
   abuse before the abuse controls are proven. **Recommendation:** invite-only from the
   waitlist through M5; open signups after the abuse controls have run for a while.
9. **RunPod as a subprocessor** (legal). Customer prompts are processed on RunPod
   Secure Cloud hosts. **Recommendation:** name RunPod and the US location in the
   preview terms and privacy policy, and get a legal review of RunPod's terms and data
   processing agreement before public signups.
10. **Paid test budget** (money). **Recommendation:** approve M4 at a $20 cap and the M5
    window at $35, each only after the previous milestone passes.
