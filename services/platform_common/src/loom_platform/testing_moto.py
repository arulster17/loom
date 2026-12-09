"""Clears moto's class-level caches after each test (pytest plugin; issues #74 and #86).

Why: moto (5.2.3 in uv.lock) keeps, in two caches on classes, a strong reference to
every EC2 region backend a test used, after that test's `mock_aws()` has ended:

- `moto.ec2.models.subnets.Subnet._base_avail_ip_iterator` is a `functools.cache` on a
  method, so every subnet ever created is a key of it, and each subnet refers to its
  EC2 backend. It never drops an entry.
- `moto.core.base_backend.AccountSpecificBackend._generate_regions` is a
  `functools.lru_cache` (128 entries) on a method, so its keys are the last 128 account
  backends of every service, each holding its region backends.

When a mock stops, moto resets each backend it used in place (`BaseBackend.reset` empties
the backend and runs its `__init__` again), and an EC2 backend's `__init__` loads moto's
default AMIs: about 1,177 AMIs in us-east-1, each with a Snapshot and a Volume. Kept by
the two caches, one such backend per EC2 test and region stays alive for the rest of the
pytest process: on CI an xdist worker ended with 95k AMIs and a heap of 1.8M tracked
objects, and every generation-2 collection walks all of them (over 1 s each, longer than
the gateway's 1 s Redis connect timer, which then answered 503 "redis unavailable").

What: after each test's teardown phase (its fixtures' teardown included, and also when
the test, its setup or its teardown failed), when no `mock_aws` is active, both caches
are cleared. Only when no mock is active: moto has then already reset every backend and
dropped it from its registry, so no live subnet loses its IP iterator; a mock kept
active across tests (a module-scoped `with mock_aws(): yield`) keeps its caches. The
dropped backends are reference cycles (their objects point back to them) and go at the
next ordinary collection; this plugin never calls the garbage collector.

It imports nothing from moto: in a process that never imported moto it does nothing.
If moto renames or uncaches either method, clearing raises a RuntimeError naming it, so
the teardown of every test that used moto errors rather than the heap growing unseen.

Loaded for the whole suite by `-p loom_platform.testing_moto` in pytest.ini.
"""

from __future__ import annotations

import sys
from collections.abc import Generator
from typing import Any

import pytest

# (module, class, method): the caches cleared, each only if its module is imported.
CACHES = (
    ("moto.core.base_backend", "AccountSpecificBackend", "_generate_regions"),
    ("moto.ec2.models.subnets", "Subnet", "_base_avail_ip_iterator"),
)


def _cache(module: Any, cls_name: str, method: str) -> Any:
    fn = getattr(getattr(module, cls_name, None), method, None)
    if not callable(getattr(fn, "cache_clear", None)):
        raise RuntimeError(
            f"moto changed: {module.__name__}.{cls_name}.{method} is no longer a "
            "functools cache; update loom_platform.testing_moto (issues #74, #86)"
        )
    return fn


def clear_moto_caches() -> bool:
    """Clear the caches if moto is imported and no mock is active; True if it cleared."""
    models = sys.modules.get("moto.core.models")
    if models is None:
        return False
    mock = models.MockAWS
    # The lock moto's own start() and stop() take: no mock starts while this runs.
    with mock._mock_init_lock:
        if mock._nested_count:
            return False
        for module_name, cls_name, method in CACHES:
            module = sys.modules.get(module_name)
            if module is not None:
                _cache(module, cls_name, method).cache_clear()
    return True


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, None, None]:
    try:
        return (yield)
    finally:
        clear_moto_caches()
