# Real RunPod REST v2 pods (redacted)

Two `GET https://api.runpod.io/v2/pods/{id}` answers saved during the paid `runpod-smoke`
runs of 2026-12-04 (docs/runpod-v2-migration-spec.md §9 step 7), each read while the pod
was RUNNING with its ports mapped:

- `running.json`: run 4 (experiment 56630e3b), Secure 1x L40S in EU-NL-1.
- `running_no_datacenter.json`: run 2 (experiment bb8c6d53): the same shape, but
  `dataCenterId` is null although the pod is RUNNING with 22/tcp mapped (spec D9).

Both show what the hand-written fixture had missed: `tags`, `args` as a JSON string of
`cmd` and `entrypoint` (RunPod fills it; Loom sends no `args`), `runtime` with `cpu`,
`gpus[]` and `memory` next to `uptime` and `ports`, and a RunPod `http` entry (private
19123, on an internal address) next to the pod's own 22/tcp. Both list it first, but its
place varies live: run 3 of the same day (not saved here) listed it after 22/tcp.

`runpod_fake.real_pod()` loads them. The fake RunPod builds its pods from `running.json`
(`create_response_fixture()`), and `bench/tests/runpod/test_runpod_real_pods.py` checks the
fake's answers against these files: same keys at every level, same JSON types.

A new file here must be added to `runpod_fake.REAL_PODS`: the redaction test reads every
`*.json` in this directory and fails on a file that is not in that list.

## What was redacted

Everything else is as RunPod sent it (keys, nesting, types, order of `runtime.ports`).

- Pod ids: replaced by `podredacted004` and `podredacted002` (same length and alphabet).
- `ssh.proxy.username` and `command`: the account suffix after the pod id replaced by
  `64411eb2`, the example value of RunPod's own OpenAPI document.
- IP addresses: the public ones (in `runtime.ports` and `ssh.direct`) replaced by
  addresses in 203.0.113.0/24, the internal ones of the `http` entries (originally in
  100.64.0.0/10) by addresses in 198.51.100.0/24 (both RFC 5737 documentation ranges).
- `env`: every value was replaced by `<redacted>` when the answer was saved; the names
  stay.

Kept as sent: public port numbers, the image digest (public), the pod names (Loom's
experiment prefix, TTL epoch and nonce), timestamps, `cost`, `gpu` sizes, and `cmd`/`args`
(Loom's own `pod_start.sh` as rendered then; it carries no secrets by design).
