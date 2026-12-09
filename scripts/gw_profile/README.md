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
- The artifact `gw-ab-<setting>-a<attempt>` (attempt 1 unless the job was re-run):
  `gh run download <run id> -n gw-ab-pinned-burn-2x-a1 -D <dir>`. It holds `ab-summary.md` (the table), `ab-summary.json` (the same numbers, plus each
  run's validity and the gateway's import path and package versions), `ab-info.json`
  (commits, refs, A/A or A/B), and one directory per run (`1-base`, `2-candidate`,
  `3-candidate`, `4-base`) with the raw files, `calib.json` (the speed probe) and
  `gwp_analyze.py`'s `summary.md/json`.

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
- a speed probe of the runner (`gwp_calib.py`: a fixed piece of pure-Python JSON work, the
  kind the gateway does per chunk) on CPUs 0 and 1, before and after each run, with the
  same interpreter every time. It changes only when the runner's speed changes, so it
  separates a slower runner from a slower gateway. It runs outside the measured window,
  so it cannot see contention that comes and goes within a run;
- py-spy self time by layer, per side.

A run is INVALID, and the job fails, when its `tc netem` rule was not applied, a client
exited non-zero or was killed, a request in the window did not complete, a client record
could not be joined, py-spy failed, the gateway imported `loom_gateway` from the wrong
tree, or there are no `/proc` samples. An invalid or missing run is never read as a
result; re-running for it is allowed only with the cause named.

The runner's CPU (from `/proc/cpuinfo`'s CPU part) is printed per job. A job not on
Neoverse N2 is marked "not comparable to the target" and its A/B is still printed. The
runner type never fails a job.

### Measured A/A noise (2026-12-09; the harness changes no gateway code)

Three jobs per setting so far: run 48290988692 (the branch against itself, A/A) and runs
48292811743 and 48382333519 (against `main`; the gateway code was the same, A/A in
effect). The runner was Neoverse N2 for 2 of the 3 `pinned-burn-2x` jobs and Neoverse V3
for all 3 `pinned` jobs, so there is no N2 noise at C10's own rate yet. Each job took
about 50 minutes. All 24 runs were valid.

`pinned-burn-2x` on N2, two jobs (ms unless stated; the four runs of a job, then candidate
mean minus base mean on the same gateway code):

| Metric | Job 48290988692 runs 1-4 | cand - base | Job 48382333519 runs 1-4 | cand - base |
|---|---|---|---|---|
| gateway CPU, % of one core | 29.5, 30.7, 29.6, 29.3 | +0.75 | 26.6, 31.3, 29.2, 25.8 | +4.05 |
| own time p50, reused | 3.94, 4.20, 3.99, 4.03 | +0.11 | 3.59, 4.53, 4.01, 3.35 | +0.80 |
| own time p95, reused | 10.75, 12.21, 11.37, 10.62 | +1.11 | 10.12, 11.48, 11.01, 9.21 | +1.58 |
| relay p50 | 1.50, 1.51, 1.41, 1.50 | -0.04 | 1.32, 1.53, 1.40, 1.23 | +0.19 |
| c2-form gap (p95) | 12.90, 14.52, 13.67, 13.30 | +1.00 | 12.15, 13.71, 13.42, 11.58 | +1.70 |
| (b)-form gap (one pair) | 6.05, 8.83, 8.43, 2.25 | +4.48 | 3.93, 6.40, 11.04, 5.12 | +4.20 |
| loop lag p95 | 3.07, 3.30, 2.81, 3.20 | -0.08 | 2.61, 3.22, 3.23, 2.44 | +0.70 |
| loop lag max | 27.4, 58.9, 39.8, 57.5 | +6.9 | 62.4, 47.2, 31.2, 20.4 | -2.3 |
| gen-2 GCs in window, longest | 2 each; 72.6, 68.1, 68.6, 66.9 | -1.4 | 2 each; 75.1, 82.9, 68.3, 52.6 | +11.7 |
| py-spy failed reads, % | 25.0, 25.9, 27.2, 26.7 | +0.7 | 26.3, 25.8, 27.2, 27.1 | -0.2 |
| client lag p99, gateway path | 3.31, 3.31, 3.22, 3.42 | -0.10 | 3.18, 3.41, 3.24, 2.93 | +0.27 |

What this means for an A/B:
- On the same gateway code, the candidate side came out worse in both N2 jobs: c2 +1.0
  and +1.7 ms, own p95 +1.1 and +1.6 ms, CPU +0.8 and +4.1 points. In both jobs both
  middle runs (2 and 3) had a larger c2 gap than both outer runs (1 and 4). The order
  base, candidate, candidate, base cancels a linear drift, not this. Whether it comes
  from the position in the job or from the second tree is not known from two jobs. The
  speed probe was added after these jobs to tell a slower runner from a slower gateway.
- So on N2 at `pinned-burn-2x`, a candidate-minus-base difference within about 2 ms of
  c2 or own p95, or about 4 points of gateway CPU, is not distinguishable from noise.
  The bias, if it is one, works against the candidate, so it can make the target harder
  to meet, never easier.
- The (b) form moved by up to 7.1 ms between runs of the same code in one job. One pair
  says little.
- V3 jobs (not comparable to the target), c2 per run: 3.0-3.6 ms at `pinned` (three jobs),
  6.9-7.7 ms at `pinned-burn-2x` (one job, gateway CPU 13.7-14.2%).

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
