"""`loom-m4-acceptance rehearse --local`: the free rehearsal (docs/phase1-m4-spec.md §3 step
1) on the dev compose stack (`docker-compose.yml`: the pool manager's local provider, mock
pods, `LOOM_ENV=dev`) instead of the box in mode m3.

It runs the rehearsal's items (`m4_acceptance.REHEARSE_ITEMS`: C0, the wake and C7, C1, C4,
C5a, C5b, C11 with its rotations, C10's one pair at the 8B's rate and window with the
mock engine at the 8B's C10 shape, C18's mock half) through the same code as the box
run: the same session runner, stop rules and report, the poolmgr container reached with
`docker exec` (`PoolmgrExec`, by the compose project's labels), the gateway's metrics and
log, `docker stats`. What differs, and only with `--local`:

- the URLs and the database are the dev stack's as `loom-m1-acceptance` finds them
  (`acceptance.stack_from_env`: `localhost` and the `LOOM_*_PORT` variables,
  `COMPOSE_PROJECT_NAME`); C5a and C5b go through the gateway's published port, so Docker's
  NAT is on the path, not Caddy (the box has no other way in either: §3 step 1);
- there is no `release.json` (no `loom-deploy`): the report's release is `--release` if
  given, and the report says `session.local: true`, which a paid session's C0 refuses
  (`m4_acceptance.check_rehearsal`): a local rehearsal never stands in for the box's;
- the poolmgr runs the dev stack's local provider (`LOOM_ENV=dev`) rather than
  `LOOM_POOLMGR_MOCK_BACKEND`; C0 accepts either, never provider runpod;
- the request set is the prepared one if `--requests-dir` holds one; else a stand-in 8B set
  is built there with `m4_requests.build` from the repository (the Lab's experiment, seed,
  rate and window) on a generated ShareGPT-format file with the bench's `SimpleTokenizer`
  (as the request-set tests do): the box's set needs the 673 MB dataset and the Hub;
- other orgs' live keys (M1's and M2's tenants on a shared dev stack) are noted, not
  refused, and mock pods left live by an earlier run are stopped first (they cost
  nothing; the rehearsal's C7 needs a cold model);
- C10's `acceptance` CPU rule (§5: 95% of a core for 3 samples in a row) and the
  completeness of each stats sample read the driver process's own CPU (all its threads,
  one slice per 5 s sample, `m4_items_load.local_driver_name`): the dev stack has no
  `acceptance` container;
- the memory figure is the driver process's peak RSS (`getrusage`) next to the cgroup's
  `memory.peak` when the driver runs in a container (on the box, the `acceptance`
  container's peak), and the machine's available memory.

`run` refuses `--local`: a paid session runs only on the box.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from loom_devstack import m4_lab, m4_requests

DEFAULT_ACCEPTANCE_DIR = "results/m4-acceptance"  # gitignored; .dev/ may be root-owned (devcerts)
STANDIN_CONVERSATIONS = 800  # the 8B needs about 600 a repetition (2.213 req/s x 255 s)


def apply_defaults(args: Any) -> None:
    """Fill the options left unset with the dev stack's values (see the module text)."""
    from loom_devstack.acceptance import stack_from_env

    stack = stack_from_env()
    if not args.gateway_url:
        args.gateway_url = stack.gateway
    if not args.gateway_metrics:
        args.gateway_metrics = stack.gateway_metrics
    if not args.database_url:
        args.database_url = stack.database_url
    if not args.redis_url:
        args.redis_url = stack.redis_url
    if not args.project:
        args.project = stack.project
    if not args.acceptance_dir:
        args.acceptance_dir = DEFAULT_ACCEPTANCE_DIR
    if not args.requests_dir:
        args.requests_dir = str(Path(args.acceptance_dir) / "requests")
    if not args.lab_root:
        args.lab_root = str(m4_lab.REPO_ROOT)


def _words(k: int, n: int) -> str:
    """`n` made-up words for conversation `k`, distinct between conversations (C12 samples
    40-character substrings of the prompts and needs them distinctive)."""
    return " ".join(hashlib.sha256(f"{k}-{j}".encode()).hexdigest()[:7] for j in range(n))


def standin_sharegpt(n: int = STANDIN_CONVERSATIONS) -> bytes:
    """A ShareGPT-format file of `n` conversations of varied lengths (no real text)."""
    convs = [
        {
            "conversations": [
                {"from": "human", "value": f"question {k}: {_words(k, 8 + k % 40)}"},
                {"from": "gpt", "value": _words(n + k, 10 + k % 30)},
            ]
        }
        for k in range(n)
    ]
    return json.dumps(convs).encode()


def ensure_request_set(requests_dir: Path, repo: Path) -> dict[str, Any]:
    """The rehearsal's set: the prepared one when `requests_dir` has a manifest, else a
    stand-in 8B set built there (`m4_requests.build`, see the module text). Returns what
    the report records."""
    from loom_bench.jobs import TokenizerSpec

    if (requests_dir / m4_requests.MANIFEST).is_file():
        return {"standin": False, "dir": str(requests_dir)}
    with tempfile.TemporaryDirectory(prefix="m4-standin-") as tmp:
        dataset = Path(tmp) / "sharegpt-standin.json"
        dataset.write_bytes(standin_sharegpt())
        doc = m4_requests.build(
            repo,
            requests_dir,
            ["8b"],
            dataset=dataset,
            dataset_sha256=hashlib.sha256(dataset.read_bytes()).hexdigest(),
            tokenizer=TokenizerSpec(kind="simple"),
        )
    info = doc["sets"]["8b"]
    return {
        "standin": True,
        "dir": str(requests_dir),
        "file": info["file"],
        "sha256": info["sha256"],
        "requests": info["requests"],
        "rate_req_s": info["rate_req_s"],
    }


def peak_rss_bytes() -> int | None:
    """This process's peak resident set size (Linux: `ru_maxrss` is in KiB)."""
    try:
        import resource
    except ImportError:  # not POSIX
        return None
    with contextlib.suppress(OSError, ValueError):
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    return None
