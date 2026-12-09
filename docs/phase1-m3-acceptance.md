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
  and B6 passed. One item is **partly** (corrected 2026-12-05 under the user's rule of
  that day, "i am very against having explained misses if the test is not good": a row
  whose pass rule names a check that was not made is not a pass); its row says what
  closes it:
  - B7: the sandbox's retry schedule was measured on 2026-12-07 for one failing delivery
    (3 attempts, then Stripe's "All delivery attempts have failed"). Its row's two close
    items are not measured yet: (1) Stripe's resend limit (one resend a day, still
    running) and (2) a second failing delivery, timed the same way, also gets exactly 3
    attempts and Stripe's "All delivery attempts have failed", with no later attempt
    reaching the gateway in the 24 h after its 3rd attempt.

  B20 was partly from 2026-12-05 (its run of 2026-12-02 at 7b07406: the proxy half was
  read only up to each gate, because each recreated manager deleted its pods' `proxy.log`;
  and the gateway half could not show a trust failure, because the gateway's `upstream
  attempt failed` line logged only the exception's class) and **passed on 2026-12-08** on
  release 24324b4, serving mode m3 (mock pods), which has both evidence changes (the
  gateway logs the TLS reason and has the trust probe; the manager archives each pod's
  `proxy.log`): the rollover (add, switch, drop) ran under load, and over the whole window
  (00:33:00Z to the final reads at 00:55Z) no trust failure was found in the gateway's
  lines, the manager's or any of the window's 8 proxy logs; both positive controls were
  found (the gateway's trust probe, and one provoked handshake per live proxy); every pod
  of the window has one complete log; the delivery control held at each step; and every
  failure in the three recreate windows is recorded with its step and cause ("B20 in
  detail (2026-12-08, release 24324b4)" below the table).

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
  master secret (`loom-deploy`'s render and migrate) was exercised by the deploy of
  24324b4 on 2026-12-07 (`render ok`, `migrate ok`; "B20 in detail (2026-12-08, release
  24324b4)"); that is not part of B4's pass rule.

  So M4's prerequisite P1 ("B1-B26 passed", `docs/phase1-m4-spec.md` §2) as written is not
  met while B7 is partly. On 2026-12-07 the user changed P1 for B7 only ("why though.
  can we continue dev assumign b7 behaves? i dont want to wait weeks for this";
  `docs/PLAN.md`, Decisions, "P1 and B7 (2026-12-07)"; the scope, as the operator told it
  back to the user the same day, and no wider: M4 may run before B7 passes; B7 stays
  recorded as partly until the B7 session actually measures it; B20 is still required
  before the paid M4 runs; if B7's measurement later shows a problem, it is fixed in
  billing, and M4's results don't change). B7's status and what closes it: its row below,
  with no early pass. B20 passed on 2026-12-08 (release 24324b4, mode m3), so P1 as
  amended by the user on 2026-12-07 is met (B7 stays partly, which that change allows);
  the next M4 session also still needs M4's other prerequisites and, since the 9cf1e8d
  session failed C10 and C11, the rule for re-runs after a FAIL (CLAUDE.md, "Re-runs after
  a FAIL"). On 2026-12-03 B3 passed (SES DKIM verified), and B24 passed: its magic-link
  sign-in to a verified recipient, with the mail's sender and link checked (its Google
  half passed on 2026-12-02), and so did the cost check (spec §14 corrected to the
  measured log volume and metric count: about $68 a month, $68.04) and B21 (the optional
  RDS point-in-time restore drill, runbook-platform §11). B22 is keep: the site stays up.
  Not a B item: SES production access was requested by the user in the SES console and
  granted on 2026-12-03 (transactional; 50,000 mails a day, 14 a second), so sign-in mail
  now reaches any address, not only verified ones. The table at the end has each result.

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
| B20 | `docs/runbook-pod-ca.md` (M4-1: add, switch, drop) executed once under load; no request fails for a trust reason; failures after each manager recreate recorded with step and cause | pass (2026-12-08; reopened 2026-12-05) | See "B20 in detail (2026-12-08, release 24324b4)" below the table. Serving mode m3, mock pods; window from the baseline gate (t0 00:33:00Z) to the final reads (00:55Z), the gateway container the same throughout (38687e9c89b4). Three full applies, exit 0 each (Run Commands c481410f, 869638aa, f7964132); the bundle went 1 CA (`Loom pod CA 2026-12-05`, f67f8dce) → 2 (old signs) → 2 (new signs) → 1 (`Loom pod CA 2026-12-08`, 3bfca413). Trust failures 0. Gateway half: the trust filter found 1 event, the trust probe `trust-probe-bde755f3641b` (00:52:17.581Z, `tls` `verify_failed`, `tls_reason` `CERTIFICATE_VERIFY_FAILED`), which the raw `CERTIFICATE_VERIFY_FAILED` search also found; the four markers found that line or nothing; 0 marker events in the manager's stream and 0 uncounted in the whole log group; the other 203 `upstream attempt failed` lines are `ConnectError` with `tls` null. Proxy half: 8 pods in the window (2 at t0, 6 created), 8 logs, each complete (6 archived by the manager, each with its start line and the manager's archive line; 2 live, each with its start line and the control); `TOTAL hs=2 ctl=2 fail=0 refused=0`, the 2 handshake lines being the proxy control from the manager's compose address 10.214.0.5 (`PEER_DID_NOT_RETURN_A_CERTIFICATE`, 00:52:33Z, one per live proxy). Delivery control (the user's yes, 2026-12-07): at each step a gateway reload after the apply start (00:34:57.475Z, 00:42:01.257Z, 00:47:06.119Z) and gateway request lines and manager pod lines after `poolmgr started at`; 47 gateway request lines after the load stop. Load (keys `b20-8b`, `b20-70b`; 42 batches of 100 at concurrency 1): 2,403 × 200 (5 streams cut after the 200, so 2,398 completed), 1,272 × 429, 322 × 503, 203 × 502, all in or just after the three recreate windows, each recorded with step and cause: 502 = connection refused to the terminated old pods (202) and one `gaierror` at step 3; 503 `model_unavailable` while the pool was cold (12, step 2) or the new pods were starting; 429 = 1,124 at the gateway's per-key limit and 148 at Caddy's per-address limit (cause inferred: Caddy logs no line), both driven by the unpaced closed-loop load client after the fast 502s and 503s; none carries a TLS reason. Release scan first (runbook-platform §5): `SCAN pass: 0 hits, control found`, after a first search that was invalid by a tool bug. New CA's key deleted from the PC 00:40:41Z. Alarms: the run's two alarm files (`alarms-before.txt`, `alarms-after.txt`) are 0 bytes (an empty answer and a failed command look the same), so they back no claim; the P3 and G3 alarm history read on 2026-12-08T09:42:59Z (`alarm-history-p3-g3-0.txt`, in M4's 8B evidence, [phase1-m4-acceptance.md](phase1-m4-acceptance.md)) shows no state change of either since 2026-12-02, so both stayed OK through the run. The first run (2026-12-02, 7b07406) has its own section | 24324b4 | manual, by the runbook and the session's run sheet: Claude (every secret put with `loom-admin`, step 2(a), the deploy, the three applies, every gate and both controls by Run Command, the load from the PC, the CloudWatch scans), with the user's yes; the API keys made by the user in the web app |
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

### B20 in detail (2026-12-08, release 24324b4)

The procedure was `docs/runbook-pod-ca.md` (the steps and gates, "With the mock backend"
and "B20, how the next run reads both halves"), run from the session's run sheet (not in
the repository) with the user's yes for its write steps. Claude ran it: every secret put
from the PC with `loom-admin`, step 2(a), the deploy, the three full applies, every gate
and both controls by Run Command on the box as root, one at a time; the load from the PC;
the CloudWatch reads with the read-only profile. Release 24324b4 (the merge commit of PR
#84; `images` run 47749585308), serving mode m3, the mock backend. All times UTC: the
deploy and the release scan ran late on 2026-12-07, the rollover early on 2026-12-08.
Numbers come from the evidence files on the PC (Run Command output, the load JSON, the
scan output, and a CloudWatch pull of the gateway's and the manager's streams for
00:27-00:55Z: 4,270 gateway events, 47 manager events) and on the box
(`/var/lib/loom/b20/`). Independent readers checked each step against those files and the
scan tools' code: steps 2 (the release scan), 6, 7, 8 and 9 two readers each, the final
verdict three; each said pass.

**Before.** `AWSCURRENT`: `pod-ca` 8a8fb3f6-4895-4d5a-a5a9-1506f64e3cb1, `poolmgr-client`
ba9c2182-2d86-4ae6-9465-24c6f19ee433, `pod-ca-next` df9006c8-742b-40bb-90b9-83b9ee2c0712
(from C19's drop of 2026-12-05). No alarm outside OK. Box read at 23:23:14Z (Run Command
005d66b7-d6cd-4ff4-abae-7ea35ef51903): release 9cf1e8d, mode m3, `trust bundle: 1 CA:
Loom pod CA 2026-12-05 (f67f8dce, signer, expires 2028-12-04Z)`, no in-progress marker.

**Deploy of 24324b4** (sheet step 1; Run Command 33aee16f-deb9-471a-a38e-6b4aa732d39f):
apply 23:23:47.465-23:26:06.260Z, exit 0; `render ok`, `pull ok`, `migrate ok`, `update
ok` for billing, gateway, poolmgr, web, caddy, prometheus and grafana, `apply ok`; bundle
printed: 1 CA (`Loom pod CA 2026-12-05` f67f8dce2ea631e9, signer), no rollover warning;
`poolmgr started at 2026-12-07T23:25:13.138888912Z`. The render and the migrate read the
RDS master user secret with the instance role (B4's resource policy, PR #81). Box read at
23:26:33Z (Run Command 1869052a-9816-4ded-8816-ab993daa6857): every service at 24324b4,
the poolmgr's `StopTimeout` 60, `LOOM_POOLMGR_MOCK_BACKEND` 1; the gateway container
38687e9c89b4, started 23:25:01.162570557Z (image `sha256:a182c0f2...`), which is the
container of every later gate and of the trust probe. Both box reads before the window
ended `Failed, rc 2`: their last `ls` (the proxy-log archive directory, absent until a pod
stops on a release with the archive, and the in-progress marker, absent) returned 2; every
section of the read was printed.

**Release scan** (sheet step 2; `docs/runbook-platform.md` §5, "Every release"), key
`scan-24324b4` of the second Google account's org, qwen3-8b. Sends: 23:39:20.653Z HTTP 503
(the model cold), 23:40:01.079Z HTTP 200. The first search (its output written 23:45:24Z)
printed `SCAN NOT PASS` with 0 hits and the control found: **invalid, by a bug in the scan
tool**, whose pass check compared the gateway `request` line's `status` (the usage status,
the string `ok`) with the integer 200 and so could never pass; it also searched the last
send's canary only and took the control by time. (That output and the corrected run's
`search start` line come from the session's task outputs, copied to the evidence folder as
`release-scan-first-invalid.txt` and `release-scan-corrected-run.txt`.) The corrected tool
(the operator's, outside the repository; reviewed and tested offline before use) takes the
control by the exact request id the gateway returned (`X-Loom-Request-Id`: exactly one
gateway `request` line with that id, `status` `ok`, model qwen3-8b) and searches every
send's canary. So a third send was made: 23:54:38.492Z, HTTP 200, request id
9843e6e0-a19c-4032-93b6-318b72a0200b. The search started 23:59:48Z (310 s after it): in
`/loom/platform` and in `/loom/platform/prometheus`, 0 events for each of the 3 sends'
canaries and their 10-character prefixes, the two 200s' completion fragments, the key and
the key's secret half (20 searches, 0 events each); 50+ unfiltered events in each group;
the control, one gateway `request` line with that id at 23:54:39.187Z, `status` `ok`:
`SCAN pass: 0 hits, control found`.

**New CA**, made on the PC with `uv run loom-poolmgr new-ca`: `O=Loom, CN=Loom pod CA
2026-12-08`, valid from 2026-12-08 00:21:09Z to 2028-12-07 00:26:09Z, sha256
3B:FC:A4:13:26:FD:A0:AA:... (`loom-deploy status`: 3bfca41326fda0aa).

**Load.** From the PC through `https://api.jacamar.dev/v1`, two keys of the second Google
account's org: `b20-8b` for qwen3-8b and `b20-70b` for llama-3.3-70b-instruct-fp8. Wake:
503 for each at 00:26:15Z (cold), 200 at 00:26:45Z (70B) and 00:26:46Z (8B). Calibration:
qwen3-8b, 20 requests at concurrency 1 with `--max-tokens 300`: 20 × 200, 0.68 requests a
second (about 41 a minute; the key's limit is 60). Then one loop per model, batch after
batch, of `loom-loadtest --concurrency 1 --requests 100 --warmup 0 --max-tokens 300
--timeout-s 120`: a closed loop that sends each request when the previous one ends, with
no pacing, no retry and no `Retry-After` handling. Load start 00:27:21Z, stop file
00:52:41Z, last batches ended 00:53:04Z (70B) and 00:53:13Z (8B): 42 batches (21 per
model), 4,200 requests: 2,403 × 200 (5 streams cut after the 200, so 2,398 completed),
1,272 × 429, 322 × 503, 203 × 502. The 6 batches started before the window
(00:27:21-00:33:24Z; the third pair, 00:31:23-00:33:24Z, ran across t0) and the 12 batches
of the window away from the recreates (8B from 00:35:53, 00:37:55, 00:42:37, 00:47:11,
00:49:13 and 00:51:13Z; 70B from 00:36:06, 00:38:07, 00:42:29, 00:44:30, 00:49:03 and
00:51:04Z) were each 100 × 200, all completed. The gateway's lines match the client batch
by batch on 200, 502 and 503; its 2,409 `ok` and 5 `aborted` `request` lines are the
client's 2,403 200s plus 11 calibration requests in the pull's first minute, so the pull
lost no gateway line.

**Baseline gate** (sheet step 6; window start t0 00:33:00Z; Run Command
2cb758fb-9f30-44bd-bee2-cfb5c7226fab, 00:33:01Z): 1 CA (f67f8dce, signer);
local7fbf7f110c7e (qwen3-8b) and localffe156a9479c (70B) ready, issued 00:26:35Z by `Loom
pod CA 2026-12-05`, `(chains to the manager's CA)`; no manager failure lines;
`loom_gateway_client_cert_expiry_seconds` 568,527, `loom_poolmgr_ca_expiry_seconds`
6.286e7; no marker; the proxy-log archive held one file, of a pod stopped at 00:25:13Z,
before the window.

| Step | Secret put (VersionId) | Apply (start-end, exit; Run Command) | Bundle printed | poolmgr started; gateway reload | Gate (Run Command) |
|---|---|---|---|---|---|
| 1, add | 00:34:29.510Z `pod-ca-next` = new CA certificate → 2dc18760-d674-4ef1-81b5-fd7e61cb833e | 00:34:38.367-00:35:03.977Z, exit 0; c481410f-4edd-405e-93d2-1141119331ac | 2 CAs: `Loom pod CA 2026-12-08` 3bfca41326fda0aa, `Loom pod CA 2026-12-05` f67f8dce2ea631e9 signer; `warning: CA rollover in progress` | 00:34:56.565956528Z; 00:34:57.475Z | 00:35:56Z (b78dcf76-7c3f-4347-b211-5a3a209899d3): `trust bundle: 2 CAs, rollover in progress`; local505c30cb1d4c (8B) and local94b9e512f170 (70B) issued 00:35:19Z by `Loom pod CA 2026-12-05`, chaining; no manager failure lines; `loom-deploy status`: signer f67f8dce2ea631e9, bundle 3bfca41326fda0aa, f67f8dce2ea631e9, client 650704f8b1b5194d, `CA rollover in progress`; no marker |
| 2, switch | (a) Run Command 17c76d98-8dfa-46f9-adf8-20ec1fa0c859: printed `subject=O=Loom, CN=Loom pod CA 2026-12-05` (the old CA, sha256 F6:7F:8D:CE...), `pod-ca-next` = the old certificate, no key → 60c8b902-8fe0-4803-8e0b-8aaa2f87e2a2. (b) 00:40:41.720Z `pod-ca` → 6b8567e7-93a4-4163-8e0f-1dae98afd859. (c) 00:40:41.858Z `poolmgr-client` → a5731d9d-24ff-4340-b7e9-47be86668dfe. The new CA's key folder deleted from the PC 00:40:41Z | 00:40:49.955-00:41:14.998Z, exit 0; 869638aa-6c7b-4907-8507-c52f54ba8a5e | 2 CAs: 3bfca41326fda0aa now signer, f67f8dce2ea631e9; rollover warning | 00:41:07.537745462Z; new `loom-gateway.pem` 00:41:10.71Z, reload 00:42:01.257Z | 00:41:59Z (73584aa8-71ca-426c-8a54-43b298d51920): 2 CAs, `Loom pod CA 2026-12-08` signer; local55877ebcf4f0 (8B) and localc9187a8f0b8c (70B) issued 00:41:31Z by `Loom pod CA 2026-12-08`, chaining; no manager failure lines; client certificate expiry 604,747 s; `loom-deploy status`: signer 3bfca41326fda0aa, bundle 3bfca41326fda0aa, f67f8dce2ea631e9, client 2414b45917ac51a0; no marker |
| 3, drop | 00:46:14.868Z `pod-ca-next` = `{}` → 1b1afa93-70ab-4065-8e3a-9ec040dffb67 | 00:46:22.507-00:46:46.952Z, exit 0; f7964132-aad4-4e7a-a255-f4a9610f65dc | 1 CA: `Loom pod CA 2026-12-08` 3bfca41326fda0aa signer; no rollover warning | 00:46:39.52703146Z; 00:47:06.119Z | 00:47:34Z (1889cd8c-c1a6-4f36-8f38-97fb50b9510f): `trust bundle: 1 CA: Loom pod CA 2026-12-08 (3bfca413, signer, expires 2028-12-07Z)`; local7fc987f9e3cb (8B) and local72219433370a (70B) issued 00:47:02Z, chaining; no manager failure lines; `loom_poolmgr_ca_expiry_seconds` 6.307e7; `loom-deploy status`: signer 3bfca41326fda0aa, bundle 3bfca41326fda0aa, client 2414b45917ac51a0; no marker |

In each apply every deploy record is `ok` (render, migrate, then the updates in order);
the gateway was not recreated (container 38687e9c89b4 throughout); the poolmgr update
took 7-8 s (00:34:54-00:35:02Z, 00:41:05-00:41:13Z, 00:46:38-00:46:45Z). The old
manager's stop terminated both mock pods and archived each one's `proxy.log` (00:34:55Z,
00:41:06Z, 00:46:38Z); the new manager logged them `went away while no manager ran` and
created two new pods, each `ready 26 s after its create`.

**Delivery control per step** (pass rule 4). The run sheet's check was changed with the
user's yes, given on 2026-12-07 (answered at 00:01:12Z on 2026-12-08, before the window).
The operator's question proposed: "require the reload line after the step began, and ADD a
new check that the gateway is still logging requests after the manager restart"; the user
chose "Yes, change it (Recommended)". So each step's scan needs a gateway reload line
after that step's apply start and, new, gateway `request` lines after `poolmgr started
at`, besides the new manager's pod lines. The reason given for the change (the operator's,
before the run): the gateway re-reads its files on its own timer, so its reload could come
before `poolmgr started at`. In this run every reload came after `poolmgr started at` (0.9
s after at step 1, 53.7 s at step 2, 26.6 s at step 3), and `poolmgr started at` came
4.5-6.6 s after `render ok` (logged truncated to the whole second), so the old check would also
have held. Interim scans, each
over the window from t0 and each on its first try: step 1 at about 00:38Z, step 2 at
00:44:31Z, step 3 at 00:50:09Z. Each: delivery control `yes` on all three parts; trust
filter 0 events; each of the four markers 0 on the gateway's stream, the manager's and the
whole group; other TLS failures (`peer_alert`, `tls_error`) 0; `upstream attempt failed`
48, then 127 (48 + 79), then 203 (48 + 79 + 76), all `ConnectError` with `tls` null;
`INTERIM VERDICT no check failed`.

**The two positive controls** (sheet step 10, after step 3's gate, the load running).
Gateway trust probe (Run Command a41eba0d-6ffe-4619-9411-7e06d3031c8d): sent
00:52:16.744Z; line at 00:52:17.581Z, `upstream attempt failed`, `request_id`
`trust-probe-bde755f3641b`, `replica` `trust-probe`, `tls` `verify_failed`, `tls_reason`
`CERTIFICATE_VERIFY_FAILED` ("unable to get local issuer certificate"), `trust` true,
`probe` true; the probe file was gone (the gateway deletes it); no `accepted the server's
certificate` line. Proxy visibility control (Run Command
00438745-7697-412e-ba81-8cd2ad7a0a7d), from inside the poolmgr container 711e9036c404,
with the manager's compose address as the source: `poolmgr` resolves to 10.214.0.5, the
container's own address. Not loopback: the m3 proxies admit only the compose subnet
`10.214.0.0/24` and refuse loopback before TLS (the runbook said loopback until this
change). The control is as strict as before: the same `PEER_DID_NOT_RETURN_A_CERTIFICATE`
line, at most one per proxy per probe run, from the probe's source address, within 60 s of
the probe's start. Probe 00:52:32-00:52:33Z: port 54161 (local7fc987f9e3cb) and port
48873 (local72219433370a), each `handshake done result closed-after-handshake`; `proxies
probed: 2 not as expected: 0`; lines `TLS handshake with 10.214.0.5 failed: SSLError:
[SSL: PEER_DID_NOT_RETURN_A_CERTIFICATE]` at 00:52:33,100 (local7fc987f9e3cb) and
00:52:33,104 (local72219433370a); no `refused connection from` line.

**Whole-window reads** (sheet step 12, after the load stop at 00:52:41Z). Proxy read (Run
Command 582e4ea2-5bcf-46e5-a336-f931efabb77b; window 00:33:00 to 00:54:56): `files 8`, 8
`FILE` lines, `TOTAL hs=2 ctl=2 fail=0 refused=0 CERTIFICATE_VERIFY_FAILED=0
TLSV1_ALERT_UNKNOWN_CA=0 PEER_DID_NOT_RETURN_A_CERTIFICATE=0 certificate_required=0` (the
two controls counted apart), `END files=8`. Each pod's log:

| Pod | Model | Pods of | Log file | Start line | Last line | Lines | hs, ctl, fail, refused |
|---|---|---|---|---|---|---|---|
| local7fbf7f110c7e | qwen3-8b | t0 | archived `20261208T003455Z-local7fbf7f110c7e-proxy.log` | 00:26:35,340 | 00:34:55,468 | 862 | 0, 0, 0, 0 |
| localffe156a9479c | 70B | t0 | archived `20261208T003455Z-localffe156a9479c-proxy.log` | 00:26:35,303 | 00:34:55,377 | 822 | 0, 0, 0, 0 |
| local505c30cb1d4c | qwen3-8b | step 1 | archived `20261208T004106Z-local505c30cb1d4c-proxy.log` | 00:35:19,943 | 00:41:06,356 | 610 | 0, 0, 0, 0 |
| local94b9e512f170 | 70B | step 1 | archived `20261208T004106Z-local94b9e512f170-proxy.log` | 00:35:19,966 | 00:41:06,388 | 608 | 0, 0, 0, 0 |
| local55877ebcf4f0 | qwen3-8b | step 2 | archived `20261208T004638Z-local55877ebcf4f0-proxy.log` | 00:41:31,734 | 00:46:38,402 | 538 | 0, 0, 0, 0 |
| localc9187a8f0b8c | 70B | step 2 | archived `20261208T004638Z-localc9187a8f0b8c-proxy.log` | 00:41:31,713 | 00:46:38,467 | 537 | 0, 0, 0, 0 |
| local7fc987f9e3cb | qwen3-8b | step 3 | live `pods/local7fc987f9e3cb/proxy.log` | 00:47:03,139 | 00:54:43,122 | 669 | 1, 1, 0, 0 |
| local72219433370a | 70B | step 3 | live `pods/local72219433370a/proxy.log` | 00:47:03,113 | 00:54:43,120 | 651 | 1, 1, 0, 0 |

Every marker count is 0 in each file. Each archived file starts with its proxy's
`listening on` line and ends with the manager's `proxy stopped; log archived by the
manager` naming its pod; each live file holds its start line and its control line. The
archive held 7 files, far under its 200-file prune. Box read at 00:55:03Z (Run Command
187b0a57-f6da-4a04-8884-395d04c58059): 1 CA (3bfca413, signer), the step 3 pods ready and
chaining, the same gateway container, no marker.

Final scan, 00:55:44Z (window t0 to then): the gateway trust filter found 1 event, the
probe, `other 0`; `CERTIFICATE_VERIFY_FAILED`: gateway 1 (the probe), manager 0, whole
group 1, 0 not counted above; `TLSV1_ALERT_UNKNOWN_CA`, `PEER_DID_NOT_RETURN_A_CERTIFICATE`
and `certificate required`: 0 on the gateway, 0 on the manager, 0 in the whole group;
`probe control (trust-probe-bde755f3641b): found by both searches`; other TLS failures 0;
`upstream attempt failed` 204 (00:34 48, 00:41 79, 00:46 76, all `ConnectError`, `tls`
null; 00:52 1, the probe); gateway reload lines 3 (00:34:57.475Z, 00:42:01.257Z,
00:47:06.119Z); end-of-window delivery control: 47 gateway `request` lines after the load
stop at 00:52:41Z (the last 00:53:13.463Z); manager `proxy.log not archived` lines 0;
`proxy half: pods of the window 8 ... files 8`, each pod `complete`; `VERDICT no check
failed`. Alarms: the read at 00:56:52Z (`alarms-after.txt`) and the one before the run
(`alarms-before.txt`) are 0-byte files (an empty answer and a failed command look the
same), so they back no claim. The P3 and G3 alarm history read on 2026-12-08T09:42:59Z
(`alarm-history-p3-g3-0.txt`, in M4's 8B evidence) shows no state change of either since
2026-12-02: both stayed OK through the run. No file of this run shows the other alarms'
state.

**Failures in each recreate window** (pass rule 5). A window here runs from the step's
apply start to its new pods' `ready` lines in the manager's log; the 429s just after the
`ready` lines are recorded with their step too. Counts are 8B + 70B; the times are the
gateway's, but the Caddy column's, which are bounds from the batches.

| Recreate | Window (apply start → new pods ready) | 502 | Cut after a 200 | 503 `model_unavailable` | 429, gateway per key | 429 at Caddy (cause inferred) |
|---|---|---|---|---|---|---|
| Step 1 | 00:34:38.367Z → 00:35:25.840Z (8B), 00:35:25.845Z (70B); old pods terminated 00:34:55.38/.47Z, poolmgr started 00:34:56.566Z, old pods gone 00:34:59.55Z, new pods created 00:34:59.62/.64Z | 48 (24 + 24), 00:34:55.526-00:34:58.810Z: `ConnectionRefusedError [Errno 111]` to localffe156a9479c and local7fbf7f110c7e | 2 (8B, 70B), 00:34:55.250Z | 132 (66 + 66), all `warming`, 00:35:00.544-00:35:25.568Z | 372 (186 + 186), 00:35:04.494-00:35:27.330Z; 7 of them (4 + 3) after their own model's `ready` line, 00:35:25.844-00:35:27.330Z (6 after both lines, from 00:35:25.924Z) | 43 (26 + 17): 8B between 00:35:26.02 and 00:35:28.94Z, 70B between 00:35:26.52 and 00:35:28.15Z, all after the `ready` lines |
| Step 2 | 00:40:49.955Z → 00:41:37.584Z (70B), 00:41:37.592Z (8B); old pods terminated 00:41:06.36/.39Z, poolmgr started 00:41:07.538Z, old pods gone 00:41:10.70Z, new pods created 00:41:11.35/.40Z | 79 (40 + 39), 00:41:06.503-00:41:11.244Z: `ConnectionRefusedError [Errno 111]` to local505c30cb1d4c and local94b9e512f170 | 2: 00:41:06.228Z (8B), 00:41:06.234Z (70B) | 97 (49 + 48): 12 `cold` (1 + 11), from 00:41:11.331Z, after the new manager marked the old pods gone (00:41:10.70Z), to 00:41:12.268Z: the 8B's one (00:41:11.348Z) and the 70B's first (00:41:11.331Z) before their model's `created` line, the 70B's other 10 (00:41:11.428-00:41:12.268Z) 0.08-0.92 s after its `created` line (00:41:11.350Z), its first `warming` at 00:41:12.353Z; 85 `warming` (48 + 37), 00:41:12.353-00:41:35.616Z | 368 (182 + 186), 00:41:15.401-00:41:36.532Z | 56 (21 + 35): 8B between 00:41:36.49 and 00:41:39.2Z, 70B between 00:41:36.53 and 00:41:40.08Z, from 1.1 s before to 2.5 s after the `ready` lines |
| Step 3 | 00:46:22.507Z → 00:47:08.990Z (8B), 00:47:09.000Z (70B); old pods terminated 00:46:38.40/.47Z, poolmgr started 00:46:39.527Z, old pods gone 00:46:42.68Z, new pods created 00:46:42.77/.78Z | 76 (34 + 42), 00:46:38.352-00:46:43.343Z: 75 `ConnectionRefusedError [Errno 111]` to local55877ebcf4f0 and localc9187a8f0b8c, and 1 (70B, 00:46:39.146Z, localc9187a8f0b8c) `ConnectError: [Errno -2] Name or service not known <- gaierror` | 1 (8B), 00:46:38.288Z | 93 (50 + 43), all `warming`, 00:46:43.351-00:47:07.898Z | 384 (188 + 196), 00:46:45.223-00:47:07.390Z | 49 (27 + 22): 8B after 00:47:07.39Z until its batch ended at 00:47:11Z; 70B 15 after 00:47:07.81Z until 00:47:08Z and 7 in the batch that started at 00:47:09Z, after the `ready` line, before 00:47:13.02Z |

Causes:
- **502**: each of the 203 gateway `request` lines with `status` `error` has an `upstream
  attempt failed` line with the same request id (203 of 203), naming that step's old pod;
  all have `tls` null and `trust` false. The old manager's stop terminates the mock pods;
  the gateway kept routing to them, connection refused, until about when the new manager
  marked them gone (4.1-4.35 s after the terminations): in step 1 the last 502
  (00:34:58.810Z) came 0.7 s before the `went away` lines (00:34:59.55Z), in steps 2 and 3
  0.5-0.7 s after them (00:41:11.244Z against 00:41:10.70Z; 00:46:43.343Z against
  00:46:42.68Z); why the gateway still routed to them after those lines is not logged
  (inferred: the gateway's view of the pool follows the manager's log line by a moment).
  Each model has one replica, so there was none to retry on. The one `gaierror` (name not
  resolved) at step 3: cause inferred, not logged: the gateway reaches the mock pods by
  the compose name `poolmgr`, and it fell in the second between the old manager
  container's stop (00:46:38Z) and the new one's start (00:46:39.527Z).
- **Cut after a 200**: the gateway logs them `aborted` (00:34:55.250Z twice, 00:41:06.228
  and .234Z, 00:46:38.288Z), 0.12-0.22 s before the manager's `terminated` line for
  each stream's own pod; the client counts them as HTTP 200 with the error
  "The model server stopped responding.". Cause inferred from that timing, not
  logged: streams in flight on the old pods when the old manager's stop ended them.
- **503**: the new pods starting (`warming`; created to ready in 26 s), and step 2's 12
  `cold`; every 503 ended before its model's `ready` line. Step 2's `cold` came from
  00:41:11.331Z, after the new manager marked the old pods gone, to 00:41:12.268Z; 2 came
  before their model's `created` line, the 70B's other 10 up to 0.92 s after it. Why the
  gateway still read `cold` after the create is not logged (inferred: the manager
  publishes the pool's `warming` state a moment after its `created` log line). Their
  `Retry-After` (in the client's error strings; the gateway's line does not log it): 8B
  240 s, counting down to 225 and 220; 70B 450, 435 and 430: the cold-start estimate,
  counted down from the create. Release 24324b4 includes PR #84; its 15 s is for a
  restarted manager adopting a running pod, and here no pod outlived the old manager (the
  mock pods die with it), so the pool was truly cold, for which #84 keeps the cold-start
  estimate. This is not part of B20's rule and does not measure M4's C19.
- **429 at the gateway**: `rejected` 429 `rate_limit_exceeded` ("Rate limit reached for
  requests per minute on this API key. Retry in 1 s."); the key's bucket holds 60 and
  refills 1 a second (`loom_platform/lua/reserve.lua`). The closed-loop client answers a
  fast 502 or 503 (a few ms) with its next request at once, about 11-12 requests a second
  per key against about 0.8 normally, so each recreate's fast failures emptied both keys'
  buckets; after that about 1 request in 11 was admitted.
- **429 at Caddy, cause inferred** (no Caddy log line exists for them): the client counted
  1,272 429s and the gateway logged 1,124; the client's 200, 502 and 503 counts match the
  gateway's per batch, so the other 148 never reached the gateway. Caddy's `rate_limit`
  zone `api_per_client` (600 a minute per client address, `deploy/Caddyfile`) is the only
  other 429 source in front of the gateway (no WAF or load balancer), and the requests of
  both keys (one client address) reaching the gateway in a trailing 60 s hold at 600 (601
  at most, from rounding) from 00:35:26.0Z, 00:41:36.5Z and 00:47:07.4Z, where the gaps in
  each model's gateway sequence open. Caddy writes no access log on the box (the
  `loom-caddy-1` stream's last event is from about 23:17Z on 2026-12-07) and its 429 has an
  empty body, so their exact times and any `Retry-After` are not in the evidence.
- Both 429 kinds were driven by the unpaced load client against limits working as
  configured; neither limit was changed. None of the 502s, 503s, 429s or cut streams
  carries a TLS or trust reason. No other failure occurred in the window: no 502, 503 or
  cut stream away from the recreates, and no 429 away from a recreate's tail.

**After.** The new CA's key folder was deleted from the PC at 00:40:41Z (`puts.log`: `new
CA dir deleted from the PC: gone`), right after the step 2 puts. Secrets now
(`AWSCURRENT`): `pod-ca` 6b8567e7-93a4-4163-8e0f-1dae98afd859, `poolmgr-client`
a5731d9d-24ff-4340-b7e9-47be86668dfe, `pod-ca-next` 1b1afa93-70ab-4065-8e3a-9ec040dffb67
(`{}`). The pod CA is `Loom pod CA 2026-12-08` (3bfca413), expiring 2028-12-07. The key
files of `scan-24324b4`, `b20-8b` and `b20-70b` were removed from the PC; revoking the
three keys in the web app is the user's cleanup step and is outside this record.

**Against the pass rule** (`docs/phase1-m3-spec.md` B20, with the runbook's checks): (1)
no request failed for a trust reason: the gateway's only trust-true line is the probe, the
four markers found nothing else on the gateway, the manager or the whole group, and the
proxies' handshake-failure lines are the two controls only; (2) the gateway half was
measured: the probe's line, on the same gateway container, found by the trust filter and
by the raw `CERTIFICATE_VERIFY_FAILED` search, same `request_id`, `tls` `verify_failed`;
(3) the proxy half was measured: 8 pods, 8 complete logs, no `proxy.log not archived`, no
leftover file; (4) the delivery control held at each step and at the end; (5) the failures
of each recreate window are recorded above with their step and cause. So B20 passes.

### B20 in detail: the first run (2026-12-02, release 7b07406)

Recorded partly from 2026-12-05 for the reasons at the end of this section; the run of
2026-12-08 above passed.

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
