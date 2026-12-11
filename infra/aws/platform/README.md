# Loom platform stack (AWS control plane)

Terraform for the M3 control plane: one EC2 box, RDS, Secrets Manager containers, IAM,
ECR, S3, DNS and SES, the serving reaper (disabled), CloudWatch alarms and an AWS budget,
plus M4's prerequisites (see "M4" below). Spec: `docs/phase1-m3-spec.md` §4, §5 (this stack
is §5.1-§5.6); M4: `docs/phase1-m4-spec.md` §2. The remote-state bucket
is a separate bootstrap stack, `infra/aws/state`. `infra/aws/bench` is unrelated and keeps
its local state.

## What it creates

| File | Resources |
|---|---|
| `network.tf` | VPC `10.42.0.0/16`, one public subnet (the box), two private subnets (RDS), internet gateway, route tables, security groups (box: 80/443 in; RDS: 5432 from the box only). No NAT gateway |
| `ec2.tf`, `user_data.sh.tftpl`, `dlm.tf` | `c8g.large` Amazon Linux 2023 arm64 box (`t4g.medium` until 2026-12-10) (IMDSv2, hop limit 1, no key pair, SSM only), 30 GB root and a separate 20 GB data volume at `/var/lib/loom` (`prevent_destroy`), Elastic IP, log groups `/loom/platform` and `/loom/platform/prometheus`, daily snapshots of the data volume (7 kept) |
| `rds.tf` | PostgreSQL 16 `db.t4g.micro`, 20 GB gp3, encrypted, single AZ, 7-day backups, `rds.force_ssl = 1`, TCP keepalives, master user `loom_owner` with an RDS-managed secret (its resource policy is in `secrets.tf`) |
| `secrets.tf` | Fourteen secret containers under `loom/platform/` (no values, ever; M4 added `poolmgr-runpod-key`, `poolmgr-ssh`, `poolmgr-lease-writer`) with resource policies that deny `secretsmanager:GetSecretValue` to every principal except the secret's one reader role (the instance role, or the serving reaper role for `serving-runpod-key`) and allow that role; the same kind of policy on the RDS-managed master secret (`rds_master`, reader: the instance role), which governs `GetSecretValue` only, so RDS's own management and rotation (its service-linked role, which has no `GetSecretValue`) are unchanged |
| `iam.tf` | Instance role, GitHub OIDC role for `images.yml`, serving reaper role, SES SMTP user `loom-ses-smtp` (spec §5.6 lists every grant), and (M4) the lease writer `loom-poolmgr-lease-writer` |
| `ecr.tf` | Repositories `loom/gateway`, `billing`, `web`, `poolmgr`, `devstack`, `caddy` (immutable tags, scan on push, last 20 images) |
| `s3.tf` | Lease bucket (M4) and releases bucket (`var.releases_bucket`): private, SSE, TLS-only policy, versioning off |
| `dns.tf`, `ses.tf` | A records (apex, `api`, `hooks`), CAA, SES Easy DKIM, custom MAIL FROM (MX and SPF), DMARC; SES identity and configuration set |
| `reaper_serving.tf` | `loom-serving-runpod-reaper` Lambda (by default dry run and schedule **disabled**; M4 turns both live, see "M4") |
| `alarms.tf`, `healthcheck.tf` | SNS topic `loom-platform-alerts` and every §5.3 alarm; the Route 53 health check on `hooks.<domain>` and alarm H3 (created through the `aws.us_east_1` provider) |
| `budget.tf` | Monthly AWS budget for the whole account (no cost filter), mail at 50%, 80%, 100% actual and 100% forecast |
| `site.tf` | SSM parameter `/loom/platform/site` (domain, product name and the keys `loom-deploy` reads; M4 added `elastic_ip` and `lease_bucket`) |

## Variables

| Variable | Default | Meaning |
|---|---|---|
| `domain` | none | The site's domain. The apex serves the web app, `api.` the gateway, `hooks.` the Stripe webhook |
| `brand_name` | none | The product name users see |
| `releases_bucket` | none | Name of the releases bucket (S3 names are global) |
| `ops_email` | none | Alarm and budget mail; confirm the SNS subscription |
| `site_email` | `null` (= `ops_email`) | The site parameter's `ops_email` key: Caddy's TLS contact and the acceptance run's admin sign-in address (SES sandbox: must be a verified recipient). Set it to keep those on one address while alarm and budget mail moves to another `ops_email` |
| `budget_usd` | none | Monthly budget in USD (the plan: 108 with the `c8g.large` box, 75 before; how it is worked out: `docs/phase1-m3-spec.md` §14) |
| `route53_zone_id` | `null` | When set, Terraform writes the DNS records; when `null`, they are the `dns_records` output |
| `serving_reaper_enabled` | `false` | Turns on the reaper's schedule and the P1 alarms' actions (M4) |
| `serving_reaper_dry_run` | `true` | The reaper's `LOOM_RUNPOD_REAPER_DRY_RUN`; `false` lets it terminate pods (M4) |
| `instance_type` | `c8g.large` | Graviton only: the images are arm64. `t4g.medium` until 2026-12-10 (`docs/phase1-m3-spec.md` §14, §15 D3) |
| `db_deletion_protection` | `true` | Set `false` and apply before `terraform destroy` |
| `create_github_oidc_provider` | `true` | Set `false` when the account already has the GitHub OIDC provider |
| `region` | `us-east-1` | Must be `us-east-1` (a precondition on the health check fails the plan otherwise) |

Copy `terraform.tfvars.example` to `terraform.tfvars` (gitignored).

## Checks that need no AWS credentials

Run from this directory with Terraform 1.16.7 (CI pins the same version):

```
terraform fmt -check -recursive -diff
terraform init -backend=false -input=false -lockfile=readonly
terraform validate
terraform test          # mock providers, tests/*.tftest.hcl
```

CI (`terraform` job) also runs tflint (AWS ruleset) and `trivy config`; the configs are in
`.github/terraform/`. Inline ignore comments are not allowed; accepted trivy findings are
listed in `.github/terraform/trivyignore.yaml` and in "Accepted findings" below, and each
one per resource in `.github/terraform/trivy-findings.json` (CI runs trivy without the
ignore file too, and a finding on a resource the pin does not list fails it).

`terraform test` builds the Lambda zip into `.build/` (gitignored).

## Plan and apply

Never run these against AWS without the user's go-ahead (spec §5.5, Stage B, cost §14).

1. Bootstrap the state bucket once: in `infra/aws/state`, `terraform init`, then
   `terraform apply -var state_bucket=<name>`. Keep its local `terraform.tfstate`.
2. Here: copy `backend.hcl.example` to `backend.hcl` (gitignored), set the bucket, then
   `terraform init -backend-config=backend.hcl`.
3. `terraform plan` with read-only credentials. Before the state bucket exists, copy
   `backend_override.tf.example` to `backend_override.tf` and `terraform init -reconfigure`
   (local state; plan only).
4. `terraform apply`. Until the first deploy is healthy, H1 and H3 and the alarms whose
   missing data is breaching (P3, G3, S5) are in ALARM: expected (spec §5.3, runbook).

## M4 (`docs/phase1-m4-spec.md` §2)

What this stack holds for M4's prerequisites. Whichever apply first runs this code creates
them. The user's one yes for M4's `terraform apply` and `images` dispatch (spec §9 Q1,
2026-12-01) covers M4's apply only. This code is on `main`, so M3 Stage B's first apply
creates the three secret containers (+$1.20 a month), the IAM user
`loom-poolmgr-lease-writer` and the two site keys too. The user agreed to the $1.20 on
2026-12-01, and `docs/phase1-m3-spec.md` §14's recount (2026-12-02, about $69 a month)
includes it. The reaper needs neither: its defaults (dry run on, disabled) keep the M3
behaviour.

- **P6, P7, P9: three secret containers**, each read by the instance role only (its
  `PlatformSecrets` grant on `loom/platform/*`, `iam.tf:56-66`; the resource policy denies
  `GetSecretValue` to every other principal, `secrets.tf`):
  `loom/platform/poolmgr-runpod-key` (the manager's RunPod key for the serving account,
  plain string), `poolmgr-ssh` (the manager's SSH key; `loom-deploy secrets init` makes
  it once and never replaces it) and `poolmgr-lease-writer` (the lease writer's access
  key, JSON `access_key_id`, `secret_access_key`). `loom-deploy` reads the three only in
  the serving modes `m4-8b` and `m4-70b` (`docs/runbook-platform.md` §13). The reaper's
  `serving-runpod-key` stays the serving reaper's alone and denied to the instance role
  (`iam.tf:76-80`).
- **P9: the IAM user `loom-poolmgr-lease-writer`** (Q2 (b)): `s3:PutObject`,
  `s3:GetObject` and `s3:DeleteObject` on `<lease bucket>/serving/leases/*`, and
  `s3:ListBucket` on the lease bucket with `s3:prefix` like `serving/leases/*`; nothing
  else (`iam.tf:279-325`). As for `loom-ses-smtp`, Terraform makes no access key.
- **P10: site keys** `elastic_ip` (the EIP's address, as output `elastic_ip`) and
  `lease_bucket` (the lease bucket's name) in `/loom/platform/site`. `loom-deploy` reads
  them only in the m4 serving modes (the EIP into the serving file's
  `gateway_egress_cidrs`, the bucket into `LOOM_POOLMGR_LEASE_BUCKET`).
- **P11: the serving reaper live.** `LOOM_RUNPOD_REAPER_DRY_RUN` follows
  `serving_reaper_dry_run`, the schedule and the P1 alarms' actions follow
  `serving_reaper_enabled`. The defaults (`true`, `false`) are the M3 state, so an apply
  without the M4 values changes neither. `LOOM_RUNPOD_REAPER_PREFIX` stays unset: the
  serving rule matches `loom-serve-` names whatever the prefix.

The M4 values, in `terraform.tfvars`. They stay after M4 (spec §9 Q1):

```
serving_reaper_enabled = true
serving_reaper_dry_run = false
```

Put the reaper's key into `loom/platform/serving-runpod-key` before an apply with these:
with no value the first scheduled run fails and P1a fires.

Operator steps after the apply, from your laptop with your own credentials (your principal
may `PutSecretValue`; the secrets' policies deny only `GetSecretValue`):

1. The two RunPod keys of the serving account (P5): the reaper's into `serving-runpod-key`
   and the manager's into `poolmgr-runpod-key`, each a plain string read at the prompt
   and piped on stdin, as the runbook's Stripe step (`docs/runbook-platform.md` §4 step 2):

   ```sh
   read -rs KEY   # paste the key, press Enter
   printf %s "$KEY" | aws secretsmanager put-secret-value --region $AWS_REGION \
     --secret-id loom/platform/poolmgr-runpod-key --secret-string file:///dev/stdin
   unset KEY
   ```

2. The lease writer's key, piped from IAM straight into its secret, so it is never
   printed, pasted or written to a file:

   ```sh
   aws iam create-access-key --user-name loom-poolmgr-lease-writer \
     --query '{access_key_id: AccessKey.AccessKeyId, secret_access_key: AccessKey.SecretAccessKey}' \
     --output json \
     | aws secretsmanager put-secret-value --region $AWS_REGION \
         --secret-id loom/platform/poolmgr-lease-writer --secret-string file:///dev/stdin
   ```

   If the pipe fails after the key was created, delete that key (`aws iam
   list-access-keys --user-name loom-poolmgr-lease-writer`, then `aws iam
   delete-access-key --user-name loom-poolmgr-lease-writer --access-key-id <id>`) and run
   it again (IAM allows two keys per user). After a rotation, delete the old key.
   `loom-deploy apply --serving m4-*` renders the key for the poolmgr container as an AWS
   shared credentials file, `/run/loom/secrets/poolmgr/aws-credentials` (0400), with
   `AWS_SHARED_CREDENTIALS_FILE` naming it.

What the manager does with its records: it writes them (`put`,
`services/poolmgr/src/loom_poolmgr/manager.py:1502`) and deletes them when a pod is
terminated (`delete`, `manager.py:1607`). Nothing in it reads one: `S3LeaseRecords.get`
(`leases.py:144-154`) has no caller outside tests, and
`services/poolmgr/tests/test_poolmgr_m4_lease_calls.py` fails if one is added. S3 answers
a delete of a missing key with 204 whether or not the caller has `s3:ListBucket`. The
conditional `s3:ListBucket` is there because spec §9 Q2 (b) lists it; it would matter only
to a future caller of `get` (a get of a missing key answers 404 `NoSuchKey` to a caller
with `s3:ListBucket`, else 403 `AccessDenied`). The serving reaper, the one reader that
needs the 404, has unconditional `s3:ListBucket` on the bucket (`iam.tf:232-237`).

The instance role has no right on the lease bucket (user, 2026-12-01; `iam.tf:97-99`).
M3 gave it `s3:PutObject`, `GetObject` and `DeleteObject` on `serving/leases/*` when the
manager was to write as the role; Q2 (b) made them unused, so they were removed from
`iam.tf`, `docs/phase1-m3-spec.md` §5.2's iam row and §5.6's `s3:DeleteObject` row
together, and A6's test (`tests/platform_iam.tftest.hcl`) now fails if the role gets any
right on the lease bucket again. Nothing used them: the poolmgr container cannot reach
the role (IMDS hop limit 1, `ec2.tf:22`, and `AWS_EC2_METADATA_DISABLED=true` in its m4
environment, `services/devstack/src/loom_devstack/deploy.py:1123-1136`), nothing on the
host reads or writes a lease (`loom-deploy` never touches the bucket), and the serving
reaper reads them with its own role. A lease check run on the box host, where `aws`
reaches the role through IMDS, now fails with `AccessDenied`; the check below runs in the
poolmgr container.

Live check (free; spec C0 runs it again before each session): in an m4 serving mode, so
after `loom_deploy apply --release $SHA --serving m4-8b` and before the 8B session's first
wake (no pod runs; in mode `m3` the credentials file is not rendered, `deploy.py:1557-1560`).
It runs **inside the poolmgr container**, with the environment the manager has, and first
proves whose key it holds. Every line must pass:

```sh
sudo docker compose -p loom -f /var/lib/loom/releases/$SHA/compose.prod.yml \
  --env-file /run/loom/compose.env exec -T poolmgr python - <<'EOF'
import os
import boto3
from botocore.exceptions import ClientError

# The manager's environment: the writer's file, no instance metadata, no key variables.
assert os.environ["AWS_EC2_METADATA_DISABLED"] == "true"
assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == "/run/loom/secrets/poolmgr/aws-credentials"
assert "AWS_ACCESS_KEY_ID" not in os.environ and "AWS_PROFILE" not in os.environ
session = boto3.session.Session()
print("credentials from:", session.get_credentials().method)  # shared-credentials-file
arn = session.client("sts").get_caller_identity()["Arn"]  # needs no IAM grant
print("caller:", arn)
assert arn.endswith(":user/loom-poolmgr-lease-writer"), arn
s3 = session.client("s3")
bucket, key = os.environ["LOOM_POOLMGR_LEASE_BUCKET"], "serving/leases/m4-check"
s3.put_object(Bucket=bucket, Key=key, Body=b"")
s3.get_object(Bucket=bucket, Key=key)["Body"].read()
s3.delete_object(Bucket=bucket, Key=key)
s3.delete_object(Bucket=bucket, Key=key)  # missing now: 204 all the same
try:  # nothing outside the prefix
    s3.put_object(Bucket=bucket, Key="m4-check-outside", Body=b"")
    raise SystemExit("FAIL: the writer can put outside serving/leases/ (delete m4-check-outside)")
except ClientError as e:
    assert e.response["Error"]["Code"] == "AccessDenied", e
try:  # information only, below
    s3.get_object(Bucket=bucket, Key=key)
except ClientError as e:
    print("get of a missing record:", e.response["Error"]["Code"])
print("lease writer check passed")
EOF
```

The caller line is the proof: the ARN of `loom-poolmgr-lease-writer`, never the instance
role's `assumed-role/...`. The last get is for information only (not a gate; the manager
makes no such call): `NoSuchKey` or `AccessDenied` says whether the prefix-conditioned
grant is enough for a future caller of `S3LeaseRecords.get`.

Monthly cost of the M4 additions (us-east-1 list prices):

| Item | Per month |
|---|---|
| Three secret containers at $0.40 each (the stack's total goes from 11 to 14, $4.40 to $5.60) | $1.20 |
| Secrets Manager API calls ($0.05 per 10,000; a few per deploy) | under $0.01 |
| IAM user, the two site keys (Standard parameter) | free |
| Serving reaper live: 2,880 runs at 128 MB for a few seconds each | under $0.02 (inside Lambda's free tier where it applies) |
| Lease records: S3 puts, gets and deletes ($0.005 per 1,000 puts) while serving pods run | cents |

## Outputs

`releases_bucket`, `lease_bucket`, `dns_records` (create these at your DNS host when
`route53_zone_id` is null), `elastic_ip`, `instance_id`, `rds_endpoint`,
`rds_master_secret_arn`, `ecr_repository_urls`, `github_images_role_arn`,
`alerts_topic_arn`, `site_parameter`, `ses_smtp_user`, `poolmgr_lease_writer_user`,
`serving_reaper_function`.

## Accepted findings

tflint (AWS ruleset 0.50.0) is clean. `trivy config` (0.76.1, embedded checks) reports the
findings below on this stack. None is fixed in code, for the reason given; each needs an
entry in `.github/terraform/trivyignore.yaml` (the user's to accept) before CI's trivy
step passes. Spend and the spec's own choices drive most of them.

| ID | Severity | Resource | Reason |
|---|---|---|---|
| AWS-0095 | HIGH | `aws_sns_topic.alerts` | Encrypting the topic needs a customer-managed key (about $1 a month) whose policy lets CloudWatch alarms publish; the AWS-managed `alias/aws/sns` key blocks alarm delivery. The topic carries alarm names only |
| AWS-0132 | HIGH | `aws_s3_bucket_server_side_encryption_configuration.leases`, `.releases` (and `state` in `infra/aws/state`) | SSE-S3 (AES256) instead of a customer-managed KMS key (spec §5.2 "SSE"; key cost and policy for no gain: one account, no sensitive content) |
| AWS-0104 | CRITICAL | `aws_security_group.instance` | The box needs outbound internet (package mirrors, ECR, S3, Stripe, SES, Let's Encrypt); destination IPs are not fixed. Ingress is 80/443 only |
| AWS-0178 | MEDIUM | `aws_vpc.platform` | No VPC flow logs: extra log group, role and ingestion cost; the spec lists none |
| AWS-0090 | MEDIUM | `aws_s3_bucket.leases`, `.releases` | Versioning is off by the spec (§5.2 s3, §5.6), and a test pins it |
| AWS-0089 | LOW | `aws_s3_bucket.leases`, `.releases` (and `state`) | No access-log bucket; CloudTrail covers management events |
| AWS-0017 | LOW | `aws_cloudwatch_log_group.platform`, `.prometheus`, `.serving_reaper` | Log groups use the default encryption, not a customer-managed key |
| AWS-0027 | LOW | `aws_ebs_volume.data` | Encrypted with the AWS-managed key, not a customer-managed one |
| AWS-0033 | LOW | `aws_ecr_repository.loom` (six) | Same, for the repositories |
| AWS-0098 | LOW | `aws_secretsmanager_secret.platform` (ten: `stripe`, `auth`, `internal-token`, `app-db-password`, `redis`, `pod-ca`, `poolmgr-client`, `ses-smtp`, `grafana`, `serving-runpod-key`) | Secrets use the AWS-managed key; a customer-managed key would add cost and a second policy to every reader |
| AWS-0143 | LOW | `aws_iam_user.ses_smtp` | The SES SMTP user holds its policy directly (spec §5.2, and a test reads `aws_iam_user_policy.ses_smtp`) |
| AWS-0133 | LOW | `aws_db_instance.platform` | Performance Insights is off: the spec does not ask for it, and support on `db.t4g.micro` is unverified without AWS access |
| AWS-0066 | LOW | `aws_lambda_function.serving_reaper` | No X-Ray tracing: its role is an exact allowlist (spec §5.6, A6) with no tracing permission |

The table above is what the user accepted for M3 on 2026-11-19, test mode only (trivy on
this stack at 2a52a13; LM11 reviews it before live mode). CI labels each pinned finding
from that tree: `user-2026-11-19` only if trivy reports the same finding there and that
tree's ignore file (the 13 entries accepted) names its check ID and file.

### Muted since M4, NOT reviewed by the user (LM11)

The ignore entries match a check ID and a file, so these resources, added after the
acceptance in files it covers, were muted with no review (gate audit 2.18, 2026-12-05).
They are pinned as `pending-LM11` in `.github/terraform/trivy-findings.json`: CI passes
with them, which is not an acceptance. **For the user's review, by name:**

| ID | Severity | Resource | Added | Why it is muted today |
|---|---|---|---|---|
| AWS-0098 | LOW | `aws_secretsmanager_secret.platform["pod-ca-next"]` | 1b27f47 (M4-1, 2026-11-30) | AWS-managed key, as for the ten accepted secrets |
| AWS-0098 | LOW | `aws_secretsmanager_secret.platform["poolmgr-runpod-key"]` | 80dc7c0 (M4, 2026-12-01) | Same |
| AWS-0098 | LOW | `aws_secretsmanager_secret.platform["poolmgr-ssh"]` | 80dc7c0 (M4, 2026-12-01) | Same |
| AWS-0098 | LOW | `aws_secretsmanager_secret.platform["poolmgr-lease-writer"]` | 80dc7c0 (M4, 2026-12-01) | Same |
| AWS-0143 | LOW | `aws_iam_user.poolmgr_lease_writer` | 80dc7c0 (M4, 2026-12-01) | The user holds its one inline policy (the lease prefix only) directly. The design is the user's choice in `docs/phase1-m4-spec.md` §9 Q2 (b); that choice is not a review of this finding |

The two tables, the pin and the frozen sets in
`services/devstack/tests/test_devstack_ci_trivy_pin.py` must name the same resources, and
CI checks the pin against trivy's actual output. A name trivy reports differently is not
corrected in the pin alone: the difference is resolved by name in all three, and a finding
none of them lists is a new one, pending until the user reviews it here.

## Resource count and names (spec A28)

Counted from the code with the default variables (`route53_zone_id = null`,
`create_github_oidc_provider = true`): `grep -h '^resource' *.tf` gives **92 resource
blocks**; four of them fan out (`aws_secretsmanager_secret` and `_secret_policy`: 14 each;
`aws_ecr_repository` and `aws_ecr_lifecycle_policy`: 6 each) and `aws_route53_record` has
none without a zone id, so a plan with defaults has **127 resource instances**. Per type
(block count; instances where different): `aws_cloudwatch_metric_alarm` 25 (24 in
`alarms.tf`, H3 in `healthcheck.tf`); `aws_secretsmanager_secret` 1 block
(14 instances); `aws_secretsmanager_secret_policy` 2 blocks (`platform`, 14 instances, and
`rds_master`, 1: the RDS-managed master secret's policy);
`aws_ecr_repository` and `aws_ecr_lifecycle_policy` 1 block each (6 instances each);
`aws_route53_record` 1 block (0 instances with defaults); `aws_iam_role` 4 (`instance`,
`github_images`, `serving_reaper`, `dlm`); `aws_iam_role_policy` 3;
`aws_iam_role_policy_attachment` 2; `aws_iam_openid_connect_provider` 1;
`aws_iam_instance_profile` 1; `aws_iam_user` and `aws_iam_user_policy` 2 each (`ses_smtp`,
`poolmgr_lease_writer`);
`aws_cloudwatch_log_group` 3 (`/loom/platform`, `/loom/platform/prometheus`, the serving
reaper's); `aws_s3_bucket`, `_policy`, `_public_access_block` and
`_server_side_encryption_configuration` 2 each (`leases`, `releases`); `aws_subnet` 3;
`aws_route_table` 2; `aws_route_table_association` 3; `aws_security_group` 2;
`aws_vpc`, `aws_default_security_group`, `aws_internet_gateway`, `aws_instance`,
`aws_ebs_volume`, `aws_volume_attachment`, `aws_eip`, `aws_eip_association`,
`aws_dlm_lifecycle_policy`, `aws_db_instance`, `aws_db_parameter_group`,
`aws_db_subnet_group`, `aws_budgets_budget`, `aws_sns_topic`,
`aws_sns_topic_subscription`, `aws_route53_health_check`, `aws_ssm_parameter`,
`aws_sesv2_configuration_set`, `aws_sesv2_email_identity`,
`aws_sesv2_email_identity_mail_from_attributes`, `aws_lambda_function`,
`aws_lambda_function_event_invoke_config`, `aws_lambda_permission`,
`aws_cloudwatch_event_rule` and `aws_cloudwatch_event_target` 1 each. Recount with the
same `grep` after any change here. (`terraform test` runs under mock providers and prints
no resource total.) The RDS-managed master secret is created by RDS, not Terraform; only
its resource policy (`rds_master`) is Terraform's. The A28 plan (2026-12-01) and B2's
apply had 91 blocks and 126 instances, before `rds_master` (2026-12-06).

## Teardown (spec §6.10, B22)

A plain `terraform destroy` fails on purpose: the data volume has `prevent_destroy`, the
instance has `disable_api_termination`, the database has `deletion_protection`, and the
ECR repositories and buckets refuse to delete while they hold objects. Nothing is
weakened in code; run these steps in order, with the user's go-ahead, from this
directory. Replace `<region>` with `us-east-1`.

0. Stop the stack on the box first (SSM or SSH): stop the compose services
   (`sudo docker compose -p "${LOOM_DEPLOY_PROJECT:-loom}" down`; with `-p` compose finds the
   containers by project label and needs no file, and the data stays in the bind mounts under
   `/var/lib/loom`) and the CloudWatch agent (`sudo systemctl stop amazon-cloudwatch-agent`).
   Alarms and the H3 health check fire from here on. The snapshot in step 1
   is then consistent, and the agent cannot recreate the `/loom/platform/prometheus` log
   group while destroy deletes it.
1. Keep the data, if wanted: `aws ec2 create-snapshot --volume-id <data volume id>
   --description loom-platform-final` (find the id in the console or `terraform state show
   aws_ebs_volume.data`) and wait for it to complete. The DLM snapshots stay after the
   policy is deleted; delete them by hand when no longer needed.
2. Database: `terraform apply -var db_deletion_protection=false` (add your usual `-var`s
   or `terraform.tfvars`; review the plan: it should show only `deletion_protection` changing). Destroy takes a final snapshot
   named `loom-platform-final`; if one exists from an earlier teardown, delete it first or
   the destroy fails.
3. Drop the volume from state so destroy can proceed: `terraform state rm
   aws_volume_attachment.data aws_ebs_volume.data`. The volume detaches when the instance
   terminates and stays in the account; delete it by hand after step 1.
4. Turn off termination protection: `aws ec2 modify-instance-attribute --instance-id
   <instance id> --no-disable-api-termination`.
5. Empty the ECR repositories (`loom/gateway`, `billing`, `web`, `poolmgr`, `devstack`,
   `caddy`): for each, list `aws ecr list-images --repository-name loom/<name>` and
   remove them with `aws ecr batch-delete-image --repository-name loom/<name>
   --image-ids ...`, or `aws ecr delete-repository --force --repository-name loom/<name>`
   followed by `terraform state rm 'aws_ecr_repository.loom["<name>"]'
   'aws_ecr_lifecycle_policy.loom["<name>"]'`.
6. Empty the buckets (versioning is off, so no version cleanup): `aws s3 rm
   s3://<releases bucket> --recursive` and the same for the lease bucket
   (`terraform output lease_bucket`).
7. `terraform destroy`. Secrets are deleted with a 7-day recovery window, so the names
   `loom/platform/*` cannot be reused for 7 days; to reuse them sooner run `aws
   secretsmanager delete-secret --force-delete-without-recovery --secret-id <name>` for
   each. The Elastic IP is released and the DNS records (when Terraform owns them) are
   removed; remove records you created by hand at your DNS host. The users `loom-ses-smtp`
   and `loom-poolmgr-lease-writer` have `force_destroy`, so their access keys (created
   outside Terraform) are deleted with them; no separate key step is needed.
8. Optional: the state stack. B22 keeps the state bucket and D8 plans a re-apply in M4, so
   normally leave it. If you do remove it, do it last: empty `infra/aws/state`'s bucket including every object version
   AND every delete marker (`aws s3api list-object-versions` and `delete-objects`; both
   kinds must go), then `terraform state rm
   aws_s3_bucket.state` (its `prevent_destroy` blocks destroy) and `aws s3 rb
   s3://<state bucket>`; `terraform destroy` there then removes the rest (versioning,
   encryption and public-access configuration). Do this only after step 7: the platform
   state lives in that bucket.
