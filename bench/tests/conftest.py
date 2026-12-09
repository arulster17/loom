"""Suite-wide guards.

This machine may export a real RunPod account key (e.g. from a shell profile) or
hold one in the macOS Keychain. No test may ever reach the real RunPod API or
spend money, so every test starts with the key unset and the Keychain lookup off.

And each test's results-store engines are dropped after it (see `_drop_store_engines`).
"""

import os
import sys
from collections.abc import Iterator

import pytest

from loom_bench.providers import runpod_api


@pytest.fixture(autouse=True)
def _no_real_runpod_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(runpod_api.KEY_ENV, raising=False)
    # Nor the shell's RunPod settings: plans use the provider's default terms.
    for name in [n for n in os.environ if n.startswith("LOOM_RUNPOD_")]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runpod_api, "_keychain_lookup", lambda: None)
    yield


@pytest.fixture(autouse=True)
def _drop_store_engines() -> Iterator[None]:
    """After each test, forget the results store's cached engines and sessionmakers.

    `loom_bench.store.db` caches one engine (with its pool, sqlite connection, compiled
    statements and event dispatch: about 2-3k tracked objects) and one sessionmaker per
    database URL, and never drops them. Most tests use a new sqlite file under their
    tmp_path, so every such test left its engine alive for the rest of the pytest process
    (33 to 72 engines per xdist worker at the end of CI run 48195798879), and every full
    garbage collection walked them (issues #74, #86). Cleared here after the test's own
    fixtures (this autouse fixture is set up first, so torn down last); a URL used again
    later (a module-scoped database) just gets a new engine on the same file. Nothing is
    imported if the test never imported the store.
    """
    yield
    db = sys.modules.get("loom_bench.store.db")
    if db is not None:
        db._sessionmaker.cache_clear()
        db._engine.cache_clear()
