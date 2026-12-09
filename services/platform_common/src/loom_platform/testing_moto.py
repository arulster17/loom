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

botocore's parsed models, shared: moto's `mock_aws()` sets `boto3.DEFAULT_SESSION` to
None, so each mock's first `boto3.client()` builds a new boto3 session, a new botocore
session and a new botocore `Loader`, and that loader parses the service's
`service-2.json` and the other model and endpoint files again (measured with botocore
1.43.108: an ec2 client's loader holds 45.5k dicts, lists and tuples; ec2, ssm, s3 and
iam clients together 64.5k). When the mock ends they are reference cycles that only a
full collection frees.
Each new `Loader` made by a botocore session (`botocore.session.create_loader`, which
the session's `data_loader` component calls) keeps its own search paths, extras types
and file loader, as before; only its parse cache (the dict `_cache` that botocore's
`instance_cache` reads and fills) is shared: every loader of botocore's default shape
reads and fills one dict per search-path list. The default shape is the exact `Loader`
class with its `JSONFileLoader`, the `sdk` extras, and the search paths
`~/.aws/models` and botocore's `data`, optionally followed by the one `data` directory
that a boto3 session appends. A loader of any other shape (`AWS_DATA_PATH` or a
session's `data_path` set, a search path or extras type added, a file loader replaced)
uses its own dict, at every access, so it reads no data cached from another shape
and gives none to it. What is shared is only data parsed from the installed botocore and
boto3 files: nothing that a session or a client configures (credentials, region,
config, event handlers, endpoint URL) lives in a `Loader`. Data that botocore itself
changes in place after loading it is not shared either: `endpoints.json`, and s3's and
s3control's service models (`KEPT_DATA`, `KEPT_SERVICE_MODELS`; each loader keeps its
own, as before), since a later session would read what an earlier one did there. The
rest is never changed after loading, and that is checked: at the end of the session,
each process parses every shared entry again the same way and compares; an entry that
differs (a botocore upgrade that changes data in place, or a test that changes a model)
is named in the terminal summary and fails the run, like the moto problems above. So
this holds for every boto3 or botocore user in the test process, the provider code
under test included, with or without moto (outside moto, every `boto3.client()` of a
process already shares one loader: boto3's default session's). The sharing starts in
`pytest_configure` if `botocore.session` is imported, else before the first test's
setup that finds it imported (this plugin never imports botocore itself: 0.21-0.23 s on
the PC), and ends at unconfigure: botocore's own `create_loader` is put back and the
shared dicts are emptied (a loader made before then uses its own dict again). If
botocore's internals are not as this expects (the session's loader factory,
`instance_cache` and its `_cache`), it raises a RuntimeError naming the change.

Loaded for the whole suite by `-p loom_platform.testing_moto` in pytest.ini.
"""

from __future__ import annotations

import gzip
import importlib.util
import inspect
import json
import os
import sys
import tempfile
import types
import weakref
from collections.abc import Generator, Iterator, MutableMapping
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
    # Whether botocore's loaders were looked at (shared by this run, or by an outer
    # in-process run that shares them already).
    loaders_done: bool = False
    # The parsed data this run shares (None until botocore is imported).
    loader_data: SharedLoaderData | None = None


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
    _share_loader_data(config)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    # Before the test's fixtures: a session or module fixture's clients share too.
    _share_loader_data(item.config)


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


# botocore.loaders.Loader's methods that botocore caches with `instance_cache` (in
# `self._cache`); the sharing relies on them being cached that way.
LOADER_CACHED = (
    "list_available_services",
    "determine_latest_version",
    "list_api_versions",
    "load_service_model",
    "load_data_with_path",
)
SHARED_MARK = "_loom_testing_moto_shared"

# Parsed data that botocore itself changes in place after loading it, so that a later
# session would read what an earlier one did; each loader keeps its own copy (botocore
# 1.43.108; found by reading botocore and by comparing every shared entry with a fresh
# parse after bench/tests/aws ran):
# - `endpoints` (endpoints.json): `botocore.regions.EndpointResolver._resolve` merges the
#   defaults into, and expands the hostname of, each region entry it resolves without
#   fips or dualstack, and a later fips or dualstack resolution of that entry reads the
#   merged `variants`.
# - the service-2 models (and their extras) of these services: botocore's handlers
#   `remove_bucket_from_url_paths_from_model` (s3) and
#   `remove_accid_host_prefix_from_model` (s3control) rewrite operations' `http` and
#   `endpoint` at a client's first call, unless a session unregisters them.
KEPT_DATA = ("endpoints",)
KEPT_SERVICE_MODELS = ("s3", "s3control")


def kept_per_loader(key: Any) -> bool:
    """Whether an `instance_cache` key names data that botocore changes in place."""
    if not isinstance(key, tuple) or len(key) < 2:
        return True  # not botocore's key format: never shared
    method, first = key[0], str(key[1])
    if method == "load_data_with_path":
        parts = first.replace("\\", "/").split("/")
        if parts[0] in KEPT_DATA:
            return True
        return parts[0] in KEPT_SERVICE_MODELS and parts[-1].startswith("service-2")
    if method == "load_service_model":
        return first in KEPT_SERVICE_MODELS and "service-2" in key[2:]
    return False


def _botocore_changed(what: str) -> RuntimeError:
    return RuntimeError(
        f"botocore changed: {what}; update loom_platform.testing_moto's shared loader "
        "data (issues #74, #86)"
    )


def _names(code: types.CodeType) -> set[str]:
    """The global and attribute names a function's code uses, nested functions included."""
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _names(const)
    return names


@dataclass
class SharedLoaderData:
    """The parse caches shared by botocore loaders of the default shape, one dict per
    search-path list (two at most: without and with boto3's data directory)."""

    loader_type: Any
    file_loader_type: Any
    extras: tuple[str, ...]
    default_paths: tuple[str, ...]
    # The parameter names of each cached Loader method (to replay an instance_cache key).
    params: dict[str, tuple[str, ...]]
    active: bool = True
    by_paths: dict[tuple[str, ...], dict[Any, Any]] = field(default_factory=dict)

    def _replay(self, loader: Any, key: tuple[Any, ...]) -> None:
        """Call the Loader method an instance_cache key names, with its arguments (the key
        is the name, the positional arguments, then sorted keyword (name, value) pairs)."""
        method, rest = key[0], list(key[1:])
        names = self.params[method]
        kwargs: dict[str, Any] = {}
        while len(rest) >= 2 and rest[-2] in names and rest[-2] not in kwargs:
            value, name = rest.pop(), rest.pop()
            kwargs[name] = value
        getattr(loader, method)(*rest, **kwargs)

    def changed(self) -> list[str]:
        """The shared entries that differ from a fresh parse made the same way: data that
        something changed in place after botocore loaded it."""
        changed = []
        for paths, store in self.by_paths.items():
            fresh = self.loader_type(
                extra_search_paths=list(paths), include_default_search_paths=False
            )
            for key in list(store):  # in the order botocore first computed them
                try:
                    self._replay(fresh, key)
                except Exception as e:  # reported, never raised at the session's end
                    changed.append(f"{key!r} (could not parse it again: {e!r})")
            changed += [repr(k) for k, v in store.items() if fresh._cache.get(k, fresh) != v]
        return changed

    def store_for(self, loader: Any) -> dict[Any, Any] | None:
        """The shared dict for this loader as it is now, or None if it is not of the
        default shape (or the sharing has ended)."""
        if not self.active or type(loader) is not self.loader_type:
            return None
        if type(loader.file_loader) is not self.file_loader_type:
            return None
        if tuple(loader.extras_types) != self.extras:
            return None
        paths = tuple(loader.search_paths)
        if paths != self.default_paths:
            boto3 = sys.modules.get("boto3")
            boto3_data = (
                os.path.join(os.path.dirname(boto3.__file__), "data")
                if boto3 is not None and boto3.__file__
                else None
            )
            if paths != (*self.default_paths, boto3_data):
                return None
        return self.by_paths.setdefault(paths, {})


class LoaderCache(MutableMapping[Any, Any]):
    """Stands in for one botocore `Loader`'s `_cache`: at each access, the shared dict
    for the loader's shape as it is then, or the loader's own dict."""

    def __init__(self, loader: Any, shared: SharedLoaderData) -> None:
        self._loader = weakref.ref(loader)  # not a cycle: the loader holds this object
        self._shared = shared
        self._own: dict[Any, Any] = {}

    def _shared_store(self) -> dict[Any, Any] | None:
        loader = self._loader()
        return self._shared.store_for(loader) if loader is not None else None

    def _store(self, key: Any) -> dict[Any, Any]:
        shared = None if kept_per_loader(key) else self._shared_store()
        return self._own if shared is None else shared

    def __contains__(self, key: object) -> bool:
        return key in self._store(key)

    def __getitem__(self, key: Any) -> Any:
        return self._store(key)[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._store(key)[key] = value

    def __delitem__(self, key: Any) -> None:
        del self._store(key)[key]

    def _keys(self) -> list[Any]:
        """The keys a lookup now finds (botocore itself never iterates the cache)."""
        shared = self._shared_store()
        if shared is None:
            return list(self._own)
        return [k for k in shared if not kept_per_loader(k)] + [
            k for k in self._own if kept_per_loader(k)
        ]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._keys())

    def __len__(self) -> int:
        return len(self._keys())


def _share_loader_data(config: pytest.Config) -> None:
    """Share botocore's parsed model data between this process's botocore sessions, once
    `botocore.session` is imported (see the module docstring)."""
    state = config.stash.get(STATE, None)
    if state is None or state.loaders_done:
        return
    session: Any = sys.modules.get("botocore.session")
    if session is None:
        return
    original: Any = getattr(session, "create_loader", None)
    if getattr(original, SHARED_MARK, False):
        state.loaders_done = True
        return  # an outer in-process pytest run shares them already
    loaders: Any = sys.modules["botocore.loaders"]  # botocore.session imports it
    if original is None or original is not getattr(loaders, "create_loader", None):
        raise _botocore_changed(
            "botocore.session.create_loader is not botocore.loaders.create_loader"
        )
    register = getattr(getattr(session, "Session", None), "_register_data_loader", None)
    if register is None or "create_loader" not in _names(register.__code__):
        raise _botocore_changed(
            "botocore.session.Session._register_data_loader no longer calls create_loader"
        )
    loader_type: Any = getattr(loaders, "Loader", None)
    instance_cache = getattr(loaders, "instance_cache", None)
    if instance_cache is None or "_cache" not in _names(instance_cache.__code__):
        raise _botocore_changed("botocore.loaders.instance_cache no longer uses self._cache")
    params: dict[str, tuple[str, ...]] = {}
    for method in LOADER_CACHED:
        fn = getattr(loader_type, method, None)
        if not isinstance(fn, types.FunctionType) or (
            fn.__qualname__ != "instance_cache.<locals>._wrapper"
        ):
            raise _botocore_changed(
                f"botocore.loaders.Loader.{method} is no longer cached by instance_cache"
            )
        func = inspect.getclosurevars(fn).nonlocals.get("func")
        if not callable(func):
            raise _botocore_changed("instance_cache's wrapper no longer holds its func")
        params[method] = tuple(inspect.signature(func).parameters)[1:]  # without self
    botocore_create_loader = loaders.create_loader  # is original (checked above)
    shared = SharedLoaderData(
        loader_type=loader_type,
        file_loader_type=loader_type.FILE_LOADER_CLASS,
        extras=tuple(loader_type.BUILTIN_EXTRAS_TYPES),
        default_paths=(loader_type.CUSTOMER_DATA_PATH, loader_type.BUILTIN_DATA_PATH),
        params=params,
    )

    def create_loader(search_path_string: str | None = None) -> Any:
        loader = botocore_create_loader(search_path_string)
        if type(getattr(loader, "_cache", None)) is not dict or loader._cache:
            raise _botocore_changed("a new Loader's _cache is not an empty dict")
        loader._cache = LoaderCache(loader, shared)
        return loader

    setattr(create_loader, SHARED_MARK, True)
    session.create_loader = create_loader

    def restore() -> None:
        session.create_loader = botocore_create_loader
        shared.active = False
        shared.by_paths.clear()

    config.add_cleanup(restore)
    state.loader_data = shared
    state.loaders_done = True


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
    changed = state.loader_data.changed() if state.loader_data is not None else []
    if changed:
        state.problems.append(
            "botocore's parsed data that this plugin shares between sessions was changed in "
            f"place after it was loaded ({', '.join(changed)}): a later session saw what an "
            "earlier one did; keep it per loader (KEPT_DATA, KEPT_SERVICE_MODELS) or stop "
            "the change"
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
        "=",
        "loom_platform.testing_moto: moto's caches not cleared, or shared botocore data "
        "changed (issues #74, #86)",
        red=True,
    )
    for problem in state.problems:
        terminalreporter.write_line(f"ERROR {problem}", red=True)
    terminalreporter.write_line("The run fails for this: an exit status of 0 becomes 1.", red=True)
