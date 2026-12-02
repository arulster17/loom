# M4 with the control plane on the user's machine: feasibility check

Checked 2026-11-30, free (code and docs read at `main` 9a9828a, nothing run against
RunPod or AWS). Question from [PLAN.md](PLAN.md), "Remaining Phase 1 order" (1): can
M4 ([phase1-runpod-plan.md](phase1-runpod-plan.md) §13, row M4) run with the gateway and
the pool manager in Docker Desktop on the user's Windows 11 machine, behind home NAT with
a public IP that may change, instead of on the M3 box with its Elastic IP?

## Verdict: works with changes

Nothing on the pod path needs a fixed IP or an inbound port. Every connection starts at
the control plane (gateway and manager to the pod proxy, manager to sshd). Pods reach only
the internet (RunPod's API, Hugging Face, the distro's apt mirrors in `serve_start.sh:88-90`;
the host pulls the vLLM image), never the control plane. The allowlist is a config value
(`network.gateway_egress_cidrs`), so the home router's public IPv4 as a /32 works as long
as it stays the same during a session. The changes are config, a compose override run as
its own project, a small script and runbook steps, about 1.5 to 2 days in all, no change
to the serving design. Two gaps block M4 wherever it runs and are not home costs: the
poolmgr image has no `ssh` binary, and there is no M4 driver yet. (The gateway-to-pod
RTT metric now exists: contracts §9 "Network timing".) Nothing was built; the order is
the user's decision (last section).

## The allowlist and the "another IP is refused" check

How the allowlist works today:

- With provider `runpod` the pod's allowlist is exactly `gateway_egress_cidrs`
  (`manager.py:1448-1450`). It reaches the pod as the `allow` file in the SSH payload
  (`serve_bootstrap.sh:129`). `LOOM_POOLMGR_ALLOW_CIDRS` is refused with any provider but
  `local` (`cli.py:137-138`), so compose's `LOOM_POOLMGR_ALLOW_CIDRS: *compose-subnet`
  (`docker-compose.yml:169`) must be cleared.
- The proxy listens on `0.0.0.0` (IPv4 only, `serve_bootstrap.sh:126`) and pod URLs use
  RunPod's IPv4 `publicIp` (`manager.py:380`). Home IPv6 is irrelevant; the entry is the
  router's public IPv4. The gateway and the manager leave through the same router, so one
  /32 covers both, as long as nothing on the host (a VPN or security client) changes the
  containers' egress (change 3 checks from inside them).
- A refused source is closed right after accept, before TLS, with the log line `refused
  connection from <ip>: source address not allowed` (`proxy.py:239-240`).
- sshd has no address rule (`serve_start.sh:99`, `AllowUsers root`, key only), so SSH keeps
  working from a new home IP.
- The manager loads `serving.yaml` once (`cli.py:122`). Only a manager restart delivers a
  new list: adoption re-keys every ready pod over SSH (`manager.py:1677`). `loom-poolmgr
  rekey` re-sends the old list. The proxy reloads the file on SIGHUP (`proxy.py:537`).

What a changed home IP costs: every pod refuses the gateway and the manager. A ready pod
leaves routing after 3 failed checks (30 s) and is failed after `unhealthy_grace_s` 120 s
(`manager.py:902`). Its replacement gets the same stale list and its bootstrap retries
proxy `/health` until `bootstrap_timeout_s` (`manager.py:1422`, `1361`): with the home
file's 1200 s (change 1), up to 20 GPU-minutes per pod, about $2.70 for the 70B. Failures
20 minutes apart may not reach the crash-loop hold (more than 3 per hour), so the monthly
cap is the bound. Recovery: edit the serving file and restart poolmgr within about 150 s.
This needs the fixed SSH key of change 2; without it adoption fails and the pods are
terminated. Prevention: an egress-IP check before each paid step (change 3).

CGNAT: the router's WAN IPv4 must exist and equal the address the echo services report.
If the router has no IPv4 WAN address (DS-Lite, 464XLAT: common on 5G home internet and
Starlink) or the two differ, the line is behind CGNAT and the /32 is shared with other
subscribers (the client certificate and pod token still gate every request; record it in
the M4 note). If the carrier gives different flows different public IPs, a /32 fails at
random and the home run does not work on that line. The user checks this once (15 min):
the router page, plus several echo calls spread over a few minutes.

The refusal check. On AWS the operator's laptop is the other IP. At home:

| Way | Proves the same as on AWS? |
|---|---|
| (a) A second network: a phone on cellular data (Termux) or Google Cloud Shell runs `openssl s_client -connect <ip>:<port>`; it gets zero bytes and no ServerHello, and the pod's proxy log (read over SSH) shows the refused line with that IP. A `workflow_dispatch` Actions job also works but needs a workflow file on `main`, and its log shows the pod's IP and port | **Yes.** The source address is the only input and it is checked before TLS, so no Loom secret has to leave the machine |
| (a') The literal "valid client certificate from another IP": pause poolmgr (`docker compose pause poolmgr`), copy `loom-gateway.pem` out of the gateway's certificate volume (change 2) to a temporary file, send it from the PC through a phone hotspot (curl bound to the tether adapter), delete the file, unpause | Yes, the strict form. Never move the whole PC to another network with poolmgr running: its health checks fail and replacements start |
| (b) Allowlist a wrong IP on purpose | Same predicate, but there is no per-pod list: a manual edit plus SIGHUP racing the health rules, or a failed paid bootstrap. Fallback only |
| (c) `test_podproxy_proxy.py:193-209` (valid cert from a non-allowlisted source refused) | Already done; proves the code, not RunPod's networking |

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
| Gateway-to-pod RTT recorded | Weaker proof (home RTT, not us-east-1); the metric exists (`loom_gateway_upstream_rtt_seconds`, contracts §9 "Network timing") |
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
| 1 | Home serving file from a committed template, the filled copy gitignored (the home IP is personal data): provider `runpod`, `gateway_egress_cidrs: ["<home IPv4>/32"]`, `monthly_cap_usd: 20`, `lease_ttl_s: 1200`, `bootstrap_timeout_s: 1200` (why: below) | `deploy/serving.m4-home.yaml.example`, `.gitignore` | 0.5 h |
| 2 | Compose override, always run as its own project (`docker compose -p loom-m4home`, as CI's `loom-m3prod`), so it has its own Postgres, Redis and volumes; own host ports or never up together with the dev stack. **poolmgr:** the serving file; `LOOM_POOLMGR_ALLOW_CIDRS: ""`; `LOOM_POOLMGR_IDLE_STOP_S` kept at compose's 600 (`docker-compose.yml:170`; replaces serving.yaml's 1800, saves idle GPU time); the proxy bundle (built in WSL, `loom-podproxy-bundle`); `RUNPOD_API_KEY` from the untracked `.env`; a named volume on `/var/lib/loom-poolmgr` (known_hosts, off NTFS). **SSH key:** generated once (`ssh-keygen -t ed25519`) into an untracked secrets directory, mounted, `LOOM_POOLMGR_SSH_KEY` set. Without it the manager writes a new key at every start (`cli.py:186-190`, `manager.py:213-236`), and the restart recovery fails. **CA:** a fresh one from `loom-poolmgr new-ca --out` (CA plus the manager's client certificate, `pki.py:330-343`) in that directory; `LOOM_POOLMGR_CA_CERT/CA_KEY/CLIENT_CERT/CLIENT_KEY` pointed at it instead of devcerts' `/certs` (`docker-compose.yml:156-159`); `LOOM_POOLMGR_GATEWAY_CERT_DIR` on a volume shared with the gateway, so the manager issues and renews `loom-gateway.pem` (`manager.py:68-71`, as `deploy/compose.prod.yml:153`); the gateway's `LOOM_GATEWAY_CLIENT_CERT/KEY` at that file and `LOOM_POD_CA_CERT` at the new `ca.crt` (`docker-compose.yml:276-278`). Never the devcerts CA: every dev certificate would then be a valid client of real pods. **Leases:** a MinIO service and bucket as the required lease bucket (`settings.py:123`, `cli.py:130`) with `AWS_ENDPOINT_URL_S3` and dummy keys. **gateway:** the same serving file and `LOOM_CLOUD: runpod` (`docker-compose.yml:280`). Stay on `LOOM_ENV=dev`. A free CI check of the override with provider `local` | new `docker-compose.m4-home.yml` | 1 day |
| 3 | Preflight before each paid step, run inside the poolmgr and gateway containers (`docker compose -p loom-m4home exec`): several `-4` echo calls spread over a few minutes all match the serving file; the router's WAN IPv4 exists and equals them (no CGNAT); the container clock is within 30 s of an external time source. Any miss refuses the step. A host VPN stays off unless shown not to change container egress | new script under `scripts/` | 2-3 h |
| 4 | Runbook section: IP check and recovery, refusal check way (a), no sleep or Windows Update (`powercfg`), wired network; never run `loom-m1-acceptance`/`loom-m2-acceptance` against the project (a chat wakes a model and starts a paid pod), never switch its provider (adoption takes every row not terminated, `manager.py:71-74`), never `down -v` (the spend guard sums that project's `serving_pods` rows, `spend.py:72-76`); record M4 spend by hand for M5's cap (the guard resets at each UTC month, `spend.py:33-36`); serving account funded only to the cap | `docs/runbook-runpod.md` or the M4 spec | 2 h |
| 5 | Optional, helps on AWS too: fail a bootstrap fast when proxy `/health` keeps failing after the engine is healthy | `manager.py`, poolmgr tests | 0.5 day |

Why `lease_ttl_s` 1200 and `bootstrap_timeout_s` 1200 (change 1). A pod that loses its
manager (PC asleep or offline) lives until its lease: up to $8.02 for the 70B at the
default 3600 s, more than the $6.33 left under M4's $20 cap after its $13.67 estimate;
$2.67 at 1200 s. What else the TTL changes:

- During bootstrap a pod gets one lease renewal, at SSH online (`manager.py:1403`), and
  periodic ones only once ready (`manager.py:922`, `965-979`). The lease must outlast SSH
  online to ready. `bootstrap_timeout_s` counts from create (`manager.py:1361`), so at or
  below `lease_ttl_s` the manager's deadline always comes first and records the reason;
  1200 s is above the plan's slowest 70B estimate, 13.5 min
  ([plan](phase1-runpod-plan.md):235). Nothing validates the two together
  (`loom_platform/serving.py:102-142`).
- The spend guard reserves price × `lease_ttl_s` per create (`spend.py:56-61`): a 70B pod
  is admitted with $2.67 of room instead of $8.02, so the replacement for the mid-stream
  kill check still fits later in the run.
- A ready pod fails once its lease ends within 2 renewal periods (`manager.py:1494`): at
  1200/300 s, about 10 minutes of SSH trouble on the home line.

Needed for M4 wherever it runs, so not counted above: `openssh-client` in
`services/poolmgr/Dockerfile` (`OpenSshExec` runs `ssh`, `cli.py:209`; the slim image had
none), done: the Dockerfile installs it, pinned by
`services/poolmgr/tests/test_poolmgr_image_ssh.py`; the gateway-to-pod RTT metric, done
(contracts §9 "Network timing"); an M4 acceptance driver, 1-2 days (it reads the RTT
metric from the gateway's `/metrics` before and after each load window); the RunPod
serving account (the user). M4-1 is needed before real pods serve customers
([plan](phase1-runpod-plan.md):551), so before M5 or an AWS M4 run, not before a home run
with no customer traffic; its deliverables are mostly AWS side. AWS only: dropping
`LOOM_POOLMGR_MOCK_BACKEND` from `deploy/compose.prod.yml:146`, and the S3 lease write
from a container under IMDS hop limit 1 ([phase1-m3-spec.md](phase1-m3-spec.md):273).

## What a home M4 proves, and what AWS must repeat

Proves: everything on the pod (README 1-6), mTLS with SNI pinned to the pod id, the
allowlist against RunPod's real networking (accept and refuse), SSH bootstrap, re-key and
SIGHUP, the lease and the watchdog, exact usage including the abort and the mid-stream
kill, cold start, GPU metrics, the engine log, teardown, and the load test's shape.

Does not prove, so AWS must repeat it (M5's row already says "the M4 checks pass again on
both models"):

- the Elastic IP as the pods' allowlisted source, with the laptop as the other IP;
- RTT, TTFT and the load test from us-east-1 against the Lab plus that RTT;
- lease records written to real S3 with the lease writer's key, and the serving reaper
  Lambda live with alarm P1 (its only backstop for a pod stuck before its container
  starts);
- the RunPod key, pod CA and SSH key from Secrets Manager; M4-1's `pod-ca-next` rendering;
- the arm64 images from the `images` workflow (home runs local amd64 builds);
- the manager's production checks with `LOOM_ENV` unset, and the Caddy front door;
- AWS egress in the cost per 1M served.

If the end scope stops at M4, these stay unproven unless a short AWS re-run is added. That
run is not approved: it needs its own yes and cap, or has to fit inside M5's $35.

## Costs, risks and recommendation

Costs beyond RunPod GPU time and disk: none. MinIO keeps leases off AWS; a real S3 bucket
would be a new kind of spend that needs the user's yes. Weights and the vLLM image download
on the pod, not over the home line.

Risks: a home IP change (stale allowlist, up to 20 GPU-minutes per replacement); the PC
sleeping or dropping offline (each pod lives until its lease, $2.67 for the 70B at 1200 s);
no reaper backstop for a pod stuck before its container starts while the manager is down;
CGNAT as above. Clock skew (for example the WSL2 VM after sleep; unverified): the manager
sets lease epochs and certificate times on its own clock (`manager.py:1266`, `1484`;
certificates backdated 5 min, `pki.py:37`). Behind, leases are shorter by the skew, and
more than `lease_ttl_s` behind makes the watchdog terminate every new pod at once (it
fails closed). Ahead, leases outlive the TTL the cap math assumes, and more than 5 min
ahead makes new certificates not yet valid on the pods. The preflight's 30 s check covers
both. The RunPod key, the CA key and the SSH key sit on a personal machine, as the
bench's key already does.

**Decision for the user.** The 2026-11-30 rule (PLAN.md, "Remaining Phase 1 order") puts
M4 before Stage B if it works. This check says it works with changes 1-4 (about 1.5 to 2
days, plus the shared M4 work above), on a line that passes the 15-minute CGNAT check.
Open: whether "works with changes" counts as works, and whether a home M4 serves the goal
of showing production infrastructure, given that the Elastic IP allowlist, S3 leases and
the reaper stay unproven until M5 (or an unapproved AWS re-run). It removes the pod-side
risk before the AWS bill starts. If the user says no, or the line has per-flow CGNAT, the
order stays M3 Stage B → M4 → M5.
