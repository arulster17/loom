# RunPod REST v2 migration

Status: spec, 2026-12-03, branch `runpod-api-v2` (from `main` f47b705). Inputs: the
handoff `.claude/runpod-v2-migration-handoff.md` and the user's four answers of
2026-12-03 (scope plus a reaper alarm; read-only live reads; Terraform applies after merge
need a new yes; one paid `runpod-smoke` up to $2.25 after merge). Sources, read as data:
RunPod's OpenAPI document "Runpod REST API", `info.version` 2.0.0, fetched 2026-12-03 from
`https://api.runpod.io/v2/openapi.json` (527,256 bytes, sha256
`ee63b7d169e48cfdd7bc7caf28c0c595c07bea8e9507c73cea67cbee6aa8f180`), called "the spec"
below; RunPod's mapping note `rest-v1-to-v2.md` ("the note"); read-only live calls with the
bench account key on 2026-12-03 ("live"). Where the note and the spec disagree, the spec
wins; where the spec and live disagree, live wins. Fact-checked the same day by three
independent checks (against the spec and live data, against the code, and for safety and
the user's requirements); the decisions that changed are listed in §10. Updated later on
2026-12-03 with two inputs from the main session: the live queued-pod 404 text (D3, D8)
and the user's choice to add a bench "reaper not running" alarm (D15). Updated again after
the review of the built branch: a 2xx create answer Loom cannot use is ambiguous everywhere
and counted in poolmgr (D2, D10), `bench reap` reports a failed terminate (D8), the closed
copies close the pod's nested objects (D14), and a third bench alarm mails on a Loom-named
queued pod (D15 (c)); §10 item 33. Post-merge (corrected 2026-12-05): the four paid
smokes of 2026-12-04 exercised the v2 paths one by one; no end-to-end smoke pass yet (§9
step 7, which lists what was never seen live and what can close it).

## 1. Problem and scope

`rest.runpod.io` is gone (NXDOMAIN); RunPod's REST API is now `https://api.runpod.io/v2`.
Every Loom REST call to RunPod fails today:

- The bench client (`bench/src/loom_bench/providers/runpod_api.py:33`, `REST_URL =
  "https://rest.runpod.io/v1"`), and through it `bench run`/`bench reproduce`/`bench reap`,
  the pool manager (`services/poolmgr/src/loom_poolmgr/runpod.py:22-29` imports it) and the
  M4 driver's pod scripts (`services/devstack/src/loom_devstack/m4_pod_ops.py:43-51`).
- Both reaper Lambdas, which share `bench/src/loom_bench/providers/runpod_reaper_lambda.py`
  (`REST_URL` at :50). `loom-bench-runpod-reaper` has failed every run since about
  2026-11-15 with `URLError(OSError(16, 'Device or resource busy'))` on `GET /pods`, and no
  alarm caught it.

Nothing can create a pod, so there is no surprise spend, but the bench, the FP8 smoke and M4
are blocked. GraphQL (`https://api.runpod.io/graphql`) still answers.

Scope (user, 2026-12-03): move every v1 REST user to v2; add a CloudWatch alarm that mails
ops when the bench RunPod reaper keeps failing, and (added by the user later the same day)
a second one when it stops running; confirm the platform's P1 alarms cover the serving
reaper. Out of scope: adopting `POST /v2/pods/{id}/exec`, moving `gpu_stock` or
the M4 GPU runtime read off GraphQL, creating network volumes, the EC2 reaper's alarms.

## 2. What v2 looks like (the parts Loom uses)

**L** = verified live 2026-12-03 (read-only, bench key, raw responses kept in the session
scratchpad); **S** = from the spec only.

### 2.1 Host, auth, errors, limits

| Fact | Source |
|---|---|
| Base `https://api.runpod.io/v2`; paths `/pods`, `/pods/{id}`, `/network-volumes`, `/queued-pods`. `GET https://api.runpod.io/v1/pods` answers 404 `{"message":"Not Found"}` (`application/json`, an API Gateway body, not problem+json). | L |
| `GET /v2/pods/` (trailing slash) answers 301 to `/v2/pods`. Neither httpx (default) nor the reaper's opener (`runpod_reaper_lambda.py:88-95`) follows redirects, so paths must never end in `/`. | L |
| Auth is `Authorization: Bearer <key>` only, scheme case-sensitive. A raw key, lowercase `bearer`, `?api_key=` or no header all answer 401 `{"detail":"missing bearer token",...}`; a bad key 401 "Subject token is invalid or expired". Loom's headers already match (`runpod_api.py:161-165`, `runpod_reaper_lambda.py:131-135`). | L |
| Keys are scoped (`pods:read/write`, `volumes:read/write`, `catalog:read`, ...; each operation's `x-runpod-scope`); a missing scope is 403. The bench key passed every read scope tried (`pods`, `volumes`, `catalog`, `account`, `billing`: 200s), which suggests an all-access key; the two serving-account keys were created with permission "All" (handoff). Write scopes of any key: not observed. | S, partly L |
| Every 4xx/5xx from a `/v2` route is `application/problem+json` `{title, status, detail, errors?, code?}`. Live bodies carried `errors` on validation failures and never `code`. The two exceptions seen are off `/v2` routes: the trailing-slash 301 (an HTML body) and the `/v1` 404 (`application/json`). | L |
| 404 texts: unknown pod `{"detail":"pod not found","status":404,"title":"Not Found"}`; unknown volume `"network volume not found"`; unknown queued pod `{"detail":"queued pod not found","status":404,"title":"Not Found"}` (`GET /v2/queued-pods/zz9madeup0001`, a made-up id, read live 2026-12-03 with the user's yes); unknown route `"The requested path was not found."` (also problem+json). A wrong base path and a missing resource differ only in `detail`. The spec's generic 404 example is `"resource not found"`; a 404 also means "not accessible to the caller". | L, S |
| Rate limits per user, all `/v2` routes: 180/min, 7200/h, 86400/day (`ratelimit`, `ratelimit-policy` headers). A 429 carries `Retry-After` in integer seconds. | L (limits), S (429) |
| `POST /v2/pods` bodies over 102,400 bytes get 413. | S |
| No idempotency key on pod create. | S |

### 2.2 Lists and pagination

| Fact | Source |
|---|---|
| `GET /v2/pods` → `{"pods": [...], "pagination": {"hasNextPage": bool, "nextCursor": str\|null}}`; `/v2/network-volumes` → `{"networkVolumes": [...], "pagination": ...}`; `/v2/queued-pods` → `{"queuedPods": [...], "pagination": ...}`. All three empty on the bench account. | L |
| `Pagination` has exactly `nextCursor` and `hasNextPage`, both required; "every response carries it". Newest first. `limit` 1..1000, default 1000; `cursor` = the previous `nextCursor`, verbatim, valid only for the operation and parameters that issued it. | S, L |
| Walk traced on `/v2/catalog/templates` (26 items): pages of `limit`, last page `hasNextPage:false, nextCursor:null`, no empty trailing page on an exact multiple. A bad or foreign cursor on `/v2/pods` is 422 `"Invalid pagination cursor"`; `limit=0`/`1001` and `filters=notjson` are 422. | L |
| Unknown query parameters (`?name=`, `?foo=`) are accepted with 200, not rejected (live, on an empty account, so "ignored" itself is not observable there); the note says they are ignored and a forgotten filter "returns everything". `listPods` defines only `includeClusterPods`, `filters`, `cursor`, `limit`: there is no `name` parameter and no server-side filter except tags (`filters`). | L, note, S |
| The three list operations may answer 413 `ResponseTooLargeError` ("Request fewer items and retry; on paginated operations, lower `limit`"); the cap is not stated. Each Loom pod echoes its ~6 KB start script in both `args` and `cmd`. Whether a Loom account can reach the cap is unknown (unlikely at its size). | S |
| `GET /v2/pods` hides cluster member pods unless `includeClusterPods=true` (accepted live, 200). | S, L |
| In list results `runtime` and `ssh.direct` are always null; ports and IPs come only from `GET /v2/pods/{id}`. A deleted pod no longer appears in `listPods`. | S |
| Catalog lists (`/v2/catalog/gpus`, `/v2/catalog/datacenters`) are not paginated and ignore `limit`. | L |

### 2.3 Pods

| Fact | Source |
|---|---|
| `Pod` requires `id, name, status, actions, image, args, disk, mounts, ports, env, registry, cloud, dataCenterId, cudaVersion, ssh, template, cost, locked, runtime, createdAt, startedAt, globalNetworking`; `gpu`, `cpu`, `cluster`, `cmd`, `entrypoint`, `tags`, `costCenter` optional. `Pod` is an **open** schema (no `unevaluatedProperties: false`), so an object carrying v1 keys next to v2 ones still validates; only `CreatePodRequest`, `CreateGpuConfig`, `Mounts` and a few mount schemas are closed. | S |
| `gpu` ("present for GPU pods; omitted from CPU pods") requires `id`, `vcpuCount`, `memory`; `count` is optional with `default: 1`. | S |
| `status` ∈ `PROVISIONING, STARTING, RUNNING, EXITED, ERROR, TERMINATED` (replaces v1 `desiredStatus`). A created pod starts `PROVISIONING`. | S |
| `cost`: float USD/h, "the pod's hourly compute rate", returned in every status ("a stopped pod isn't billed for compute, only for its volume disk": volume disk is billed apart from `cost`). Replaces `costPerHr`. Same scale as v1 (per pod, all GPUs): unverified, and a 1-GPU pod cannot show it (per pod = per GPU there); the catalog's `price` is per GPU. The spec has no multi-GPU example. | S |
| `dataCenterId`: string or null, "assigned by scheduler". No `machine`, no `location` anywhere on a pod. | S |
| `runtime.ports[]`: `{private?:int, public?:int\|null, type?:string, ip?:str\|null}`: no field is required and `type` has no enum (examples `http`; `tcp` only in the getPod example). RUNNING pods only, `GET /v2/pods/{id}` only. `ssh.direct.host` is "Hostname or IP". | S |
| `mounts`: object with optional `persistent {size>=10, path}`, `network [{volumeId, path}]` (≤4), `global [{volumeId, path?}]` (≤1), `external [{volumeId, path?}]` (≤1); `unevaluatedProperties: false`. | S |
| `cluster`: present only on cluster members; such pods cannot be deleted through `/v2/pods/{id}` (409). | S |
| `createdAt`: RFC 3339 (`2026-06-01T12:00:00Z`); live timestamps elsewhere carry optional milliseconds. Loom's parsers (`runpod_reaper.py:63-75`, `runpod_reaper_lambda.py:259-271`) already accept it through `datetime.fromisoformat` on Python 3.12. | S, L |
| Pod id format. The spec's examples disagree: `7h9k2m4n6p` (responses), `pod_abc123` (schema). The only real id seen: a billing record's `podId`, 14 lowercase letters and digits. Queued-pod ids are cuid-like (`clz1x9k4a0000qw3h8s7d2f1g`). Volume ids: `agv6w2qcg7`, `2q9m7x4c` / `vol_xyz` (examples only). | L (one id), S |
| GPU type ids in v2 are the same strings as GraphQL `gpuTypeId` (`NVIDIA H100 80GB HBM3`, `NVIDIA L40S`, ...). | L |
| Host CUDA versions (`GET /v2/catalog/gpus?include=AVAILABILITY&product=POD`): H100 SXM `13.2` only; L40S `12.4`, `13.2`; H200 `13.2` (12.9 full); RTX 6000 Ada `12.4`, `13.2` (13.0 full). | L |

### 2.4 Create, delete, queue

| Fact | Source |
|---|---|
| `POST /v2/pods` body `CreatePodRequest`, `unevaluatedProperties: false`: any unknown property (v1's `interruptible`, `computeType`, `imageName`, ...) is a 422 with `errors`. One GPU type per create (`gpu.id`); no fallback list. | S |
| `gpu.allowedCudaVersions` matches exactly ("a version no machine reports yields a capacity error rather than a fallback"); `gpu.minCudaVersion` (`^\d+\.\d+$`) is a numeric floor (12.11 > 12.2). A non-empty allowed set together with a floor is 400. | S |
| `dataCenterIds`: the field text says "Preferred data centers for placement", but the same document treats it as a restriction elsewhere: `QueuedPod.dataCenterIds` is "the data centers the deploy is limited to", the create description's 400 covers "this GPU and data center combination could not be placed", and RunPod's "region-constrained deploy loop" sample relies on it. Behaviour ambiguous, unverified. | S |
| `startSsh` (default false) injects `PUBLIC_KEY` with the account's registered keys, unless the request sets one. It "requires registered keys" (`PUT /v2/account/ssh-keys`); with none it does nothing (no error). Write-only. | S |
| Create answers: 201 Pod; 202 QueuedPod only when the body carries `queue`; 400 = a cross-field rule violation **or** no capacity, "capacity exhaustion currently carries no machine-readable code of its own, only a human-readable `detail`"; 402 balance; 403 no access to the pool; 409 `ConflictResponse`: account tier limits with a `code` (`GPU_CONCURRENCY_EXCEEDED`, `HIGH_PERFORMANCE_GPU_CONCURRENCY_EXCEEDED`, `CPU_CONCURRENCY_EXCEEDED`, ...; "new values may be added", treat an unknown one as unresolvable) or other reasons without a `code` (a full queue, only with `queue`); 413; 422; 429; 5xx "transient". The spec gives **no example of the capacity `detail` text**; its only 400 example `detail` is the generic `"request could not be processed"`. RunPod's sample retries 429 (after `Retry-After`) and 5xx in place. | S |
| The 201 example shows `mounts: {"persistent": {"size": 20, "path": "/workspace"}}` while its request example sends no `mounts`; it also shows a `template` id the request did not send, so the two examples are not one exchange. The default when `mounts` is omitted is not stated. | S |
| `DELETE /v2/pods/{id}`: 204 no body; 404; 409 for cluster members. `POST /v2/pods/{id}/action {"action": ...}` replaces v1 `/stop`/`/start`. | S |
| `DELETE /v2/network-volumes/{id}`: 204; 404; 409 "created less than five minutes ago". `NetworkVolume` has no `createdAt`; its data center field is `dataCenter`. | S |
| `GET /v2/queued-pods` lists every queued pod whatever its status; `DELETE /v2/queued-pods/{id}` cancels, 204 even if already resolved, so its 404 means an id the account does not hold (any more). The queued-pod 404 body is `{"detail":"queued pod not found","status":404,"title":"Not Found"}` (L: `GET /v2/queued-pods/zz9madeup0001`, 2026-12-03; the `DELETE` was not sent, the spec gives both operations the same 404 response). A queued pod becomes a real pod with the requested `name` when capacity appears (scheduler retries about every 5 min for up to 30 days). | S, L (404 text) |
| `POST /v2/pods/{id}/exec` exists (argv, timeout 1..25 s). Noted, not adopted. | S |

### 2.5 GraphQL (stays)

| Fact | Source |
|---|---|
| `myself`, the `gpu_stock` query (`runpod_api.py:256`) and `GPU_RUNTIME_QUERY` (`m4_pod_checks.py:384-387`) work; a missing pod gives `{"data":{"pod":null}}`. | L |
| Validation errors are HTTP 400 `{"errors":[...]}` (not 200); a bad key 401 `{"error":{}}`; no auth gives 200 with null data. | L |
| Introspection is disabled. `podTerminate` **still exists** with argument `input: PodTerminateInput!` (verified live 2026-12-03 with the user's yes: `mutation { podTerminate }` with no arguments answered 400 GRAPHQL_VALIDATION_FAILED "argument \"input\" of type \"PodTerminateInput!\" is required"; a made-up mutation answered "Cannot query field"; validation only, nothing executed). Our text `podTerminate(input: {podId: $podId})` fits. Whether it accepts the pod-scoped key is **unverified** (M4 C15). | L |
| The REST datacenter catalog lists 36 datacenters against GraphQL's 53; for L40S and H100 every GraphQL-stocked datacenter is also in the catalog, and the levels agree on all 62 common (datacenter, GPU) pairs. | L |

## 3. Decisions

Each was made by the main session; the reason and the check against the spec and the code
follow. Where this spec adds a rule the main session did not state, it says "added here".

**D1. CUDA: keep the field, send a floor.** `allowed_cuda_versions` keeps its name, type
(`list[RunpodCudaVersion]`, `experiment.py:146-148`; `Placement`, `serving.py:68-84`) and
values (`["13.0"]` in every config: `config/serving.yaml:18`, `deploy/serving.m3.yaml:18`,
`deploy/serving.m4-70b.yaml:16`, `deploy/serving.m4-8b.yaml:16`, the bench default), so no
config hash (`experiment.py:805` puts it in the hardware dict) and no stored fixture
(`bench/tests/runpod/fixtures/reproduce_7a8237d0/`) changes. The create body sends
`gpu.minCudaVersion` = the lowest listed version, compared as `(major, minor)` integers,
and never `gpu.allowedCudaVersions`. Reason: v1 treated `"13.0"` as "13.0 and newer
drivers" (`experiment.py:126-128`); v2's allowed set matches exactly, and today no H100 host
reports 13.0 (§2.3), so an exact `["13.0"]` would make every H100 and L40S create a
"capacity" refusal. `minCudaVersion` takes `^\d+\.\d+$`, which every `RunpodCudaVersion`
value matches. The `RunpodCudaVersion` Literal stays as the set of floors Loom accepts:
widening it is a separate decision, the pinned images need 13.0, and keeping it leaves
`test_runpod_cuda_versions_outside_runpods_list_fail_at_load`
(`bench/tests/runner/test_experiment.py:407-413`) and the platform validator unchanged (so
`docs/phase1-contracts.md` needs no change). Its comments (`experiment.py:126-128`,
`:143-145`, `serving.py:76-77`, the test's comment at :409-410) are rewritten to say what v2
does. `docs/how-to/add-gpu-type.md:152-153` changes in meaning and is updated.

**D2. Create errors.** A create refusal is `no_capacity` only when the status is 400, the
path is `/pods`, and the problem+json `detail` matches

```
no instances currently available|not enough free gpus|no longer any instances
|could not be placed|no capacity|insufficient capacity|out of capacity
```

(case-insensitive; the v1 phrases kept, plus the create operation's prose "could not be
placed" (a description, not an example `detail`) and two plain capacity phrases; the spec
has no example capacity text, so the live text is unknown until a refusal is seen; its
generic 400 example `"request could not be processed"` must not match). Every other 4xx is a hard error that is never retried and
never waited out: 400 rule violations, 402, 403, 404, 409 (any `code`), 413, 422. A 5xx is
**not** capacity in v2 (dropped from today's rule, `runpod_api.py:61-66`): the spec moved
capacity to 400 and calls 5xx transient, and a 5xx may mean the create went through, so it
stays "ambiguous": find the pod by name and terminate it (bench `runpod.py:441-443`,
poolmgr `runpod.py:139-155`). Keeping "5xx + capacity text" would also let poolmgr skip that
cleanup (`runpod.py:137` checks `no_capacity` first). The regex is narrow on purpose: a
missed capacity refusal fails loudly with its full detail (bench: the run stops; poolmgr:
`create_failed` with backoff), while a rule violation read as capacity would wait silently
(bench up to `capacity_wait_s` 1800 s; poolmgr indefinitely). Every 400 on a create is
logged at WARNING with its whole `detail` and `errors`, so the first real refusal shows the
text to add. `RunpodApiError` keeps the raw body in `.detail` and builds its message from the
parsed `detail`, `errors` and `code` (each capped at 2000 characters), redacting only the
key. 409 `GPU_CONCURRENCY_EXCEEDED` and friends are hard errors: an account tier limit does
not clear on the stock-wait time scale, and the manager's existing `create_failed` path
already backs off; the `code` is in the message. **202** is a hard error: Loom never sends
`queue`, so it means the API did something Loom did not ask for; `create_pod` cancels the
queued pod (`DELETE /v2/queued-pods/{id}`, best effort) and raises; the reaper (D8) is the
backstop for any queued pod that remains. Any other 2xx than 201, and a 201 whose body is
not JSON or has no pod `id`, is also an error. Every such 2xx Loom cannot use is
"ambiguous" like a 5xx: a pod may exist (a 202's entry may already have become one), so
both the bench `_create` (`runpod.py`) and poolmgr's `_create` (`poolmgr/runpod.py`) find
the pod by name and terminate it before raising. Unlike a timeout or a 5xx it repeats on
every attempt, so poolmgr counts it toward `crash_loop` as `create_unusable` (D10). Added
here: a 429 on a create **is** retried (D11), because rate limiting happens before any
deployment processing (the spec's 413 text: "after authentication and rate limiting, before
deployment processing"), so a 429 create made nothing; RunPod's own create sample retries a
429 in place after `Retry-After`. If that inference were ever wrong, a duplicate pod carries
Loom's name and the existing backstops end it (poolmgr terminates managed orphans it lists,
`manager.py:834-845`; the reapers' TTL and serving rules). Added here: `create_pod` refuses a
body over 102,400 bytes before sending it (`RunpodApiError(..., 413, ...)`, a hard error).

**D3. Terminate.** `RunpodApi.delete_pod` sends `DELETE /v2/pods/{id}`: 204 is done, and
any other status, 2xx or 3xx included, is an error. A 404 is "already gone" only when the
body is a JSON object with `status` 404 and the `detail` the live API gives for **that
endpoint's** resource (case-insensitive, whole string): `pod not found` for pod GET and
DELETE, `network volume not found` for the Lambda's volume DELETE, `queued pod not found`
for a queued-pod cancel (`DELETE /v2/queued-pods/{id}`) or read by id (live 2026-12-03:
`GET /v2/queued-pods/zz9madeup0001` gave exactly that body, §2.1). The cancel answers 204
even for an already resolved entry, so a `queued pod not found` 404 means the account no
longer holds the entry: already gone, not an error. The spec's generic `resource not
found` is not accepted until seen live. Any other 404 (`{"message":"Not Found"}` from a v1
path, "The requested path was not found." from a wrong v2 path, a volume or pod text on a
queued-pod path, a volume or queued text on a pod path) is an error. The same rule applies to `get_pod` (None only for a pod-not-found 404)
and to the reaper's deletes. Reason: with `ok_404` today (`runpod_api.py:213-214`,
`runpod_reaper_lambda.py:140-141`), a wrong base URL would report every terminate as done;
one regex for all endpoints would still let a pod DELETE sent to a volume path read as
done. Residual risk, as in v1: v2's 404 also means "not accessible to the caller", so a key
for the wrong account reads a live pod as gone.

Added here: `RunpodApi._request` raises `RunpodApiError` for any status outside 200-299
(today it raises only from 400, so a 3xx body comes back as text: `get_pod` would read it
as "gone" and `delete_pod` as done; live, `GET /v2/pods/` answers 301). Each call then
checks its own success status: `get_pod` 200 with a JSON object; each list page 200;
`delete_pod` and `cancel_queued_pod` 204; `create_pod` 201 (D2). The Lambda's `_call`
already refuses any non-2xx (`runpod_reaper_lambda.py:142-144`); its deletes and cancels
also require 204. The GraphQL `podTerminate` fallback on 401/403
(`runpod_api.py:303-313`) stays as it is; poolmgr's broader fallback on any
`RunpodApiError` (`poolmgr/runpod.py:207-214`) also stays (with the 404 rule a route-miss now
reaches that fallback, which still terminates). The pod-side watchdogs
(`bench/src/loom_bench/providers/runpod_scripts/pod_start.sh:16-44`,
`services/poolmgr/src/loom_poolmgr/scripts/serve_start.sh:22-36`) keep GraphQL `podTerminate`
with the pod-scoped key, unchanged. What is known about that path: GraphQL answers and
accepts Bearer keys (live); `podTerminate` still exists with `input: PodTerminateInput!`
(the validation-only probe, §9 step 0, done 2026-12-03); whether it accepts
the pod-scoped key, and whether v2 pods still get `RUNPOD_API_KEY`/`RUNPOD_POD_ID`, is
verified only by M4's C15 (the pod terminates itself at its lease); the paid smoke tears its
pods down through REST and does not exercise it; the bench watchdog itself is verified by
neither unless a run reaches its TTL.

**D4. Ports and endpoints.** `public_port(pod, port)` reads `runtime.ports[]`: the first
entry with `private == port` and `type` equal to `"tcp"` (case-insensitive; the schema has no
enum), an integer `public`, and an `ip` that `ipaddress.ip_address` accepts. An entry
missing any of these keys does not match (no field of `PodRuntimePort` is required). `ssh.direct` is not read: its `host` is "Hostname or IP",
and `runtime.ports[].ip` gives 22 and 8443 from one source, so poolmgr's same-IP check
(`poolmgr/runpod.py:227`) stays meaningful. A matching entry whose `ip` is not an IP
address raises `RunpodApiError` (the pod is unusable; bench fails the run and tears down,
poolmgr's bootstrap or adoption fails the pod, `manager.py:1345-1347`, `:1690-1692`, which
terminates it through `_fail`, `manager.py:1544-1553`). Rejecting rather than resolving
keeps `docs/phase1-contracts.md:1029` ("not on RunPod, where it is an IP") and the
`serving_pods.public_ip` column honest, and costs nothing while RunPod gives IPs. Both
fields are null in listings, so every endpoint read uses `GET /v2/pods/{id}`: bench already
does (`runpod.py:643-649` via `check_host`); poolmgr's `_bootstrap` already polls `get`
(`manager.py:1372-1380`); poolmgr's `_adopt` (`manager.py:1673-1677`) calls `endpoints()` on
the **listing** record, so each pod must be read by id first. Without that, every adoption
after a manager restart fails on v2. Where the GET runs matters: inside `_adopt`'s `try`
any exception goes to `_fail` (`manager.py:1690-1692`), so one transient GET failure would
terminate a healthy, ready pod. So `_adopt_all` does it, next to its existing
`provider.get` for rows missing from the listing (`manager.py:1628`, outside any `try`):
each `ready` row about to be adopted gets its record replaced by `provider.get(pod_id)`;
None or a gone status takes the existing "went away while no manager ran" branch
(terminated, `by="runpod"`); a `ProviderError` propagates as a listing failure does today,
so `start()` fails (`manager.py:540-544`), no pod is failed or terminated, and the
restarted manager tries again. `_adopt` then works on the fresh record unchanged.

*Runtime gaps (live, after the merge; fixed by PR #61).* A pod that was already ready can
answer a `GET /v2/pods/{id}` without a usable 22/tcp in `runtime.ports`, not only during
startup. In the paid smoke `runpod-smoke` (experiment 57733138, `main` 6b7128b,
2026-12-04), the vLLM pod had served many jobs when 9 load jobs in a row, failing from
05:17:11 to 05:17:39 UTC, each read the pod and found no public SSH address ("no public
SSH address yet"); the next job, started at about 05:17:40 (it logged its result at
05:17:59), worked on the same pod. So the gap lasted about 30 s. What those GETs answered
was not logged. The log shows only that the status was not gone (`check_host` let it
through: not TERMINATED, EXITED or ERROR) and that `public_ssh` returned None (`runtime`
null or no 22/tcp entry). Whether the status was RUNNING, and whether the address after
the gap was the same, is not recorded. The SGLang pod, read every 10 s from 05:22:31,
showed only the startup null (RUNNING with `runtime: null`) and then the same ip:port at
every read until its DELETE. So a reader that re-reads `runtime.ports` after readiness
must tolerate a gap. The rule: **after readiness, keep the last address seen and use it
while a read has none; a fresh address always wins (logged as a move); a pod never seen
with an address fails as before.** Which statuses get the fallback differs by reader (below).
No time-based grace: the remembered address is used only to dial, so a dead pod is still
caught. Where it applies:
- Bench: `RunpodProvider._ssh_address` (used by `_target`) remembers each pod's address
  and uses it for any status that is not gone, since 57733138 did not record the status
  (a gone one has already raised `HostLost` in `check_host`). It logs a WARNING once when
  a gap starts (naming the status) and an INFO line when it ends, and forgets the address
  at teardown. Every command re-reads the pod (`_run` → `check_host`), so before the fix
  a gap failed `run_job` (the run is `RUN_FAILED`), `run_eval` (the cell's whole suite;
  for the baseline, every gate), profile windows, and `stop_engine`/`start_engine` (the
  whole experiment). A pod with no address and a dead sshd still fails after
  `run_detached`'s 5 unreachable calls.
- Poolmgr: only adoption re-reads `runtime` (live ticks use the endpoints cached at
  bootstrap). `_adopt` (`_adoption_endpoints`) falls back to the row's `public_ip`,
  `proxy_port` and `ssh_port` when the fresh record has no endpoints and is RUNNING, with
  a WARNING; the re-key, strict lease renewal, health check and probe that follow prove the
  address, and a wrong one fails adoption as before. `endpoints()` is also None for a
  RUNNING pod with a null `dataCenterId` (D9), so such a pod is now adopted on its row's
  address too (placement was checked at bootstrap); the WARNING names the cause ("no
  datacenter yet" or "runtime null, a port missing or split across IPs"). A pod that is
  not RUNNING at adoption (PROVISIONING, STARTING) still fails it with "has no endpoints",
  as before: there a restarted container has lost the proxy's state, and adoption is one
  read per manager restart, not the bench's read per command. If a gap's status is not
  RUNNING, such an adoption fails and the pod is replaced. Fresh endpoints win, are written
  back as before, and a difference from the row is logged. `ServingProvider.endpoints`
  and `docs/phase1-contracts.md` do not change.
- Fakes: a RUNNING pod without mapped ports now answers `runtime: null` (was
  `{"uptime": 0, "ports": []}`), as live at startup; `FakeRunpod.runtime_gap(pod_id, gets,
  keep=())` serves a gap for the next `gets` GETs by id, then the same ports. That models
  57733138's gap as RUNNING with `runtime: null` (or partial ports); the bench tests also
  cover a gap on a STARTING or PROVISIONING pod.

**D5. Create body.** Field by field in §4.2. `entrypoint: ["bash", "-c"]` + `cmd: [script]`,
never `args`: a bare `args` string is shell-split by RunPod, which would break a multi-line
script; `cmd` keeps argv exact. The largest start command is the bench's, capped at
`MAX_START_CMD_BYTES` = 8192 (`runpod.py:125`, checked at :382-383); `serve_start.sh` is
5,162 bytes unrendered; with env and JSON escaping both bodies stay far under 102,400 bytes
(checked anyway, D2). `env` keeps its object shape. `startSsh: true` is sent by the bench
only when `authorize_account_key` is on (default true, `runpod.py:170-171`), because v2
injects the account key (`PUBLIC_KEY`, read at `pod_start.sh:55`) only then; poolmgr never
sends it. `interruptible`, `computeType`, `volumeInGb` are dropped (unknown properties are
422; v2 has no spot concept, so every pod is on-demand). No `mounts`, no `queue`, no
`templateId`, no `globalNetworking`, no `startJupyter`, no `registry`. `cloud: "SECURE"` is
sent explicitly although it is the default. `startSsh` needs keys registered on the account;
without them it does nothing (no error), which only loses the debugging login: Loom's own
key (`LOOM_SSH_PUBKEY`, `pod_start.sh:54`) does not depend on it. A default that could
cost money, checked on the paid smoke (§8): whether an omitted `mounts` gives a persistent
volume (the spec's 201 example shows a 20 GB one, though that example is not paired with
its request; v1 needed `volumeInGb: 0` to avoid exactly that, `runpod.py:421-423`). The
spec defines `cost` as the compute rate with volume disk billed apart, so such a volume
would not show in `cost`: the smoke checks `mounts` (no `persistent`) and reconciles the
run's accrual with RunPod's billing records (§9 step 7). A `mounts.persistent` volume is
destroyed with the pod (`deletePod`), so its cost is bounded by the pod's life.

Added here: the create answer is checked against the request before any work: `gpu.id`,
`gpu.count` (a missing count reads as the schema default 1) and `cloud` must equal what was
sent. A mismatch (for example a body bug that drops `gpu.count`, which the closed
`CreatePodRequest` still accepts and RunPod reads as 1) terminates the pod and fails (bench:
the run; poolmgr: a counted `_fail`, D10).

**D6. Statuses.** `desiredStatus` → `status` everywhere. `ERROR` counts as gone/lost:
poolmgr `GONE_STATUSES` (`provider.py:34`), bench `GONE_STATES` (`runpod.py:100`) for
`pod_loss` (`runpod.py:219-233`), and `bench reap` reaps it early like `EXITED`
(`runpod_reaper.py:78-80`). In the Lambda an `ERROR` pod is not skipped (only `TERMINATED`
is, `runpod_reaper_lambda.py:233`, `:302`), so the TTL and serving rules reap it.
`PROVISIONING` and `STARTING` are not lost: bench waits for `RUNNING`
(`runpod.py:648`), poolmgr's `endpoints()` returns None until `RUNNING`
(`poolmgr/runpod.py:223-224`). An unknown future status is "not gone" (waits until the
ready or bootstrap timeout). `pod_loss`'s `reason_message` came from `lastStatusChange`
(`runpod.py:230`), which v2 does not have: it becomes None. `m4_pod_ops list-pods` keeps
emitting the key `desiredStatus` with its value read from v2 `status`
(`m4_pod_ops.py:198`), so `m4_session.py:1216-1222`, `m4_items_usage.py:1218` and the driver
tests (`test_devstack_m4_driver_stops.py`, `test_devstack_m4_pod_items.py`,
`test_devstack_m4_usage_c15.py`, `test_devstack_m4_driver_preflight.py`) do not change; the
docstring at `m4_pod_ops.py:7` says so.

**D7. Pagination.** One rule for every list caller; exact text in §5. Implemented once, as
a pure stdlib function in `runpod_reaper_lambda.py` (the file Terraform zips alone, so it
cannot import bench code), and imported by `runpod_api.py` (stdlib-only imports are no
burden there). Every caller sends the same `limit=1000` (and `includeClusterPods=true` for
pods) on every page, follows `nextCursor` verbatim, and fails closed on any oddity (a 413
"response too large" included: propagated, never retried with a smaller `limit`). Name
filtering stays client-side: v2 defines no `name` parameter and accepts unknown ones with
200 (live; the note says they are ignored), so a server filter Loom thinks it sends could
silently be dropped.

**D8. Reaper scope (the Lambda).**
- Pods are listed with `includeClusterPods=true`, so a cluster member that mounts a
  Loom-named volume keeps it attached. A **Loom-named** pod (bench TTL name or serving name)
  that carries a non-null `cluster` block makes `select` raise `UnsafeToReap`: nothing is
  deleted that run and the run errors (alarm). Reason: such a pod cannot be deleted through
  the pod endpoints (409) and Loom never creates clusters, so it is a surprise; the reaper's
  existing contract is "any surprise: nothing reaped, the run raises"
  (`runpod_reaper_lambda.py:26-30`). Non-Loom cluster pods are only read for mounts.
- `GET /v2/queued-pods` is listed too. An entry with status `QUEUED` whose name matches the
  bench TTL name or the serving name is a target of kind `queued` and is cancelled
  (`DELETE /v2/queued-pods/{id}`); a dry run only logs it. Because Loom never queues, the
  run then raises after acting (dry or live). On a live reaper that is one failed run (a
  cancelled entry is `CANCELLED` next run and no longer matches), which the bench errors
  alarm's 2 of 3 would not mail, so the bench stack has a third alarm that fires once per
  occurrence: the queued-pod alarm, D15 (c), on a log metric filter for the phrase `Loom
  never queues` (in the per-entry warning and in the error the run raises). The serving
  reaper's P1a already fires on one error. In dry run (the serving reaper's default, or any
  `{"dry_run": true}` invoke) nothing is cancelled, so every run raises until the entry is
  cancelled by hand. A cancel answering 404 `queued pod
  not found` is already gone (D3: counted as done, not `failed`; the run still raises for
  the find); any other 404, and any status but 204, is `failed`. Other statuses are ignored: a `DEPLOYED` entry's pod is in the pod listing under the
  same name.
- A network volume `DELETE` answering 409 counts as kept (logged with its detail, not
  `failed`) only while `now - ttl < 10 min`: a volume is created before its TTL, so a volume
  whose TTL passed 10 minutes ago is older than 5 minutes and a 409 cannot be the age rule;
  then it is `failed` (alarm). A pod `DELETE` 409 is `failed`.
- Attached volumes come from every listed pod's `mounts`: the union of
  `network[].volumeId`, `global[].volumeId` and `external[].volumeId` (only network volumes
  are reaped; the other ids are harmless in the set). `mounts` must be an object whose keys
  are among `persistent, network, global, external`, with `network`/`global`/`external`
  lists of objects that have a string `volumeId` and `persistent` an object; anything else
  on any pod raises `UnsafeToReap`. Today's `networkVolumeId`/`networkVolume.id` reads
  (`runpod_reaper_lambda.py:348-356`) are removed: on v2 data they would make every volume
  look unattached. Added here: when the pod listing took more than one page, no volume is
  deleted that run (logged; pods and queued cancels still proceed). Rule 9 of §5 catches
  inserts during a walk but not deletes, and whether the pod cursor is a keyset (as the
  template cursors are) is unobserved; Loom's accounts stay far under one page of 1000, so
  this costs nothing in practice.
- Ids. Added here (the main session asked for a regex that fits what live data shows):
  `^[a-z0-9][a-z0-9_]{5,63}$` for pods, volumes and queued pods, in the Lambda (`_ID_RE`,
  `runpod_reaper_lambda.py:57`) and the client (`POD_ID_RE`, `runpod_api.py:37`). It accepts
  the live 14-character id, the spec's response examples, the cuid-like queued ids, and the
  spec's `pod_abc123` form; it still refuses everything that could change a URL path (`/`,
  `.`, `%`, `?`, `#`, whitespace, upper case). Widening to `_` costs no safety and avoids the
  worst case of the old regex: a real id with `_` would make `check_pod_id` refuse the
  terminate of a pod Loom just created, and the reaper refuse to reap it. A Loom-named
  resource whose id fails the check still raises `UnsafeToReap` (never skipped).
- Order: all three listings (every page), every lease record the serving rule needs, then
  the breaker (`max_per_run` counts pods, volumes and queued cancels together), then
  actions. Nothing is deleted or cancelled before all of that has passed.
- `bench reap` (`runpod_reaper.py`) is not given queued-pod or volume handling; it inherits
  the paginated, fail-closed `RunpodApi.list_pods`. Added after review: a terminate that
  fails (after `RunpodApi`'s retries) is never read as "gone". `runpod_reaper.reap` still
  tries every pod, then raises `ReapFailed(reaped, failed)`; `runner.reap` reports each
  failed pod as `terminate failed` (recorded in the results DB or not) and leaves its row
  live, marking rows only for `terminated` or `gone`, so the next run retries it; `bench
  reap` prints the failed ids and exits 1.

**D9. Data center.** Read top-level `dataCenterId`. The `machine.location` fallback
(`runpod.py:236-243`, `:485-489`, `:768-776`) is removed with its tests
(`test_runpod_provider.py:483-507`; the datacenter tests around them are rewritten, §6.2), and the provider stops writing
`data_center_location` (the report side, `report/methodology.py:222-226`, keeps reading
`location:` values from stored runs). What `dataCenterIds` does in v2 is ambiguous (§2.4:
the field says "Preferred", the queued-pod schema and RunPod's sample treat it as a limit),
so where Loom restricts placement it checks the result as defence in depth:
- poolmgr (M4 decision 7, US only): the pod's `dataCenterId` must start with one of
  `placement.data_center_prefixes`. Checked in `_create_sync` when the create answer (or
  the one follow-up GET) names a datacenter, and in `endpoints()` (the pod is `RUNNING`). A
  prefix check rather than "in the requested list" is stateless, so adopted pods are
  checked the same way. A null `dataCenterId` in `endpoints()` returns None (not ready yet)
  rather than failing, because v1 sometimes answered without one (`runpod.py:236-239`):
  `_bootstrap` keeps polling `get` until its ready timeout, which then fails the pod as
  today. In adoption, since PR #61 (D4 "Runtime gaps"), a RUNNING pod whose read has no
  endpoints, a null `dataCenterId` included, is adopted on its row's stored address
  (placement was checked at bootstrap, and the re-key proves the address); without a
  stored address, or for a pod that is not RUNNING, None is `PodLost` as before. A datacenter outside the prefixes in
  `endpoints()` raises `ProviderError`, which `_bootstrap`/`_adopt` turn into `_fail`
  (counted, terminate). At create, the provider neither terminates nor raises: it returns
  the `PodInfo` with a new field `refusal` (D10 gives the manager's handling), here
  `"placement: <dataCenterId>"`, and the manager fails the pod through `_fail` after
  recording its id and cost, so the attempt counts toward `crash_loop`
  (`max_replacements_per_hour: 1` in M4 holds the model after the second) and its spend
  counts toward the month.
- bench: only the spec's own `data_center_ids` restrict (stock steering only aims). When
  set, a `dataCenterId` outside it at create or when `RUNNING` terminates the pod and fails
  the run; a null one at `RUNNING` keeps the wait going until `pod_ready_timeout_s`, which
  then fails the run. A pod placed outside a stock-steered `dataCenterIds` is logged at
  WARNING, not refused.

**D10. Cost.** `costPerHr` → `cost`. Fail closed: if the create answer has no positive
number in `cost` (missing, null, 0, a bool or a string), `GET` the pod once; if that still
has none, or the GET fails, the pod is refused. Reason: `cost` is required by the schema,
so its absence means the answer is not what Loom understands, and the `max_price_ratio`
guard (bench `runpod.py:474-481`; poolmgr `manager.py:1316-1333`, 1.05 in M4) would
silently be off.
- bench: terminate and `RuntimeError` before any work, changing `runpod.py:470-473` and
  replacing `test_missing_api_price_falls_back_to_prices_yaml`
  (`test_runpod_provider.py:262-266`). The `prices_yaml` basis branch (`:501-510`) and
  `api_cost_per_hr: None` (`:531`) become unreachable for RunPod and are removed;
  `instance = max(observed, listed)` stays.
- poolmgr: `_create_sync` (`runpod.py:181-187`) returns the `PodInfo` with
  `refusal = "price_unknown"` (and `"mismatch: ..."` for D5's GPU/cloud check, `"placement:
  ..."` for D9). The manager, in `_create_and_bootstrap_inner`, first does its usual
  `_update` (pod id and a cost, `manager.py:1303-1310`), so the row is billed for the
  pod's life; then `price_unknown` sets the `price_too_high` hold and calls
  `_fail(pod, "price_too_high", ...)` exactly as the ratio guard does (the hold survives a
  restart through `_load_holds` and is cleared by `reset`; a new hold name would change
  `docs/phase1-contracts.md`, which lists the `unavailable` reasons; the log line says the
  cost was missing), and any other refusal calls `_fail(pod, refusal, ...)` (counted toward
  `crash_loop`). Never `CreateFailed` with only a backoff: `_terminated` neither counts a
  failure nor records a cost, so a persistent cause would create and terminate a 2× H100
  pod every few minutes outside the spend guard. The manager keeps handling `None` cost
  without a refusal (local and fake providers).
- poolmgr, ambiguous creates (added after review): a create with no answer, a 5xx or a 2xx
  Loom cannot use (D2) raises `CreateFailed(ambiguous=True, cleaned=..., unusable=...)`
  after the name lookup. When the lookup found and terminated a pod, the manager records
  that pod's id, GPU type and count and a cost floor of listed + disk on the row (RunPod's
  own price never arrived), so its short life counts toward the month's spend. A 2xx Loom
  cannot use (`unusable`) fails as `create_unusable: ...`, which is not a
  `NOT_REPLACEMENTS` prefix, so it counts toward `crash_loop` live and in `_load_holds`
  whether or not a pod was cleaned up; otherwise every few minutes would make and end a
  pod outside the hold. A timeout or 5xx stays `create_failed` (backoff only, not counted):
  it is transient. A pod that only a later listing finds by name gets the same id, GPU
  type and count and listed + disk floor before its terminate (added 2026-12-10; until
  then it was not costed): a later listing of the same manager (`_settle_by_name`), or a
  restarted manager's (`_adopt_all`, for a live row with no pod id: such a `failed` row,
  or one `creating` when the manager stopped). Still not costed: a pod a restarted
  manager's listing shows by name as already gone (its billed life is not known).

Scale. "Same scale as v1 `costPerHr`" (per pod, all GPUs) is unverified: the paid smoke's
1× L40S cannot tell per pod from per GPU, so it stays X for multi-GPU pods until M4's first
2× H100 create. Two rules, added here, make a per-GPU reading fail closed instead of
under-counting:
- poolmgr records `max(api_cost, listed) + disk` as the row's rate, as bench already does
  (`runpod.py`, `instance = max(observed or 0, listed)`), so spend never counts less than
  the listed price.
- Both refuse a pod with `gpu.count >= 2` whose `cost × gpu.count < 1.5 × listed` (listed =
  the per-pod prices.yaml price both already use): a per-GPU `cost` gives about `listed`
  there, a per-pod one about `count × listed`. Bench terminates and fails the run; poolmgr
  sets the `price_too_high` hold and `_fail`s as above. A real price cut deeper than 25% on
  a 2-GPU pod would trip it too, which fails closed (update `bench/prices.yaml`).

**D11. 429.** `RunpodApi._request` (`runpod_api.py:191-223`) honours `Retry-After` on a
retried status: an integer number of seconds, capped at 30 s; missing or not an integer
falls back to today's `2**attempt`. Attempts stay at 3. An hour- or day-window 429
carries a longer `Retry-After` ("per the exceeded window"); the capped retries then end in
the 429 as a hard error, which is intended. The Lambda does not retry (the next
run is the retry; one 429 does not trip the two-run alarm).

**D12. Base URL.** Default `https://api.runpod.io/v2` in `runpod_api.REST_URL` (so
`RunpodSettings.rest_url`, `runpod.py:162`, and every `RunpodApi()` default) and in
`runpod_reaper_lambda.REST_URL`. A shared check, `check_rest_url`, refuses a host of
`rest.runpod.io` and any URL whose path (after stripping one trailing `/`) is not `/v2`. It
is defined in `runpod_reaper_lambda.py` (stdlib only, next to `paginate`: Terraform zips
that file alone and `test_module_imports_only_stdlib_and_boto3` pins its imports) and
imported by `runpod_api.py`. It runs in `RunpodApi.__init__`, `RunpodRest.__init__` and
`RunpodSettings`'s validator (`runpod.py:198-201`), so for `bench run`/`bench reproduce` a
stale `LOOM_RUNPOD_REST_URL` or `rest_url:` in `$LOOM_RUNPOD_CONFIG` fails at settings load,
before any key is read (`providers/__init__.py:82-83`). `bench reap` differs: it reads the
key first and, on a settings `ValidationError`, silently uses the field defaults
(`cli.py:441-456`), which with the v2 default URL is safe but hides the stale setting;
`_runpod_reaper` gains a WARNING naming the error (the fallback itself stays). Paths are joined as
`rest_url + "/pods"` and never end in `/`. `RunpodApiError.path` stays relative (`/pods`),
so `no_capacity`'s path test and the bench client's error texts (`RunPod POST /pods
failed (...)`, `RunPod GET /pods failed (401)`) stay true; query strings and cursors never
appear in error messages. The reaper Lambda labels each list call with its page, so its
error text is `GET /pods page 1 failed (401)` (`page N` on a later page).

**D13. GraphQL stays.** `gpu_stock` (`runpod_api.py:246-275`) and `GPU_RUNTIME_QUERY`
(`m4_pod_checks.py:384-387`) stay on GraphQL: both work live, the GraphQL datacenter list is
a superset of the REST catalog, moving `gpu_stock` would need `catalog:read` on the
manager's key (the bench key has it; the serving keys were made with permission "All" but
are unchecked), and the levels agree today (§2.5). `POST /v2/pods/{id}/exec` is noted in `runpod_ssh.py:3`
and `docs/security.md:120`, not adopted.

**D14. Fakes and contract test.** `FakeRunpod` (`bench/src/loom_bench/providers/runpod_fake.py`),
`FakeServingRunpod` (`services/poolmgr/tests/poolmgr_fakes.py:853-1000`) and `RunpodFaults`
(`services/poolmgr/tests/poolmgr_faults.py:31-81`) model v2 (§6.2). A vendored subset of the
spec, generated by a script, checks the fake's responses and Loom's real create bodies;
the fake also enforces `CreatePodRequest` on every create (422 like v2), so every bench and
poolmgr test that creates a pod checks the body Loom really sends (`FakeServingRunpod` keeps
that enforcement). `Pod` and the list and error schemas are open, so the vendor script also
emits closed copies (`unevaluatedProperties: false` beside a `$ref`) that the fakes'
responses are checked against. `unevaluatedProperties` on the pod does not reach into its
nested objects, so `PodClosed` also closes the pod's `runtime` (with its `ports[]`,
`gpus[]`, `cpu` and `memory`), `gpu`, `cpu`, `ssh` (with its `proxy`/`direct` endpoints)
and `globalNetworking` (the nullable ones as `anyOf [closed, null]`): an older port shape
such as GraphQL's `privatePort`/`publicPort`, or any other unknown nested key, is refused.
A v1-key check refuses any of `desiredStatus, costPerHr,
adjustedCostPerHr, machine, machineId, publicIp, portMappings, gpuTypeIds, gpuCount,
imageName, lastStatusChange, networkVolumeId, networkVolume` anywhere in a fake response or
a "good" test fixture. Every response the three fakes emit is checked (a hook in the
fakes), not a sample. Tests stop spelling
`/v1`/`/v2` literals (helpers), and every negative assertion is audited (§7.3).

**D15. Alarms.** Bench: new `infra/aws/bench/alarms.tf` with an SNS topic
`${var.name_prefix}-alerts`, an email subscription to a new **required** `ops_email`
variable (no default; same validation as `infra/aws/platform/variables.tf:37-45`), and three
alarms on that topic. (a) `${var.name_prefix}-runpod-reaper-errors`: `AWS/Lambda` `Errors`, dimension `FunctionName =
aws_lambda_function.runpod_reaper.function_name`, `Sum >= 1`, `period = 900`,
`evaluation_periods = 3`, `datapoints_to_alarm = 2`, `treat_missing_data = "notBreaching"`,
`alarm_actions` and `ok_actions` = the topic. Two failed runs within three 15-minute
periods mail ops; a single transient failure does not; a Lambda timeout counts as an error
(`maximum_retry_attempts = 0`, `runpod_reaper.tf:100-103`, so one failed run is one error).
Three periods rather than two because `rate(15 minutes)` is not aligned to CloudWatch's
clock-aligned periods: jitter near a boundary can leave one period empty (not breaching
under `notBreaching`), which with 2-of-2 would delay the alarm or mail a false "OK".
(b) `${var.name_prefix}-runpod-reaper-not-running` (the user chose to add it, 2026-12-03):
`AWS/Lambda` `Invocations`, the same `FunctionName` dimension, `statistic = "Sum"`,
`comparison_operator = "LessThanThreshold"`, `threshold = 1`, `period = 900`,
`evaluation_periods = 4`, `datapoints_to_alarm = 4`, `treat_missing_data = "breaching"`
(no datapoint means the function did not run), `alarm_actions` and `ok_actions` = the
topic. It mails when the reaper has not run for about an hour: four consecutive empty
15-minute periods, so 60-75 minutes after the last run plus CloudWatch's metric delay. Why
4 × 900 s rather than one 3600 s period: CloudWatch periods are aligned to the clock, so a
3600 s period only breaches on a whole clock hour without a run, and a reaper that stops
just after the hour turns would mail up to about two hours later; quarter-hour periods
also match the schedule. Jitter cannot trip it: with `rate(15 minutes)` unaligned to the
periods one quarter-hour can be empty while the reaper is healthy, but runs about 15
minutes apart cannot leave four consecutive quarter-hours empty, and 4-of-4 needs all four.
A failed run is still an invocation, so (a) and (b) do not overlap: (a) catches "runs and
fails", (b) catches "does not run" (the schedule disabled by hand, the rule's target or
invoke permission removed, the function deleted or throttled). The bench schedule has no
Terraform switch (`runpod_reaper.tf:105-109`, always enabled), so (b) mails whenever
someone disables the schedule in the console, until it is re-enabled: intended, since the
reaper is a backstop for paid pods.
(c) `${var.name_prefix}-runpod-reaper-queued-pod` (added after review): a Loom-named queued
pod makes a live reaper raise once (D8), and the next run, seeing the entry `CANCELLED`,
succeeds, so (a)'s 2 of 3 never mails it. A log metric filter
`${var.name_prefix}-runpod-reaper-queued-pod` on the reaper's log group, pattern `"Loom
never queues"`, publishes `Loom/Bench` metric `${var.name_prefix}-runpod-reaper-queued-pods`
with value 1 and no default value. The phrase is in the Lambda's warning for each queued
entry and in the error the run raises (the runtime logs it), never in the per-run summary
line ("N Loom-named queued pods"), so a clean run publishes nothing. The alarm: that
metric, no dimensions, `statistic = "Sum"`, `GreaterThanOrEqualToThreshold` 1, `period =
900`, `evaluation_periods = 1`, `datapoints_to_alarm = 1`, `treat_missing_data =
"notBreaching"`, `alarm_actions` and `ok_actions` = the topic. One occurrence mails, and
the next quiet period mails OK. In dry run (`{"dry_run": true}` invokes) every run matches
until the entry is cancelled by hand, so it stays in ALARM. A rename of the phrase in the
Lambda would silently disable (c): the end-to-end Terraform test runs the real handler and
checks the pattern against its logs and error. The three alarms do not overlap in cause
((a) failing runs, (b) no runs, (c) a queued find), though a queued find in dry run, which
raises every run, also trips (a). Its own topic keeps the bench stack standalone (one
extra confirmation mail). Platform: P1a
(`infra/aws/platform/alarms.tf:25-40`) already alarms on the serving reaper's `Errors`
(`Sum >= 1` in an hour), with `actions_enabled = var.serving_reaper_enabled`, and P1b on
missing invocations; both mail from M4 on. **No platform alarm change.** The platform
gains one optional variable, `site_email` (default `ops_email`), for the site parameter's
`ops_email` key, so that at apply time `ops_email = "ops@jacamar.dev"` in the gitignored
`terraform.tfvars` moves only the alarm and budget mail (see §9 step 2).
The bench stack has no Terraform CI job (`.github/workflows/ci.yml:334-335` covers only
`platform` and `state`); its checks are the
regex tests in `bench/tests/aws/test_terraform.py`, which gain the three alarms and the
filter. The bench
state and `terraform.tfvars` are in neither checkout (Windows, WSL); they are probably on
the user's MacBook (user, 2026-12-03), and the post-merge apply copies them from there or
runs there (§9 step 1).

**D16. Docs.** Every living passage in §6.4 changes; dated records stay as they are
(§6.4, last list). `CLAUDE.md`'s status line gets a migration note.

## 4. Field-by-field mapping

### 4.1 Endpoints

| Loom call | v1 | v2 |
|---|---|---|
| `RunpodApi.create_pod` (`runpod_api.py:277-283`) | `POST /pods` → 200/201 | `POST /v2/pods` → 201 (202 = error, D2) |
| `RunpodApi.get_pod` (`:285-288`) | `GET /pods/{id}`, 404 → None | `GET /v2/pods/{id}`, pod-not-found 404 → None (D3) |
| `RunpodApi.list_pods` (`:290-294`), `find_pods_by_name` (`:296-297`) | `GET /pods` → bare list | `GET /v2/pods?includeClusterPods=true&limit=1000[&cursor=]`, all pages (§5) |
| `RunpodApi.delete_pod` (`:299-301`) | `DELETE /pods/{id}` → 200 | `DELETE /v2/pods/{id}` → 204 (D3) |
| `RunpodApi.cancel_queued_pod` (new) | none | `DELETE /v2/queued-pods/{id}` → 204; 404 `queued pod not found` = already gone, any other 404 is an error (D3) |
| `RunpodApi.terminate_pod` fallback, pod watchdogs | GraphQL `podTerminate` | unchanged |
| `RunpodApi.gpu_stock`, `m4_pod_checks.gpu_runtime` | GraphQL | unchanged |
| Lambda `RunpodRest.list_pods` (`runpod_reaper_lambda.py:155-156`) | `GET /pods` | as `RunpodApi.list_pods` |
| Lambda `list_network_volumes` (`:158-159`) | `GET /networkvolumes` | `GET /v2/network-volumes?limit=1000`, all pages |
| Lambda `list_queued_pods` (new) | none | `GET /v2/queued-pods?limit=1000`, all pages |
| Lambda `delete_pod` (`:161-162`) | `DELETE /pods/{id}` | `DELETE /v2/pods/{id}` → 204; 404 `pod not found` only (D3); 409 = failed |
| Lambda `delete_network_volume` (`:164-165`) | `DELETE /networkvolumes/{id}` | `DELETE /v2/network-volumes/{id}` → 204; 404 `network volume not found` only (D3); 409 (D8) |
| Lambda `cancel_queued_pod` (new) | none | `DELETE /v2/queued-pods/{id}` → 204; 404 `queued pod not found` only = already gone, any other 404 is `failed` (D3) |

Billing: Loom has no billing caller in `src` (checked); nothing to map.

### 4.2 Create body

Bench `RunpodProvider.pod_body` (`runpod.py:398-433`):

| v1 field (line) | Value | v2 field |
|---|---|---|
| `name` (412) | `pod_name()` | `name` |
| `imageName` (413) | `req.image` (pinned digest) | `image` |
| `cloudType` (414) | `"SECURE"` | `cloud: "SECURE"` |
| `computeType` (415) | `"GPU"` | dropped (implied by `gpu`) |
| `interruptible` (416) | `False` | dropped (no such field) |
| `gpuTypeIds` (417) | `[gpu type id]` | `gpu.id` (one string) |
| `gpuCount` (418) | `req.gpus` | `gpu.count` |
| `allowedCudaVersions` (419) | `spec.allowed_cuda_versions` | `gpu.minCudaVersion` = lowest listed (D1) |
| `containerDiskInGb` (420) | `req.disk_gb` | `disk` |
| `volumeInGb` (423) | `0` | dropped; no `mounts` (check on the smoke, D5) |
| `ports` (424) | `["22/tcp"]` | `ports` unchanged |
| `dockerEntrypoint` (425) | `["bash", "-c"]` | `entrypoint` |
| `dockerStartCmd` (426) | `[start_command]` | `cmd: [start_command]` |
| `env` (427) | `pod_env()` | `env` unchanged (v2 still documents the `{{ RUNPOD_SECRET_<name> }}` placeholder that `HF_TOKEN` uses, `Secret` schema; substitution itself is checked by the smoke) |
| `dataCenterIds` (429-432) | stock target, else spec ids, else absent | `dataCenterIds` unchanged (D9 for the check) |
| none | | `startSsh: true` iff `authorize_account_key` (D5) |

`host.info["gpu_type_id"]` reads `body["gpuTypeIds"][0]` (`runpod.py:526`): becomes
`body["gpu"]["id"]`.

Poolmgr `pod_body` (`services/poolmgr/src/loom_poolmgr/runpod.py:48-77`): the same mapping
for `name, imageName, cloudType, computeType, interruptible, gpuTypeIds, gpuCount,
allowedCudaVersions (placement), containerDiskInGb, volumeInGb, dockerEntrypoint,
dockerStartCmd, env`; `ports` stays `["22/tcp", "<proxy_port>/tcp"]`; `dataCenterIds` stays
(the stocked, prefix-matching datacenters); no `startSsh`. `NoCapacity`'s message reads
`body["gpu"]["id"]` instead of `body['gpuTypeIds'][0]` (`runpod.py:138`).

### 4.3 Pod fields read

| Use | v1 | v2 |
|---|---|---|
| identity | `id`, `name` | `id`, `name` (id regex D8) |
| state | `desiredStatus` | `status` (D6) |
| loss reason | `lastStatusChange` | none (None) |
| price | `costPerHr` | `cost` (D10) |
| datacenter | `machine.dataCenterId`, `machine.location` | `dataCenterId` (D9) |
| GPU type, count (poolmgr `pod_info`, `runpod.py:94-98`) | `machine.gpuTypeId`/`gpuTypeIds[0]`, `gpuCount` | `gpu.id`; `gpu.count` (optional, schema default 1: a missing count reads as 1, a non-integer is an error); no `gpu` object = not a GPU pod, refused at create (D5) and `gpu_type_id` None in listings |
| SSH and proxy address | `publicIp` + `portMappings` (`runpod_api.py:125-138`) | `runtime.ports[]` from `GET /v2/pods/{id}` (D4) |
| env (managed, TTL, role, model) | `env` | `env` unchanged |
| age | `createdAt` `"... +0000 UTC"` | `createdAt` RFC 3339 (parsers unchanged) |
| attached volumes (Lambda) | `networkVolumeId`, `networkVolume.id` | `mounts.{network,global,external}[].volumeId` (D8) |
| cluster member (Lambda) | none | `cluster` non-null (D8) |

### 4.4 Network volumes and queued pods (Lambda)

| Use | v1 | v2 |
|---|---|---|
| volume identity | `id`, `name` | `id`, `name` (unchanged; `dataCenterId` → `dataCenter`, `type` new, both unread) |
| volume age | none read (TTL from the name) | none (no `createdAt`) |
| queued pod | none | `id`, `name`, `status` (`QUEUED` only is a target) |

## 5. Pagination and fail-closed rules (exact)

`paginate(fetch, key, *, what, max_pages=50) -> tuple[list[Mapping], int]` (the items and
the number of pages), in
`runpod_reaper_lambda.py`. `fetch(cursor)` performs one `GET` with the caller's fixed
parameters plus `cursor` when not None, and returns the parsed JSON or raises. The function
raises `ListingError` (a `RuntimeError`) when:

1. a page is not a JSON object;
2. the page lacks `key` (`pods`, `networkVolumes`, `queuedPods`), or `key` is not a list;
3. an item is not an object, or lacks a string `id`;
4. `pagination` is missing or not an object;
5. `hasNextPage` is not a bool, or `nextCursor` is neither null nor a string;
6. `hasNextPage` is true and `nextCursor` is null or empty;
7. `hasNextPage` is false and `nextCursor` is not null;
8. a `nextCursor` repeats one already sent;
9. an `id` repeats across the whole walk (this also catches a cursor the server ignored,
   for example a misspelled parameter: page 2 would repeat page 1);
10. more than `max_pages` pages would be needed (50 pages of 1000);
11. `fetch` raises (any status other than 200, 3xx and a 413 "response too large"
    included; a transport error; non-JSON): propagated as is, never retried with a
    smaller `limit`.

Every page uses the same parameters (`limit=1000`, and `includeClusterPods=true` for
pods); the cursor is passed verbatim, URL-encoded by `urllib.parse.urlencode`. The result
is the concatenation of all pages, in order, with the page count (logged; the Lambda skips
volume deletes when the pod listing took more than one page, D8). Callers:

- `RunpodApi.list_pods` (bench, poolmgr, devstack): `ListingError` becomes
  `RunpodApiError("GET", "/pods", 200, ...)`; poolmgr already maps that to `ProviderError`
  (`poolmgr/runpod.py:194-197`); bench `_create` cleanup and `bench reap` fail before acting
  (the list is complete before the loop at `runpod_reaper.py:106`).
- The Lambda: each of the three listings, then `select`; a `ListingError` or `RunpodError`
  becomes the run's error (nothing deleted). `_records` (`runpod_reaper_lambda.py:207-216`)
  keeps checking string `id` and `name` on every item; it no longer sees envelopes.

Fail-closed rules of the Lambda, in full (today's plus v2's): any listing page fails or is
malformed (above); a Loom-named pod without an `env` object or with a bad id; any pod
without a well-formed `mounts` (D8); a Loom-named pod with a `cluster` block; a Loom-named
volume or queued pod with a bad id; a lease read that fails other than a missing key; more
than `max_per_run` targets. In each case nothing is deleted or cancelled and the run
raises. After acting: any `failed` target (a delete or cancel answering anything but 204,
except the endpoint's own not-found 404 for pods, volumes and queued pods, D3), or any
Loom-named queued pod found, raises.

Time budget: 20 s per call (`runpod_reaper_lambda.py:118`), Lambda timeout 120 s
(`infra/aws/bench/runpod_reaper.tf:84`, `infra/aws/platform/reaper_serving.tf:30`). Three
single-page listings plus 10 deletes fit at normal latency; the worst case (13 calls of
20 s, plus lease reads) does not. A slow run hits the Lambda timeout, an `Errors`
datapoint: during listing with nothing deleted, during deletes with a partial run that the
next run finishes.

## 6. Changes by file

### 6.1 Code

- `bench/src/loom_bench/providers/runpod_api.py`: docstring (`:7-10`); `REST_URL` (`:33`);
  `check_rest_url` imported from `runpod_reaper_lambda` (D12); `POD_ID_RE` (`:37`, D8); `MAX_CREATE_BODY_BYTES = 102400`;
  `RunpodApiError`: parsed problem fields, message, `no_capacity` (`:55-73`, D2);
  `cuda_floor(versions)` (D1); `public_port`/`public_ssh` on `runtime.ports` (`:125-138`,
  D4); `_request`: query parameters, `Retry-After` (D11), the per-endpoint 404 rule and
  "anything outside 2xx raises" (D3), the response status available to callers;
  `create_pod`: 201 only, 202 → cancel + raise, size check, 429 retry (D2); `get_pod` (200
  only), `delete_pod` (204 only) (D3); `list_pods` via `paginate` (§5);
  `cancel_queued_pod` (204; a `queued pod not found` 404 is already gone, D3); `usd_to_micros` docstring (`:109`, `costPerHr` → `cost`).
- `bench/src/loom_bench/providers/runpod.py`: module docstring (`:10`, `costPerHr`); the
  comment at `:124` ("dockerStartCmd" → `cmd`); `GONE_STATES` (`:100`); `RunpodSettings`
  validator (`:198-201`); `pod_loss` (`:219-233`); `_data_center` (`:236-243`) replaced by a
  read of `dataCenterId`; `pod_body` (`:398-433`, §4.2); `_create` (`:435-444`): the
  name-lookup cleanup also on any 2xx Loom cannot use (202, a 201 without an `id`, another
  2xx; D2), as poolmgr's `_create` does;
  `_provision` cost and the multi-GPU scale rule (D10, `:469-484`), the create answer's
  `gpu`/`cloud` check (D5), the `prices_yaml` branch removed (`:501-510`, `:531`, D10),
  datacenter and zone (`:485-489`, `:527-528`, D9), `gpu_type_id` (`:526`); `_wait_for_ssh_address` (`:648`, `status`, D9 check);
  `start_engine` (`:768-776`, no location); comment at `:421-423`.
- `bench/src/loom_bench/providers/runpod_reaper.py`: `status`; `ERROR` and `EXITED` expire
  early (`:78-80`); `TERMINATED` skipped (`:26`, `:107`); `created_at` docstring (`:64`);
  `ReapFailed(reaped, failed)`, raised once every pod was tried when any terminate failed
  (D8).
- `bench/src/loom_bench/runner.py` (`reap`): catches `ReapFailed`; a failed pod's action is
  `terminate failed` and its row is not marked (rows are marked only for `terminated` or
  `gone`); `bench/src/loom_bench/cli.py` (`reap_cmd`) prints the failed ids and exits 1
  (D8).
- `bench/src/loom_bench/providers/runpod_reaper_lambda.py`: module docstring (`:1-35`, the
  new listings, queued pods, mounts, cluster rule, pagination); `REST_URL` (`:50`);
  `_ID_RE` (`:57`); `paginate`, `ListingError`, `check_rest_url` (D12, run in
  `RunpodRest.__init__`, `:112-125`); `RunpodRest._call` with query parameters, the
  per-endpoint 404 rule and 204-only deletes (`:130-150`); the six calls (§4.1); `_expired_pods`/`_stale_serving_pods`
  read `status` (`:233`, `:302`) and refuse Loom-named cluster pods; `_attached_volume_ids`
  on `mounts` (`:348-356`); queued targets; `select` and `sweep` (`:389-451`, order D8,
  volume 409, no volume deletes after a multi-page pod listing, log line now counts pages
  and queued pods); `Target.kind` gains `queued`;
  `lambda_handler` raises on queued finds (`:524-525`); `_created_at` docstring (`:260`).
  Still stdlib-only plus boto3 (`test_module_imports_only_stdlib_and_boto3`).
- `bench/src/loom_bench/experiment.py`: comments only (`:126-128`, `:143-145`, D1).
- `bench/src/loom_bench/providers/runpod_ssh.py:3`: "v1 had no exec API; v2's `/exec` is
  not used".
- Comment-only: `bench/src/loom_bench/plan.py:484`, `:494` (pinned by
  `bench/tests/runner/test_plan.py:490-497`, which changes with it);
  `bench/src/loom_bench/provenance.py:211`; `runpod_scripts/start_engine.sh:63`;
  `bench/prices.yaml:12` (`:284` is a dated observation, left).
- `bench/src/loom_bench/providers/runpod_scripts/start_engine.sh` (`:64-65`): also report
  two presence flags through `sysinfo`, `runpod_pod_id_set` and `runpod_api_key_set` (`1`/`0`,
  never the values), read like `RUNPOD_DC_ID` with `proc1_value`; with the existing
  `data_center` line they show on the smoke whether v2 pods still get the variables the
  watchdog needs (§8).
- `bench/src/loom_bench/cli.py` (`:449-455`): `_runpod_reaper` logs a WARNING with the
  settings error before falling back to the defaults (D12).
- `services/poolmgr/src/loom_poolmgr/runpod.py`: docstring (`:1-13`); `pod_body`
  (`:48-77`); `pod_info` (`:89-109`, §4.3); `_create` docstring and message (`:132-138`:
  a 5xx is never capacity, D2; any 2xx Loom cannot use is ambiguous and sets
  `CreateFailed.unusable`, D10); `_create_sync` (`:177-188`): no terminate, sets
  `PodInfo.refusal` for cost, `gpu`/`cloud` mismatch and datacenter (D5, D9, D10);
  `endpoints` datacenter check, null → None (`:222-229`, D9).
- `services/poolmgr/src/loom_poolmgr/provider.py`: `GONE_STATUSES` (`:34`) and comments
  (`:33`, `:64`, `:69`, `:88`, `:97`); `PodInfo.refusal: str | None = None` (new; only
  `RunpodServing` sets it); `CreateFailed.unusable: bool = False` (new, D10).
- `services/poolmgr/src/loom_poolmgr/manager.py`: `_adopt_all` reads each adopted pod by
  id before `_adopt` (`:1613-1667`, D4); after a create, the row's cost is
  `max(api_cost, listed) + disk` (`:1303-1307`), then `refusal` handling and the
  multi-GPU scale rule next to the ratio guard (`:1316-1333`, D10); an ambiguous create
  that cleaned up a pod records its id and a listed + disk cost floor, and an unusable 2xx
  fails as `create_unusable` (counted; D10); module docstring; `PodLost` docstring
  (`:186`).
- `services/poolmgr/src/loom_poolmgr/bootstrap.py:249`,
  `services/poolmgr/src/loom_poolmgr/scripts/__init__.py:3`: `dockerStartCmd` → `cmd`.
- `services/platform_common/src/loom_platform/serving.py:76-77`: comment only (D1).
- `services/devstack/src/loom_devstack/m4_pod_ops.py`: `:198` reads `status`; docstring
  `:7` (D6).
- Not changed: `services/platform_common/.../migrations/0010_serving_pods.sql:17` (an
  applied migration), `m4_pod_checks.py`, `m4_session.py`, `m4_items_*.py`, the watchdog
  scripts (`pod_start.sh`, `serve_start.sh`), `providers/__init__.py` (takes the new
  default), `services/poolmgr/src/loom_poolmgr/cli.py` (`:200-204` builds `RunpodApi` with
  the default `rest_url`) and `settings.py` (`:84-90`, the key only).
- After the merge (D4 "Runtime gaps", smoke 57733138): `bench/.../providers/runpod.py`
  (`_ssh_address`, the remembered address per pod, forgotten at teardown) and
  `services/poolmgr/src/loom_poolmgr/manager.py` (`_adoption_endpoints`, the row's stored
  address while a RUNNING pod's read has no endpoints).

### 6.2 Fakes, fixtures and tests

- New `scripts/vendor_runpod_openapi.py <openapi.json>`: writes
  `bench/src/loom_bench/providers/runpod_openapi_v2.json`, the closure of `$ref`s from
  `Pod`, `CreatePodRequest`, `ListPodsResponse`, `ListNetworkVolumesResponse`,
  `ListQueuedPodsResponse`, `NetworkVolume`, `QueuedPod`, `ErrorResponse`,
  `ConflictResponse`, `Pagination`, plus `x-loom-source`: URL, `info.version` 2.0.0, sha256
  (above), fetch date. It also writes closed copies of the response schemas (`PodClosed`,
  `ListPodsResponseClosed`, ... : `{"$ref": ..., "unevaluatedProperties": false}`, with
  the nested `Pod`/`NetworkVolume`/`QueuedPod` items closed the same way, and `PodClosed`
  closing the pod's nested `runtime`, `gpu`, `cpu`, `ssh` and `globalNetworking` with
  their own closed copies, D14), because the originals are open (§2.3). Package data (next to the fake's pod fixture), so poolmgr and
  devstack tests can load it through `importlib.resources`; `jsonschema` is already a
  `loom-bench` dependency (`bench/pyproject.toml:19`).
- New `bench/src/loom_bench/providers/runpod_contract.py`: loads the subset and validates
  an instance against a named schema (`Draft202012Validator` with a `referencing` registry,
  as the Understand phase tried), and `assert_no_v1_keys(obj)` (the key list of D14,
  searched recursively).
- `bench/src/loom_bench/providers/runpod_fake.py`, rewritten for v2:
  - `REST = "https://api.runpod.test/v2"`, `GRAPHQL = "https://api.runpod.test/graphql"`,
    `REST_PATH = "/v2"`, `rest_path("/pods") -> "/v2/pods"`; routing by path (`/graphql` →
    GraphQL, `/v2/...` → REST), not by host (`:116`).
  - Lists wrapped with `pagination`; honours `cursor` and `limit` (422 on a bad cursor or
    limit, problem+json); a `page_size` knob forces small pages; unknown parameters ignored;
    `includeClusterPods` hides pods added with `cluster=...` unless true.
  - Pods are v2 `Pod` objects; listings return each pod with `runtime: null` and
    `ssh.direct: null`; `GET /v2/pods/{id}` fills `runtime.ports` (22, and any other
    `N/tcp` in `ports`) after `gets_before_ssh` GETs by id.
  - `POST /v2/pods` validates the body against `CreatePodRequest` (422 + `errors`, like
    v2; knob to switch off for a test that sends a bad body on purpose), then answers 201
    with a `PROVISIONING` pod built from the body (`image`, `disk`, `gpu{id,count,vcpuCount,
    memory}`, `cost` from `cost_per_hr`, `dataCenterId` = the first `dataCenterIds` or a
    default, `createdAt` RFC 3339, `mounts: {}`, `args`/`entrypoint`/`cmd` echoed); a knob
    to answer 202 with a `QueuedPod`.
  - `DELETE /v2/pods/{id}` → 204; missing → 404 `"pod not found"`; cluster pod → 409;
    `rest_delete_status` kept. `GET`/`DELETE /v2/network-volumes...` (items `{id, name, size,
    dataCenter, type}`; a `volume_delete_status` knob for 409); `GET`/`DELETE
    /v2/queued-pods...` (missing id → 404 `"queued pod not found"`). Unknown route → 404
    `"The requested path was not found."`.
  - Every error body is problem+json; `fail[(method, path)]` entries `(status, detail)`
    produce one. `fail` and `bodies()` refuse a path outside `REST_PATH`/`/graphql`
    (raise), so a stale `/v1/...` key fails loudly instead of matching nothing.
  - Any request to `/v2/pods/{id}/action` or a path containing `/stop` raises
    `AssertionError` (Loom never stops, starts or restarts a pod; terminate is `DELETE`).
  - GraphQL: `podTerminate` and `dataCenters` as today; any other document (and
    `dataCenters` with `stock is None`, `:165-169`) → HTTP 400
    `{"errors":[{"message": ..., "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}`,
    as live (`:159-190` answer 200 today). The `"error"` stock entry keeps 200 + `errors`
    (an execution error); only validation errors are 400. `gpu_stock` raises
    `RunpodApiError` either way.
  - A response hook checks every REST response against the closed schemas and
    `assert_no_v1_keys` (D14); `FakeServingRunpod` and `RunpodFaults` go through it too
    (their error bodies become problem+json: today `terminate_fails` answers 500
    `{"error": ...}`).
- `bench/src/loom_bench/providers/runpod_fake_pod.json`: replaced by a v2 `Pod` built from
  the spec's 201 example with Loom's values (and `mounts: {}`), valid against `Pod`; a real
  redacted v2 create answer replaces it after the smoke (§9 step 7). *(After the smokes:
  no create answer was saved, but two real `GET /v2/pods/{id}` answers were. They replace
  the file, redacted, as `runpod_v2_pods/running.json` and `running_no_datacenter.json`
  (README there: source and what was redacted). The fake builds its pods from the first
  (`real_pod()`; `create_response_fixture()` is it with the create's own fields from the
  201 example), a read's `runtime` has the real keys (`cpu`, `gpus[]`, `memory`, and
  RunPod's `http` entry for private 19123 in `ports[]`: first in runs 2 and 4, after
  22/tcp in run 3, so the fake lists it first, or last with `http_entry_last`), and
  `test_runpod_real_pods.py` compares the fake's reads, listings and create answers with
  the real pods key by key and type by type (`runpod_contract.shape_diff`), checks Loom's
  readers on them, and guards the redaction.)*
- `bench/tests/runpod/fakes.py`: docstrings; re-export `rest_path`.
- New `bench/tests/runpod/test_runpod_fake_contract.py`: the fixture vs `Pod`; every fake
  list response (one page and several) vs its `List*Response`; every fake error body vs
  `ErrorResponse`; the bench `pod_body` (default spec, `data_center_ids` set,
  `authorize_account_key` off, the 70B 4× L40S spec) vs `CreatePodRequest`; a v1-shaped body
  is rejected (proves the validator bites); a fake pod carrying a v1 key (`desiredStatus`)
  is rejected by the closed `Pod` and by `assert_no_v1_keys` (proves the open-schema gap is
  closed); every "good" pod, volume and queued-pod fixture of
  `test_runpod_reaper_lambda.py`, `test_runpod_reaper_serving*.py` and
  `test_devstack_m4_pod_ops.py` validates; the subset's recorded sha256 and version are
  present.
- New `services/poolmgr/tests/test_poolmgr_runpod_contract.py`: poolmgr's `pod_body` for both
  M4 models vs `CreatePodRequest`.
- Bench tests that change (Understand report lists them by line): `test_runpod_api.py`,
  `test_runpod_m2_reuse.py` (one host now, `:47`), `test_runpod_provider.py` (bodies
  `:139-223`, `:408-419`; ambiguous-create cleanup `:276-291` (its transport matches
  `/v1/pods`); capacity `:292-384`; status `:425-436`; `/stop` `:445`; datacenter: remove
  `:483-507` (the location helper and its fallback test), rewrite `:468-480`, `:509-518`
  and `:521-525` on top-level `dataCenterId` without `data_center_location`; price
  `:262-266`), `test_runpod_stock_wait.py`, `test_runpod_e2e.py:292-299`,
  `test_runpod_reproduce.py:222-238` (`:222` counts `bodies("POST", "/v1/pods")`; body vs hardware: the
  hardware dict still says `["13.0"]`, the body `gpu.minCudaVersion == "13.0"`),
  `test_runpod_reaper.py`, `test_runpod_reaper_lambda.py` (`MALFORMED_PODS`/`_VOLUMES`
  `:234-296` rebuilt around envelopes; attachment `:195-196` via `mounts`; redirect test
  `:383-408` on `/v2`), `test_runpod_reaper_serving.py` (`runpod_time`, `serving_pod`,
  `_bad_listings` `:523-551`, `_PROBE` `:615-643` serves v2 envelopes and matches on the path
  without the query), `test_runpod_reaper_serving_hardening.py:51-56`, `:121-123`,
  `bench/tests/runner/test_plan.py:490-497`, comments in
  `bench/tests/report/test_as_run_text.py:3` and `test_runpod_scripts.py:236`.
- `services/poolmgr/tests/poolmgr_fakes.py` (`FakeServingRunpod`): path routing
  (`:884-925`); `_serve` (`:927-939`) writes `status`, `dataCenterId`, and `runtime.ports`
  served on GET by id only (`127.0.0.1` stays an IP); `_count_get` (`:941-951`) counts GETs
  by id; `set_status` (`:980-985`); `creates()`/`terminate_requests()` (`:987-999`) built on
  `rest_path`. `poolmgr_faults.py` (`:52-81`): reads and answers the envelope.
  `test_poolmgr_fakes.py:97-115`, `test_poolmgr_mgr_create.py:60-85`,
  `test_poolmgr_mgr_capacity.py:32-38` (v2 400), `test_poolmgr_mgr_restart.py:30-51` and
  `:73-116` (adoption now needs the GET: the test fails on today's `_adopt` once listings
  carry no ports).
- `services/devstack/tests/test_devstack_m4_pod_ops.py`: fixture URLs from the fake's
  constants (`:56-57`), `status=` on `add_pod`, paths via `rest_path` (`:82`, `:93`), plus
  a two-page listing case and a check that `status` lands under `desiredStatus`.
- New tests listed in §7.
- After the merge (D4 "Runtime gaps"): `runpod_fake.py` (a RUNNING pod without ports
  answers `runtime: null`; `runtime_gap`) and poolmgr's `FakeServingRunpod.runtime_gap`;
  tests in `test_runpod_fake_contract.py`, the new `bench/tests/runpod/test_runpod_runtime_gap.py`
  (provider and runner) and `test_poolmgr_mgr_restart.py` (adoption in a gap).

### 6.3 Infra

- `infra/aws/bench/alarms.tf` (new): topic, subscription, and the three alarms of D15
  (`-runpod-reaper-errors` on `Errors`, `-runpod-reaper-not-running` on `Invocations`,
  `-runpod-reaper-queued-pod` on the `Loom/Bench` metric `-runpod-reaper-queued-pods`),
  plus the log metric filter `-runpod-reaper-queued-pod` (pattern `"Loom never queues"`)
  that feeds (c).
- `infra/aws/bench/variables.tf`: `ops_email` (required, validated).
- `infra/aws/bench/outputs.tf`: `alerts_topic_arn`.
- `infra/aws/bench/runpod_reaper.tf:1-2`: the header comment also names queued-pod cancels
  (comment only).
- `bench/tests/aws/test_terraform.py`: `alarms.tf` in `test_terraform_files_present`
  (`:20-23`); new tests pin, for each of the three alarms, its metric, dimension (the
  reaper's `function_name`; none on the queued-pod alarm), statistic, comparison and threshold, period, evaluation
  periods and datapoints, missing-data treatment and both action lists (errors: `Errors`,
  `GreaterThanOrEqualToThreshold` 1, 900 s, 3 periods, 2 datapoints, `notBreaching`; not
  running: `Invocations`, `LessThanThreshold` 1, 900 s, 4 periods, 4 datapoints,
  `breaching`; queued pod: the filter's metric, no dimensions, `Sum`,
  `GreaterThanOrEqualToThreshold` 1, 900 s, 1 period, 1 datapoint, `notBreaching`), that
  the stack has exactly these three alarms and they notify the same topic, and the email
  subscription; the filter (the reaper's log group, metric name and namespace equal to the
  alarm's, value `"1"`, no default); an end-to-end test that runs the real
  `lambda_handler` with a fake transport (a live run cancels a QUEUED entry, raises, and
  its logs and error match the pattern; the next run sees `CANCELLED`, does not raise, and
  logs nothing that matches; the errors alarm's 2 datapoints exceed the 1 error);
  `ops_email` has no default and has a validation; still no 12-digit number (`:34-37`).
- `infra/aws/platform/reaper_serving.tf:9` and
  `infra/aws/platform/tests/platform_m4_prereqs.tftest.hcl:370`: line citations into the
  reaper file, updated to the new lines. No other platform change; `terraform test` still
  passes because it only zips the file.
- Not changed: security groups, Lambda env, compose, CI workflows (no egress allowlist
  names RunPod's host).

### 6.4 Docs

Living passages to change (line numbers as of f47b705):

- `docs/runbook-runpod.md`: `:71` (default `rest_url`; a stale `LOOM_RUNPOD_REST_URL` or
  config `rest_url:` must go, and is now refused); `:104-105` (`costPerHr` → `cost`);
  `:122-123` (body: `cloud: SECURE`, no `mounts`, CUDA floor 13.0, `startSsh`); `:149-154`
  (no location fallback; null `dataCenterId`); `:156-158` (`startSsh`); `:203-206` (v2
  capacity is a 400 whose text is not yet known; what the code matches); `:280-283`
  (`ERROR` reaped like `EXITED`); `:298-306` (pagination, queued pods, cluster rule, mounts,
  volume 409); `:307-324` (the three new alarms and what to do when each mails: errors =
  the reaper runs and fails, the outage the errors alarm would have caught; not running =
  the schedule stopped or was disabled; queued pod = a Loom-named queued pod was found,
  cancelled on a live reaper); `bench reap` exits 1 and shows `terminate failed` when a
  terminate fails (D8); `:319` (a failed listing's traceback names
  `ListingError` or `GET /pods page N failed (…)`, D12); `:337` (no `mounts`); `:497-501` (smoke checklist: API `cost`, plus the v2
  checks of §9 step 7); `:503-505` (record the post-migration smoke there).
- `docs/aws-setup.md`: §4 "Apply the Terraform" `:98-100` (topic, subscription, the two
  alarms; confirm the mail); §8 "Turn on the RunPod reaper" `:202-203` (plan counts: a
  stack that has the reaper sees 6 to add, 1 to change; what each of the three alarms
  means and that the not-running one mails while the schedule is disabled);
  `:213-215` (key scopes: `pods` and `volumes` read and write); `:236-240` (the log line
  counts pages and queued pods; error text becomes `GET /pods page 1 failed (401)`, D12); `:241-256`
  (`ops_email` in tfvars; check the three alarms); "What it costs besides GPU time"
  `:445-450` (the three alarms, about $0.10 a month each, $0.30 in all; the topic and the
  email subscription are free at this volume; the log metric filter publishes only on a
  match, so its custom metric costs nothing in a normal month).
- `docs/security.md`, RunPod section: `:120` (exec exists in v2, not used); `:124-125`
  (`startSsh`); `:148-150` (watchdog unchanged; unverified until M4 C15); `:151-152`
  (`ERROR`); `:167-173` (paths, pagination, cluster and queued rules, the id regex).
- `docs/phase1-m4-spec.md`: citations `:70` (`runpod_reaper_lambda.py:21-23,61-64`),
  `:237` (`runpod_api.py:303`), `:403` (`runpod_reaper_lambda.py:66-67`); a prerequisite
  line: the migration merged and both reapers' dry runs pass on `/v2`; after merge, the M4
  release is a `main` commit at or after the smoke's fixes (§9 step 10).
- `docs/phase1-runpod-plan.md`: `:202` (`ERROR`), `:320` (`cost`), `:350` ("`costPerHr`
  in v1, `cost` in v2"); `:154-155` optional (`runtime.ports`, GET by id).
- `docs/how-to/add-gpu-type.md`: `:152-153` (a floor, sent as `gpu.minCudaVersion`; check
  the catalog's `cudaVersions`), `:161` (`cost`).
- `docs/architecture.md:154`, `docs/cost-model.md:221`, `:252`,
  `docs/benchmark-lab.md:226-227`: `costPerHr` → `cost`.
- `docs/PLAN.md`: `:222` (the reaper's silent failure from about 2026-11-15 and the three
  new alarms); a dated decision row for this migration with the user's four answers and the
  later choice to add the not-running alarm.
- `services/poolmgr/README.md`: `:196` (the mapping comes from `runtime.ports` on a GET);
  add to "What M4 must check": the v2 body accepted for the serving pod and 8443 mapped.
- `CLAUDE.md` status line: "RunPod REST v2 migration (spec
  `docs/runpod-v2-migration-spec.md`, PR #N): `rest.runpod.io` died about 2026-11-15; the
  bench, the FP8 smoke and M4 were blocked until it merged; post-merge steps in the spec §9."
- No change: `docs/phase1-contracts.md` (D4 keeps it true), `infra/aws/platform/README.md`
  (no new platform alarm; the later `site_email` change, decided 2026-12-03, adds one row
  there, §9 step 2), `README.md`, `docs/runbook.md`.

Historical records, left alone: `docs/phase0-acceptance.md` (72, 118, 282, 420-470, 1001);
`docs/benchmark-lab.md` 755, 844-847; the dated result paragraphs inside
`docs/runbook-runpod.md` (386-387, 425-447, 455-466, earlier smoke results near 503-508);
`docs/m4-local-gateway-check.md:33`; `docs/phase1-m2-spec.md`; `docs/phase1-m3-acceptance.md`;
`docs/phase1-m1-acceptance.md`; `reports/`; `docs/writeups/`, `docs/perf/`.

## 7. Test plan

### 7.1 Order (TDD: each step's tests first, failing on `main`)

1. **Contract.** Vendor script and subset; `runpod_contract.py`;
   `test_runpod_fake_contract.py` (fails on today's fake and bodies).
2. **Fake.** Rewrite `runpod_fake.py` and the pod fixture; contract tests pass; fake unit
   tests for pagination (page size, cursor, 422s), path routing, the `/action` guard, the
   stale-path guard on `fail`/`bodies`, 204/404/409, GraphQL 400.
3. **Pagination.** One table of page sequences (each rule 1-11 of §5, plus good one-page,
   multi-page and exact-multiple walks) run against `paginate`, `RunpodApi.list_pods` and
   the Lambda's three listings.
4. **Client** (`test_runpod_api.py`): `check_rest_url` (refuses `https://rest.runpod.io/v1`,
   `https://api.runpod.io/v1`, `.../v2/pods`, accepts `.../v2` and `.../v2/`); settings
   load fails on a stale `LOOM_RUNPOD_REST_URL` (`bench run`), and `bench reap` logs the
   WARNING and uses the v2 default; the 404 rule per endpoint (`pod not found` → gone for
   get and delete; route-miss, API Gateway 404, `resource not found` and `network volume
   not found` on a pod path → error; `queued pod not found` on a queued cancel → gone, while
   a route-miss, `pod not found` or `resource not found` there → error, and `queued pod not
   found` on a pod path → error); 301 and 302 on
   get, delete and list → error, and `get_pod` never returns None for them; a 200 with a
   body on delete → error; `Retry-After` (12 → 12 s, 120 → 30 s, junk → 2 s) and the create
   retried on 429 only; `no_capacity` table (each phrase at 400 → True; same text at 500,
   409, 422 → False; another 400 → False, including the spec's `request could not be
   processed`); 201 vs 202 (cancel sent, error raised) vs 200; body cap; `public_port` cases
   (entry missing, `public` null, `type` http, `type` `TCP` accepted, a key missing, `ip`
   null, `ip` a hostname → error, two ports same IP);
   id regex cases (live-like, `pod_abc123`, cuid accepted; `../x`, `a/b`, `A1B2C3`, `ab`,
   `x%2f` refused); `cuda_floor` (`["13.0","12.8"]` → `12.8`, `["12.10","12.9"]` → `12.9`).
5. **Bench provider and reap**: bodies (§4.2, including `startSsh` on/off), status
   handling (`PROVISIONING`/`STARTING` wait, `ERROR` lost), cost fail-closed, the
   multi-GPU scale rule (a 2-GPU fake answering the per-GPU price is refused, the per-pod
   price accepted), the create answer's `gpu.id`/`gpu.count`/`cloud` check, datacenter
   rules (null at `RUNNING` waits, then times out), stock wait on v2 400 capacity, a 400 rule violation not waited out, 5xx ambiguous
   cleanup through a paginated name lookup, and the same cleanup on a 201 without an `id`
   and on another 2xx; `bench reap` with `ERROR`; a terminate that fails after retries
   raises `ReapFailed`, is reported `terminate failed` (never `gone`, row left live), and
   `bench reap` exits 1.
6. **Lambda**: rules on v2 shapes; never acting before every listing passes (a failing or
   malformed page 2 of pods, volumes or queued pods → zero DELETEs, with a positive control
   that the same fleet with a good page 2 deletes); cluster rule; queued cancel and the
   raise; mounts validation and attachment through `mounts.network`/`global`; volume 409
   inside and outside the 10-minute window; pod 409; 404 rule; the redirect test on `/v2`;
   the `_PROBE` subprocess on v2 envelopes; deletes and cancels answering 200 instead of
   204 → `failed`; a queued cancel answering 404 `queued pod not found` → gone, not
   `failed` (the run still raises for the queued find), and one answering any other 404 →
   `failed`; a two-page pod listing → no volume deletes that run (pods still reaped).
7. **Poolmgr**: fakes; contract; create body; v2 capacity → `NoCapacity`; 409 →
   `CreateFailed`; two creates whose answers have `cost: 0` give one failed pod with its id
   and a cost on the row (`billed_micros > 0`), then the `price_too_high` hold and no third
   POST; a non-US datacenter at create → `_fail` (counted; with
   `max_replacements_per_hour: 1` the second one holds the model); a `gpu.count` mismatch
   → `_fail`; the row's rate is `max(api, listed) + disk`; the 2-GPU per-GPU price → hold;
   `ERROR` lost; adoption reads each pod by id (fails on today's code), and a failing GET
   at adoption fails `start()` without failing or terminating any pod; `endpoints` refuses a
   non-US datacenter and returns None for a null one; an ambiguous create (502, 503,
   timeout) that cleaned up a pod leaves a `terminated` row with the pod id and a cost of at
   least the listed price, failed `create_failed`; a 200 or a 202 create answer is
   `unusable`, counted (`create_unusable`: `crash_loop` after two creates), each row billed.
8. **Devstack**: `test_devstack_m4_pod_ops.py` (§6.2).
9. **Terraform**: `bench/tests/aws/test_terraform.py` (§6.3): the errors alarm
   (`evaluation_periods = 3`, `datapoints_to_alarm = 2`, `notBreaching`) and the
   not-running alarm (`Invocations`, `LessThanThreshold` 1, `period = 900`,
   `evaluation_periods = 4`, `datapoints_to_alarm = 4`, `treat_missing_data =
   "breaching"`), the queued-pod alarm and its log metric filter, and the end-to-end
   handler run against the filter's pattern, all on the same topic, written first and
   failing on `main` (no `alarms.tf`).
10. **Docs** (§6.4), then the audit (§7.3).

### 7.2 Running

Locally only light runs (memory: heavy runs go to CI): on Windows pass directories, e.g.
`uv run pytest -q -n 4 bench/tests/runpod bench/tests/aws bench/tests/runner/test_experiment.py
services/devstack/tests/test_devstack_m4_pod_ops.py`, and `uv run mypy --platform linux
bench/src` (plus the poolmgr and devstack mypy lines of CLAUDE.md). The poolmgr suite and
the full suite run in CI on the pushed branch; the PR's changed test files run 20 times in
`flake-check`.

### 7.3 Negative-assertion audit

Assertions that "nothing happened" pass vacuously once paths change. Each one below is
rewritten on helpers built from `rest_path`, and the audit is recorded in the PR:

- bench: `test_runpod_provider.py:297` (`bodies("GET", "/v1/pods") == []`), `:445` and
  `test_runpod_e2e.py:299` (no `/stop`: now no `/action` and no `/stop`, and the fake
  raises on either), the Lambda's and `bench reap`'s dry-run "only GETs" tests
  (`test_runpod_reaper_lambda.py:317-327`, `test_runpod_reaper.py:89-95`), the failed and
  malformed listing tests (`test_runpod_reaper_lambda.py:257-296`, `:333-342`;
  `test_runpod_reaper_serving.py:554-569`); `test_runpod_reaper_serving_hardening.py:123`
  (`deleted(rp, "networkvolumes") == []`: the helper at `:51-56` filters on the
  `/v1/{kind}/` prefix, so both the helper and the kind, `network-volumes`, change).
  The `deletes(rp) == []` assertions built on `test_runpod_reaper_lambda.py:79-80` filter on
  the method only and need no entry.
- poolmgr: `creates() == []` at `test_poolmgr_mgr_create.py:247`, `:263`;
  `test_poolmgr_mgr_ca_expiry.py:69`; `test_poolmgr_mgr_spend.py:89`, `:112`;
  `test_poolmgr_mgr_restart.py:139`; `test_poolmgr_gateway_loop.py:661`;
  `len(creates()) == 0` at `test_poolmgr_mgr_replicas.py:50`;
  `terminate_requests(...) == 0` at `test_poolmgr_mgr_health.py:110`, `:131`, `:154`;
  `test_poolmgr_mgr_idle.py:40`; `test_poolmgr_mgr_spend.py:183`;
  `test_poolmgr_mgr_restart.py:66`, `:138`; `test_poolmgr_local_backend.py:342`.

Three guards make them able to fail: (1) the fake refuses `bodies()`/`fail` keys outside
its REST path or `/graphql`; (2) one positive test per helper (`creates()` sees a real
create; `terminate_requests()` counts a REST delete and a GraphQL `podTerminate`; the
Lambda's `deletes()` sees a live delete); (3) a one-off mutation run, recorded in the PR:
make `creates()`, `terminate_requests()` and `deletes()` return empty, run the affected
files (≤ `-n 4`), and list the tests that fail; each negative assertion above must have a
positive sibling in that list.

## 8. Verification matrix

U = unit tests; L = live free read (done 2026-12-03); D = post-merge dry-run invoke of a
reaper (free); S = the paid `runpod-smoke` (≤ $2.25, two 1× L40S pods); M = M4 only;
X = unverified.

| Behaviour | Verified by |
|---|---|
| Base URL, Bearer auth, no trailing slash, v1 path dead | L, U |
| List envelopes and `pagination` keys (pods, volumes, queued) | L (empty lists), U, D |
| Multi-page walk on Loom's own lists | U only (mechanics L on `/v2/catalog/templates`) |
| Bad cursor and bad `limit` are 422; unknown parameters accepted (200) | L (empty account: "ignored" itself per the note) |
| List 413 "response too large" | U only (fail closed) |
| 404 texts: pod, volume and queued pod not found vs route miss | L (queued pod: `GET` by a made-up id, 2026-12-03; the `DELETE` 404 per the spec's shared `NotFoundError`), U |
| 3xx never read as success | L (the 301 exists), U |
| `includeClusterPods=true` accepted | L; cluster members themselves X |
| Stale `rest_url` refused | U |
| Pod list items carry `env`, `mounts`, `status`, string `id` (reaper prerequisites) | S + D during the smoke (§9 step 7) |
| `runtime`/`ssh.direct` null in listings; adoption GETs | U; adoption with real pods M |
| Bench create body accepted (201), no unknown property | U (schema), S |
| Poolmgr create body accepted (ports 22 and 8443) | U (schema), M |
| Create answer: `PROVISIONING`, positive `cost`, `dataCenterId` set | S |
| Omitted `mounts` gives no persistent volume | S |
| Create answer echoes `gpu.id`, `gpu.count`, `cloud` | U, S |
| `cost` is compute only (no volume disk) | S (spec text); S reconciles accrual with billing |
| `cost` per pod, not per GPU | X until M4 (the smoke's 1-GPU pods cannot tell); the multi-GPU scale rule (D10) fails closed meanwhile |
| CUDA floor `13.0` matches hosts | L (catalog: 13.2 hosts for L40S and H100), S (L40S) |
| `dataCenterIds` honoured (a limit or a preference); US prefix check | M (the smoke pins no datacenter); a null `dataCenterId` at `RUNNING` M (the smoke samples two pods) |
| Capacity 400 `detail` text | S only if the smoke meets a refusal; else M or X |
| 409 concurrency, 402, 403 on create | U only |
| 202 never happens | U (Loom never sends `queue`) |
| SSH port 22 from `runtime.ports`, an IP | S |
| Port 8443 mapped on the same IP | M |
| `startSsh` injects the account key (needs keys registered on the account) | X (S only if someone tries an account-key login during the smoke) |
| `DELETE /v2/pods/{id}` 204 with the account key | S |
| GraphQL fallback on 401/403 | U only |
| `podTerminate` still exists | L (§9 step 0, done 2026-12-03: exists, `input: PodTerminateInput!`) |
| `RUNPOD_API_KEY`/`RUNPOD_POD_ID` injected | S (the presence flags of `start_engine.sh`, §6.1) |
| `podTerminate` with the pod-scoped key | M (C15) |
| `RUNPOD_DC_ID` injected | S only from the pod-side `data_center` sysinfo line in the engine-start log (the recorded `data_center` prefers the API's value, `runpod.py:766`) |
| Pod id format vs the regex | L (billing `podId`), S (logged create id) |
| Volume id format | X (Loom creates no volumes) |
| Bench key and bench reaper key: write scopes (`pods:write`; reaper also `volumes:write`) | §9 step 0b (console check or a 404 probe, the user's yes); otherwise X until a live delete |
| Bench reaper key: read scopes (`pods:read`, `volumes:read`) | D |
| Serving reaper key works | D |
| Manager key works | §9 step 5 (Run Command, status only) or M (C0) |
| Lambda end to end on v2 with real pods listed | S + D (dry-run invoke while the smoke's pods run) |
| Volume 409 rule, cluster rule, queued cancel | U only |
| 429 `Retry-After` | U only |
| `ERROR` handling | U only |
| Bench errors alarm exists, mails ops | U (Terraform tests), post-apply `describe-alarms`, the user confirms the subscription and `list-subscriptions-by-topic` shows a real ARN; firing X unless the optional `set-alarm-state` test runs (§9 step 3) |
| Bench not-running alarm exists, reads the live schedule | U (Terraform tests), post-apply `describe-alarms` shows it `OK` within about 20 minutes (the reaper has run every 15 minutes since 2026-10-30, failing runs included); firing X (it would fire if the schedule were disabled; not tested: disabling the live reaper's schedule is not worth the gap), delivery shared with the errors alarm's topic |
| Bench queued-pod alarm (c): filter pattern matches the Lambda's queued warning and raised error, not the summary line | U (Terraform tests, including the end-to-end handler run), post-apply `describe-alarms` (`OK`) and `describe-metric-filters`; firing X (it needs a Loom-named queued pod; delivery shared with the errors alarm's topic) |
| Platform P1a/P1b | existing tftests; actions on from M4 |
| `gpu_stock`, `GPU_RUNTIME_QUERY` on GraphQL | L; GPU runtime data M (C9) |

## 9. After the merge (in order; each gated step needs the user's yes)

Every step below is run by the main session, one at a time; no workflow agent makes a live
RunPod or AWS call beyond the read-only reads of the user's answer 2.

0. *(Done 2026-12-03, before the merge, with the user's yes: the mutation exists, argument
   `input: PodTerminateInput!`.)* The GraphQL validation-only
   probe for `podTerminate` (a `query` that spreads a fragment on `Mutation`; validation
   only, no execution). Proves the mutation and its argument shape exist; not the
   pod-scoped key. Reason it gates the smoke: the smoke's $2.25 bound assumes something
   stops its pods at their TTL, and of the four stoppers (the runner's REST `DELETE`, its
   GraphQL fallback, the pod watchdog, the bench reaper) none is yet verified on v2.
   0b. *(Free, before step 7.)* The write scopes: the user confirms in the RunPod console
   that the bench key and the bench reaper key (`loom/runpod-reaper-api-key`) carry pods
   write (the reaper key also volumes write); or, with the user's yes, one `DELETE
   /v2/pods/<made-up id>` with each key, expecting 404 `pod not found`, not 403.
1. **Bench apply.** First get the bench Terraform state and `terraform.tfvars`: found on
   neither checkout here (Windows, WSL); probably on the user's MacBook (user,
   2026-12-03). Either copy `terraform.tfstate` and `terraform.tfvars` from the MacBook's
   `infra/aws/bench` into this checkout's `infra/aws/bench` (the stack has no `backend`
   block, so the state is that local file; both names are gitignored by the root
   `.gitignore`'s `*.tfstate`, `*.tfstate.*` and `*.tfvars`, checked with `git
   check-ignore -v` on 2026-12-03; copy `terraform.tfstate.backup` too if present, and
   afterwards apply only from this checkout, since two diverging copies of a local state
   would plan duplicates), then `terraform init`; or run this step's plan and apply on
   the MacBook, with its checkout at the merge commit. Without the state an apply would try
   to create duplicates; without the tfvars it would also flip `runpod_reaper_dry_run` back
   to its default `true` and need `-var owner=...`. Add `ops_email = "ops@jacamar.dev"`.
   Read the bench account (free: 0 pods, 0 volumes, 0 queued) right before, because the
   bench reaper is live (`runpod_reaper_dry_run = false`) and reaps on its next tick.
   `terraform plan`, show the summary (expected: 6 to add: topic, subscription, the errors
   alarm, the not-running alarm, the queued-pod log metric filter and the queued-pod alarm;
   1 to change, the Lambda's code), **the user says yes**,
   apply. Expect the not-running alarm to settle in `OK` (the schedule has invoked the
   reaper every 15 minutes, failing runs count as invocations; it would fire only if the
   schedule stopped, e.g. disabled in the console). The errors alarm may start in `ALARM`,
   because the old code's failures are inside its 45-minute window, and go `OK` after two
   clean runs on the new code; while the subscription is unconfirmed (step 3) SNS delivers
   neither mail. The queued-pod alarm's metric has no datapoint until a queued find; with
   missing data `notBreaching` it settles in `OK` (it may show `INSUFFICIENT_DATA` for the
   first minutes). `describe-alarms` for all three after about 45 minutes: all `OK`.
   *(Done 2026-12-04 04:35 UTC from the Windows PC, Terraform 1.16.7: 6 added (the
   `loom-bench-alerts` topic and its subscription; the reaper errors, not-running and
   queued-pod alarms; the queued-pod log metric filter), 1 changed (the RunPod reaper's v2
   code). The bench state now lives only on this PC (`infra/aws/bench/terraform.tfstate`,
   gitignored); the MacBook's copies are to be retired: the user renames them on the Mac
   (`terraform.tfstate*` to `*.moved-to-pc`, in its `infra/aws/bench`; not confirmed done as
   of 2026-12-04, so a stale state may still sit there). Never apply the bench stack from
   the Mac again. The Phase 0 results DB (41 experiments, $142.40) was found on neither machine;
   the user chose a fresh results DB (2026-12-04), so `bench/budget.yaml`'s `overall_cap`
   counts against an empty history (the effective cap is still the least of the
   experiment's `max_spend`, the per-experiment and the overall remaining). On 2026-12-05
   the user decided to count the lost DB's $142.40 as carried-over spend and raise
   `overall_cap` by $150, from $249.75 to $399.75 ("count it but we can increase the budget by 150 to 400 to compensate and not lose bench quality";
   [PLAN.md](PLAN.md), "Gate rule and audit answers"). The raise lands only in the same
   change that records the carry-over as spend the budget check counts (the $142.40, the
   PC's WSL DB's $3.90 and the operator EC2 DB's spend), never before it; until that
   change merges, the cap in force is `bench/budget.yaml`'s $249.75. The bench
   results DB on this PC is a standalone container, `loom-bench-postgres` (postgres:16,
   127.0.0.1:5433, volume `loom-bench_pgdata`), not compose: the dev stack's network pins
   subnet 10.213.0.0/24, so a second compose project cannot create its network.)*
2. **Platform apply.** In the gitignored `infra/aws/platform/terraform.tfvars`, set
   `ops_email = "ops@jacamar.dev"` and `site_email` = the current `ops_email` value (e.g.
   `site_email = "you@example.com"`). `site_email` (default `ops_email`; decided
   2026-12-03) feeds the site parameter's `ops_email` key (`site.tf`), which `loom-deploy`
   uses as Caddy's TLS contact (`deploy.py:1559`) and as the acceptance run's
   `--admin-email` (`deploy.py:2671`); the admin account and the SES sandbox's verified
   recipient are tied to that address, so the site parameter does not change. `terraform
   plan`, show the summary. Expected: `Plan: 1 to add, 2 to change, 1 to destroy`;
   `aws_lambda_function.serving_reaper` updated in place (code hash);
   `aws_budgets_budget.monthly` updated in place (its 4 notifications' subscriber);
   `aws_sns_topic_subscription.ops_email` replaced (`endpoint` forces a new subscription,
   pending confirmation until step 3, so no platform alarm mail until then);
   `aws_ssm_parameter.site` not in the plan. If the plan shows any change to
   `aws_ssm_parameter.site`, stop: `site_email` does not equal the current address; fix
   `terraform.tfvars` and plan again, never apply a site parameter change here. Anything
   else in the plan: stop and report. Then **the user says yes**, apply.
3. **User**: confirm both subscription mails in the jacamar.ops inbox (Claude cannot
   read it): the bench topic `loom-bench-alerts` (step 1) and the platform topic
   `loom-platform-alerts` (step 2). Then `aws sns list-subscriptions-by-topic` (free read)
   for each topic ARN: expect a real subscription ARN, not `PendingConfirmation`, for
   both. Optional, with the user's yes: one `aws
   cloudwatch set-alarm-state --state-value ALARM` on the bench errors alarm to prove
   delivery (the next evaluation sets it back; one mail each way). The not-running alarm
   shares the topic, so that proves its delivery too.
   *(Platform half done 2026-12-03: `loom-platform-alerts` has a confirmed subscription
   to ops@jacamar.dev. Delivery proved with the user's yes on the platform topic instead
   of the bench one, which waits on step 1: `set-alarm-state --state-value ALARM` on
   `loom-platform-h1-gateway-down` (actions on, 60 s period, ALARM and OK actions) at
   20:28:22 UTC; the next evaluation set it back to `OK` at 20:30:00;
   `describe-alarm-history` shows both transitions and a successful SNS action for each;
   the user received both the ALARM and the OK mail at jacamar.ops@gmail.com.
   Bench half done 2026-12-04: the user confirmed the `loom-bench-alerts` subscription;
   `describe-alarms` at about 21:50 UTC: `loom-bench-runpod-reaper-errors`,
   `loom-bench-runpod-reaper-not-running` and `loom-bench-runpod-reaper-queued-pod` all
   `OK`.)*
4. **Dry-run invokes** of both reapers (`{"dry_run": true}`, free): expect success, 0 Loom
   resources, the new log line. The serving one proves `loom/platform/serving-runpod-key`.
   *(Bench half done 2026-12-04: the dry-run invoke of `loom-bench-runpod-reaper` after
   step 1's apply succeeded with 0 pods, 0 volumes and 0 queued pods. During smoke run 1
   (step 7, 05:21 UTC): status 200, no `FunctionError`, `kept` 1 (the live smoke pod), one
   page each of pods, volumes and queued pods; during run 2 (about 10:55 UTC): `kept` 1,
   the live pod. Serving half done 2026-12-03, right after step 2's apply: the dry-run
   invoke of the serving reaper passed on v2, which also proves
   `loom/platform/serving-runpod-key`.)*
5. **Manager's key** (`loom/platform/poolmgr-runpod-key`): `GET /v2/pods?limit=1` from the
   box by Run Command, printing the status code only; or leave it to M4's C0.
   *(Done 2026-12-03: HTTP 200. The Run Command read the secret with the instance role
   into a 0700 `mktemp -d` directory, removed on exit, and passed the key to curl as a
   header file (`-H @file`), so it was never in argv or the command output; only
   `http_status=200` was printed.)*
6. **WSL bench setup**: `RUNPOD_API_KEY` (set without echo) and the results DB.
   *(Done 2026-12-04 on WSL Ubuntu-24.04: `~/.loom-bench.env` holds no secrets; the bench
   key is passed per command through `WSLENV`. Preflight: key found, bench account empty,
   the RunPod secret `hf_token` present, the AWS identity the IAM user used for
   presigning, settings load with the v2 URLs, clean tree. Results DB: step 1.)*
7. *(Ran 2026-12-04 in four runs, none passed: $3.87 by the bench account's balance ($143.0008 before
   run 1, $139.1334 after run 4; the DB accrual is $3.90, 3,904,562 micros in `bench_spend`;
   the per-run figures below, rounded to cents, sum to $3.91). The user approved the
   re-runs that day, then chose to stop paying for smokes. No run passed end to end. The v2
   paths were exercised one by one across runs 1-4 (create, including a capacity 400 and
   stock steering; GET and list; a runtime gap tolerated; REST `DELETE`; the TTL
   watchdog's `podTerminate`; reaper dry runs; engine start, load jobs, evals,
   divergence, the gate; the stall guard): no end-to-end smoke pass yet. This step's pass
   rule, one clean `runpod-smoke` ("stop and report on any failure", below), is not met.
   Corrected 2026-12-05 under the user's rule of that day ("i am very against having
   explained misses if the test is not good"): the earlier wording here (PR #65) recorded
   more than the runs showed, and the repository never held the user's own words for it.
   Never seen live on the final code:
   - no single commit ran every step;
   - evals, divergence and the gate ran only in run 1 (6b7128b), before every fix (#61-#64,
     #67);
   - SGLang ran only in run 1 (pod `8nfbs6eqvt7afw`), so its create, start and terminate,
     the two-pod reaper `kept` check and the accrual across two pods never ran on the final
     code;
   - #64's restart never fired (run 4's ~6 MB/s stayed above its 64 MiB per 120 s floor;
     run 3 predates #64);
   - #67's too-slow check never ran live (merged after the runs);
   - §2's S row "A created pod starts `PROVISIONING`" was recorded as `RUNNING`: no create answer was
     saved (PR #66 used two `GET` answers), and the bench records neither the create
     answer's `status` and `mounts` (`providers/runpod.py`: `Host.info` keeps the GPU
     type, the datacenter and the cost) nor the `DELETE`'s status (`runpod_api.py`'s
     `delete_pod` also takes a 404 `pod not found` as done, and logs neither);
   - the accrual-against-billing check covered one of run 1's two pods.
   What closes it. A run closes v2 only if it passes every check this step lists below:
   exit 0 and `completed`; the create answer's `id`, `status` `PROVISIONING`, `cost`,
   `gpu`, `cloud`, `dataCenterId` and `mounts` with no `persistent`; the SSH address from
   `runtime.ports`; the `DELETE`'s 204; the sysinfo `data_center` line and both presence
   flags; any capacity 400's `detail`; the bench reaper's dry-run invoke while the pods
   run, with `kept` equal to the live pods (from the PC with the operator's admin profile
   and `aws.exe`: the operator EC2's role cannot invoke it); the DB accrual against `GET
   /v2/billing/pods` for every pod; every pod gone from the list; and
   `docs/runbook-runpod.md` Section 5. Each check needs saved evidence; a check whose
   evidence the run does not record is not seen, never passed. So v2 cannot close on
   `main` as of c501e90: a bench change that records the redacted create answer's
   `status` and `mounts` keys and logs the REST `DELETE`'s status code (bench code, not
   this record) must be on the release the closing run uses. The US-pinned
   `runpod-smoke-fp8` on that M4 release (M4 spec §3 step 3) can then close v2 **for the
   vLLM serving path only**: it runs one pod (one L40S, `vllm` then `vllm-fp8`), with no
   SGLang, no code-completion workload and the `phase0-strict` subset, so the SGLang path,
   the two-pod `kept` check and the accrual across two pods stay open until a full
   `runpod-smoke` on the final code passes (a separate paid yes). A failure stays a
   failure, and v2 stays open if both of the FP8 smoke's runs fail. How a v2-only failure
   counts against M4's two-run limit is M4 spec §3's (`MAX_SMOKE_RUNS`); a run that never
   got a pod neither closes v2 nor counts as one of the two (user, 2026-12-04, M4 spec §9
   Q9(c)). #64's restart and #67's too-slow check fire only on a slow host, so a clean
   pass will not show them firing: they stay unit-tested only.
   - Run 1: experiment 57733138, `main` 6b7128b, exit 8, $0.70 (DB accrual $0.6998;
     balance drop $0.6986 once billing settled). vLLM pod `eruw78gepmmlqr` and SGLang pod
     `8nfbs6eqvt7afw`, Secure 1x L40S, US-NC-1. Create and GET fields: `id`, `status`
     `RUNNING`, `cost` 1.09, `gpu` `{count: 1, id: "NVIDIA L40S"}`, `cloud` `SECURE`,
     `dataCenterId` `US-NC-1`, `mounts` `{}` (no `persistent`), `ports` `["22/tcp"]`;
     `runtime` null until ready, then `runtime.ports` with 22/tcp (e.g.
     103.196.86.16:53393). Pod-side sysinfo: `data_center` US-NC-1, `runpod_pod_id_set` 1,
     `runpod_api_key_set` 1, `job_isolation` ok. The runner terminated both pods (REST
     `DELETE` succeeded, no GraphQL fallback logged). Billing: `GET
     /v2/billing/pods?podId=eruw78gepmmlqr` gave `totalAmount` $0.2868 for 941 s against
     a DB accrual of $0.2883 (0.5%). Evals 1.0 on both cells at n=4; divergence KL 0.0005
     nats, top-1 98.44%; gate inconclusive (expected at n=4). 9 of 36 load reps failed on
     the runtime gap (D4 "Runtime gaps"), fixed by PR #61 (8a97ff5).
   - Run 2: experiment bb8c6d53, `main` 8a97ff5, exit 1, $1.11, 0 runs. vLLM pod
     `9wuce7pczqzwo7` (`dataCenterId` null in v2 GETs while RUNNING with 22/tcp mapped)
     hung in the engine start before the engine printed anything (CPU and GPU util 0)
     until its 60-min TTL; the pod's own TTL watchdog terminated it (GraphQL
     `podTerminate` with the pod-scoped key; `HostLost` not-found after 3616 s). Fixed by
     PR #62 (899ab7b: stall guards, a start deadline under the TTL), ported to the pool
     manager by PR #63 (ce67d7c); `docs/runbook-runpod.md`, "An engine start that hangs
     before the engine prints anything".
   - Run 3: experiment 4efc4d31, `main` 899ab7b, exit 1 (130: a SIGINT raced the
     failure), $0.99, 0 runs. The L40S create was refused with HTTP 400
     `no_capacity=True`, detail `There are no longer any instances available.` (the
     capacity regex matches it); stock appeared in EU-NL-1 after 92 s. The HF download
     (`snapshot_download`) trickled (3.85 GB in 38 min, then 656 B/s) while a fresh curl
     from the same pod got 10.4 MB/s; #62 failed the start cleanly at its TTL-limited
     deadline (`weight download not done within the start's 3208s`). Fixed by PR #64
     (eb73cb9): a stalled or trickling download restarts (64 MiB per 120 s, 3 restarts,
     alternating xet and HTTP); runbook "A weight download that trickles".
   - Run 4: experiment 56630e3b, `main` eb73cb9, exit 1, $1.11. A capacity 400 again,
     EU-NL-1 after 62 s; `weights_ready` at 2759 s (46 min, about 6 MB/s), engine healthy
     at 2888 s, 18 load runs completed, then the pod's TTL watchdog terminated it at
     3615 s (`HostLost`). A full v2 pod JSON with `runtime` filled was saved for the
     fake's fixture.
   Why no clean pass: L40S stock was in EU-NL-1 only, and HF downloads there (about
   6 MB/s) do not fit the smoke's 60-min TTL; run 1, in US-NC-1, downloaded within its
   9-min cold start. Follow-ups: the fake's fixture from the saved v2 pod JSON, done by
   PR #66 (9339357; two real `GET` answers, no create answer, §6.2); the download-speed
   risk for M4's 70B, answered by the user in M4 spec §9 Q9 and built in PR #67
   (076e3db).)*
   **Paid smoke `runpod-smoke`** (approved, once, ≤ $2.25, clean `main` at the merge commit,
   `bench plan` first; stop and report on any failure, no retry without asking). While its
   pods run, one dry-run invoke of the bench reaper: expect success and `kept` equal to the
   live smoke pods (proves list items carry `env`, `mounts`, `status` and ids the reaper
   accepts). If that invoke fails, the reaper is no backstop for this run: watch the pod
   list at the TTL and terminate by hand anything left. From the run's logs and DB record:
   the create answer's `id`, `status`, `cost`, `gpu`, `cloud`, `dataCenterId`, `mounts`
   (expect no `persistent`); the SSH address from `runtime.ports`; DELETE 204; the pod-side
   `data_center` sysinfo line and the `RUNPOD_POD_ID`/`RUNPOD_API_KEY` presence flags; any
   capacity 400 `detail` (add it to the regex if it does not match). After the run,
   compare its DB accrual with RunPod's billing records for the two pods (`GET
   /v2/billing/pods`, a free read with the bench key), as the earlier smoke compared the
   balance drop (`docs/runbook-runpod.md:508`). Save one redacted v2 pod JSON to replace the fake's fixture in a
   small follow-up PR (done: PR #66). If `mounts.persistent` appears, stop and decide (D5).
8. **Lease writer key** into `loom/platform/poolmgr-lease-writer`
   (`infra/aws/platform/README.md` "M4", operator step 2; a Windows-safe variant). Free,
   any time. *(Done 2026-12-03. Before: no access key on `loom-poolmgr-lease-writer`, no
   value in the secret. aws.exe on Windows does not take `file:///dev/stdin`, so
   `create-access-key --query '{access_key_id: ..., secret_access_key: ...}' --output
   json` wrote into a file in a new 0700 temp directory (never printed), a shape check,
   `put-secret-value --secret-string file://<that file>`, the directory removed on exit
   whatever happened, and the new key deleted if the put failed. After: one Active key,
   the secret has one version (`AWSCURRENT`).)*
9. **User**: fund the serving account (≤ $32.50, auto-pay and auto-reload off).
   *(Funded with $50 by 2026-12-04; the user raised the bound to $50 the same day, M4
   spec P5 and §9 Q8: the balance is a backstop, M4's cap stays $35 and the guard 32.5.
   Auto-pay and auto-reload off: confirmed by the user 2026-12-04.)*
10. **M4**: the M4 release is `main` 076e3db (the merge of PR #67), with the smoke's
    fixes (#61-#64), M4's serving balance and reaper-tail rules (#65), the fakes checked
    against real v2 pods (#66), and the weight download's too-slow check with the FP8
    smoke's US pin and download floor (#67; M4 spec P16 and §9 Q9), not the migration's
    merge commit 137a509: #63
    (the stall guards and start deadline) and #64 (the download restart) change the pool
    manager, which M4 runs (M4 spec P16; update the handoff); the user runs the `images`
    dispatch on `main` while it is still 076e3db (not run as of 2026-12-04); M4's apply with
    `serving_reaper_enabled = true`, `serving_reaper_dry_run = false` (P1a/P1b actions on).
    Both have the user's yes (M4 spec §9 Q1); confirm the unpause first.

## 10. Decisions to revisit and open questions

Where this spec departs from or adds to the main session's decisions (items 10-20 come
from the fact-check of 2026-12-03; items 4, 26 and 31 were updated later that day with the
live queued-pod 404 text and the user's alarm choice; each says what changed and why):

1. **5xx is no longer capacity** (D2). The main session allowed keeping today's 5xx rule
   "if still sensible"; this spec drops it, because v2 moved capacity to 400 and a 5xx may
   hide a created pod that the capacity path would not clean up in poolmgr.
2. **A 429 on create is retried** (D2, D11). Not in the main session's list; based on the
   spec's statement that rate limiting precedes deployment processing, and RunPod's own
   create sample retries 429 in place; the orphan sweep and reapers backstop a duplicate.
3. **The id regex widens to allow `_`** (D8). The main session asked to "keep the check but
   make it fit"; `^[a-z0-9][a-z0-9_]{5,63}$` keeps the path-safety purpose and avoids the
   stuck-pod case.
4. **The 404 "gone" rule is per endpoint, and narrower than first written** (D3, changed
   twice). First draft: one regex for every endpoint, including the spec's generic
   `resource not found` and a guessed `queued pod not found`. Fact-check: `pod not found`
   only for pods, `network volume not found` only for volumes, and any queued-pod cancel
   404 an error, because the queued text had not been seen. Now (2026-12-03, after a live
   read with the user's yes: `GET /v2/queued-pods/zz9madeup0001` answered 404
   `{"detail":"queued pod not found",...}`): `queued pod not found`, exact and only on the
   queued-pod endpoint, means already gone, like `pod not found` for pods; any other 404
   there is still an error. Reason for per endpoint: with one regex a pod DELETE misrouted
   to a volume or queued path would read as done; the generic text was never seen live.
5. **Missing `cost` now fails the bench run** (D10), where v1 fell back to prices.yaml; the
   now-unreachable `prices_yaml` basis branch is removed.
6. **A Loom-named queued pod makes the reaper raise after cancelling** (D8), and a
   Loom-named cluster pod stops the whole run (nothing reaped). Both trade a possible
   alarm for never acting on a surprise. On the bench stack the queued find mails through
   its own alarm (D15 (c)), since one failed run does not trip the errors alarm. In dry
   run the queued find repeats every run until the entry is cancelled by hand.
7. **Poolmgr create-time refusals go through `_fail` and a hold, not `CreateFailed`** (D9,
   D10, changed). First draft: a missing `cost` or a non-US datacenter at create terminated
   the pod and raised `CreateFailed(ambiguous=True, cleaned=...)`. That path records no cost
   and counts no failure (`_terminated`), and `create_failed` only backs off, so a
   persistent cause would create and terminate a 2× H100 pod every ~4 min outside the spend
   guard. Now the provider returns `PodInfo.refusal`; the manager records the id and cost,
   then a missing cost holds the model as `price_too_high` (the existing hold, so no
   contract change) and a placement or GPU mismatch is a counted `_fail`. The datacenter
   check still uses the configured prefixes, not the requested list. Added after review:
   an unusable 2xx create answer (D2) is ambiguous, its pod is cleaned up by name, and it
   is counted as `create_unusable`; any cleaned-up pod's row records its id and a listed +
   disk cost floor (D10). A timeout or 5xx still only backs off.
8. **Volume 409 is "kept" only within 10 minutes of the TTL** (D8).
9. **`includeClusterPods=true` on every pod listing**, not only the reaper's: M4's C0 and
   C18 ("the serving account holds only M4's pods") get stricter, which is the intent.
10. **Any status outside 2xx raises in `RunpodApi`; each call checks its own success
    status** (D3, added). Today a 3xx body is returned as text, so a redirect would read as
    "gone" or "terminated"; live, `/v2/pods/` answers 301.
11. **Adoption reads each pod by id in `_adopt_all`, outside `_adopt`'s `try`** (D4,
    changed placement). Inside `_adopt`, one transient GET failure would terminate a healthy
    ready pod; in `_adopt_all` it fails `start()` like a listing failure, and the restarted
    manager retries.
12. **`cost` scale: poolmgr accrues `max(api, listed) + disk`, and both refuse a multi-GPU
    pod whose `cost × count < 1.5 × listed`** (D10, added). The paid smoke's 1-GPU pods
    cannot show per-pod vs per-GPU, so the first proof is M4's 2× H100 create; until then a
    per-GPU reading must not halve the spend count or disable the ratio guard. Cost: a real
    price cut deeper than 25% on a 2-GPU pod also trips it (update `bench/prices.yaml`).
13. **The create answer's `gpu.id`, `gpu.count` and `cloud` must equal the request** (D5,
    added): `gpu.count` defaults to 1, so a body bug that drops it would pass the schema and
    buy fewer GPUs than planned.
14. **A null `dataCenterId` at `RUNNING` waits rather than fails** (D9, changed): v1
    sometimes answered without one, and failing at once would `crash_loop` M4 after two pods;
    the ready timeout still ends the wait.
15. **No volume deletes after a multi-page pod listing** (D8, added): rule 9 does not catch
    a pod deleted during the walk; costs nothing at Loom's size.
16. **Bench alarm evaluates 2 of 3 periods, not 2 of 2** (D15, changed): the 15-minute
    schedule is not aligned to CloudWatch's periods, so an empty period could delay the
    alarm or mail a false OK.
17. **§9 step 0 (the `podTerminate` probe) and a new step 0b (write scopes) are required
    before the paid smoke** (changed from optional): the smoke's spend bound assumes a TTL
    stopper, and none is verified on v2 before it.
18. **`bench reap` warns on bad settings instead of failing at load** (D12, corrected): the
    first draft claimed every entry point fails at settings load; `bench reap` falls back to
    defaults (`cli.py:449-455`), which is safe with the v2 default URL, so it only gains a
    WARNING.
19. **`check_rest_url` lives in `runpod_reaper_lambda.py`** (D12, corrected): the Lambda
    file is zipped alone and cannot import `runpod_api.py`.
20. **`start_engine.sh` reports presence flags for `RUNPOD_POD_ID`/`RUNPOD_API_KEY`** (§6.1,
    added): moves "v2 pods still get the watchdog's variables" from M4 to the smoke, for
    free.

Open questions:

21. *(Answered 2026-12-04, §9 step 7.)* The capacity `detail` text (no example in the
    spec; unknown until a refusal): run 3's refusal was `There are no longer any instances
    available.`, and the capacity regex matches it.
22. *(Answered 2026-12-04, §9 step 7.)* Whether an omitted `mounts` creates a persistent
    volume (smoke step 7): no; run 1's pods had `mounts` `{}`, with no `persistent`.
23. *(Answered 2026-12-04, §9 step 7.)* Whether `podTerminate` accepts the pod-scoped key
    (it exists: §9 step 0, done 2026-12-03) (M4 C15): yes; run 2's TTL watchdog terminated
    its pod with GraphQL `podTerminate` and the pod-scoped key.
24. Where the bench Terraform state and tfvars are (§9 step 1): probably the user's
    MacBook (user, 2026-12-03); copy them into this checkout's `infra/aws/bench`
    (gitignored) or apply there. Blocks the bench apply until confirmed.
25. *(Decided 2026-12-03: no.)* Whether the platform `ops_email` change should also change
    the site's TLS contact and acceptance admin address: they stay on the current address
    through the new `site_email` variable (§9 step 2).
26. *(Decided 2026-12-03: added.)* A bench "reaper not running" alarm: the first draft
    recommended against it (no Terraform switch on the schedule, mail noise); the user
    chose to add it (D15 (b): `Invocations` `Sum < 1`, 4 of 4 periods of 900 s,
    `breaching` on missing data, the bench topic; about $0.10 a month). Disabling the
    bench schedule by hand now mails until it is re-enabled.
27. Write scopes of the bench key and the bench reaper key: §9 step 0b (console check, or a
    404 probe with the user's yes); the bench key passed every read scope tried, which
    hints at an all-access key.
28. Whether the CUDA Literal should later allow floors above 13.0 (D1).
29. Whether `dataCenterIds` is a limit or a preference (§2.4): the D9 check covers both.
30. Whether `cost` is per pod for multi-GPU pods (D10): M4's first 2× H100 create.
31. *(Answered 2026-12-03.)* The queued-pod 404 text: the read-only `GET
    /v2/queued-pods/zz9madeup0001` (the user's yes) answered 404 `{"detail":"queued pod not
    found","status":404,"title":"Not Found"}`; a cancel 404 with exactly that detail is
    already gone, any other is an error (D3, item 4).
32. Residual, as in v1: a key for the wrong account reads a live pod as "pod not found"
    (v2's 404 also means "not accessible to the caller").

Added after the review of the built branch (2026-12-03):

33. Five fixes, each in the decision it changes. (a) A 2xx create answer Loom cannot use
    is ambiguous in both clients (name-lookup cleanup) and counted in poolmgr as
    `create_unusable`; a cleaned-up pod's row gets its id and a listed + disk cost floor
    (D2, D10, item 7). Left: a pod that only a later `_settle_by_name` finds is not
    costed (closed 2026-12-10: it gets the same floor, and so does one a restarted
    manager's `_adopt_all` finds live by name; one that listing shows as already gone
    stays uncosted).
    (b) `bench reap` no longer reads a failed terminate as "gone": `ReapFailed`,
    `terminate failed`, exit 1, row left live (D8). Left: a recorded pod that is listed but
    not acted on (unmanaged, or its own TTL not reached) is still reported `gone`. (c) The
    closed copies close the pod's nested objects (D14); the v1 key list is unchanged
    (`privatePort`, `publicPort`, `isIpPublic` are GraphQL names, now refused by the
    nested closure). (d) A third bench alarm on a log metric filter mails one queued find
    (D15 (c)), about $0.10 a month more. (e) The reaper Lambda's listing errors name the
    page (`GET /pods page 1 failed (401)`, D12); the docs quote that text.

## 11. Non-goals

Exec via `POST /v2/pods/{id}/exec`; moving `gpu_stock` or the GPU runtime read to the REST
catalog; v2 billing reads in code (the smoke's reconciliation is one manual read);
clusters, global and external volumes beyond the reaper's
read-only checks; a bench Terraform CI job; changing `RunpodCudaVersion`'s values.
