# gateway

`loom_gateway`: the OpenAI-compatible public API (FastAPI on uvloop + httptools). Built on
`loom_platform`; the contracts it implements are in
[docs/phase1-contracts.md](../../docs/phase1-contracts.md) (§6 reserve/settle, §8 request
order, §9 pod contract, §10 pools, §11 errors, §12 cost headers).

| Endpoint | |
|---|---|
| `POST /v1/chat/completions` | Streaming (SSE) and non-streaming; `tools`, `response_format` and sampling parameters pass through |
| `POST /v1/completions` | Same; without `max_tokens` it sends OpenAI's default of 16 explicitly |
| `GET /v1/models`, `GET /v1/models/{id}` | Servable registry rows: context length, prices (micros and USD per 1M), registry status, pool availability. No key needed |
| `GET /health`, `GET /ready` | Liveness; readiness pings Redis |
| `:9100/metrics` | Prometheus (`loom_gateway_*`), never on the public port |

Run: `python -m loom_gateway` (settings from `LOOM_*`, see `settings.py`), or the image:
`docker build -f services/gateway/Dockerfile -t loom-gateway .` from the repository root.
Outside `LOOM_ENV=dev` (unset means prod) it refuses to start with a Redis URL without a
password or TLS, a Redis that may evict (`maxmemory-policy` not `noeviction`, when
`CONFIG GET` is allowed), without `LOOM_SETTLE_SPOOL_PATH`, without `LOOM_POD_CA_CERT`,
the client certificate and key, a non-default `LOOM_CORS_ORIGINS` and a database password
other than compose's, and it never dispatches to an `http://` replica.

## Per request

1. 413 declared body size, 401 key format, auth record: in-process copy (at most 1 s and
   never past its Redis entry), Redis (`LOOM_AUTH_CACHE_TTL_S`, unknown keys too),
   Postgres (at most 4 lookups at a time). `LISTEN loom_auth_changed` drops cached records
   on commit, so revocation and suspension take milliseconds; the TTL alone bounds them at
   4 s. Only then is the body read (413 over the cap). `last_used_at` is written in the
   background, at most once a minute per key.
2. 404 model, 400 validation (`max_tokens` over `LOOM_MAX_TOKENS_CAP`, `n`, `best_of`, ...),
   400 `unsupported_parameter` for anything outside the parameter allowlist (OpenAI's
   parameters plus a few vLLM sampling extras; `chat_template_kwargs` only
   `enable_thinking`).
3. One `reserve.lua` call (402/429), loading the org from Postgres and retrying once on
   `noinit`.
4. 503 `model_unavailable` with `Retry-After` unless the model's pool is `ready` (a cold
   or unavailable model also gets a wake request; a cold model's Retry-After defaults to
   its `cold_start_estimate_s` in `config/serving.yaml`; a `warming` pool with reason
   `adopting`, a restarted pool manager re-keying running pods, says 15 s). No fallback to another model or GPU type. The 503
   releases the reservation (`release.lua`: tpm refunded, the rpm token stays spent, no
   usage event), so only a request with the balance and rate limit to run can wake a GPU.
5. Dispatch over mTLS (client certificate, pod CA, server name = pod id, TLS 1.3,
   `X-Loom-Pod-Token`) on pooled HTTP/1.1 connections, kept 60 s idle (below the pod
   proxy's 75 s), with TCP keep-alive and a 20 s `TCP_USER_TIMEOUT` on Linux so a pod
   that vanishes silently fails its connections in about 20 s rather than at the request
   deadline, to the replica with the fewest open requests; a replica that just
   failed goes last. Retry once on another replica, only before the first byte reaches the
   client.
6. One `settle.lua` call when the response ends, which appends the usage event. Streams
   ask the engine for usage on every chunk and bill what the gateway received from the
   engine, whether or not it reached the client (the engine's final usage, or the prompt
   plus each choice's last running count, as vLLM counts per choice with `n > 1`). The
   upstream is read independently of the client: a client that stops reading cannot make
   the engine run ahead of what is billed, and one more than `LOOM_STREAM_BACKLOG_BYTES`
   (256 KiB) behind is cut with a `client_too_slow` error chunk, which stops the engine
   (contracts §9 "Stream reading"; the user's M4 decision Q4). Once the engine's `[DONE]`
   is read, the rest of the upstream body is read in the background (at most 1 s and
   64 KiB) so the pod connection goes back to the pool; every other end of a stream
   closes the upstream at once, which aborts the engine's request.

A chat request without `max_tokens` is sent the cap; if the engine refuses that for the
context (a long prompt), it is resent once with `max_tokens = context - prompt tokens`
from the engine's `/tokenize`, under the same reservation.

Redis outages: a settle Redis refuses is fsynced to `LOOM_SETTLE_SPOOL_PATH` and replayed
until Redis accepts it (idempotent by request id; `loom_gateway_settle_spool_depth`); new
requests get 503 `service_unavailable` within `LOOM_REDIS_SOCKET_TIMEOUT_S` (2 s).

Shutdown (SIGTERM): stop accepting, give in-flight requests `LOOM_SHUTDOWN_GRACE_S`
(10 s), then cut open streams with a `server_shutdown` error chunk and `[DONE]`, billing
the tokens received from the engine and releasing their reservations at once; exits
within about the grace + 8 s. Orchestrator stop timeout: 30 s (contracts §6 "Shutdown").

Cost: `X-Loom-Request-Id`, `X-Loom-Price-Version`, `X-Loom-Max-Cost-Micros` on every
admitted response; `X-Loom-Cost-Micros` / `X-Loom-Cost-USD` on non-streaming ones;
`usage.cost_micros` in the response body and in a stream's final usage chunk.

Logs are JSON lines with ids, model, status, tokens, cost and timings. Prompts,
completions, keys and headers are never logged. Each dispatched request's `request` line
also has the upstream timing (contracts §9 "Network timing"): `pre_dispatch_ms`,
`upstream_sent_ms`, `upstream_wait_ms`, `upstream_headers_ms`, `upstream_first_byte_ms`,
`upstream_first_token_ms`, `first_token_sent_ms`, `upstream_connect_ms`,
`upstream_new_connection`, `upstream_connects`, `upstream_min_rtt_us` and
`upstream_local_port` (which connection carried it); gated figures are computed from
these, not from the matching histograms.

Each failed upstream attempt logs `upstream attempt failed` with `request_id`, `model`,
`replica`, `error` (the exception's class, or `status 502`, `bad JSON`, `timeout`) and,
so that a rejected pod certificate reads differently from a refused connection
(`loom_gateway/upstream_error.py`): `reason` (the message and what it wraps, at most 600
characters, the pod token and raw protocol bytes cut out), `tls` (`verify_failed`,
`peer_alert`, `tls_error` or null), `tls_reason` (OpenSSL's code), `trust` (a trust
failure) and `probe` (false). A pod CA rollover's trust scan filters CloudWatch with
`{ $.msg = "upstream attempt failed" && $.trust IS TRUE }`. Its positive control is the
trust probe (`loom_gateway/trust_probe.py`): a file `trust-probe` holding
`{"url": "https://<host>[:port]/...", "server_name": "<name>"}` in the settle spool's
directory makes the gateway send one GET through its upstream client (pod TLS context, no
pod token) and log the result as the same line with `replica` `trust-probe` and `probe`
true (`docs/runbook-pod-ca.md`, "Trust scan, every rollover").

## Tests

```
docker compose up -d postgres redis
uv run pytest services/gateway/tests
uv run pytest -n 0 -m perf services/gateway/tests/test_gateway_overhead.py -s   # prints the overhead
```

The fake engine (`tests/gateway_testkit.py`) is vLLM-shaped, serves mTLS with test
certificates generated per session, honours `continuous_usage_stats`, and injects
failures (status codes, dropped connections, delays).
