"""`scripts/prefetch_podproxy_wheels.py` (CI only) and `scripts/ci_retry.sh`.

The prefetch downloads the pinned pod proxy bundle's locked wheels into the builder's cache
with bounded retries, because the builder (a bundle input, not to be edited) fetches each
wheel once and one dropped connection failed the `podproxy-bundle` job. These tests serve
wheels from a local http.server on port 0 (no real network) and inject the sleep (no real
waits): every retried error class is retried, bad bodies are retried, a persistent sha256
mismatch and a 404 fail and name the wheel and URL, and the tries are bounded. The
workflow tests check that only fetches of pinned things are retried, never a check.
"""

from __future__ import annotations

import ast
import hashlib
import http.client
import http.server
import importlib.util
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from loom_podproxy import bundle

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "prefetch_podproxy_wheels.py"
RETRY_SH = ROOT / "scripts" / "ci_retry.sh"
WORKFLOWS = ROOT / ".github" / "workflows"
BODY = bytes(range(256)) * 64  # 16 KiB stands in for a wheel
FILENAME = "demo_pkg-1.0-py3-none-any.whl"


@pytest.fixture(scope="module")
def prefetch() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prefetch_podproxy_wheels", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- a scripted wheel server


@dataclass
class Server:
    """Serves BODY at /<FILENAME>; each request takes the next scripted behaviour."""

    port: int = 0
    script: list[str | int] = field(default_factory=list)
    default: str | int = "ok"
    requests: int = 0
    release: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def next(self) -> str | int:
        with self.lock:
            self.requests += 1
            return self.script.pop(0) if self.script else self.default

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{FILENAME}"


def _handler(server: Server) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        # HTTP/1.0: the server closes each connection after its response, so a body sent
        # without Content-Length ends at the close.
        def do_GET(self) -> None:
            how = server.next()
            if isinstance(how, int):
                self.send_response(how)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif how == "ok":
                self._send(BODY)
            elif how == "corrupt":  # full length, one byte changed
                self._send(bytes([BODY[0] ^ 0xFF]) + BODY[1:])
            elif how == "short":  # no Content-Length, the body ends early
                self.send_response(200)
                self.end_headers()
                self.wfile.write(BODY[:-7])
            elif how == "truncated":  # Content-Length says more than is sent
                self.send_response(200)
                self.send_header("Content-Length", str(len(BODY)))
                self.end_headers()
                self.wfile.write(BODY[: len(BODY) // 2])
            elif how == "drop":  # the connection closes with no response
                pass
            elif how == "stall":  # no response until the test ends
                server.release.wait(10)
            else:
                raise AssertionError(how)

        def _send(self, data: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


@pytest.fixture
def server() -> Iterator[Server]:
    state = Server()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    httpd.daemon_threads = True
    httpd.handle_error = lambda request, client_address: None  # type: ignore[method-assign]
    state.port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        state.release.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(10)


def wheel_at(url: str, data: bytes = BODY) -> bundle.LockedWheel:
    return bundle.LockedWheel("demo-pkg", "1.0", FILENAME, url, hashlib.sha256(data).hexdigest())


# No proxy from the environment: the server is on loopback.
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class Sleeps(list[float]):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


def quiet(line: str) -> None:
    pass


def assert_backoff(sleeps: list[float]) -> None:
    """The waits before tries 2, 3 and 4: 2, 4 and 8 s, each plus up to half of jitter."""
    for wait, base in zip(sleeps, (2.0, 4.0, 8.0), strict=False):
        assert base <= wait <= base * 1.5, sleeps


# ---------------------------------------------------------------- retried, then fetched


@pytest.mark.parametrize(
    "how",
    [429, 500, 502, 503, 504, "short", "truncated", "drop", "stall", "corrupt"],
    ids=lambda h: f"http-{h}" if isinstance(h, int) else h,
)
def test_a_failed_try_from_the_server_is_retried_then_succeeds(
    prefetch: ModuleType, server: Server, how: str | int
) -> None:
    server.script = [how]
    tries: list[float] = []

    def opener(request: urllib.request.Request, timeout: float) -> Any:
        # Only the stalled first try gets a short timeout: a loaded runner may take
        # longer than that to serve the second.
        tries.append(timeout)
        short = how == "stall" and len(tries) == 1
        return OPEN(request, timeout=0.5 if short else timeout)

    sleeps = Sleeps()
    data = prefetch.fetch_with_retries(
        wheel_at(server.url),
        len(BODY),
        opener=opener,
        sleep=sleeps,
        timeout=30.0,
        log=quiet,
    )
    assert data == BODY
    assert server.requests == 2
    assert len(sleeps) == 1
    assert_backoff(sleeps)


RAISED: dict[str, Callable[[], BaseException]] = {
    "URLError": lambda: urllib.error.URLError("connection refused"),
    "URLError-SSL-EOF": lambda: urllib.error.URLError(
        ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF in violation of protocol")
    ),
    "OSError": lambda: OSError("network is unreachable"),
    "ConnectionResetError": lambda: ConnectionResetError(104, "reset by peer"),
    "TimeoutError (socket.timeout)": lambda: TimeoutError("timed out"),
    "IncompleteRead": lambda: http.client.IncompleteRead(b"x", 10),
    "RemoteDisconnected": lambda: http.client.RemoteDisconnected("closed"),
    "HTTPException": lambda: http.client.BadStatusLine("junk"),
    "HTTPError-503": lambda: urllib.error.HTTPError(
        "http://x/", 503, "Service Unavailable", http.client.HTTPMessage(), None
    ),
}


@pytest.mark.parametrize("make", RAISED.values(), ids=RAISED.keys())
def test_each_retried_error_class_is_retried_then_succeeds(
    prefetch: ModuleType, server: Server, make: Callable[[], BaseException]
) -> None:
    raised: list[BaseException] = []

    def opener(request: urllib.request.Request, timeout: float) -> Any:
        if not raised:
            raised.append(make())
            raise raised[0]
        return OPEN(request, timeout=timeout)

    sleeps = Sleeps()
    data = prefetch.fetch_with_retries(
        wheel_at(server.url), len(BODY), opener=opener, sleep=sleeps, log=quiet
    )
    assert data == BODY
    assert len(raised) == 1 and server.requests == 1
    assert len(sleeps) == 1
    assert_backoff(sleeps)


def test_a_short_body_is_retried_even_without_a_content_length(
    prefetch: ModuleType, server: Server
) -> None:
    server.script = ["short", "short"]
    sleeps = Sleeps()
    data = prefetch.fetch_with_retries(
        wheel_at(server.url), len(BODY), opener=OPEN, sleep=sleeps, log=quiet
    )
    assert data == BODY and server.requests == 3 and len(sleeps) == 2
    assert_backoff(sleeps)


def test_the_default_try_uses_a_30_s_timeout(prefetch: ModuleType, server: Server) -> None:
    assert (prefetch.ATTEMPTS, prefetch.TIMEOUT_S, prefetch.BACKOFF_S) == (4, 30.0, (2, 4, 8))
    timeouts: list[float] = []

    def opener(request: urllib.request.Request, timeout: float) -> Any:
        timeouts.append(timeout)
        return OPEN(request, timeout=timeout)

    prefetch.fetch_with_retries(wheel_at(server.url), len(BODY), opener=opener, log=quiet)
    assert timeouts == [30.0]


# ---------------------------------------------------------------- failures


def test_a_persistent_sha256_mismatch_fails_and_names_the_wheel(
    prefetch: ModuleType, server: Server, tmp_path: Path
) -> None:
    server.default = "corrupt"
    sleeps = Sleeps()
    wheel = wheel_at(server.url)
    with pytest.raises(prefetch.PrefetchError) as e:
        prefetch.prefetch(
            [(wheel, len(BODY))], tmp_path / "cache", opener=OPEN, sleep=sleeps, log=quiet
        )
    msg = str(e.value)
    assert FILENAME in msg and server.url in msg and "sha256" in msg, msg
    assert server.requests == 4 and len(sleeps) == 3
    assert_backoff(sleeps)
    assert not (tmp_path / "cache" / wheel.sha256 / FILENAME).exists()


def test_a_404_fails_at_once(prefetch: ModuleType, server: Server) -> None:
    server.default = 404
    sleeps = Sleeps()
    with pytest.raises(prefetch.PrefetchError) as e:
        prefetch.fetch_with_retries(
            wheel_at(server.url), len(BODY), opener=OPEN, sleep=sleeps, log=quiet
        )
    msg = str(e.value)
    assert FILENAME in msg and server.url in msg and "404" in msg, msg
    assert server.requests == 1 and sleeps == []


@pytest.mark.parametrize("code", [400, 403, 410])
def test_other_client_errors_are_not_retried(
    prefetch: ModuleType, server: Server, code: int
) -> None:
    server.default = code
    sleeps = Sleeps()
    with pytest.raises(prefetch.PrefetchError, match=str(code)):
        prefetch.fetch_with_retries(
            wheel_at(server.url), len(BODY), opener=OPEN, sleep=sleeps, log=quiet
        )
    assert server.requests == 1 and sleeps == []


@pytest.mark.parametrize("how", [503, "drop", "short", "truncated"])
def test_the_tries_are_bounded(prefetch: ModuleType, server: Server, how: str | int) -> None:
    server.default = how
    sleeps = Sleeps()
    with pytest.raises(prefetch.PrefetchError) as e:
        prefetch.fetch_with_retries(
            wheel_at(server.url), len(BODY), opener=OPEN, sleep=sleeps, log=quiet
        )
    msg = str(e.value)
    assert FILENAME in msg and server.url in msg and "failed 4 times" in msg, msg
    assert server.requests == 4 and len(sleeps) == 3
    assert_backoff(sleeps)


# ---------------------------------------------------------------- the builder's cache


def test_it_stores_each_wheel_where_the_builder_reads_it(
    prefetch: ModuleType, server: Server, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    wheel = wheel_at(server.url)
    (stored,) = prefetch.prefetch([(wheel, len(BODY))], cache, opener=OPEN, log=quiet)
    assert stored == cache / wheel.sha256 / FILENAME
    assert stored.read_bytes() == BODY
    # The builder's own fetch() takes it from the cache: pointed at a port that refuses
    # connections (bound, never listening, and held until both fetches are done, so no
    # other socket can take it), it fails when it goes to the network.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = wheel_at(f"http://127.0.0.1:{s.getsockname()[1]}/{FILENAME}")
        assert bundle.fetch(dead, cache) == BODY
        with pytest.raises(urllib.error.URLError):
            bundle.fetch(dead, None)


def test_it_downloads_every_wheel_even_when_cached(
    prefetch: ModuleType, server: Server, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    wheel = wheel_at(server.url)
    (cache / wheel.sha256).mkdir(parents=True)
    (cache / wheel.sha256 / FILENAME).write_bytes(b"stale")
    prefetch.prefetch([(wheel, len(BODY))], cache, opener=OPEN, log=quiet)
    prefetch.prefetch([(wheel, len(BODY))], cache, opener=OPEN, log=quiet)
    assert server.requests == 2
    assert (cache / wheel.sha256 / FILENAME).read_bytes() == BODY


def test_it_lists_the_wheels_the_committed_lock_names(prefetch: ModuleType) -> None:
    wheels = prefetch.locked_wheels(ROOT)
    lock = tomllib.loads((ROOT / bundle.LOCK_DEFAULT).read_text(encoding="utf-8"))
    pinned = set(lock[bundle.LOCK_TABLE]["wheels"])
    own = {n for n in pinned if n.startswith("loom_podproxy-")}
    assert len(own) == 1, pinned
    assert {w.filename for w, _ in wheels} == pinned - own
    for wheel, size in wheels:
        assert wheel.url.startswith("https://") and wheel.url.endswith("/" + wheel.filename)
        assert re.fullmatch(r"[0-9a-f]{64}", wheel.sha256), wheel
        assert isinstance(size, int) and size > 0, (wheel, size)


def test_the_script_uses_the_standard_library_only() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module, ast.dump(node)
            roots.add(node.module.split(".")[0])
    allowed = set(sys.stdlib_module_names) | {"__future__", "loom_podproxy"}
    assert roots <= allowed, roots - allowed


# ---------------------------------------------------------------- the workflows


def _steps(workflow: str, job: str) -> list[dict[str, Any]]:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    steps: list[dict[str, Any]] = doc["jobs"][job]["steps"]
    return steps


PREFETCH = "PYTHONPATH=services/podproxy/src python3 scripts/prefetch_podproxy_wheels.py"


def test_ci_prefetches_before_the_bundle_check_and_caches_nothing() -> None:
    steps = _steps("ci.yml", "podproxy-bundle")
    runs = [str(s.get("run") or "") for s in steps]

    def index(pred: Callable[[str], bool]) -> int:
        (i,) = [i for i, r in enumerate(runs) if pred(r)]
        return i

    fetch = index(lambda r: r.strip() == PREFETCH)
    check = index(lambda r: "loom-podproxy-bundle --check" in r)
    tests = index(lambda r: "pytest" in r and "-m network" in r)
    assert fetch < check < tests
    # The check step cannot download: a wheel the builder did not find in the prefetched
    # cache fails it (every locked wheel URL is https, checked in
    # test_it_lists_the_wheels_the_committed_lock_names, so the dead https proxy covers all).
    env = steps[check].get("env") or {}
    # One key only: Actions rejects a workflow whose env repeats a key in another case.
    assert env.get("https_proxy") == "http://127.0.0.1:9", env
    assert len({k.lower() for k in env}) == len(env), env
    assert env.get("UV_OFFLINE") == env.get("UV_NO_SYNC") == "1", env
    uses = [str(s.get("uses", "")) for s in steps]
    assert not any("cache" in u for u in uses), uses
    # No restored cache anywhere, so every run downloads every locked wheel.
    for workflow in ("ci.yml", "images.yml"):
        doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
        for name, job in doc["jobs"].items():
            for s in job.get("steps") or []:
                assert not str(s.get("uses", "")).startswith("actions/cache"), (workflow, name)


def test_images_prefetches_in_the_bundle_step_before_the_builder() -> None:
    (step,) = [s for s in _steps("images.yml", "images") if s.get("name") == "Pod proxy bundle"]
    lines = [ln.strip() for ln in str(step["run"]).splitlines()]
    assert lines[0] == "set -euo pipefail"
    builder = "PYTHONPATH=services/podproxy/src python3 -m loom_podproxy.bundle --check"
    fetch = lines.index(PREFETCH)
    (check,) = [i for i, ln in enumerate(lines) if ln.startswith(builder)]
    assert fetch < check


# Every use of the retry wrapper, and what it may wrap: fetches of pinned things only.
RETRIED = [
    ("pod-scripts", r'docker pull "\$image"'),
    ("terraform", r'docker pull "\$TFLINT_IMAGE"'),
    ("terraform", r'docker pull "\$TRIVY_IMAGE"'),
    ("terraform", r"tflint --init --config /repo/\.github/terraform/tflint\.hcl"),
    ("terraform", r'git -C "\$GITHUB_WORKSPACE" fetch --no-tags --depth 1 origin "\$accepted"'),
]


def test_ci_retries_only_fetches_of_pinned_things() -> None:
    doc = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for name, job in doc["jobs"].items():
        for s in job.get("steps") or []:
            run = str(s.get("run") or "")
            for m in re.finditer(r"ci_retry\.sh\"? (.*?)(?:$|\n|&&|')", run):
                found.append((name, m.group(1).strip()))
    assert len(found) == len(RETRIED), found
    for (job, wrapped), (want_job, pattern) in zip(found, RETRIED, strict=True):
        assert job == want_job and re.fullmatch(pattern, wrapped), (job, wrapped)
    # The images and the accepted tree are pinned, so a retry fetches the same bytes.
    env = doc["jobs"]["terraform"]["env"]
    for key in ("TFLINT_IMAGE", "TRIVY_IMAGE"):
        assert re.search(r"@sha256:[0-9a-f]{64}$", env[key]), env[key]
    run = "\n".join(str(s.get("run") or "") for s in doc["jobs"]["terraform"]["steps"])
    assert re.search(r"^\s*accepted=[0-9a-f]{40}$", run, re.M), run
    hcl = (ROOT / ".github/terraform/tflint.hcl").read_text(encoding="utf-8")
    assert re.search(r'^\s*version\s*=\s*"\d+\.\d+\.\d+"', hcl, re.M), hcl
    # The pod_root image is read from the test and must be pinned by digest.
    pod_root = (ROOT / "services/poolmgr/tests/test_poolmgr_scripts_pod_root.py").read_text(
        encoding="utf-8"
    )
    assert re.search(r'"@sha256:[0-9a-f]{64}"', pod_root)
    images = (WORKFLOWS / "images.yml").read_text(encoding="utf-8")
    assert "ci_retry" not in images


# ---------------------------------------------------------------- scripts/ci_retry.sh


@pytest.fixture
def retry_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """A PATH whose `sleep` records its argument instead of waiting."""
    if sys.platform == "win32":
        pytest.skip("POSIX sh: runs on Linux CI (no shell is started on native Windows)")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "sleeps"
    fake = bindir / "sleep"
    fake.write_text(f'#!/bin/sh\necho "$1" >> "{log}"\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    return env, log


def _run_retry(env: dict[str, str], *command: str) -> subprocess.CompletedProcess[str]:
    sh = shutil.which("sh")
    assert sh, "no sh on this Linux runner"
    return subprocess.run(
        [sh, str(RETRY_SH), *command], env=env, capture_output=True, text=True, timeout=60
    )


def _sleeps(log: Path) -> list[str]:
    return log.read_text().split() if log.exists() else []


def test_ci_retry_stops_after_4_tries_with_the_last_status(
    retry_env: tuple[dict[str, str], Path], tmp_path: Path
) -> None:
    env, log = retry_env
    count = tmp_path / "count"
    done = _run_retry(env, "sh", "-c", f'echo x >> "{count}"; exit 3')
    assert done.returncode == 3, done.stderr
    assert len(count.read_text().split()) == 4
    assert _sleeps(log) == ["15", "30", "45"]
    assert "failed 4 times" in done.stderr


def test_ci_retry_returns_once_a_try_succeeds(
    retry_env: tuple[dict[str, str], Path], tmp_path: Path
) -> None:
    env, log = retry_env
    count, marker = tmp_path / "count", tmp_path / "failed-once"
    script = f'echo x >> "{count}"; [ -e "{marker}" ] && exit 0; touch "{marker}"; exit 1'
    done = _run_retry(env, "sh", "-c", script)
    assert done.returncode == 0, done.stderr
    assert len(count.read_text().split()) == 2
    assert _sleeps(log) == ["15"]


def test_ci_retry_does_not_wait_when_the_first_try_succeeds(
    retry_env: tuple[dict[str, str], Path],
) -> None:
    env, log = retry_env
    done = _run_retry(env, "true")
    assert done.returncode == 0 and _sleeps(log) == []


def test_ci_retry_refuses_no_command(retry_env: tuple[dict[str, str], Path]) -> None:
    env, log = retry_env
    done = _run_retry(env)
    assert done.returncode == 2 and _sleeps(log) == []
