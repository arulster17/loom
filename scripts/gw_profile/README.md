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
  the pod, Postgres and py-spy on CPUs 2-3. Each job takes 50-51 minutes.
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
  50-51 minutes each, side by side, once a runner is free).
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

### Measured A/A noise (2026-12-09; no job changed gateway code)

Five jobs per setting, 40 runs, all valid; each job took 50-51 minutes:
- run 48290988692: the branch against itself (A/A);
- runs 48292811743, 48382333519, 48392911732 and 48392942403: against `main`, with the
  same gateway code on both sides (A/A in effect; 48292811743's base was fetched a minute
  after its merge commit was made, and ten files outside the gateway differed).

Runner: `pinned` was on Neoverse N2 in 2 of 5 jobs, `pinned-burn-2x` in 3 of 5; the rest
were Neoverse V3. N2 only below. "Within a job" is the largest minus the smallest of the
job's four runs; "cand - base" is the candidate side's mean minus the base side's mean,
on the same code, one value per job. ms unless stated.

| Metric | `pinned`, 2 jobs: all runs | within a job | cand - base | `pinned-burn-2x`, 3 jobs: all runs | within a job | cand - base |
|---|---|---|---|---|---|---|
| gateway CPU, % of one core | 15.5-16.9 | 0.6, 0.7 | +0.4, +0.2 | 25.8-31.3 | 1.4, 5.5, 0.8 | +0.8, +4.1, +0.4 |
| own time p50, reused | 2.85-3.21 | 0.15, 0.18 | +0.01, +0.00 | 3.35-4.53 | 0.26, 1.18, 0.15 | +0.11, +0.80, -0.04 |
| own time p95, reused | 5.89-7.54 | 1.22, 0.66 | -0.29, +0.53 | 9.21-12.21 | 1.59, 2.27, 0.56 | +1.11, +1.58, -0.23 |
| relay p50 | 0.95-1.07 | 0.06, 0.04 | -0.04, +0.01 | 1.23-1.58 | 0.09, 0.30, 0.03 | -0.04, +0.19, +0.01 |
| c2-form gap | 6.80-8.78 | 1.26, 0.86 | +0.02, +0.74 | 11.58-14.52 | 1.62, 2.14, 0.71 | +1.00, +1.70, -0.37 |
| (b)-form gap, one pair | 2.96-10.26 | 6.71, 6.53 | +1.40, -2.75 | 2.25-11.04 | 6.58, 7.12, 2.58 | +4.48, +4.20, +0.12 |
| loop lag p50 | 0.47-0.53 | 0.02, 0.04 | +0.00, +0.02 | 0.47-0.56 | 0.05, 0.08, 0.03 | -0.00, +0.05, +0.00 |
| loop lag p95 | 1.68-1.82 | 0.09, 0.13 | +0.06, +0.11 | 2.44-3.30 | 0.48, 0.79, 0.29 | -0.08, +0.70, -0.13 |
| loop lag max | 4.2-62.8 | 58.0, 57.8 | +0.7, +26.6 | 20.4-62.4 | 31.5, 42.0, 24.4 | +6.9, -2.3, +12.0 |
| gen-2 GCs in the window | 0 or 1 | | | 2 in every run | | |
| longest gen-2 GC, whole process | 46.3-76.4 | | | 52.6-82.9 | | |
| py-spy failed reads, % of attempts | 24.5-29.8 | 2.1, 5.3 | +1.1, +0.6 | 25.0-28.0 | 2.2, 1.4, 2.7 | +0.7, -0.2, -0.05 |
| client loop lag p99, gateway path | 1.70-1.76 | 0.01, 0.06 | +0.00, +0.02 | 2.93-3.42 | 0.20, 0.48, 0.10 | -0.10, +0.27, -0.03 |
| speed probe, k ops/s (the 2 newest jobs) | 153.1-154.0 | 0.5, 0.7 | | 153.2-154.3 | 1.1 | |

What this means for an A/B:
- On the same gateway code, candidate minus base on N2 reached +1.7 ms of c2 gap, +1.6 ms
  of own p95 and +4.1 points of gateway CPU at `pinned-burn-2x` (job 48382333519), and
  +0.7 ms of c2 at `pinned`. A difference of that size is not distinguishable from noise.
  The target (c2 at most 5.0 ms in each candidate run, from 11.6-14.5 ms now) needs a
  change several times larger.
- In two of the three N2 `pinned-burn-2x` jobs both middle runs had a larger c2 gap than
  both outer runs; in the third they did not. The order cancels a linear drift, not that.
  The speed probe, added for the two newest jobs, varied by at most 0.7% within a job, so
  it found no change of the runner's speed between runs; contention inside a run is not
  something it can see.
- At `pinned` the gen-2 collection falls inside the measured window in some runs and not
  in others, so the window's gen-2 numbers and the loop lag max jump between 0 and about
  60-76 ms for the same code. Use the whole-process gen-2 figures and the lag p95.
- The (b) form moved by up to 7.1 ms between runs of the same code in one job. One pair
  says little.
- V3 jobs (not comparable to the target): c2 per run 3.0-3.6 ms at `pinned` (three jobs),
  5.4-7.7 ms at `pinned-burn-2x` (two jobs, gateway CPU 11.1-14.2%).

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
