"""Keeps moto's EC2 world small and drops it after each test (pytest plugin; issues #74
and #86).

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

Two cases stop the clearing, and each fails the run rather than letting the heap grow
unseen: a mock still started at the end of the session (one started and never stopped:
nothing was cleared after it), and moto still holding backends after a test with no mock
started (a mock stopped with `remove_data=False`, or a backend used outside a mock: its
data is meant to outlive the mock, so the caches are not cleared then). Each is found
after a test's teardown or at the end of the session (after the session fixtures'
teardown), printed in the terminal summary naming the test, and turns an exit status of
0 into 1; it never raises in `pytest_sessionfinish`, which would skip the other
plugins' session finish (the session fixtures' teardown, the JUnit file, the summary).
An xdist worker passes what it found to the controller, which reports it.

The clearing imports nothing from moto: in a process that never imported moto it does
nothing.
If moto renames or uncaches either method, clearing raises a RuntimeError naming it, so
the teardown of every test that used moto errors rather than the heap growing unseen.

Default AMIs: an EC2 region backend's `__init__` loads moto's base AMI list
(`ec2/resources/amis.json`, 44 images, the same in every region) and then, per region,
`latest_amis/<region>.json` and `ecs/optimized_amis/<region>.json` (about 1,130 more),
each AMI with a Volume and a Snapshot. A backend is built at its first use and again
when its mock stops (the reset above), so every EC2 test built and threw away about
2 x 1,177 AMIs per region: about a ninth of all the objects that the full collections
of `bench/tests/aws` freed (measured in one process on the PC: 9.1M freed with them,
8.1M without; gen-2 collections 66 -> 49). It does not shrink the largest single
collections (about 380k freed with or without it): most of what those free is
botocore's service models, which moto's `mock_aws()` makes every test load again
(each mock gets a new default boto3 session, so a new botocore loader). The
tests need only one of them, the amazon-owned `amzn2-ami-hvm-*` image of the base list
(`bench/tests/aws/conftest.amazon_ami()`), and nothing reads the per-region lists (no
test or provider code asks for those images or their SSM `/aws/service/...` names).
moto's own setting `MOTO_AMIS_PATH` loads only the named file in every region and skips
the per-region lists (`AmiBackend._load_amis`, read from `os.environ` at each backend
init; the file itself is read when `moto.ec2.models.amis` is imported). At
`pytest_configure`, before any test (collection imports `moto` but no EC2 model), this
plugin writes the installed moto's own base list to a temporary file, points
`MOTO_AMIS_PATH` at it, and removes both at the end of the session. Nothing is
committed that could go stale, and moto is not imported for it (`find_spec` finds the
file). If the environment already sets `MOTO_AMIS_PATH` or
`MOTO_EC2_LOAD_DEFAULT_AMIS=false`, moto is left as the user set it. An xdist worker
inherits the controller's setting, which `LOOM_TEST_MOTO_AMIS_PATH` marks as this
plugin's, and writes its own file.

Loaded for the whole suite by `-p loom_platform.testing_moto` in pytest.ini.
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import sys
import tempfile
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

# (module, class, method): the caches cleared, each only if its module is imported.
CACHES = (
    ("moto.core.base_backend", "AccountSpecificBackend", "_generate_regions"),
    ("moto.ec2.models.subnets", "Subnet", "_base_avail_ip_iterator"),
)


WORKEROUTPUT_KEY = "loom_testing_moto_problems"


@dataclass
class State:
    # The first test after whose teardown a mock was still started, while one stays so.
    started_since: str | None = None
    # (test, services): after the test, no mock was started but moto held these backends.
    kept: list[tuple[str, list[str]]] = field(default_factory=list)
    # What this process found, and in an xdist controller what every worker found.
    problems: list[str] = field(default_factory=list)


STATE = pytest.StashKey[State]()

AMIS_ENV = "MOTO_AMIS_PATH"
# Set to the same path as MOTO_AMIS_PATH when this plugin set it, so a process that
# inherits it (an xdist worker) can tell it from the user's own.
OWN_AMIS_ENV = "LOOM_TEST_MOTO_AMIS_PATH"


def base_amis_json() -> bytes | None:
    """The installed moto's base AMI list (`ec2/resources/amis.json`, gzipped or not, as
    moto's `load_resource` reads it), without importing moto; None if moto is not
    installed."""
    spec = importlib.util.find_spec("moto")
    if spec is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        resources = Path(location) / "ec2" / "resources"
        if (resources / "amis.json.gz").is_file():
            return gzip.decompress((resources / "amis.json.gz").read_bytes())
        if (resources / "amis.json").is_file():
            return (resources / "amis.json").read_bytes()
    raise RuntimeError(
        "moto changed: no ec2/resources/amis.json(.gz) in the installed moto; update "
        "loom_platform.testing_moto (issues #74, #86)"
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    config.stash[STATE] = State()
    _use_base_amis(config)


def _use_base_amis(config: pytest.Config) -> None:
    env = os.environ
    if env.get(AMIS_ENV) and env.get(AMIS_ENV) != env.get(OWN_AMIS_ENV):
        return  # the user's own AMI file
    if env.get("MOTO_EC2_LOAD_DEFAULT_AMIS", "true").lower() == "false":
        return  # the user turned the default AMIs off
    data = base_amis_json()
    if data is None:
        return
    fd, path = tempfile.mkstemp(prefix="loom-moto-amis-", suffix=".json")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    saved = {k: env.get(k) for k in (AMIS_ENV, OWN_AMIS_ENV)}
    env[AMIS_ENV] = env[OWN_AMIS_ENV] = path
    amis: Any = sys.modules.get("moto.ec2.models.amis")
    if amis is not None:  # imported already (not by this suite's collection): the same list
        amis.AMIS = json.loads(data)

    def restore() -> None:
        for k, v in saved.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        Path(path).unlink(missing_ok=True)

    config.add_cleanup(restore)


def _cache(module: Any, cls_name: str, method: str) -> Any:
    fn = getattr(getattr(module, cls_name, None), method, None)
    if not callable(getattr(fn, "cache_clear", None)):
        raise RuntimeError(
            f"moto changed: {module.__name__}.{cls_name}.{method} is no longer a "
            "functools cache; update loom_platform.testing_moto (issues #74, #86)"
        )
    return fn


def registered_backends() -> list[str]:
    """The services whose backends moto holds now (its registry, which every mock stop
    with `remove_data=True` empties); moto must be imported."""
    base = sys.modules["moto.core.base_backend"]
    instances = getattr(getattr(base, "BackendDict", None), "_instances", None)
    if not isinstance(instances, list):
        raise RuntimeError(
            "moto changed: moto.core.base_backend.BackendDict._instances is no longer a "
            "list; update loom_platform.testing_moto (issues #74, #86)"
        )
    return sorted({str(getattr(b, "service_name", "?")) for b in instances})


def clear_moto_caches() -> str:
    """Clear the caches if moto is imported, no mock is started and moto holds no
    backend. Returns what it found: "no moto", "mock started", "data kept" (no mock
    started, but backends registered) or "cleared"."""
    models = sys.modules.get("moto.core.models")
    if models is None:
        return "no moto"
    mock = models.MockAWS
    # The lock moto's own start() and stop() take: no mock starts while this runs.
    with mock._mock_init_lock:
        if mock._nested_count:
            return "mock started"
        if registered_backends():
            return "data kept"
        for module_name, cls_name, method in CACHES:
            module = sys.modules.get(module_name)
            if module is not None:
                _cache(module, cls_name, method).cache_clear()
    return "cleared"


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, None, None]:
    try:
        return (yield)
    finally:
        _after_test(item)


def _after_test(item: pytest.Item) -> None:
    found = clear_moto_caches()
    state = item.config.stash.get(STATE, None)
    if state is None:
        return
    if found == "mock started":
        state.started_since = state.started_since or item.nodeid
    else:
        state.started_since = None
    if found == "data kept":
        state.kept.append((item.nodeid, registered_backends()))


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    # trylast: after the runner's own session finish, which tears down session fixtures.
    config = session.config
    state = config.stash.get(STATE, None)
    if state is None:
        return
    models = sys.modules.get("moto.core.models")
    started = models.MockAWS._nested_count if models is not None else 0
    if started:
        since = (
            f"since the teardown of {state.started_since}"
            if state.started_since
            else "started after the last test's teardown"
        )
        state.problems.append(
            f"a mock_aws() was still started at the end of the session ({started} started, "
            f"{since}): moto's caches were not cleared after it, so every EC2 backend used "
            "since stayed alive; stop every mock that is started"
        )
    if state.kept:
        test, services = state.kept[0]
        more = f" and after {len(state.kept) - 1} later tests" if len(state.kept) > 1 else ""
        state.problems.append(
            f"after {test}{more}, no mock_aws() was started but moto still held its "
            f"{', '.join(services)} backends (a mock stopped with remove_data=False, or a "
            "backend used outside a mock): moto's caches were not cleared then"
        )
    workeroutput = getattr(config, "workeroutput", None)
    if workeroutput is not None:  # an xdist worker: the controller reports it
        worker = config.workerinput.get("workerid", "?")  # type: ignore[attr-defined]
        workeroutput[WORKEROUTPUT_KEY] = json.dumps([f"{worker}: {p}" for p in state.problems])
        return
    if state.problems and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    state = node.config.stash.get(STATE, None)
    raw = (getattr(node, "workeroutput", None) or {}).get(WORKEROUTPUT_KEY)
    if state is not None and raw:
        state.problems.extend(json.loads(raw))


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    state = config.stash.get(STATE, None)
    if hasattr(config, "workerinput") or state is None or not state.problems:
        return
    terminalreporter.write_sep(
        "=", "loom_platform.testing_moto: moto's caches not cleared (issues #74, #86)", red=True
    )
    for problem in state.problems:
        terminalreporter.write_line(f"ERROR {problem}", red=True)
    terminalreporter.write_line("The run fails for this: an exit status of 0 becomes 1.", red=True)
