"""CI only: download every wheel of the pinned pod proxy bundle into the builder's cache.

The bundle builder (`loom_podproxy.bundle`, a bundle input that must not change while its
lock is pinned) fetches each locked wheel with one `urlopen` and no retry, so one dropped
connection to PyPI failed the `podproxy-bundle` job (an SSL EOF after a ~60 s stall; runs
47463155492 and 48021564807). This script runs first, in CI (`ci.yml`, job
`podproxy-bundle`) and in the release build (`images.yml`, step "Pod proxy bundle"):

- it lists the wheels exactly as the builder does (`committed_files` of the builder's
  `INPUTS` at HEAD, then `locked_dependencies`), so it fetches the same files;
- it downloads every one of them on every run, whatever the cache already holds: CI keeps
  checking that each locked wheel is still served (there is no actions/cache on purpose);
- each download gets up to `ATTEMPTS` tries, `TIMEOUT_S` each, with `BACKOFF_S` (plus up
  to half again of jitter) between them. Retried: connection and TLS errors
  (`URLError`, `OSError`, timeouts), `http.client.HTTPException` (`IncompleteRead`
  included), HTTP 429 and 5xx, a body whose length is not the size uv.lock records, and a
  sha256 that is not uv.lock's (every try must match; the last mismatch fails). Any other
  HTTP status fails at once;
- it stores each wheel where the builder's `fetch()` looks first,
  `<cache>/<sha256>/<filename>`, only after its sha256 equals uv.lock's. The builder then
  re-hashes every cached file against uv.lock before using it, so this script cannot
  change what the bundle check verifies.

Standard library only (the release build runs it with the runner's python3 and
`PYTHONPATH=services/podproxy/src`, without uv):

    PYTHONPATH=services/podproxy/src python3 scripts/prefetch_podproxy_wheels.py
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import random
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from loom_podproxy import bundle

ATTEMPTS = 4
TIMEOUT_S = 30.0
BACKOFF_S = (2.0, 4.0, 8.0)  # before the 2nd, 3rd and 4th try
JITTER = 0.5  # each wait is BACKOFF_S[i] * (1 + uniform(0, JITTER))

Opener = Callable[..., Any]  # urllib.request.urlopen's shape: (request, timeout=...)
Sleep = Callable[[float], None]


class PrefetchError(RuntimeError):
    """The wheel could not be fetched; the message names the wheel and its URL."""


class _Retryable(Exception):
    """One try failed in a way another try may not."""


def locked_wheels(repo: Path) -> list[tuple[bundle.LockedWheel, int | None]]:
    """Every wheel the builder fetches, with the size uv.lock records for it (if any)."""
    files = bundle.committed_files(repo, *bundle.INPUTS)
    pyproject = f"{bundle.PACKAGE_DIR}/pyproject.toml"
    if "uv.lock" not in files or pyproject not in files:
        raise bundle.BundleError("HEAD has no uv.lock or no podproxy pyproject.toml")
    lock_text = files["uv.lock"].decode()
    project = tomllib.loads(files[pyproject].decode())["project"]
    wheels = bundle.locked_dependencies(lock_text, project)
    sizes: dict[str, int] = {}
    for pkg in tomllib.loads(lock_text).get("package", []):
        for entry in pkg.get("wheels", []):
            if isinstance(entry.get("size"), int):
                sizes[str(entry["url"])] = entry["size"]
    return [(w, sizes.get(w.url)) for w in wheels]


def _try_once(wheel: bundle.LockedWheel, size: int | None, opener: Opener, timeout: float) -> bytes:
    request = urllib.request.Request(wheel.url, headers={"User-Agent": bundle.GENERATOR})
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status != 200:
                raise PrefetchError(f"HTTP {status}")
            data: bytes = response.read()
    except urllib.error.HTTPError as e:  # before URLError and OSError: it is both
        if e.code == 429 or 500 <= e.code <= 599:
            raise _Retryable(f"HTTP {e.code}") from e
        raise PrefetchError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        # OSError covers TimeoutError (socket.timeout), ssl.SSLError and connection
        # resets; HTTPException covers IncompleteRead and RemoteDisconnected.
        raise _Retryable(f"{type(e).__name__}: {e}") from e
    if size is not None and len(data) != size:
        raise _Retryable(f"got {len(data)} bytes, uv.lock records {size}")
    if bundle.sha256_hex(data) != wheel.sha256:
        raise _Retryable("sha256 differs from uv.lock")
    return data


def fetch_with_retries(
    wheel: bundle.LockedWheel,
    size: int | None,
    *,
    opener: Opener = urllib.request.urlopen,
    sleep: Sleep = time.sleep,
    attempts: int = ATTEMPTS,
    timeout: float = TIMEOUT_S,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> bytes:
    """The wheel's bytes, whose sha256 equals uv.lock's, in at most `attempts` tries."""
    for attempt in range(1, attempts + 1):
        try:
            return _try_once(wheel, size, opener, timeout)
        except PrefetchError as e:
            raise PrefetchError(f"{wheel.filename}: {e}, not retried ({wheel.url})") from e
        except _Retryable as e:
            if attempt == attempts:
                raise PrefetchError(
                    f"{wheel.filename}: failed {attempts} times, last: {e} ({wheel.url})"
                ) from e
            base = BACKOFF_S[min(attempt, len(BACKOFF_S)) - 1]
            delay = base * (1 + random.uniform(0, JITTER))
            log(
                f"prefetch: {wheel.filename}: try {attempt} of {attempts} failed: {e}; "
                f"retrying in {delay:.1f} s"
            )
            sleep(delay)
    raise AssertionError("unreachable")  # attempts >= 1


def prefetch(
    wheels: Iterable[tuple[bundle.LockedWheel, int | None]],
    cache: Path,
    *,
    opener: Opener = urllib.request.urlopen,
    sleep: Sleep = time.sleep,
    attempts: int = ATTEMPTS,
    timeout: float = TIMEOUT_S,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> list[Path]:
    """Download every wheel (even one already cached) into `cache/<sha256>/<filename>`."""
    stored: list[Path] = []
    for wheel, size in wheels:
        data = fetch_with_retries(
            wheel, size, opener=opener, sleep=sleep, attempts=attempts, timeout=timeout, log=log
        )
        path = cache / wheel.sha256 / wheel.filename
        path.parent.mkdir(parents=True, exist_ok=True)
        bundle._write_atomic(path, data)
        if hashlib.sha256(path.read_bytes()).hexdigest() != wheel.sha256:
            raise PrefetchError(f"{wheel.filename}: the stored file's sha256 is not uv.lock's")
        log(f"prefetch: {wheel.filename}: {len(data)} bytes, sha256 matches uv.lock")
        stored.append(path)
    return stored


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="prefetch_podproxy_wheels",
        description="Download the pod proxy bundle's locked wheels into the builder's "
        "cache, with bounded retries (CI only).",
    )
    p.add_argument(
        "--repo", type=Path, default=None, help="repository (default: the one around cwd)"
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="the builder's wheel cache (default: loom-podproxy-bundle's default)",
    )
    args = p.parse_args(argv)
    try:
        repo = bundle.repo_root(args.repo or Path.cwd())
        cache = args.cache_dir or bundle._default_cache()
        wheels = locked_wheels(repo)
        if not wheels:
            raise PrefetchError("uv.lock names no wheel for the pod proxy bundle")
        stored = prefetch(wheels, cache)
    except (PrefetchError, bundle.BundleError, OSError) as e:
        raise SystemExit(f"prefetch_podproxy_wheels: {e}") from None
    print(f"prefetch: {len(stored)} locked wheels in {cache}")


if __name__ == "__main__":
    main()
