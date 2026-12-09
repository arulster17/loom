"""Freezes the heap that exists once pytest has collected the tests (pytest plugin;
issues #74 and #86).

Why: on CI, every xdist worker holds about 447k tracked objects as soon as it has
collected the tests (imported modules, test items, their parametrize values), and every
generation-2 collection walked all of them again: about 0.24 s of each full collection
on the runner (a fit to one CI run's gc watch data: about 0.545 us per object examined,
plus about 1.12 us more per object freed).
The user decided on 2026-12-09 to "add gc.freeze": after collection, mark the objects
that already exist as permanent so later collections skip them; in the test process
only, no product code, no timeout changed.

What: in each process that collects and runs tests (the one process without xdist, or
each xdist worker, which collects for itself; the xdist controller collects nothing and
never gets here), at the end of collection (`pytest_collection_finish`, after the other
plugins' hooks there, so before the first test's setup and before any session fixture
exists) it calls `gc.collect()` once and then `gc.freeze()`. Not under `--collect-only`
(no test runs). The freeze stays until the process ends: `gc.unfreeze()` would also
unfreeze the objects that CPython itself had frozen before pytest started (3.12.15 starts
with 377 frozen objects on the PC, even under `python -I -S`).

What CPython 3.12 does (`Modules/gcmodule.c`, checked on 3.12.15):
- `gc.freeze()` moves every object of generations 0-2 into the permanent generation,
  which no collection examines; `gc.get_freeze_count()` is its size.
- `gc.get_objects()` (any generation) no longer returns frozen objects, so a tracked
  count taken after the freeze is the unfrozen heap only; the gc watch
  (`loom_platform.testing_gcwatch`) records `gc.get_freeze_count()` next to each count.
  `gc.get_referrers()` does not return frozen referrers either (no test in the repo
  calls it).
- A frozen object freed by its reference count leaves the permanent generation (the
  freeze count goes down). A frozen object that later becomes cyclic garbage is never
  freed, and neither is anything it holds; the `gc.collect()` just before the freeze
  frees the garbage that exists then. An unfrozen object reachable from a frozen one
  stays alive, as it would anyway.
- `gc.freeze()` does not change `long_lived_total` (the size of generation 2 after the
  last full collection). The next full collection sets it to the unfrozen survivors only,
  and CPython skips a due full collection while `long_lived_pending` (objects moved into
  generation 2 since) is under a quarter of it, so after the freeze that rule allows full
  collections sooner than before; each examines the unfrozen heap only. It is not the
  only condition (a full collection is due only once more than 10 generation-1
  collections have run since the last one), and on bench/tests/aws/test_aws_ec2.py in
  one process (the PC, 2026-12-09, one run each) there were 21 generation-2 collections
  with the freeze (its own `gc.collect()` included) and 21 without it, and 226
  generation-1 collections in each.

Hook: `pytest_collection_finish` rather than the first `pytest_runtest_protocol`: both
come after collection (deselection and pytest-repeat's `--count` copies included, since
those change the items before collection finishes) and before the first test; the first
is called once per session in every process that collects, also when no test runs, and
needs no "first test" bookkeeping. Under xdist the worker freezes after it has sent its
collection to the controller (xdist's own `pytest_collection_finish` runs before this
trylast one), so the freeze delays only that worker's first test.

The gc watch takes its "after collection" checkpoint before this hook and an "after
freeze" checkpoint after it (its `pytest_collection_finish` is a wrapper around this one),
so its report shows the heap both before and after the freeze.

Switch: `LOOM_TEST_GC_FREEZE=0` turns it off (for before/after measurements); unset or
`1` is on; any other value is a usage error. `-p no:loom_platform.testing_gcfreeze`
unloads it. A pytest run in a subprocess loads it only if its own ini or arguments do
(the repo's regression tests build their trees with their own pytest.ini and drop
`LOOM_TEST_*` variables). A nested in-process run, if it loads this plugin while an
outer run's freeze is in effect, does not freeze again and records that.

Each process's state (the stash key `STATE`, read with `state(config)`): `enabled`,
`frozen_before` (the freeze count at configure), and once frozen `collected` (what the
`gc.collect()` freed), `seconds` (collect and freeze), `frozen` (the freeze count right
after) and `froze`; or `skipped` with the reason.
"""

from __future__ import annotations

import gc
import os
import time
from typing import Any

import pytest

FREEZE_ENV = "LOOM_TEST_GC_FREEZE"
STATE = pytest.StashKey[dict[str, Any]]()

# The config of the run whose freeze is in effect in this process (None: none). A nested
# in-process run imports this same module, finds it set and leaves the freeze alone.
# Not `gc.get_freeze_count()`: CPython 3.12.15 starts with a few hundred objects frozen
# already (377 on the PC, before any import of `site`).
_frozen_by: pytest.Config | None = None


def enabled() -> bool:
    value = os.environ.get(FREEZE_ENV, "1")
    if value not in ("0", "1"):
        raise pytest.UsageError(f"{FREEZE_ENV} must be 0 or 1, not {value!r}")
    return value == "1"


def pytest_configure(config: pytest.Config) -> None:
    config.stash[STATE] = {"enabled": enabled(), "frozen_before": gc.get_freeze_count()}


def state(config: pytest.Config) -> dict[str, Any] | None:
    """What this plugin did in this run (None if it is not loaded)."""
    return config.stash.get(STATE, None)


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    global _frozen_by
    st = state(session.config)
    if st is None or not st["enabled"] or session.config.option.collectonly:
        return
    if _frozen_by is not None:
        st["skipped"] = "an outer pytest run in this process froze the heap already"
        return
    t = time.perf_counter()
    st["collected"] = gc.collect()
    gc.freeze()
    st["seconds"] = round(time.perf_counter() - t, 4)
    st["frozen"] = gc.get_freeze_count()
    st["froze"] = True
    _frozen_by = session.config


def pytest_unconfigure(config: pytest.Config) -> None:
    global _frozen_by
    if _frozen_by is config:
        _frozen_by = None
