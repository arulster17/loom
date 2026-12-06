# Phase 1 contracts (M1)

Status: M1, 2026-11-01. The interfaces the gateway, billing worker, web app and mock pod
build against. Changing one means changing this document, the shared code in
`services/platform_common` (`loom_platform`) and its tests together.

Wave 1 wrote this document; wave 2 (gateway, billing, web) added interfaces that were
recorded here at the M1 acceptance ([phase1-m1-acceptance.md](phase1-m1-acceptance.md)),
marked *(wave 2)*: playground keys (§5), the `loom:notify` stream (§6, §7), billing's
internal checkout API (§7), the `/v1/completions` default `max_tokens` (§8), the public
`GET /v1/models` shape (§12), the 502 `upstream_lost` timeout and 503
`balance_unavailable` (§11).

M3 ([phase1-m3-spec.md](phase1-m3-spec.md) §11) adds the production deploy on AWS, the
Stripe webhook's response contract, missed deliveries and stuck events, and the pod PKI
rotation, marked *(M3)*; the M3 spec's sections are cited as "M3 §n".

Background: [PLAN.md](PLAN.md) (decisions, the accepted ledger draft) and
[phase1-runpod-plan.md](phase1-runpod-plan.md) (§4 pod security, §7 routing, §8 failure
handling, §13 milestones).

## 1. Layout

| Path | What | Package |
|---|---|---|
| `services/platform_common` | Shared code, schema migrations, Lua scripts, test fixtures | `loom-platform` / `loom_platform` |
| `services/gateway` | Public API (FastAPI + uvloop) | `loom-gateway` / `loom_gateway` |
| `services/billing` | Usage consumer, ledger batches, balance reconcile, Stripe webhooks | `loom-billing` / `loom_billing` |
| `apps/web` | Next.js dashboard, playground, admin (Auth.js, Postgres adapter) | npm |
| `services/podproxy` | The pod proxy: mTLS front of each pod's engine (§9) | `loom-podproxy` / `loom_podproxy` |
| `services/devstack` | Local stack: mock pod launcher, poolsim, dev certificates, load test, M1 and M2 acceptance drivers | `loom-devstack` / `loom_devstack` |
| `services/poolmgr` | The pool manager (M2): creates, bootstraps, health-checks, drains and terminates serving pods, writes the pool hashes (§10); its admin CLI and Prometheus metrics | `loom-poolmgr` / `loom_poolmgr` |
| `bench/` | Benchmark Lab; its mock backend is M1's engine | `loom-bench` |
| `infra/aws/platform` | *(M3)* Terraform for the control plane: VPC, EC2 instance, RDS, Secrets Manager containers (no values), IAM, ECR, S3 lease bucket, DNS and SES, the site parameter `/loom/platform/site`, the serving reaper Lambda (disabled), CloudWatch alarms and their SNS topic, the AWS budget; `terraform test` with mock providers in `tests/` (no credentials) | Terraform |
| `infra/aws/state` | *(M3)* The remote-state bucket of `infra/aws/platform` (bootstrap; its own local state, kept by the user) | Terraform |
| `deploy/` | *(M3)* The production deploy: `compose.prod.yml`, the Caddyfile, the CloudWatch agent config, Prometheus and Grafana config, the box's serving files `serving.m3.yaml` and *(M4)* `serving.m4-8b.yaml`, `serving.m4-70b.yaml` (one per serving mode, `loom-deploy apply --serving`). The deploy tool `loom-deploy` (secrets to files, migrations, ordered rollout) is in `services/devstack` | files |

All Python packages are uv workspace members with their dependencies already locked;
add a dependency only to your own package's `pyproject.toml`. Tests live in
`services/<svc>/tests/` with file names `test_<svc>_*.py` and no `__init__.py` (pytest
imports test modules by base name). Reuse the fixtures:

```python
# services/<svc>/tests/conftest.py
from loom_platform.testing import pg, pg_url, redis_client  # noqa: F401
```

`pg_url` is a fresh, fully migrated database per pytest session; `redis_client` uses db
15. Both skip when `LOOM_TEST_DATABASE_URL` / `LOOM_TEST_REDIS_URL` are unset and the
compose servers are down, and fail when the variable is set. Factories:
`create_user`, `create_org`, `create_api_key`.

## 2. Services, ports, environment

| Service | Port (host) | Notes |
|---|---|---|
| postgres | 5432 | Platform database `loom_platform` (the bench keeps `loom`) |
| redis | 6379 | AOF `everysec`, `maxmemory-policy noeviction` (already in `docker-compose.yml`) |
| migrate | none | One-shot: `loom-migrate --create-database` as the owner `loom`, which also creates or updates the runtime login `loom_app` (§3 "Roles"); others start after it succeeds |
| gateway | 8080 | Public API at `http://localhost:8080/v1`; Prometheus `/metrics` on 9100 |
| billing | 8090 | `POST /stripe/webhook`, `GET /stripe/health` *(M3)*, `POST /internal/checkout-sessions` (§7), `GET /health`; Prometheus `/metrics` on 9101 |
| web | 3000 | Next.js |
| stripe-stub | 12111 | Local Stripe stand-in (`loom-billing stripe-stub`) |
| mailpit | 8025 (UI), 1025 (SMTP) | Catches the web app's magic-link email |
| poolmgr | 9102 (Prometheus) | The pool manager (§10) on its `local` backend: each serving "pod" is the bench mock engine behind `loom-podproxy`, both subprocesses in this container, reached by the gateway at `https://poolmgr:<port>` on the compose network only. Shares the gateway's Redis and Postgres database. Healthy once it holds the single-writer lock and has adopted its pods |
| mock-pod-1, mock-pod-2 | 8443, not published | Profile `poolsim` only (not started by `docker compose up`): M1's fixed mock pods, one per servable model, mTLS pod proxy in front of the mock engine on `127.0.0.1:8000` |
| poolsim | none | Profile `poolsim` only: M1's pool simulator (§10), kept for its own tests and demos. Never together with poolmgr (both write the pool hashes) |
| migrate, devcerts | none | One-shot jobs |

Every published port can be moved with a `LOOM_*_PORT` variable (`docker-compose.yml`).
The compose network has a fixed subnet (`10.213.0.0/24`): the local pods' proxies admit
sources inside it only (`LOOM_POOLMGR_ALLOW_CIDRS`), so a second stack next to the first
needs a compose override with another subnet and that variable changed with it.

**Production** *(M3)*: `deploy/compose.prod.yml` on one EC2 instance (M3 §4, §6.2) runs
`caddy`, `web`, `gateway`, `billing` (`all`), `poolmgr` (provider `local`, the mock
backend, §10), `redis` (TLS and a password), `prometheus`, `grafana`, and `migrate`
(profile `migrate`, run by `loom-deploy` only); no `mailpit`, `stripe-stub`, `devcerts`,
poolsim or mock pods. Postgres is RDS. `LOOM_ENV` is unset (prod), so every service runs
its production checks.

| Host name (`LOOM_DOMAIN`) | Routed by Caddy to | Only |
|---|---|---|
| `<domain>` | `web:3000` | everything |
| `api.<domain>` | `gateway:8080` | `/v1/*`; anything else 404 |
| `hooks.<domain>` | `billing:8090` | `POST /stripe/webhook` and `GET /stripe/health` (the endpoint health check, §7 "Stripe webhook"); anything else 404 |

Only Caddy publishes ports: 80 (redirects to HTTPS and answers ACME) and 443. Billing's
`/internal/*` and `/health`, the gateway's `/health`, and every `/metrics` are never routed.
The metrics ports 9100, 9101 and 9102, Prometheus and Grafana (`3001`) are bound to
`127.0.0.1` only; Grafana is reached with SSM port forwarding.

**Production deploy checks** *(M3)*: `loom-deploy` refuses to render a `LOOM_DATABASE_URL`
or `DATABASE_URL` without `sslmode=verify-full` and the RDS CA file, and refuses an apply
whose site parameter (`/loom/platform/site`) lacks the domain or the product name (M3 §6.4,
§6.11). These checks are the deploy tool's: the services' own start-up checks (the
`LOOM_ENV` row below) are unchanged.

Settings are `LOOM_*` environment variables, read by `loom_platform.settings.PlatformSettings`
(services subclass it). Defaults are the compose values.

| Variable | Default | Used by |
|---|---|---|
| `LOOM_ENV` | unset = `prod`; compose: `dev` | all services: `dev` or `prod` (anything else refuses to start). Outside dev a service refuses to start on a missing secret or a compose dev default: gateway and billing (a `LOOM_REDIS_URL` without a password or not `rediss://`; Redis `maxmemory-policy` other than `noeviction` when `CONFIG GET` is permitted, a warning when it is not), gateway (DB password, `LOOM_SETTLE_SPOOL_PATH`, `LOOM_POD_CA_CERT`, client certificate, `LOOM_CORS_ORIGINS`; and it never uses an `http://` replica), billing (DB password, `LOOM_STRIPE_MODE=stub`, internal token missing or the compose value), web (`AUTH_SECRET` missing or the compose value, `AUTH_URL` missing, internal token missing or the compose value). "DB password" means none, or either compose one (the owner's `loom` or the runtime login's `loom-app-dev`). Every Python service (gateway, billing, pool manager) also checks at start, over its own connection with `LOOM_DATABASE_URL`, that its role (the login, `session_user`, and `current_user`) is not a superuser and owns no table in schema `public` (directly or through a role it is a member of), and refuses otherwise (§3 "Roles"). All problems are listed together in one exit-2 message. Postgres unreachable at start is not a refusal: the service logs one warning line naming Postgres and starts (the gateway answers 503 `service_unavailable` to requests that need Postgres), and runs the role check on its first successful connection. Until that check has passed it does no Postgres work (no pool connection, no `LISTEN`); if it fails, the service prints the problem, stops through its normal shutdown (the gateway drains and settles its open streams as at SIGTERM) and exits 2. Only an outage counts as unreachable (§3 "Roles"): failed authentication (any method), a missing role or database, no `pg_hba.conf` entry or a `pg_hba.conf` rejection exits 2, at start and in the deferred check; every other connection error is retried, with a warning naming it at most once a minute |
| `LOOM_DATABASE_URL` | `postgresql://loom:loom@localhost:5432/loom_platform`; compose: `postgresql://loom_app:loom-app-dev@postgres:5432/loom_platform` for every service, the owner `loom` for `migrate` | all (web: as `DATABASE_URL`). Services connect as the runtime login, `loom-migrate` as the owner (§3 "Roles"). Outside dev a Python service starts while this database is unreachable and checks its role once it connects (`LOOM_ENV` above). *(M3)* Billing merges `keepalives=1 keepalives_idle=10 keepalives_interval=5 keepalives_count=2 tcp_user_timeout=10000` (milliseconds) into its own conninfo with `psycopg.conninfo.make_conninfo` (URL and keyword forms alike), so a connection blackholed by an RDS failover fails in seconds; `loom_platform.db` is unchanged |
| `LOOM_APP_DATABASE_PASSWORD` | unset; compose (`migrate` only): `loom-app-dev` | `loom-migrate`: when set, creates or updates the runtime login with this password (`LOGIN`, member of the group role). Unset: the login is left as it is. `loom-migrate` accepts the compose value; a service whose `LOOM_DATABASE_URL` uses it refuses to start outside dev |
| `LOOM_APP_DATABASE_USER` / `LOOM_APP_DATABASE_GROUP` | `loom_app` / `loom_runtime` | `loom-migrate`: the runtime login's name and its `NOLOGIN` group role's (roles are server-wide: two stacks sharing one Postgres server can use different names). It refuses, before changing anything, a name that is the role it connects as (`current_user` or `session_user`), and a group name that exists as a `LOGIN` role |
| `LOOM_REDIS_URL` | `redis://localhost:6379/0` | gateway, billing, pool manager, poolsim, web (model status fallback; sign-in rate limit) |
| `LOOM_MODELS_YAML` | repo `config/models.yaml` | gateway, billing |
| `LOOM_SERVING_YAML` | repo `config/serving.yaml`; gateway image and compose: that file | gateway (cold-start estimates, §10; a missing file gives every model 300 s, a present but invalid one stops it at start), pool manager (M2). Loaded by `loom_platform.serving.load_serving` |
| `LOOM_USAGE_STREAM` | `loom:usage` | gateway, billing (the pool manager no longer reads it: billing trims each event as soon as it stores it, §10) |
| `LOOM_RECONCILE_DRAIN_WAIT_S` | 2 | billing: how long reconcile waits for the consumer group to consume through the snapshot's last stream id before skipping the `missing_in_postgres` check for that minute (§7 "Reconcile"; `redis_behind` is checked every run) |
| `LOOM_AUTH_CACHE_TTL_S` | 4 | gateway |
| `LOOM_REQUEST_TIMEOUT_S` / `LOOM_RESERVATION_GRACE_S` | 600 / 60 | gateway (reservation TTL = their sum) |
| `LOOM_TIMEOUT_BILL_TOKENS_PER_S` | 10 | gateway: tokens per second per sequence billed for a non-streaming request cut at the timeout (§6 "Shutdown"); 0 bills nothing |
| `LOOM_SETTLE_REPLAY_WINDOW_S` | 3600 | gateway: the `done:` marker lives the reservation TTL plus this; a spooled settle replayed within it is refused as a repeat by the marker (§6 "Settle spool") |
| `LOOM_MAX_BODY_BYTES` | 1048576 | gateway (413 above) |
| `LOOM_MAX_TOKENS_CAP` | 16384 | gateway |
| `LOOM_DEFAULT_KEY_RPM` / `_TPM` / `_CONCURRENCY` | 60 / 200000 / 8 | gateway |
| `LOOM_DEFAULT_ORG_RPM` / `_TPM` / `_CONCURRENCY` | 120 / 400000 / 16 | gateway |
| `LOOM_SIGNUP_PROMO_MICROS` | 5000000 | web (admin approval) |
| `LOOM_CLOUD` / `LOOM_REGION` | `local` / empty | gateway (usage events) |
| `LOOM_GATEWAY_CLIENT_CERT` / `_KEY`, `LOOM_POD_CA_CERT` | none | gateway (mTLS to pods; required outside `LOOM_ENV=dev`). *(M3)* Reloaded: the gateway checks the files every 60 s and uses a changed set for new upstream connections (§9). `LOOM_POD_CA_CERT` may hold several CA certificates (old and new during a rollover; any of them is trusted); *(M4-1)* on the box `loom-deploy` renders it from the secrets `pod-ca` and `pod-ca-next` (the trust bundle, `docs/m4-1-ca-rollover-spec.md`), and a change to it alone does not recreate the gateway. The client certificate and key may be the pool manager's combined file (key and certificate in one PEM, in `LOOM_POOLMGR_GATEWAY_CERT_DIR`) |
| `LOOM_GATEWAY_CERT_CHECK_S` | 60 | *(M3)* gateway: how often (seconds, a positive number) it checks its client certificate file and `LOOM_POD_CA_CERT` for a change and reloads its TLS context for new upstream connections (§9); the checks run before an upstream request and at a metrics scrape, at most this often. Tests use 1 |
| `LOOM_CORS_ORIGINS` | `http://localhost:3000` | gateway |
| `LOOM_REDIS_SOCKET_TIMEOUT_S` / `LOOM_REDIS_CONNECT_TIMEOUT_S` | 2 / 1 | gateway, billing: a frozen or unreachable Redis fails a call within this (gateway: 503 `service_unavailable`, `/ready` 503); billing raises the read timeout to its blocking read + 3 s |
| `LOOM_SETTLE_SPOOL_PATH` | unset: a per-process temp file; image: `/var/lib/loom-gateway/settle-spool.jsonl` (a volume) | gateway: settles Redis refused, replayed until accepted (§6 "Settle spool"); required outside `LOOM_ENV=dev` |
| `LOOM_SHUTDOWN_GRACE_S` | 10 | gateway: on SIGTERM, how long in-flight requests may finish before open streams are cut (§6 "Shutdown") |
| `LOOM_STREAM_BACKLOG_BYTES` | 262144 (256 KiB; at least 4096) | gateway: per stream, the most bytes read from the engine and not yet sent to the client; a stream whose backlog would pass it while the engine is still sending is cut, `client_too_slow` (§9 "Stream reading") |
| `AUTH_SECRET`, `AUTH_URL`, `AUTH_GOOGLE_ID` / `_SECRET`, `EMAIL_SERVER` | none | web (Auth.js); `AUTH_URL` is required outside `LOOM_ENV=dev` |
| `EMAIL_FROM` | *(M3)* no default name (was `Loom <no-reply@loom.local>`); compose: `Loom <login@loom.localhost>` | web: the magic-link sender. Production: `<name> <no-reply@<domain>>`, rendered by `loom-deploy` from the site parameter |
| `LOOM_BRAND_NAME` | unset | *(M3)* web and billing, optional: the product name; unset = no name shown (the web app uses each page's own title and a neutral header; billing's Checkout product is `API credits`). Web reads it on the server at request time (not a `NEXT_PUBLIC_` variable, not at build time); billing names the Checkout line item `<name> credits` |
| `LOOM_DOMAIN` | none | *(M3)* Caddy, production compose only: the domain; the Caddyfile serves `{$LOOM_DOMAIN}`, `api.{$LOOM_DOMAIN}` and `hooks.{$LOOM_DOMAIN}` |
| `LOOM_CADDY_TLS` | none | *(M3)* Caddy, production compose only: the argument of each site's `tls` directive: the ops email on the box (the Let's Encrypt contact), `internal` in the local production stack (A15). Rendered by `loom-deploy` into `env/caddy.env` with `LOOM_DOMAIN`. Optional `LOOM_ACME_CA` (the ACME directory; the first issuance sets Let's Encrypt's staging one, `loom-deploy apply` with `LOOM_DEPLOY_ACME_STAGING=1`) |
| `LOOM_GOOGLE_EMAIL_LINKING` | `true` | web: a Google sign-in may link to an existing user with the same email; Google sign-in always requires `email_verified` |
| `LOOM_ADMIN_EMAILS` | empty | web: dev bootstrap of the first admin (§4); only with `LOOM_ENV=dev`, ignored (with a startup warning) anywhere else |
| `LOOM_SIGNIN_EMAIL_LIMIT` / `LOOM_SIGNIN_IP_LIMIT` / `LOOM_SIGNIN_WINDOW_S` | 5 / 20 / 900 | web: magic-link emails per address and per client IP (right-most `X-Forwarded-For`) per fixed window, counted once per email Auth.js sends (the sign-in form and `POST /api/auth/signin/nodemailer` alike; over the limit nothing is sent); Redis keys `loom:web:signin:{email,ip}:<hmac>:<window>`; fails open when Redis is down |
| `LOOM_INTERNAL_TOKEN` / `LOOM_BILLING_INTERNAL_TOKEN` | compose: one shared dev value | web / billing: bearer token of billing's internal API |
| `LOOM_STRIPE_MODE` | `stripe`; compose: `stub` | billing: real Stripe (test keys required) or the local stub (explicit opt-in, never a fallback) |
| `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` | none | billing in `stripe` mode: the test key and the webhook endpoint's `whsec_` secret, both required; live keys (`sk_live_`, `rk_live_`) are refused. *(M3)* The key is a **restricted** `rk_test_` key with Checkout Sessions write only (billing reads nothing else from Stripe's API) |
| `LOOM_STRIPE_WEBHOOK_DB_TIMEOUT_S` | 5 | *(M3)* billing: the pool wait of each webhook transaction (§7 "Stripe webhook") |
| `LOOM_STRIPE_LOCK_TIMEOUT_MS` / `LOOM_STRIPE_STATEMENT_TIMEOUT_MS` | 3000 / 5000 | *(M3)* billing: `SET LOCAL lock_timeout` / `statement_timeout` inside each Stripe transaction (a delivery, its second transaction, `retry_unapplied`'s attempts, `resolve`) |
| `LOOM_STRIPE_STALE_AFTER_S` | 900 | *(M3)* billing: an event unapplied this long since `received_at` is marked stale, once (§7 "Stripe webhook") |
| `LOOM_STRIPE_STUB_WEBHOOK_SECRET` / `_FILE` | none; compose: `.dev/certs/stripe-stub-webhook.secret` from `loom-devcerts --secret` | billing and stripe-stub in stub mode |
| `LOOM_GATEWAY_URL`, `LOOM_PUBLIC_API_URL`, `LOOM_BILLING_URL` | `http://localhost:8080`, `http://localhost:8080/v1`, `http://localhost:8090` | web: the gateway and billing as the server reaches them; the API base shown to users |
| `LOOM_PLAYGROUND_KEY_SECRET` / `LOOM_PLAYGROUND_KEY_TTL_S` | derived from `AUTH_SECRET` / 3600 | web: playground keys (§5) *(wave 2)* |
| `LOOM_NOTIFY_STREAM` | `loom:notify` | billing: notifications outbox (§7) *(wave 2)* |
| `LOOM_POOLMGR_SERVING_YAML` | unset: `LOOM_SERVING_YAML`, else the repo's `config/serving.yaml`; compose: `/loom-config/serving.yaml` (the committed file, `provider: local`) | pool manager |
| `LOOM_POOLMGR_CA_CERT` / `LOOM_POOLMGR_CA_KEY` | none; compose: the dev CA in `.dev/certs` (`ca.crt`, `ca.key`) | pool manager: the Loom pod CA it issues pod server certificates from (SAN = pod id, `serving.yaml` `server_cert_days`): the signer; the gateway trusts the bundle (`LOOM_POD_CA_CERT`), which holds it. Required outside dev; dev without them: a CA generated in the state directory |
| `LOOM_POOLMGR_CA_BUNDLE` | none (the signing CA alone); box: `/run/loom/secrets/poolmgr/ca-bundle.crt` | *(M4-1)* pool manager: its trust bundle, one or more CA certificates (PEM): the CAs it trusts for pods' server certificates, and what it sends as each pod's `ca.crt` (the pod's client-trust bundle, §9). `loom-deploy` renders it from `pod-ca` plus `pod-ca-next`, the same bundle as the gateway's `LOOM_POD_CA_CERT`. The manager refuses to start when the file is empty, holds anything but CERTIFICATE blocks or a certificate that is not a CA, or lacks the signing CA; an expired CA is a warning. Optional everywhere |
| `LOOM_POOLMGR_CLIENT_CERT` / `LOOM_POOLMGR_CLIENT_KEY` | none; compose: `.dev/certs/loom-poolmgr.{crt,key}` (`loom-devcerts --client loom-poolmgr`) | pool manager: its own client certificate (clientAuth, signed by that CA) for health checks and probes through each pod's proxy. Required with the CA |
| `LOOM_POOLMGR_SSH_KEY` | none (dev: a key generated in the state directory) | pool manager: the private key serving pods authorize (`<key>.pub` next to it). Required outside dev |
| `LOOM_POOLMGR_LEASE_BUCKET` | none (dev: lease records kept in memory) | pool manager: S3 bucket of the pod lease records `serving/leases/<pod id>`. Required outside dev |
| `LOOM_POOLMGR_PROXY_BUNDLE` | none (dev: a placeholder; the local backend installs nothing) | pool manager: the `loom-podproxy` bundle tarball (`loom-podproxy-bundle`), its sha256 checked against `config/serving-artifacts.lock`. Required outside dev |
| `LOOM_POOLMGR_MOCK_BACKEND` | unset (false) | *(M3)* pool manager, outside dev: `true` permits `provider: local` (refused with `runpod`; M4 removes the flag) and `LOOM_POOLMGR_ALLOW_CIDRS` (private RFC 1918 networks only), and does not require the SSH key, lease bucket or proxy bundle (it still requires the CA and the manager's client certificate). Logs a warning at start and exports `loom_poolmgr_mock_backend 1` (§10) |
| `LOOM_POOLMGR_GATEWAY_CERT_DIR` | none | *(M3)* pool manager: the directory (a volume shared read-only with the gateway) where it writes the gateway's client certificate, one PEM file with key and certificate, named `loom-gateway.pem` (§9) |
| `LOOM_POOLMGR_METRICS_PORT` | 9102 (0 = none) | pool manager: Prometheus, served once it holds the lock and has adopted its pods (the image's healthcheck) |
| `LOOM_POOLMGR_STATE_DIR` | dev: a temporary directory; compose: `/var/lib/loom-poolmgr` | pool manager: per-pod known_hosts files (and in dev a generated SSH key and CA; the local backend's pod directories). Required outside dev |
| `LOOM_POOLMGR_LOCAL_COLD_START_S` | 20 | pool manager, `provider: local`: seconds before a local pod reports `RUNNING` (a simulated image pull) |
| `LOOM_POOLMGR_LOCAL_HOST` | `127.0.0.1`; compose: `poolmgr` | pool manager, `provider: local`: the host the local pods' proxies are advertised at in the pool hash (anything but loopback makes them listen on all interfaces) |
| `LOOM_POOLMGR_ALLOW_CIDRS` | empty; compose: the compose subnet | pool manager, `provider: local` only, in dev or *(M3)* with `LOOM_POOLMGR_MOCK_BACKEND=true` outside dev (then private RFC 1918 ranges only); refused otherwise: comma-separated CIDRs added to the local pods' proxy allowlist, which is otherwise `gateway_egress_cidrs` or loopback. Compose keeps it inside the network's fixed `ipam` subnet, never wider |
| `LOOM_POOLMGR_IDLE_STOP_S` | unset (each model's `idle_stop_s` from `serving.yaml`); compose: 600 | pool manager, dev only (refused otherwise): replaces every model's `idle_stop_s`; the committed file's 1800 s is too long for an acceptance run |
| `RUNPOD_API_KEY` | none | pool manager, `provider: runpod`: the **serving** account's key (not the bench's) |
| `LOOM_POOLSIM_REPLICAS` | compose: `<model>=<pod>@https://<pod>:8443,...` | poolsim (§10) |
| `LOOM_POOLSIM_TOKEN_DIR`, `_COLD_START_S`, `_IDLE_STOP_S` | `.dev/certs`, 20, 0 (off) | poolsim (compose profile `poolsim`) |
| `LOOM_DEV_OWNER` | compose: `1000:1000` | `devcerts` (`loom-devcerts --owner`): the host user `.dev/certs` is given to, so the checkout stays readable from the host (the container writes as root, and `ca.key` is 0600). Set it to `$(id -u):$(id -g)` for another first user |
| `LOOM_MOCKPOD_ID`, `LOOM_MOCKPOD_MODELS`, `LOOM_DEV_CERTS` | `mock-pod-1`, `qwen3-8b`, `.dev/certs` | mock pods (compose profile `poolsim`) |
| `LOOM_PODPROXY_ALLOW_IPS` | empty (any source) | pod proxy: allowed source CIDRs (on serving pods the manager uses `--allow-ip-file` instead, §9) |

## 3. Postgres

Migrations are numbered SQL files in `loom_platform/migrations/`, applied in order by
`loom-migrate` (`python -m loom_platform.migrate`), each in one transaction, recorded with
a checksum in `schema_migrations`. Never edit an applied file; add the next number.

Every table of the accepted PLAN.md draft exists as drafted, with these additions:

| Addition | Why |
|---|---|
| Auth.js tables use `uuid` ids (adapter docs use `SERIAL`) | The adapter never supplies an id and returns ids as strings; every platform table references users by uuid. **The web agent must confirm with the adapter version it installs.** |
| `users.role` (`user` / `admin`) | Admin role (§4). |
| `orgs.status` adds `pending_approval` (default) and `rejected`; `approved_at`, `approved_by` | Manual approval of every signup (user decision 2026-10-31). |
| `orgs.rpm_limit`, `tpm_limit`, `concurrency_limit`; `api_keys.concurrency_limit` | Per-org limits and per-key concurrency; NULL = platform default. |
| `usage_events.ledger_transaction_id` | The per-minute usage transaction that debited the event. |
| `usage_events` primary key `(id, created_at)` | A partitioned table's key must hold the partition column. The gateway fixes `created_at` once per request, so `ON CONFLICT (id, created_at) DO NOTHING` de-duplicates redeliveries exactly. |
| `ledger_transactions` is append-only too | It is half of the ledger; corrections are new transactions. |
| `admin_audit_log.actor_user_id` has no foreign key | Deleting a user must not need an UPDATE of the log. |
| `usage_posted_org`, `usage_posted_key` (migration 0008) | Per org / key, the cost of events linked to a ledger transaction, kept by trigger; the usage-total functions read them instead of summing all history |
| `stripe_payments` (migration 0007): PaymentIntent -> session, org, purchase, amount, cumulative refunded and clawed-back micros | Refund and dispute events name the PaymentIntent; this maps them to the org and keeps clawbacks cumulative-safe and capped at the purchase. |
| *(M3)* Migration 0012: unique partial index `ledger_transactions_purchase_external_ref` on `ledger_transactions (external_ref) WHERE kind = 'purchase' AND external_ref IS NOT NULL` | At most one purchase per Checkout Session, in the database (§7 "Stripe webhook", L3). A violation reaches callers as `IdempotencyConflict` like any unique violation; `post_transaction` is unchanged. The migration fails if a database already holds two purchases with the same `external_ref` |
| *(M3)* Migration 0012: `stripe_events` columns `result` (the last outcome, e.g. `credited`, `unapplied`, `resolved_by_admin`), `last_error`, `last_error_at`, `error_count` (default 0), `stale_reported_at`; a partial index for the reopen sweep on `(payload -> 'data' -> 'object' ->> 'payment_intent') WHERE result = 'resolved_by_admin'` | Each event's last outcome and error, and when it was reported stale (§7 "Stripe webhook"). Grants as for the other `stripe_events` columns; no new table |
| *(M3)* `admin_audit_log` action `stripe_event.resolve` | Written by `loom-billing stripe-event resolve` in the resolve's transaction, with the reason in `details`; a resolve posts nothing, ever (§7 "Stripe webhook") |
| `serving_pods`, `serving_spend_alerts` (migration 0010) | The pool manager's pod records (one row per pod, written before RunPod is called; state, placement, `cost_per_hr_micros`, ports, lease, stages; never a token, key or certificate) and the monthly spend alerts sent, once per (month, fraction). See docs/phase1-m2-spec.md §5. |

Invariants enforced in the database:

These hold for the runtime role (§3 "Roles"). The owner, and any superuser, can still
disable, drop or replace the triggers that enforce them, so only migrations run as the
owner and no service does (each checks its role at start outside dev).

- **Zero-sum**: a deferred constraint trigger checks at commit that each transaction's
  entries sum to 0 and that it has at least 2; entries are non-zero.
- **Append-only**: `UPDATE`, `DELETE` and `TRUNCATE` on `ledger_entries`,
  `ledger_transactions` and `admin_audit_log` raise `insufficient_privilege`: the
  runtime role is not granted them, and triggers refuse them for any other role while
  the triggers are enabled.
- **Idempotency**: `ledger_transactions.idempotency_key` is unique.
- **Tenant scope**: `loom_post_transaction` refuses an org account that is not the
  transaction's org.
- Every org gets its `org_credit` ledger account from an insert trigger.

Post only through `loom_post_transaction(kind, idempotency_key, org_id, external_ref,
memo, account_ids uuid[], amounts bigint[]) -> (transaction_id, created)` (Python:
`loom_platform.ledger.post_transaction`). Re-posting a key with the same content returns
the first transaction with `created = false`; other content raises `unique_violation`.

| Kind | org_credit | Counter-account | Idempotency key |
|---|---|---|---|
| purchase | +X | stripe_clearing -X | `stripe:<event id>`; at most one per Checkout Session (unique index, migration 0012) |
| usage | -X | revenue +X | `usage:<org id>:<YYYY-MM-DDTHH:MMZ>` (`ledger.usage_batch_key`) |
| promo | +X | promo_expense -X | `promo:signup:<org id>` |
| refund | -X | stripe_clearing +X | `stripe:<event id>` (`charge.refunded`: the new part of the cumulative `amount_refunded`; `charge.dispute.created`: the disputed amount, once per dispute; at most the purchase in total; the balance may go negative). One that arrives before its purchase is stored unapplied and applied in the purchase's transaction, with these exceptions *(M3)*: each is applied in its own savepoint, and one that fails there is rolled back alone and left to `retry_unapplied` while the purchase commits; a lock wait on the pending rows past `lock_timeout` fails the delivery, which is stored and retried; one an admin resolved before its payment existed is not seen by the purchase and is reopened by `retry_unapplied`'s sweep once the purchase is credited (§7 "Stripe webhook"). The billing worker also re-runs unapplied events every minute (migration 0009 indexes them) |
| adjustment | +/-X | promo_expense (grant) or revenue (correction) | `admin:adjust:<form token>` (the admin page's adjust-credits form; §4). |

Platform accounts have fixed ids: revenue `...0001`, stripe_clearing `...0002`,
promo_expense `...0003` (`loom_platform.ledger`).

Balance functions: `loom_org_balance(org)` (posted ledger balance),
`loom_org_credit_total(org)` (all org_credit entries except usage),
`loom_org_usage_total(org)` and `loom_key_usage_total(key)` (sum of `usage_events.cost_micros`,
posted or not). Since migration 0008 they no longer re-sum all history: posted usage
comes from rollup rows (`usage_posted_org`, `usage_posted_key`, kept by a trigger on
`usage_events` in the batch's own transaction) plus the unposted events through partial
indexes; results are identical. Dashboard balance = `credit_total - usage_total` (or the Redis figure, §6).

`usage_events` is partitioned by month (UTC). Migration 0004 creates last month through
12 months ahead; the billing worker calls `loom_ensure_usage_partitions(current_date, 3)`
at start and daily (as the runtime role; the function runs with the owner's rights, and
the partitions it creates belong to the owner). There is no default partition: an
insert outside every partition fails and the event stays pending in the stream.

NOTIFY channels (delivered on commit):

| Channel | Fires on | Payload | Listener |
|---|---|---|---|
| `loom_auth_changed` | `api_keys` revoked/limits/scopes change; `orgs` status/limits change | `{"kind":"api_key","org_id","key_id","key_hash"}` or `{"kind":"org","org_id","status"}` | gateway: delete `loom:apikey:<key_hash>`; for an org, its keys' entries |
| `loom_credit_changed` | non-usage ledger transaction with an org | `{"org_id","kind"}` | billing: `Limiter.set_credit(org, *ledger.org_credit_state(org))` (total and version) |

Row-level security is not enabled yet: isolation is org-scoped queries plus the
cross-tenant tests M1 requires.

### Roles

Two Postgres roles (migration 0011, plan R8):

- the **owner** runs `loom-migrate` and owns every object (compose: `loom`, the server's
  superuser; *(M3)* on RDS: the master user `loom_owner`, a member of `rds_superuser`, not a
  superuser, used only by `migrate`). Only migrations run as the owner;
- the **runtime** login `loom_app` (`LOOM_APP_DATABASE_USER`), which every service uses
  (gateway, billing, pool manager, web). It is not a superuser, owns nothing, cannot
  create objects in the schema, and holds its privileges only through membership of the
  `NOLOGIN` group role `loom_runtime` (`LOOM_APP_DATABASE_GROUP`).

`loom-migrate` creates the group role if missing before applying any migration (the
Python seam: `loom_platform.migrate.upgrade(url, group_role=...)`) and passes its name to
the migrations in the session setting `loom.runtime_role`; with
`LOOM_APP_DATABASE_PASSWORD` set it then creates or updates the login
(`ensure_app_login(url, login=, group_role=, password=)`). Roles belong to the whole
server: both are safe to run at the same time against many databases (a concurrent
`CREATE ROLE` or membership grant failing with `duplicate_object` or `unique_violation`
means "already exists").

The group role's privileges:

| Objects | Granted |
|---|---|
| `ledger_entries`, `ledger_transactions`, `admin_audit_log` | `SELECT`, `INSERT` only |
| `ledger_accounts`, `org_members`, `serving_spend_alerts` | `SELECT`, `INSERT` |
| `users`, `accounts`, `sessions`, `verification_token` (Auth.js) | `SELECT`, `INSERT`, `UPDATE`, `DELETE` |
| `orgs`, `api_keys`, `auto_recharge`, `usage_events`, `usage_posted_org`, `usage_posted_key`, `stripe_events`, `stripe_payments`, `serving_pods` | `SELECT`, `INSERT`, `UPDATE` |
| every function | `EXECUTE` |
| every sequence | `USAGE` |
| schema `public` | `USAGE` (`CREATE` is revoked from `PUBLIC`) |

`schema_migrations` gets no grant; `usage_events` partitions are reached through their
parent. **A migration that adds a table must grant on it to the group role** (through
`format('... TO %I', current_setting('loom.runtime_role'))`, see 0011); a test checks
that every table has an explicit grant. The one object services create at run time,
the monthly `usage_events` partition, is made by `loom_ensure_usage_partitions`, which
runs with the owner's rights (`SECURITY DEFINER`, `search_path = public, pg_temp`; no
`EXECUTE` for `PUBLIC`).

Outside `LOOM_ENV=dev` a service refuses to start (exit 2) when its own connection's
role is a superuser or owns a table in `public`, or when `LOOM_DATABASE_URL` uses a
compose dev password (§2). When Postgres is unreachable at start, the service starts with
a warning and runs the same check on its first successful connection; it does no work
on any connection before the check has passed, and exits 2 if it fails, through its
normal shutdown (the gateway drains and settles its open streams as at SIGTERM). The
failed check decides the exit code even when something else fails on the way out (an
error during the shutdown, or the gateway's port taken: uvicorn would exit 3); a
gateway whose check has failed by the end of its startup does not bind its port. The
check reads only the system catalogs (`pg_roles`, `pg_class`, `session_user`,
`current_user`, `pg_has_role`), never the schema's own tables or functions.

Only an outage counts as unreachable, not a misconfiguration
(`loom_platform.settings.connection_outage`). A connection error whose message says
`authentication failed` (any method: password, peer, ident, cert, ldap), `does not exist`
(role or database), `no pg_hba.conf entry` or `pg_hba.conf rejects` exits 2, at start
and in the deferred check. Every other connection error is an outage and is retried,
including `not permitted to log in` and `canceling authentication due to timeout`:
refused or timed-out connections, a host name that does not
resolve (in compose a stopped Postgres container looks like this), network unreachable,
a missing socket, any `the database system is ...` state, `too many clients`, a
connection closed unexpectedly, and anything not on the misconfiguration list. While
the deferred check keeps retrying it logs a warning naming Postgres and the error at
most once a minute, so an unexpected case is visible rather than fatal.

`loom-migrate` refuses, and changes nothing, when `LOOM_APP_DATABASE_USER` or
`LOOM_APP_DATABASE_GROUP` is the role it connects as (`current_user` or `session_user`),
or when the group name exists as a `LOGIN` role (it is not altered to `NOLOGIN`). With
`--create-database` it checks the names before creating the database.

## 4. Signups, approval, admins

1. First sign-in (Auth.js `createUser` event): the web app creates an org (`status =
   pending_approval`) and an `org_members` row with role `owner`, in one transaction.
2. A pending org's members can sign in and see an "awaiting approval" page. They cannot
   create keys (the web app refuses), and the gateway refuses any key of a non-active org
   with 403.
3. An admin approves in the admin page: `SELECT loom_approve_org(org_id, admin_user_id,
   LOOM_SIGNUP_PROMO_MICROS)`. In one transaction it checks the caller is an admin and the
   org is pending, sets `active`, posts the $5 `promo` transaction keyed
   `promo:signup:<org id>`, and writes `admin_audit_log` (`org.approve`). The key makes a
   second signup credit for the same org impossible. Rejecting sets `rejected` and is
   audited the same way.

Why the credit waits for approval: the free $5 is the abuse target the approval step
exists to protect, and posting it on approval means a rejected or never-reviewed signup
costs nothing and leaves no ledger entries to unwind.

Admins are `users.role = 'admin'`. Only with `LOOM_ENV=dev` does the web app grant it at
sign-in to emails in `LOOM_ADMIN_EMAILS` (the local bootstrap). Outside dev (any other
`LOOM_ENV`, unset included) the list grants nothing, and the web app logs a warning at
startup if it is set. Nothing revokes the role: admins already granted keep it. Every
grant, suspension, credit adjustment and model disable is an `admin_audit_log` row written
in the same transaction as the change.

The first production admin is granted by hand, in SQL, after that person has signed in
once (so the `users` row exists). In `psql`, connected with a role that may update `users`:

```sql
WITH granted AS (
    UPDATE users SET role = 'admin'
    WHERE email = 'ops@example.com' AND role = 'user'   -- citext: case does not matter
    RETURNING id)
INSERT INTO admin_audit_log (actor_user_id, action, target_type, target_id, details)
SELECT id, 'user.grant_admin', 'user', id::text, '{"via": "sql"}' FROM granted;
```

`INSERT 0 1` means the role was granted and audited; `INSERT 0 0` means no such user, or
already an admin. Later admins are granted the same way (there is no admin page or CLI for
it yet).

Outside dev an admin cannot approve, or adjust the credit of, an org they are a member of
(any `org_members` role): the admin action refuses with a message, and the data layer
refuses again in the write's transaction, with no state change, audit row or ledger
entry. Another admin must do it. In dev it is allowed, because the local flow has the
bootstrap admin approve their own org.

Credit adjustments: the adjust-credits form carries a per-render token (a random UUID in
the hidden field `form_token`), and the ledger idempotency key is `admin:adjust:<token>`.
Posting one rendered form again (a resubmit, or the same form from two tabs) posts one
ledger transaction and one `org.credit_adjust` audit row; the repeat answers with the
same success message and changes nothing. A missing or malformed token is refused, and so
is a token already used for a different org or amount. Each render of the page has a new
token.

Sign-in: the magic-link limit (§2, `LOOM_SIGNIN_*`) is checked inside the Nodemailer
provider's send, so it covers every path Auth.js sends by. Over the limit the app's form
shows "Too many sign-in emails. Try again in a few minutes."; Auth.js's own endpoint
redirects to `/signin?error=AccessDenied`. Every sign-out, through the app's button or
Auth.js's own `POST /api/auth/signout`, revokes the user's playground keys (§5).

## 5. API keys

`loom_sk_<12 base62>_<40 base62>`, 61 characters (`loom_platform.apikeys`). Stored:
`prefix` (first 20 characters, shown in the dashboard) and `key_hash` (SHA-256 of the full
key, 32 bytes). The plaintext is shown once. The web app generates keys with the same
format (crypto-random base62) or calls a shared helper; the gateway only hashes. A
malformed bearer token is a 401 without any lookup.

A key's optional `spend_limit_micros` is more than 0 and at most 10^12 ($1,000,000),
well inside Postgres `bigint` and the exact integer range of the doubles in
`reserve.lua`. The web app refuses a larger one, in the API keys form's action and in the
data layer, with a message naming the bound.

**Playground keys** *(wave 2, web)*. The browser never holds an API key. The playground
posts to the web app's `POST /api/playground/chat` with its session cookie (a cross-site
`Origin` is refused with 403); the handler checks the session and that the org is
`active`, then calls the gateway's `/v1/chat/completions` (always streaming, with
`include_usage`) with the user's playground key and streams the answer back unchanged:

- one key per (org, user): an ordinary `api_keys` row with `scopes = {playground}`, name
  `Playground`, `created_by` = the user. The gateway needs nothing new: limits, credit,
  suspension, revocation and usage apply as to any key; usage shows it as "Playground";
  the API keys page hides it;
- its plaintext is never stored. The secret half is derived on the server:
  `HMAC-SHA256(server secret, "<prefix>:<n>")`, n = 0, 1, ..., bytes below 248 mapped
  mod 62 to base62 until 40 characters, where the server secret is
  `LOOM_PLAYGROUND_KEY_SECRET` or `HMAC-SHA256(AUTH_SECRET, "loom-playground-key-v1")`.
  The database holds only `prefix` and `key_hash`, as for every key, and the server
  rebuilds the plaintext per request;
- rotated after `LOOM_PLAYGROUND_KEY_TTL_S` (default 3600 s, at least 600): a newer key is
  minted and older ones revoked (the revocation reaches the gateway as in §6). Signing out
  (the app's button, or Auth.js's own `POST /api/auth/signout`) revokes the user's
  playground keys at once.

## 6. Redis

One Redis node (no Cluster: scripts derive key names). Never evict, never `FLUSHALL`
without also discarding the stream (both are one state).

| Key | Type | Written by | Meaning |
|---|---|---|---|
| `loom:apikey:<sha256 hex>` | string, JSON | gateway | Auth record (`loom_platform.auth.AuthRecord`) or `{"found":false}`; TTL `LOOM_AUTH_CACHE_TTL_S` |
| `loom:org:<org>:credit` | int | init, billing | `loom_org_credit_total` |
| `loom:org:<org>:credit_v` | int | init, billing | Its version, `loom_org_credit_version` (migration 0006): the org's count of non-usage ledger transactions, read in the same snapshot |
| `loom:org:<org>:usage` | int | init, settle | Cumulative settled cost (all time) |
| `loom:org:<org>:heal_token` | string (a UUID) | init, billing reconcile | Heal token: a random value made by the caller (never by a script), written fresh by every load of the org (`init_org.lua`) and by each `redis_behind` heal, so reconcilers that saw the same drift heal it once and none heals across a reload (§7 "Reconcile"). An org loaded before it existed has none; absent is a value like any other |
| `loom:org:<org>:rsum` | int | reserve, settle | Sum of live reservations |
| `loom:org:<org>:rsv` | hash | reserve, settle | request id -> `<max cost>|<key id>|<tpm estimate>` |
| `loom:org:<org>:rsv:exp` | zset | reserve, settle | request id -> expiry (ms); its size is the org's in-flight count |
| `loom:org:<org>:done:<request>` | string | settle, release | Done marker. Settle writes it for a settled request; release writes it too (`NX`), also for an id that was never reserved or settled, so a reserve that runs later is refused. Kept the reservation TTL + `LOOM_SETTLE_REPLAY_WINDOW_S` (660 + 3600 = 4,260 s by default; was 24 h, ~1.5 GB per 100 req/s under `noeviction`, now ~40 MB) |
| `loom:org:<org>:tb:rpm`, `:tb:tpm` | hash `{t, ts, c}` | reserve, settle | Org token buckets |
| `loom:org:<org>:key:<key>:usage` | int | init, settle | Key's cumulative cost (spend cap) |
| `loom:org:<org>:key:<key>:rsum`, `:inflight` | int | reserve, settle | Key's reservations and in-flight count |
| `loom:org:<org>:key:<key>:tb:rpm`, `:tb:tpm` | hash | reserve, settle | Key token buckets |
| `loom:usage` | stream | settle | Usage events (§7) |
| `loom:notify` | stream | billing reconcile | Notifications outbox (§7) *(wave 2)* |
| `loom:org:<org>:lowbal` | string | billing reconcile | Low-balance notice sent for the current crossing *(wave 2)* |
| `loom:pool:<model>` | hash | pool manager / poolsim | Pool state (§10), with an optional `reason` (from M2) |
| `loom:pool:<model>:last_request` | string (Redis time, ms), no TTL | settle | When a request for the model was last settled (from M2). The pool manager's demand signal for a ready model: a change between two ticks is demand (§10) |
| `loom:pool:<model>:wake` | string, 600 s | gateway, `loom-poolmgr warm` | Start request for a `cold` or (from M2) `unavailable` model; also `PUBLISH loom:pool:wake <model>` (the manager ticks at once) |
| `loom:poolmgr:admin` | list of JSON | `loom-poolmgr drain\|stop\|reset\|local-capacity` | The manager's admin queue: `{"op": "drain", "pod_id"}`, `{"op": "stop"\|"reset", "model"}`, dev only `{"op": "local_capacity", "capacity": "on"\|"off"}`; popped at the start of each tick |
| `loom:poolmgr:reset:<model>` | string (epoch seconds), 2 h | pool manager | When the model's holds were last `reset`: after a restart, `crash_loop` and `price_too_high` are recomputed from the last hour's `serving_pods` rows counting only failures after it |

Use `loom_platform.limiter` (`Limiter`, `org_key`, `api_key_key`) rather than building
names by hand.

### Balance model

```
available = credit - usage - rsum
```

`credit` comes only from Postgres (purchases, promos, refunds, adjustments); `usage` only
from settle; `rsum` from live reservations. Redis is ahead of Postgres by the events still
in the stream, and `usage` already counts them, so `credit` can be overwritten from
Postgres at any time, but only with a total at least as new as the one Redis holds:
every write carries the total's version (`set_credit.lua`, `init_org.lua`), and a
writer whose snapshot predates another's is refused rather than putting back a stale
total. (The ledger is append-only and a snapshot sees a prefix of the commit order, so
the count of an org's non-usage transactions orders its credit totals.) The per-minute usage batch only moves cost from
unposted `usage_events` to posted ledger entries, both of which are already inside
`usage`, so **batching never touches Redis**.

Loading: `reserve` answers `noinit` when the org's `credit`/`usage` or the key's `usage`
is missing. The gateway then calls `Limiter.load_from_postgres(conn, org_id, key_id)`
(reads `loom_org_credit_total`, `loom_org_usage_total`, `loom_key_usage_total` in one
snapshot; `init_org.lua` sets them only if absent, and when it initialises the org also
writes a fresh heal token, a UUID the caller passes in) and retries once.

### Reserve and settle (one Lua call each)

Per request, after auth and model lookup, before the pool check (§8):

1. **Reserve** (`reserve.lua`): purge up to 64 expired reservations of the org, then check
   in order: initialized; request id not seen; `available >= max_cost` (402); key spend
   cap `key usage + key rsum + max_cost <= spend_limit` (402); key and org in-flight under
   their concurrency limits (429); key and org rpm buckets have 1 token, tpm buckets have
   `min(tpm_estimate, limit)` (429 with Retry-After from the refill rate). Only if all
   pass: charge the buckets, store the reservation with `ttl = request timeout + 60 s`.
   `max_cost = pricing.max_cost_micros(price, prompt upper bound, max_tokens,
   max_context)`, the most the request can cost; `tpm_estimate` = body bytes + 1024
   (the body-size bound, corrected at settle; it stays this even when the prompt bound
   is the context, so tool requests are not throttled by a full context of tpm each).
2. **Dispatch** with `max_tokens` always set explicitly (the client's value, or
   `LOOM_MAX_TOKENS_CAP` when it sent none; a value above the cap is a 400 at step 2 of
   §8), so the engine cannot exceed what was reserved.
   **Long prompt, no `max_tokens`** (chat): OpenAI fills an omitted `max_tokens` up to
   the context, but the cap sent explicitly makes vLLM refuse any prompt longer than
   context - cap (16,384 tokens on a 32k model) with `context_length_exceeded`. When the
   engine refuses a request whose `max_tokens` the gateway filled in for that reason, the
   gateway asks the same replica for the prompt's token count (vLLM's `POST /tokenize`,
   forwarded by the pod proxy, §9; the request's `messages`, `tools`,
   `chat_template_kwargs` and related fields) and resends once with `max_tokens =
   min(cap, context - prompt tokens)` (`loom_gateway_max_tokens_fitted_total`). The
   reservation is unchanged (made for the cap, which bounds the lower value), so a request
   without `max_tokens` reserves exactly what it did before; how much a low-balance
   account should have to reserve for one is a separate open question (§13). A prompt
   that alone fills the context, a failed count, or a client-set `max_tokens` keeps the
   engine's 400. Only requests that overflow pay the extra round trip.
3. **Settle** (`settle.lua`), exactly once when the response ends (complete, client
   abort, upstream loss, engine error, or no replica answered): refuse a repeat; release the
   reservation; charge tpm buckets `actual tokens - estimate` (refunds an over-estimate,
   debt floored at one minute of tokens); `usage += cost`; key usage += cost; `XADD` the
   usage event with `org_usage_total_micros`; `SET loom:pool:<model>:last_request` to the
   Redis time (ms), the pool manager's demand signal (§10). Settling without a live reservation still
   charges. If the org's state is gone from Redis (lost mid-request), settle appends the
   event but creates no counters, so the next reserve loads them from Postgres. Cost is
   `pricing.cost_micros` on the engine's token counts.

Rejected requests (401/402/403/404/413/429, and 503 `model_unavailable`) emit no usage
event; they are metrics only. A 503 `model_unavailable` comes after reserve (§8) and
**releases** its reservation (`release.lua`): the tpm estimate is refunded, the rpm token
stays spent, nothing is charged.

### Worst-case overshoot

**Zero**, given: (a) the prompt bound holds. It is `pricing.prompt_tokens_upper_bound`:
UTF-8 bytes of the JSON body + 1024 template tokens for text the template copies verbatim
(true for the byte-level BPE tokenizers served, Qwen3 and Llama 3); but **the context** for
a chat request with values the template re-serialises with `tojson` (`tools`,
`functions`, `documents`, an assistant message's `tool_calls`) or a request-supplied
`chat_template` / `chat_template_kwargs`. Re-serialised JSON can be much longer than it
was in the body (`9e15` renders as `9000000000000000.0`, one token per digit on Qwen3;
Llama's `tojson(indent=4)` adds indentation per nesting level), and the engine refuses a
prompt over the context. `response_format` is not rendered into the prompt (vLLM applies
it as guided decoding), so it keeps the body bound. (b) the
engine honours `max_tokens`; (c) the gateway settles within the reservation TTL (it
cancels upstream at `LOOM_REQUEST_TIMEOUT_S`); (d) Redis keeps its writes. Then every
admitted request's cost is at most its reservation, and `credit - usage` never goes
below 0, so the posted ledger balance never does either.

When an assumption fails, the balance can go negative by at most:

| Failure | Bound |
|---|---|
| (a)/(b) a request costs more than reserved | its excess over the reservation; the gateway compares cost with its reservation at settle, and an excess is a metric and an alert |
| (c) a settle after its reservation expired | that request's reservation: at most 22,414 micro-dollars ($0.022) for the 70B FP8 (32k context, 16k `max_tokens` cap), 7,291 ($0.0073) for the 8B |
| (d) Redis crash, AOF `everysec` | the cost settled in the last second before the crash (those requests are also never billed), plus events settled after the restart but before the org reloads and not yet consumed by billing |
| An admin refund or negative adjustment | the amount, by the admin's choice |

A gateway crash mid-request (SIGKILL, OOM, host loss) loses that request's settle: the
reservation expires, the tokens go unbilled (under-charge, never overshoot), and the
reservation and its in-flight counts are held until the reservation TTL. A **shutdown**
(SIGTERM) does not lose them, below.

### Settle spool

A settle Redis does not accept (three tries over ~150 ms: down, failing over, or frozen
past `LOOM_REDIS_SOCKET_TIMEOUT_S`) is not lost: the gateway appends the usage event as
one JSON line to `LOOM_SETTLE_SPOOL_PATH` (flushed and fsynced) and a background task
replays the file into `settle.lua` with backoff (0.5 s doubling to 30 s) until Redis
accepts each entry, then drops the replayed lines (rewrite, fsync, rename). The request
ends normally for the client meanwhile; its reservation stays held in Redis until the
replayed settle releases it. Metrics: `loom_gateway_settle_spool_depth` (alert when above
0 for 5 minutes), `loom_gateway_settle_spooled_total`, `loom_gateway_settle_replayed_total
{result}`; `loom_gateway_settle_failures_total` now counts only settles that neither Redis
nor the disk accepted (usage lost: alert at once).

Replay is idempotent: `settle.lua` refuses a request id whose `done:` marker exists, so a
settle that did run although its reply was lost is not charged twice. The marker lives
`LOOM_REQUEST_TIMEOUT_S + LOOM_RESERVATION_GRACE_S + LOOM_SETTLE_REPLAY_WINDOW_S`
(4,260 s, §6 key table): every settle happens within the reservation TTL, and a spooled
one replayed within the window still meets its marker. A spooled entry older than the
marker's lifetime (minus a minute) is first looked up in `usage_events` (dropped if billing already
stored it), and Postgres stores an event at most once anyway (`ON CONFLICT (id,
created_at)`). The remaining gap (an entry that did reach Redis, older than the marker,
not yet consumed by billing) can only double Redis `usage` for it, never the ledger:
reconcile reports it as `missing_in_postgres` drift and the balance shows lower, never
higher.

The file is held with an exclusive `flock` (one gateway process per file) and replayed
at the next start when a process stops with entries left. **M3**: the spool is on the
instance's data volume (`/var/lib/loom/gateway-spool`, `deploy/compose.prod.yml`), so it
outlives the container and an instance replacement.

A replayed settle stamps `loom:pool:<model>:last_request` with the replay time, not the
request's: after an outage every ready model in the backlog counts as freshly used and
stays up one more `idle_stop_s` (at most ~30 GPU-minutes per model at the committed 1800 s).
Accepted: it can only keep a pod up longer, never drain one early.

While Redis is unavailable new requests are refused fast: any Redis error during auth,
reserve or the pool check is a 503 `service_unavailable` with `Retry-After: 1` (§11).
So is a Postgres error during auth, for a key not cached in Redis: Postgres down, or its
pool not opened yet because the deferred role check is still waiting for Postgres (§3
"Roles"); nothing is reserved. A Postgres error while loading an org's balance at reserve,
including that held-back pool, is 503 `balance_unavailable` instead (§8 step 3).

A reserve call that fails with a Redis error may still have run in Redis (its reply was lost), so the
gateway starts a background `release` of that request id (`Limiter.release(org_id,
request_id)`), retried with backoff (0.1 s, doubling, at most 2 s apart) until it succeeds
or `LOOM_RESERVATION_GRACE_S` has passed. `release.lua` also writes the `:done:<rid>` marker
(TTL: the settled-id TTL, at least the reservation TTL), whether or not it found a
reservation, so a reserve script that runs after the release (queued behind a Redis stall)
answers `duplicate_request` and holds nothing.

A reserve error raised **before the command was written** starts no release, because
nothing can have been reserved: waiting for a pool connection timed out ("No connection
available."), or connecting failed (connection refused, or the connect timeout). Any error
after the write (a socket timeout or reset while reading the reply, a failure while
writing, or anything not known to be unsent) counts as possibly sent. At most **1,000**
background releases run at once per gateway process; a possibly-sent failure while 1,000
run starts none, and its reservation is left to its TTL (`request_timeout_s +
reservation_grace_s`). Skips count in `loom_gateway_reserve_release_skipped_total{reason}`
(`unsent` or `cap`). The client gets the same 503 in every case. `Limiter.release` raises
`ValueError` for a marker TTL below 1 s, before sending anything to Redis.

### Redis data loss

FLUSHALL, or a failover to a replica without the last writes, loses everything at once.
What happens and how it heals (tested in `services/billing/tests/test_billing_redis_loss.py`):

| Lost | Effect | Heals by |
|---|---|---|
| `loom:usage` and its group | The next settle's `XADD` recreates the stream without the group; `XREADGROUP` answers NOGROUP | The billing consumer recreates the group at id 0 and continues (`loom_billing_usage_group_recreated_total`, alert); reconcile logs `reconcile.usage_group_missing` until then |
| Unconsumed stream entries | Those requests are never billed (under-charge) | Not recoverable; the bound in "Worst-case overshoot" (d) |
| Org `credit`, `credit_v`, `usage`, key `usage` | Next `reserve` answers `noinit` | `load_from_postgres` (§6 "Loading"), which also writes a fresh `heal_token` |
| Org `heal_token` alone | Nothing for requests (reserve does not read it); a heal whose snapshot predates the loss finds a different token and is skipped, the next run heals normally | The next load or heal writes a fresh one |
| Usage settled while the org was unloaded, then the org reloaded before billing stored it | Redis `usage` below Postgres (`redis_behind`) | Reconcile adds the difference back (INCRBY) within a minute |
| Reservations, in-flight counts, token buckets | Limits briefly looser; settles without a reservation still charge | Nothing to do |
| `done:` markers | A spooled settle replays normally (its original never landed) | Nothing to do |
| `loom:apikey:*`, `lowbal` markers | Reloaded from Postgres; a low-balance notice may repeat | Nothing to do |
| `loom:pool:*` | Model looks cold: 503 and a wake | Pool manager (M1: poolsim) brings it back: it rewrites every pool hash on its next tick |

### Shutdown

On SIGTERM the gateway (`python -m loom_gateway`, `GatewayServer`):

1. closes its listener (no new connections);
2. gives in-flight requests `LOOM_SHUTDOWN_GRACE_S` (10 s) to finish on their own;
3. cuts every stream still open: the request settles `aborted`, billed for the tokens
   received from the engine like a client abort (§9 "Stream reading"), and its
   reservation and in-flight counts are released at once; then the client gets the
   events still queued for it, `data: {"error": {... "code": "server_shutdown"}}` and
   `data: [DONE]` (503 `server_error`, §11), bounded together at 5 s for a client that
   stopped reading (step 4 cancels what is left after 2 s);
4. waits up to 2 s more for connections to close, then cancels what is left (a
   non-streaming request still waiting on the engine settles `error`, releasing its
   reservation; its tokens are unbilled);
5. waits up to 5 s for the settles it started, cancels the upstream drains still running
   (§9 "Stream reading", End of body; each closes its pod connection), then closes the
   upstream client, Redis and Postgres.

The process exits within about `LOOM_SHUTDOWN_GRACE_S` + 8 s (exit status: uvicorn
re-raises the SIGTERM after a clean shutdown, so 143). **M3** (production compose,
`deploy/compose.prod.yml`): the gateway's `stop_grace_period` is **30 s**, more than
`LOOM_SHUTDOWN_GRACE_S` + 8 s with margin, so a SIGKILL before step 5 is the crash case
above. While the gateway restarts, Caddy holds a new request that cannot connect for up to
`lb_try_duration` (15 s) instead of failing it.

A **non-streaming** request cut at `LOOM_REQUEST_TIMEOUT_S` is billed an estimate: the
engine reports usage only in its final body, so the tokens it generated before the cut are
unknown. It settles `aborted` with completion tokens = `sequences x min(max_tokens,
floor(t x R))` (`t` seconds from the first dispatch to the cut, `R` =
`LOOM_TIMEOUT_BILL_TOKENS_PER_S`, default 10: below any model's decode rate at its SLO,
so it errs toward the client) and prompt tokens = `prompts x min(prompt bound, ceil(body
bytes / 4))`, nothing cached. The cost is clamped to the reservation (fewer prompt tokens,
then fewer completion tokens, so the event's cost still matches its tokens). The 502
`upstream_lost` carries `X-Loom-Cost-Micros` / `X-Loom-Cost-USD` with the amount billed;
the event counts in `loom_gateway_usage_estimated_total{model}` (not `usage_missing`) and
its request log line has `estimated: true`. `R` = 0 turns estimating off: `aborted` at
cost 0, counted in `loom_gateway_usage_missing_total`, no cost headers. A request whose
deadline passed before any dispatch, or that shutdown cut, settles `error` and bills
nothing. Streams are unchanged (they bill the engine's own counts as received, §9
"Stream reading").
Not fixed by streaming from the engine internally: vLLM's streaming tool-call and
reasoning parsers are a different code path from the non-streaming ones the quality gate
measured, so that switch waits for a user decision and a gate run on the streaming path.

Once the engine's 200 body of a non-streaming request has been read, the deadline no
longer applies: the client gets that body and its cost however long settle takes, never a
502 for a request that is billed `ok`.

A **stream** that ends at the deadline (or loses its pod) settles `aborted` for the tokens
received from the engine (§9 "Stream reading") and releases its reservation before the
trailing writes (the events still queued for the client, the `upstream_lost` error
chunk, `[DONE]`, the final empty body), which together are bounded at 5 s: a client that
stopped reading cannot hold up the settle.

### Rate limits

Token buckets per key and per org for requests/min and tokens/min, refilling
continuously at `limit / 60` per second, capacity one minute. tpm is charged the prompt
upper bound at reserve and corrected to the engine's actual prompt + completion tokens at
settle. Concurrency counts in-flight requests (streaming or not) per key and per org.
Limits come from `api_keys` / `orgs`, else the `LOOM_DEFAULT_*` settings
(`AuthRecord.limits`).

### Revocation within 5 s

The gateway keeps key records in Redis for `LOOM_AUTH_CACHE_TTL_S` = 4 s and may keep an
in-process copy for at most 1 s. A revoked key or suspended org is therefore refused on
every gateway within 5 s of the commit, with no other mechanism. The gateway also
`LISTEN`s on `loom_auth_changed` and deletes the cached record when notified, so in
practice it takes milliseconds. A listener that reconnects needs no resync: the TTL
already bounds anything it missed.

## 7. Usage stream

Stream `loom:usage`, consumer group `billing`, one consumer per billing process
(`billing-<hostname>`). Entries are flat strings (`loom_platform.usage.UsageEvent`):

| Field | Format |
|---|---|
| `v` | `1`; refuse other versions |
| `id` | request uuid (`X-Loom-Request-Id`) |
| `org_id`, `api_key_id` | uuid |
| `model_id` | registry id |
| `price_version` | `<input>:<cached input>:<output>` micro-dollars per 1M (`Price.version`) |
| `cloud`, `region` | `local` / empty in M1 |
| `prompt_tokens`, `completion_tokens`, `cached_prompt_tokens` | ints, from the engine's usage; for a non-streaming request cut at the timeout, the gateway's estimate (§6 "Shutdown") |
| `latency_ms`, `ttft_ms` | ints; `ttft_ms` empty when no token was sent |
| `status` | `ok`, `aborted` (a stream that ended without its `[DONE]` reaching the client: client gone, cut as `client_too_slow`, upstream lost mid-stream, the request deadline or shutdown, billed the tokens received from the engine, §9 "Stream reading"; or a non-streaming request cut at the timeout and billed an estimate), `error` |
| `cost_micros` | int; must equal `cost_micros(Price.from_version(price_version), ...)` |
| `created_at` | ISO 8601 UTC with microseconds: when the gateway received the request |
| `org_usage_total_micros` | added by `settle.lua`: the org's `usage` after this event; empty if the org was not loaded |

The billing worker reads with `XREADGROUP`, validates (`UsageEvent.from_stream_fields`),
inserts with `insert_usage_events` and commits, then `XACK`s; it trims with `XTRIM MINID`
below the oldest pending entry. A malformed entry goes to a dead-letter stream
`loom:usage:dead` and alerts; it is never silently dropped. Entries are decoded one by
one in the consumer's `process`, so an entry with a field name or value that is not
valid UTF-8 is malformed like any other: copied to the dead-letter stream with its
fields as read (the bad bytes kept) and `dead_reason`, then acked, and the entries after
it are consumed as usual (it never fails a whole read, whether read new, recovered
from this consumer's own pending list or claimed from a crashed peer).

Because settle appends in the same atomic call that bumps `usage`, the stream is in
settle order and, for each org, `org_usage_total_micros` of the last event inserted equals
`loom_org_usage_total(org)` once every earlier entry is consumed. A mismatch means lost
events: alert.

**Per-minute batch** (billing): every minute, for each org with unposted events, in one
transaction: lock `usage_events WHERE org_id = $1 AND ledger_transaction_id IS NULL AND
cost_micros > 0` (`FOR UPDATE`), post one `usage` transaction for their sum keyed
`usage:<org>:<minute of the batch run>`, set their `ledger_transaction_id`. A crash rolls
back both; a racing second worker hits the idempotency key.

**Reconcile** (billing, every minute): for each org loaded in Redis
(`SCAN loom:org:*:credit`), `set_credit(org, credit total, version)`; also on every
`loom_credit_changed` notification. Its drift check (`services/billing/README.md`)
compares Redis `usage` with the Postgres total P read after the stream snapshot:

- `redis_behind` (P above Redis `usage` U2 read after P) is checked every run, whether
  or not the stream is drained (P <= U2 holds regardless). U2 is read together with the
  org's heal token (`loom:org:<org>:heal_token`, §6; absent is a value like any other)
  in one `MGET`. The heal is one atomic Lua call: if the org is loaded and its token is
  unchanged since that read, add the missing amount (P - U2) and set a fresh token;
  otherwise do nothing (another reconciler healed first, or the org was reloaded from
  Postgres meanwhile; the next run reads afresh). The token is a random UUID made by the
  caller and passed to the script (no script depends on a clock or on Redis-side
  randomness), and every load of the org (`init_org.lua`, so the gateway's `noinit` load
  too) writes a fresh one. Reconcilers that saw the same drift (several workers, or
  overlapping runs) therefore add the missing amount at most once, even when they read
  different P or the org was reloaded in between, and settles made meanwhile stay
  counted (§6 "Redis data loss"). There is no `usage` < P guard: a busy org heals at its
  first run even when more than the missing amount settled between the read and the
  heal (U2 = 900, P = 1000, 150 settled meanwhile: 1150, the true total);
- `missing_in_postgres` (P below Redis `usage` read at the snapshot) needs the consumer
  group to have consumed through the snapshot's last id: reconcile polls for up to
  `LOOM_RECONCILE_DRAIN_WAIT_S` (2 s), at most once per run (its chunks of orgs share
  the wait) and not at all when the group is missing, and skips this direction for the
  minute when it has not caught up (billing is behind, not wrong). It is reported,
  never rewritten.

**Notifications outbox** *(wave 2, billing)*: stream `loom:notify`
(`LOOM_NOTIFY_STREAM`), flat string entries `type`, `org_id`, `balance_micros`,
`threshold_micros`, `at` (ISO 8601, seconds), plus `amount_micros` for
`auto_recharge_due`. Reconcile appends:

- `low_balance`: the org's balance (credit - usage) fell below `LOOM_LOW_BALANCE_MICROS`
  ($1). Once per crossing: marker `loom:org:<org>:lowbal`, cleared when the balance is
  back above;
- `auto_recharge_due`: only with `LOOM_AUTO_RECHARGE_ENABLED=true`, for an org whose
  `auto_recharge` row is enabled and whose balance is below its threshold. A hook only:
  charging a saved card is not built.

A consumer reads it with its own consumer group and sends the email. In M1 nothing
consumes it; the entries and billing's `notification.emitted` log line are the record.

**Checkout** *(wave 2, billing's internal API)*: `POST /internal/checkout-sessions` on
billing (8090), `Authorization: Bearer $LOOM_BILLING_INTERNAL_TOKEN` (the web app's
`LOOM_INTERNAL_TOKEN`; unset = 503). Called only by the web app's server after it has
checked the caller may buy credit for the org. Body `{"org_id", "amount_micros",
"success_url", "cancel_url", "customer_email"?}`: whole cents within
[`LOOM_CHECKOUT_MIN_MICROS`, `LOOM_CHECKOUT_MAX_MICROS`] ($5 to $500), org `active`.
Answers `{"id", "url", "amount_micros"}`; the web app redirects the browser to `url`
(Stripe Checkout, or the local stub's pay page). Errors: 401 bad token, 400 bad body or
amount, 404 unknown org, 409 org not active, 502 Stripe error. The credit is posted only
by a signed webhook (`checkout.session.completed` when paid, or
`checkout.session.async_payment_succeeded`), as a `purchase` keyed `stripe:<event id>`, and
at most once per session. *(M3)* Each session gets `expires_at` = now + 1 h and Adaptive
Pricing off (`adaptive_pricing[enabled]=false`: the customer always pays in USD); its line
item's product name is `<name> credits` with the name from `LOOM_BRAND_NAME` (`API
credits` when unset).

**Stripe webhook** *(M3; M3 §8)*. Test mode only (a live key or a `livemode: true` event
is refused). The Stripe sandbox is Loom's alone: no laptop, script or other stack takes
payments through it, so every event the endpoint receives is this deployment's; anything
else that reaches it stays unapplied, becomes stale and is resolved by an admin. The
endpoint `https://hooks.<domain>/stripe/webhook` (§2) is subscribed, at the sandbox's
default API version, to exactly:

| Event | Handling |
|---|---|
| `checkout.session.completed` | credit if the session is Loom's (`metadata.purpose = loom_credits`) and `payment_status = paid`; a Loom session not yet paid -> `not_paid`; a session that is not Loom's -> `ignored` |
| `checkout.session.async_payment_succeeded` | credit (delayed payment methods) |
| `checkout.session.async_payment_failed` | stored, `ignored` (nothing was credited) |
| `charge.refunded` | claw back the new part of the cumulative `amount_refunded` |
| `charge.dispute.created` | claw back the disputed `amount`, once per dispute |

Any other type that arrives is stored and marked `ignored`. Snapshot events only (Stripe's
"thin" events are not supported).

Response contract (what Stripe sees; Stripe retries anything but a 2xx, in test mode only a
few times over a few hours):

| Situation | Answer (metric `loom_billing_stripe_webhooks_total{result}`) |
|---|---|
| Body over `LOOM_BILLING_MAX_BODY_BYTES` (256 KiB) | 413, before reading more |
| Signature header missing or malformed, or no `v1` matches and `t` is outside 300 s | 400 `bad_signature` (result `bad_signature`; no alarm reads it) |
| Header well-formed, `t` within 300 s, but no `v1` matches (`stripe_sig.SignatureMismatch`) | 400 `bad_signature` (result `signature_mismatch`, alarm S2a: the box's secret is not the endpoint's) |
| HMAC valid but `t` outside 300 s (`stripe_sig.StaleTimestamp`) | 400 `bad_signature` (result `stale_timestamp`, alarm S2b) |
| Signed, but not JSON, or no `id`/`type`, or `livemode: true` | 400 `bad_event`, decided before any transaction |
| Stored and applied, stored unapplied, or a duplicate | **200**, only after COMMIT returned |
| **Anything** raised by the Postgres part of a delivery (the pool wait, `handle_event`, COMMIT), with no classification by exception class or SQLSTATE | the transaction rolls back; a second transaction stores the event unapplied with `last_error`; **500** `internal_error` (200 `duplicate` if its guard found the event processed meanwhile) |
| The same, and the second transaction fails too (Postgres unreachable; a payload `jsonb` refuses) | **503** `service_unavailable`, nothing stored |

`SignatureMismatch` and `StaleTimestamp` are subclasses of `stripe_sig.SignatureError`, so
callers catching `SignatureError` are unchanged.

- **Second transaction**: a new transaction from the pool, under the same timeouts. It
  inserts the event, or updates its row, with `result = 'unapplied'`, `last_error` (`<exception
  class>: <message>`, NUL characters replaced, at most 1,000 characters), `last_error_at` and
  `error_count` + 1, only while `processed_at` is NULL: it never touches a row another
  delivery has processed meanwhile (then the answer is 200 `duplicate`). It needs the event's
  row lock, so when the first failure was a lock timeout on that row itself (held by
  `retry_unapplied`, a `resolve` or another delivery, or an uncommitted insert of the same
  id) it times out too, and the answer is 503 while the holder lives; a lock wait
  elsewhere (the session's advisory lock, a `stripe_payments` row, a pending clawback's row)
  gives the 500. Every attempt whose outcome is not `duplicate` or `skipped` writes `result`
  and clears `last_error` and `error_count` in the attempt's own transaction (a failed
  attempt's is rolled back, so the second transaction's values stand), so the next failure
  counts again.
- **Timeouts**: inside each transaction `SET LOCAL lock_timeout` =
  `LOOM_STRIPE_LOCK_TIMEOUT_MS` and `statement_timeout` = `LOOM_STRIPE_STATEMENT_TIMEOUT_MS`;
  the pool wait is `LOOM_STRIPE_WEBHOOK_DB_TIMEOUT_S` (§2). There is no overall deadline:
  with the defaults a delivery is answered within roughly 30 s at worst; an answer Stripe
  stopped waiting for is a failed delivery it retries, and L1 makes a late COMMIT safe.
- **After COMMIT**: the credit refresh in Redis is awaited for at most 2 s
  (`loom_billing.api.REFRESH_WAIT_S`), then left to finish in the background
  (`loom_credit_changed` and reconcile cover a refresh that fails). Outcome metrics and the
  handler-failure counter are counted after COMMIT only.
- **Pending clawbacks**: a purchase applies the clawbacks of its PaymentIntent that arrived
  before it (`processed_at IS NULL`, `ORDER BY received_at, id FOR UPDATE`), each in its own
  plain savepoint, with no `SET CONSTRAINTS` anywhere in billing. A clawback that raises is
  rolled back to its savepoint and stored unapplied with its error in the purchase's
  transaction; the purchase and the other clawbacks commit. If that store fails too, or a
  wait on the pending rows passes `lock_timeout`, the delivery fails as a whole (the 500 or
  503 rows above).
- **Idempotency layers**: L1 the event id (`stripe_events.id`; `processed_at` checked under
  `FOR UPDATE`); L2 the ledger key `stripe:<event id>`; L3 one purchase per Checkout
  Session (an advisory lock on the session id, a look-up by `kind = 'purchase' AND
  external_ref = <session id>`, and migration 0012's unique index, §3); L4 clawbacks never
  exceed the purchase (`stripe_payments` row lock, the refunded high-water mark, the
  `clawed_back_micros <= amount_micros` check; each dispute once).
- **`retry_unapplied`** (the billing worker, each minute at :50 and once at start), in
  order: (1) the **reopen sweep**: every clawback (`charge.refunded`,
  `charge.dispute.created`) with `result = 'resolved_by_admin'` whose PaymentIntent now has
  a `stripe_payments` row gets `processed_at = NULL`, `result = 'unapplied'`,
  `stale_reported_at = NULL`, `last_error = 'reopened: payment credited after resolve'`
  (rows another transaction holds are skipped until the next run; credit events are never
  reopened); (2) **re-run** unapplied events newest first (`received_at DESC, id`), up to
  500, with no age window, each in its own transaction, taking the row `FOR UPDATE SKIP
  LOCKED` (a row a delivery holds is skipped this run); an event that raises is rolled back
  and recorded by the second transaction's statement, and the run **continues** with the
  next event; a stored row that fails the shape check is skipped with no error store;
  (3) **stale marking** (set-based, rows taken `ORDER BY received_at, id FOR UPDATE SKIP
  LOCKED`, the purchase's lock order, never waiting): an event unapplied for
  `LOOM_STRIPE_STALE_AFTER_S` since `received_at`, with `stale_reported_at` NULL, gets
  `stale_reported_at` set and is counted once. Any failure outside a per-event attempt, and an attempt whose error store fails
  too, ends the run there; only a run that finishes step 3 moves its last-success gauge.
- **Stuck events** (`loom-billing stripe-event list [--unapplied]`, `loom-billing
  stripe-event resolve <event id> --admin-email <email> --reason <text>`): `resolve`, in one
  transaction under the same timeouts, checks the admin (`users.role = 'admin'`), locks the
  event row, refuses an unknown or already processed event, refuses a clawback whose
  PaymentIntent is not a non-empty string or has a `stripe_payments` row, and otherwise sets
  `processed_at` and `result = 'resolved_by_admin'` and writes `admin_audit_log`
  (`stripe_event.resolve`, the reason in `details`). It posts nothing, ever; a refusal
  changes nothing and the CLI exits 2. Once resolved no retry or redelivery applies the
  event, except a clawback the sweep reopens.
- **Missed deliveries**: billing does not fetch events Stripe gave up on (no Events-API
  sync in Phase 1; one is required before live mode, phase1-runpod-plan.md §13 "Live-mode
  prerequisites"). Alarms (M3 §5.3) tell the operator, who resends them from the Stripe
  dashboard (`docs/runbook-stripe.md`); a resend is signed afresh, and L1 answers
  `duplicate` to one that was already applied. `GET /stripe/health` on billing's API app
  answers 200 `{"listener":"stripe_webhook","status":"ok"}` with no authentication and no
  Postgres, Redis or Stripe call, for the Route 53 health check of `hooks.` (alarm H3);
  billing's `GET /health` is unchanged and never routed publicly.
- **Python entry points** (`loom_billing`; M3 §8.11 is the full text):
  - `webhooks.process_event(pool, event, *, retry=False, settings=None, now=None) ->
    Outcome` owns the Postgres behaviour above. It checks the event's shape first
    (`BadEvent`, before any transaction). Any exception from the Postgres part runs the
    second transaction: an event it stores returns `Outcome("unapplied",
    stored_after_error=True)` (the route's 500), an event its guard finds processed returns
    `Outcome("duplicate")`; if the second transaction fails too it raises
    `webhooks.StoreFailed` with the original exception as `__cause__` (the route's 503). No
    exception class or SQLSTATE is inspected. With `retry=True` it takes the row `FOR
    UPDATE SKIP LOCKED` and returns `Outcome("skipped")` (`.processed` False) when a
    delivery holds it.
  - `webhooks.handle_event(conn, event, *, retry=False, settings=None, now=None) ->
    Outcome`: the in-transaction core, never calls Stripe; called directly it counts no
    outcome metric.
  - `webhooks.retry_unapplied(pool, *, limit=500, settings=None, now=None) -> int`: the
    events this run marked processed (every result except `unapplied`, `skipped` and
    `duplicate`); it never raises, and shows a failed run only by not moving its
    last-success gauge.
  - `resolve.resolve_event(pool, event_id, *, admin_email, reason, settings=None, now=None)
    -> Outcome` (`result = "resolved_by_admin"`, nothing posted); every refusal raises
    `resolve.ResolveRefused(reason)` with nothing changed. `resolve.list_events(pool, *,
    unapplied=False) -> list[dict]`, keys `id`, `type`, `received_at`, `result`,
    `last_error`, `error_count`, `stale_reported_at`, ordered by `received_at DESC, id`.
  - `settings` is a `BillingSettings` (`None`: the defaults, M1's behaviour); `now` is one
    timestamp per call, the injected one or the current time read once. The M1 calls
    `handle_event(conn, event)` and `retry_unapplied(pool)` keep working.

Billing metrics the alarms read (every counter initialised at 0 for each label value at
start; M3 §5.3): `loom_billing_stripe_webhooks_total{result}` (S2a `signature_mismatch`,
S2b `stale_timestamp`); `loom_billing_stripe_webhook_errors_total{status}` (`503`, `500`;
S2c); `loom_billing_stripe_handler_failures_total{path}` (`webhook`, `retry`,
`pending_clawback`; counted when a failure makes `error_count` 1; S4);
`loom_billing_stripe_unapplied_stale_total{type}` (the five subscribed types or `other`;
S1a); the gauge `loom_billing_stripe_unapplied_stale_events` (unapplied events with
`stale_reported_at` set; S1b); `loom_billing_stripe_retry_last_success_seconds` (the last
completed `retry_unapplied` run; S5). `loom_billing_stripe_unapplied_events` stays, as
information.

## 8. Gateway request order

1. Declared body size (413, from `Content-Length`), bearer token format (401), auth
   record (401 unknown/revoked, 403 org not active), and only then the body is read
   (413 when a body without `Content-Length` passes the cap): an unknown key is refused
   without buffering or parsing up to 1 MiB. **M3**: before a 401/403 here (or a 503 from
   the key lookup) the gateway reads and drops the rest of the body, so the refusal goes
   out after the whole request and the connection ends cleanly (sent while Caddy was still
   forwarding the body, the refusal could reach the client cut off). The drop is bounded:
   at most `LOOM_MAX_BODY_BYTES` and 2 s (`loom_gateway.app.DISCARD_BODY_S`); past either
   the rest stays unread and the refusal goes out at once, as before. A routing refusal
   (404 for a path the gateway lacks, such as `/v1/embeddings`; 405 for a wrong method,
   such as a POST to `/v1/models`) is drained the same way. The declared-size 413 and a
   bad `Content-Length` (400) are not drained. Unknown keys are cached like
   known ones (`{"found":false}`, §6), so one invalid key costs one Postgres lookup per
   4 s; Postgres key lookups are capped at 4 concurrent per gateway, so a flood of
   distinct random keys cannot starve balance loads of connections. **M3**: Caddy's per-IP request limit (the
   pinned rate-limit module on `api.<domain>`, §2) is in front of the gateway for such
   floods; the gateway itself has no per-IP limit. `api_keys.last_used_at` is written off the request path, at most once a minute
   per key.
2. Model: registry id, priced and not disabled (`pricing.servable`), else 404. Request
   validation (400), including `max_tokens` above the cap.
   *(wave 2)* `/v1/completions` without `max_tokens` gets OpenAI's default of **16**,
   sent to the engine explicitly (chat completions without one get the cap, lowered to
   fit a long prompt, §6 step 2).
   At most 16 choices per request (`n` x prompts); `best_of` and `use_beam_search` are
   refused (the engine would generate more than the reservation covers).
   **Parameter allowlist** (`request_body.check_params`): OpenAI's own parameters for the
   endpoint, plus the vLLM sampling extras `top_k`, `min_p`, `repetition_penalty`,
   `min_tokens`, `ignore_eos`, `stop_token_ids`, `skip_special_tokens`,
   `spaces_between_special_tokens`, `include_stop_str_in_output`; and for chat
   `chat_template_kwargs` with only `enable_thinking` (a boolean). Anything else (vLLM's
   `chat_template`, `documents`, guided decoding, `structured_outputs`,
   `logits_processors`, `mm_processor_kwargs`, ...) is a 400 `unsupported_parameter`
   naming it, before reserve.
3. Reserve (402/429). If the org's balance cannot be loaded from Postgres into Redis
   (`noinit` again after the load), 503 `balance_unavailable` with `Retry-After: 1`
   *(wave 2)*, and likewise on any Postgres error (including a pool timeout, or the pool
   held back by the deferred role check, §3 "Roles") during the load; nothing is reserved.
4. Pool state (§10): not routable -> release the reservation, 503 `model_unavailable`.
   Reserving first means a cold model is only woken (a GPU start, §10) by a request that
   has the balance for it and passes the rate limits; every 503 spends an rpm token, so
   polling an unavailable model is rate-limited like any other request.
5. Dispatch to a replica (§9); retry once on another replica only before the first byte
   reaches the client.
6. Stream through, reading the engine independently of the client (§9 "Stream
   reading"); settle once at the end, for what was received from the engine; usage
   event.

## 9. Gateway to pod

The gateway calls a pod's mTLS proxy, which forwards to the OpenAI-compatible engine on
loopback (phase1-runpod-plan.md §4). In M1 the engine is the bench mock
(`python -m loom_bench.mock --host 127.0.0.1 --port 8000 --model <id>`), one mock pod per
servable model: `mock-pod-1` serves `qwen3-8b`, `mock-pod-2` serves
`llama-3.3-70b-instruct-fp8` (`loom-mockpod`). The compose service name is the pod id, so
a replica's URL host and `server_name` are the same (`https://mock-pod-1:8443`).

- **Transport**: `https://<replica url>` (from the pool state), TLS 1.3, HTTP/1.1
  keep-alive only (the client offers no h2, and the proxy only `http/1.1`, below), pooled
  connections: one per concurrent request, kept 60 s idle (`UPSTREAM_KEEPALIVE_S`,
  `loom_gateway.routing`), below the pod proxy's 75 s, so the gateway always drops an
  idle connection first. A connection goes back to the pool once its response was read
  to the end: a non-streamed body always is, a stream's after its `[DONE]` ("Stream
  reading", End of body). Up to 2048 connections, all of which may be kept idle (httpcore
  1.0.9 counts every connection, not just idle ones, against the keep-alive cap). HTTP/2
  is not offered because httpcore treats a connection still in its handshake as able to
  carry more requests when h2 might be negotiated: requests then queue behind that one
  handshake, and one slow handshake delays all of them *(M4)*.
  Reuse has one exposure a new connection does not: a pooled connection whose pod is
  gone (the pool is keyed by address, not server name, so also a new pod at the same IP
  and port within 60 s). If the pod closed it (FIN), httpcore sees that when it takes the
  connection from the pool and opens a new one; a reset fails the request written to it
  before any byte (retry on another replica, else 502 `upstream_lost`). If nothing comes
  back at all (the pod's host or network died), Linux's dead-peer detection bounds the
  wait (`upstream_socket_options`, `loom_gateway.routing`): TCP keep-alive probes an idle
  connection after 5 s, every 5 s, 3 times, and data the gateway sent that stays
  unacknowledged for 20 s (`TCP_USER_TIMEOUT`, which also bounds the probes) fails the
  connection. So a dead idle connection is dropped from the pool within about 20 s; a
  request written to a dead pod fails within about 20 s, before its first byte (retry on
  another replica, else 502 `upstream_lost`); and a stream whose pod dies mid-stream ends
  `upstream_lost` about 20-25 s after its last byte, not at the request deadline. A
  healthy pod's kernel acknowledges both at once, whatever its engine is doing, so slow
  first tokens and long streams are not affected; a network outage longer than about
  20 s now fails the requests on it. Not tested end to end (that needs a kernel-level
  blackhole, root in CI); the tests check the options are set on the pod connections.
  A connection in steady use is never handshaken again: only a new TLS context (a changed
  client certificate, key or pod CA file: a new pool, `ReloadingTransport`) or 60 s idle
  ends it. So after a pod-side TLS change (a re-key, its trust bundle), gateway traffic
  can keep running on connections authenticated before the change; a test that must
  show a handshake against the pod's new configuration (M4's C19) has to observe one,
  e.g. a request line with `upstream_new_connection: true` after the change, by leaving
  the model's gateway traffic idle for more than `UPSTREAM_KEEPALIVE_S` (60 s) first. The
  same holds for a test that wants new gateway-to-pod connections on purpose (C11's
  route sampling): the gateway has no control that closes its pool. Client certificate
  `LOOM_GATEWAY_CLIENT_CERT` / `_KEY`; the server certificate must chain to `LOOM_POD_CA_CERT` and name
  `replica.server_name` (the pod id; `mock-pod-1` in M1).
- **Client certificate rotation and CA bundle** *(M3)*: the pool manager issues the
  gateway's client certificate (`clientAuth`, 7 days) every 24 h, or at start when the
  current one has under 6 days left, into `LOOM_POOLMGR_GATEWAY_CERT_DIR`: one PEM file
  with key and certificate, written to a temporary name and renamed into place, so a reader
  never sees a key without its certificate. The gateway checks that file and
  `LOOM_POD_CA_CERT` every `LOOM_GATEWAY_CERT_CHECK_S` (60 s); on a change it builds a new TLS
  context and uses it for new upstream connections (open streams keep theirs). A file that
  fails to load keeps the old context and logs an error. A missing or unloadable file at
  start does not stop the gateway (the manager, deployed after it, writes the file): until
  the files load, upstream requests fail as connect errors (502 `upstream_lost`), and each
  check retries the load. `LOOM_POD_CA_CERT` may hold several CA certificates (old and
  new during a rollover) and the gateway trusts any of them. *(M4-1)* The pool manager
  and every pod trust the same bundle: the manager's `LOOM_POOLMGR_CA_BUNDLE` is its own
  trust root and each pod's `ca.crt`, its client-trust bundle, so a rollover makes no
  handshake fail (`docs/m4-1-ca-rollover-spec.md`). The gateway exports
  `loom_gateway_client_cert_expiry_seconds` (alarm G3). `loom-poolmgr rekey [--model M]`
  re-issues every ready pod's server certificate now (the SIGHUP path below);
  `loom-poolmgr new-ca --out DIR` writes a new CA outside dev. The rollover steps are in
  `docs/runbook-pod-ca.md`.
- **Network timing** *(M4)*: reported next to `loom_gateway_overhead_seconds`, never in
  it (phase1-runpod-plan.md §4 "Latency"; `loom_gateway.upstream_timing`).
  `loom_gateway_upstream_rtt_seconds{model, replica}` is observed once per `_send`
  response (generation requests, a context-fit resend included), read when its headers
  arrive: the kernel's minimum TCP RTT (Linux `TCP_INFO` min_rtt) of the connection that
  carried it, with no gateway or pod processing time. Being a minimum, it is a floor and
  shows no queueing. Its samples count requests, not connections: with pooled
  connections every response on one connection observes that connection's windowed
  minimum again, so long-lived connections weigh more and pull its percentiles down. For
  per-connection samples use the request log's `upstream_min_rtt_us` with
  `upstream_local_port` ("Per-request upstream timing", below), one per connection. `loom_gateway_upstream_connect_seconds{model, replica, phase}`
  covers new connections only: `tcp` is the TCP connect (one round trip, plus DNS when
  the replica host is a name; not on RunPod, where it is an IP), `tls` the TLS 1.3
  handshake (one round trip plus handshake crypto). Both are wall time on the gateway's
  event loop (`upstream_timing.py`, `connect_trace`), so they also hold the loop's delay;
  `tls` also holds the pod proxy's handshake work and any queueing there. Both `_send`
  and the context fit's `/tokenize` add to it; `/tokenize` adds no RTT sample. A failed
  or cancelled TCP connect records nothing; a failed or cancelled handshake (the request
  deadline, a client disconnect) records its `tcp` sample but no `tls`. So the `tcp`
  count is the number of TCP connects, those whose handshake then failed included, and
  on an https replica `tcp` count minus `tls` count is the handshakes that failed or
  were cancelled on the gateway's side (server certificate or name, deadline,
  disconnect). A pod that rejects the gateway's client certificate fails after the
  handshake (in TLS 1.3 the gateway gets the pod's alert on its first read): its connect
  records both samples, and the failure shows only in
  `loom_gateway_upstream_failures_total`. A failed `_send` counts there; a failed
  `/tokenize` does not (the engine's 400 stands). Off Linux the RTT series is absent,
  never 0. Relay check, read at low load (before the load window, or from the fastest
  `tls` samples, never p50 under load): `tls` minus RTT well above a few ms suggests the
  TCP peer is a relay, not the pod. Both series are labelled by pod id, which changes at
  every wake (§10): when a model's pool changes, the gateway drops the series of its
  replicas that left (`Router.pool`, `GatewayMetrics.forget_replicas`). A request still
  in flight on a dropped replica can add its series back; the next pool change drops it
  again. `loom_gateway_upstream_new_connections_total{model}` counts the same TCP
  connects per model, without the replica label, so pool changes never remove it.
  - **Per-request upstream timing** *(M4)*: once a request was dispatched, its `request`
    log line carries the fields below, present (null when not known) unless computing
    them failed (then all are absent and `upstream timing fields failed` is logged at
    ERROR with the `request_id`), of the
    upstream attempt whose response was used (`RequestCtx.timing`; failed attempts come
    first, a context-fit resend last). Times are milliseconds as floats rounded to
    0.001 ms. They are measurements, not attributions: a field says when something
    happened at the gateway, not whether the network, the pod proxy or the engine took
    the time.
    - `pre_dispatch_ms`: receipt to the first upstream send (the `pre_dispatch` overhead
      histogram's value, per request).
    - `upstream_sent_ms`: receipt to this attempt's send (above `pre_dispatch_ms` only
      after a retry or a context-fit resend).
    - `upstream_wait_ms`: this attempt's send to httpcore starting to write it on a
      connection (its `http11.send_request_headers.started` trace event): waiting for the
      pool, plus TCP connect and TLS handshake when the connection is new.
    - `upstream_headers_ms`, `upstream_first_byte_ms`: from that write's start to the
      response's status line and headers being read, and to the first body bytes.
    - `upstream_first_token_ms` (streams): from that write's start to reading the first
      event with content (the event whose sending starts the gateway's TTFT).
    - `first_token_sent_ms` (streams): receipt to that event's send to the client, the
      gateway's TTFT unrounded (`ttft_ms` is it truncated to whole ms). So
      `first_token_sent_ms - (upstream_sent_ms + upstream_wait_ms +
      upstream_first_token_ms)` is the gateway's time from reading the first token to
      sending it.
    - `upstream_connect_ms`: TCP connect plus TLS handshake of this attempt's new
      connection, null on a pooled one. `upstream_new_connection`: whether this attempt
      opened one. `upstream_connects`: TCP connects the whole request made (every
      attempt and the context fit's `/tokenize`).
    - `upstream_min_rtt_us`: the kernel min_rtt (µs, `TCP_INFO`'s own unit) of this
      attempt's connection, as the RTT histogram reads it; null off Linux. It is a
      windowed minimum (Linux keeps it over `tcp_min_rtt_wlen`, 300 s by default), read
      per response, so under reuse every request on one connection repeats that
      connection's window, not a sample of its own (see `loom_gateway_upstream_rtt_seconds`
      above).
    - `upstream_local_port`: the local TCP port of this attempt's connection, which tells
      the connections apart among those open at the same time (a port can come back on a
      later connection, whose first request then has `upstream_new_connection: true`).
      Group by it (split at each `upstream_new_connection: true`) for per-connection
      figures, such as one min_rtt per connection; null where the socket cannot be read.
    `loom_gateway_upstream_phase_seconds{model, stream, phase}` (phase `wait`, `headers`,
    `first_byte`, `first_token`, as the fields above) is for dashboards and window
    deltas only: a gated percentile must come from the raw log fields, never from
    interpolation inside a histogram bucket.
- **Header** `X-Loom-Pod-Token: <replica.token>`; the proxy refuses a request without
  it (403). No client headers are forwarded except `Content-Type` and `Accept`.
- **Paths** the proxy forwards: `POST /v1/chat/completions`, `POST /v1/completions`,
  `POST /tokenize` (§6 step 2), `GET /v1/models`, `GET /health`, `GET /metrics`;
  anything else is 404. Streamed chunks
  are flushed immediately; request bodies are never logged.
- **Request rewriting**: `model` stays the registry id (the engine's served model name);
  `max_tokens` is set explicitly (§6); streaming requests get `stream_options:
  {include_usage: true, continuous_usage_stats: true}`. The gateway takes token counts
  only from the engine's `usage` (never counts itself) and strips per-chunk usage and the
  usage chunk from what the client sees unless the client asked for `include_usage`.
- **Per-chunk usage** (`continuous_usage_stats`, in the mock since M1) is vLLM's: only
  together with `include_usage`; every chunk, the role chunk included (0 completion
  tokens), carries `{prompt_tokens, completion_tokens so far, total_tokens}` and **no**
  `prompt_tokens_details`; cached tokens come only in the final usage chunk. With `n > 1`
  the choices interleave and each chunk's `completion_tokens` is **its own choice's**
  running count (only the final usage chunk sums the choices; the prompt counts once). A
  stream that ends early is billed the prompt plus, per choice index, the highest count
  **received** from the engine (`sse.UsageTracker`), whether or not it reached the
  client, with 0 cached tokens (cached input is priced as input in M1, so this is exact
  today); if the engine's final usage chunk was received, that is billed instead, cached
  tokens included. Non-streaming responses carry the engine's total.
- **Stream reading** (the user's M4 decision Q4, docs/phase1-m4-spec.md §9: a client
  that stops reading and hangs up must not get the tokens the engine ran ahead with for
  free). `StreamResponse` (`loom_gateway/proxy.py`) reads a stream's upstream in its own
  task, independently of the client, and never pauses while the upstream is open. Each
  event's engine usage is recorded when it arrives; events not yet sent to the client
  wait in a per-stream backlog of at most `LOOM_STREAM_BACKLOG_BYTES` (256 KiB, counted as
  the bytes queued for the client).
  - **The cut**: if an event takes the backlog over its limit while the upstream is still
    open (no `[DONE]` read), and it is still over after one turn of the event loop (so a
    burst from one network read to a client that is reading is not a cut), the stream is
    cut: the upstream is closed at once (the engine aborts the request) and the request
    settles `aborted`. Then the client gets the backlog, the chunk `{"error": {"type":
    "invalid_request_error", "code": "client_too_slow", ...}}` and `data: [DONE]`.
  - **Every end other than the client being sent `[DONE]`** (client gone,
    `client_too_slow`, pod lost, the request deadline, gateway shutdown): the request
    settles `aborted` before any trailing write, for the prompt plus, per choice index,
    the highest running count received, or the engine's final usage if it was received.
    The upstream is closed at once (the engine aborts the request), unless the engine's
    `[DONE]` had already been read (End of body, below). The trailing writes (backlog,
    error chunk, `[DONE]`, final empty body) are bounded together at 5 s
    (`STREAM_FLUSH_S`); a client that is gone gets none.
  - **End of body** *(M4)*: once the gateway has read the engine's `[DONE]`, the engine's
    request is finished and there is nothing to abort. The rest of the upstream body
    (normally only the HTTP/1.1 chunked terminator, which the pod proxy sends once the
    engine's own response has ended) is then read in a background task
    (`loom_gateway.proxy._drain`), so httpcore returns the connection to the pool; a
    response not read to its end is a connection closed, and a new TCP connect and TLS
    handshake for the next request. The task starts when `[DONE]` is read, whatever the
    client does afterwards, and owns the upstream from then on. It reads for at most
    `STREAM_DRAIN_S` (1 s) and `STREAM_DRAIN_BYTES` (64 KiB), then closes the upstream:
    a no-op when the body ended (the connection is already pooled), a closed connection
    otherwise. Results, in `loom_gateway_upstream_drains_total{model, result}`
    (`complete` and `timeout` exported at 0 from a model's first stream): `complete` (the
    body ended in time), `timeout`, `overflow` (more than 64 KiB after `[DONE]`), `error`
    (a read failed), `cancelled` (the gateway stopped); every result but `complete` also
    logs one INFO line, `upstream body did not end after [DONE]`, with `request_id`,
    `model`, `replica`, `result`, `bytes` and `elapsed_ms`. None of them changes the
    request: the settle, the status, the abort reason, the replica's health and the
    client's response end do not wait for it or read it. If the task cannot start
    (the gateway is stopping, or creating it failed), the stream closes the upstream at
    once as before.
    `Gateway.stop()` cancels the drains still running (§6 "Shutdown").
  - A stream whose `[DONE]` is sent to the client settles `ok` with the engine's final
    usage, before the client sees `[DONE]`. A client that reads a stream to its end has
    seen every event that was billed, so a pod lost mid-stream still bills the last
    per-chunk usage that client saw. On upstream loss the backlog is sent before the
    `upstream_lost` chunk.
  - **Unbilled residual**: only what the engine generates after the last event the
    gateway received, until it processes the abort: data in flight on the network plus
    the time from the gateway's decision to the engine's abort (one-way latency to the
    pod proxy, its connection close, about one engine step). Bound: n x decode rate x
    (gateway-to-pod RTT + about one step), a few tokens per sequence on RunPod to AWS.
    The client cannot enlarge it: a client that falls behind is cut, which stops the
    engine, instead of slowing the reader. Not covered: gateway event-loop lag under
    load, an engine without per-chunk usage (billed 0, `usage_missing`), tokens on a pod
    that dies before sending them. The user's recorded wording, "the engine's counter
    delta", is not enforceable as such: the counter is pod-wide, and after the gateway
    closes the upstream vLLM aborts the request without a final usage chunk.
  - **Over-billing**: only events received between the client's FIN and the gateway
    noticing it (milliseconds) and, on a cut, the backlog a client that stopped reading
    never collects. They were generated, within `max_tokens`, so the reservation covers
    them.
  - **Memory**: per open stream, at most `LOOM_STREAM_BACKLOG_BYTES` of queued payload
    plus the one event that crossed it. The backlog is held until the client takes it,
    the client leaves or the request deadline (`LOOM_REQUEST_TIMEOUT_S`, 600 s) passes,
    and then for at most `STREAM_FLUSH_S` of trailing writes. That includes streams whose
    engine has finished: the cut applies only while the upstream is open, so such a
    stream no longer holds an engine slot but keeps its backlog. The number of backlogs
    is therefore bounded by the open streams, that is by the key and org concurrency
    limits (default 8 per key, 16 per org), not by the engine's running sequences: a
    stream holds its concurrency slot until it settles, and one whose `[DONE]` has not
    reached the client settles only when the stream ends. A cut stream settles first
    and then keeps its backlog for at most `STREAM_FLUSH_S`. Process memory is a small
    multiple of the payload counted: each queued event also holds its `Processed`, its
    usage dict and a tuple, about 0.6-0.7 kB, so a full 256 KiB backlog of plain chunks
    (about 230-290 bytes each) is about 0.85-1 MiB, and of top-20-logprob chunks (about
    1.5 kB each) about 0.35 MiB (tracemalloc;
    `test_a_full_backlog_costs_a_small_multiple_of_its_bytes` in
    `services/gateway/tests/test_gateway_m4_abort_received.py`). So the worst case is
    about 1 MiB x the open streams, all of whose clients have stopped reading.
  - **Metrics**: `loom_gateway_stream_aborts_total{model,reason}` gains the reason
    `client_too_slow` (exported at 0 from a model's first stream);
    `loom_gateway_unforwarded_completion_tokens_total{model}` counts completion tokens
    billed and not sent to the client by the settle; the gauge
    `loom_gateway_stream_backlog_bytes` is the sum over open streams.
    `loom_gateway_stream_tokens_per_second` stays on the tokens sent. Each cut logs one
    warning line, `stream cut: client too slow`, with `request_id`, `model`,
    `received_bytes` (all events read, as queued for the client), `backlog_bytes` and
    `completion_tokens_received`.
  - Non-streaming requests are unchanged: the gateway reads the engine's whole body
    whatever the client does, so a client that hangs up first is billed the engine's
    total, `ok`; a timeout cut is billed an estimate (§6).
  - Rejected: keeping the gateway's reads paced by the client and draining the upstream
    for D seconds after a hang-up (what is left on the pod grows with how long the
    client stalled and can outlast D); draining to `[DONE]` (every cancel, the
    playground's Stop included, would be billed `max_tokens`; this is about reading the
    engine up to its `[DONE]` after a hang-up, not reading the end of body after a
    `[DONE]` already received, End of body above); unbounded read-ahead
    (memory per stream up to `max_tokens` x bytes per token).
- **Proxy behaviour** (`loom_podproxy`, tests in `services/podproxy/tests`): source-address
  allowlist (`LOOM_PODPROXY_ALLOW_IPS`) checked before the TLS handshake; TLS 1.3 only; a
  client certificate chaining to a CA in the pod's client-trust bundle (`ca.crt`; Loom's
  CA, both CAs during a rollover) with `clientAuth` (a pod's own server
  certificate is refused); token checked before the route (403, then 404); HTTP/1.1 with
  keep-alive, ALPN `http/1.1` only (no HTTP/2 in M1). Its own errors are OpenAI-shaped and
  close the connection: 403 `forbidden`, 404 `not_found`, 413 `too_large` (body over
  4 MiB), 502 `upstream_unavailable` (engine unreachable; `GET /health` answers 503
  instead). Engine response headers other than `Content-Type`/`Content-Encoding` are
  dropped. A client that disconnects mid-response closes the engine connection (the engine
  aborts the request); an engine lost mid-response drops the client connection **without**
  the final chunk terminator, so the gateway sees an incomplete body (`upstream_lost`),
  never a clean end.
- **Implementation**: Python (`h11` + `httpx`, already locked) instead of the Caddy binary
  in phase1-runpod-plan.md §4 step 2: it runs in the test suite and in compose unchanged,
  and the proxy tests are the behaviour any replacement must pass. **Decided in M2: RunPod
  pods run this proxy too, not Caddy** (docs/phase1-m2-spec.md §9), as a pinned bundle:
  `loom-podproxy-bundle --out DIR` builds one tarball (the `loom-podproxy` wheel from
  `git archive HEAD` plus its locked dependency wheels) whose sha256 is committed in
  `config/serving-artifacts.lock` (CI checks it with `--check`); the manager's bootstrap
  ships it on SSH stdin, checks the sha256 and installs it into `/opt/loom/proxy-venv`
  with `pip install --no-index`.
- **On a serving pod** the manager writes `/etc/loom/proxy/{server.crt,server.key,ca.crt,
  token,allow}` (0600, owned by `loomproxy`, over SSH stdin only; `ca.crt` is the pod's
  client-trust bundle, the manager's `LOOM_POOLMGR_CA_BUNDLE` or else its signing CA,
  *M4-1*) and runs the proxy as
  `loomproxy` on `:8443` with `--token-file` and `--allow-ip-file` (one CIDR or address
  per line: `serving.yaml` `gateway_egress_cidrs`). **SIGHUP** reloads certificate, key,
  CA, token and allowlist from those files for new connections; open connections are
  kept. A reload is all or nothing: if any file fails to parse, the old configuration
  stays and an error is logged; an empty or blank allowlist file is a parse failure (at
  start: refuse to start), never "any source". The manager uses it to re-key a pod
  (adoption) and to renew its server certificate before expiry.
- Dev certificates (`loom-devcerts`: a local CA, a gateway client certificate, a server
  certificate and a token per pod, and `--client loom-poolmgr`, the manager's client
  certificate) go into `.dev/certs`, gitignored; never committed. In compose (M2) the
  manager signs its local pods' server certificates with that CA's key and makes up each
  pod's token; the replica URL is `https://poolmgr:<port>`, its `server_name` the pod id.

## 10. Model pools and "model temporarily unavailable"

Decided 2026-10-31: models run on demand, and when no GPU of the model's own config is
available there is no fallback. A request to a model with no ready replica returns
**503 `model_unavailable` with `Retry-After`** at once; the gateway never queues it.

`loom:pool:<model>` (`loom_platform.pool.PoolState`):

| `state` | Gateway | Retry-After |
|---|---|---|
| `ready` with replicas | Route (least in-flight) | |
| `warming` | 503 "starting up" | `retry_after_s` (remaining cold-start estimate; with reason `adopting`, a restarted manager re-keying running pods: 15 s) |
| `cold` or no hash | `request_wake(model)`, then 503 "starting up" | `retry_after_s`, else the model's cold-start estimate: `cold_start_estimate_s` in `config/serving.yaml` (8B 240 s, 70B 450 s from the measured cold starts), 300 s for a model not there or with no file (`LOOM_SERVING_YAML`, §2). A file that exists but fails validation is a config error: the gateway refuses to start (fail fast), it never falls back |
| `unavailable` | `request_wake(model)`, then 503 "no GPU capacity" | `retry_after_s` (default 300) |

`replicas` is a JSON list of `{id, url, server_name, token}`. The gateway reads the hash
per request (or caches it for at most 1 s).

`reason` (from M2; `PoolState.reason`) says why a pool is `unavailable`: `crash_loop`,
`spend_cap`, `price_too_high`, `not_configured` or `no_capacity`. *(M4, 2026-12-06)* A
`warming` pool carries `adopting` (`loom_platform.pool.REASON_ADOPTING`) while a restarted
manager adopts the model's running pods (below). It is absent otherwise, and a hash
written without it (M1 code, poolsim) has none. `set_pool` writes the whole
hash, so a rewrite without a reason clears an old one. The gateway only logs it (the
`pool_state` and `pool_reason` fields of the `rejected` line of a 503) and counts it:
`loom_gateway_model_unavailable_total{model,state,reason}` (`reason="none"` when the pool
gives none).

**Wake on `unavailable`** (from M2): the gateway calls `request_wake` for an `unavailable`
model too (one `SET NX`, after reserve like every 503, so rate-limited the same way). The
pool manager treats a live wake key as demand and retries `no_capacity` on its backoff
schedule while the key lives; it ignores the wake for the other reasons, which need an
admin. The client's answer is unchanged.

**Writer: the pool manager** (M2, `loom-poolmgr run`, single writer by a Postgres
advisory lock; docs/phase1-m2-spec.md §5, §7). Every tick it rewrites each configured
model's hash from its pod records, evaluating in this order:

| Condition | `state` | `retry_after_s` | `reason` |
|---|---|---|---|
| >= 1 `ready` pod | `ready`, replicas = the ready pods | 0 | |
| *(M4)* a `ready` pod being adopted after a restart | `warming` | 15 (`ADOPTING_RETRY_AFTER_S`) | `adopting` |
| crash loop, spend cap, price too high, not configured | `unavailable` | `capacity.unavailable_retry_after_s` (300) | `crash_loop` / `spend_cap` / `price_too_high` / `not_configured` |
| last create answered no capacity, nothing in flight | `unavailable` | the next `capacity.backoff_s` step | `no_capacity` |
| a pod is `creating` or `bootstrapping` | `warming` | `max(15, cold_start_estimate_s - elapsed)` | |
| otherwise | `cold` | `cold_start_estimate_s` | |

A servable model missing from `serving.yaml` is written `unavailable` / `not_configured`.

**Restart gap** *(M4, 2026-12-06)*. A stopping manager writes nothing: while no manager
runs, each hash keeps its last state, and the gateway keeps routing a `ready` model to its
pods, which keep running with their old tokens (on the mock backend the pods are
processes of the manager's container and stop with it). The new manager's first publish,
before any re-key, takes every replica out; a model with a pod to adopt then says
`warming` / `adopting` / 15 s, ahead of any hold (the pod will be routed whatever the hold
says), until its first pod is adopted (re-key, lease, `/health`, one-token probe) and the
model is published `ready` at once. Every pod to adopt is marked before the manager fails
or terminates any other row, so such a row never publishes its model `cold` while a `ready`
pod of it waits. 15 s is the warming floor, about 4x the adoption time measured: the 8B's
three C19 restarts on release 9cf1e8d (2026-12-05, a real pod) took 3.8, 3.4 and 3.1 s from
the new manager's first log line to its `adopted pod` line (two SSH calls, one carrying the
~1 MB proxy bundle, then the two HTTPS checks; pods in parallel). The value cannot count
down because no tick runs during adoption, so a slow adoption tells each new client 15 s
again; one pod's adoption has 120 s in all (`ADOPTION_DEADLINE_S`; its calls' own timeouts
add up to 725 s), so clients hear 15 s for at most about 120 s. A pod whose adoption fails
or runs past 120 s is failed and terminated, and its model falls to the rows below (`cold`
with the cold-start estimate, which is then true, and the next request wakes it). `warming`
asks for no wake: a 503 during adoption starts no pod. The manager logs each adoption's
time (`adopted pod <id> (<model>) in <s> s`) and observes it in
`loom_poolmgr_adoption_seconds{model,result}` (`ok`, `failed`). Before M4 the model said
`cold` with `cold_start_estimate_s` (8B 240 s, 70B 450 s) through adoption.
Demand is a live wake key, or a ready model with a request within its `idle_stop_s`:
one in flight on a pod (`vllm:num_requests_running` > 0 on a tick), or one settled, seen
as a change in `loom:pool:<model>:last_request` between two ticks (`settle.lua` stamps it,
§6). Idle time runs from the tick that saw the demand. A stamp present when the manager
starts is not demand (adopted pods count as demand by themselves). The usage stream is not
a demand signal: billing trims each event right after storing it, usually before the
manager's next tick (found by the M2 acceptance's idle check in CI). A ready pod idle that
long is removed from the hash first, then drained and terminated. Admin: `loom-poolmgr status|warm|drain|stop|
reset` (services/poolmgr/README.md).

**Mock backend outside dev** *(M3)*: the production box runs the manager with `provider:
local` (the bench mock behind `loom-podproxy`, as in compose) and
`LOOM_POOLMGR_MOCK_BACKEND=true` (§2), with `LOOM_ENV` unset, so every other production
check stays on. Its serving file is `deploy/serving.m3.yaml` (`provider: local`, the
committed models and timings, `gateway_egress_cidrs` = the compose subnet `10.214.0.0/24`):
the serving mode `m3`. *(M4)* The modes `m4-8b` and `m4-70b` run `provider: runpod`
without the flag (docs/phase1-m4-spec.md §2 P10; docs/runbook-platform.md §13).
Gauges *(M3)*: `loom_poolmgr_ca_expiry_seconds` (seconds until the pod CA's `notAfter`,
set at start and each tick; alarm P3 at 30 days; the refusal at
`server_cert_renew_before_s` stays); `loom_poolmgr_pool_reason{model,reason}`, 1 for each
model's current `reason` and 0 for the others, rewritten each tick (alarm P2b on
`spend_cap`); `loom_poolmgr_mock_backend`, 1 with the flag. Histogram *(M4)*:
`loom_poolmgr_adoption_seconds{model,result}`, one pod's adoption by a restarted manager
(`ok` or `failed`; "Restart gap" above); no alarm reads it.

**M1 simulation** (`poolsim`, now a test tool under the compose profile `poolsim`; never
run it against the manager's Redis): seeds every servable model as `ready` with the one mock
pod replica. Simulated on-demand behaviour, for the tests and demos: setting a model
`cold` makes the next request return 503 and publish a wake; poolsim moves it to `warming`
(`retry_after_s` counting down) and to `ready` after `LOOM_POOLSIM_COLD_START_S` (default
20 s); setting `unavailable` simulates no capacity. From M2 the pool manager writes the
same hash. Commands: `loom-poolsim set <model> ready|warming|cold|unavailable
[--retry-after-s N]`, `loom-poolsim status`. `cold` carries `retry_after_s` = the
simulated cold start; `ready` carries 0; a wake for an `unavailable` model is ignored (the
wake key expires on its own). Optional `LOOM_POOLSIM_IDLE_STOP_S` moves a ready model with
no usage events for that long to `cold`; poolsim reads `loom:usage` with `XREAD` (no
consumer group), so it never takes events from billing.

## 11. Errors

OpenAI shape: `{"error": {"message", "type", "param", "code"}}` (`loom_platform.errors`).
Clients branch on the status; `code` gives the reason.

| Status | type | code | When |
|---|---|---|---|
| 400 | `invalid_request_error` | `invalid_request`, `context_length_exceeded`, `duplicate_request`, `unsupported_parameter` | Bad body, over the caps, a parameter outside the allowlist (§8 step 2, `param` names it), engine 4xx passed through |
| 401 | `invalid_request_error` | `invalid_api_key` | Missing, malformed, unknown or revoked key |
| 402 | `insufficient_quota` | `insufficient_balance`, `key_spend_limit` | Reservation refused for money |
| 403 | `permission_error` | `org_pending_approval`, `org_suspended` | Org not active |
| 404 | `invalid_request_error` | `model_not_found` (`param: "model"`) | Unknown, unpriced or disabled model |
| 413 | `invalid_request_error` | `request_too_large` | Body over `LOOM_MAX_BODY_BYTES` |
| 429 | `rate_limit_error` | `rate_limit_exceeded`, `concurrency_limit_exceeded` | Limits; `Retry-After` in seconds |
| 502 | `server_error` | `upstream_lost` | Pod lost before any byte reached the client, retry used up; *(wave 2)* also no answer within `LOOM_REQUEST_TIMEOUT_S` of receipt. Billed nothing (usage event `error`). A non-streaming request cut at the timeout is billed an estimate (§6 "Shutdown"): usage event `aborted`, cost in `X-Loom-Cost-Micros` / `X-Loom-Cost-USD` |
| 503 | `server_error` | `model_unavailable` | §10; `Retry-After` in seconds |
| 503 | `server_error` | `balance_unavailable` | *(wave 2)* the org's balance could not be loaded into Redis, or Postgres failed while loading it, including the pool held back by the deferred role check (§8 step 3); `Retry-After: 1`; no reservation, no usage event |
| 503 | `server_error` | `service_unavailable` | Redis unreachable or frozen past `LOOM_REDIS_SOCKET_TIMEOUT_S` during auth, reserve or the pool check (§6 "Settle spool"); Postgres unreachable during auth for a key not cached in Redis, including the pool held back by the deferred role check (§3 "Roles"; a failed balance load is `balance_unavailable`); `Retry-After: 1`; nothing reserved. A reserve that may have run is released in the background; one that never reached Redis, or that fails while 1,000 releases run, is not (§6 "Settle spool") |
| 503 | `server_error` | `server_shutdown` | Only as a stream's last error chunk: the gateway is shutting down (§6 "Shutdown"); the tokens received from the engine are billed; retry |
| 400 | `invalid_request_error` | `client_too_slow` | Only as a stream's last error chunk (the HTTP status is already 200): the client fell more than `LOOM_STREAM_BACKLOG_BYTES` behind the engine and the stream was cut (§9 "Stream reading"); the tokens received from the engine are billed (usage event `aborted`) |

Mid-stream failures end the stream with `data: {"error": {... "code": "upstream_lost"}}`
and `data: [DONE]` (`ApiError.sse_chunk`).

## 12. Cost in responses

| Header | Value | When |
|---|---|---|
| `X-Loom-Request-Id` | request uuid (= `usage_events.id`) | always |
| `X-Loom-Price-Version` | `<input>:<cached input>:<output>` micro-dollars per 1M | after model lookup |
| `X-Loom-Max-Cost-Micros` | the reservation | after reserve |
| `X-Loom-Cost-Micros` | the charge, integer | non-streaming responses, and the 502 of a non-streaming request cut at the timeout (the estimate billed) |
| `X-Loom-Cost-USD` | the charge in dollars, 6 decimals (`0.000261`) | same as `X-Loom-Cost-Micros` |

Headers of a streamed response leave before the cost is known, so a stream carries the
charge in its final usage chunk as `usage.cost_micros` (when the client asked for usage);
it is always in the usage API. The gateway lists these headers in
`Access-Control-Expose-Headers`.

### Public model list *(wave 2)*

`GET /v1/models` and `GET /v1/models/{id}` need no key (the web app's Models page and
playground read them; the web app falls back to `loom:pool:*` in Redis only when the
gateway is down). They list the servable registry rows (`pricing.servable`) in OpenAI's
list shape, with Loom fields added; OpenAI SDKs ignore the extra fields:

```json
{"object": "list", "data": [{
  "id": "qwen3-8b", "object": "model", "created": 0, "owned_by": "loom",
  "display_name": "Qwen3 8B", "context_length": 32768, "quantization": "none",
  "status": "preview",
  "capabilities": {"tools": true, "json_schema": true, "vision": false, "reasoning": true},
  "pricing": {"currency": "USD", "price_version": "77000:77000:368000",
              "input_per_mtok_micros": 77000, "cached_input_per_mtok_micros": 77000,
              "output_per_mtok_micros": 368000, "input_per_mtok_usd": "0.077000",
              "cached_input_per_mtok_usd": "0.077000", "output_per_mtok_usd": "0.368000"},
  "availability": {"state": "ready", "ready_replicas": 1, "retry_after_s": null}
}]}
```

`status` is the registry status; `availability.state` is the pool state (§10: `ready`,
`warming`, `cold`, `unavailable`; a `ready` hash without replicas shows as `cold`),
`ready_replicas` counts replicas only when `ready`, and `retry_after_s` is null when
routable. Prices are integers in micro-dollars per 1M tokens plus 6-decimal dollar
strings. An unknown id is 404 `model_not_found`.

## 13. Open for the user or the next agents

- **Reservation of a chat request without `max_tokens`** (user decision, open): it
  reserves for the 16,384-token cap, so a low-balance account is refused such a request
  even when its real cost would fit. Unchanged by the long-prompt fix (§6 step 2), which
  only lowers what is sent to the engine.

- **Auth.js with uuid ids**: verify on the installed `@auth/pg-adapter` (web agent).
- **Mock `continuous_usage_stats`**: done (§9). Cached tokens of an aborted stream are
  unknown (as in vLLM); exact while cached input is priced as input.
- **Streams billed what was received, not what was forwarded** (the user's M4 decision
  Q4, 2026-12-01; §9 "Stream reading"): built; M1 item a checks it on the mock (part
  1a hang-up, part 1b slow reader), M4's C5 on the GPUs. The recorded Q4 wording "the
  engine's counter delta" is enforced as "the latest usage received", with the unbilled
  residual bounded (§9); the user is to confirm that rewording. Behaviour change: a
  client more than `LOOM_STREAM_BACKLOG_BYTES` behind (about 700 plain chunks, about 170
  with top-20 logprobs) has its stream ended (`client_too_slow`).
- **Pod proxy on RunPod**: closed in M2: the Python `loom-podproxy`, shipped as a pinned
  bundle and reloaded with SIGHUP (§9; docs/phase1-m2-spec.md §9, decision 1). Whether
  the pinned vLLM image's Python can install it is checked in M4's smoke.
- **Row-level security**: deferred; org-scoped queries and cross-tenant tests for now.
- **Gateway image size**: `loom-platform` depends on `loom-bench` for the registry,
  which pulls numpy, scipy and pyarrow. Splitting the registry into its own small
  package is a later refactor.
- **Non-streaming requests cut at the timeout** are billed an estimate, not the engine's
  count (§6 "Shutdown"). An exact bill means streaming from the engine internally, which
  first needs a quality-gate run on vLLM's streaming tool-call and reasoning parsers (user
  decision).
- **Google email linking**: kept on (`LOOM_GOOGLE_EMAIL_LINKING`, verified emails only);
  whether to keep it at all is a user decision.
- **Disputes won** (`charge.dispute.closed`, status `won`) do not reinstate the credit
  taken back yet; an admin adjustment does (decided for M3, test mode: M3 §15 D5).
  Automatic reinstatement is a live-mode prerequisite (phase1-runpod-plan.md §13, LM6).
- **Stripe webhook subscriptions**: closed in M3: the endpoint subscribes to the five
  event types listed in §7 "Stripe webhook".
