# Runbook: the Phase 1 control plane on AWS (M3)

Operating the platform (gateway, billing, web, pool manager, Redis, Prometheus, Grafana
behind Caddy) on one EC2 box with RDS: Stage B from `terraform apply` to teardown, the
deploy, the P4 rule, rollback, secrets, the Stripe endpoint, SES, Google, the alarm test.
The design is [phase1-m3-spec.md](phase1-m3-spec.md) (§4, §6, §10); the interfaces are
[phase1-contracts.md](phase1-contracts.md) §2. The pod CA is
[runbook-pod-ca.md](runbook-pod-ca.md), Stripe is [runbook-stripe.md](runbook-stripe.md).

**Spending money.** Everything from section 2 on starts or keeps paid AWS resources. Do it
only after the user's separate yes and cap for Stage B (spec §14). Nothing here runs RunPod
but §13's m4 serving modes (M4): in the default mode, `m3`, the backend on the box is the
mock.

Variables used below (set them in your shell; none is a secret):

```sh
export AWS_REGION=us-east-1
export SHA=<the release's 40-character git sha>
export BUCKET=<terraform output releases_bucket>
export INSTANCE=<the instance id, terraform output>
```

## 0. What runs where

```
operator --(aws ssm send-command / start-session)--> box: loom-deploy (host Python 3.12)
box: Caddy 80/443 -> web, gateway, billing   | redis, prometheus, grafana, poolmgr
     /run/loom   tmpfs: rendered secrets and env files (lost at reboot, section 7)
     /var/lib/loom   data volume: release.json, apply-in-progress.json, deploy.log,
                     releases/<sha>/, redis AOF, settle spool, caddy certificates,
                     poolmgr state, prometheus TSDB
RDS PostgreSQL 16 (TLS verify-full), Secrets Manager, SSM parameter /loom/platform/site
```

Only 80 and 443 are open. There is no SSH: the operator uses SSM. Grafana and Prometheus
are on `127.0.0.1` and are reached with port forwarding (section 9).

## 1. One-time GitHub setup (before the first image build)

`.github/workflows/images.yml` builds the arm64 images and uploads the release. It runs
by manual dispatch on a commit of `main` and nothing else:

1. Repository settings, Environments: create `platform-images`, deployment branches
   **`main` only**. The AWS role trusts only the subject
   `repo:arulster17@43119840/loom@1405157455:environment:platform-images` (GitHub's immutable
   subject, with the owner's and the repository's numeric ids), so this rule is the branch
   check.
2. Repository settings, Variables: `LOOM_IMAGES_ROLE_ARN` (the OIDC role Terraform makes)
   and `LOOM_RELEASES_BUCKET` (the releases bucket). They are not secrets.

## 2. Terraform (B1, B2)

Remote state first (`infra/aws/state`, its own local state, which you keep), then the
platform stack; see `infra/aws/platform/README.md` for the variables (`domain`,
`brand_name`, `ops_email`, `releases_bucket`, `budget_usd`; no defaults for the first
four). `ops_email` gets the alarm and budget mail; the optional `site_email` (default
`ops_email`) is the site's TLS contact and the acceptance run's admin sign-in address,
which must be an SES-verified recipient while SES is in the sandbox.

- B1: apply `infra/aws/state`; write `infra/aws/platform/backend.hcl` from
  `backend.hcl.example`; `terraform init -backend-config=backend.hcl`.
- B2: `terraform apply` in `infra/aws/platform`. Record the outputs. Confirm the SNS
  subscription mail and the budget. A second `terraform plan` shows no changes.

**Expected alarms.** From `terraform apply` until the first deploy is healthy (section 5),
H1 and H3 are in ALARM (nothing is scraped and nothing answers on `hooks.`), and so are
the other alarms whose missing data is breaching and whose metric only the running stack
publishes (P3, G3, S5). That is expected: acknowledge those mails and check that each
sends its OK mail after the first deploy. One still in ALARM then is a real fault.

## 3. DNS, SES, Stripe, Google (B3, B7, B24)

- **DNS** (B3): if `route53_zone_id` was set Terraform wrote the records; otherwise create
  the ones `terraform output` lists at your DNS host: A records for the apex, `api` and
  `hooks` to the Elastic IP, the CAA record, the SES DKIM CNAMEs, MAIL FROM and DMARC.
  Check: `dig +short <domain> api.<domain> hooks.<domain>` all give the Elastic IP.
- **SES**: DKIM verifies in minutes to 72 h. Request production access in the SES console
  (use case: transactional sign-in mail). Until it is granted, only verified addresses
  receive sign-in mail (B24 uses one: an email identity made by hand with `loom-admin`, not
  in Terraform). Once production access is granted, that recipient may be deleted with
  `aws sesv2 delete-email-identity --email-identity <address>` (the address, never the
  domain identity), or kept.
- **Stripe**: a sandbox used only by this box. Create a **restricted** key `rk_test_...`
  with *Checkout Sessions: write* only, and the webhook endpoint
  `https://hooks.<domain>/stripe/webhook` with the five event types of spec §8.2 at the
  sandbox's default API version; note its signing secret `whsec_...`. Details and the
  resend procedure: [runbook-stripe.md](runbook-stripe.md). The endpoint may be registered
  before the box exists (Stripe retries until it answers).
- **Google** (optional; the web app runs without it): an OAuth client with redirect URI
  `https://<domain>/api/auth/callback/google`.
- The Stripe sandbox's public business name is set in the Stripe dashboard.

## 4. Secrets (B4)

All values live in Secrets Manager as `loom/platform/<name>`; none is ever on a command
line, in a compose file, in the release manifest or in a log. The instance role cannot read
`serving-runpod-key` (explicit deny); `loom-deploy` never names it.

Run on the box through SSM. `loom-deploy.py` is the module itself, copied into every
release; the first time, take it from the releases bucket (after section 5's image build).
Run it with `python3.12 -S` (the boot script installs 3.12; the host's `python3` is the
older system Python). Only the secrets' creation uses Run Command here (Run Command keeps
its parameters in history, so no secret value goes through it); everything that reads a secret value runs in an interactive session on the box
(`aws ssm start-session --region $AWS_REGION --target $INSTANCE`, then `sudo -i`), because
each secret's policy lets only its reader role (the instance role) read it: your own
principal cannot, by design.

```sh
aws ssm send-command --region $AWS_REGION --instance-ids $INSTANCE \
  --document-name AWS-RunShellScript --comment "loom-deploy secrets init" \
  --parameters 'commands=["aws s3 cp s3://'$BUCKET'/releases/'$SHA'/loom-deploy.py /var/lib/loom/loom-deploy.py","python3.12 -S /var/lib/loom/loom-deploy.py secrets init"]'
aws ssm get-command-invocation --region $AWS_REGION --instance-id $INSTANCE --command-id <id>
```

1. `secrets init` generates `internal-token`, `app-db-password`, `auth` (`auth_secret`),
   `redis` (password, CA, server certificate with SAN `redis`), `pod-ca` (2 years),
   `poolmgr-client`, `grafana`. It prints which it generated and which already had a value
   (never a value) and never overwrites one. **Run it before you put Google values into
   `auth`**: a secret that already has a value is left whole, so an `auth` holding only the
   Google keys would lack `auth_secret` and `apply` would stop naming it.
2. Put the Stripe values from **your laptop** (or, on native Windows, the box as in the
   note below), not Run Command (your
   principal may `PutSecretValue`; the secrets' policies deny only `GetSecretValue` to
   everyone but the reader role). Read both at the prompt (not echoed, not in shell
   history, not on a command line), build the JSON with `jq`, and pipe it on stdin. Anyone
   holding the webhook secret can forge credit events, so keep it out of history:

   ```sh
   read -rs SK   # paste the rk_test_ key, press Enter
   read -rs WH   # paste the whsec_ signing secret, press Enter
   jq -n --arg secret_key "$SK" --arg webhook_secret "$WH" \
     '{secret_key: $secret_key, webhook_secret: $webhook_secret}' \
     | aws secretsmanager put-secret-value --region $AWS_REGION \
         --secret-id loom/platform/stripe --secret-string file:///dev/stdin
   unset SK WH
   ```

   Google: merge `google_id` and `google_secret` into the `auth` JSON **on the box**, in an
   interactive session (the secret's policy denies reading it from your laptop; the
   instance role may read and put it). The values are typed at the prompt, not put on a
   command line:

   ```sh
   aws ssm start-session --region $AWS_REGION --target $INSTANCE
   # on the box:
   sudo -i
   python3.12 -S - <<'EOF'
   import getpass, json, subprocess
   def aws(*a, **k):
       return subprocess.run(["aws", "secretsmanager", *a, "--region", "us-east-1"],
                             check=True, text=True, **k)
   cur = json.loads(aws("get-secret-value", "--secret-id", "loom/platform/auth",
                        "--query", "SecretString", "--output", "text",
                        stdout=subprocess.PIPE).stdout)
   cur["google_id"] = getpass.getpass("google_id: ")
   cur["google_secret"] = getpass.getpass("google_secret: ")
   aws("put-secret-value", "--secret-id", "loom/platform/auth",
       "--secret-string", "file:///dev/stdin", input=json.dumps(cur))
   EOF
   ```

   **Operator on Windows.** The laptop puts here (Stripe above, `ses-smtp-password` below,
   which also puts with `file:///dev/stdin`) need a POSIX shell: Git Bash has no `jq`, and
   the Windows `aws.exe` cannot read `--secret-string file:///dev/stdin`. Run them from
   WSL, or do a put on the box in an interactive session as root with the Google block's
   `getpass` pattern (for Stripe: `json.dumps` of the two keys read with `getpass`, no
   `get-secret-value`). The `ses-smtp-password` pipe starts with `aws iam
   create-access-key`, which the instance role cannot call, so it stays off the box: use WSL.
3. **SES SMTP**: two steps, because only your own (operator) credentials may call IAM; the
   instance role has no `iam:` action.
   a. Get `loom-deploy.py` onto your laptop (any Python 3.9 or later; it uses only the
      standard library):

      ```sh
      aws s3 cp s3://$BUCKET/releases/$SHA/loom-deploy.py ./loom-deploy.py
      ```

   b. On your laptop, pipe the new access key for the IAM user `loom-ses-smtp` straight
      into the derivation, so the secret is never printed, pasted, put in a file or in
      the clipboard (it is read from stdin, not a command-line argument):

      ```sh
      aws iam create-access-key --user-name loom-ses-smtp \
        | AWS_REGION=$AWS_REGION python3 -S loom-deploy.py ses-smtp-password
      ```

      If the pipe fails after the key was created (no `python3`, `PutSecretValue` denied,
      wrong directory), the new key's secret is lost: delete that key
      (`aws iam list-access-keys --user-name loom-ses-smtp`, then
      `aws iam delete-access-key --user-name loom-ses-smtp --access-key-id <id>`) and run
      the pipe again (IAM allows two keys per user).

   Why on the laptop: `ses-smtp-password` needs only the `aws` CLI, Python 3.9+ and
   `secretsmanager:PutSecretValue` on `loom/platform/ses-smtp` with your credentials (the
   secret's policy denies only `GetSecretValue` to you); it never reads the box's paths.
   `loom-deploy` prints neither the access key secret nor the derived password. After a
   rotation, delete the IAM user's old access key.
4. Check (B4): with each of your profiles, `aws sts get-caller-identity` (the expected
   principal) and `aws secretsmanager list-secrets` showing all 14 `loom/platform/`
   secrets of `infra/aws/platform/secrets.tf` (M3's 11, `pod-ca-next` and
   `serving-runpod-key` among them, and M4's `poolmgr-runpod-key`, `poolmgr-ssh` and
   `poolmgr-lease-writer`). Then for each, `describe-secret` succeeds and lists an
   `AWSCURRENT` version in `VersionIdsToStages` (every secret has a value; `pod-ca-next`
   holding `{}` counts; `serving-runpod-key`, `poolmgr-runpod-key` and
   `poolmgr-lease-writer` have none until M4's operator steps put them: record each
   secret without one by name, and B4 is partly until it has a version). Then check, do not assume, that
   your own principal cannot read any secret (only its reader role can, `secrets.tf`):
   for each, `get-secret-value --secret-id loom/platform/<name> --query ARN --output
   text` fails with `AccessDeniedException`. Only that error counts: any other answer
   (`ResourceNotFoundException` for a secret with no version, an expired token, a region
   error) leaves that secret unchecked. A read that is wrongly allowed still sends the
   value to your machine (`--query` trims only the printout), so record the error codes
   only. Do the same for the RDS-managed master secret, the 15th (its policy is
   `secrets.tf`'s `rds_master`): its ARN comes from `aws rds describe-db-instances
   --db-instance-identifier loom-platform --query
   'DBInstances[0].MasterUserSecret.SecretArn' --output text`; `describe-secret` on it
   lists an `AWSCURRENT` version, and `get-secret-value --secret-id <that ARN> --query ARN
   --output text` fails with `AccessDeniedException`. Until every secret answers so, B4 is
   partly (`docs/phase1-m3-acceptance.md`).

## 5. Images and the first deploy (B5, B6)

**Images (B5).** Run the `images` workflow (Actions, *Run workflow*, branch `main`). It
builds the six Loom images for arm64, pushes them to ECR tagged with the git sha, and
uploads to `s3://$BUCKET/releases/`: `<sha>.json` (the manifest: image digests, migration
count, the compose file's and the bundle's sha256), `<sha>/compose.prod.yml`,
`<sha>/deploy.tar.gz` (the `deploy/` directory) and `<sha>/loom-deploy.py`. Compose uses
digests only. The Caddy image is built from `deploy/caddy/` (`go.mod`/`go.sum` pin Caddy
and the rate-limit module).

**Run loom-deploy: in an interactive session.** `apply`, `rollback` and `acceptance` take
minutes, and `acceptance` stops for operator input (m3-g, m3-s). Run Command shows no
output until the command ends, and `aws ssm wait command-executed` gives up after about
100 seconds, so none of the three can be driven that way (an `apply` polled with
`get-command-invocation` can: "SSM sessions in practice" below). Open a session and define a
helper (the commands below that say `loom_deploy` mean this one, in the session):

```sh
aws ssm start-session --region $AWS_REGION --target $INSTANCE
# on the box (the session user is ssm-user; sudo gives the root the secrets and docker need):
export AWS_REGION=us-east-1 BUCKET=<releases bucket> SHA=<the release's sha>
sudo aws s3 cp s3://$BUCKET/releases/$SHA/loom-deploy.py /var/lib/loom/loom-deploy.py
loom_deploy() { sudo env AWS_REGION=$AWS_REGION ${LOOM_DEPLOY_ACME_STAGING:+LOOM_DEPLOY_ACME_STAGING=1} \
  python3.12 -S /var/lib/loom/loom-deploy.py "$@"; }
```

A session ends if the connection drops: run `tmux` first if it might (it is not
installed by default), or re-run `apply` (it is repeatable). For a short subcommand from
your laptop (`status`, `secrets init`) Run Command works; poll it, with an explicit
execution timeout:

```sh
loom_deploy_remote() {  # usage: loom_deploy_remote <loom-deploy arguments...>, short ones only
  id=$(aws ssm send-command --region $AWS_REGION --instance-ids $INSTANCE \
    --document-name AWS-RunShellScript --comment "loom-deploy $1" --timeout-seconds 60 \
    --parameters "executionTimeout=[\"600\"],commands=[\"aws s3 cp s3://$BUCKET/releases/$SHA/loom-deploy.py /var/lib/loom/loom-deploy.py\",\"python3.12 -S /var/lib/loom/loom-deploy.py $*\"]" \
    --query Command.CommandId --output text) || return 1
  case $id in ""|None) echo "send-command returned no command id" >&2; return 1;; esac
  n=0
  while :; do
    st=$(aws ssm get-command-invocation --region $AWS_REGION --command-id $id \
      --instance-id $INSTANCE --query Status --output text 2>/dev/null) || st=Pending
    case $st in Pending|InProgress|Delayed) sleep 5;; *) break;; esac
    n=$((n + 1))
    if [ $n -ge 130 ]; then  # about 11 minutes: past the 600 s execution timeout
      echo "command $id still $st after $n polls; check it with get-command-invocation" >&2
      return 1
    fi
  done
  aws ssm get-command-invocation --region $AWS_REGION --command-id $id --instance-id $INSTANCE \
    --query '[Status,StandardOutputContent,StandardErrorContent]' --output text
  [ "$st" = Success ]  # the helper's exit status is the remote command's outcome
}
```

**SSM sessions in practice** (Stage B, 2026-12-02):

- Paste one line at a time: a multi-line paste into the session gets mangled (the lines
  run together). Type the helper above as single lines (`loom_deploy() { ...; }` on one
  line, without the `\`).
- A session closes after 20 minutes idle. Reconnect with `aws ssm start-session --region
  $AWS_REGION --target $INSTANCE`, run `bash`, then the `export` line and the
  `loom_deploy` definition again.
- Steps that need no operator input can run as Run Command (`AWS-RunShellScript`, as
  root) instead: B20's step 2(a), its three full `apply`s and every gate ran so, polled
  with `get-command-invocation` (not `aws ssm wait`). Send one at a time, and first check
  that none is in progress: `aws ssm list-commands --region $AWS_REGION --filters
  key=Status,value=InProgress --no-paginate --query 'length(Commands)' --output text`
  prints `0` (without `--no-paginate` it prints one count per page). `acceptance` still
  needs a session (m3-g and m3-s wait for the operator).

**First issuance (staging certificates).** Let's Encrypt's production CA rate-limits
failures, so the first deploy gets staging certificates, then production. In the session:

```sh
LOOM_DEPLOY_ACME_STAGING=1 loom_deploy apply --release $SHA
```

With that variable `apply` renders `LOOM_ACME_CA` (the staging directory) into
`env/caddy.env`. Check with `curl -vk https://<domain>/` that the certificate is issued by
the staging CA (browsers do not trust it). Then apply the same release **without** the
variable (`loom_deploy apply --release $SHA` in a shell where it is unset): Caddy requests
production certificates (they are kept on the data volume, per CA).

**`apply` order** (stops at the first failure; every step is a line of
`/var/lib/loom/deploy.log`, JSON Lines):

1. fetch the manifest and files, check both sha256s and that the bundle's
   `compose.prod.yml` is the named one; extract to `/var/lib/loom/releases/<sha>/`;
2. read the secrets and the site parameter with the instance role; render
   `/run/loom/compose.env`, `env/<service>.env` (0400) and `secrets/<service>/` (0500
   directories, 0400 files owned by the service's uid) on the tmpfs; every database URL is
   checked for `sslmode=verify-full` and the RDS CA file (D10); the pod CA bundle
   (`pod-ca` + `pod-ca-next`, the gateway's `pod-ca.crt` and the poolmgr's
   `ca-bundle.crt`), the CA key pairs and `poolmgr-client` are checked before anything is
   written, and a CA rollover step out of order is refused (`docs/runbook-pod-ca.md`;
   `--force-ca-switch` lifts the order checks for a compromised key); the bundle is printed;
3. ECR login (once per registry the images name), `docker compose pull`;
4. `migrate` as the RDS owner `loom_owner` (creates `loom_platform` on the first deploy,
   applies the migrations, creates or updates `loom_app`); exit 0 required;
5. write `/var/lib/loom/apply-in-progress.json` (the marker of an unfinished apply), then
   `up -d --no-deps <service>` then wait healthy, in the order **redis** (only if its
   image changed, or the marker was already there), **billing**, **gateway**, **poolmgr**,
   web, caddy, prometheus, grafana; a service is healthy when `docker inspect` says
   `healthy` (or `running` with no healthcheck) within `LOOM_DEPLOY_HEALTH_TIMEOUT_S` (300);
6. record the release in `/var/lib/loom/release.json`, then remove the marker.

Exit codes: 0 done, 2 refused (the reason on stderr, nothing changed: not on a tmpfs, the
site parameter lacks a key, the P4 rule, `--only` while the marker is set, a pod CA problem
or rollover step out of order), 1 any other failure. Rendered files stay after a failed
step; the next apply renders them again.

**After a failed apply.** An apply that stops during step 5 (or is cut off during it: a
dropped session, a reboot) leaves the marker, and `release.json` still names the release
from before it, though some services may already run the new one. `loom_deploy status`
shows the marker on its first line. Until a full apply succeeds, every `apply --only` and
`loom_deploy acceptance` are refused (exit 2, naming the marker). Re-apply the current
release, the `recorded:` one on `status`'s first line (also its `release` line):
`loom_deploy apply --release <current>` (all services, no `--only`), or apply the new
release again once its problem is fixed. If `status` says no release is recorded (the first
apply failed), apply that release again. Do not use `rollback` for this: it goes to the
release before the current one (`previous`), not back to the current one. Do not delete the
marker by hand. Run these with a `loom-deploy.py` that knows the marker: the failed
release's (or a later one's). Both helpers run the copy fetched for `$SHA`, and
`loom_deploy_remote` fetches it again on every call, so keep `SHA` at the failed release,
in the session and on your laptop, until the full apply succeeds. A copy from a release
before this rule neither refuses `--only` nor removes the marker.

**CloudWatch agent.** Install its config on the box once, after the first apply (both files
are in the extracted release bundle), then start it; do it before the B6 check, because
that check waits for the "OK" mails of alarms that only the agent's series can clear (H1,
P3, G3, S5). In the session:

```sh
rel=/var/lib/loom/releases/$SHA
sudo cp $rel/cloudwatch-prometheus.yml /opt/aws/amazon-cloudwatch-agent/etc/loom-prometheus.yml
sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 \
  -c file:$rel/cloudwatch-agent.json -s
```

The agent scrapes `127.0.0.1:9100-9102` and sends only the series spec §5.3 names, with
the dimension sets the alarms read, to namespace `Loom/Platform` through the log group
`/loom/platform/prometheus`. It also sends `disk_used_percent` for `/` and
`/var/lib/loom`, each with `{path, fstype}` and the `{path}` aggregate the alarms read
(two metrics per path; no host or device dimension), and `mem_used_percent` with none.

**B6 check.** `loom_deploy status`: every service healthy, `loom_app` created. No
`LOOM_ENV` in any container, printing only the variable names (the values are secrets):

```sh
for c in $(sudo docker ps -q); do
  sudo docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $c | cut -d= -f1
done | sort -u | grep -x LOOM_ENV || echo "LOOM_ENV: absent (ok)"
```

From the internet: `https://<domain>/signin` shows the product name in its title and
heading. Then, with the agent running, each alarm that began in ALARM (section 2) sends
its OK mail.

**Every release: the CloudWatch log scan (required from 2026-12-05).** m3-i scans the
containers' logs only; the log group `/loom/platform` is scanned by hand. B26 scanned it
once (2026-12-02, release 2b2c7fd); releases 7b07406, 076e3db and 9cf1e8d were not
scanned. A release without the scan is "not scanned", never "checked".

- When: after every full apply of a release sha not yet scanned on this box, in serving
  mode m3 (mock pods, free), before any acceptance session or other use of that release;
  and after every M4 session, over that session's window.
- The release scan is B26's m3-i half, with the operator's read-only credentials and plain
  `aws`:
  1. Get a test org's API key for the scan (the user makes it in the web app, as for B26).
     Send one request through `https://api.<domain>/v1` with a fresh random canary in the
     prompt; note its request id and time.
  2. At least 5 minutes later, run `aws logs filter-log-events --log-group-name
     /loom/platform --start-time <request time - 60 s, in ms> --filter-pattern
     '"<string>"'` for each of: the canary, its prefix, a fragment of the completion, the
     key and its secret half. Expect 0 events each. Repeat on `/loom/platform/prometheus`
     (the agent's metrics: no request text belongs there).
  3. Positive control: the same window unfiltered has events in both groups, and the
     request id is found in `/loom/platform` (metadata only). Without the control the scan
     is invalid (logs not delivered yet): wait and repeat. Zero hits with no control is
     never a pass.
  4. Revoke the key.
- The M4 session scan, over the session's window (start to teardown): the same search for
  fragments of the session's prompts (the sets in `/var/lib/loom/acceptance/requests/`),
  completion fragments in the session's report and the session's API keys. Positive
  control: request ids from the session's report are found.
- Record the release sha or the session, the window, each string's count and the control,
  where that release's or session's results are recorded.
- A hit fails the release: treat it as a leak. Roll back, rotate the key, and remove the
  logging before the release is used again.
- Free, and still possible: `/loom/platform` keeps 30 days, so the windows of 7b07406,
  076e3db and 9cf1e8d (2026-12-02 to 2026-12-05, M4's 8B session included) can be scanned
  until about 2027-01-01 (2026-12-02's events go first) for the acceptance and driver
  prompts and the completion fragments in their reports, with the same positive control.
  Record each release as scanned, with its counts, or as "not scanned".

## 6. The P4 rule, rollback, changing the name or domain

**P4.** The gateway is updated before the pool manager in every release (the order above
and `poolmgr`'s `depends_on: gateway: service_healthy`). `loom-deploy` refuses any apply
that would leave the poolmgr on another release than the gateway, `apply --only poolmgr`
included (exit 2, naming the gateway). To move both: `apply --release <sha>` (all), or
`apply --release <sha> --only gateway --only poolmgr`.
An `--only` without `poolmgr` is refused while the pod CA secrets (`pod-ca`,
`pod-ca-next`, `poolmgr-client`) differ from what the poolmgr runs with (M4-1).
While `/var/lib/loom/apply-in-progress.json` exists (an apply that did not finish), every
`--only` apply is refused, whatever it names: run a full apply first (section 5, "After a
failed apply").

**Migrations are forward-only and must be backward compatible** with the running release
(add, never drop or rename in the same release).

**Rollback.** `loom_deploy rollback` applies the previous release recorded in
`release.json` (`previous`) with the same order, as a full apply: the apply-in-progress
marker does not stop it, and it clears the marker when it succeeds. It is not the way back
from a failed apply: re-apply the current release instead (section 5, "After a failed
apply"). A rollback across a migration relies on the
backward-compatible rule. A rollback to a pre-M3 release is a last resort for billing: M1's
`retry_unapplied` catches only `BadEvent`, so a stored poison event fails its job every
minute and starves the rest, and M1 has no sweep that reopens a clawback an admin resolved
when its purchase arrives later. Before such a rollback, list both kinds: resolved
clawbacks whose purchase may still come (note them for a hand check after any late credit)
and each poison event (resolve it, or leave it for M1 only after checking M1's handler
applies it; otherwise stay on M3 and fix forward). Never make a hand adjustment for a
resolved clawback: the reopen sweep would take it twice.

**Changing the name or the domain.** Edit `terraform.tfvars` (`brand_name`, `domain`),
`terraform apply` (it rewrites the SSM parameter `/loom/platform/site`), then
`loom_deploy apply --release $SHA` (session helper, section 5) with the same release: it re-renders every service's
settings and updates every service but Redis. A new domain also needs DNS, the SES
identity, the Stripe endpoint URL and the Google redirect URI (section 3).

## 7. After a reboot or an EC2 auto-recovery

A reboot or an auto-recovery (alarm H2) empties `/run/loom`: the services come back
without their secret files and H1 and H3 fire. The step is
`loom_deploy apply --release <current sha>` (in a session, section 5) for the current release (the `release` in
`/var/lib/loom/release.json`). A same-release apply re-renders everything, recreates a
Redis that is not healthy and updates every other service. If the reboot cut off an apply, this same full apply also
clears its marker. M3 has no boot unit (LM10).

## 8. Alarm test (m3-a)

The CloudWatch agent was installed in section 5. For each alarm: `aws cloudwatch set-alarm-state --alarm-name <name> --state-value ALARM
--state-reason test` and check the mail; the alarm re-evaluates on its own.
`loom-platform-h2-system-status-check` is different: its ALARM action is EC2 `recover` as
well as the mail, so setting it to ALARM may recover the instance (`/run/loom` emptied,
section 7). Fire it last; then check the box (`loom_deploy status` in a session, the
public URL) and, if the services came back without their secret files, run section 7's
same-release apply. Every §5.3
metric must be present in CloudWatch (`aws cloudwatch list-metrics --namespace
Loom/Platform`: 22 service metrics plus 5 disk and memory at start, spec §6.9). There is
no `up`: the agent never sends Prometheus' `up` (spec §6.13, 2026-12-02), so H1 counts
the datapoints of one gauge per service instead (spec §5.3). With the services up, H1's
three alarms (`loom-platform-h1-*-down`) are OK.

**H1 end to end.** m3-s (section 10) covers billing's H1: it stops `billing`, and its H1
mail arrives with H3's. To check H1 on its own, use the pool manager, the least
customer-facing service (the API's other routes stay up). In the serving mode m3 the mock
pods are processes inside the poolmgr container, so stopping it stops them too: model
calls fail until the manager is back and has started the model again (502
`upstream_lost` for a model that was warm, whose pool still lists the stopped pods; 503
`model_unavailable` for a cold one). In the m4 modes no pod starts or stops while it is
down: the pool hash it left still routes to the running pod, and once it starts again the
model answers 503 `model_unavailable` with `Retry-After: 15` until the pod is adopted
(seconds; at most 120 s, then the pod is failed and replaced; docs/phase1-contracts.md
§10 "Restart gap"). In a session: `sudo docker stop <the poolmgr container>`; `loom-platform-h1-poolmgr-down`'s
ALARM mail arrives after about 5-7 minutes (5 of 5 one-minute periods, plus the scrape
interval and CloudWatch's evaluation delay; record the minutes), and no other alarm
fires. Then `sudo docker start <the poolmgr container>` and wait for its OK mail (a few
minutes, once a scrape reaches CloudWatch) before going on.

**H3 end to end (B25).** With the stack up, stop Caddy (`sudo docker stop <the caddy container>` in a session): H3's
ALARM mail arrives (record the minutes); start it: the OK mail arrives.

## 9. Looking at it

- Grafana (not public): `aws ssm start-session --target $INSTANCE --document-name
  AWS-StartPortForwardingSession --parameters '{"portNumber":["3001"],"localPortNumber":["3001"]}'`,
  then `http://127.0.0.1:3001`; user `admin`. The password is `admin_password` in
  `loom/platform/grafana`, which your own principal cannot read (only the instance role
  can): read it in an interactive session on the box, not from your laptop:
  `sudo aws secretsmanager get-secret-value --region $AWS_REGION --secret-id
  loom/platform/grafana --query SecretString --output text` (a JSON object; take the
  `admin_password` value, and clear the terminal afterwards).
- Prometheus the same way on 9090.
- Logs: CloudWatch log group `/loom/platform` (30 days; the `awslogs` driver). No prompt,
  completion or key ever reaches them: the containers' logs are scanned by m3-i, and the
  CloudWatch log group was checked by B26 once (2026-12-02, 2b2c7fd; by hand, with operator
  credentials; 7b07406, 076e3db and 9cf1e8d not scanned) and is scanned on every release
  and after every M4 session from 2026-12-05 on (section 5, "Every release").

## 10. M3 acceptance (B10-B19, B26)

On the box, in the one-shot `acceptance` container and m3-p's host half. Run it in an
interactive session (section 5's helper) so the output streams and the operator prompts
of m3-g and m3-s reach you; Run Command cannot do either:

```sh
loom_deploy acceptance --p4-release <any release but the current one>
```

`loom-deploy acceptance` runs `loom-m3-acceptance` in the compose network through the
public URLs; for m3-i the container scans the containers' logs only. Then, on the host
with the instance role, it runs m3-p's refusal (`apply --only poolmgr --release <the
other release>` exits 2 naming the gateway, and the poolmgr container is not recreated).
It writes `/var/lib/loom/acceptance/report.json` and `host.json` (`{"m3-p": {"ok",
"detail"}}`): `ok` is `true` or `false` when the host half ran, and `null` with detail
"not selected" when `-- --only` leaves m3-p out or `-- --external` is given; exit 0 only
when the container passed and m3-p passed or was not selected. A run with `--only` is not
B10-B19 evidence; one full run (no `--only`) is. It calls no `aws logs`
command: m3-i's CloudWatch half needs `logs:FilterLogEvents`, which no Loom role has, so
B26 runs it by hand. Manual items (m3-g, m3-s) wait for the operator (Stripe test card
4242 4242 4242 4242, resend, refund). m3-h runs from your machine:
`uv run loom-m3-acceptance --external --domain <domain> --brand-name <name>`. Results go to
`docs/phase1-m3-acceptance.md`.
`loom_deploy acceptance` is refused (exit 2, nothing run, the old `report.json` and
`host.json` left as they are) while `/var/lib/loom/apply-in-progress.json` exists (section
5, "After a failed apply"), and when a word after `--` asks for help (`-h`, `--help`,
`-hh`, ...): for `loom-m3-acceptance`'s options run `uv run loom-m3-acceptance --help` in a
checkout of the release. Do not pass, after `--`, the options `loom-deploy acceptance` sets
itself: `--domain`, `--release`, `--json`, `--deploy-log`, `--admin-email` and
`--webhook-secret-file`.

**If the session drops during m3-s.** m3-s stops `billing` (`docker stop`) for the alarm
wait (`--alarm-wait-s`, 660 s) and starts it again in a `finally` when the wait ends. If
the session drops and the run dies with it, billing stays stopped (`restart:
unless-stopped` does not restart a stopped container), and H1 and H3 stay in ALARM. In a
new session (section 5's helper defined again), start it and wait for `healthy`:

```sh
sudo docker start $(sudo docker ps -aq -f "label=com.docker.compose.project=${LOOM_DEPLOY_PROJECT:-loom}" \
  -f label=com.docker.compose.service=billing)
loom_deploy status
```

A payment made meanwhile arrives by Stripe's retry or a resend from the dashboard. Then
run the acceptance again in full (a run cut short is not B10-B19 evidence).

B26 runs m3-i's CloudWatch half (the only place it was checked until 2026-12-05; section 5's
"Every release" scan repeats it on every release) and repeats m3-p
independently, by hand with your own credentials and plain `aws` commands, not through
`loom-deploy acceptance` (spec §13).

**M4's driver** (docs/phase1-m4-spec.md §7) runs through the same command with `--driver
m4` and its own arguments after `--`, e.g.:

```sh
loom_deploy acceptance --driver m4 -- rehearse                   # serving mode m3 only
loom_deploy acceptance --driver m4 -- run --phase 8b --other-ip <ip> --c3-csr <base64>
```

It starts `loom-m4-acceptance` **detached** in container `<project>-m4-acceptance` (`loom`
on the box) and follows its log: a dropped session, or Ctrl-C, ends only the follow, and
`sudo docker logs -f loom-m4-acceptance` follows it again. `sudo docker stop -t 720
loom-m4-acceptance` stops the driver: on SIGTERM it stops the model and waits for no live
pod, up to 630 s, before it terminates the pod (spec §3), so let it take that time (the
`acceptance` service's `stop_grace_period: 12m` gives a plain `docker stop` the same wait;
a `docker kill` leaves a paid pod running until the idle stop or its lease). `loom-deploy`
adds `--json /var/lib/loom/acceptance/<report>`, `--release <current release>`, `--domain
<site domain>` and `--elastic-ip <site elastic_ip>` (in mode m3 only when the site has one),
and copies `release.json` into `/var/lib/loom/acceptance/` (0644) for the driver's C0; it
passes none of M3's other options, runs no m3-p, and exits with the driver's exit code (3:
its plan refused). Reports: `m4-8b.json`, `m4-70b.json`, `m4-rehearse.json`,
`m4-teardown-money.json`, `m4-teardown.json`, `m4-plan-<phase>.json`,
`m4-c18-look-<phase>.json`; an `--only` run writes its own,
`m4-<phase>-only-<items>.json` (`--only c19` on the 8B: `m4-8b-only-c19.json`), so a partial
rerun never replaces the full session's report, and an earlier report of the same name is
moved aside to `<name>.<its mtime, UTC>.json` first, never overwritten. A driver container
left `created` (compose could not start it) is removed. Refused (exit 2, nothing started):
`-h`/`--help`, `--external` (the laptop's C3 mode), `--json`, `--release`, `--domain` or
`--elastic-ip` after `--`; no subcommand (`plan`, `rehearse`, `run`, `teardown-money`,
`teardown`, `verdict`, `c18-look`) or a `run`/`plan` without `--phase 8b|70b`; an `--only`
that is not a list of item names; `rehearse` outside serving mode m3, `run --phase P`
outside mode m4-P and `teardown-money` outside the m4 modes; an m4 mode with
no `elastic_ip` in the site parameter; a driver container still running; `--p4-release`
(m3's). The prepared request sets C10 sends (P13) are in `/var/lib/loom/acceptance/requests/`
(`chat-sharegpt-8b.jsonl`, `fixed-1k-1k-70b.jsonl`, `sets.json` with their provenance, and
`manifest.json`, a flat `{file name: sha256}` of the others): every full apply places the
release's (built by the `images` workflow with `loom-m4-requests build`, each file checked
against the sha256 the release manifest's `acceptance_requests` records) and removes them
for a release without; `loom-m4-requests verify` checks them against their own manifest.
The Lab figures C10 is compared with are in the devstack image at their repository paths
under `/app` (`LOOM_M4_LAB_DIR`, the driver's `--lab-root` default).

C10 since the user's decision D3 (2026-12-09; docs/phase1-m4-spec.md §5, §9 Q14): the
gateway path's load client is a child process of the driver inside
`loom-m4-acceptance` (`python - c10-gateway <run id>`, the same program the direct path
pipes into the poolmgr container), so `ps` in that container shows it during a gateway
repetition; stopping the driver stops it too (the driver writes its stop marker and
SIGTERMs it, as it does the direct one). Rule c2 joins each gateway request to the
gateway's `request` log line by its request id, so it needs the gateway container's log
through `docker logs` for each window plus its drain. The gateway path's preflight looks
up its 3 streams' request ids in that log before any load and fails C10 there if the log
cannot be read or lacks `upstream_first_byte_ms`; a log that stops being readable later
ends C10 NOT RUN, never a pass. The gateway client must start within 0.5 s of its planned
start (10 s after the driver starts it), else C10 fails: on a slow box, check the
rehearsal's `start_late_s` in each gateway repetition's record. Next to the report, the driver writes
`/var/lib/loom/acceptance/c10/c10-<phase>-<UTC>.json.gz` (0600, gzipped JSON: every
request's client times on both paths and a time-stamped `docker stats` timeline of every
container over the whole of C10, except inside each repetition, where only the window
observer's samples are taken; the spans are listed as `held`); the report's C10 numbers
name it with its sha256 and
size. Copy it off the box with the report; it holds request ids and times, no prompt,
key or token.

The rehearsal's C10 (`rehearse`, mode m3; docs/phase1-m4-spec.md §5, "The rehearsal's
C10") runs one pair, gateway then direct, of the 8B set's rep 2 at the 8B's rate and
window (2.213 req/s, 255 s with 45 s of warm-up, 60 s of drain): about 12 minutes of C10,
planned at 740 s; the whole rehearsal is planned at 1760 s inside its 3600 s box. Before
C10's preflights the driver sets the rehearsal pod's mock engine (inside the poolmgr
container) to the 8B's C10 shape: one 37.75 ms step for all streams, each first token
after 59.85 ms + 0.076 ms per uncached prompt token. After C10 it reads the step clock's
statistics and puts the old timing back, whatever C10's outcome. At each repetition's
start it sets the shape again (which starts the step clock's statistics again) and reads
them at the repetition's end. In `m4-rehearse.json`:
- C10's `mock_engine`: `shape`, `previous` (the timing it replaced), `restored`, and
  `clock` (`steps`, `slips`, `late_max_ms`, `late_mean_ms`, since the last repetition's
  start). Each repetition's own are in `rehearsal.c10_forms.reps.<path>.<rep>.mock_clock`.
  Slips, or a `late_mean_ms` of several ms, mean the mock could not hold its step on the
  box during that repetition: read the forms below with that in mind. A repetition whose
  `mock_clock.shape_held` is false made the attempt invalid.
- C10's `rehearsal.c10_forms`: the (b) form and the c2 form with their inputs, per
  repetition and combined, "recorded, not gated"; the attempt they come from
  (`attempt`, `verdict`, `invalid_reasons`: read them before the numbers); each
  repetition's loop-lag p99 and prefix-cache share; and `like_for_like.pairs`, what the
  paid C10's like-for-like guards on (b) and c2 would have said (not applied in the
  rehearsal; a non-empty `b_easier` or `b_invalid` means the pair was not like-for-like
  by the paid rule).
- A C10 that fails with "the 8B's C10 shape was not set" found no mock engine (or two)
  for the pod in the poolmgr container, or one without `/mock/timing` (an older image).
  Nothing was sent: rehearse again on a release whose poolmgr image has this mock.
- If `restored` is false, the pod's mock engine keeps the 8B's shape until the pod stops.
  It is free and harmless (the mock is slower). `loom-poolmgr stop qwen3-8b`, in the
  poolmgr container, ends it early.

**The pod's own records** (spec §5 "Pod-side records", decision D2 of 2026-12-09; no gate
reads them). On a release with them, a paid session leaves in
`/var/lib/loom/poolmgr/pod-logs` (root, 0700; read it with a Run Command) the first pod's
engine log, proxy log and sampler files as `<UTC time>Z-<pod id>-m4-c9-*` (copied when
C10's windows end) and `-m4-c12-*` (just before C6 terminates that pod), and the files of
any pod the manager itself terminated while it could reach it, as `<UTC time>Z-<pod
id>-{engine,proxy,sampler,kernel}.log` and `-podstats.jsonl` (on a release with the
compile guard, also `-compile-guard.jsonl` and, with the traffic warm-up, `-warmup.jsonl`). C9's and C12's report entries
(`pod_logs`) list each copy's names, sizes and sha256: copy the files off the box the
same day (the archive keeps per kind the newest 200 files within 256 MiB) and check them
against those hashes. The gateway logs one `event loop lag` line every 10 s (`docker logs`
of the gateway, with the request lines). A copy that failed is a note in the item, never
its failure; it means that pod's evidence was not kept.

**The gateway's garbage-collection lines** (`loom_gateway.loop_lag`; measurement only, no
gate reads them). Each `event loop lag` line counts the window's collections per
generation (`gc_collections`), their total and longest pause (`gc_ms`, `gc_max_ms`) and
`gc_gen2_dropped`. Every generation-2 collection (on the gateway's CPython 3.12, a full
collection) also gets one `gc gen2` line of its own, written just after the window's
counts are taken and before the `event loop lag` line of the window it fell in (so its
`ts` is up to 10 s after the collection; use `gc_start`). The counts and the records are
taken together with automatic collection held off, so a window's `gc_collections[2]`
equals its `gc gen2` lines plus its `gc_gen2_dropped`. Two rare exceptions: the recorder
failed (CPython then prints the exception to the gateway's stderr, and the counts still
hold the collection), or a collection on another thread ended at the very moment the
window was taken (its line and its count then fall in neighbouring windows; `gc_seq`
still shows nothing was lost):
- `gc_seq`: 1, 2, 3, ... per gateway process. A gap is a collection whose line was
  dropped (more than 1,000 in one window), and the window line's `gc_gen2_dropped`
  counts it. A gateway that stops writes its last lines on the way out (with a
  `gc gen2 dropped` line if any were dropped); one that is killed loses that window's.
- `gc_start`: when the collection started, UTC to the microsecond, on the same clock as
  every line's `ts` (the kernel's wall clock). To lay it against a request, use the
  request's receipt stamp: `created_at` of its usage event (`usage_events.created_at` in
  Postgres, where `id` is the request line's `request_id`; contracts §7), the wall clock
  to the microsecond, taken when the gateway's handler started. `pre_dispatch_ms` after
  it the gateway sent the request on. The `request` line itself has no receipt stamp.
  Its `ts` minus `latency_ms` is not one: `latency_ms` ends before the settle, but `ts`
  is taken after it (the settle's Redis round trip, its retry sleeps of 50 and 100 ms
  after a Redis error, the metrics and the upstream fields, and any pause in that span,
  a collection included), and both are cut to whole ms. So it is late by the whole
  settle, not measured, and a collection during the settle makes it late by that
  collection: a request would then seem to span a collection its client never waited
  for. Use it only when `created_at` cannot be read, and say so.
- `gc_wall_ms`: how long the collection took (monotonic clock).
- `gc_thread_cpu_ms`: CPU time the collecting thread used during it. `gc_process_cpu_ms`:
  the whole process's CPU time over the same span.
- `gc_thread_vcsw`, `gc_thread_ivcsw`: that thread's voluntary and involuntary context
  switches during the collection (null where the kernel does not give them). A voluntary
  switch is the thread blocking or waiting (for the GIL, for example); an involuntary one
  is the kernel taking the CPU away from it.
- Reading them together. The box is a virtual machine, and two kinds of lost time can
  hide in these fields without any context switch: steal (the hypervisor runs something
  else on the box's vCPU) and interrupt work (hard and soft interrupts, such as network
  receive under C10's load, run on whatever thread the CPU was running). Whether the
  kernel counts either as the thread's CPU time depends on how it was built:
  `CONFIG_PARAVIRT_TIME_ACCOUNTING` with a steal clock from the hypervisor takes steal
  out of a thread's CPU time, and `CONFIG_IRQ_TIME_ACCOUNTING` takes interrupt time out;
  without them, both count as the collecting thread's CPU. Neither has been checked on the
  box (Amazon Linux 2023, arm64). So:
  - `gc_thread_cpu_ms` close to `gc_wall_ms` reads as the collection's own work only if
    there was no steal and no interrupt time on that CPU during it. Without the checks
    below, record it as "collection work, or steal or interrupt time counted as the
    thread's CPU; not known which".
  - Far below it, the thread was off the CPU for the difference (`gc_wall_ms` -
    `gc_thread_cpu_ms`):
    - Covered by `gc_process_cpu_ms` - `gc_thread_cpu_ms` (the process kept a CPU busy),
      with voluntary switches: another gateway thread held the GIL. The gateway has other
      Python threads: the `/metrics` server's threads, the `asyncio.to_thread` workers of
      the settle spool and the loop's default executor (DNS lookups). On CPython 3.12 a
      waiting thread asks for the GIL after 5 ms; the collection's own C code does not
      hand it over, but the finalizers and weakref callbacks it runs and the hook's own
      Python code can.
    - Not covered by the process's CPU time, with involuntary switches: the kernel ran
      something else on that CPU (the host did not run the process).
    - Not covered, with 0 voluntary and 0 involuntary switches: the pattern of steal or
      interrupt time that the kernel took out of the thread's CPU time. The line alone
      cannot tell the two apart, or prove either.
  - Anything between (part covered, both kinds of switch) is recorded as it reads, not
    forced into one cause.
  - The line alone cannot rule steal or interrupt time out. The box's CloudWatch agent
    collects no CPU metrics (`deploy/cloudwatch-agent.json`), so they cannot be read after
    the fact. To know them, read with a Run Command, before and after the rehearsal: the
    `cpu` line of `/proc/stat` (its `irq`, `softirq` and `steal` columns, totals over the
    whole rehearsal and all CPUs, not per collection); and once, whether the kernel
    accounts them apart (`grep -E 'CONFIG_(PARAVIRT_TIME|IRQ_TIME)_ACCOUNTING'
    /boot/config-$(uname -r)`, and `dmesg | grep -i 'stolen time'` for a steal clock).
    With no steal clock, `/proc/stat`'s steal reads 0 whatever happened, so a 0 there
    proves nothing. If these were not read, record steal and interrupt time as not known.
- `gc_main_thread`: whether the collection ran on the event loop's thread.
- `gc_count_start`: the collector's three counters at the start (`gc.get_count()`);
  `gc_collected`, `gc_uncollectable`: what the collector says it freed and could not.

Example (values made up):
`{"ts":"2026-12-13T05:59:02.004+00:00","level":"info","logger":"loom_gateway.loop_lag","msg":"gc gen2","gc_seq":3,"gc_start":"2026-12-13T05:58:54.081412+00:00","gc_wall_ms":47.999,"gc_thread_cpu_ms":47.512,"gc_process_cpu_ms":47.88,"gc_thread_vcsw":0,"gc_thread_ivcsw":2,"gc_main_thread":true,"gc_count_start":[512,9,10],"gc_collected":1834,"gc_uncollectable":0}`.

## 11. Backups, restore drill, teardown (B21, B22)

RDS: automated backups (7 days) and point-in-time recovery. Data volume: daily EBS
snapshots, 7 kept.

**Restore drill (B21, optional).** It restores `loom-platform` to a point in time into a
new, temporary instance `loom-b21-restore-drill`, reads `loom_platform` on it from the box,
and deletes it. The live instance is only read: `describe-db-instances`, and the restore
reads its backups. Nothing in the drill modifies, reboots or deletes `loom-platform`. It is
a paid run (cost below): run it only after the user's yes. Run it from Git Bash on the
laptop, one command at a time; each command is one line, except the parameters file in
step 7 (one command, a heredoc: a multi-line paste works in Git Bash on the laptop, not in
an SSM session). `loom-admin` makes the three changes (the restore, the Run Command, the
delete); every other command uses `loom-readonly`. If any step fails from step 4 on (step 4
included), go to "If a step fails" below: the temporary instance is always deleted.

What the temporary instance gets:

| Setting | Value | Why |
|---|---|---|
| Class | `db.t4g.micro` | the live one's (`rds.tf`) |
| Storage | 20 GB gp3, encrypted with the live instance's KMS key | inherited from the source: the restore has no KMS option, and `--storage-type` is left out (the CLI help asks for `--iops` with gp3; gp3 is its default) |
| Subnet group | `loom-platform` (the two private subnets) | `rds.tf` |
| Security group | the live instance's one, `loom-platform-rds` (5432 from the box's security group only) | `network.tf` |
| Parameter group | `loom-platform-postgres16` (`rds.force_ssl` 1, the TCP keepalives) | `rds.tf` |
| CA | the live instance's `CACertificateIdentifier` | so the RDS CA bundle the services mount (`global-bundle.pem` at `/etc/loom/rds-ca.pem`) verifies it as it does the live one |
| Public access, Multi-AZ, deletion protection | off, off, off | |
| Backup retention | 0 | no automated backups, nothing left after the delete |
| IAM database authentication, minor version upgrades, tag copy to snapshots | off | the check signs in with a password; the instance lives under an hour |
| Performance Insights, enhanced monitoring | off | the restore has no option for either, and the live instance has neither (`rds.tf`; README, AWS-0133) |
| Tags | `loom:stack=platform`, `loom:drill=b21`, `Name=loom-b21-restore-drill` | the `loom:stack` listing and cost reports show it |

**Which login.** The check signs in as `loom_app`, the runtime login, with the URL the pool
manager already holds: `LOOM_DATABASE_URL` in `/run/loom/env/poolmgr.env`, which `apply`
renders from `loom/platform/app-db-password`. A Python script in the poolmgr container
swaps only the host for the temporary endpoint and keeps `sslmode=verify-full` and
`sslrootcert=/etc/loom/rds-ca.pem`. The password stays in that container's environment:
it is never in argv, the Run Command parameters, the output or a file. Roles and their
passwords are part of the restored data, so the temporary instance has `loom_app`'s
password as of the restore time. `secrets init` never changes `app-db-password` and every
migrate sets that same value, so it matches. `loom_app` may `SELECT` every table the check
reads (migration `0011_runtime_role.sql`). The master user `loom_owner` is not used. Its
password is RDS-managed (`manage_master_user_password`, `rds.tf`), and a restored instance
keeps the master password as of the restore time, with no managed secret of its own (the
CLI help: `--manage-master-user-password` on this restore applies to RDS for Oracle only).
RDS rotates the live instance's secret (every 7 days by default), so after a rotation later
than the restore time that secret no longer opens the temporary instance; and the box's
role may read only the live instance's secret (`iam.tf`, `ReadTheRdsMasterSecret`). Its
resource policy (`secrets.tf` `rds_master`, applied 2026-12-06, M3 B4) lets no other
principal read it either, an admin principal included.

0. Set up the shell (nothing here is a secret):

   ```sh
   export MSYS_NO_PATHCONV=1 AWS_PAGER=""
   RO="--profile loom-readonly --region us-east-1"; RW="--profile loom-admin --region us-east-1"; SRC=loom-platform; TMP=loom-b21-restore-drill
   W=$(cygpath -m "$HOME")/loom-b21; mkdir -p "$W"; echo "shell started $(date -u +%FT%TZ)" | tee -a "$W/start.txt"
   ```

   `$W` is a `C:/...` path, so `file://$W/...` below works with `aws.exe`. `start.txt` is
   only appended to: running step 0 again keeps the times step 2 wrote.

1. Read the live instance:

   ```sh
   aws rds describe-db-instances $RO --db-instance-identifier $SRC --query 'DBInstances[0].{status:DBInstanceStatus,class:DBInstanceClass,storage:AllocatedStorage,type:StorageType,encrypted:StorageEncrypted,kms:KmsKeyId,subnets:DBSubnetGroup.DBSubnetGroupName,sgs:VpcSecurityGroups[].VpcSecurityGroupId,params:DBParameterGroups[].DBParameterGroupName,ca:CACertificateIdentifier,multiaz:MultiAZ,public:PubliclyAccessible,pi:PerformanceInsightsEnabled,monitoring:MonitoringInterval,retention:BackupRetentionPeriod,deletion:DeletionProtection,host:Endpoint.Address}' --output json | tee "$W/live.json"
   SG=$(aws rds describe-db-instances $RO --db-instance-identifier $SRC --query 'DBInstances[0].VpcSecurityGroups[0].VpcSecurityGroupId' --output text | tr -d '\r'); aws ec2 describe-security-groups $RO --group-ids $SG --query 'SecurityGroups[0].GroupName' --output text
   CA=$(aws rds describe-db-instances $RO --db-instance-identifier $SRC --query 'DBInstances[0].CACertificateIdentifier' --output text | tr -d '\r'); echo "$CA"
   ```

   Expected: `available`, `db.t4g.micro`, 20, `gp3`, encrypted, subnet group
   `loom-platform`, one security group, parameter group `loom-platform-postgres16`, Multi-AZ
   and public `false`, Performance Insights `false`, monitoring 0, retention 7, deletion
   protection `true`; the second command prints `loom-platform-rds`. Stop if anything
   differs: the restore below assumes these.

2. Choose the restore time. The window, and the latest restorable time (usually a few
   minutes ago):

   ```sh
   aws rds describe-db-instance-automated-backups $RO --db-instance-identifier $SRC --query 'DBInstanceAutomatedBackups[0].RestoreWindow' --output json | tee "$W/window.json"
   LRT=$(aws rds describe-db-instances $RO --db-instance-identifier $SRC --query 'DBInstances[0].LatestRestorableTime' --output text | tr -d '\r'); echo "latest restorable time $LRT" | tee -a "$W/start.txt"
   RT=$(python -I -c "import sys, datetime as d; t = d.datetime.fromisoformat(sys.argv[1].replace('Z', '+00:00')); print((t - d.timedelta(minutes=10)).astimezone(d.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))" "$LRT"); echo "restore time $RT" | tee -a "$W/start.txt"
   ```

   `RT` is ten minutes before the latest restorable time. Any other time inside the window
   works too: set `RT` by hand, in UTC, as `YYYY-MM-DDTHH:MM:SSZ`.

3. Check that no instance named like the temporary one exists (prints nothing):

   ```sh
   aws rds describe-db-instances $RO --query "DBInstances[?starts_with(DBInstanceIdentifier, 'loom-b21')].[DBInstanceIdentifier,DBInstanceStatus]" --output text
   ```

4. Restore (from here until step 8 the temporary instance costs money):

   ```sh
   aws rds restore-db-instance-to-point-in-time $RW --source-db-instance-identifier $SRC --target-db-instance-identifier $TMP --restore-time $RT --db-instance-class db.t4g.micro --db-subnet-group-name loom-platform --vpc-security-group-ids $SG --db-parameter-group-name loom-platform-postgres16 --ca-certificate-identifier $CA --no-publicly-accessible --no-multi-az --no-deletion-protection --backup-retention-period 0 --no-enable-iam-database-authentication --no-auto-minor-version-upgrade --no-copy-tags-to-snapshot --tags Key=loom:stack,Value=platform Key=loom:drill,Value=b21 Key=Name,Value=$TMP --query 'DBInstance.[DBInstanceIdentifier,DBInstanceStatus]' --output text; date -u +%FT%TZ | tee "$W/restore-requested.txt"
   ```

   It prints `loom-b21-restore-drill creating`. If RDS refuses `--backup-retention-period 0`
   (and nothing was created: step 3's command still prints nothing), run it again without
   that flag: the temporary instance then keeps automated backups until step 8, whose
   `--delete-automated-backups` removes them.

5. Wait until it is available (commonly 10 to 30 minutes):

   ```sh
   aws rds wait db-instance-available $RO --db-instance-identifier $TMP; echo "wait exit $?"; date -u +%FT%TZ | tee "$W/available.txt"
   ```

   Exit 0: available. Exit 255 after 60 checks 30 s apart (30 minutes): run it again. It
   also ends with 255 when the restore fails (`failed`, `incompatible-restore`): go to "If
   a step fails".

6. Check the temporary instance and its tags, and take its endpoint:

   ```sh
   aws rds describe-db-instances $RO --db-instance-identifier $TMP --query 'DBInstances[0].{status:DBInstanceStatus,host:Endpoint.Address,class:DBInstanceClass,storage:AllocatedStorage,type:StorageType,encrypted:StorageEncrypted,kms:KmsKeyId,subnets:DBSubnetGroup.DBSubnetGroupName,sgs:VpcSecurityGroups[].VpcSecurityGroupId,params:DBParameterGroups[].[DBParameterGroupName,ParameterApplyStatus],ca:CACertificateIdentifier,multiaz:MultiAZ,public:PubliclyAccessible,deletion:DeletionProtection,retention:BackupRetentionPeriod,pi:PerformanceInsightsEnabled,monitoring:MonitoringInterval,secret:MasterUserSecret.SecretArn,created:InstanceCreateTime}' --output json | tee "$W/temp.json"
   aws rds list-tags-for-resource $RO --resource-name $(aws rds describe-db-instances $RO --db-instance-identifier $TMP --query 'DBInstances[0].DBInstanceArn' --output text | tr -d '\r') --output text | tee "$W/temp-tags.txt"
   HOST=$(aws rds describe-db-instances $RO --db-instance-identifier $TMP --query 'DBInstances[0].Endpoint.Address' --output text | tr -d '\r'); case $HOST in $TMP.*.rds.amazonaws.com) echo "check target: $HOST";; *) echo "STOP: $HOST is not the temporary instance";; esac
   ```

   Expected: the same as `live.json` (class, storage, type, encrypted, the same `kms`,
   subnet group, security group, CA, Multi-AZ and public `false`, Performance Insights
   `false`, monitoring 0), but its own host, retention 0, deletion protection `false`,
   and `secret` `null`. The parameter group's status is `in-sync`; `pending-reboot` does
   not matter for this check (`rds.force_ssl` 1 is PostgreSQL 16's default, `rds.tf`, and
   the client requires `verify-full` anyway): never reboot anything for it. The tags are
   the three of step 4. If Multi-AZ, public access, Performance Insights or monitoring is
   on, skip to step 8 and delete it. The case line must print `check target:`.

7. The data check, on the box by Run Command (as root). Find the box, and check that no
   command is in progress (it must print `0`; wait and check again if not):

   ```sh
   INSTANCE=$(aws ec2 describe-instances $RO --filters Name=tag:Name,Values=loom-platform Name=instance-state-name,Values=running --query 'Reservations[].Instances[].InstanceId' --output text | tr -d '\r'); echo "$INSTANCE"
   aws ssm list-commands $RO --filters key=Status,value=InProgress --no-paginate --query 'length(Commands)' --output text | tr -d '\r'
   ```

   Write the parameters file (it holds the endpoint, the restore time and the script; no
   secret). This is the drill's one command of many lines. Paste it from the rendered
   page, or remove the list's 3-space indent from every line first: the closing `EOF`
   must start its line, and Python fails on the indented `import`.

   ```sh
   python -I - "$W/b21-check.json" "$HOST" "$RT" <<'EOF'
   import json, re, sys
   out, host, rt = sys.argv[1:4]
   if not re.fullmatch(r"loom-b21-restore-drill\.[a-z0-9]+\.us-east-1\.rds\.amazonaws\.com", host):
       sys.exit(f"not the temporary instance's endpoint: {host}")
   if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", rt):
       sys.exit(f"not a UTC restore time: {rt}")
   check = r'''
   import datetime, os, sys, urllib.parse
   import psycopg
   host, rt_text = sys.argv[1], sys.argv[2]
   rt = datetime.datetime.fromisoformat(rt_text.replace("Z", "+00:00"))
   u = urllib.parse.urlsplit(os.environ["LOOM_DATABASE_URL"])
   pw = urllib.parse.unquote(u.password or "")
   if urllib.parse.parse_qs(u.query).get("sslmode") != ["verify-full"]:
       sys.exit("LOOM_DATABASE_URL lacks sslmode=verify-full")
   netloc = u.netloc.rsplit("@", 1)[0] + "@" + host + ":" + str(u.port or 5432)
   url = urllib.parse.urlunsplit(("postgresql", netloc, u.path, u.query, ""))
   tables = (
       ("users", "created_at"), ("orgs", "created_at"), ("api_keys", "created_at"),
       ("ledger_transactions", "created_at"), ("usage_events", "created_at"),
       ("stripe_events", "received_at"), ("serving_pods", "created_at"),
   )
   ok = True
   try:
       with psycopg.connect(url, connect_timeout=10, application_name="loom-b21-drill",
                            options="-c default_transaction_read_only=on") as c:
           print("target:", host, "restore time:", rt_text)
           print("session:", c.execute(
               "SELECT current_database(), current_user, current_setting('server_version'),"
               " current_setting('transaction_read_only')").fetchone())
           print("tls:", c.execute(
               "SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone())
           for t, col in tables:
               n, last = c.execute(f"SELECT count(*), max({col}) FROM {t}").fetchone()
               fine = last is None or last <= rt
               ok = ok and fine and not (t == "users" and n == 0)
               shown = last.isoformat() if last else None
               print(f"{t}: rows {n}, latest {col} {shown}, at or before the restore time: "
                     + ("yes" if fine else "NO"))
   except psycopg.Error as e:
       msg = str(e)
       for s in (pw, u.password or ""):
           msg = msg.replace(s, "***") if s else msg
       sys.exit("connect or query failed: " + msg)
   print("B21 check:", "PASS" if ok else "FAIL")
   sys.exit(0 if ok else 1)
   '''
   commands = [
       "set -eu",
       "c=$(docker ps -q -f label=com.docker.compose.project=loom -f label=com.docker.compose.service=poolmgr)",
       '[ -n "$c" ] || { echo "no running poolmgr container" >&2; exit 1; }',
       'docker exec -i "$c" python - ' + host + " " + rt + " <<'PY'",
       *check.strip("\n").splitlines(),
       "PY",
   ]
   with open(out, "w", encoding="utf-8") as f:
       json.dump({"commands": commands, "executionTimeout": ["120"]}, f)
   print("wrote", out)
   EOF
   ```

   The script finds the poolmgr container by the compose project `loom`, the default. If
   the box was deployed with another `LOOM_DEPLOY_PROJECT`, put that name in place of
   `loom` in `com.docker.compose.project=loom` before writing the file.

   Send it, poll it (at most about 4 minutes), and read the result:

   ```sh
   CID=$(aws ssm send-command $RW --instance-ids $INSTANCE --document-name AWS-RunShellScript --comment "B21 restore drill: read-only check of loom-b21-restore-drill" --timeout-seconds 60 --parameters file://$W/b21-check.json --query Command.CommandId --output text | tr -d '\r'); echo "$CID"
   n=0; while [ $n -lt 48 ]; do st=$(aws ssm get-command-invocation $RO --command-id $CID --instance-id $INSTANCE --query Status --output text 2>/dev/null | tr -d '\r'); case $st in Pending|InProgress|Delayed|Cancelling|"") sleep 5;; *) break;; esac; n=$((n + 1)); done; echo "status ${st:-unknown}"
   aws ssm get-command-invocation $RO --command-id $CID --instance-id $INSTANCE --query '[Status,ResponseCode,StandardOutputContent,StandardErrorContent]' --output text | tr -d '\r' | tee "$W/check.txt"
   ```

   Expected: `Success 0`; `session: ('loom_platform', 'loom_app', '16...', 'on')` (the
   transaction is read-only); `tls: (True, 'TLSv1...')`; one line per table (`users`,
   `orgs`, `api_keys`, `ledger_transactions`, `usage_events`, `stripe_events`,
   `serving_pods`), each with its row count, its latest timestamp and `yes`; and `B21
   check: PASS`. `password authentication failed for user "loom_app"` means
   `app-db-password` changed after the restore time: delete (step 8) and run the drill
   again with a later restore time. A connection timeout means the network: check step 6's
   subnet group and security group, then delete.

8. Delete the temporary instance, with no final snapshot, and wait until it is gone
   (commonly 5 to 10 minutes; exit 255 after 30 minutes: run the wait again):

   ```sh
   [ "$TMP" = loom-b21-restore-drill ] && aws rds delete-db-instance $RW --db-instance-identifier $TMP --skip-final-snapshot --delete-automated-backups --query 'DBInstance.[DBInstanceIdentifier,DBInstanceStatus]' --output text; date -u +%FT%TZ | tee "$W/delete-requested.txt"
   aws rds wait db-instance-deleted $RO --db-instance-identifier $TMP; echo "wait exit $?"; date -u +%FT%TZ | tee "$W/deleted.txt"
   ```

   The first prints `loom-b21-restore-drill deleting`. A delete never names `$SRC` or
   `loom-platform` (the live instance also has deletion protection,
   `db_deletion_protection`, default `true`).

9. Confirm that nothing is left and the live instance is as it was:

   ```sh
   aws rds describe-db-instances $RO --query "DBInstances[?starts_with(DBInstanceIdentifier, 'loom-b21')].[DBInstanceIdentifier,DBInstanceStatus]" --output text
   aws rds describe-db-instance-automated-backups $RO --filters Name=db-instance-id,Values=$TMP --query 'DBInstanceAutomatedBackups[].[DBInstanceIdentifier,Status]' --output text
   aws resourcegroupstaggingapi get-resources $RO --tag-filters Key=loom:drill,Values=b21 --query 'ResourceTagMappingList[].ResourceARN' --output text
   aws resourcegroupstaggingapi get-resources $RO --tag-filters Key=loom:stack,Values=platform --resource-type-filters rds:db --query 'ResourceTagMappingList[].ResourceARN' --output text
   aws rds describe-db-instances $RO --db-instance-identifier $SRC --query 'DBInstances[0].[DBInstanceStatus,DeletionProtection,LatestRestorableTime]' --output text
   aws rds describe-events $RO --source-type db-instance --source-identifier $TMP --duration 240 --query 'Events[].[Date,Message]' --output text | tr -d '\r' | tee "$W/events.txt"
   ```

   Expected: the first two print nothing; the third prints nothing and the fourth only the
   ARN ending `:db:loom-platform` (both are tagging-API listings, which can still show a
   deleted instance for some minutes: run them again later); the fifth
   `available True <a recent time>`; the events show the restore, the instance available,
   and its deletion, with their times. Remove `$W` when the row is written (it holds no
   secret).

**If a step fails.** Before step 4 nothing was created: stop. From step 4 on, whatever
failed, delete the temporary instance:

1. In a new shell (a session lost), run step 0 first. Then see what exists:
   `aws rds describe-db-instances $RO --query "DBInstances[?starts_with(DBInstanceIdentifier, 'loom-b21')].[DBInstanceIdentifier,DBInstanceStatus]" --output text`.
   To go on with the drill in the new shell instead (the instance exists and nothing
   failed), never run step 2 again: it would choose a later time than the one restored.
   Take the restore time from `start.txt`:
   `RT=$(sed -n 's/^restore time //p' "$W/start.txt" | tail -1); echo "$RT"`. Then set
   `SG` and `CA` with step 1's second and third commands, `HOST` with step 6's third,
   and `INSTANCE` with step 7's first.
2. If it lists `loom-b21-restore-drill`, run step 8. If the delete is refused because the
   instance is still being created (`InvalidDBInstanceState`), wait (`aws rds wait
   db-instance-available $RO --db-instance-identifier $TMP`, which also ends when the
   restore fails) and run step 8 again. A `failed` or `incompatible-restore` instance can
   be deleted only with `--skip-final-snapshot`, which step 8 has.
3. Run step 9.

A Run Command that does not finish is ended by its `executionTimeout` (120 s); the script
only reads. Send no other command until step 7's `list-commands` check prints `0`. Never
reboot, modify or delete `loom-platform`, and never run `modify-db-instance` on either
instance in this drill (a new password on a command line would be kept in shell history and
CloudTrail).

**Cost.** From spec §14's rates (us-east-1): `db.t4g.micro` at $11.68 a month is $0.016 an
hour; 20 GB gp3 at $2.30 a month is about $0.003 an hour; together about $0.019 an hour.
The instance exists from step 4 until step 8's wait ends, commonly 15 to 40 minutes: about
$0.01. Even 3 hours stays under $0.06. RDS bills by the second with a 10-minute minimum.
There is no backup storage (retention 0) and no snapshot (no final snapshot; the restore
reads the live instance's existing backups), the check moves a few kilobytes inside the
VPC, and Run Command is free. Well under $1.

**What to record** in `docs/phase1-m3-acceptance.md`, row B21 (result `pass (<date>)`, or
`fail` with the step and the error):

- the restore window and the latest restorable time from step 2, and the restore time
  chosen;
- the temporary instance from step 6: class, storage and type, encrypted with the live
  instance's KMS key, subnet group, security group, parameter group and its status,
  public access, Multi-AZ and deletion protection off, retention 0, Performance Insights
  and monitoring off, the tags;
- the Run Command id and the check's output (session, TLS, each table's rows and latest
  timestamp, `PASS`);
- the times (restore requested, available, delete requested, deleted; step 9's events)
  and the minutes the instance existed;
- the deletion confirmed: step 9's empty listings, the `loom:stack` listing with only
  `loom-platform`, the live instance `available` with deletion protection on;
- the cost: the minutes at $0.019 an hour;
- the release the box runs (`release.json`), and who ran it, with the user's yes.

**Teardown:** follow `infra/aws/platform/README.md`, "Teardown", steps
0 to 8, in order; a plain `terraform destroy` fails on purpose (data volume, instance
and database protections, non-empty ECR repositories and buckets). Step 0 is on the box,
in a session: `sudo docker compose -p "${LOOM_DEPLOY_PROJECT:-loom}" down` and `sudo
systemctl stop amazon-cloudwatch-agent` (Alarms and the H3 health check then fire; expect
the mails). RDS takes a final snapshot; secrets are deleted with the 7-day recovery
window. List what remains by the `loom:stack` tag (`aws resourcegroupstaggingapi
get-resources`).

## 12. Facts about this deploy that surprise people

- Containers have no AWS credentials (IMDSv2 hop limit 1): only host processes
  (`loom-deploy`, the Docker `awslogs` driver, the CloudWatch and SSM agents) use the
  instance role. In the m4 serving modes the poolmgr has one key of its own, the lease
  writer's (§13).
- `LOOM_ENV` is unset everywhere, so every service runs its production checks. The
  services' own checks are not extended; `loom-deploy` adds the `verify-full` and the
  domain and name checks.
- In the serving mode `m3` (the default) the poolmgr runs the **mock** backend
  (`LOOM_POOLMGR_MOCK_BACKEND=true`, `deploy/serving.m3.yaml`): no RunPod call is made.
  The m4 modes run real pods (§13).
- The gateway's client certificate is issued by the pool manager into
  `/var/lib/loom/gateway-cert` (shared read-only with the gateway) and rotated daily.
- Redis is TLS only with a password; the services' URLs are `rediss://` with
  `ssl_ca_certs` naming the CA file `loom-deploy` renders.
- The compose project is `LOOM_DEPLOY_PROJECT` (default `loom`), always passed with `-p`;
  there is no top-level `name:` in `deploy/compose.prod.yml`.

## 13. Serving modes (M4)

`loom_deploy apply --release $SHA --serving m3|m4-8b|m4-70b` picks the serving file and
the variables the gateway and the poolmgr run with, together
([phase1-m4-spec.md](phase1-m4-spec.md) §2 P6-P10, §3). `release.json` records the mode
and `loom_deploy status` prints it; an apply without `--serving`, and a rollback, keep
the recorded one. A box deployed before M4 is in `m3`. Running real pods costs money: the
m4 modes only within M4's approval and the driver's cap: one number, $52.50, since the
user's answer of 2026-12-11 (spec §9 answer 23; before it $48 in all, the user's decision
of 2026-12-05, spec §9 Q11, and the driver's $35 cap; spec §6).

| Mode | `/run/loom/serving/` (gateway and poolmgr, read-only) | compose.env sets | Secrets read |
|---|---|---|---|
| `m3` | `serving.yaml`: the release's `serving.m3.yaml` as it is (provider local) | `LOOM_POOLMGR_MOCK_BACKEND=true`, `LOOM_POOLMGR_LOCAL_HOST`, `LOOM_POOLMGR_ALLOW_CIDRS` | none of M4's |
| `m4-8b`, `m4-70b` | `serving.yaml`: `serving.m4-8b.yaml` or `serving.m4-70b.yaml` (provider runpod, one model) with the site key `elastic_ip` in `gateway_egress_cidrs`; `podproxy-bundle.tar` | gateway `LOOM_CLOUD=runpod`; poolmgr `LOOM_POOLMGR_LEASE_BUCKET` (site key `lease_bucket`), `LOOM_POOLMGR_PROXY_BUNDLE`, `LOOM_POOLMGR_SSH_KEY`, `AWS_SHARED_CREDENTIALS_FILE`, `AWS_DEFAULT_REGION`, `AWS_EC2_METADATA_DISABLED=true` | `poolmgr-runpod-key` (`RUNPOD_API_KEY` in `poolmgr.env`), `poolmgr-ssh` (`id_ed25519`, `id_ed25519.pub`), `poolmgr-lease-writer` (`aws-credentials`, an AWS shared credentials file), each 0400 in `/run/loom/secrets/poolmgr` |

A name compose.env does not set is not set in the container (`deploy/compose.prod.yml`
lists them without a value). `loom-deploy` runs `docker compose` without them in its own
environment, so a shell variable cannot override compose.env.

**Before the first m4 apply.** M4's Terraform apply and the operator steps in
`infra/aws/platform/README.md` ("M4": the two RunPod keys, the lease writer's key) are
done, and the release was built by the M4 `images` workflow: its deploy bundle carries
the pod proxy bundle at `podproxy/<file>`, built with `loom-podproxy-bundle --check`
against `config/serving-artifacts.lock`, and its manifest's `podproxy_bundle` names it
with its sha256, which `loom-deploy` checks. Then make the manager's SSH key (once; a
second run leaves it as it is, so pods created with it stay reachable after a restart):

```sh
loom_deploy secrets init
```

An m4 apply is refused (exit 2, nothing written) when a site key or an M4 secret is
missing or malformed (the message names it, never its value), when the release has no
pod proxy bundle or it does not match its sha256, or when the template does not hold its
one `__LOOM_ELASTIC_IP__` slot.

**Switching.** Only with no live pod (spec §3). A switch reads `serving_pods` through the
running poolmgr (`docker compose exec poolmgr python -c ...`) and is refused while a row
is not `terminated`, naming each. Stop each model first:

```sh
sudo docker compose -p loom ... exec poolmgr loom-poolmgr stop <model>   # or wait for idle_stop_s
sudo docker compose -p loom ... exec poolmgr loom-poolmgr status         # until no pod is listed
loom_deploy apply --release $SHA --serving m4-8b
```

(`...` is `-f /var/lib/loom/releases/$SHA/compose.prod.yml --env-file
/run/loom/compose.env`.) If the read cannot be made (the poolmgr is not running, or
`/run/loom` was emptied by a reboot), the switch is refused too: apply the current mode
first (`loom_deploy apply --release $SHA`, which starts the poolmgr), or check
`loom-poolmgr status` by hand and add `--force-serving-switch`. That flag only lets the
switch go on when the read cannot be made: rows the read shows refuse the switch all the
same. A switch is a full apply (`--only` cannot switch) and recreates the gateway and the
poolmgr. Switching to `m3` removes the pod proxy bundle and the manager's M4 files.

The old mode's gateway and poolmgr keep serving until the apply recreates them, so a
request can wake a pod after the first read. A switch therefore reads `serving_pods`
twice: before anything is written (a refusal, exit 2, changes nothing) and again after
the pull and the migration, just before the first service is updated. A pod found by the
second read fails the apply (exit 1) before any service is updated, but the new mode's
files are already rendered under `/run/loom`: stop the pods and run the same apply
again, or put the old mode's files back with `loom_deploy apply --release $SHA --serving
<old mode>`; do one of them at once, since a restarted old poolmgr would read the new
serving file. What is left after the second read is the gateway's recreate and health
wait (up to `LOOM_DEPLOY_HEALTH_TIMEOUT_S`, default 300 s; `deploy.py` `health_timeout`):
a wake then can still start a pod the new manager does not own. That pod costs at most
its lease (1200 s) plus the reaper's delay until the reaper ends it. To close that
window, make no client calls during a switch.

**A pod that fails its bootstrap.** The reason is in `serving_pods.failure` and in the
poolmgr's log (CloudWatch `/loom/platform`). A start that hangs on the pod (a stuck
`nvidia-smi`, a weight download still stalled after its restarts, an engine silent for
`bootstrap_stall_s`) fails before `bootstrap_timeout_s`, as `bootstrap: EngineStartFailed:
serve_engine exited 1: <reason>; log: …`, and the log has the whole stderr tail (`pod <id>
(<model>) serve_engine stderr:`); see `services/poolmgr/README.md`, "A bootstrap that
hangs". A bare `BootstrapTimeout` means the manager's own deadline ended it; with `… s
left before serve_engine, too little to start the engine`, the pod's SSH, the lease and
the proxy bootstrap used up the time before the engine start. Either way the pod is
terminated and counted: with `max_replacements_per_hour: 1` the second failure in an hour
holds the model at `crash_loop` until `loom-poolmgr reset <model>`. A GPU that does not
answer `nvidia-smi` is a host fault: a new pod usually lands on another host.

**M4's driver: exit codes and the verdict** (spec §7, §9 Q11). `loom_deploy acceptance
--driver m4 -- run --phase P ...` exits with the driver's code: 0 the session passed; 1 an
item failed or a stop rule fired; 3 `plan` refused; 4 incomplete, nothing failed but an
item was NOT RUN (a MANUAL step's 300 s timeout, C19 left mid-rollover, C3 without the
other-IP host's report) or is missing (an `--only` run). Exit 4 never passes: run the
session again. C3 needs the other-IP host's JSON report (the operator EC2 instance
`loom-m4-operator`, or a laptop) written to `/var/lib/loom/acceptance/manual/<phase>-c3.json`
while the box run waits. The next paid C0 after M4 started with no balance baseline
recorded (the 8B of 2026-12-04) takes the balance at M4's start from the report of the
session that set it, moved-aside ones included; when none holds it, its MANUAL answer also
needs `m4_start_balance_usd` (the serving balance at `m4-start.json`'s `started_at`, from
RunPod's billing history). `teardown` in an m4 mode exits 1 by design (it checks the mode
m3): run `teardown-money` first, switch, then run `teardown` (below). Run the last teardown
after the 70B: `verdict` takes only a teardown whose C18 came after both sessions', whose
window starts at M4's baseline, and which holds the money step's record and a passed late
re-read. M4 passes only when `loom_deploy acceptance --driver m4 -- verdict` exits 0 (any
mode; report `m4-verdict.json`).

**C18's money and the console look** (spec §4 C18, §9 Q16: the user's D4-D7 of
2026-12-09). The operator gives no balance: the driver reads it, with RunPod's per-pod bill,
from the poolmgr container (`m4_billing_ops`), at C0 and at C18. C0 takes the balance only
settled against M4's baseline, else it refuses ($0 spent). At C18, after the MANUAL half
(`{"volumes": 0, "reaper_error": false, "reaper_targets": 0, "p1a_ok": true, "p1b_ok":
true}`, 300 s, at the stop), the driver reads every minute until the balance's drop since
C0 equals RunPod's per-pod bill within $0.0001, for at most 2 h after the last pod was
gone: the session's end can take up to 2 h more, at no cost (no pod runs). A read after
that bound never counts, even when it agrees: C18 FAIL, and so is a balance still
unsettled at the bound. On the settled drop the driver's accrual may be at most max($0.05,
2%) above it and at most max($0.005, 0.5%) below it. There are no line items any more.
When all of that passed, the session ends with C18 `PENDING` and exits 4: the session has
not passed, and the 70B's C0 refuses it, until the look is made. RunPod's per-pod bill
answers about one month back only (its `metadata.query.startTime`; the driver sends no
start), so a window that starts earlier than that cannot settle: C0 refuses and C18
fails, never passes (M4's baseline of 2026-12-05 leaves that bound in early January).

The look (the user's D8 of 2026-12-09, "When the page shows the hours", spec §9 Q17):
C18's `look_needed` names `hours` (each UTC hour in which RunPod's per-pod records hold an
amount for the window's pods, with RunPod's bill for that hour, every pod), `not_before`
(the settled read: never look before the money half settled) and `from`/`to` (the first of
those hours and the end of the last). The look may be the operator's own read of the
console in the user's Chrome (the user, 2026-12-09, "Yes, for all M4 checks
(Recommended)"); the answer says who looked. From `not_before` on, open the serving
account's Billing Explorer, Hourly, Summary (the page labels hours in local time; give them
in UTC), list the hourly rows it shows, look for a data-transfer line, then run

```sh
loom_deploy acceptance --driver m4 -- c18-look --phase 8b   # or 70b, teardown
```

and answer its MANUAL step `manual/<phase>-c18-look.json` within 300 s:
`{"looked_by": "<who>", "looked_at": "<UTC>", "hour_rows": {"<UTC hour start>": "<that
hour's Total, as shown>", ...}, "data_transfer_line": false|true, "note": "<what the page
showed>"}`. `hour_rows` are rows the page listed, never the date picker's range: a row for
an hour that starts after `looked_at` refuses the answer. It rewrites `m4-<phase>.json`:
PASS when every hour in `hours` is listed and each Total is within $0.001 of its bill (the
page shows three decimals); FAIL when a data-transfer line was seen, or a Total is above
its bill by more than $0.001 (a charge the bill does not explain); otherwise still
`PENDING`: an hour missing, a Total below its bill by more than $0.001, or a look before
`not_before` ("not made yet": the page has not shown those hours in full; look again
later), or an incomplete answer ("refused"). Usually the page shows the hours 1 to 9 hours
after the session. Each look is kept in C18's `looks` and in `m4-c18-look-<phase>.json`.

**The teardown** (spec §3 step 5, §9 Q17: the user's D8 and D9 of 2026-12-09) is two runs.
Right after the last session, while the box is still in its M4 mode (`loom-deploy` refuses
it in m3), within 2 h of that session's last pod (a read after that bound never counts; a
rehearsal's mock pods afterwards do not move the bound, which runs from the last pod RunPod
can bill):

```sh
loom_deploy acceptance --driver m4 -- teardown-money
```

It stops the model, checks no live row, every terminated row marked, RunPod's pods and the
lease prefix empty, then the settled money check for all of M4 from `m4-start.json`'s
baseline (the same rule and limits as a session's C18); its report
`m4-teardown-money.json` is the record. Then `loom_deploy apply --release $SHA --serving
m3` and

```sh
loom_deploy acceptance --driver m4 -- teardown
```

which checks mode m3, no live row, every terminated row marked and the money step's record
(it exists, of this release and M4 start, passed, made after the last pod row ended, no row
created after it: a failed record is a FAIL, none or a stale one is NOT RUN), then asks the
MANUAL half and ends `PENDING`. Then the look over the hours billed in M4's window
(`c18-look --phase teardown`), and, at least 25 h after the last pod was gone
(`late_needed.not_before` in the teardown's C18: the Global Volumes tab bills about a day
late, plus the page's hour of lag), M4's late re-read:

```sh
loom_deploy acceptance --driver m4 -- c18-look --phase teardown --kind late
```

answered in `manual/teardown-c18-late.json`: `{"looked_by": "<who>", "looked_at": "<UTC>",
"data_transfer_line": false|true, "global_volumes_usd": "<the Global Volumes tab's amounts
in M4's window, summed, as shown; \"0\" when it lists none>", "balance_shown": "<the
account balance as the page shows it, to the cent>", "note": "..."}`. It passes with no
data-transfer line, no Global Volumes amount and the balance equal to the money step's
settled balance to the cent; a line, an amount or a changed balance is a FAIL; before the
25 h it is "not made yet". The teardown's C18 passes only when a look and the late re-read
both passed (record `m4-c18-look-teardown-late.json`), and `verdict` checks both.

**After M4** the box rests in `m3` (spec §3 step 4): `loom_deploy apply --release $SHA
--serving m3`. `loom_deploy acceptance` (loom-m3-acceptance, which calls both models) is
refused in an m4 mode: it would wake a paid pod.
