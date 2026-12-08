"""`loom_platform.testing_ports` (`held_port`, `reserved_port`, `refused_port`,
`block_port`), the fix for issue #45, and the Linux rules it relies on.

The gateway in test_platform_m3_auth_misconfig.py was given ports from `free_port`, a
`bind(0)` whose socket is closed before the gateway binds the port. On a loaded CI runner
another socket held the metrics port when the gateway bound it, and the gateway died with
`OSError: [Errno 98] Address already in use` (run 46879629755, job `bench`). Two orderings
lead there: another socket takes our released port (another worker's `bind(0)`, an
outgoing connection), or our `bind(0)` returns a port another worker's `free_port` has just
released and whose service (listening with SO_REUSEADDR) then binds it first.

These tests check what the module relies on to close both:
- R1: its ports lie in this worker's block, below the kernel's ephemeral range, so no
  `bind(0)` and no outgoing connection can return one, and the workers' blocks are
  disjoint;
- R2: a reservation never takes a port another socket holds: another reservation (two
  never share a port), or a listener, with SO_REUSEADDR or without; a socket without
  SO_REUSEADDR cannot bind a held port;
- R3: the service's own listeners (the gateway's Prometheus server; a SO_REUSEADDR
  listener) still bind and serve on a held port;
- R4: a SO_REUSEADDR listener on 0.0.0.0 binds and serves beside a 127.0.0.1 hold;
- R5: a `refused_port` refuses connections, and no socket, with SO_REUSEADDR or without,
  can bind it;
- R6: a port held by a bound, non-listening SO_REUSEADDR socket, marked before its bind
  or after it, is never returned by a `bind(0)` (with SO_REUSEADDR or without) nor picked
  by a `connect()` (the rule that lets a socket bound to port 0 and kept open stand in
  for a reservation);
- R7: uvloop's `loop.create_server(host, port)` and a uvicorn `Server` (the gateway's
  loop="uvloop", http="httptools") bind and serve beside a hold;
- the allocator: each number handed out once, inside this worker's block, a held port
  skipped, a loud error when the block is used up or too small, and the off-Linux branch.
Not covered, by design: a socket elsewhere that names a held port explicitly with
SO_REUSEADDR could bind it; nothing on the runner names ports in that range.

R1-R7 are Linux's bind rules and run on Linux only (CI); off Linux they skip. On Linux
none of them skips: a rule test that cannot run there (a missing package, too few file
descriptors) fails. The allocator's tests run on every platform.

Every probe here reads and checks its port while its socket is still open: nothing binds
port 0, closes, and then uses the number."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import random
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from typing import Any

import platform_m3_review2_kit
import pytest
from platform_m3_review2_kit import (
    HELD_PORTS_FROM,
    ephemeral_port_range,
    held_port,
    held_port_block,
    reserve_port,
)
from prometheus_client import CollectorRegistry, Counter, start_http_server

from loom_platform import testing_ports
from loom_platform.testing_ports import (
    PortBlock,
    block_port,
    default_block,
    refused_port,
    reserved_port,
)

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux's bind rules (CI)")


def _assert_cannot_take(port: int, *, reuseaddr: bool = False, host: str = "127.0.0.1") -> None:
    with socket.socket() as other, pytest.raises(OSError) as taken:
        if reuseaddr:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind((host, port))
    assert taken.value.errno == errno.EADDRINUSE, taken.value


def _ensure_fds(extra: int) -> None:
    """Room for `extra` more file descriptors: the soft RLIMIT_NOFILE raised up to the
    hard limit if needed. Fails (never skips) when the hard limit leaves too few."""
    import resource

    in_use = len(os.listdir("/proc/self/fd"))
    needed = in_use + extra + 64
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < needed:
        target = needed if hard == resource.RLIM_INFINITY else min(hard, needed)
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    assert soft == resource.RLIM_INFINITY or soft >= needed, (
        f"cannot run: RLIMIT_NOFILE soft {soft}, hard {hard}; the test needs {needed} "
        f"({in_use} open now, {extra} for the test)"
    )


@contextlib.contextmanager
def _closing_all() -> Iterator[list[socket.socket]]:
    sockets: list[socket.socket] = []
    try:
        yield sockets
    finally:
        for s in sockets:
            s.close()


# ------------------------------------------------------------------ the module


def test_importing_the_module_pulls_in_no_test_framework_or_service_client():
    """Standard library only: importing it must not import pytest, psycopg, redis or
    `loom_platform.testing` (which imports all three), so any test directory, and any
    process a test starts, can import it."""
    banned = ("pytest", "psycopg", "redis", "loom_platform.testing")
    code = (
        "import sys, loom_platform.testing_ports\n"
        f"print(sorted(m for m in {banned!r} if m in sys.modules))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert out.stdout.strip() == "[]", out


def test_the_kit_re_exports_the_moved_helpers():
    for name in (
        "HELD_PORTS_FROM",
        "ephemeral_port_range",
        "held_port",
        "held_port_block",
        "reserve_port",
    ):
        assert getattr(platform_m3_review2_kit, name) is getattr(testing_ports, name), name


@pytest.mark.parametrize(("worker", "workers"), [("gw0", 10_000), ("gw4", 4), ("main", 2)])
def test_a_block_too_small_or_an_unknown_worker_raises(worker, workers):
    with pytest.raises(RuntimeError, match="held_port"):
        held_port_block(worker, workers)


# ------------------------------------------------------------------ the allocator


@pytest.fixture
def own_block() -> Iterator[range]:
    """Eight ports at the top of this worker's block, for an allocator a test builds for
    itself: below the ephemeral range and away from the start of the block, where the
    process's allocator hands its ports out."""
    block = held_port_block()
    yield range(block.stop - 8, block.stop)


@contextlib.contextmanager
def _allocator(block: range, platform: str) -> Iterator[PortBlock]:
    alloc = PortBlock(block, platform=platform)
    try:
        yield alloc
    finally:
        alloc.close()


def test_reserved_refused_and_block_ports_are_distinct_and_in_this_workers_block():
    """A few dozen only: a reservation is never released, and flake-check runs this test
    twice in one process."""
    block = held_port_block()
    low, _ = ephemeral_port_range()
    assert block.start >= HELD_PORTS_FROM and block.stop <= low, (block, low)
    ports = [f() for _ in range(10) for f in (reserved_port, refused_port, block_port)]
    assert len(set(ports)) == len(ports), ports
    assert all(p in block for p in ports), (block, ports)


@linux_only
def test_reserved_and_refused_ports_stay_bound_for_the_process():
    reserved, refused = reserved_port(), refused_port()
    kept = default_block().kept_ports()
    assert reserved in kept and refused in kept, (reserved, refused, kept)
    _assert_cannot_take(reserved)
    _assert_cannot_take(refused)


def test_the_allocator_hands_each_number_out_once_then_raises(own_block):
    with _allocator(own_block[:4], "linux") as alloc:
        got = [alloc.reserved_port(), alloc.refused_port(), alloc.block_port()]
        got.append(alloc.reserved_port())
        assert sorted(got) == list(own_block[:4]), got
        for take in (alloc.reserved_port, alloc.refused_port, alloc.block_port):
            with pytest.raises(RuntimeError, match="no port left"):
                take()


@pytest.mark.parametrize("holder", ["reservation", "bound", "listener"])
def test_block_port_skips_a_held_port(own_block, holder):
    with socket.socket() as other:
        if holder == "listener":
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.0.0.1", own_block[0]))
        if holder == "reservation":  # as `reserve_port` leaves it
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if holder == "listener":
            other.listen()
        with _allocator(own_block[:2], "linux") as alloc:
            assert alloc.block_port() == own_block[1]
            with pytest.raises(RuntimeError, match="no port left"):
                alloc.block_port()


def test_held_port_never_returns_a_number_handed_out_for_good(own_block):
    with _allocator(own_block[:2], "linux") as alloc:
        assert alloc.block_port() == own_block[0]
        for _ in range(3):  # the cursor wraps over own_block[0] and skips it
            with alloc.held_port() as port:
                assert port == own_block[1]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_off_linux_reserved_port_hands_out_a_closed_block_number(own_block, platform):
    with _allocator(own_block[:3], platform) as alloc:
        first, second = alloc.reserved_port(), alloc.reserved_port()
        assert first != second and {first, second} <= set(own_block[:3]), (first, second)
        assert alloc.kept_ports() == []  # not held: probed, closed, returned
        for port in (first, second):
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))  # nothing holds it
                assert s.getsockname()[1] == port


# ------------------------------------------------------------------ R1-R3 (#94)


@linux_only
def test_held_ports_are_distinct_in_this_workers_block_below_the_ephemeral_range():
    block = held_port_block()
    low, _ = ephemeral_port_range()
    assert block.start >= HELD_PORTS_FROM and block.stop <= low, (block, low)
    with contextlib.ExitStack() as stack:
        ports = [stack.enter_context(held_port()) for _ in range(40)]
        assert len(set(ports)) == len(ports), ports
        assert all(p in block for p in ports), (block, ports)
        # Every `bind(0)` and every outgoing connection's local port comes from the
        # ephemeral range, never from a held port's block.
        for _ in range(200):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                assert probe.getsockname()[1] >= low
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen()
            with socket.create_connection(srv.getsockname(), timeout=10) as out:
                assert out.getsockname()[1] >= low


@linux_only
@pytest.mark.parametrize("workers", [1, 2, 4, 8, 16, 32, 64])
def test_workers_blocks_are_disjoint_and_below_the_ephemeral_range(workers):
    low, _ = ephemeral_port_range()
    taken: set[int] = set()
    for i in range(workers):
        b = held_port_block(f"gw{i}", workers)
        assert len(b) >= 64 and b.start >= HELD_PORTS_FROM and b.stop <= low, (b, low)
        assert taken.isdisjoint(b), (b, workers)
        taken.update(b)


@linux_only
def test_a_reservation_never_takes_a_port_another_reservation_holds():
    # `reserve_port([port])` is the call another process's `held_port` makes for it.
    with held_port() as port, pytest.raises(RuntimeError, match="in use"):
        reserve_port([port])


@linux_only
@pytest.mark.parametrize("reuseaddr", [True, False])
def test_a_reservation_never_takes_a_port_someone_listens_on(reuseaddr):
    with held_port() as port:
        pass  # a free port of this worker's block
    with socket.socket() as listener:
        if reuseaddr:  # the case that killed the gateway: a service's listener
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        with pytest.raises(RuntimeError, match="in use"):
            reserve_port([port])


@linux_only
def test_another_socket_cannot_take_a_held_port_and_the_metrics_server_still_serves_on_it():
    registry = CollectorRegistry()
    Counter("held_port_probe", "issue #45", registry=registry).inc()
    with held_port() as port:
        _assert_cannot_take(port)
        # The gateway's call (loom_gateway.__main__), on the held port.
        server, thread = start_http_server(port, addr="127.0.0.1", registry=registry)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10) as r:
                assert r.status == 200
                assert b"held_port_probe_total 1.0" in r.read()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)


@linux_only
def test_another_socket_cannot_take_a_held_port_and_a_reuseaddr_listener_still_serves_on_it():
    with held_port() as port:
        _assert_cannot_take(port)
        # As uvicorn binds the gateway's API port: `Server.startup` calls
        # `loop.create_server(host=..., port=...)`, and uvloop sets SO_REUSEADDR before
        # the bind (`reuse_address` defaults to on for POSIX; R7 checks it).
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            with socket.create_connection(("127.0.0.1", port), timeout=10):
                conn, _ = listener.accept()
                conn.close()
            _assert_cannot_take(port)  # still reserved while the service listens
            with pytest.raises(RuntimeError, match="in use"):
                reserve_port([port])


# ------------------------------------------------------------------ R4, R5


@linux_only
def test_r4_a_wildcard_reuseaddr_listener_binds_and_serves_beside_a_loopback_hold():
    port = reserved_port()
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", port))
        listener.listen()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as out:
            conn, _ = listener.accept()
            with conn:
                out.sendall(b"ping")
                assert conn.recv(4) == b"ping"
        _assert_cannot_take(port)  # still reserved while the service listens
        _assert_cannot_take(port, host="0.0.0.0")


@linux_only
def test_r5_a_refused_port_refuses_connections_and_no_socket_can_bind_it():
    port = refused_port()
    assert port in held_port_block()
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=10).close()
    for reuseaddr in (True, False):
        for host in ("127.0.0.1", "0.0.0.0"):
            _assert_cannot_take(port, reuseaddr=reuseaddr, host=host)
    with pytest.raises(ConnectionRefusedError):  # still refused after the attempts
        socket.create_connection(("127.0.0.1", port), timeout=10).close()


# ------------------------------------------------------------------ R6


R6_HOLDS = 2000
R6_PROBES = 2000


@pytest.fixture
def r6_alone() -> Iterator[None]:
    """Runs the R6 tests one at a time across xdist workers (an exclusive flock on a file
    in the temp dir, Linux only like the tests). Each holds about 2,000 ephemeral ports;
    run side by side, the bind half's holds (odd ports, dense in the lower half of the
    range) take the odd ports of a connect stretch that a hold bound without SO_REUSEADDR
    cannot share, and the connect test's floor of held ports fails (CI, PR 99's first
    flake check: 1,000 even but 764-792 odd held). The lock changes no assertion."""
    import fcntl
    import tempfile

    path = os.path.join(tempfile.gettempdir(), "loom-test-platform-r6.lock")
    with open(path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@linux_only
@pytest.mark.usefixtures("r6_alone")
def test_r6_bind0_never_returns_a_port_held_by_a_bound_reuseaddr_socket():
    """2,000 sockets bound to port 0 and marked SO_REUSEADDR, not listening (half marked
    before the bind, half after it, as `reserve_port` does), then 2,000 `bind(0)` probes
    with SO_REUSEADDR and 2,000 without: none may return a held port.

    Decisive for the probes with SO_REUSEADDR, the shape of a server socket bound to port
    0 (both sockets SO_REUSEADDR and the hold not listening, so an explicit bind could
    share the port). An estimate from Linux's `inet_csk_find_open_port`: a `bind(0)` tries
    ports of the parity opposite to the range's start (odd for the default 32768) from a
    random offset, and a socket with SO_REUSEADDR at its bind searches only the lower
    half of the range first. For 32768-60999 that is the odd ports of 32768-46883, about
    7,058 ports. The 1,000 holds marked before their bind all sit there; the 1,000 marked
    after it searched the odd ports of the whole range, so about half of them, near 500,
    sit there too: about 1,500 held of 7,058, one in five. If autobind shared ports as an
    explicit bind does, about one probe with SO_REUSEADDR in five, near 400 of 2,000,
    would land on a held port. The probes without SO_REUSEADDR (a plain `bind(0)`) check
    only that autobind skips bound ports at all."""
    _ensure_fds(R6_HOLDS + 64)
    low, high = ephemeral_port_range()
    with _closing_all() as holds:
        held: set[int] = set()
        for i in range(R6_HOLDS):
            s = socket.socket()
            holds.append(s)
            if i % 2:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            if not i % 2:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port = s.getsockname()[1]
            assert low <= port <= high and port not in held, (port, low, high, i)
            held.add(port)
        for reuseaddr in (True, False):
            for i in range(R6_PROBES):
                with socket.socket() as probe:
                    if reuseaddr:
                        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                    assert port not in held, (
                        f"bind(0) (SO_REUSEADDR {reuseaddr}, probe {i}) returned port "
                        f"{port}, held by a bound SO_REUSEADDR socket"
                    )


R6_STRETCH = 2000
R6_CONNECTS = 400


@linux_only
@pytest.mark.usefixtures("r6_alone")
@pytest.mark.parametrize("reuseaddr_set", ["before_bind", "after_bind"])
def test_r6_connect_never_picks_a_port_held_by_a_bound_socket(reuseaddr_set):
    """Sockets bound explicitly (SO_REUSEADDR, not listening) on every port they can bind
    in a contiguous stretch of 2,000 in the ephemeral range, even and odd; then 400
    connections, each to its own listener: none may get a held port as its local port.

    Both shapes of hold: SO_REUSEADDR set before the bind, and set after a bind without
    it, the way `reserve_port` (and so `reserved_port` and `held_port`) makes its holds.
    The kernel records the two differently (a bind without SO_REUSEADDR leaves the port's
    bind bucket marked as not shareable), so each is tested on its own.

    Decisive: Linux starts each connect's search at a port of the range start's parity
    (even for the default 32768), picked through a keyed hash of the destination, so with
    a distinct destination per connect the starts spread over that half of the range
    (some 14,000 ports, about 1,000 of them held). If the rule were false (connect taking
    a port only bound by bind()), about 7% of the connects, near 28, would land on a held
    port. Holds made by bind(0) alone would prove nothing: they sit in the other half,
    which connect tries only after its first half."""
    _ensure_fds(R6_STRETCH + 2 * R6_CONNECTS + 64)
    low, high = ephemeral_port_range()
    assert high - low > 4 * R6_STRETCH, (low, high)
    start = random.randrange(low, high - R6_STRETCH)
    with _closing_all() as holds, _closing_all() as listeners:
        held: set[int] = set()
        for port in range(start, start + R6_STRETCH):
            s = socket.socket()
            # The kernel reads SO_REUSEADDR at each conflict check, so in both shapes a
            # service that binds a port in the stretch with SO_REUSEADDR (another test's
            # `bind(0)` number, closed again) can still bind and listen beside this hold
            # once it is marked. The shapes differ in what the hold itself can bind: only
            # one marked before its bind can bind beside a TIME_WAIT or another
            # SO_REUSEADDR socket; those ports are skipped in the other shape.
            if reuseaddr_set == "before_bind":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError as e:
                s.close()
                if e.errno == errno.EADDRINUSE:
                    continue  # a port this hold cannot bind beside: skip it
                raise
            if reuseaddr_set == "after_bind":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            holds.append(s)
            assert s.getsockname()[1] == port
            held.add(port)
        even = sum(1 for p in held if p % 2 == 0)
        assert even >= 0.4 * R6_STRETCH and len(held) - even >= 0.4 * R6_STRETCH, (
            f"too few held ports for a decisive test: {even} even, {len(held) - even} odd "
            f"of {R6_STRETCH} from {start}"
        )
        for _ in range(R6_CONNECTS):
            listener = socket.socket()
            listeners.append(listener)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        linger_rst = struct.pack("ii", 1, 0)  # close with RST: no TIME_WAIT left behind
        for i, listener in enumerate(listeners):
            with socket.socket() as out:
                out.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger_rst)
                out.settimeout(10)
                out.connect(listener.getsockname())
                port = out.getsockname()[1]
                assert low <= port <= high, (port, low, high)
                assert port not in held, (
                    f"connect {i} got local port {port}, held by a bound socket "
                    f"(stretch {start}-{start + R6_STRETCH - 1})"
                )


# ------------------------------------------------------------------ R7


@linux_only
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_r7_uvloop_create_server_binds_and_serves_beside_a_hold(host):
    """uvicorn binds the gateway's API port with `loop.create_server(host=..., port=...)`
    under uvloop; this checks that uvloop's default (no `reuse_address` given) lets that
    bind succeed beside a reservation."""
    import uvloop

    port = reserved_port()

    class Echo(asyncio.Protocol):
        def connection_made(self, transport: Any) -> None:
            self.transport = transport

        def data_received(self, data: bytes) -> None:
            self.transport.write(data)
            self.transport.close()

    async def main() -> tuple[str, bytes]:
        loop = asyncio.get_running_loop()
        server = await loop.create_server(Echo, host=host, port=port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"ping")
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), 10)
            writer.close()
            _assert_cannot_take(port)  # still reserved while the server listens
            return type(loop).__module__, data
        finally:
            server.close()
            await server.wait_closed()

    loop_module, data = uvloop.run(main())
    assert loop_module.startswith("uvloop"), loop_module
    assert data == b"ping"


@linux_only
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_r7_a_uvicorn_server_binds_and_serves_beside_a_hold(host):
    """The gateway's server, as `loom_gateway.__main__` configures it (loop="uvloop",
    http="httptools", bound by host and port), started on a reserved port."""
    import uvicorn

    port = reserved_port()
    loops: list[str] = []

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        assert scope["type"] == "http"
        loops.append(type(asyncio.get_running_loop()).__module__)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"beside the hold"})

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        loop="uvloop",
        http="httptools",
        lifespan="off",
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            server.run()  # not the main thread: uvicorn installs no signal handlers
        except BaseException as e:  # uvicorn's sys.exit(1) after a failed bind, too
            errors.append(e)

    thread = threading.Thread(target=run, name="r7-uvicorn", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive(), f"uvicorn exited before it served: {errors!r}"
            assert time.monotonic() < deadline, "uvicorn did not start within 30 s"
            time.sleep(0.01)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as r:
            assert r.status == 200
            assert r.read() == b"beside the hold"
        _assert_cannot_take(port)  # still reserved while uvicorn listens
    finally:
        server.should_exit = True
        thread.join(15)
    assert not thread.is_alive(), "uvicorn did not stop within 15 s"
    assert not errors, errors
    assert loops and all(m.startswith("uvloop") for m in loops), loops
