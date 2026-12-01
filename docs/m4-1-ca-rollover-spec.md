# M4-1: zero-downtime pod CA rollover

Plan `phase1-runpod-plan.md` §13 row M4-1; M3 spec §7 ("Rollover outage", "M4
prerequisite"). Status: spec, 2026-11-30.

## Goal

Rolling the pod CA over makes no request fail for a trust reason. In M3 a pod trusts only
the CA that signed it (`manager.py:1463` sends `pki.ca.cert_pem()` as the pod's `ca.crt`)
and `loom-deploy` renders the gateway's `LOOM_POD_CA_CERT` from `pod-ca` alone
(`deploy.py:930`), so the switch breaks mTLS until every pod is re-keyed. M4-1 gives the
gateway, the manager and every pod one trust bundle, `pod-ca` + `pod-ca-next`.

What does not change: the pod proxy (it already loads a multi-CA `--client-ca` and reloads
it on SIGHUP, `proxy.py:139-148`, `536-549`; the pinned bundle in
`config/serving-artifacts.lock` stays as it is), and the gateway (it already trusts a
bundle and re-reads it every `LOOM_GATEWAY_CERT_CHECK_S`, `routing.py:135-176`).

## The new setting

- **Secret `loom/platform/pod-ca-next`**, JSON `{"crt": "<PEM, one or more CA
  certificates>"}`: the CA(s) trusted beside `pod-ca`'s during a rollover. It holds the
  new CA before the switch and the old CA after it. Empty (no `AWSCURRENT` version, `{}`,
  or a blank `crt`) in normal operation. `secrets init` does not generate it.
- **The bundle** = `pod-ca.crt` plus `pod-ca-next.crt`, de-duplicated by DER, sorted by
  sha256(DER), each certificate re-encoded as PEM. Sorting makes the switch step (A,B
  becomes B,A) leave the file byte-identical, so the gateway is not recreated by it.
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
  `pki.BACKDATE`), the gate that a pod was re-keyed after a step's deploy.
- **`new-ca`** names the CA `Loom pod CA <YYYY-MM-DD>` so `status` tells the CAs apart.
  Same-name CAs (a `secrets init` CA and a `new-ca` CA) must still work (test T5).

## Rollover sequence (A old, B new)

Each row is the state once the step's deploy has finished. "gw" is the gateway, "pm" the
pool manager. Every deploy goes gateway first (P4).

| Step | Secrets | gw trusts | gw client cert | pm signs / trusts / client cert | pods trust | pod server certs |
|---|---|---|---|---|---|---|
| 0 normal | pod-ca A, next empty | A | A | A / A / A | A | A |
| 1 add | next = B; apply | A,B | A | A / A,B / A | A,B (adoption re-key) | A |
| 2 switch | pod-ca B, poolmgr-client B, next = A; apply | A,B (file unchanged) | A, then B (pm issues it at start; gw loads it within 60 s) | B / A,B / B | A,B | A, then B as adoption re-keys |
| 3 drop | next empty; apply | B | B | B / B / B | B | B |

Why no request fails for trust:
- Step 1: the gateway gets {A,B} first; pods still serve A. Pods re-keyed with {A,B} still
  accept the gateway's and the manager's A client certificates.
- Step 2: every party trusts {A,B} for the whole step (gate of step 1), so any mix of A
  and B server and client certificates verifies, in either direction.
- Step 3: the gateway drops A first, but every pod serves B and the gateway's client
  certificate is B (gate of step 2). Pods re-keyed with {B} see only B clients.

Gates (runbook):
- After step 1: `status` shows every ready pod `issued` after the apply started and no pod
  failed adoption; the gateway restarted or logged `reloaded ... pod CA bundle`.
- After step 2: every pod `chains to the manager's CA` and is issued after the apply;
  `loom_gateway_client_cert_expiry_seconds` is about 7 days and the cert file is newer
  than the apply (existing runbook steps 4 and 5).

Rollback: before step 3 it is a stage move plus apply, and trust-safe (the bundle still
holds both CAs). After step 3 going back is a new rollover.

## loom-deploy rules (`services/devstack/src/loom_devstack/deploy.py`, stdlib only)

- `read_secrets` (836-850) adds `pod-ca-next`; absent (ResourceNotFound) means empty.
- A pure function builds the bundle from `pod-ca`'s `crt` and `pod-ca-next`. Refuse, with a
  `DeployError` that names the secret and never the value:
  - text outside `-----BEGIN CERTIFICATE-----` blocks (e.g. a pasted private key), bad
    base64 (`ssl.PEM_cert_to_DER_cert`);
  - `pod-ca-next` with any key other than `crt`;
  - `pod-ca`'s `crt` holding more or fewer than one certificate;
  - a certificate that is not a CA: load all into
    `ssl.SSLContext(PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=...)` (in memory,
    nothing on argv or disk); `cert_store_stats()["x509_ca"]` must equal the distinct
    count. Expired CAs (`get_ca_certs()` `notAfter`) print a warning.
- Refusals happen before any file is written or any compose command runs.
- Rendering: gateway `pod-ca.crt` = bundle (name kept); poolmgr `ca.crt` stays the signer
  (`bootstrap_gateway_cert` uses it, 1036-1038), new poolmgr `ca-bundle.crt` = bundle;
  `deploy/compose.prod.yml` poolmgr gets `LOOM_POOLMGR_CA_BUNDLE:
  /run/loom/secrets/poolmgr/ca-bundle.crt`.
- **Switch guard**: when `pod-ca`'s certificate differs from the deployed poolmgr `ca.crt`
  and the deployed gateway `pod-ca.crt` does not already hold it, refuse ("put the new CA
  in pod-ca-next and apply first"). `--force-ca-switch` overrides it (compromised key:
  the M3-style outage, documented in the runbook). A first deploy has no files and passes.
- The first apply after M4-1 rewrites the gateway file in the normalised form once.

## Terraform (`infra/aws/platform`)

- `secrets.tf:7-18`: add `"pod-ca-next" = "crt: CA certificate(s) trusted beside
  pod-ca's during a rollover (empty otherwise)"`. The for_each policy gives its read to
  the instance role only. `iam.tf:56-64` already allows `GetSecretValue` on
  `loom/platform/*`; no IAM edit.
- Wording: README.md:16 and `.github/terraform/trivyignore.yaml:59` ten become eleven;
  M3 spec §14 Secrets Manager 12 secrets $4.80 becomes 13, $5.20 (+$0.40 a month).

## Contract changes (`docs/phase1-contracts.md`)

§2 `LOOM_POD_CA_CERT` (rendered from `pod-ca` + `pod-ca-next` on the box) and a new
`LOOM_POOLMGR_CA_BUNDLE` row; §9 CA-bundle text, "a client certificate chaining to a CA in
the pod's client-trust bundle", and `ca.crt` as that bundle. `loom_platform` holds no PKI
code or types for this interface, so nothing changes there; the enforcing test is
`test_poolmgr_contracts_doc.py` (every `PoolmgrSettings` field is in the doc).

## Tests (written first; "fails today" = fails on main at 9a9828a)

- **T1** `services/poolmgr/tests/test_poolmgr_m4_1_pki_bundle.py`: `Pki.load` with a
  bundle {A,B}; refusals (empty, junk, key block, non-CA, signer missing); no bundle gives
  the signer alone; `client_ssl_context` verifies servers from A and from B. Fails today.
- **T2** `services/poolmgr/tests/test_poolmgr_m4_1_settings.py`: `LOOM_POOLMGR_CA_BUNDLE`
  parsed, unset is None; the contracts-doc test lists the row. Fails today.
- **T3** `services/poolmgr/tests/test_poolmgr_m4_1_rekey_bundle.py` (POSIX, Postgres,
  Redis): the payload `ca.crt` equals the bundle bytes for bootstrap, renewal, admin
  `rekey` and adoption. Fails today (signer only).
- **T4** `services/poolmgr/tests/test_poolmgr_m4_1_rollover.py` (POSIX, local pods with
  real proxies): steps 0-3 with gateway-style mTLS requests at every step and around each
  manager restart; zero TLS failures; after a switch the manager's health checks pass on a
  pod still serving an A certificate; after the drop a pod refuses an A client
  certificate. Where the kit cannot keep pods across a manager restart, re-key with admin
  `rekey`. Fails today.
- **T5** `services/podproxy/tests/test_podproxy_m4_1_trust_bundle.py`: a proxy with a
  two-CA `--client-ca` (same common name) accepts clients from both; after SIGHUP to a
  one-CA file it refuses the dropped CA and keeps open connections. Passes today; pins the
  behaviour M4-1 relies on.
- **T6** `services/devstack/tests/test_devstack_m4_1_ca_bundle.py` (pure, runs on Windows):
  absent, `{}` and blank give pod-ca alone; de-duplication; A,B and B,A give identical
  bytes; every refusal above; messages never contain the value. Fails today.
- **T7** `services/devstack/tests/test_devstack_m4_1_render.py` (Box, POSIX): rendered
  gateway `pod-ca.crt` and poolmgr `ca-bundle.crt`; the switch leaves the gateway not
  force-recreated; switch guard and `--force-ca-switch`; a refusal writes nothing; the
  `pod-ca-next` value is in no argv, output, log or temp file. Fails today.
  `devstack_m3_kit.full_store` gets real CA certificates for `pod-ca` and
  `poolmgr-client` (its fake PEMs would fail validation).
- **T8** `services/devstack/tests/test_devstack_m3_deploy_secrets.py`: `pod-ca-next` in
  CONTAINERS, not GENERATED; `secrets init` leaves it empty. Fails today.
- **T9** `services/poolmgr/tests/test_poolmgr_m4_1_status_issued.py`: `status` prints
  `issued`; `new-ca`'s CN carries the date. Fails today.
- **T10** `infra/aws/platform/tests/platform_secrets.tftest.hcl`: `pod-ca-next` in the
  expected list; a run that overrides its ARN and asserts the policy reader is
  `aws_iam_role.instance.arn`, an Allow of `GetSecretValue` in
  `aws_iam_role_policy.instance` whose resource glob matches it, and no Deny on it. CI only
  (local Docker is stopped). Fails today.

Existing docstrings that cite runbook step numbers are updated with the runbook
(`test_poolmgr_m3_gateway_cert.py:10,146`, `test_poolmgr_m3_status_issuer.py:1-3`,
`test_poolmgr_m3_strength.py:18`).

## Docs to update

- `docs/runbook-pod-ca.md`: heading and intro (zero downtime for trust), steps as above
  with gates, rollback, `--force-ca-switch` for a compromised key, the mock section.
- M3 spec: §5.2 secrets row; §7 steps; "Rollover outage" kept and marked "superseded by
  M4-1 (`docs/m4-1-ca-rollover-spec.md`)"; "M4 prerequisite" marked done; §6.13's "step 5"
  reference; §14 cost; B20.
- **B20** new wording: runbook executed once on the box under load; no request fails for a
  trust reason (no certificate-verify or TLS-alert error in the gateway's or manager's
  log); failures in the windows after a manager recreate (mock pods die with the manager,
  `runbook-pod-ca.md:169-172`) are recorded with their step and cause.
- `docs/phase1-m3-acceptance.md`: known gap at ~101-106 closed by M4-1; B20 row reworded.
- Plan: §13 row M4-1 "Done (date): `docs/m4-1-ca-rollover-spec.md`"; 468-469; P3 row tail.
- `docs/security.md:324-326`, `docs/runbook-platform.md:109-110`,
  `services/poolmgr/README.md` settings and command rows.

## Non-goals

- **The restart gap of any manager deploy.** A recreated manager publishes no routable
  replica until adoption has re-keyed each pod (`manager.py:1657-1660`, M2 spec §5), and
  steps 1-3 each recreate it: models answer 503 `model_unavailable` for that time
  (seconds per pod, pods in parallel). This is true of every release deploy, not only the
  rollover. Follow-up for the user: adoption that keeps pods routable, or a hot bundle and
  signer reload so the rollover needs no manager restart.
- A gateway container recreate (any deploy that changes it) is not made seamless here.
- No automatic or scheduled rollover; no change to the pod proxy or its pinned bundle.
