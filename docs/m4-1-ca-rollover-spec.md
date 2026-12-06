# M4-1: pod CA rollover without trust failures

Plan `phase1-runpod-plan.md` §13 row M4-1; M3 spec §7 ("Rollover outage", "M4
prerequisite"). Status: spec, 2026-11-30; review fixes the same day; option A implemented
the same day. The user chose A on 2026-12-06 and scheduled B for M5 (below; B is not
built yet: [issue #80](https://github.com/arulster17/loom/issues/80)).

## Goal and scope

Rolling the pod CA over makes no request fail for a trust reason. In M3 a pod trusts only
the CA that signed it (`manager.py:1463` sends `pki.ca.cert_pem()` as the pod's `ca.crt`)
and `loom-deploy` renders the gateway's `LOOM_POD_CA_CERT` from `pod-ca` alone
(`deploy.py:930`), so the switch breaks mTLS until every pod is re-keyed. M4-1 gives the
gateway, the manager and every pod one trust bundle, `pod-ca` + `pod-ca-next`.

What "zero downtime" means here: no handshake fails, and the gateway is never recreated by
a CA change (see "loom-deploy rules"). Each of the three deploys still recreates the
manager, and a recreated manager unpublishes every replica until adoption has re-keyed its
pod (`manager.py:1657-1667`): three short 503 `model_unavailable` windows, against one in
M3's rollover. The runbook, B20 and the plan's "Done" note say exactly this.

### Decision for the user

**Decided 2026-12-06: A, with B scheduled.** The user's words: "A but add this to a later
phase/milestone so it happens (B)". A is what M4 runs and C19 checks (M4 spec §4 C19: a
failed request passes only as a 503 `model_unavailable` inside a measured manager-restart
window, with a `Retry-After` of 1-240 s). B is a planned M5 item ([PLAN.md](PLAN.md),
Decisions, "C19 / M4-1 option (2026-12-06)"; [issue
#80](https://github.com/arulster17/loom/issues/80)); once B ships, the rollover check
allows no failed request.

- **A (this spec)**: trust-safe rollover; each step has the usual manager-restart gap.
- **B (real zero downtime)**: the manager reloads its CA, bundle and client files on an
  admin command (`loom-poolmgr reload-pki`): it rebuilds its client context, issues the
  gateway's certificate from the new signer and re-keys every ready pod through the admin
  `rekey` path, which keeps tokens and routing (`manager.py:992-1003`). `loom-deploy`
  runs that command instead of a recreate when only the poolmgr's CA files changed and its
  image did not. About one extra day: the command, the deploy branch, and T4 run with
  reload instead of restart. B builds on A; A ships first either way.
- **Proposed M4 acceptance item**: one rollover (steps 1-3) against real pods. B20 on the
  mock box cannot show adoption keeping trust (mock pods die with the manager,
  `runbook-pod-ca.md:169-172`); T4 is the proof until then.

What does not change: the pod proxy (it already loads a multi-CA `--client-ca` with
VERIFY_X509_STRICT and reloads it all-or-nothing on SIGHUP, `proxy.py:139-148`,
`536-549`; leaf certificates carry AKID, `pki.py:172-175` and `issue_cert`, so same-name
CAs resolve; the pinned bundle in `config/serving-artifacts.lock` stays as it is: its
inputs are podproxy's pyproject, src and uv.lock, `bundle.py:48`), and the gateway's
code (it already trusts a bundle and re-reads it every `LOOM_GATEWAY_CERT_CHECK_S`, on
each upstream request and each metrics scrape, `routing.py:85-176`).

## The new setting

- **Secret `loom/platform/pod-ca-next`**, JSON `{"crt": "<PEM, one or more CA
  certificates>"}`: the CA(s) trusted beside `pod-ca`'s during a rollover. It holds the
  new CA before the switch and the old CA after it. Empty in normal operation: no
  `AWSCURRENT` version (a new container; `get_secret` returns None on
  ResourceNotFoundException, `deploy.py:364-376`), `{}`, or a blank `crt`. `secrets init`
  does not generate it.
- **The bundle** = `pod-ca.crt` plus `pod-ca-next.crt`, de-duplicated by DER, sorted by
  sha256(DER), each certificate re-encoded as PEM. Sorting makes the switch step (A,B
  becomes B,A) leave the file byte-identical.
- **Manager**: new env `LOOM_POOLMGR_CA_BUNDLE` (field `poolmgr_ca_bundle`, optional;
  unset means the signer alone, as in M3, so dev compose and M2/M3 tests are unchanged).
  `LOOM_POOLMGR_CA_CERT`/`_KEY` stay the single signing CA. The manager uses the bundle as
  its own trust root (`Pki.client_ssl_context`, `pki.py:227-234`) and sends it as the
  pod's `ca.crt`.
- **Pods**: the payload member `ca.crt` (`bootstrap.py:27`, contracts §9) becomes the pod's
  client-trust bundle. It travels as today: bootstrap, renewal, admin `rekey` and adoption
  all go through `_rekey` (`manager.py:1452-1476`); the proxy gets SIGHUP and loads it for
  new connections.
- **Start-up refusals (manager)**: the bundle file is empty, holds a non-CERTIFICATE PEM
  block or junk, holds a certificate without `BasicConstraints ca=True`, or lacks the
  signing CA. An expired CA in the bundle is logged as a warning, not refused.
- **`status`**: the pod certificate line adds `issued <time>Z` (notBefore +
  `pki.BACKDATE`); a header line names the trust bundle (`trust bundle: 2 CAs, rollover in
  progress` when it holds more than the signer).
- **`new-ca`** names the CA `Loom pod CA <YYYY-MM-DD>` so `status` tells the CAs apart.
  Same-name CAs (a `secrets init` CA and a `new-ca` CA) must still work (test T5).

## Rollover sequence (A old, B new)

Each row is the state once the step's deploy has finished. "gw" is the gateway, "pm" the
pool manager. `apply` exits 0 only after the new manager is healthy, and its healthcheck
passes only once adoption has re-keyed (or failed and terminated) every pod
(`services/poolmgr/Dockerfile:6-7`, `manager.py:539-540`).

| Step | Secrets | gw trusts | gw client cert | pm signs / trusts / client cert | pods trust | pod server certs |
|---|---|---|---|---|---|---|
| 0 normal | pod-ca A, next empty | A | A | A / A / A | A | A |
| 1 add | next = B; apply | A,B (hot reload) | A | A / A,B / A | A,B (adoption re-key) | A |
| 2 switch | next = A, pod-ca B, poolmgr-client B; apply | A,B (file unchanged) | A, then B (pm issues it once adoption is done, `manager.py:539-540`; gw loads it within 60 s) | B / A,B / B | A,B | B (adoption re-key) |
| 3 drop | next empty; apply | B (hot reload) | B | B / B / B | B | B |

Why no request fails for trust:
- Step 1: the gateway gets {A,B} by hot reload; pods still serve A. Pods re-keyed with
  {A,B} still accept the gateway's and the manager's A client certificates. Pods the old
  manager creates or renews between render and its recreate get {A} and A, which every
  party still trusts; adoption re-keys them.
- Step 2: every party trusts {A,B} for the whole step (gate of step 1), so any mix of A
  and B server and client certificates verifies, in either direction.
- Step 3: the gateway drops A, but every pod serves B (step 2's apply finished adoption)
  and the gateway's client certificate is B (gate of step 2, checked by `loom-deploy`).
  Pods re-keyed with {B} see only B clients.
- Rollback 2->1 (signer back to A, bundle still {A,B}) and 1->0 (drop B while everything
  serves A) keep the same invariant: the new bundle holds every CA that pods or the
  gateway may present.

Gates (runbook; `loom-deploy` enforces the parts marked *):
- After step 1: `apply` exited 0* (adoption done with {A,B}); `status` shows no pod failed
  adoption and every ready pod `issued` after the new manager's start (`loom-deploy`
  prints the poolmgr container's `State.StartedAt`; not "after the apply started": the old
  manager keeps issuing until its recreate); the gateway logged `reloaded the client
  certificate and pod CA bundle` after the apply's render. The step-2 apply refuses until
  the gateway's `pod-ca.crt` holds the new CA and is older than 2 x
  `LOOM_GATEWAY_CERT_CHECK_S`*.
- After step 2: `apply` exited 0*; every pod `chains to the manager's CA` and is
  `issued` after the new manager's start; the gateway logged `reloaded the client
  certificate and pod CA bundle` after `loom-gateway.pem`'s mtime. The step-3 apply
  refuses until the gateway's certificate is issued by a CA in the new bundle and is older
  than 2 x `LOOM_GATEWAY_CERT_CHECK_S`*.

## Secret operations (runbook, exact)

- Step 1: put `pod-ca-next` = `{"crt": <B's certificate>}` (`new-ca` prints it).
- Step 2, in this order: (a) put `pod-ca-next` = `{"crt": <the current pod-ca's crt>}`
  (`jq '{crt: .crt}'`, never the key); (b) put `pod-ca` = B's crt and key; (c) put
  `poolmgr-client` = the client certificate `new-ca` issued from B. Interrupted states:
  after (a) only, the bundle is {A}: an apply is a trust-safe drop of B (back to step 0);
  after (a)+(b), `poolmgr-client` is not signed by `pod-ca`: refused (pairing). Every
  partial state is refused or trust-safe.
- Step 3 and rollback 1->0: put `pod-ca-next` = `{}`. Not a stage move: the first
  `pod-ca-next` version has no predecessor, and AWSCURRENT cannot just be removed.
- Rollback 2->1: move AWSCURRENT back to the previous version on all three secrets
  (`update-secret-version-stage --move-to-version-id ... --remove-from-version-id ...`),
  then apply.
- After step 3 going back is a new rollover.

## loom-deploy rules (`services/devstack/src/loom_devstack/deploy.py`, stdlib only)

Reading and checks (all before any file is written or any compose command runs; a
refusal is exit 2 with a `DeployError`/`Refused` that names the secret and never the
value):
- `read_secrets` (836-850) adds `pod-ca-next`; absent (ResourceNotFound) means empty.
- `render()` is split: read and build in memory, run the checks below, then write. Today
  it writes as it builds (`deploy.py:995-1043`).
- **Bundle (pure)**: refuse text outside `-----BEGIN CERTIFICATE-----` blocks (e.g. a
  pasted private key); `pod-ca-next` with any key other than `crt`; `pod-ca`'s `crt`
  holding more or fewer than one certificate; bad DER: the re-encoded DER certificates are
  loaded as `cadata` bytes into `ssl.SSLContext(PROTOCOL_TLS_CLIENT)` (in memory), which
  raises on junk (`ssl.PEM_cert_to_DER_cert` alone is lenient base64); and
  `cert_store_stats()["x509_ca"]` must equal the distinct count. An expired CA in
  `pod-ca-next` (`get_ca_certs()` `notAfter`) prints a warning.
- **The signer's lifetime (review round 3)**: the manager refuses to start when its
  signing CA has `server_cert_renew_before_s` (2 days, `config/serving.yaml`) or less left
  (`Manager.start`). An apply that brings the poolmgr up refuses such a `pod-ca` (expired
  included), `--force-ca-switch` too; one that does not (`--only` without the poolmgr)
  warns. `deploy.SIGNER_MIN_LEFT_S` holds the value; a test keeps it equal to the config.
- **CA and pairing (openssl in `_crypto_dir`, tmpfs, removed afterwards, as `issue_cert`
  does)**: every bundle certificate is v3 with `basicConstraints` `CA:TRUE`
  (`openssl x509 -noout -ext basicConstraints`; `X509_check_ca` above also counts
  self-signed v1 certificates); `pod-ca.key` matches `pod-ca.crt` and `poolmgr-client.key`
  matches `poolmgr-client.crt` (public keys compared); `poolmgr-client.crt` verifies
  against `pod-ca.crt` with purpose `sslclient`. Without these a half-finished step 2
  makes the manager exit at start (`Pki.load`, `pki.py:210-212`) mid-deploy.
- **The record**: `release.json` gains `pod_ca`: `{"signer": <sha256>, "bundle":
  [<sha256>...], "client": <sha256>}` of what the poolmgr was brought up with. It is
  written at the `record` step only, and only when poolmgr was in the apply's services (an
  `--only` apply without poolmgr keeps the old record). The guards start from this record,
  not from the rendered files alone: `render()` writes every service's directory before
  any `compose up`, and the gateway hot-reloads its file from the bind mount
  (`compose.prod.yml:94`) whether or not the apply finishes. On a box upgraded from M3 (no
  record) the guards use the rendered poolmgr `ca.crt` as signer and bundle; a first
  deploy (neither) passes.
- **Unfinished applies (review round 2)**: an apply can recreate the manager and still
  fail (a later service's `wait_healthy`, ORDER puts poolmgr before web, caddy,
  prometheus, grafana), so the record no longer describes the running manager. The
  apply-in-progress marker (M3 spec §6.12) gains `pod_ca_pending`: a list of `pod_ca`
  records, one per manager an unfinished apply may have brought up since the record. Each
  apply that brings poolmgr up adds its `pod_ca` before the first `up`, keeping the
  pending marker's entries (two failed applies in a row add up); the record step removes
  the marker. The switch and drop guards run from the record and from each pending entry,
  and refuse if either refuses. A retry of the step and a one-step rollback pass; a failed
  step 2 followed by step 0 is refused (B, the pending signer, is not in {A}). A marker
  that cannot be read gives no entries (a warning; the record alone guards); one whose
  `pod_ca_pending` is not a list, or holds entries that are not `pod_ca` records, gives
  the readable entries, with the same warning.
- **Rendered but not recorded (review round 4)**: an apply that renders and then fails
  before the marker (pull, migrate) leaves new poolmgr CA files with no pending entry and
  the record unchanged, and the poolmgr has `restart: unless-stopped`
  (`compose.prod.yml`): a crash, an OOM kill or a Docker restart starts a manager on those
  files. So the poolmgr CA material rendered on disk (`ca.crt`, `ca-bundle.crt`,
  `client.crt` under `/run/loom/secrets/poolmgr`, read before this apply renders; a
  missing `ca-bundle.crt` stands for the signer alone) is one more unfinished entry when
  it differs from the record: the guards run from it, the force-recreate check below
  counts it, and the marker keeps it in `pod_ca_pending` if this apply writes one. A
  failed step 2 at pull followed by step 0 is refused; the retry of step 2 and the
  rollback to step 1 pass. Left open: two applies in a row that both fail before the
  marker keep only the later one's files, so a manager restarted between them on the
  first one's is not covered.
- **Recreate on CA change (review round 3)**: compose keeps a running container whose
  bind-mounted files changed, and an apply can render and then fail before the manager's
  update (pull, migrate, an earlier service). So the poolmgr is `--force-recreate`d
  whenever the rendered CA material differs from the record or from any pending entry,
  not only when its secret directory changed in this render. The record then only names
  material a manager was started with. An apply with no CA change does not restart it.
- **Switch guard**: when the new signer differs from the recorded one, refuse unless the
  new signer is in the recorded bundle ("put the new CA in pod-ca-next and apply first")
  and the gateway's current `pod-ca.crt` holds it and its mtime is older than 2 x
  `LOOM_GATEWAY_CERT_CHECK_S` (the gateway has loaded it; the file is rewritten only when
  its bytes change, so its mtime is when the gateway's trust last changed). With no
  gateway file (a reboot emptied the /run tmpfs) the recorded bundle alone guards: the
  gateway loads this render's bundle when it starts. The refusal says which part failed.
- **Drop guard**: refuse when the recorded signer is not in the new bundle. When the new
  bundle drops any recorded CA, also refuse unless `gateway-cert/loom-gateway.pem` verifies
  against a CA in the new bundle and its mtime is older than 2 x
  `LOOM_GATEWAY_CERT_CHECK_S` (120 s; the gateway re-reads it at least every check and
  each 15 s scrape, `prometheus.yml:4`). With both guards, steps 1-3 and both rollbacks
  pass, and the skips 0->2 and 1->3 and a step 2 with `pod-ca-next` left empty are
  refused.
- **`--force-ca-switch`** overrides the switch and drop guards only (compromised key: the
  M3-style outage, documented in the runbook). It never overrides the bundle, CA, pairing
  or `--only` refusals.
- **`--only`**: refuse when the new poolmgr CA material (signer, bundle, client) differs
  from the record and poolmgr is not in `--only`; otherwise a later crash-restart of the
  manager would pick up the new signer unannounced.

Rendering and recreate:
- Gateway `pod-ca.crt` = bundle (name kept); poolmgr `ca.crt` stays the signer (it must
  match `ca.key`; `bootstrap_gateway_cert` uses it, 1036-1038), new poolmgr
  `ca-bundle.crt` = bundle; `deploy/compose.prod.yml` poolmgr gets
  `LOOM_POOLMGR_CA_BUNDLE: /run/loom/secrets/poolmgr/ca-bundle.crt`.
- **The gateway's `pod-ca.crt` is left out of its recreate trigger** (`dir_digest`,
  `deploy.py:785-791`, `1024-1028`; `--force-recreate`, `1215`, `1237`); `redis-ca.crt`
  stays in it. The gateway hot-reloads the bundle, and no step needs a gateway restart for
  trust: in step 1 pods still serve A, in step 3 pods already serve B. Without this, steps
  1 and 3 would each restart the single gateway, every model down for the restart.
  Because the gateway may re-read the file at any moment, `write_render` places it already
  owned by the gateway's uid (`os.fchown` on the temp file before the rename; a root-owned
  0400 file would fail to load), and leaves it as it is when its bytes are unchanged.
  The gateway's `TlsSource.refresh` retries a file that failed to load at each check,
  even when its signature (inode, mtime, size) is unchanged.
- Every apply prints the rendered bundle, one line per CA (CN, sha256 prefix, notAfter,
  `signer` marked), the poolmgr's `State.StartedAt` after its update, and a warning while
  the bundle holds more than the signer ("CA rollover in progress"). `loom-deploy status`
  prints the recorded `pod_ca` the same way.
- The first apply after M4-1 rewrites the gateway file in the normalised form once.

## Terraform (`infra/aws/platform`)

- `secrets.tf:7-18`: add `"pod-ca-next" = "crt: CA certificate(s) trusted beside
  pod-ca's during a rollover (empty otherwise)"`. The for_each policy gives its read to
  the instance role only. `iam.tf:56-64` already allows `GetSecretValue` on
  `loom/platform/*`; no IAM edit. `platform_strength.tftest.hcl` iterates all keys.
- Wording: README.md:16 and `.github/terraform/trivyignore.yaml:59` ten become eleven;
  M3 spec §14 Secrets Manager 12 secrets $4.80 becomes 13, $5.20 (+$0.40 a month).
  (Gate audit 2.18, 2026-12-05: "ten become eleven" widened the user's acceptance of
  AWS-0098 to `pod-ca-next` with no review by the user. It is pending, LM11: listed in
  `infra/aws/platform/README.md` "Muted since M4" and pinned `pending-LM11` in
  `.github/terraform/trivy-findings.json`.)

## Contract changes (`docs/phase1-contracts.md`)

- §2 `LOOM_POD_CA_CERT`: rendered from `pod-ca` + `pod-ca-next` on the box.
- §2 `LOOM_POOLMGR_CA_CERT` (`phase1-contracts.md:148`): "the one the gateway trusts as
  `LOOM_POD_CA_CERT`" becomes "the signer; the gateway trusts the bundle".
- §2 new `LOOM_POOLMGR_CA_BUNDLE` row.
- §9: CA-bundle text, "a client certificate chaining to a CA in the pod's client-trust
  bundle", and in the pod file list (`:1042`) `ca.crt` as that bundle.
- `loom_platform` holds no PKI code or types for this interface, so nothing changes
  there; the enforcing pair is this doc and `test_poolmgr_contracts_doc.py` (every
  `PoolmgrSettings` field is in the doc). The PR says so.

## Tests (written first; "fails today" = fails on main at 9a9828a)

- **T1** `services/poolmgr/tests/test_poolmgr_m4_1_pki_bundle.py`: `Pki.load` with a
  bundle {A,B}; refusals (empty, junk, key block, non-CA, signer missing); no bundle gives
  the signer alone; `client_ssl_context` verifies servers from A and from B. Fails today.
- **T2** `services/poolmgr/tests/test_poolmgr_m4_1_settings.py`: `LOOM_POOLMGR_CA_BUNDLE`
  parsed, unset is None; the contracts-doc test lists the row. Fails today.
- **T3** `services/poolmgr/tests/test_poolmgr_m4_1_rekey_bundle.py` (POSIX, Postgres,
  Redis): the payload `ca.crt` equals the bundle bytes for bootstrap, renewal, admin
  `rekey` and adoption. Fails today (signer only).
- **T4** `services/poolmgr/tests/test_poolmgr_m4_1_rollover.py` (POSIX, Postgres, Redis,
  `poolmgr_fakes` `FakeServing` with real proxies, `FakeClock`). A restart is `stop()`
  plus `start()` of a new Manager with a new `Pki` over the same fakes; pods survive it
  (`test_poolmgr_mgr_restart.py:1-5`), so adoption is what is tested. Requests go through
  the gateway's real `TlsSource` (`routing.py`) with a small `LOOM_GATEWAY_CERT_CHECK_S`
  and the manager-written `loom-gateway.pem`. Each step, in this order: change the gateway
  bundle file and send requests; with the old manager still running, create one pod and
  renew one; restart the manager; send requests until the gateway has reloaded its
  certificate. Steps 0-3 and a rollback 2->1 leg; zero TLS failures throughout; after the
  switch the manager's health checks pass on every pod; after the drop a pod refuses an A
  client certificate. Fast and deterministic: it runs 20 times under load in flake-check
  (7-minute session limit). Fails today.
- **T5** `services/podproxy/tests/test_podproxy_m4_1_trust_bundle.py`: a proxy with a
  two-CA `--client-ca` (same common name) accepts clients from both; after SIGHUP to a
  one-CA file it refuses the dropped CA and keeps open connections. Passes today; pins the
  behaviour M4-1 relies on. It does not change the pinned bundle's inputs.
- **T6** `services/devstack/tests/test_devstack_m4_1_ca_bundle.py` (pure, runs on Windows):
  absent, `{}` and blank give pod-ca alone; de-duplication; A,B and B,A give identical
  bytes; every pure refusal above, including junk base64 inside a CERTIFICATE block;
  messages never contain the value. Fails today.
- **T7** `services/devstack/tests/test_devstack_m4_1_render.py` (Box, POSIX): rendered
  gateway `pod-ca.crt` and poolmgr `ca-bundle.crt`; the gateway is not force-recreated in
  steps 1, 2 and 3 (and still is for a changed `redis-ca.crt`); the `pod_ca` record
  written only after a successful apply with poolmgr; guards: steps 1-3 and rollbacks
  2->1, 1->0 pass, skips 0->2, 1->3 and step 2 with `pod-ca-next` empty refused; a step-1
  apply that fails after render (pull fails) leaves the record, and a following step 2 is
  refused; a step-2 apply that fails after the manager's update (web's health times out)
  can be retried or rolled back to step 1, but step 0 is refused, also after a rollback
  that failed before the manager's update (review round 2); a step-2 apply that fails at
  pull (no marker) can be retried or rolled back to step 1, but step 0 is refused, also
  after a rollback to step 1 that then failed before the manager's update (review round
  4); the switch refused while the gateway's `pod-ca.crt` lacks B or is too new, and
  passed with no gateway file (after a reboot); the drop refused while `loom-gateway.pem`
  is an A certificate or too new; the gateway's `pod-ca.crt` chowned before its rename and
  left as it is when unchanged; `--only gateway` with changed CA material refused; pairing
  refusals (pod-ca=B with poolmgr-client=A; key not matching); `--force-ca-switch` passes
  the guards but not a PEM or pairing refusal; the M3 fallback (no record); a refusal
  writes nothing; the `pod-ca-next` value is in no argv, output, log or temp file. Fails
  today. `devstack_m3_kit.full_store` gets real certificates for `pod-ca` and
  `poolmgr-client` (a CA and a client certificate it signed, made once per session with
  `cryptography`): its fake PEMs would fail the checks. This affects every apply,
  acceptance and marker test that uses `full_store`; with real certificates
  `bootstrap_gateway_cert` now really runs openssl and writes the gateway's certificate.
  Speed (review round 4, the flake check's 7-minute sessions): most T7 and marker tests
  start from a state built once per session per worker and copied (`Box.clone`, which
  keeps files' ages relative to now), and the fake `chown` is a bash script.
- **T7b** `services/gateway/tests/test_gateway_m4_1_tls_retry.py` (review round 1): a
  bundle that failed to load (unreadable) is retried at the next check although its
  signature is unchanged (made readable by a chmod), and the failure is logged once.
- **T8** `services/devstack/tests/test_devstack_m3_deploy_secrets.py`: `pod-ca-next` in
  CONTAINERS, not GENERATED; `secrets init` leaves it empty. Fails today.
- **T9** `services/poolmgr/tests/test_poolmgr_m4_1_status_issued.py`: `status` prints
  `issued` and the bundle line; `new-ca`'s CN carries the date. Fails today.
- **T10** `infra/aws/platform/tests/platform_secrets.tftest.hcl`: `pod-ca-next` in the
  expected list; a run that overrides its ARN and asserts the policy reader is
  `aws_iam_role.instance.arn`, an Allow of `GetSecretValue` in
  `aws_iam_role_policy.instance` whose resource glob matches it, and no Deny on it. CI only
  (local Docker is stopped). Fails today.
- **T11** `services/devstack/tests/test_devstack_m3_prodstack.py` (CI job `m3-prod-stack`):
  `ca-bundle.crt` was rendered and the manager started with `LOOM_POOLMGR_CA_BUNDLE`. Its
  store has no `pod-ca-next`; the fake answers ResourceNotFound
  (`devstack_m3_kit.py:389-390`), so the bundle is the signer alone.

Existing docstrings that cite runbook step numbers are updated with the runbook
(`test_poolmgr_m3_gateway_cert.py:10,146`, `test_poolmgr_m3_status_issuer.py:1-3`,
`test_poolmgr_m3_strength.py:18`).

## Docs to update

- `docs/runbook-pod-ca.md`: heading and intro ("no failures for a trust reason; each of
  the three deploys has the usual manager-restart gap"), the secret operations and gates
  above, rollback, `--force-ca-switch` for a compromised key, the mock section, and:
  - after the drop, gateway keep-alive connections authenticated with A survive until
    closed (the proxy keeps open connections on SIGHUP, `proxy.py:536-549`); this matters
    only for a compromised key, which uses `--force-ca-switch` anyway;
  - finish or roll back a CA rollover before rolling the release back past M4-1: a
    pre-M4-1 manager ignores `LOOM_POOLMGR_CA_BUNDLE` and sends the signer only, and a
    pre-M4-1 `loom-deploy` drops the `pod_ca` record;
  - m3-d's overhead probe trusts `/certs/ca.crt`, the signer only (`deploy.py:931-941`):
    do not run it mid-rollover.
- M3 spec: §5.2 secrets row; §6.6 and §6.12 (`--force-ca-switch`, the CA refusals,
  `release.json`'s `pod_ca`); §7 steps; "Rollover outage" kept and marked "superseded by
  M4-1 (`docs/m4-1-ca-rollover-spec.md`)"; "M4 prerequisite" marked done; §6.13's "step 5"
  reference; §14 cost; B20.
- **B20** new wording: runbook executed once on the box under load; no request fails for a
  trust reason: none of `CERTIFICATE_VERIFY_FAILED`, `TLSV1_ALERT_UNKNOWN_CA`,
  `PEER_DID_NOT_RETURN_A_CERTIFICATE` or `certificate required` in the gateway's
  `upstream attempt failed` lines or the manager container's proxy `TLS handshake with ...
  failed` lines; failures in the windows after each of the three manager recreates (mock
  pods die with the manager, `runbook-pod-ca.md:169-172`) are recorded with their step and
  cause.
- `docs/phase1-m3-acceptance.md`: known gap at ~101-106 closed by M4-1; B20 row reworded.
- Plan: §13 row M4-1 "Done (date): `docs/m4-1-ca-rollover-spec.md`; no trust failures,
  three manager-restart gaps"; 468-469; P3 row tail.
- `docs/security.md:324-326`, `docs/runbook-platform.md:109-110` and its `apply` options
  (`--force-ca-switch`), `services/poolmgr/README.md` settings and command rows.

## Non-goals

- **The restart gap of any manager deploy** (see "Decision for the user"). A recreated
  manager publishes no routable replica until adoption has re-keyed each pod
  (`manager.py`, `_adopt_all`; M2 spec §5): models answer 503 `model_unavailable` for that
  time (seconds per pod, pods in parallel). This is true of every release deploy. What
  the 503s say (2026-12-06, after PR #82's review; contracts §10 "Restart gap"): while the
  old manager is gone the hash it left still routes to the running pods; from the new
  manager's first publish until a model's pod is adopted the model is `warming` with
  reason `adopting` and `Retry-After: 15` (8B and 70B alike), and each model is published
  `ready` as soon as its own pod is adopted. Before (release 9cf1e8d and earlier), the
  model said `cold` with its `cold_start_estimate_s`, `Retry-After: 240` for the 8B and
  450 for the 70B, which fails M4 C19's 1-240 s check on the 70B. Adoption took 3.1-3.8 s
  in the 8B's three C19 restarts on 9cf1e8d (2026-12-05); one adoption has 120 s in all,
  and a pod whose adoption fails or runs past that is failed; its model then says `cold`
  with the cold-start estimate, true then. The fix is on no release until an `images`
  build that contains it.
- A gateway recreate for other reasons (a new image, a changed env or Redis CA) is not
  made seamless here.
- No automatic or scheduled rollover; no change to the pod proxy or its pinned bundle.
