# M4 with the control plane on the user's machine: feasibility check

Checked 2026-11-30, free (code and docs read at `main` 9a9828a, nothing run against
RunPod or AWS). Question from [PLAN.md](PLAN.md), "Remaining Phase 1 order" (1): can
M4 ([phase1-runpod-plan.md](phase1-runpod-plan.md) §13, row M4) run with the gateway and
the pool manager in Docker Desktop on the user's Windows 11 machine, behind home NAT with
a public IP that may change, instead of on the M3 box with its Elastic IP?

## Verdict: works with changes

Nothing on the pod path needs a fixed IP or an inbound port. Every connection starts at
the control plane (gateway and manager to the pod proxy, manager to sshd); pods only call
RunPod's API, Hugging Face and their own loopback. The allowlist is a config value
(`network.gateway_egress_cidrs`), so the home router's public IPv4 as a /32 works as long
as it stays the same during a session. The changes are config, a compose override, a
small script and runbook steps, about 1 to 1.5 days in all, no change to the serving
design. Two gaps block M4 wherever it runs and are not home costs: the poolmgr image has
no `ssh` binary, and there is no M4 driver or gateway-to-pod RTT metric yet. Nothing was
built; the order is the user's decision (last section).

## The allowlist and the "another IP is refused" check

How the allowlist works today:

- With provider `runpod` the pod's allowlist is exactly `gateway_egress_cidrs`
  (`manager.py:1448-1450`). It reaches the pod as the `allow` file in the SSH payload
  (`serve_bootstrap.sh:129`). `LOOM_POOLMGR_ALLOW_CIDRS` is refused with any provider but
  `local` (`cli.py:138`), so compose's `LOOM_POOLMGR_ALLOW_CIDRS: *compose-subnet`
  (`docker-compose.yml:169`) must be cleared.
- The proxy listens on `0.0.0.0` (IPv4 only, `serve_bootstrap.sh:126`) and pod URLs use
  RunPod's IPv4 `publicIp` (`manager.py:380`). Home IPv6 is irrelevant; the entry is the
  router's public IPv4. The gateway and the manager leave through the same router, so one
  /32 covers both.
- A refused source is closed right after accept, before TLS, with the log line `refused
  connection from <ip>: source address not allowed` (`proxy.py:239-240`).
- sshd has no address rule (`serve_start.sh:99`, `AllowUsers root`, key only), so SSH keeps
  working from a new home IP.
- The manager loads `serving.yaml` once (`cli.py:122`). Only a manager restart delivers a
  new list: adoption re-keys every ready pod (`manager.py:1671`). `loom-poolmgr rekey`
  re-sends the old list. The proxy reloads the file on SIGHUP (`proxy.py:19-23`).

What a changed home IP costs: every pod refuses the gateway and the manager. A ready pod
leaves routing after 3 failed checks (30 s) and is failed after `unhealthy_grace_s` 120 s
(`manager.py:902`). Its replacement gets the same stale list and its bootstrap retries
proxy `/health` until `bootstrap_timeout_s` 1800 s (`manager.py:1422`, `1361`): up to
30 GPU-minutes per pod, about $4 for the 70B. Failures 30 minutes apart may not reach the
crash-loop hold (more than 3 per hour), so the monthly cap is the bound. Recovery: edit the
serving file and restart poolmgr within about 150 s. Prevention: an egress-IP check
before each paid step (change 3).

CGNAT: if the router's WAN address is in 100.64.0.0/10, the /32 is shared with other
subscribers (the client certificate and pod token still gate every request; record it in
the M4 note). If the carrier gives different flows different public IPs, a /32 fails at
random and the home run does not work on that line. The user checks this once (15 min).

The refusal check. On AWS the operator's laptop is the other IP. At home:

| Way | Proves the same as on AWS? |
|---|---|
| (a) A second network: a phone on cellular data, Google Cloud Shell, or a free `workflow_dispatch` Actions job runs `openssl s_client -connect <ip>:<port>`; it gets zero bytes and no ServerHello, and the pod's proxy log (read over SSH) shows the refused line with that IP | **Yes.** The source address is the only input and it is checked before TLS, so no Loom secret has to leave the machine |
| (a') The literal "valid client certificate from another IP": pause poolmgr (`docker compose pause poolmgr`), send the gateway's certificate from the PC through a phone hotspot (curl bound to the tether adapter), unpause | Yes, the strict form. Never move the whole PC to another network with poolmgr running: its health checks fail and replacements start |
| (b) Allowlist a wrong IP on purpose | Same predicate, but there is no per-pod list: a manual edit plus SIGHUP racing the health rules, or a failed paid bootstrap. Fallback only |
| (c) `test_podproxy_proxy.py:193-224` (valid cert from a non-allowlisted source refused) | Already done; proves the code, not RunPod's networking |

The positive case (pods accept the home /32) also proves RunPod hands the proxy the real
source address, not an internal one. The "no client certificate" check is easier at home:
the home IP passes the allowlist and reaches the TLS check.

## M4 acceptance items from home

Plan §13 row M4 and [services/poolmgr/README.md](../services/poolmgr/README.md), "What M4
must check on a real pod".

| Item | From home |
|---|---|
| mTLS path works through the real gateway | Needs a change (override, changes 1-2) |
| Refuses a request without our client certificate | Runs as is (easier than on AWS) |
| Refuses a request from another IP | Needs a change (runbook way (a)) |
| Usage equals the engine's tokens, incl. client abort and pod terminated mid-stream | Runs as is once the stack runs |
| Cold start recorded | Runs as is |
| Gateway-to-pod RTT recorded | Weaker proof (home RTT, not us-east-1); the metric does not exist anywhere yet |
| GPU metrics recorded | Runs as is |
| Load test at the Lab's goodput within the Lab's intervals plus RTT | Weaker proof: home uplink, Wi-Fi jitter, shared CPU. Bandwidth is fine (about 1-2 Mbit/s down for the 8B, 3-6 for the 70B) |
| Engine log holds no prompt text | Runs as is |
| Teardown verified | Runs as is |
| README 1 proxy venv install, 2 users and isolation | Runs as is (pod side) |
| README 3 ports, allowlist, `server_name` | Runs, but the source is the router's IP, not the Elastic IP: the EIP part is AWS only |
| README 4 watchdog and lease, 5 metrics names, 6 SIGHUP during a stream | Runs as is (pod side) |

## Changes needed (not built)

| # | Change | Files | Effort |
|---|---|---|---|
| 1 | Home serving file from a committed template, the filled copy gitignored (the home IP is personal data): provider `runpod`, `gateway_egress_cidrs: ["<home IPv4>/32"]`, `monthly_cap_usd: 20`, `lease_ttl_s` about 1200 | `deploy/serving.m4-home.yaml.example`, `.gitignore` | 0.5 h |
| 2 | Compose override: poolmgr gets the serving file, `LOOM_POOLMGR_ALLOW_CIDRS: ""`, the proxy bundle (built in WSL, `loom-podproxy-bundle`), `RUNPOD_API_KEY` from the untracked `.env`, a named volume on `/var/lib/loom-poolmgr` (the SSH key and known_hosts must survive a re-create, off NTFS); a MinIO service and bucket as the required lease bucket (`settings.py:123`, `cli.py:130`) with `AWS_ENDPOINT_URL_S3` and dummy keys; gateway gets the same serving file and `LOOM_CLOUD: runpod` (`docker-compose.yml:280`). Stay on `LOOM_ENV=dev`. A free CI check of the override with provider `local` | new `docker-compose.m4-home.yml` | 0.5 day |
| 3 | Egress-IP preflight: several `curl -4` echo calls agree with the file, and the router WAN address is not CGNAT; run before each paid step | new script under `scripts/` | 1-2 h |
| 4 | Runbook section: IP check and recovery, refusal check way (a), no sleep or Windows Update (`powercfg`), wired network, `date -u` in the container, never `down -v` (the spend guard sums local Postgres rows), record M4 spend for M5's cap, a fresh CA (`loom-poolmgr new-ca`), serving account funded only to the cap | `docs/runbook-runpod.md` or the M4 spec | 2 h |
| 5 | Optional, helps on AWS too: fail a bootstrap fast when proxy `/health` keeps failing after the engine is healthy | `manager.py`, poolmgr tests | 0.5 day |

Needed for M4 wherever it runs, so not counted above: `openssh-client` in
`services/poolmgr/Dockerfile` (`OpenSshExec` runs `ssh`, `cli.py:192`; the slim image has
none), about 1 h; a gateway-to-pod RTT metric and an M4 acceptance driver, 1-2 days; M4-1;
the RunPod serving account (the user). AWS only: dropping `LOOM_POOLMGR_MOCK_BACKEND`
from `deploy/compose.prod.yml:146`, and the S3 lease write from a container under IMDS hop
limit 1 ([phase1-m3-spec.md](phase1-m3-spec.md):273).

## What a home M4 proves, and what AWS must repeat

Proves: everything on the pod (README 1-6), mTLS with SNI pinned to the pod id, the
allowlist against RunPod's real networking (accept and refuse), SSH bootstrap, re-key and
SIGHUP, the lease and the watchdog, exact usage including the abort and the mid-stream
kill, cold start, GPU metrics, the engine log, teardown, and the load test's shape.

Does not prove, so AWS must repeat it (M5's row already says "the M4 checks pass again on
both models"; if the end scope stops at M4, a short paid re-run after Stage B):

- the Elastic IP as the pods' allowlisted source, with the laptop as the other IP;
- RTT, TTFT and the load test from us-east-1 against the Lab plus that RTT;
- lease records written to real S3 under the instance role, and the serving reaper
  Lambda live with alarm P1 (its only backstop for a pod stuck before its container
  starts);
- the RunPod key, pod CA and SSH key from Secrets Manager; M4-1's `pod-ca-next` rendering;
- the arm64 images from the `images` workflow (home runs local amd64 builds);
- the manager's production checks with `LOOM_ENV` unset, and the Caddy front door;
- AWS egress in the cost per 1M served.

## Costs, risks and recommendation

Costs beyond RunPod GPU time and disk: none. MinIO keeps leases off AWS; a real S3 bucket
would be a new kind of spend that needs the user's yes. Weights and the vLLM image download
on the pod, not over the home line.

Risks: a home IP change (stale allowlist, up to 30 GPU-minutes per replacement); the PC
sleeping or dropping offline (each pod lives until its lease: up to $8.02 for the 70B at
the default 3600 s, more than the $6.33 left under M4's $20 cap after its $13.67
estimate, hence `lease_ttl_s` about 1200); no reaper backstop for a pod stuck before its
container starts while the manager is down; CGNAT as above; WSL2 clock drift after sleep
(unverified). The RunPod key and the CA key sit on a personal machine, as the bench's key
already does.

**Recommendation (needs the user's decision):** run M4 from the user's machine before
Stage B, after changes 1-4 and the shared M4 work, and after the 15-minute CGNAT check
comes back clean. It removes the pod-side risk before the AWS bill starts; M5 on AWS then
re-proves the network and AWS parts listed above. If the line is per-flow CGNAT, keep the
order M3 Stage B → M4 → M5.
