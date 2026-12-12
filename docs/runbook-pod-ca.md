# Runbook: the pod CA (rollover, expiry, the gateway's certificate)

Spec: [phase1-m3-spec.md](phase1-m3-spec.md) §7 (alarm P3, and G3 for the gateway's
certificate); the rollover: [m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md).
Contracts: [phase1-contracts.md](phase1-contracts.md) §2, §9.

## What there is

- **The pod CA** (`LOOM_POOLMGR_CA_CERT` / `_KEY` in the manager, secret `pod-ca`): signs
  every pod's server certificate (SAN = the pod id), the manager's client certificate and
  the gateway's client certificate. `loom-deploy secrets init` makes it with 2 years of
  validity. The manager exports `loom_poolmgr_ca_expiry_seconds` and refuses to start
  when the CA has less than `server_cert_renew_before_s` (2 days) left.
- **The trust bundle** (M4-1): `pod-ca`'s certificate plus `pod-ca-next`'s (secret
  `loom/platform/pod-ca-next`, `{"crt": "<PEM>"}`; empty, `{}` or no value, outside a
  rollover). `loom-deploy` renders it as the gateway's `LOOM_POD_CA_CERT` (`pod-ca.crt`)
  and the manager's `LOOM_POOLMGR_CA_BUNDLE` (`ca-bundle.crt`). The manager trusts it for
  pods and sends it as every pod's `ca.crt`, the CAs a pod accepts client certificates
  from. `docker exec "$PM" loom-poolmgr status` names it (`trust bundle: ...`).
- **The gateway's client certificate**: issued by the manager from the CA in use, 7 days,
  into `LOOM_POOLMGR_GATEWAY_CERT_DIR/loom-gateway.pem` (key and certificate in one
  file), at start unless the file holds a current one and then every 24 h. The gateway
  checks that file and the CA bundle every `LOOM_GATEWAY_CERT_CHECK_S` (60 s) and uses a
  changed set for new upstream connections; streams already open finish on theirs.
  It exports `loom_gateway_client_cert_expiry_seconds`.

## Alarms

- **P3** `loom_poolmgr_ca_expiry_seconds` below 30 days. Do the rollover below now: it
  takes an afternoon, the refusal at 2 days takes serving down. With 2 days or less left
  `loom-deploy` refuses step 1 too (the recreated manager would not start): switch at
  once as for a compromised key (below), to a CA `new-ca` made.
  (A manager that refuses to start publishes nothing, so the alarm treats missing data as
  breaching: a P3 in ALARM with the manager down means look at `docker logs "$PM"`
  (`$PM` as in the rollover below) first.)
- **G3** `loom_gateway_client_cert_expiry_seconds` below 2 days: the rotation is broken.
  Check, in this order: the manager is running (H1); its log has no `issuing the gateway's
  client certificate failed` (disk full, the directory not writable); the file in the
  shared volume (`gateway-cert`) is recent and mode 0400, owned by the gateway's uid
  (10001); the gateway's log has no `failed to load; keeping the old TLS context` error.
  Restarting the manager issues a new certificate at once if the file is missing, broken,
  from another CA or has under 6 days left.

## Rollover to a new CA (M4-1: no request fails for a trust reason)

Spec: [m4-1-ca-rollover-spec.md](m4-1-ca-rollover-spec.md). The gateway, the manager and
every pod trust one bundle, `pod-ca`'s certificate plus `pod-ca-next`'s. The rollover is
three deploys (add, switch, drop) with secret puts between them, and **no handshake fails
in any step**: every party trusts both CAs while either is in use. What remains is the gap
of any manager deploy: each of the three applies recreates the manager, and a recreated
manager publishes no replica until adoption has re-keyed its pod, so models answer 503
`model_unavailable` for seconds per pod (pods in parallel), three times. With real pods
those 503s say "starting up" with `Retry-After: 15` (the pool is `warming` with reason
`adopting`; contracts §10 "Restart gap"); on the mock the pods stop with the manager (below),
so there is nothing to adopt and the model is `cold`. No step recreates
the gateway (it reloads the bundle from its file). Roll over at low traffic all the same.

`loom-deploy apply` keeps the order. It records in `release.json` (`pod_ca`) the CAs the
manager was brought up with and refuses (exit 2, nothing changed) a step that skips one, a
switch while `pod-ca-next` is empty, a drop before the gateway's client certificate is from
the new CA, and an `--only` without `poolmgr` while the CA secrets changed. Every apply
prints the bundle (one line per CA: name, sha256 prefix, expiry, `signer` marked), a
`CA rollover in progress` warning while it holds two CAs, and `poolmgr started at <time>`
(the container's `StartedAt`), which the gates below use. `loom-deploy status` prints the
recorded `pod_ca`.

| Step | Secrets after it | Manager signs / trusts | Pods trust / serve | Gateway trusts / client |
|---|---|---|---|---|
| 0 normal | `pod-ca` A, `pod-ca-next` empty | A / A | A / A | A / A |
| 1 add | `pod-ca-next` B | A / A,B | A,B / A | A,B / A |
| 2 switch | `pod-ca-next` A, `pod-ca` B, `poolmgr-client` B | B / A,B | A,B / B | A,B / B (once the manager issued it) |
| 3 drop | `pod-ca-next` empty | B / B | B / B | B / B |

The box runs the manager and the gateway in one compose project; each step's deploy is
`loom-deploy apply --release <the current release's sha>` (`loom-deploy status` shows it).
The manager's container, for the commands below:

```bash
# On the box. The compose project is $LOOM_DEPLOY_PROJECT (default loom); the manager's
# container is found by its compose labels, so no release sha or compose file is needed.
PM=$(docker ps -q -f "label=com.docker.compose.project=${LOOM_DEPLOY_PROJECT:-loom}" \
     -f label=com.docker.compose.service=poolmgr)
GW=$(docker ps -q -f "label=com.docker.compose.project=${LOOM_DEPLOY_PROJECT:-loom}" \
     -f label=com.docker.compose.service=gateway)
```

0. **Make the new CA** on the operator's machine (nothing here needs the box, Postgres or
   Redis):

   ```bash
   uv run loom-poolmgr new-ca --out ./pod-ca-new
   ```

   It writes `ca.crt`, `ca.key` and the manager's client certificate from it
   (`loom-poolmgr.crt`, `loom-poolmgr.key`, valid as long as the CA), keys mode 0600, and
   refuses to overwrite an existing CA. The CA is named `Loom pod CA <YYYY-MM-DD>` (UTC),
   so `status` and `apply` tell it from the old one. Check `openssl x509 -in
   pod-ca-new/ca.crt -noout -subject -dates`.

   Note the current version id of `loom/platform/pod-ca`, `loom/platform/poolmgr-client`
   and `loom/platform/pod-ca-next` (`aws secretsmanager list-secret-version-ids --region
   us-east-1 --secret-id <id>`: the one with stage `AWSCURRENT`; `pod-ca-next` may have
   none). They are the way back. Each value below is a JSON object built with `jq` and put
   with the same `put-secret-value` pattern as `aws-setup.md` step 8. On native Windows (no
   `jq`; `aws.exe` cannot read `file:///dev/stdin`) run the laptop puts from WSL
   (runbook-platform.md §4, "Operator on Windows").

1. **Add: trust the new CA beside the old one.** Put `pod-ca-next` = the new CA's
   certificate (never its key), then deploy:

   ```bash
   jq -n --rawfile crt pod-ca-new/ca.crt '{crt: $crt}' \
     | aws secretsmanager put-secret-value --region us-east-1 \
       --secret-id loom/platform/pod-ca-next --secret-string file:///dev/stdin
   ```

   `apply` renders the bundle {old, new} for the gateway (`pod-ca.crt`, reloaded within
   `LOOM_GATEWAY_CERT_CHECK_S`, 60 s) and the manager (`ca-bundle.crt`), and recreates
   the manager, whose adoption re-keys every pod with the bundle as its `ca.crt`. Pods
   still serve certificates from the old CA. **Gate**: `apply` exited 0; `docker exec "$PM"
   loom-poolmgr status` shows `trust bundle: 2 CAs, rollover in progress` and, under each
   ready pod, `issued <time>Z` after the `poolmgr started at` time the apply printed (not
   after the apply started: the old manager keeps issuing until it is recreated); the
   manager's log has no `adopting pod ... failed`; `docker logs "$GW"` has `reloaded the
   client certificate and pod CA bundle` after the apply's render. The step-2 apply checks
   the timing part itself: it refuses until the gateway's `pod-ca.crt` holds the new CA
   and is older than 2 x `LOOM_GATEWAY_CERT_CHECK_S` (120 s).

2. **Switch: sign with the new CA.** Put three secrets, in this order. (a) reads `pod-ca`,
   which only the instance role may read (each secret's policy denies `GetSecretValue` to
   every other principal), so it runs on the box as root: in an interactive session
   (`aws ssm start-session --region us-east-1 --target <instance id>`, then `sudo -i`), or
   as a Run Command (`AWS-RunShellScript` runs as root; B20 ran it so, 2026-12-02);
   (b) and (c) are puts, from the machine that holds `pod-ca-new`:

   ```bash
   # (a) on the box, as root: pod-ca-next = the current (old) pod-ca's certificate, never its key
   python3.12 -S - <<'EOF'
   import json, subprocess
   def aws(*a, **k):
       return subprocess.run(["aws", "secretsmanager", *a, "--region", "us-east-1"],
                             check=True, text=True, **k)
   cur = json.loads(aws("get-secret-value", "--secret-id", "loom/platform/pod-ca",
                        "--query", "SecretString", "--output", "text",
                        stdout=subprocess.PIPE).stdout)
   aws("put-secret-value", "--secret-id", "loom/platform/pod-ca-next",
       "--secret-string", "file:///dev/stdin", input=json.dumps({"crt": cur["crt"]}))
   EOF
   # (b) on your machine: pod-ca = the new CA
   jq -n --rawfile crt pod-ca-new/ca.crt --rawfile key pod-ca-new/ca.key '{crt: $crt, key: $key}' \
     | aws secretsmanager put-secret-value --region us-east-1 \
       --secret-id loom/platform/pod-ca --secret-string file:///dev/stdin
   # (c) on your machine: poolmgr-client = the client certificate new-ca issued from it
   jq -n --rawfile crt pod-ca-new/loom-poolmgr.crt --rawfile key pod-ca-new/loom-poolmgr.key '{crt: $crt, key: $key}' \
     | aws secretsmanager put-secret-value --region us-east-1 \
       --secret-id loom/platform/poolmgr-client --secret-string file:///dev/stdin
   ```

   Then delete the local directory (the key never stays on a laptop), and deploy. An
   interrupted put is safe: after (a) alone the bundle is the old CA alone, and an apply is
   a trust-safe drop of the new one (back to step 0); after (a) and (b), `apply` refuses
   (`poolmgr-client` is not signed by `pod-ca`). The bundle file does not change (it is
   sorted), so the gateway keeps trusting both CAs. The recreated manager signs with the
   new CA: adoption re-keys every pod from it, and once adoption is done it issues the
   gateway's client certificate from the new CA (the old one is replaced, whatever its
   age), which the gateway loads within 60 s. Pods trust both CAs, so the gateway's old
   client certificate works until then. **Gate**: `apply` exited 0; under every ready pod
   `status` shows `issued <time>Z` after the printed `poolmgr started at` time and
   `(chains to the manager's CA)` (a pod that says `does NOT chain to the manager's CA` or
   `certificate: not read (...)`: `docker exec "$PM" loom-poolmgr rekey`, then look at the
   manager's log for `admin rekey of pod ... failed`); `docker logs "$GW"` has `reloaded
   the client certificate and pod CA bundle` after the time of
   `/var/lib/loom/gateway-cert/loom-gateway.pem` (`stat -c %y`), and
   `loom_gateway_client_cert_expiry_seconds` shows about 7 days.

3. **Drop: trust the new CA alone.** Put `pod-ca-next` = `{}` (a new version: the first
   version of `pod-ca-next` has no predecessor to move back to), then deploy:

   ```bash
   echo '{}' | aws secretsmanager put-secret-value --region us-east-1 \
     --secret-id loom/platform/pod-ca-next --secret-string file:///dev/stdin
   ```

   `apply` refuses until the gateway's client certificate is issued by a CA in the new
   bundle and is older than 2 x `LOOM_GATEWAY_CERT_CHECK_S` (120 s): wait, then apply
   again. The gateway reloads the bundle {new}; every pod serves the new CA already. The
   recreated manager re-keys every pod with {new}. **Gate**: `apply` exited 0 and printed
   one CA (`signer`), no rollover warning; `status` shows `trust bundle: 1 CA`;
   `loom_poolmgr_ca_expiry_seconds` shows the new CA's validity. P3 (returns to OK within
   its next 1-hour period) cannot be checked inside this gate: its period is 3600 s,
   longer than any gate's wait. Check it with a read-only alarm read made at least an hour
   after step 3: P3 `OK`, its alarm history showing the change to `OK` after step 3 if it
   was in ALARM before the rollover (or no state change since before step 1 if it was
   `OK`), and the metric's data points carrying the new CA's validity after step 3's
   manager restart (an example: [phase1-m4-acceptance.md](phase1-m4-acceptance.md), "C19
   in detail"). The rollover is not done until that read is made. The old secret versions
   need no cleanup: Secrets Manager has no per-version delete; the previous version keeps
   `AWSPREVIOUS` until the next put.

Gateway keep-alive connections authenticated with the old CA's client certificate survive
the drop until they close (a pod's proxy keeps open connections on SIGHUP). That matters
only for a compromised key (below).

**Trust scan, every rollover (required from 2026-12-05).** The gates above read `docker
logs` at one moment; this scan covers the whole window, the proxies included. "The
window" runs from the rollover's start (before step 1's put) to the end of the scan after
step 3.

What the gateway logs. Every failed upstream attempt logs one JSON line, `msg` `upstream
attempt failed` (`services/gateway/src/loom_gateway/proxy.py`, `_failed`). Since the
B20 evidence change (`loom_gateway/upstream_error.py`) it holds, besides `error` (the
exception's class, as before, or `status 502`, `bad JSON`, `timeout`):

| Field | What it says |
|---|---|
| `reason` | The exception's message and those of the exceptions it wraps, `Class: message <- ...`, at most 600 characters, with the pod token and raw protocol bytes cut out |
| `tls` | `null` (no TLS error), `verify_failed` (the gateway rejected the pod's certificate), `peer_alert` (the peer ended the handshake with a TLS alert) or `tls_error` (another TLS failure, e.g. the peer hung up mid-handshake) |
| `tls_reason` | OpenSSL's reason code, e.g. `CERTIFICATE_VERIFY_FAILED`, else `null` |
| `trust` | `true` for a trust failure: `verify_failed`, a certificate or CA alert, or one of the four markers below in the reason |
| `probe` | `true` only on the trust probe's line (below), `false` on every pod attempt |

So a certificate the gateway rejects (`ConnectError`, `tls` `verify_failed`) no longer
reads like a refused connection (`ConnectError`, `reason` `... <- ConnectionRefusedError:
...`, `tls` null). A pod that rejects the gateway's client certificate cannot be seen
here: under TLS 1.3 the pod checks it after the gateway's side of the handshake is done,
and the pod's asyncio server closes without sending its alert, so the gateway logs a
reset or an early end, not a trust reason. That case shows only in the pod proxy's log,
which is why both halves are read.

The scan:

- **Gateway half, two searches.** After each step's gate, and once after step 3 (after
  the probe below), both of these over the gateway container's stream
  (`aws logs filter-log-events --log-group-name /loom/platform
  --log-stream-name-prefix <the gateway container's name> --start-time <the window's
  start, in ms>`):
  1. The trust filter, this filter pattern:

     ```
     { $.msg = "upstream attempt failed" && $.trust IS TRUE }
     ```

     Every event it finds must have `"probe":true`; one with `"probe":false` is a trust
     failure.
  2. The raw markers: each of `CERTIFICATE_VERIFY_FAILED`, `TLSV1_ALERT_UNKNOWN_CA`,
     `PEER_DID_NOT_RETURN_A_CERTIFICATE` and `"certificate required"` as the filter
     pattern, over the whole stream (any line: a traceback in `exc`, a cut stream, the
     gateway's `client certificate or pod CA bundle failed to load` line). Every event
     must be the probe's own line (`"probe":true`, the probe's `request_id`); any other
     event is a trust failure.

  Also list, with their step and cause, the events of
  `{ $.msg = "upstream attempt failed" && ($.tls = "peer_alert" || $.tls = "tls_error") }`
  (TLS failures that are not trust failures, e.g. a pod dying mid-handshake in a
  recreate window). A release without the change logs no `trust` field: the trust filter
  finds nothing and the probe below leaves no line, so the scan is invalid, never 0.
- **Manager half.** Each of the four markers as the filter pattern on the manager's
  stream over the window: 0 events. Then each of them once more over the whole log group
  (no stream prefix), printing each event with its stream
  (`--query 'events[].[logStreamName,timestamp,message]'`): every event must be one
  already counted above (the probe's line, or a counted failure), or the M4 driver's own
  C19 result line when it passes every check below. Any other event is a trust failure.

  **The M4 driver's C19 result line.** Inside an M4 session the whole-group search also
  finds a line the driver printed itself. After each item the driver prints one line to
  its stdout, `   <STATUS> (<seconds> s) <the item's numbers as JSON, cut at 2000
  characters>` (`m4_acceptance.run_item`). Its container is `<project>-m4-acceptance`
  (`deploy.m4_container`; `loom-m4-acceptance` on the box), and compose ships its stdout
  to this log group under a stream of that name (`deploy/compose.prod.yml`, `tag:
  "{{.Name}}"`). C19's numbers hold the driver's own counts of the four markers
  (`m4_items_load.trust_counts`: per step, per rescan, and for the gateway), keyed by the
  marker's name, for example `"poolmgr_trust": {"CERTIFICATE_VERIFY_FAILED": 0, ...}`. So
  that line holds the four marker names even when every count is 0: it reports counts,
  it is not a TLS line. Such an event is listed in full in the record and not counted
  only if all six checks hold, each made on the event and on the session's own report
  (the driver's `--json` file, copied off the box, e.g. `m4-8b.json`):
  1. Its stream is exactly `loom-m4-acceptance`: the whole name, not a prefix.
  2. The report holds exactly one `c19` item `it` (zero or two: a trust failure), and
     the event's message is, byte for byte, the line rebuilt from it: in Python,
     `f"   {it['status']} ({it['seconds']} s) " + json.dumps(it['numbers'],
     default=str)[:2000]`.
  3. In `json.dumps(it['numbers'], default=str)`, the whole numbers and not only the
     2000 characters the line shows, every occurrence of each marker is a key with count
     0: `"<marker>": 0` followed directly by `,` or `}` (the marker's count equals that
     pattern's count). A count above 0, or a marker anywhere else (in a `cert` or `error`
     value, in any string), fails this check.
  4. The same on the event's message: every full marker in it is `"<marker>": 0`
     followed directly by `,` or `}`. A marker cut at the line's end, such as
     `"CERTIFICATE_VERIFY_`, does not match the search's filter pattern.
  5. It is the only such event in each marker's search: C19 runs once per session.
  6. The `c19` item's status is `PASS`, and its numbers, read as JSON, hold no key named
     `error` at any depth, whatever its value: not in `baseline_cert`, not in any step's
     `cert` or `poolmgr`, not in any `poolmgr_trust`, not in any rescan's `counts`, and
     nowhere else. And `baseline_cert` and the `cert` of each of steps 1, 2 and 3 each
     hold exactly the five keys the pod-certificate script prints (`issuer`, `serial`,
     `not_before`, `signer`, `trusted`): a `cert` that is missing, `null`, empty, or
     holds any other key fails this check. A C19 line whose status is not `PASS`, or
     whose numbers fail this check, is a trust failure, whatever its markers.

  Every other case is a trust failure, never "listed and not counted": a count above 0
  (the driver then fails C19 itself too); a second event equal to it; an event in that
  stream that fails check 2 (another item's result line, a `note:` line, a traceback, a
  line cut, split or changed on the way); a line that cannot be read in full (cut by the
  tool that printed the search); a search printed without stream names; no report to
  rebuild the line from, or a report with no `c19` item or more than one; a C19 line
  that fails check 6; and the same text in any other stream. Record each such event in
  full: its stream, its timestamp, the whole message, for each marker its count and the
  count of `"<marker>": 0` in the report's C19 numbers, the `c19` item's status, and the
  path of every `error` key in its numbers (none, if none), so a reader can redo checks
  2 to 6.

  Why check 6. The driver can store a real trust error in C19's numbers with its marker
  cut off. When the pod-certificate script fails (`m4_items_load.pod_cert`, run in the
  manager's container), `m4_session.PoolmgrExec._run` keeps only the last 500 characters
  of its stderr (`redact(err)[-500:]`), and `m4_items_load.c19` then keeps only the
  first 200 characters of that message (`[:200]`) as `{"error": ...}` in
  `baseline_cert` or in the step's `cert`. A Python traceback ends with the exception's
  line, which holds the marker, so these two cuts can lose it: the stored string then
  holds no marker, every count stays 0, and checks 3 and 4 pass. A step-1 `cert` error
  also does not fail C19 by itself, because C19's verdict reads the baseline's `cert` and
  those of steps 2 and 3, not step 1's. So check 6, not checks 3 and 4, is what keeps
  such an event a trust failure. Its `PASS` half keeps a C19 line a trust failure when
  the driver itself found a problem that holds no marker, for example a pod proxy
  handshake count above 0 (`proxy_log`), a request that failed with a TLS error type
  outside a restart window (`failures`), or a step that did not run.

  This is at least as strict as the sentence before it on every TLS or trust line. Under
  that sentence every whole-group event that was not the probe's line or a counted
  failure broke the rule, the driver's C19 line included. Now one more kind of event is
  listed and not counted, and only that one: the driver's C19 line from this session's
  single `c19` item, whose status is `PASS`, whose every marker, in the line and in the
  whole report, is a count of 0, whose numbers hold no `error` key, and whose baseline
  and step certificates were each read in full. A gateway, manager or proxy line, a
  traceback or a `note:` line fails check 1 or 2; a trust error in C19's numbers fails
  check 3 if its marker is still there and check 6 if it was cut off. Not measured: no
  session has applied these checks yet, and no tool makes them. Scans made before this
  wording (the 2026-12-10 session's included) stay recorded as they were.
- **Positive control, delivery**: the same window holds the step's gateway line
  `reloaded the client certificate and pod CA bundle` and lines from the recreated
  manager after its `poolmgr started at` time. Without both the scan is invalid (logs
  not delivered yet): repeat it.
- **Positive control, visibility (the trust probe)**: once in the window, after step 3's
  gate, make the gateway send one handshake through its own upstream client (the pods'
  TLS context) to a server whose certificate chains to a CA it does not trust: Caddy,
  whose public certificate is outside the pod CA bundle. On the box, as root (a Run
  Command will do), with `$GW` as above and the API's host name (`api.<domain>`, for
  Jacamar `api.jacamar.dev`):

  ```bash
  docker exec "$GW" sh -c 'printf "%s\n" "$1" > /var/lib/loom-gateway/.trust-probe.tmp &&
    mv /var/lib/loom-gateway/.trust-probe.tmp /var/lib/loom-gateway/trust-probe' _ \
    '{"url": "https://caddy:443/", "server_name": "api.jacamar.dev"}'
  ```

  The gateway picks the file up within a second, deletes it and sends one `GET` (no pod
  token, no header) with that name as the SNI (`loom_gateway/trust_probe.py`). The
  control passes only if the trust filter above finds that line:
  `"probe":true`, `"replica":"trust-probe"`, `"tls":"verify_failed"`,
  `"tls_reason":"CERTIFICATE_VERIFY_FAILED"`. If the gateway logs `trust probe: the
  upstream TLS context accepted the server's certificate` instead, the gateway trusts a
  CA it must not: stop and fail the rollover. A probe line with `trust` false (Caddy
  unreachable, a wrong name) or no line at all makes the scan invalid: fix the cause and
  probe again inside the window. Record the probe's `request_id` and time.

  **Inside an M4 session (C19).** M4's driver reads the gateway's log itself and counts
  the four markers anywhere in it (`m4_items_load.trust_counts`); it cannot tell a probe
  line apart, so a probe during the session would fail C19. Do not probe during the
  session. The driver runs no probe either, so its gateway marker count has no visibility
  control of its own: a 0 there is "not measured", never "0 trust failures", until this
  probe has passed on the same release and the same gateway container, run once after
  the session's driver has finished (after its last gateway log read), with its line
  found by both gateway searches above. Record that probe with the session's C19 (its
  `request_id`, time and release); without it, C19's gateway trust half is not measured.
- **Proxy half, real pods**: read every pod proxy's `TLS handshake with ... failed` lines
  (`/opt/loom/proxy-venv.log` on the pod, over SSH) over the whole window, before any
  termination, teardown included. A pod terminated before its log was read over the
  whole window (a replacement, a teardown, a restart) leaves the proxy half unmeasured
  for it: the rollover's trust check is then partly, not pass.
- **Proxy half, the mock**: see "With the mock backend" below: the archived logs cover
  the whole window.
- A trust-reason line fails the rollover (see "Going back").
- Record the counts and the controls with the rollover's results.

### Going back

- **From step 1 (rollback 1->0)**: put `pod-ca-next` = `{}` and deploy (not a stage move:
  its first version has no predecessor). `apply` waits for the gateway's certificate as in
  step 3 (it is from the old CA already).
- **From step 2 (rollback 2->1)**: move `AWSCURRENT` back to the version noted in step 0
  on `pod-ca` and `poolmgr-client`, and to the version that step 1 put on `pod-ca-next`
  (it holds the new CA), then deploy. The manager signs with the old CA again and reissues
  the gateway's certificate from it; every party still trusts both. Then step 1's way
  back if wanted.

  ```bash
  aws secretsmanager update-secret-version-stage --region us-east-1 \
    --secret-id loom/platform/pod-ca --version-stage AWSCURRENT \
    --move-to-version-id <the version id to go back to> \
    --remove-from-version-id <the current version id>
  ```

  Move back only a secret whose put succeeded (its `AWSCURRENT` is no longer the noted
  id). Do not try to delete a version.
- **After step 3** going back is a new rollover (the old CA is the "new" one).
- **After a reboot mid-rollover**: a reboot empties `/run/loom`, and the recovery is a
  same-release apply (`docs/runbook-platform.md` section 7). Apply with the secrets of the
  step you last finished; if you have already put the next step's secrets, that apply
  is that step. Without a rendered gateway file the switch guard relies on the recorded
  bundle alone (the gateway loads the new render's bundle when it starts), and says so.
- **After a failed apply**: an apply that brought the manager up and then failed (a later
  service's health timed out) leaves `release.json` at the step before, while the manager
  may already run the new step. The apply-in-progress marker
  (`/var/lib/loom/apply-in-progress.json`, `pod_ca_pending`) records it, and the next apply
  must be legal from the recorded step and from each pending one: retry the step, or roll
  it back one step. A jump further back (a failed step 2, then step 0) is refused. An
  apply that failed earlier (pull, migrate) has already rendered the new files, and Docker
  restarts a crashed manager on them, so they count as a step that may be running too:
  retry the step or roll it back one step, as above. The retry still recreates the
  manager whenever the CA secrets differ from what any manager since the record may have
  been started with, so check the new `poolmgr started at` line as usual. Not covered:
  two applies in a row that both fail before the marker (at pull or migrate). Only the
  second one's files stay on disk, so a manager that Docker restarted between them, on
  the first one's files, is invisible to the guards (spec, "Rendered but not recorded").
  After two failed applies in a row, compare the poolmgr's start time
  (`sudo docker inspect -f '{{.State.StartedAt}}' $(sudo docker ps -q --filter
  label=com.docker.compose.service=poolmgr)`) with both apply times. If it restarted in
  between, finish or roll back the first apply's step before stepping back further.

`loom-deploy` refuses any other order (a skip from 0 to 2 or 1 to 3, a switch with
`pod-ca-next` empty, a drop too early) and says which step comes first. It also refuses
an apply that brings the manager up while `pod-ca` has 2 days or less left (the manager
would refuse to start); an expired CA in `pod-ca-next` is only a warning.

### A compromised CA key

Put the new CA into `pod-ca` and `poolmgr-client` as in step 2 (b) and (c), `pod-ca-next`
= `{}`, and deploy with `loom-deploy apply --release <sha> --force-ca-switch`: it lifts the
switch and drop guards (never the PEM, CA or pairing checks). The old CA is trusted by
nobody at once, so this is the M3-style outage: requests fail from that deploy until the
manager has re-keyed every pod and the gateway has loaded its new client certificate,
minutes, longer with more pods. Close the gateway's old keep-alive connections by
restarting it (`docker restart "$GW"`) once its new certificate is loaded.

### Before a release rollback

Finish or roll back a CA rollover before rolling the release back past M4-1: a manager
from before M4-1 ignores `LOOM_POOLMGR_CA_BUNDLE` and sends pods the signer alone, and a
`loom-deploy` from before M4-1 drops the `pod_ca` record (the next M4-1 apply falls back to
the rendered `ca.crt`).

## With the mock backend (the M3 box)

The whole runbook runs on the box with the mock pods (`provider: local`,
`LOOM_POOLMGR_MOCK_BACKEND=true`): the local pods' proxies take their certificates the
same way (written as files instead of over SSH), `rekey` reaches them, and `status` reads
their certificates over mTLS from inside the manager's container. Run it once with a
load going (acceptance B20): no request may fail for a trust reason (no trust failure in
the gateway's `upstream attempt failed` lines and none of `CERTIFICATE_VERIFY_FAILED`,
`TLSV1_ALERT_UNKNOWN_CA`, `PEER_DID_NOT_RETURN_A_CERTIFICATE` or `certificate required`
in the pods' proxy `TLS handshake with ... failed` lines), both read over the whole
window as below. Record the failures in the windows after each of the three manager
recreates with their step and cause.

With the mock backend the manager's local pods die when the manager is recreated, so no
old pod is ever re-keyed there: each step's window comes from the manager recreate plus
the pods' cold start (new pods get their certificates and the bundle when they are
created), not from adoption. Adoption keeping trust is shown by the test
`test_poolmgr_m4_1_rollover.py` and, with real pods, in M4.

What a recreate looks like on the mock (B20, 2026-12-02, release 7b07406, about 40
requests a minute per model):

- The old pods go with the old manager: requests in flight and the next ones get 502
  (the gateway's `upstream attempt failed` lines: 251 `ConnectError` and 1 `ReadError`,
  one per client 502), for 5-6 s per apply (23:17:47-23:17:53, 23:21:24-23:21:29,
  23:24:31-23:24:37 UTC).
- Then 503 `model_unavailable` ("starting up") until the new pods are ready, about 24 s
  on the mock (`status`'s `retry after 225 s` / `435 s` are the real-GPU estimates).
- 429s can follow: the gateway reserves before the pool check
  (`services/gateway/src/loom_gateway/app.py:431-443`) and a 503 keeps its rpm token
  spent (`services/platform_common/src/loom_platform/limiter.py:194-199`), so the fast
  503s use up the key's requests per minute. None of these is a trust failure.

**Where the proxies' logs are.** The proxies' handshake lines are never in CloudWatch.
A running pod's log is `/var/lib/loom/poolmgr/pods/<pod id>/proxy.log` on the box (the
manager's state directory, `deploy/compose.prod.yml`). A recreate terminates every pod
(on SIGTERM the manager stops, and its shutdown calls `LocalServing.aclose()`,
`services/poolmgr/src/loom_poolmgr/cli.py`), and terminating a pod deletes its directory.
Before it does, the manager (from the B20 evidence change on) stops the proxy, appends
its own last line, `<time> INFO loom_poolmgr.local pod <id> (<name>): proxy exit code
<n>; proxy stopped; log archived by the manager`, and moves the file to
`/var/lib/loom/poolmgr/pod-logs/<UTC time>Z-<pod id>-proxy.log`, a host directory that
outlives the container (`services/poolmgr/src/loom_poolmgr/local.py`). It keeps the
newest 200 files within 256 MiB: read them the same day. A log it could not move keeps
its pod directory, and the manager logs `proxy.log not archived`. Both directories are
mode 0700: read them as root (a Run Command will do). The proxies' line times are the
container's clock, UTC.

The shutdown has to finish before Docker kills the manager. The poolmgr service has
`stop_grace_period: 60s` (`deploy/compose.prod.yml`; Docker's default is 10 s): on
SIGTERM, `manager.stop()` waits up to 10 s, then `aclose` stops every pod at once (SIGTERM
to each proxy and engine, 5 s, then SIGKILL) and archives each log. If the manager is
still killed first, the pods it had not archived keep their directories; the next manager,
once it holds its lock, archives each such `proxy.log` with a different last line,
`<time> INFO loom_poolmgr.local pod <id>: found at the manager's start; the manager did
not stop this proxy`. That file is kept, but not known to be complete (the proxy died with
the container; nothing shows its last line was written).

On a release before that change the logs are deleted with their pods: the proxy half of
a rollover there is partly (the lines written between the last read and each recreate
are lost; B20 of 2026-12-02 is partly for this reason, `docs/phase1-m3-acceptance.md`).

**B20, how the next run reads both halves.** Run it on a release that has the B20
evidence change in both the gateway and the manager (`loom-deploy status` names the
release; its `images` build needs the user's yes). Then, besides the steps and gates
above:

1. At the baseline gate, note the window's start (UTC, in ms for CloudWatch) and the pod
   ids alive then (`ls /var/lib/loom/poolmgr/pods`), and that
   `/var/lib/loom/poolmgr/pod-logs` exists or is empty of files from the window.
2. After each step's gate: the gateway half's two searches over the gateway's stream,
   the trust filter (`{ $.msg = "upstream attempt failed" && $.trust IS TRUE }`) and each
   of the four raw markers, then the manager's markers and the whole log group's, over
   the window, as in "Trust scan, every rollover". Nothing needs to be copied from the
   pods before the next apply: the archive keeps what a recreate removes. The scan is
   valid only with its delivery control (the user's yes, 2026-12-07): a gateway reload
   line after the step's apply start, and gateway `request` lines and the new manager's
   pod lines after the step's `poolmgr started at`; without it, wait and scan again.
3. After step 3's gate:
   - **Gateway control**: the trust probe ("Trust scan, every rollover"). The trust
     filter must then find exactly the probe's line(s) (`"probe":true`), with
     `"tls":"verify_failed"`, and the raw marker `CERTIFICATE_VERIFY_FAILED` must find
     that same line (same `request_id`); any other event of either search is a trust
     failure.
   - **Proxy visibility control**: one handshake without a client certificate against
     each running proxy, from inside the manager's container, with the manager's own
     compose address as the source (the address `poolmgr` resolves to, the container's
     address on the compose network; 10.214.0.5 on 2026-12-08). Not loopback: in serving
     mode m3 each mock proxy admits only the compose subnet `10.214.0.0/24` and refuses
     127.0.0.1 before TLS (`refused connection from 127.0.0.1`), so a probe from loopback
     never gives the control's line. The probe stops as invalid unless `poolmgr`
     resolves to one of the container's own addresses. The client sends no data (unread
     bytes at the proxy's close would make it a reset race):

     ```bash
     docker exec -i "$PM" python3 - <<'EOF'
     import pathlib, socket, ssl
     src = socket.gethostbyname("poolmgr")  # the manager's compose address
     own = sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]))
     print(f"'poolmgr' resolves to {src}; its network address(es): {', '.join(own)}")
     if src not in own:  # not this container's address: the probe would be invalid
         raise SystemExit("probe invalid: 'poolmgr' is not this container's address")
     for d in pathlib.Path("/proc").iterdir():
         try:
             args = (d / "cmdline").read_bytes().split(b"\0")
         except OSError:
             continue
         if b"loom_podproxy.proxy" not in args or b"--port" not in args:
             continue
         port = int(args[args.index(b"--port") + 1])
         ctx = ssl.create_default_context()
         ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
         try:
             with ctx.wrap_socket(socket.create_connection((src, port), timeout=5)) as s:
                 s.recv(1)
         except OSError:
             pass
         print("probed", port, "from", src)
     EOF
     ```

     Each running proxy's log must then hold one new `TLS handshake with <source>
     failed` line naming `PEER_DID_NOT_RETURN_A_CERTIFICATE`, found by the same marker
     search as below, and no `refused connection from <source>` line. Those lines (the
     probe's source address, within 60 s of the probe's start, at most one per proxy per
     probe run) are the control; record them apart. The manager's health checks and
     `loom-poolmgr status` come from the same address but always present the manager's
     client certificate, so they never give `PEER_DID_NOT_RETURN_A_CERTIFICATE`; a
     handshake failure of theirs is a failure.
4. At the end (after the load stopped and the controls), read every proxy log of the
   window: each `pod-logs/*-proxy.log` whose name time is after the window's start, and
   each `pods/*/proxy.log` still there. Count, in lines timed inside the window, `TLS
   handshake with ... failed` and each of the four markers. Every such line but the
   proxy controls is a failure.
5. Completeness, the proxy half's positive control:
   - The pods of the window are those alive at its start (step 1) plus every `local pod
     <id> (<name>) created` line in the manager's CloudWatch stream over the window. Each
     must have exactly one log: an archived file, or a live one if it still runs.
   - Each archived file holds its proxy's start line (`listening on ...`) and ends with
     the manager's line `proxy stopped; log archived by the manager` naming its pod id,
     written after the proxy exited: so every line the proxy wrote is in the file.
   - Each live file holds its start line and the proxy visibility control's line, read
     after the window's end.
   - No `proxy.log not archived` line in the manager's stream (a pod directory left by
     one is read as a live file).
   - No file ends with `found at the manager's start; the manager did not stop this
     proxy`: such a file (a manager killed before its shutdown finished) is kept and its
     lines are counted in step 4, but it is not complete.
   - With the mock backend every archived pod log is a local pod's. The archive also
     holds, from M4's decision D2 (2026-12-09) on, copies of a RunPod pod's files taken
     over SSH while the pod ran (`<time>Z-<pod id>-m4-c9-proxy.log`, `-m4-c12-...`, and
     the manager's before a termination, each ending with `... log fetched over SSH ...
     not known to be complete`), and `-engine.log` files beside the proxy logs. Those are
     not this step's logs: count their lines in step 4 when their time is in the window,
     but never count one as a pod's one complete log here.
   A pod without its log, a file without its start line or the manager's last line
   (`proxy stopped; log archived by the manager`), or a missing control makes the proxy
   half not measured: B20 is then partly, never pass.
6. Record per step and in all: the gateway's trust-filter counts (probe lines apart),
   the other TLS failures with step and cause, the manager's marker counts, each pod's
   log (file name, start line time, last line time) and its counts, and both controls.

m3-d's overhead probe (`loom-m3-acceptance`) trusts `/certs/ca.crt`, the signer alone: do
not run it mid-rollover.

## Notes

- `loom-poolmgr issue-ca` stays dev-only (it also writes the gateway's certificate with a
  30-day lifetime for compose); `new-ca` is the production command.
- The manager's own client certificate (secret `poolmgr-client`) is not rotated by the
  manager: `new-ca` makes it as long-lived as the CA. A rollover replaces it with the CA.
- A gateway client certificate or CA file that cannot be read, or that is not a valid PEM,
  never replaces the working one: the gateway logs an error and keeps its context. Fix the
  file and the next check (at most a minute) picks it up.
