# Phase 1 M3 acceptance

M3 is the AWS control plane: the web app, gateway, billing and pool manager on one box
behind Caddy, a Postgres on RDS, Terraform for all of it, deploy tooling, Stripe test-mode
webhooks and the pod PKI ([phase1-m3-spec.md](phase1-m3-spec.md); plan §13 in
[phase1-runpod-plan.md](phase1-runpod-plan.md)). It has two stages:

- **Stage A** is free and offline: code, tests, runbooks and Terraform checked without
  AWS credentials. It is built and recorded below.
- **Stage B** spends money: `terraform apply`, DNS, the deploy and the live acceptance
  (B1-B26), then teardown or keep. The user gave its yes on 2026-12-02 with its cap (spec §14:
  $25 over a 14-day window, inside a $75 a month AWS budget). On 2026-12-02 the live
  acceptance passed B10-B19 apart from m3-a (one full box run at release 7b07406, plus m3-h
  from the laptop at 2b2c7fd and again at 7b07406); B25 and B26 earlier the same day at
  2b2c7fd; B23 across both (roll and apply at 2b2c7fd, last resend at 7b07406). B1, B2, B5
  and B6 passed. Two items are **partly** (corrected 2026-12-05 under the user's rule of
  that day, "i am very against having explained misses if the test is not good": a row
  whose pass rule names a check that was not made is not a pass); each row says what
  closes it:
  - B7: the sandbox's retry schedule was measured on 2026-12-07 for one failing delivery
    (3 attempts, then Stripe's "All delivery attempts have failed"). Its row's two close
    items are not measured yet: (1) Stripe's resend limit (one resend a day, still
    running) and (2) a second failing delivery, timed the same way, also gets exactly 3
    attempts and Stripe's "All delivery attempts have failed", with no later attempt
    reaching the gateway in the 24 h after its 3rd attempt.
  - B20 (7b07406): the proxy half was read only up to each gate, because each recreated
    manager deleted its pods' `proxy.log`; and the gateway half could not show a trust
    failure, because the gateway's `upstream attempt failed` line logs only the
    exception's class (`ConnectError`), never the TLS reason.

  m3-a was partly from 2026-12-05 (P1a and P1b could send no mail in M3, their actions off
  by design, and H2's mail of 2026-12-02 was recorded as sent by SNS, not as received) and
  **passed on 2026-12-06** (box at 9cf1e8d): the operator, with the user's yes, set P1a,
  P1b and H2 to ALARM (`set-alarm-state` at 19:49:20-22Z; the alarm history shows the state
  changes at 19:49:21-23Z, each SNS publish Succeeded), and each one's ALARM mail arrived
  in the ops inbox at 19:49:21-24Z; with the metrics and the 22 other alarms' mails of
  2026-12-02, every check of its pass rule is made (the row has the evidence).

  B4 was partly from 2026-12-05 (the check that the user's principal cannot read the
  secrets had been left out), **failed on 2026-12-06** at 19:42Z (the 14 secrets of
  `secrets.tf` refused both of the user's profiles, but the 15th, the RDS-managed master
  user secret, had no resource policy and `loom-admin` could read it), and **passed on
  2026-12-06** at 21:29:52Z after the fix: PR #81 (a resource policy on the master
  secret), applied about 21:28Z with the user's yes from main at 8e01d60; the re-check
  (box at 9cf1e8d) found all 15 secrets with a current version and refused by both
  profiles, 30 of 30 (the row has the evidence). The instance role's own read of the
  master secret (`loom-deploy`'s migrate) is next exercised at the next deploy; that is
  not part of B4's pass rule.

  So M4's prerequisite P1 ("B1-B26 passed", `docs/phase1-m4-spec.md` §2) is not met until
  B7 and B20 pass, as written. On 2026-12-07 the user changed P1 for B7 only ("why though.
  can we continue dev assumign b7 behaves? i dont want to wait weeks for this";
  `docs/PLAN.md`, Decisions, "P1 and B7 (2026-12-07)"; the scope, as the operator told it
  back to the user the same day, and no wider: M4 may run before B7 passes; B7 stays
  recorded as partly until the B7 session actually measures it; B20 is still required
  before the paid M4 runs; if B7's measurement later shows a problem, it is fixed in
  billing, and M4's results don't change). B7's status and what closes it: its row below,
  with no early pass. So P1 now waits for B20 only; the next M4 session also still needs
  M4's other prerequisites and, since the 9cf1e8d session failed C10 and C11, the rule for
  re-runs after a FAIL (CLAUDE.md, "Re-runs after a FAIL"). On 2026-12-03 B3 passed (SES
  DKIM verified), and B24 passed: its magic-link sign-in to a verified recipient, with the
  mail's sender and link checked (its Google half passed on 2026-12-02), and so did the
  cost check (spec §14 corrected to the measured log volume and metric count: about $68 a
  month, $68.04) and B21 (the optional RDS point-in-time restore drill, runbook-platform
  §11). B22 is keep: the site stays up. Not a B item: SES production access was requested
  by the user in the SES console and granted on 2026-12-03 (transactional; 50,000 mails a
  day, 14 a second), so sign-in mail now reaches any address, not only verified ones. The
  table at the end has each result.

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
Since 2026-12-05 (gate audit 2.18) an ignore entry alone no longer passes: an entry mutes
a check in a whole file, so it also muted resources added later with no review. The job
also runs trivy without the ignore file and checks its findings, per resource, against
`.github/terraform/trivy-findings.json`, where each is labelled as the user's 2026-11-19
acceptance (checked against the accepted tree, 2a52a13) or as pending, not reviewed (LM11).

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

**The cost check (2026-12-03).** A day after the apply, the two log groups took in about
1.47 GB a month ($0.73 ingestion, under $0.05 storage at 30-day retention) against §14's
guessed ~$1, and `Loom/Platform` held 29 metrics (27 plus 2 webhook results). Spec §14 is
now about $68 a month ($68.04), at most about $71 ($71.04); the cost row below has the
numbers.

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
in an interactive SSM session, values typed at hidden prompts. From the acceptance on,
"user" means the operator's steps (browser, Stripe dashboard, their own SSM session) and
"Claude" means Run Command and secret puts with the `loom-admin` profile, and the alarm,
mail and log checks. Evidence files (reports, gate output, load results) are kept outside
the repository.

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
- #50 (merged 22:11:13Z, release 3 = 7b07406): the two bugs the first full acceptance run
  found (below). The gateway now reads and drops the rest of the body before an early
  refusal (401/403, a 503 from the key lookup, routing's 404/405), at most
  `LOOM_MAX_BODY_BYTES` and 2 s (`DISCARD_BODY_S`), then refuses at once as before;
  contracts §8 says so. m3-g makes one API request for its payer org before the checkout,
  and the M3 runner prints each item's notes.

Also merged before the deploy: #43, the CloudWatch trim the user chose after A28 (the agent
sends only the dimension sets the alarms read).

**The first full acceptance run** (release 2b2c7fd, about 20:58-21:16Z, `loom-deploy
acceptance` exit 1): 6 of its 8 box items passed; m3-b and m3-g failed (m3-h, which runs
only from outside, had passed from the laptop at 20:36:57Z). It found two bugs:

- m3-b, a platform bug: the gateway refused (401/403, a 503 from the key lookup, and
  routing's 404/405) before it read the request body. Behind Caddy, such a refusal could
  reach the client cut off while Caddy was still forwarding the body ("aborting with
  incomplete response"; reproduced afterwards from outside in 2 of 120 invalid-key POSTs).
- m3-g, a test bug: billing refreshes the Redis credit only for an org already loaded there,
  and m3-g's fresh payer org had never used the API, so its "Redis credit equals Postgres"
  check read no key.

Release 3 (7b07406, #50) was built and deployed (B5, B6), and the full run repeated. All
eight box items passed (the B10-B19 rows) in one full `loom-deploy acceptance --p4-release
2b2c7fd9770c05e25e0880ce2711c0bc00d645d7` (no `--only`) at 7b07406, started 22:34:03Z,
about 19 minutes of item time, `loom-deploy` exit 0, with the user present for the
operator steps. Its `report.json` has every box item
PASS and its `host.json` has m3-p `ok: true` ("refused, naming the gateway; poolmgr not
recreated"). Box mode runs every item but m3-h, which runs only with `--external`
(`services/devstack/src/loom_devstack/m3_acceptance.py:22,93-94`): m3-h passed separately
from the laptop, at 2b2c7fd (20:36:57Z) and again at 7b07406 (23:32:50Z). Afterwards
`/app/.venv/bin/loom-billing stripe-event list --unapplied` in the billing container showed no unapplied event (the
first try, `loom-billing` without the path, failed: it is not on the container's `PATH`).
Every acceptance result below after release 3's apply (22:27:49Z) is at 7b07406; the
acceptance items run before it (the first full run, m3-h's first run, m3-a's run of
2026-12-02, B23's roll, B25, B26) are at 2b2c7fd; m3-a's mail test and B4's secret checks
of 2026-12-06 ran with the box at 9cf1e8d. Each row names its release.

Cleanup after the acceptance (2026-12-02/03): the user revoked the test keys `b20-1` and
`b20-2` (both refused with 401 on `/v1/chat/completions`, checked by Claude); the local key
and CA folders were deleted; PR #51 (these results) was merged 2026-12-03 00:28:23Z.

| Item | What (spec §13, §10) | Result | Numbers | Release sha | Automated or manual, and who |
|---|---|---|---|---|---|
| B1 | `infra/aws/state` applied, `backend.hcl` written | pass (2026-12-02) | 5 resources (bucket `jacamar-tfstate-<account id>`, versioning, encryption, public-access block, policy); its local state kept by the user. The platform stack's `init` on the new backend was fresh (nothing to migrate) | main at the time (a6e4f25) | automated: Claude, user's yes |
| B2 | `terraform apply` of `infra/aws/platform`; budget and SNS subscription confirmed | pass (2026-12-02) | Plan identical to A28's (126 to add); first apply 124 of 126, the SES identity refused (fixed by #42, then 2 added); every later plan clean. Budget $75 created; SNS subscription confirmed by the user. Outputs read with `terraform output` (not copied here: they name the account) | a6e4f25, then 7fda969 (#42), a112961 (#44), 7704ad1 (#48: 3 alarms changed) | automated: Claude; SNS confirmation manual: user |
| B3 | DNS records resolve; SES identity verified | pass (DNS 2026-12-02; SES 2026-12-03) | 10 records added at Porkbun (A apex/`api`/`hooks` to the Elastic IP, CAA, MAIL FROM MX and SPF, DMARC, 3 DKIM CNAMEs), all resolve over public DNS. DKIM was still `PENDING` at 19:10Z and at about 21:20Z on 2026-12-02 (the three CNAMEs resolved correctly over public DNS). Just after 00:00Z on 2026-12-03, `aws sesv2 get-email-identity` for the domain (read-only profile): `DkimAttributes.Status` `SUCCESS`, `MailFromDomainStatus` `SUCCESS`, `VerifiedForSendingStatus` `true`. SES production access is not part of B3: `get-account` shows `ProductionAccessEnabled` `false`, no review requested yet; it stays a separate to-do (the user requests it in the SES console, use case transactional sign-in mail, runbook-platform §3), needed before real users get sign-in mail. Requested and granted on 2026-12-03 (the user, in the SES console; granted at once): `get-account` shows `ProductionAccessEnabled` `true`, review `GRANTED`, mail type `TRANSACTIONAL`, quota 50,000 a day at 14 a second | n/a | manual: user (records); checks: Claude |
| B4 | `loom-deploy secrets init`; every secret has a value, none readable by the user's principal | pass (2026-12-06; FAIL earlier the same day; corrected from pass to open on 2026-12-05) | `secrets init` generated 8 (internal-token, app-db-password, auth, redis, pod-ca, poolmgr-client, grafana, poolmgr-ssh). Stripe put by the user at hidden prompts; SES SMTP put from a new `loom-ses-smtp` key piped into the release's derivation (never printed). On 2026-12-02 four had no value yet, by design: `pod-ca-next` and `serving-runpod-key` (M3), `poolmgr-runpod-key` and `poolmgr-lease-writer` (M4); by 2026-12-06 each has one (below). Google put later the same day: the user made a Google Cloud project (External consent screen in Testing, a Web client with redirect URI `https://jacamar.dev/api/auth/callback/google`), and `google_id` and `google_secret` were merged into `loom/platform/auth` on the box in an interactive SSM session (runbook-platform.md §4 step 2); its keys are now `auth_secret`, `google_id`, `google_secret`. A full apply of 2b2c7fd at 20:35:07-20:35:33Z recreated only `web`; `/signin` shows "Continue with Google" and `/api/auth/providers` lists `nodemailer` and `google`. B24 passed (B24 row): its Google half on 2026-12-02, its magic link on 2026-12-03, once SES was verified. **History.** Recorded pass on 2026-12-02; corrected 2026-12-05: the row said pass without the check that the user's principal cannot read the secrets, which spec B4 requires. **The check** (runbook-platform.md §4), with each of the operator's profiles (`loom-admin`, `loom-readonly`): positive controls first, `aws sts get-caller-identity` (the expected principal) and `aws secretsmanager list-secrets` (all 14 secrets of `infra/aws/platform/secrets.tf`); then for each secret, `describe-secret` lists an `AWSCURRENT` version in `VersionIdsToStages` (B4's "every secret has a value"; `pod-ca-next` holding `{}` counts), and `get-secret-value --query ARN --output text` fails with `AccessDeniedException`. Only that error counts: any other answer (`ResourceNotFoundException`, an expired token, a region error) does not count for that secret. A read that is wrongly allowed still sends the value to the client (`--query` trims only the printout), so only error codes are recorded. **FAIL, measured 2026-12-06 at 19:42:22Z** (main at 49f9acc, box release 9cf1e8d; read-only calls, no value printed or kept): with each profile the positive controls passed, and each of the 14 listed exactly one `AWSCURRENT` version and refused `get-secret-value` with `AccessDeniedException` (28 of 28). The platform also has a 15th secret that `secrets.tf` did not cover: the RDS-managed master user secret (`rds!db-...`; spec §5.2's rds row; §14 counts it, "plus the master secret RDS manages"). It had no resource policy (`get-resource-policy` with `loom-readonly` returned none): `loom-readonly` got `AccessDeniedException`, but **`loom-admin`'s `get-secret-value` succeeded** (only the ARN query ran; the value was neither printed nor kept). So B4 failed: the user's admin principal could read the database master secret. **Fix:** PR #81 (`aws_secretsmanager_secret_policy.rds_master` in `secrets.tf`, the same kind of policy as the 14), merged 2026-12-06, applied about 21:28Z with the user's yes from main at 8e01d60 (Terraform 1.16.7; the plan with `loom-readonly` showed 1 to add, 0 to change, 0 to destroy; `loom-admin` applied the saved plan). **PASS, re-check 2026-12-06T21:29:52Z** (box release 9cf1e8d), with each of `loom-admin` and `loom-readonly`: `sts get-caller-identity` gave the expected principal; for all 15 secrets (the 14 of `secrets.tf` and the master secret, its ARN from `aws rds describe-db-instances --db-instance-identifier loom-platform --query 'DBInstances[0].MasterUserSecret.SecretArn'`), `describe-secret` listed exactly one `AWSCURRENT` version and `get-secret-value --query ARN` failed with `AccessDeniedException`: 15 of 15 per profile, 30 of 30 in all. `get-resource-policy` on the master secret (`loom-readonly`) shows the Sids `OnlyTheReaderRoleReads` and `TheReaderRole`. `list-secrets` with `loom-readonly` at 2026-12-07T04:30:49Z lists the same 15 platform secrets (14 `loom/platform/*`, one `rds!db-...`). The earlier FAIL stays recorded; the pass is the re-check after the product fix. Outside B4's pass rule: the instance role's own read of the master secret (`loom-deploy`'s migrate) is next exercised at the next deploy. Outside B4 (not platform secrets), seen 2026-12-06: the bench's `loom/hf-token` is readable by `loom-admin`; `loom/runpod-reaper-api-key` is not | a79c1ba; Google: 2b2c7fd; check: 49f9acc (box 9cf1e8d); re-check: main 8e01d60 applied (box 9cf1e8d) | automated: Claude; Stripe and Google manual: user; PR #81's apply: the user's yes |
| B5 | Images built by the workflow, pushed by digest | pass (2026-12-02) | Run 46895626148 after two failed runs (OIDC subject, #44; bundle check, #46): six images by digest, release files and manifest in the releases bucket (the second failed run had pushed six images tagged a112961 that no release uses). Release 2: run 46948038730 at 2b2c7fd (main, CI green), success in 5m23s; its manifest (`releases/<sha>.json`) uploaded 19:14:30Z. Against a79c1ba: billing, caddy, gateway, migrate, poolmgr and web new; redis, prometheus and grafana unchanged; 12 migrations in both; `compose.prod.yml` identical (sha256). Release 3: run 46982678434 at 7b07406 (main after #50, every CI check green), 22:13:11-22:18:17Z, success | a79c1ba; 2b2c7fd; 7b07406 | automated: workflow dispatched by Claude with the user's yes (a79c1ba), by the user (2b2c7fd, 7b07406) |
| B6 | First deploy, every service healthy in production mode | pass (2026-12-02) | Staging certificates first (Let's Encrypt staging on all three names), then production (Let's Encrypt YE1/YE2). `loom_app` created, 8 services healthy in order; `LOOM_ENV` absent; `https://jacamar.dev/signin` title "Sign in · Jacamar", trusted certificate. 12 migrations as `loom_owner` (the deploy's migrate step). CloudWatch agent running with the release's config plus #47's `cluster_name`, installed on the box outside a79c1ba (redeploying a79c1ba's agent config would undo it; the next release ships it); 27 `Loom/Platform` metrics, every series §6.9 names. P3, G3, S5 and H1 (after #48) OK; P1b in ALARM with actions off, as in M3 (the reaper is disabled). Release 2 (2b2c7fd): full apply 19:31:49-19:34:05Z, exit 0, services updated in order billing, gateway, poolmgr, web, caddy, prometheus, grafana; 0 new migrations; redis left running from a79c1ba (its `redis.conf` is bind-mounted from `releases/a79c1ba`, so that directory stays); `LOOM_ENV` absent; metrics ports 9100-9102 answer 200. Agent config then reinstalled from `releases/2b2c7fd` (`cloudwatch-agent.json`, `cloudwatch-prometheus.yml`) at 19:34:47Z: running and configured, `cluster_name` present, the only change from the hand config the dropped `up` declaration, so the agent config now comes from the release. Ten minutes on: only P1b in ALARM, no alarm state change since the deploy, 27 metrics, every dimension set receiving about one datapoint a minute. Release 3 (7b07406): full apply about 22:25-22:27:49Z, exit 0 (the gateway container started 22:26:44Z and ran unchanged through B20); `loom-deploy status`: release 7b07406, previous 2b2c7fd | a79c1ba; 2b2c7fd; 7b07406 | automated: Claude (Run Command); 7b07406's apply: the user (SSM session) |
| B7 | Stripe sandbox: restricted key, `expires_at`, retry schedule and resend limit recorded | partly (2026-12-02; retry schedule measured 2026-12-07 for one failing delivery; still open: its close items (1) and (2)) | Sandbox "Jacamar": restricted key with Checkout Sessions write only; webhook `https://hooks.jacamar.dev/stripe/webhook`, snapshot payloads, API version 2026-11-18.endive, the five §8.2 events. Session: Workbench > Logs, `POST /v1/checkout/sessions` of m3-s's $5 checkout (made by billing with the restricted key; credited by `evt_1UiMEmREZMRHwbNMokXQzEUz` at 22:52:55Z): request `expires_at` 1796254814 (23:40:14Z), response `created` 1796251214 (22:40:14Z), exactly +3600 s; request `adaptive_pricing.enabled` = `false` (as the code sets them, `services/billing/src/loom_billing/stripe_api.py:124,126`, `SESSION_TTL_S = 3600` at `:32`). Retry schedule, first seen in both m3-s runs (2026-12-02): the first delivery got 502 (billing stopped), and Stripe retried by itself about 14-16 s later (on our side, Caddy's 502 lines: 21:05:06.204Z → 21:05:20.599Z, 14.4 s; 22:42:57.016Z → 22:43:13.338Z, 16.3 s); the dashboard then showed "next retry in 50 minutes" and "51 minutes", which is Stripe's stated plan, not a timed attempt (the operator's resend credited the event first). **Retry schedule measured 2026-12-07** (see "B7 in detail" below the table): one failing delivery to a temporary sandbox endpoint (`we_1UjtkaREZMRHwbNMWh8iMofA`, `https://api.jacamar.dev/v1/completions`, subscribed only to `product.created`; event `evt_1UjtkgREZMRHwbNMdANfndRt`, created 04:42:14Z) got 3 attempts, the first delivery and 2 automatic retries, each answered 401 `invalid_api_key` and timed by the gateway's own `rejected` line: 04:42:14.881Z, 04:42:31.486Z (+16.605 s), 05:42:37.651Z (+1 h 0 min 6.165 s). Each matched an attempt in Stripe's dashboard to the second; the dashboard listed exactly those 3, each "401 ERR" with "Delivery status: Failed, All delivery attempts have failed" and no next retry; no 4th attempt reached the gateway in the 17 h 35 min from 05:42:37Z to the endpoint's deletion (23:17:35.552-23:17:36.044Z). The 60-minute second retry and m3-s's stated 50-51 minutes are recorded side by side, not reconciled. Resend limit so far: one resend, 2026-12-07T04:15:25.9Z, of `evt_1UiKf3REZMRHwbNM5UW2x4fC` (created 2026-12-02T21:01:57Z) to the real endpoint at age 4 d 7 h 13 min: accepted, billing `duplicate` at 04:15:26.616Z. Not measured: the resend limit, no refusal seen yet (spec B7 requires it in the runbook; §8.5 and §8.10 rely on it); whether a second failing delivery, timed the same way, also gets exactly 3 attempts and Stripe's "All delivery attempts have failed", with no later attempt reaching the gateway in the 24 h after its 3rd attempt (one failing delivery was timed); the attempt times at the first temporary endpoint, `https://hooks.jacamar.dev/b7-retry-test` (no log of ours records them, and its dashboard list was not read); live mode's retry schedule and resend limit (B7 is a sandbox item). Of these, only the first two are close items; the other two are recorded as not measured. To close: (1) the resend limit, by resending one of the sandbox's oldest events to the real endpoint (billing answers `duplicate`, harmless) at a fixed interval and recording the event's age at the last accepted resend and at the first refused one; Stripe's refusal must be seen (its documentation is not a measurement); running since 2026-12-07, one resend a day, every 3 h near ages 15 d and 30 d, then written into `docs/runbook-stripe.md`; (2) a second failing delivery, timed the same way, also gets exactly 3 attempts and Stripe's "All delivery attempts have failed", with no later attempt reaching the gateway in the 24 h after its 3rd attempt ("the same way": a temporary sandbox endpoint on a path whose non-2xx answer our own log times, during a quiet window, with the user's yes, deleted afterwards). This (2) was set on 2026-12-07, after the measurement above, in place of the row's earlier (2), "watching one failing delivery until Stripe stops retrying and recording every attempt's time", which that measurement made once; it is stricter, so that one delivery is not taken for the sandbox's schedule. Corrected 2026-12-05 from "pass" (dd38be4 had moved it there from "partly ... resend limit still to do"): the row passed while a measurement its pass rule names was missing | 2b2c7fd (first m3-s); 7b07406 (session, second m3-s); 2026-12-07: the Stripe sandbox, timed by the live box's gateway | manual: user (sandbox, Workbench logs); 2026-12-07: Claude (the B7 session: Stripe CLI writes in the sandbox, the gateway log reads), the user (the yes for the `api.` endpoint, the dashboard read) |
| B10-B19: m3-0 | M1's flow through the public URLs | pass (2026-12-02) | Warm-up 29.2 s (qwen3-8b), 28.8 s (llama-3.3-70b-instruct-fp8); signup credit $5; 6 requests; engine and database tokens equal (8B prompt 84, completion 63; 70B prompt 62, completion 48); cost 117 micro-dollars, balance after 4,999,883; ledger posted after 60.1 s; the web app shows "$0.000117 used, balance $5.00". 122.8 s. Also passed in the first run (2b2c7fd) | 7b07406 | automated |
| B10-B19: m3-b | Revoked key refused within 5 s | pass (2026-12-02) | Revoked key refused 0.149 s after the revoke click (0.01 s after the revoke response; the revoke request took 0.139 s); 76 polls, all 401; suspended org refused after 0.102 s. Failed in the first run (2b2c7fd): a refusal cut off behind Caddy, the gateway bug fixed in #50 | 7b07406 | automated |
| B10-B19: m3-d | Gateway added overhead p50 under 10 ms; Caddy + TLS hop reported | pass (2026-12-02) | 400 pairs: direct p50 11.696 ms, through the gateway 17.99 ms, overhead p50 6.294 ms (p90 7.981 ms; paired difference p50 6.228 ms); in the gateway, pre-dispatch mean 1.531 ms and settle mean 1.327 ms; Caddy + TLS hop p50 0.983 ms (reported, not gated); public `/v1/models` p50 1.818 ms | 7b07406 | automated |
| B10-B19: m3-g | Stripe checkout, duplicate, old `t`, resend, refunds | pass (2026-12-02) | $10 paid with the test card, credited after 63.1 s by `evt_1UiM9SREZMRHwbNMUuzXPVAk` (one purchase of 10,000,000 micro-dollars); duplicate, old-`t` post and resend as specified; refunds of $4 and $6, two `charge.refunded` deliveries answered 200 (22:39:56Z, 22:40:08Z). The old-`t` post set S2b to ALARM at 22:38:31Z (test-caused; mail sent). Failed in the first run (2b2c7fd): the test read the payer's Redis credit before the org was loaded there, fixed in #50 | 7b07406 | automated; operator steps (pay, resend, two refunds): user |
| B10-B19: m3-s | Missed delivery and resend | pass (2026-12-02) | Billing stopped, the $5 checkout paid, delivery missed; billing healthy again after 10.3 s; credited once by the operator's resend of `evt_1UiMEmREZMRHwbNMokXQzEUz` (not by Stripe's retry; credited 22:52:55Z). Alarm mails during the run: S5 22:41:55Z, H3 22:47:39Z, H1 (billing) 22:50:07Z, each sent by SNS. Stripe's retry times: B7 | 7b07406 | automated; operator steps (pay, resends): user; alarm history and mails: Claude |
| B10-B19: m3-h | Exposure (`--external`) | pass (2026-12-02), twice | Run from the operator's Windows laptop at 20:36:57Z: PASS in 102.7 s, 15 routes checked, TLSv1.3 on `jacamar.dev`, `api.jacamar.dev` and `hooks.jacamar.dev`. Re-run at release 3 (the gateway's 404/405 handling changed in #50), started 23:32:50Z: PASS in 102.5 s, 15 routes, TLSv1.3 on all three names. Evidence files kept outside the repo | 2b2c7fd; 7b07406 | automated: Claude |
| B10-B19: m3-i | No prompt, completion or key in container logs | pass (2026-12-02) | 9 containers, 3,434 log lines, 21 strings searched, 0 hits. The CloudWatch half is B26 | 7b07406 | automated |
| B10-B19: m3-p | P4: gateway healthy before poolmgr; older gateway refused | pass (2026-12-02) | Deploy log: apply start at line 135, gateway ok at 147, poolmgr start at 148; `host.json` m3-p `ok: true`, the refusal of `apply --only poolmgr` (older gateway, `--p4-release 2b2c7fd`) naming the gateway, poolmgr not recreated. The plain-`aws` re-run is B26 | 7b07406 | automated |
| B10-B19: m3-x | Containers cannot reach the instance metadata service | pass (2026-12-02) | IMDS blocked (`TimeoutError`) from the acceptance, gateway, billing and poolmgr containers; 13.0 s | 7b07406 | automated |
| m3-a | Alarm routes: `set-alarm-state` on each alarm, its mail arrives; each metric present | pass (2026-12-06; reopened 2026-12-05) | Metrics (2026-12-02): 29 metrics in `Loom/Platform` at 21:23Z (the 27 at start plus 2 Stripe `result` series); the agent's log streams under `/loom/platform/prometheus` live. Mails, 2026-12-02 (2b2c7fd): all 25 alarms set to ALARM 21:23-21:27Z; the 22 others with actions each sent an ALARM mail, each found in Gmail. P1a and P1b sent none that day (their actions were off in M3 by design, spec §5.3). H2 (system status check), fired last at 21:27:18Z: SNS sent, and the recover action reported "completed successfully", but no recovery happened (same LaunchTime 2026-12-02T11:28:54Z, status checks ok, SSM online, the site answering 200); its mail that day was recorded only as sent by SNS. P3 last changed state at 21:24:24Z (this test) and S2a was OK from 21:28:05Z. Mails, 2026-12-06 (box 9cf1e8d; the operator, with the user's yes): P1a and P1b have had their actions on since M4's platform apply (2026-12-05). The operator ran `aws cloudwatch set-alarm-state --state-value ALARM` (us-east-1) on P1a, P1b and H2 at 19:49:20-22Z; the alarm history (read with `loom-readonly`) shows the OK→ALARM changes of P1a (`loom-platform-p1a-serving-reaper-errors`) at 19:49:21.486Z, P1b (`loom-platform-p1b-serving-reaper-not-running`) at 19:49:22.355Z and H2 (`loom-platform-h2-system-status-check`) at 19:49:23.256Z, and for each the SNS publish to `loom-platform-alerts` with actionState Succeeded, at 19:49:21.552Z, 19:49:22.386Z and 19:49:24.292Z. The ops inbox (ops@jacamar.dev, forwarded to the ops Gmail) received each alarm's ALARM mail from no-reply@sns.amazonaws.com: P1a's `ALARM: "loom-platform-p1a-serving-reaper-errors" in US East (N. Virginia)` at 19:49:21Z, P1b's `ALARM: "loom-platform-p1b-serving-reaper-not-running" in US East (N. Virginia)` at 19:49:22Z, and H2's `Status Check Alarm: "loom-platform-h2-system-status-check" in US East (N. Virginia)` (the form CloudWatch uses for status-check alarms) at 19:49:24Z, its body saying the alarm entered ALARM with the reason `m3-a mail test 2026-12-06 (operator, user yes)`. H2's second action, EC2 recover, is recorded as "Action completed successfully" at 19:49:24.269Z with no visible effect: instance i-07bd480ac77b290a8 kept LaunchTime 2026-12-02T11:28:54Z, so it was neither restarted nor migrated; at 19:52:01Z it was running with its system, instance and attached-EBS status checks all ok, no scheduled events, SSM Online (last ping 19:50:33Z), and https://jacamar.dev redirected (307) to /signin, which returned 200. The instance's real system status check was ok, so this shows the recover action attached and accepted, not a real recovery (a recovery is not part of m3-a's pass rule). Each alarm went back to OK at its next evaluation: P1a 19:50:15Z, P1b 19:50:27Z, H2 19:50:42Z. The pass rule (§10: "`set-alarm-state` on each alarm -> email arrives", and each metric present) holds for all 25 alarms: the metrics and the 22 others' ALARM mails on 2026-12-02, P1a's, P1b's and H2's ALARM mails on 2026-12-06. The OK mails are outside the pass rule and are not counted: most were found on 2026-12-02; on 2026-12-06 none was looked for. History: recorded "pass" on 2026-12-02; corrected 2026-12-05 from "pass" under the user's rule, because three ALARM mails had not arrived or had no inbox record (P1a's and P1b's, their actions off in M3, and H2's, recorded only as sent by SNS); closed on 2026-12-06 by the test above | 2b2c7fd (2026-12-02); box 9cf1e8d (2026-12-06) | manual: Claude on 2026-12-02 (`set-alarm-state` with `loom-admin`, metric and log checks, Gmail); the operator on 2026-12-06 (`set-alarm-state` with the user's yes, the alarm history read with `loom-readonly`, the ops Gmail) |
| B20 | `docs/runbook-pod-ca.md` (M4-1: add, switch, drop) executed once under load; no request fails for a trust reason; failures after each manager recreate recorded with step and cause | partly (2026-12-02) | See "B20 in detail" below the table. Gateway half: 0 trust-reason lines over the whole run (CloudWatch), but that filter cannot match the gateway's failure line: `upstream attempt failed` carries only `type(e).__name__` (`services/gateway/src/loom_gateway/proxy.py`, `_failed`, called with the class name for every `httpx.HTTPError`), and a pod certificate the gateway rejects raises `httpx.ConnectError`, which reads the same as a refused connection; so the gateway half is not measured either, and the 252 `ConnectError` lines were ruled "not trust" by their timing, not by a reason. Proxy half: 0 handshake failures in what was read, but each pod set's `proxy.log` was read only from its start to the gate that read it, and the lines it wrote between that gate and the next recreate were deleted with its directory ("Caveat on the proxy half" below), so the proxy half is not measured for those spans. Three full applies, exit 0 each; the bundle went 1 CA (old) → 2 (old signs) → 2 (new signs) → 1 (new). Load: 32 batches, 3,200 requests: 1,540 × 200, 1,144 × 429, 264 × 503, 252 × 502; 3 of the 200s (one 70B stream per recreate) were cut mid-stream, so 1,537 completed; every failure falls in one of the three manager-recreate windows (pods die with the manager, then cold start), none for a trust reason. The new CA's key deleted from the laptop at 23:20:59Z. To close, both halves: (1) the gateway logs the TLS reason of an upstream failure (the exception's message and its cause chain, a gateway change), with a positive control in the same run: one handshake provoked against an untrusted CA and found by the same trust-reason filter; (2) a rollover under load whose proxy logs are read over the whole window, through either route: the manager keeps or archives a pod's `proxy.log` when it terminates the pod (a poolmgr change), or a follower per pod directory started as the directory appears (`tail -n +1 -f`, which follows the open file, so it keeps every line written before the directory is deleted), with a positive control: each copy holds its proxy's start line and its last line before the pod's termination. Corrected 2026-12-05 from "pass" | 7b07406 | manual, by the runbook: Claude (every secret put with `loom-admin`, step 2(a), the three applies and every gate by Run Command, the load from the laptop, CloudWatch checks), with the user's yes |
| Cost | Spec §14 checked a day after the apply: `IncomingBytes` of `/loom/platform` and `/loom/platform/prometheus` (namespace `AWS/Logs`) and the metric count of `aws cloudwatch list-metrics --namespace Loom/Platform`; §14 corrected to match | pass (2026-12-03) | Read at about 18:45Z, hourly sums from 2026-12-02 13:00Z: `/loom/platform` 7,335,354 bytes in 29 h (~253 KB/h, ~182 MB a month), `/loom/platform/prometheus` 49,990,186 bytes in 28 h (~1.79 MB/h, ~1.29 GB a month); ~1.47 GB a month, $0.73 ingestion + under $0.05 storage (30-day retention) against §14's guessed ~$1. 29 metrics in `Loom/Platform` (the 27 at start plus 2 Stripe `result` series; five results seen: bad_signature, credited, duplicate, signature_mismatch, stale_timestamp), the only custom namespace; 25 alarms. §14 now $68.04 a month (was $67.66), at most $71.04. Budget: actual $0.00 (billing lag or credits), forecast $1.99. Cost Explorer not called (it bills per request) | 7b07406 | manual: Claude (read-only AWS CLI) |
| B21 | (optional) RDS point-in-time restore | pass (2026-12-03) | By `docs/runbook-platform.md` §11, "Restore drill (B21, optional)". Restore window 2026-12-02T11:35:22Z to 2026-12-03T21:44:59Z (the latest restorable time); restore time 21:34:59Z. `loom-b21-restore-drill` requested 21:50:55Z (created 21:54:24Z), available 22:06:07Z: `db.t4g.micro`, 20 GB gp3, encrypted with the live instance's KMS key, subnet group `loom-platform`, security group `loom-platform-rds` (`sg-03352503953c5daa9`, the live instance's), parameter group `loom-platform-postgres16` in-sync, CA `rds-ca-rsa2048-g1`, private, single-AZ, deletion protection off, retention 0, Performance Insights and monitoring off, no managed secret, tags `loom:stack=platform`, `loom:drill=b21`, `Name`. Run Command `d1fb864b-9d0a-4f5c-8008-3640bb0ee71a` from the box, in the poolmgr container: session `loom_platform`, `loom_app`, PostgreSQL 16.13, read-only; TLSv1.3; rows (latest timestamp, each at or before the restore time): users 11 (2026-12-02T22:40:13Z), orgs 11 (22:40:13Z), api_keys 18 (22:36:22Z), ledger_transactions 53 (23:33:05Z), usage_events 3,281 (23:32:24Z), stripe_events 6 (22:52:55Z), serving_pods 11 (23:24:36Z); `B21 check: PASS`. Delete (no final snapshot, automated backups deleted) requested 22:06:50Z, wait ended 22:08:22Z. Step 9's events: restored from `loom-platform` to 2026-12-03 21:34:59 at 22:03:43Z, restarted 22:04:14Z, shutdown 22:06:55Z, deleted 22:08:17Z (no separate available event; available by the wait at 22:06:07Z). Afterwards: no `loom-b21*` instance or automated backup, no `loom:drill=b21` resource, the `loom:stack` RDS listing only `loom-platform`, which stayed `available` with deletion protection on. The instance existed about 17 min, from the request to the end of the wait (21:50:55Z to 22:08:22Z): about $0.006 at $0.019 an hour | 7b07406 (live) | manual: Claude, by the runbook, with the user's yes (2026-12-03) |
| B22 | Teardown or keep (D8) | keep | The site stays up after Stage B, no teardown (user, 2026-11-30); M4 runs on this box | 7b07406 (live) | decision: user |
| B23 | Webhook secret roll (T15) | pass (2026-12-02) | Secret rolled in the Stripe dashboard at about 21:55Z with a 1-hour overlap; the new `whsec_` put into `loom/platform/stripe` on the box at a hidden prompt (keys `secret_key`, `webhook_secret`); full apply of 2b2c7fd 21:57:03-21:57:39Z, exit 0, only billing recreated. Resend of `evt_1UiKf3REZMRHwbNM5UW2x4fC` inside the overlap (21:59:54Z): `duplicate`. After the old secret expired (about 22:56Z): a resend asked for at about 23:00Z never reached billing (nothing in billing's log 22:56-23:10Z); resent again, billing logged it at 23:10:49.653Z, `duplicate` (verified with the new secret alone). `loom_billing_stripe_webhooks_total{result=signature_mismatch}` (`Loom/Platform`): Maximum 0 and Sum 0 in every 15-minute period 21:55-23:15Z; S2a OK since 21:28:05Z, never left OK. No delivery failed its signature check | 2b2c7fd (roll, apply); 7b07406 (last resend) | manual: user (roll, put, apply, resends); checks: Claude (billing log, CloudWatch, S2a) |
| B24 | Magic-link and Google sign-in by hand | pass (Google 2026-12-02; magic link 2026-12-03) | Google: a second Google account signed in with Google on https://jacamar.dev and got the pending page; the admin signed in with Google (linked to the existing admin user) and approved it in `/admin`. Magic link: SES is still in the sandbox, so Claude made an SES email identity for the second account's address with `loom-admin` at 00:06:34Z (a verified recipient, runbook-platform §3); the user clicked AWS's verification mail, `VerifiedForSendingStatus` `true` at 00:25:40Z. In an incognito window the user asked https://jacamar.dev for an email link to that address, received "Sign in to jacamar.dev" and clicked it (about 00:28-00:30Z): `/dashboard`, signed in as that address, in the same org as its Google sign-in (balance $4.58, 0 API keys: `b20-1` and `b20-2` revoked). `get-send-statistics`: 2 delivery attempts in all (one each in the 00:00 and 00:15 buckets; not tied to individual requests here), 0 bounces, 0 complaints, 0 rejects. Mail check, from the user's screenshot of the received mail (received 00:26Z): From "Jacamar <no-reply@jacamar.dev>" (the product name, an address on the domain: the `ses:FromAddress` condition's `no-reply@<domain>`); the "Sign in" link's host `https://jacamar.dev/` (path `/api/auth/callback/nodemailer`, `callbackUrl` `https://jacamar.dev/dashboard`; token and address not copied here). The recipient identity stays while SES is in the sandbox (delete it after production access, or keep it) | Google: after 2b2c7fd's Google apply (20:35Z); magic link: 7b07406 | manual: user (both accounts, verification mail); recipient identity and SES checks: Claude |
| B25 | H3 end to end: stop Caddy, ALARM and OK emails | pass (2026-12-02) | Caddy stopped 21:30:35Z; H3 ALARM 21:37:39Z (7 min 4 s); Caddy started 21:39:13Z; H3 OK 21:43:39Z (4 min 26 s); both mails arrived (Gmail) | 2b2c7fd | manual: user (stop and start Caddy on the box); checks: Claude (H3 state, Gmail) |
| B26 | m3-i's CloudWatch half and m3-p's refusal re-run with plain `aws` | pass (2026-12-02) | Run after the first full run, before release 3. m3-i: one request through `https://api.jacamar.dev/v1` at 21:52:46Z with key `b20-1` (the second account's org) and a fresh canary (two earlier tries with other canaries got 503 while the model started). About 5 minutes later, `filter-log-events` on `/loom/platform`: 0 events for each of the 3 canaries, the canary prefix, a fragment of the completion, the key and its secret half; 69 events with no filter; positive control: the request's id is found (metadata only). m3-p: Run Command 22cfe92c-398c-4262-acf0-9bca36d76c94 at 21:53:34Z (`loom-deploy.py apply --only poolmgr --release <an older release>`): exit 2, the refusal naming the gateway, the poolmgr container id (1df43227b7d1...) the same before and after. Release 3's full run repeated m3-p's refusal through `loom-deploy acceptance` (m3-p row) | 2b2c7fd | manual: Claude (the request from the laptop, the CloudWatch search with the read-only profile, the Run Command with `loom-admin`); key made by the user |

### B7 in detail: the retry schedule (2026-12-07, Stripe sandbox)

Run by a separate Claude Code session for B7 only, from the user's PC; all times UTC.
Stripe's documentation is not a measurement here: only what was seen is recorded.

**Sandbox mode.** Stripe CLI v1.56.0 (Windows x86_64; zip SHA256 checked against the
release's checksums file), logged in by the user to the "Jacamar sandbox"
(`acct_1UiAxDREZMRHwbNM`). This CLI keeps its login in the Windows credential store, so
the handoff's `test_mode_api_key` check cannot be made on it. The substitute, the
session's own choice, approved by the user on 2026-12-07 at about 04:40Z for the remaining
writes ("Yes, use that check"): before each write, one read call that prints the CLI's
banner "Running in Jacamar sandbox · sandbox (acct_1UiAxDREZMRHwbNM)" and returns
`livemode: false`; `--live` and `--api-key` never passed. The first three writes were made
before that approval, under a weaker check that compared only the profile's `display_name`
(a label): resend 1 at 04:15:25.9Z (the one the resend-limit record counts), the `hooks.`
test endpoint at 04:15:39Z and the test customer (its event created 04:15:45Z). Each of
those three printed the sandbox banner and returned `livemode: false`. `livemode: false`
was seen on all 30 events read (the 29 from 2026-12-02 and the test customer's), on the
real endpoint, both temporary endpoints and the test customer; the B7 session's notes do
not record the test product's own `livemode`.

**Why the `api.` host.** `deploy/Caddyfile` has no `log` directive, and a request Caddy
answers with its catch-all `respond 404` leaves no line: a probe POST to
`https://hooks.jacamar.dev/b7-probe-20261207T040936Z` at 04:09:36Z got 404 and no line in
any stream of `/loom/platform`. `/stripe/webhook` is billing's (any query string still
reaches billing and raises S2a), and Stripe's public API has no path or field that lists
delivery attempts (checked against the CLI's commands and Stripe's OpenAPI spec
2026-11-18.endive). So, with the user's yes of 2026-12-07, the test endpoint pointed at
`https://api.jacamar.dev/v1/completions`: a POST without a key gets 401 `invalid_api_key`,
and the gateway logs each one as a `rejected` line (stream `loom-gateway-1`) with its own
`ts`. Probe: a keyless POST sent at 04:41:03.098Z was logged at 04:41:03.932Z. The line
holds no IP or user agent, and M4 sessions and acceptance runs also send keyless requests,
so a quiet window on `api.jacamar.dev`, with neither running, was kept from 04:40Z to the
endpoint's deletion at 23:17:36Z.

**Setup** (04:42Z; each write after the mode check passed, at 04:42:08.126Z and
04:42:14.250Z; first a read confirmed that no other endpoint subscribed to
`product.created` or `*`): endpoint `we_1UjtkaREZMRHwbNMWh8iMofA` created 04:42:08Z,
`https://api.jacamar.dev/v1/completions`, only `product.created`, enabled, `api_version`
null (the account's default), its signing secret never printed; test product
`prod_VlQbS68EONw5NI` ("B7 retry-schedule test product (Jacamar sandbox)", left in place)
created 04:42:14Z, which made event `evt_1UjtkgREZMRHwbNMdANfndRt` (`product.created`,
created 04:42:14Z, `pending_webhooks` 1). Two read-only reviewers then checked: the real
endpoint unchanged and billing with no line for the new event; exactly one endpoint on
`api.`; no alarm in ALARM; no key-shaped string in any file written.

**Watching.** A read-only watcher read every 120 s from 04:49:03Z to 23:17:07Z (544
readings, longest gap 126 s): the endpoint `enabled` and `pending_webhooks` 1 at every
reading, also after Stripe's final failure, so `pending_webhooks` is not a stop signal. A
final read at 23:17:43Z found exactly 3 `rejected` lines on `completions` since 04:42:00Z,
the three below; the only other one, the probe at 04:41:03.932Z, came before the endpoint
existed. Stripe's side: the user read the endpoint's Event deliveries in the dashboard on
2026-12-07 (the page said "Updated today 11:16:34 PM UTC") and sent three screenshots:
exactly 3 attempts for `evt_1UjtkgREZMRHwbNMdANfndRt`, each "401 ERR", each with "Delivery
status: Failed, All delivery attempts have failed" and no next retry; the 04:42:31 and
05:42:37 attempts marked "Resent automatically".

| Attempt | Our log `ts` (gateway) | request_id | Stripe (dashboard) | Response | Since previous | Since event creation |
|---|---|---|---|---|---|---|
| First delivery | 04:42:14.881Z | e5246960-995f-4744-93a9-c5530e49b1f6 | 4:42:14 AM, same second | 401 (both sides) | n/a | 0-0.9 s (Stripe's `created` is whole seconds) |
| Retry 1 | 04:42:31.486Z | 8e8bbecd-75af-441d-a43b-f13ecbe0abac | 4:42:31 AM, same second, "Resent automatically" | 401 (both sides) | 16.605 s | 17.5 s |
| Retry 2 | 05:42:37.651Z | 08d0ef24-edcd-48bc-a14f-ac788972abae | 5:42:37 AM, same second, "Resent automatically" | 401 (both sides) | 1 h 0 min 6.165 s | 1 h 0 min 23.7 s |

Every attempt in our log matched one in the dashboard, and the reverse. Stripe's "All
delivery attempts have failed" is the stop, and no 4th attempt reached the gateway in the
17 h 35 min from 05:42:37Z to the deletion. The endpoint was deleted at
23:17:35.552-23:17:36.044Z (CLI answer `deleted: true`, after the mode check); the only
endpoint left is the real `we_1UiChxREZMRHwbNMx2Ufut6g`, unchanged (enabled, the five §8.2
events).

**Against m3-s.** The first retry, 16.6 s after the first delivery, is close to m3-s's
14.4 s and 16.3 s (timed on our side by Caddy's 502 lines). The second came 60 min after
the first retry; m3-s's dashboard said "next retry in 50 minutes" and "51 minutes",
Stripe's plan for a retry that was never made (the operator's resend credited the event
first). The two are recorded side by side, not reconciled.

**The first temporary endpoint, not used for times.** `we_1UjtKxREZMRHwbNMbltMzxVm`,
`https://hooks.jacamar.dev/b7-retry-test` (Caddy answers 404), only `customer.created`,
created 04:15:39Z; test customer `cus_VlQBe2qVHK2wwM` (left in place) made
`evt_1UjtL3REZMRHwbNM81XoHFkq` at 04:15:45Z. A read-only poll from 04:16Z to 23:16:48Z saw
`pending_webhooks` 1 and the endpoint `enabled` at every reading. Its attempts are not
measured: no log of ours records them, and the dashboard was read for the `api.` endpoint
only. Deleted at 23:17:37.110-.583Z (`deleted: true`, after the mode check).

**Resend limit, (1), still running.** The event resent is `evt_1UiKf3REZMRHwbNM5UW2x4fC`
(`checkout.session.completed`, created 2026-12-02T21:01:57Z, credited then; the oldest
subscribed event created after the real endpoint), to the real endpoint
`we_1UiChxREZMRHwbNMx2Ufut6g`. Before this session the user had resent it during B23 (B23
row). Resend 1: 2026-12-07T04:15:25.9Z, age 4 d 7 h 13 min, accepted (the event came back
with `pending_webhooks` 1, no error); billing `duplicate` at 04:15:26.616Z. The B7 session
resends it about once a day (and every 3 h around ages 15 d and 30 d: 2026-12-17T12:00Z to
12-18T06:00Z, and 2027-01-01T12:00Z to 01-02T06:00Z), recording each actual time; the
limit is recorded only from an observed refusal.

**Not measured:** the resend limit (no refusal yet); whether a second failing delivery,
timed the same way, also gets exactly 3 attempts and Stripe's "All delivery attempts have
failed", with no later attempt reaching the gateway in the 24 h after its 3rd attempt (one
failing delivery was timed); the attempt times at the `hooks.` test endpoint; live mode's
retry schedule and resend limit (B7 is a sandbox item). B7 stays partly until its row's
close items (1) and (2) are measured.

### B20 in detail (2026-12-02, release 7b07406)

The procedure was `docs/runbook-pod-ca.md`, with its "With the mock backend" section.
Claude ran it end to end with the user's yes: every secret put from the laptop with
`loom-admin`, step 2(a) by Run Command on the box as root, the three full applies
(`loom-deploy.py apply --release 7b07406...`, fetched from the releases bucket) and every
gate by Run Command, one at a time. Release 7b07406 throughout. Numbers come from the
evidence files (apply and gate output, load JSON, the CloudWatch export); the baseline
gate's output file came back empty, so its numbers, like the Run Command ids and the put
times, are from the session notes.

**Before.** `pod-ca` 798dcc84-f4ab-4543-8f42-71ea3bb5ca9c and `poolmgr-client`
ea80fd3d-002a-4f76-b4eb-77f65133c3bc (both `AWSCURRENT` since 13:55Z); `pod-ca-next` had
no version. Old CA: `O=Loom, CN=Loom pod CA`, sha256 4542f9330be3e91b..., expires
2028-12-01 13:55:01Z. New CA, made on the laptop with `uv run loom-poolmgr new-ca` at about
22:55Z: `CN=Loom pod CA 2026-12-02`, sha256 419f71484fe168a5..., expires 2028-12-01
22:55:10Z.

**Load.** From the laptop through `https://api.jacamar.dev/v1`, two keys of the second
Google account's org: `b20-1` for qwen3-8b and `b20-2` for llama-3.3-70b-instruct-fp8, one
loop per model of `loom-loadtest --concurrency 1 --requests 100 --warmup 0 --max-tokens 300
--timeout-s 120` (a batch of 100 took about 2 min 20 s, about 40 requests a minute per
key). Calibration: concurrency 2 without `--max-tokens` was about 110 requests a minute,
over the key's 60. A first baseline run (22:56:55-23:03:59Z, 6 batches, all 200) was
stopped for a session handoff and is not counted. The counted run: load start 23:12:32Z,
stop file 23:30:15Z, last batches ended 23:32:24Z.

**Baseline gate** (23:14:22Z): 1 CA (4542f933, signer); both pods ready, issued 22:34Z,
chaining to the manager's CA; no manager failures; gateway client certificate expiry
571,327 s; `loom_poolmgr_ca_expiry_seconds` 6.304e7; 0 gateway upstream failures; 0 proxy
handshake failures. Baseline batches (23:12:33-23:17:14Z): 4, 400 of 400 HTTP 200.

| Step | Secret put (VersionId) | Apply (exit; Run Command) | Bundle printed | poolmgr started; gateway reload | Gate |
|---|---|---|---|---|---|
| 1, add | 23:17:21Z `pod-ca-next` = new CA certificate → 6262c343-02af-4909-a652-bd16e915ae6c | 23:17:32-23:17:56Z, exit 0; 324d3b3d-09c7-42e3-a0b9-369eb00374c7 | 2 CAs: `Loom pod CA 2026-12-02` 419f71484fe168a5, `Loom pod CA` 4542f9330be3e91b signer; `warning: CA rollover in progress` | 23:17:49.636Z; 23:17:50.311Z | 23:18:11Z and 23:18:39Z: `trust bundle: 2 CAs, rollover in progress`; new pods issued 23:18:13Z by the old CA (the signer), chaining to the manager's CA; no manager failures; client certificate expiry 571,098 s; 0 trust-reason lines; 2 pod directories, 0 proxy handshake failures. The mock pods were ready about 24 s after the manager started (`status`'s "retry after 225/435 s" are the real-GPU estimates) |
| 2, switch | (a) 23:20:41Z, Run Command 3566eaa2-1eda-46d1-ba15-e16d9630f941: printed `subject=O=Loom, CN=Loom pod CA` (the old CA, fingerprint 45:42:F9:33...), `pod-ca-next` = old certificate, no key → 676ab349-1cf2-4d88-bb28-5043c4f03358. (b) 23:20:55Z `pod-ca` → f62a6244-f89b-4077-b8c8-075177916c22. (c) 23:20:57Z `poolmgr-client` → a77d0990-1295-4ee8-82ad-e558be37df91. The new CA's key folder deleted from the laptop 23:20:59Z | 23:21:09-23:21:33Z (deploy log from 23:21:10Z), exit 0; aaf3c9d6-1709-4e48-8d9e-a076ab57f7bd | 2 CAs: 419f71484fe168a5 now signer, 4542f9330be3e91b; rollover warning | 23:21:25.893Z; new `loom-gateway.pem` 23:21:28Z, reload 23:21:52.859Z | 23:22:20Z: pods issued 23:21:49Z by `Loom pod CA 2026-12-02`, chaining; client certificate expiry 604,745 s (about 7 days); 0 trust-reason lines; 2 pod directories, 0 proxy handshake failures |
| 3, drop | 23:24:06Z `pod-ca-next` = `{}` → a9b5f36c-b711-4212-829a-a1076d6a5833 | 23:24:16-23:24:40Z (deploy log from 23:24:17Z), exit 0; b7be5ba7-94e9-4b80-85ae-79550c60dc35 | 1 CA: `Loom pod CA 2026-12-02` 419f71484fe168a5 signer; no rollover warning | 23:24:33.324Z; 23:25:02.269Z | 23:25:23Z: `trust bundle: 1 CA: Loom pod CA 2026-12-02 (419f7148, signer, expires 2028-12-01Z)`; pods issued 23:24:56Z, chaining; `loom_poolmgr_ca_expiry_seconds` 6.307e7 (about 730 days); `loom-deploy status`: `pod CA (the poolmgr's last apply): signer 419f71484fe168a5, bundle 419f71484fe168a5, client be4cbafd71446e6c`, no marker; 2 pod directories, 0 proxy handshake failures |

In each apply the deploy log shows the gateway updated (the container was not recreated:
it ran from 22:26:44Z throughout) and then the poolmgr updated in 7-8 s, all records `ok`.
P3 (`loom-platform-p3-pod-ca-near-expiry`) stayed OK throughout (last change 21:24:24Z,
from m3-a). No alarm fired during B20; P1b (serving reaper not running) has been in ALARM
since 11:29Z with its actions off, as expected in M3.

**Load results** (32 batches, 3,200 requests): 1,540 × 200, 1,144 × 429 (`key_rpm`), 264 ×
503 (`model_unavailable`, "starting up"), 252 × 502. Three of the 200s were cut mid-stream,
one 70B stream per recreate, in the batches starting 23:17:14, 23:20:43 and 23:24:17Z: in
each of those batches the load JSON has one more HTTP 200 than `ok`. The client records the
status from the response header and then marks the request an error when an error chunk
arrives after it (`bench/src/loom_bench/client/openai_stream.py:94-96,143-147`). The only
distinct errors those batches list (`services/devstack/src/loom_devstack/loadtest.py:159`)
are the 429's, the 503's and "The model server stopped responding.", the gateway's
`upstream_lost` text (`services/platform_common/src/loom_platform/errors.py:123-124`), which
it also sends as the last chunk of a stream whose upstream ended
(`services/gateway/src/loom_gateway/proxy.py:753-754,825-827`). So 1,537 requests
completed.

The 14 batches outside the three recreate windows were all 200: the 4 baseline batches,
23:18:20/21-23:20:43Z, 23:21:54/55-23:24:17/18Z and the 6 after step 3
(23:25:23-23:32:24Z). Each window below is the batch the recreate fell in (the poolmgr
updates ran 23:17:47-23:17:55Z, 23:21:24-23:21:31Z and 23:24:31-23:24:39Z) plus the batches
that followed until the new pods were ready and the key's minute had passed. Every failure
falls in those windows:

| Recreate | Batches (start-end) | HTTP | Gateway `upstream attempt failed` (CloudWatch) |
|---|---|---|---|
| Step 1 | 6, 23:17:14-23:18:21Z | 41 × 200 (1 cut mid-stream), 377 × 429, 92 × 502, 90 × 503 | 92, 23:17:47.795-23:17:53.538Z: 91 `ConnectError`, 1 `ReadError` (qwen3-8b) |
| Step 2 | 6, 23:20:43-23:21:55Z | 52 × 200 (1 cut mid-stream), 372 × 429, 76 × 502, 100 × 503 | 76, 23:21:24.569-23:21:29.772Z: all `ConnectError` |
| Step 3 | 6, 23:24:17-23:25:23Z | 47 × 200 (1 cut mid-stream), 395 × 429, 84 × 502, 74 × 503 | 84, 23:24:31.920-23:24:37.029Z: all `ConnectError` |

Per batch, in the windows (times from the loop's `batches.log`, 8B/70B where they differ;
each batch is 100 requests, and each of the other 14 batches was 100 × 200):

| Recreate | Batch (start-end) | qwen3-8b (`b20-1`) | llama-3.3-70b-instruct-fp8 (`b20-2`) |
|---|---|---|---|
| Step 1 | 23:17:14-23:17:56/57Z (the recreate's) | 19 × 200, 13 × 429, 50 × 502, 18 × 503 | 20 × 200 (1 cut mid-stream), 13 × 429, 42 × 502, 25 × 503 |
| Step 1 | 23:17:57/58-23:18:09Z | 87 × 429, 13 × 503 | 87 × 429, 13 × 503 |
| Step 1 | 23:18:09-23:18:21/20Z | 2 × 200, 88 × 429, 10 × 503 | 89 × 429, 11 × 503 |
| Step 2 | 23:20:43-23:21:32Z (the recreate's) | 26 × 200, 9 × 429, 42 × 502, 23 × 503 | 26 × 200 (1 cut mid-stream), 8 × 429, 34 × 502, 32 × 503 |
| Step 2 | 23:21:32-23:21:43Z | 89 × 429, 11 × 503 | 89 × 429, 11 × 503 |
| Step 2 | 23:21:43-23:21:55/54Z | 88 × 429, 12 × 503 | 89 × 429, 11 × 503 |
| Step 3 | 23:24:18/17-23:24:41Z (the recreate's) | 8 × 200, 34 × 429, 44 × 502, 14 × 503 | 9 × 200 (1 cut mid-stream), 33 × 429, 40 × 502, 18 × 503 |
| Step 3 | 23:24:41-23:24:53Z | 88 × 429, 12 × 503 | 88 × 429, 12 × 503 |
| Step 3 | 23:24:53-23:25:23Z | 15 × 200, 76 × 429, 9 × 503 | 15 × 200, 76 × 429, 9 × 503 |

The first failed request of each window is the gateway's first `upstream attempt failed`
line above. The load tool keeps per-batch counts and distinct errors, not per-request times
(`services/devstack/src/loom_devstack/loadtest.py:146-160`), so the last 429 and 503 of each
window are known only to the batch: they came before the end of its last failing batch,
23:18:20/21Z, 23:21:54/55Z and 23:25:23Z.

The cause is the same in each window. The poolmgr update stops the `loom-poolmgr run`
process; on its way out, after `manager.stop()`, it closes the mock backend, and
`LocalServing.aclose()` terminates every local pod
(`services/poolmgr/src/loom_poolmgr/cli.py:273-276`,
`services/poolmgr/src/loom_poolmgr/local.py:180-184`). Requests in flight either fail
before the header (the one `ReadError`, a 502) or have their stream cut after a 200 (the
three above), and the next ones cannot connect (`ConnectError`): 502. The 252 gateway lines
equal the 252 client 502s, per model too (136 qwen3-8b, 116 70B). Then the model answers 503
`model_unavailable` until the new manager's pods are ready (about 24 s). The gateway
reserves the rate-limit tokens before the pool check
(`services/gateway/src/loom_gateway/app.py:431-433`), and releasing a reservation that was
never dispatched keeps its rpm token spent
(`services/platform_common/src/loom_platform/limiter.py:197-198`). So the fast 503s use up
the key's 60 requests a minute and 429s follow, also after the pods are ready, until the
minute passes.

**Trust failures: 0.** CloudWatch `/loom/platform` since 23:12:32Z with the trust-reason
filter (`CERTIFICATE_VERIFY_FAILED`, `TLSV1_ALERT_UNKNOWN_CA`,
`PEER_DID_NOT_RETURN_A_CERTIFICATE`, `certificate required`): 0 lines in `loom-gateway`
and 0 in `loom-poolmgr`; the gateway's `docker logs` also 0. Proxies: the `TLS handshake
with ... failed` lines in `/var/lib/loom/poolmgr/pods/*/proxy.log` since 23:12:32Z were 0
at every gate and at the end (23:30:32Z, Run Command
ce7e9ea0-5a2c-4e47-8059-732c2bfc7811), trust-reason lines 0, 2 pod directories each time.
The gateway's 0 does not measure trust (found 2026-12-05): its only upstream-failure line,
`upstream attempt failed`, carries the exception's class name and nothing else
(`proxy.py`, `_failed`), so a certificate the gateway rejects logs `ConnectError`, as a
refused connection does, and none of the filter's strings can appear in it. No control
showed the filter able to see a trust failure.

**Caveat on the proxy half.** The session's B20 sheet (not in the repository) assumed that
pods dying with a recreated manager keep their directories. They do not: on the `loom-poolmgr run` process's way out, after
`manager.stop()`, `LocalServing.aclose()` terminates every local pod (`cli.py:273-276`,
`local.py:180-184`), and terminating a pod removes its directory,
`proxy.log` included (`local.py:171`). The box agreed: only 2 pod directories at every
check. So the proxy-side check saw each set of pods from its start up to the gate that
read it; lines a set wrote between that gate and the next recreate went with its
directory. The gateway side (CloudWatch) covers the whole window in time, but not trust:
its failure line holds no TLS reason (above).
So B20 is **partly** (corrected 2026-12-05; it was recorded as a pass on "both halves"):
the spec's pass row names the proxies' `TLS handshake with ... failed` lines, and part of
their window was never read; and the gateway half could not see a trust failure at all. A rollover under load that reads every proxy's log over the
whole window, with a gateway that logs the TLS reason and a provoked untrusted handshake
as the control, closes it (the B20 row); on the mock the proxy half needs the manager to
keep `proxy.log`, or a follower that holds each file open before the next recreate.
