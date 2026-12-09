# Gateway profile and A/B under C10's load shape

Measurement only. Nothing here is a test, a gate or a limit, and nothing here changes how
C10 or any other M4 item is judged. A result from this harness never turns a recorded
FAIL into a pass. Numbers from a GitHub runner do not transfer to the box (a t4g.medium,
Neoverse N1) in absolute terms.

What runs: the gateway exactly as `python -m loom_gateway` runs it, plus a loop-lag and
a GC recorder in its process (`gwp_gateway.py`); a stand-in engine (`gwp_engine.py`, one
global 37.75 ms decode step) behind the real pod proxy with mTLS; `tc netem` adding about
34 ms of round trip on the pod port; TLS Redis with `deploy/redis.conf`; Postgres; the
load of C10 rep 2 of the 8B session on 24324b4 (`shape_c10_8b_rep2.json`), through the
gateway and then straight to the pod (`gwp_client.py`); py-spy on the gateway. Details:
the docstrings of `gwp_run.py` and `gwp_analyze.py`.

## The A/B job (`gwp_ab.py`, job `ab` of `.github/workflows/gw-profile.yml`)

Across jobs the runners differ (Neoverse N2 or V3), and the gateway's own-time p95 spread
0.8 ms between identical N2 jobs. So a gateway change is judged only within one job:

- The job checks out the ref under test (the candidate) and a base ref (default `main`)
  as two worktrees of one clone, and runs `uv sync --frozen` in each, so each gateway has
  its own virtual environment (a candidate may add a dependency).
- It runs the harness four times, in the order base, candidate, candidate, base, so a
  drift that is linear in time cancels in each side's mean. Only the gateway's
  interpreter differs between the runs. The harness, the pod, the clients, Redis and
  Postgres always come from the ref under test. Each run starts with an empty Redis, its
  own database and no `tc` rule left over.
- One job per setting: `pinned` (C10's rate) and `pinned-burn-2x` (twice C10's rate, a
  25% CPU burner beside the gateway). In both, the box's processes run on CPUs 0-1 and
  the pod, Postgres and py-spy on CPUs 2-3. Each job takes about an hour.
- The summary's first lines say what was compared:
  - "A/A": base and candidate are the same commit;
  - "A/A in effect": the commits differ, but not in what `uv sync` installs
    (`pyproject.toml`, `uv.lock`, `bench/`, `services/`);
  - "A/A in effect for the gateway": installed files differ, but none of
    `pyproject.toml`, `uv.lock`, `services/gateway/` or `services/platform_common/`
    (what the gateway process loads from the repo, and its pins); the files are listed;
  - "A/B": the gateway's code or pins differ; the files are listed.

### How to trigger a run

- **A pull request** (draft is fine) whose diff touches `scripts/gw_profile/**`, this
  workflow, `services/gateway/**` or `uv.lock` runs the A/B on every push (both jobs,
  about 50 minutes each, side by side).
  - A branch created from `gw-profile-c10` needs no change: commit the gateway change,
    push, and open a draft pull request against `main`
    (`gh pr create --draft --base main`). Its diff against `main` contains
    `scripts/gw_profile/**`, so the workflow runs.
  - The candidate is the pull request's merge commit (the head merged into `main`).
  - The base is `scripts/gw_profile/ab_base.txt` (`main`). When that names the pull
    request's own base branch, the job uses the merge commit's first parent: the `main`
    commit GitHub merged the head into. So candidate minus base is exactly the pull
    request's change, even when `main` moves while the run starts. Another ref is fetched
    at its tip when the job starts.
- **Another runner for the same commit:** `gh run rerun <run id> --job <job id>` (job ids:
  `gh run view <run id> --json jobs`). A re-run of a pull request's run uses the same
  merge commit and the same workflow file. Use it to get a Neoverse N2 runner when a job
  landed on another CPU, never to replace a valid result you did not like: every job's
  result is reported.
- **By hand**, only once this workflow is on the default branch (GitHub dispatches only
  workflows it finds there; today it is not): `gh workflow run gw-profile.yml --ref
  <branch> -f mode=ab` (base from `ab_base.txt`), add `-f base_ref=<branch, tag or
  commit>` for another base, or `-f base_ref=self` for an A/A run of the branch against
  itself. `-f mode=profile` runs the original single-gateway profile (six settings).
- Without dispatch, an A/A run of a branch against itself: commit `self` into
  `ab_base.txt`, push, and put `main` back afterwards.

### Where the summary is

- The job summary of each `ab (<setting>)` job: the run's page on GitHub
  (`gh run view <run id> --web`), or `gh run view <run id> --log` for the raw steps.
- The artifact `gw-ab-<setting>`: `gh run download <run id> -n gw-ab-pinned-burn-2x -D <dir>`.
  It holds `ab-summary.md` (the table), `ab-summary.json` (the same numbers, plus each
  run's validity and the gateway's import path and package versions), `ab-info.json`
  (commits, refs, A/A or A/B), and one directory per run (`1-base`, `2-candidate`,
  `3-candidate`, `4-base`) with the raw files and `gwp_analyze.py`'s `summary.md/json`.

### What the summary reports

Per setting, for each run, each side's mean of its two runs, candidate minus base, and
the A/A noise (base run 4 minus base run 1; candidate run 3 minus run 2):

- the gateway's CPU, % of one core, and CPUs 0-1 busy, % of 200, over the measured window;
- the gateway's own time (`first_token_sent_ms - upstream_first_token_ms`) p50 and p95 on
  reused upstream connections, and the relay p50 (first token read to sent);
- the time outside the pod round trip at p95 on each path, the c2 form (its gateway
  minus direct p95) and the (b) form (TTFT p95, gateway minus direct, one pair);
- the gateway's loop lag p50, p95 and max (100 ms ticks);
- generation-2 garbage collections: count and longest pause, in the window and over the
  gateway process's life;
- py-spy's failed reads as a share of its attempts (those samples are in no share);
- the clients' own loop lag (gateway path p99 and max, direct path p99);
- py-spy self time by layer, per side.

A run is INVALID, and the job fails, when its `tc netem` rule was not applied, a client
exited non-zero or was killed, a request in the window did not complete, a client record
could not be joined, py-spy failed, the gateway imported `loom_gateway` from the wrong
tree, or there are no `/proc` samples. An invalid or missing run is never read as a
result; re-running for it is allowed only with the cause named.

The runner's CPU (from `/proc/cpuinfo`'s CPU part) is printed per job. A job not on
Neoverse N2 is marked "not comparable to the target" and its A/B is still printed. The
runner type never fails a job.

### The target (results.md section 9, stated before any fix)

At `pinned-burn-2x` on a Neoverse N2 runner, the c2-form gap at most 5.0 ms, in a
same-job A/B (11.1-13.9 ms on the code of 24324b4). The summary says "met" only when all
four runs are valid and both candidate runs are at most 5.0 ms; otherwise "NOT met",
"not comparable" (not N2) or "INVALID". Missing it is a result to report, not something
to explain away; neither the target nor this harness changes because a run missed it.

## The original profile (`gwp_run.py`, job `profile`)

One gateway, six settings (unpinned, pinned, pinned with a burner, pinned without
py-spy, and twice C10's rate with and without the burner), one job each. Runs only by
dispatch with `mode=profile`. Results: the artifact `gw-profile-<setting>` and each
job's summary.
