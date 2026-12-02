# Phase 1 M3 acceptance

M3 is the AWS control plane: the web app, gateway, billing and pool manager on one box
behind Caddy, a Postgres on RDS, Terraform for all of it, deploy tooling, Stripe test-mode
webhooks and the pod PKI ([phase1-m3-spec.md](phase1-m3-spec.md); plan §13 in
[phase1-runpod-plan.md](phase1-runpod-plan.md)). It has two stages:

- **Stage A** is free and offline: code, tests, runbooks and Terraform checked without
  AWS credentials. It is built and recorded below.
- **Stage B** spends money: `terraform apply`, DNS, the deploy and the live acceptance
  (B1-B26), then teardown or keep. The user gave its yes on 2026-12-02 with its cap (spec §14:
  $25 over a 14-day window, inside a $75 a month AWS budget). It is in progress; its table
  at the end fills as it runs.

This note records the Stage A results and holds the places for Stage B. After this note,
the final verification at the branch head (2a2c23e) passed and every CI job on PR #15
passed; Stage A was merged into `main` on 2026-11-20 (merge commit eabdc7e).

## How to reproduce (free)

The CI commands (`.github/workflows/ci.yml` job `bench`; root `CLAUDE.md`), from the repository root:

```bash
uv sync --frozen
uv run ruff format --check . && uv run ruff check .
uv run mypy bench/src
uv run mypy services/platform_common/src services/gateway/src services/billing/src
uv run mypy services/platform_common/src services/podproxy/src services/devstack/src
uv run mypy services/platform_common/src services/poolmgr/src
uv run pytest -q -n auto
```

Postgres and Redis tests skip silently when no server is reachable (`docker compose up -d
postgres redis`), so check the `s` count. Gateway tests need Linux (WSL, Docker or CI). On
native Windows mypy needs `--platform linux` to match CI.

Terraform needs no credentials, only the network (providers, the tflint plugin, the
images). CI job `terraform` runs this in `infra/aws/platform` and `infra/aws/state` with
Terraform 1.16.7, installed by `hashicorp/setup-terraform` (version pinned in
`.github/workflows/ci.yml`). Locally, and for agents, run the same version in the official
`hashicorp/terraform:1.16.7` image pinned by digest (the digest is in the comment above that
job; spec §5.5):

```bash
terraform fmt -check -recursive -diff
terraform init -backend=false -input=false -lockfile=readonly
terraform validate
terraform test        # under mock_provider: no AWS call
```

The same job then runs `tflint` (config `.github/terraform/tflint.hcl`) and `trivy config`
with `.github/terraform/trivyignore.yaml`, both as pinned images. Every accepted trivy
finding has its reason in `infra/aws/platform/README.md`.

The production stack on one machine (A15; spec §13, §6.12) is CI job `m3-prod-stack`. It
needs Linux (the harness uses `/dev/shm`), Docker with compose 2.24 or later, and the
network (the third-party images are pulled):

```bash
uv sync --frozen
uv run pytest -q -m acceptance --timeout 3000 services/devstack/tests/test_devstack_m3_prodstack.py
```

The test builds the Loom images under local tags, runs `loom-deploy secrets init` and
`apply` against a fake `aws`, brings up `deploy/compose.prod.yml` as project `loom-m3prod`
(a local Postgres with TLS stands in for RDS, Caddy uses its internal CA, the domain is
`example.test`), checks the production-mode services and the Caddy routes, runs M1's items
0, b and d as m3-0, m3-b and m3-d in the `acceptance` service, and removes the project
itself. No AWS or Stripe call, no spend. Do not run anything else from the runbooks
without the user's go-ahead: `terraform apply`, `loom-deploy` against a real account and
the live acceptance all cost money.

## Stage A results (orchestrator log, 2026-11-19)

Four areas were built on their own branches, then merged into `phase1-m3` (head 66a8509
at the time of this note). Results per area:

| Area | Commit | Result |
|---|---|---|
| Stripe test mode (webhooks, resolve, migration 0012) | 4432a23 | billing and `platform_common`: 651 pass, 2 skip (the auth-method skips), 0 fail. `ruff` and the CI `mypy` line clean. Hidden tests 29/29 (A16-A20, A22-A24, A31-A33) |
| Pod PKI (CA expiry gauge, client-cert rotation, `rekey`, `new-ca`) | 757b111 | poolmgr and gateway: 447 pass, 0 skip, 0 fail. adf7240 after it changed only the runbook wording |
| Deploy (`loom-deploy`, `deploy/compose.prod.yml`, Caddy, `loom-m3-acceptance`) | 52ea0cd | devstack alone: 423 pass. 34 more failures need the other branches (cross-area), so they are not counted as results |
| Terraform (`infra/aws/platform`, `infra/aws/state`) | 2a52a13 | platform `terraform test` 59/59, state 0/0. `fmt`, `init`, `validate` ok. `tflint` exit 0. `trivy` exit 0 with `.github/terraform/trivyignore.yaml` (13 accepted findings, reasons in `infra/aws/platform/README.md`, LM11) |

On the combined tree (stripe 4432a23, pki 757b111, deploy 52ea0cd, infra 2a52a13):

| Check | Result |
|---|---|
| A9 set (metric names agree with the alarms and the agent allowlist) | 69 pass, 0 skip, 0 fail |
| devstack | 468 pass, 0 skip, 0 fail |
| A15 (the production stack locally, `test_devstack_m3_prodstack.py`) | 19 of 19 pass, in 217 s |
| Gate-style suite | 1891 pass, 2 known skips, 0 fail |

Flake recipe (10 sessions of `-n 4 --count 2` under CPU load) on the new and changed test
files: 0 flaky.

Not checked here: the runbooks' commands on a real box (Stage B). A28 ran later, on
2026-12-01 (below).

## A28: `terraform plan` against the real account (2026-12-01)

`terraform plan` of `infra/aws/platform` at `main` ba183ed, with the read-only profile
(IAM user `loom-readonly`: `ReadOnlyAccess` plus an explicit deny of
`secretsmanager:GetSecretValue`), region `us-east-1`, the local backend of
`backend_override.tf` and the gitignored `terraform.tfvars` of Stage B (domain
`jacamar.dev`, brand Jacamar, budget $75, releases bucket `jacamar-releases-<account id>`,
`route53_zone_id` unset because DNS is at Porkbun, `create_github_oidc_provider` true
because the account has no GitHub OIDC provider). Terraform 1.16.7 from the digest-pinned
image CI uses; `init` kept the committed lock file. **Passed.**

| A28 criterion | Result |
|---|---|
| No errors | `init` and `plan` exit 0; the only data sources read are the region, partition, caller identity, availability zones, the public AL2023 arm64 AMI parameter and the reaper's `archive_file` |
| Resource count and names as `infra/aws/platform/README.md` lists | `Plan: 126 to add, 0 to change, 0 to destroy.` Every per-type count equals the README's (91 blocks, 126 instances: 25 alarms, 14 secrets and 14 secret policies, 6 ECR repositories and lifecycle policies, 0 Route 53 records, 4 roles, 2 IAM users, 2 buckets, ...). The names match the spec and the deploy code: secrets `loom/platform/*` (the 11 of M3 with `pod-ca-next`, and M4's `poolmgr-runpod-key`, `poolmgr-ssh`, `poolmgr-lease-writer`), ECR `loom/{gateway,billing,web,poolmgr,devstack,caddy}`, alarms `loom-platform-*` as spec §5.3, buckets `loom-platform-leases-<account id>` and `jacamar-releases-<account id>` |
| No replacement of anything outside the stack | Creates only: no update, replace, destroy or import. The default security group managed is the new VPC's. Read-only AWS calls found none of the planned names already taken (IAM roles, users, instance profile, OIDC provider, ECR, log groups, secrets including those pending deletion, SNS, SSM, Lambda, EventBridge, SES, RDS, budgets, health checks, DLM); both bucket names answer 404. The existing bench bucket and IAM users appear nowhere in the plan, and the bench reapers act only on `loom:managed` resources, a tag the stack does not use |

Also checked, with read-only calls: no Elastic IP is in use (quota 5); the AMI is
arm64 and the instance type is offered in the planned zones; the RDS class is orderable.

What the plan cannot show, and what Stage B checks instead:

- The IAM, trust, bucket and secret policies are `(known after apply)`: they were read in
  the source (`iam.tf`, `s3.tf`, `secrets.tf`) and the `terraform test` suite, not in the
  plan. The secret policies deny `GetSecretValue` to every principal but the reader role,
  so the operator's admin credentials cannot read the values back either (writes work).
- The site parameter `/loom/platform/site` holds values known only after apply; check its
  domain and brand with `aws ssm get-parameter` after B2.
- SES is in the sandbox (no production access yet). The apply does not need it; request
  production access right after B2 (runbook §3).
- Lambda's account concurrency is 10; the plan reserves none, so no effect.

Cost (not an A28 criterion, found by the same review): M4's three secrets and the lease
writer are in this plan, so Stage B's apply starts them (+$1.20 a month, about $64.20 in
all by spec §14's count then; the user agreed to that on 2026-12-01). Spec §14's "~15
custom metrics $4.50" was low: `deploy/cloudwatch-agent.json` published about 61 metrics
at start (the `[model,*]` sets of the pool manager's counters and billing's per-type,
per-status and per-path sets, all created at 0), about $18 a month, which put the stack
near $74-78 against the $75 account budget. **Settled on 2026-12-02: the user chose the
trim.** The agent now sends each series only with the dimension sets an alarm reads (spec
§6.9; `test_devstack_m3_metrics.py` pins it): 30 metrics at start, $9.00 a month. One
of them grows: `loom_billing_stripe_webhooks_total{result}` gains a metric (~$0.30 a
month) for each of the 12 further results billing can emit, so at most 42 metrics, $12.60.
Spec §14's recount, M4's secrets included, is about $69 a month ($68.56), at most about
$72; Stage B checks it (the cost row below).

**H1 and `up` (2026-12-02, Stage B).** Three of those 30 metrics, `up{job}` for alarm H1,
never arrive: the CloudWatch agent drops Prometheus' internal series that have no
metadata type, `up` among them, so `list-metrics` in `Loom/Platform` showed 27 (every
trimmed series but `up`) and all three H1 alarms stayed in ALARM with the services
healthy. H1 now counts the datapoints (SampleCount) of one gauge per service that is
sampled from the moment its metrics endpoint answers (spec §5.3, §6.13), and the agent
config no longer declares `up`: 27 metrics at start ($8.10), at most 39 ($11.70); spec
§14 is about $68 a month ($67.66), at most about $71. The fix went live with a `terraform
apply` of the three H1 alarms alone (2026-12-02, B2 at 7704ad1; H1 OK since, B6): the live
agent config already sent the three gauges with no dimensions (they are among the 27).
Dropping the dead `up` declaration from the agent config changes nothing that is sent, so
it rode along with the next release (2b2c7fd, agent config reinstalled from it on
2026-12-02, B6).

## Known gaps accepted for M3

- **The pod CA rollover is not zero downtime** (spec §7; user, 2026-11-19). From the deploy
  that switches the CA, requests can fail until the pool manager has re-keyed every pod and
  the gateway has loaded its new certificate (minutes, longer with more pods). **Closed by
  M4-1** (`docs/m4-1-ca-rollover-spec.md`): the gateway, the manager and every pod trust
  `pod-ca` + `pod-ca-next` through the rollover (add, switch, drop), so no request fails
  for a trust reason; each of the three deploys keeps the usual manager-restart gap. The
  runbook `docs/runbook-pod-ca.md` and B20 are reworded for it.
- **m3-i's CloudWatch half** is not run by `loom-deploy acceptance` (no Loom role may read
  logs). It is B26, by hand with the operator's credentials.
- **Live mode** needs LM1-LM11 first (plan §13, "Live-mode prerequisites"; spec §8.13).
  Phase 1 stays in Stripe test mode.

## Stage B (in progress since 2026-12-02)

The user gave Stage B its yes and cap (spec §14) on 2026-12-02. Every cell below is filled
in when the item runs: the result, the numbers, the release sha, and whether it was
automated or manual and who did it. "Claude" is the Claude Code session that drove the
apply and the deploy with the user's operator profile; commands on the box went through
SSM Run Command (no secret value on a command line or in output); the Google put (B4) ran
in an interactive SSM session, values typed at hidden prompts.

Fixes Stage B needed, each a PR merged with every CI check green:

- #42: SES refused the Easy DKIM identity with an empty `dkim_signing_attributes` block
  (`next_signing_key_length` now named), and `rds.force_ssl` showed a change on every plan
  (`apply_method = "pending-reboot"`, as RDS stores PostgreSQL 16's default).
- #44: the repository uses GitHub's immutable OIDC subject, so the images role now trusts
  `repo:arulster17@<owner id>/loom@<repo id>:environment:platform-images`.
- #46: `images.yml` checked the deploy bundle with `tar -tzf | grep -q`, which fails under
  `pipefail` once the listing is long.
- #47: the CloudWatch agent's config check called `ec2:DescribeTags` (no `cluster_name` in
  its Prometheus section), which the instance role does not allow; the agent never started.
- #48: H1 read `up{job}`, which the agent drops (an untyped internal metric); H1 now counts
  the datapoints of a gauge each service exports from start.

Also merged before the deploy: #43, the CloudWatch trim the user chose after A28 (the agent
sends only the dimension sets the alarms read).

| Item | What (spec §13, §10) | Result | Numbers | Release sha | Automated or manual, and who |
|---|---|---|---|---|---|
| B1 | `infra/aws/state` applied, `backend.hcl` written | pass (2026-12-02) | 5 resources (bucket `jacamar-tfstate-<account id>`, versioning, encryption, public-access block, policy); its local state kept by the user. The platform stack's `init` on the new backend was fresh (nothing to migrate) | main at the time (a6e4f25) | automated: Claude, user's yes |
| B2 | `terraform apply` of `infra/aws/platform`; budget and SNS subscription confirmed | pass (2026-12-02) | Plan identical to A28's (126 to add); first apply 124 of 126, the SES identity refused (fixed by #42, then 2 added); every later plan clean. Budget $75 created; SNS subscription confirmed by the user. Outputs read with `terraform output` (not copied here: they name the account) | a6e4f25, then 7fda969 (#42), a112961 (#44), 7704ad1 (#48: 3 alarms changed) | automated: Claude; SNS confirmation manual: user |
| B3 | DNS records resolve; SES identity verified | DNS pass; SES DKIM pending | 10 records added at Porkbun (A apex/`api`/`hooks` to the Elastic IP, CAA, MAIL FROM MX and SPF, DMARC, 3 DKIM CNAMEs), all resolve over public DNS. MAIL FROM verified; DKIM still `PENDING` at 19:10Z (the three CNAMEs resolve correctly over public DNS); account still in the SES sandbox, production access to be requested once verified | n/a | manual: user (records, request); checks: Claude |
| B4 | `loom-deploy secrets init`; every secret has a value | pass (2026-12-02) | `secrets init` generated 8 (internal-token, app-db-password, auth, redis, pod-ca, poolmgr-client, grafana, poolmgr-ssh). Stripe put by the user at hidden prompts; SES SMTP put from a new `loom-ses-smtp` key piped into the release's derivation (never printed). Every secret has a value except, by design, `pod-ca-next` and `serving-runpod-key` (M3) and `poolmgr-runpod-key`, `poolmgr-lease-writer` (M4). Google put later the same day: the user made a Google Cloud project (External consent screen in Testing, a Web client with redirect URI `https://jacamar.dev/api/auth/callback/google`), and `google_id` and `google_secret` were merged into `loom/platform/auth` on the box in an interactive SSM session (runbook-platform.md §4 step 2); its keys are now `auth_secret`, `google_id`, `google_secret`. A full apply of 2b2c7fd at 20:35:07-20:35:33Z recreated only `web`; `/signin` shows "Continue with Google" and `/api/auth/providers` lists `nodemailer` and `google`. B24's hand check still to do. Not checked here: that the user's principal cannot read them | a79c1ba; Google: 2b2c7fd | automated: Claude; Stripe and Google manual: user |
| B5 | Images built by the workflow, pushed by digest | pass (2026-12-02) | Run 46895626148 after two failed runs (OIDC subject, #44; bundle check, #46): six images by digest, release files and manifest in the releases bucket (the second failed run had pushed six images tagged a112961 that no release uses). Release 2: run 46948038730 at 2b2c7fd (main, CI green), success in 5m23s; its manifest (`releases/<sha>.json`) uploaded 19:14:30Z. Against a79c1ba: billing, caddy, gateway, migrate, poolmgr and web new; redis, prometheus and grafana unchanged; 12 migrations in both; `compose.prod.yml` identical (sha256) | a79c1ba; 2b2c7fd | automated: workflow dispatched by Claude with the user's yes (a79c1ba), by the user (2b2c7fd) |
| B6 | First deploy, every service healthy in production mode | pass (2026-12-02) | Staging certificates first (Let's Encrypt staging on all three names), then production (Let's Encrypt YE1/YE2). `loom_app` created, 8 services healthy in order; `LOOM_ENV` absent; `https://jacamar.dev/signin` title "Sign in · Jacamar", trusted certificate. 12 migrations as `loom_owner` (the deploy's migrate step). CloudWatch agent running with the release's config plus #47's `cluster_name`, installed on the box outside a79c1ba (redeploying a79c1ba's agent config would undo it; the next release ships it); 27 `Loom/Platform` metrics, every series §6.9 names. P3, G3, S5 and H1 (after #48) OK; P1b in ALARM with actions off, as in M3 (the reaper is disabled). Release 2 (2b2c7fd): full apply 19:31:49-19:34:05Z, exit 0, services updated in order billing, gateway, poolmgr, web, caddy, prometheus, grafana; 0 new migrations; redis left running from a79c1ba (its `redis.conf` is bind-mounted from `releases/a79c1ba`, so that directory stays); `LOOM_ENV` absent; metrics ports 9100-9102 answer 200. Agent config then reinstalled from `releases/2b2c7fd` (`cloudwatch-agent.json`, `cloudwatch-prometheus.yml`) at 19:34:47Z: running and configured, `cluster_name` present, the only change from the hand config the dropped `up` declaration, so the agent config now comes from the release. Ten minutes on: only P1b in ALARM, no alarm state change since the deploy, 27 metrics, every dimension set receiving about one datapoint a minute | a79c1ba; 2b2c7fd | automated: Claude (Run Command) |
| B7 | Stripe sandbox: restricted key, `expires_at`, retry schedule recorded | partly | Sandbox "Jacamar": restricted key with Checkout Sessions write only; webhook `https://hooks.jacamar.dev/stripe/webhook`, snapshot payloads, API version 2026-11-18.endive, the five §8.2 events. Live checks (session `expires_at`, retry schedule, resend limit) still to do | n/a | manual: user |
| B10-B19: m3-0 | M1's flow through the public URLs | not run | not run | not run | not run |
| B10-B19: m3-b | Revoked key refused within 5 s | not run | not run | not run | not run |
| B10-B19: m3-d | Gateway added overhead p50 under 10 ms; Caddy + TLS hop reported | not run | not run | not run | not run |
| B10-B19: m3-g | Stripe checkout, duplicate, old `t`, resend, refunds | not run | not run | not run | not run |
| B10-B19: m3-s | Missed delivery and resend | not run | not run | not run | not run |
| B10-B19: m3-h | Exposure (`--external`) | pass (2026-12-02) | Run from the operator's Windows laptop at 20:36:57Z: PASS in 102.7 s, 15 routes checked, TLSv1.3 on `jacamar.dev`, `api.jacamar.dev` and `hooks.jacamar.dev`. Evidence file kept outside the repo | 2b2c7fd | automated: Claude |
| B10-B19: m3-i | No prompt, completion or key in container logs | not run | not run | not run | not run |
| B10-B19: m3-p | P4: gateway healthy before poolmgr; older gateway refused | not run | not run | not run | not run |
| B10-B19: m3-x | Containers cannot reach the instance metadata service | not run | not run | not run | not run |
| m3-a | Alarm routes: `set-alarm-state` on each alarm; each metric present | not run | not run | not run | not run |
| B20 | `docs/runbook-pod-ca.md` (M4-1: add, switch, drop) executed once under load; no request fails for a trust reason; failures after each manager recreate recorded with step and cause | not run | not run | not run | not run |
| Cost | Spec §14 checked a day after the apply: `IncomingBytes` of `/loom/platform` and `/loom/platform/prometheus` (namespace `AWS/Logs`) and the metric count of `aws cloudwatch list-metrics --namespace Loom/Platform`; §14 corrected to match | not run | not run | not run | not run |
| B21 | (optional) RDS point-in-time restore | not run | not run | not run | not run |
| B22 | Teardown or keep (D8) | not run | not run | not run | not run |
| B23 | Webhook secret roll (T15) | not run | not run | not run | not run |
| B24 | Magic-link and Google sign-in by hand | not run | not run | not run | not run |
| B25 | H3 end to end: stop Caddy, ALARM and OK emails | not run | not run | not run | not run |
| B26 | m3-i's CloudWatch half and m3-p's refusal re-run with plain `aws` | not run | not run | not run | not run |
