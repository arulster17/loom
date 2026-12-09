"""Ports for tests: numbers a test hands to a process that binds them itself.

Never take a port from `bind(0)`, close the socket, then hand out the number: until the
process binds it, the port is free in the kernel's ephemeral range, where every `bind(0)`
on the machine (other pytest-xdist workers' picks and their services) and every outgoing
connection's local port comes from. On CI another socket took such a port before the
service bound it (issue #45: `OSError: [Errno 98] Address already in use`).

A test that lets a service reach its own bind (a subprocess, a uvicorn or `http.server`
started on a number) takes its ports from here:

- `reserved_port()`: a port the service binds and listens on itself. It stays bound here
  (SO_REUSEADDR, never listening) until the process ends, so nothing else can take it
  in between, and the service's listener, which sets SO_REUSEADDR before its bind, binds
  beside it. Each number is handed out once per process.
- `refused_port()`: a port nothing listens on (connections are refused) and nothing can
  bind, for the life of the process.
- `block_port()`: probe, close, return, for a consumer that may not set SO_REUSEADDR
  (Docker's host-port publish). Safer than `bind(0)`: see "The block" below.
- `held_port()`: the context-manager form of #94 (a reservation held while the block runs,
  then released).

Where a test runs the server in its own process, it can instead bind a socket to port 0
and hand the socket itself to the server (uvicorn's `serve(sockets=[...])`), which leaves
no gap at all.

The block. Every port here comes from `held_port_block()`: this xdist worker's share of
`HELD_PORTS_FROM` up to the start of the kernel's ephemeral range. No `bind(0)` and no
outgoing connection anywhere on the machine returns a port below that range, the workers'
shares are disjoint, and a port is handed out only after a probe bound it without
SO_REUSEADDR, which fails while any socket holds it (a listener, a reservation of this or
another process, a bound socket, a TIME_WAIT). What this does not stop: a socket elsewhere
that names a block port explicitly with SO_REUSEADDR could still bind it; nothing in the
repo or on the CI runner names ports in this range.

Linux only, the bind-beside rules: a SO_REUSEADDR listener binds beside a non-listening
SO_REUSEADDR socket, and a socket without SO_REUSEADDR is shut out by any bound socket.
Windows gives SO_REUSEADDR another meaning (a socket with it can bind beside any
non-exclusive socket), so there `refused_port`'s "nothing can bind it" and
`reserved_port`'s hold are not guarantees; off Linux, `reserved_port` hands out a probed
and closed block port like `block_port`. CI runs on Linux, and
services/platform_common/tests/test_platform_m3_held_port.py checks each rule there.

Outside pytest-xdist (no PYTEST_XDIST_WORKER), the process takes the whole block. When a
worker's share would be under 64 ports (too many workers, or an ephemeral range that
starts too low), every call raises RuntimeError; when a worker's share is used up,
the call raises RuntimeError. Nothing here ever falls back to a port outside the block.

Two pytest sessions on one machine: worker `gwN` of each gets the same block. On Linux
`reserved_port`, `refused_port` and `held_port` (while held) stay safe, because the other
session's probe skips every port bound here. A `block_port` number, a released
`held_port` number and, off Linux, a `reserved_port` number are not bound after the call,
so the other session can be handed the same number. CI runs one session per runner.

Standard library only, and it imports nothing else from loom_platform (not
`loom_platform.testing`, which imports pytest, psycopg and redis), so every test
directory can import it. Nothing at run time imports it."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import socket
import sys
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path

HELD_PORTS_FROM = 27000
"""The lowest port handed out here. The repo's fixed ports are all below it (the
defaults 5432, 6379, 8080, 8090, 9100-9102, 12111; the CI acceptance suites' 11025-26379),
and the block ends below the kernel's ephemeral range (`ephemeral_port_range`)."""

_MIN_BLOCK = 64
_IN_USE = {
    errno.EADDRINUSE,
    errno.EACCES,
    getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE),
    getattr(errno, "WSAEACCES", errno.EACCES),
}


def ephemeral_port_range() -> tuple[int, int]:
    """The range the kernel picks from for a `bind(0)` and for an outgoing connection's
    local port (Linux: ip_local_port_range, 32768-60999 by default)."""
    try:
        low, high = Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()
    except OSError:
        return 49152, 65535  # IANA's dynamic ports: the macOS and Windows default
    return int(low), int(high)


def held_port_block(worker: str | None = None, workers: int | None = None) -> range:
    """This pytest-xdist worker's ports: its share of HELD_PORTS_FROM up to the ephemeral
    range, disjoint from every other worker's (PYTEST_XDIST_WORKER `gwN`,
    PYTEST_XDIST_WORKER_COUNT; one block without xdist). Raises RuntimeError for an
    unknown worker name and when a share would be under 64 ports."""
    name = worker if worker is not None else os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    count = (
        workers if workers is not None else int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    )
    m = re.fullmatch(r"gw(\d+)", name)
    if m is None or not 0 <= int(m.group(1)) < count:
        raise RuntimeError(f"held_port: unknown xdist worker {name!r} of {count}")
    top = ephemeral_port_range()[0]
    size = (top - HELD_PORTS_FROM) // count
    if size < _MIN_BLOCK:
        raise RuntimeError(
            f"held_port: {count} workers leave {size} ports each between {HELD_PORTS_FROM} "
            f"and the ephemeral range's start {top} (need {_MIN_BLOCK})"
        )
    first = HELD_PORTS_FROM + int(m.group(1)) * size
    return range(first, first + size)


def _probe(candidates: Iterable[int], *, reuse_after_bind: bool, who: str) -> socket.socket:
    """A socket bound (without SO_REUSEADDR) to the first candidate port on 127.0.0.1 that
    no socket holds; marked SO_REUSEADDR after the bind when `reuse_after_bind`."""
    tried = 0
    for port in candidates:
        tried += 1
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
        except OSError as e:
            s.close()
            if e.errno in _IN_USE:
                continue
            raise
        if reuse_after_bind:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return s
    raise RuntimeError(f"{who}: all {tried} candidate ports are in use")


def reserve_port(candidates: Iterable[int]) -> socket.socket:
    """A socket bound to the first candidate port on 127.0.0.1 that no socket holds, then
    marked SO_REUSEADDR, not listening.

    The bind is made without SO_REUSEADDR, so it fails on a port any other socket holds:
    a listener (with SO_REUSEADDR or not), a bound socket, another reservation (in this
    process or any other), a TIME_WAIT left by an earlier service; such ports are skipped.
    Marking it SO_REUSEADDR after the bind lets the service's own listener, which sets
    SO_REUSEADDR before its bind, bind and listen on the port beside it (Linux compares
    both sockets' SO_REUSEADDR at that bind; the reserved socket is not listening)."""
    return _probe(candidates, reuse_after_bind=True, who="held_port")


class PortBlock:
    """The allocator over one block of ports, with its own cursor, lock and record of the
    numbers it has handed out. The module's functions use one per process, over
    `held_port_block()`; tests build their own over an injected block and platform.

    The cursor moves past each port handed out, so the next call starts at the next port
    and wraps at the block's end. `reserved_port`, `refused_port` and `block_port` record
    their number and are never handed it again; `held_port` skips those numbers too, but
    its own number may come back after a wrap once its block has ended (as in #94)."""

    def __init__(self, block: range, *, platform: str = sys.platform) -> None:
        if len(block) == 0:
            raise RuntimeError("held_port: empty port block")
        self.block = block
        self.platform = platform
        self._lock = threading.Lock()
        self._cursor = 0
        self._handed_out: set[int] = set()
        self._kept: list[socket.socket] = []  # held until the process ends

    def _candidates(self) -> Iterator[int]:
        n = len(self.block)
        start = self._cursor % n
        for i in range(n):
            port = self.block[(start + i) % n]
            if port not in self._handed_out:
                yield port

    def _take(self, *, reuse_after_bind: bool, once: bool) -> socket.socket:
        """Under the lock: the next port the probe can bind, its socket still open."""
        try:
            s = _probe(self._candidates(), reuse_after_bind=reuse_after_bind, who="held_port")
        except RuntimeError as e:
            raise RuntimeError(f"{self._used_up()} ({e})") from None
        port = int(s.getsockname()[1])
        self._cursor = port - self.block.start + 1
        if once:
            self._handed_out.add(port)
        return s

    def _used_up(self) -> str:
        return (
            f"held_port: no port left in the block {self.block.start}-{self.block.stop - 1} "
            f"({len(self.block)} ports, {len(self._handed_out)} handed out for the "
            "process's life, the rest bound by other sockets)"
        )

    @contextlib.contextmanager
    def held_port(self) -> Iterator[int]:
        """See the module function `held_port`."""
        with self._lock:
            s = self._take(reuse_after_bind=True, once=False)
            port = int(s.getsockname()[1])
        try:
            yield port
        finally:
            s.close()

    def reserved_port(self) -> int:
        """See the module function `reserved_port`."""
        if self.platform != "linux":
            return self.block_port()
        with self._lock:
            s = self._take(reuse_after_bind=True, once=True)
            self._kept.append(s)
            return int(s.getsockname()[1])

    def refused_port(self) -> int:
        """See the module function `refused_port`."""
        with self._lock:
            s = self._take(reuse_after_bind=False, once=True)
            self._kept.append(s)
            return int(s.getsockname()[1])

    def block_port(self) -> int:
        """See the module function `block_port`."""
        with self._lock, self._take(reuse_after_bind=False, once=True) as s:
            return int(s.getsockname()[1])

    def kept_ports(self) -> list[int]:
        """The ports this allocator holds bound until the process ends."""
        with self._lock:
            return [int(s.getsockname()[1]) for s in self._kept]

    def close(self) -> None:
        """Release every kept port: only for an allocator a test built for itself. The
        process's allocator (`default_block`) is never closed."""
        if self is _default:
            raise RuntimeError("held_port: the process's port allocator is never closed")
        with self._lock:
            for s in self._kept:
                s.close()
            self._kept.clear()


_default_lock = threading.Lock()
_default: PortBlock | None = None


def default_block() -> PortBlock:
    """This process's allocator, over `held_port_block()` (made at the first call)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = PortBlock(held_port_block())
        return _default


@contextlib.contextmanager
def held_port() -> Iterator[int]:
    """A port on 127.0.0.1 that stays reserved for a service subprocess while the block
    runs (issue #45). Use it for a port the service binds itself.

    `free_port` takes a port from `bind(0)` and closes its socket before the service binds
    it. In that window the port is free in the kernel's ephemeral range, where every
    `bind(0)` on the runner (other xdist workers' `free_port` and their services) and
    every outgoing connection picks its port, and in CI's run 46879629755 another socket
    held it when the gateway bound its metrics port: `OSError: [Errno 98] Address already
    in use`. The reverse also happens: a port another worker's `free_port` has just
    released, whose service has not bound it yet, can come back from our `bind(0)`.

    Here the port comes from this worker's `held_port_block`, below the ephemeral range,
    so no `bind(0)` and no outgoing connection anywhere on the runner can get it, and no
    other helper in the repo hands it out; within the block, `reserve_port` skips any port
    a socket holds, so two reservations (this process or another) never share a port and a
    port someone listens on is never handed out. The reserved socket stays bound until the
    block ends: a socket without SO_REUSEADDR cannot bind the port meanwhile. The service's
    own listeners bind and listen beside it because they set SO_REUSEADDR: the Prometheus
    endpoint's `http.server` (`allow_reuse_address`), and uvicorn's API socket, bound in
    `Server.startup` by `loop.create_server(host=..., port=...)` under uvloop, whose
    `reuse_address` defaults to on for POSIX. What this does not stop: a socket elsewhere
    that names this port explicitly with SO_REUSEADDR could still bind it; nothing on the
    runner names ports in this range. The bind-beside rules are Linux's (module docstring).
    """
    with default_block().held_port() as port:
        yield port


def reserved_port() -> int:
    """A port on 127.0.0.1 for a process that binds and listens on it itself; a test that
    lets a service reach its bind takes its ports from here (or from `held_port`).

    From this worker's block, below the ephemeral range. On Linux it stays bound in this
    process until the process ends: marked SO_REUSEADDR after the bind, never listening.
    No other socket without SO_REUSEADDR can bind it meanwhile, no other reservation (this
    process or another) can take it, and the service's listener, which sets SO_REUSEADDR
    before its bind (uvicorn under uvloop, `http.server`'s `allow_reuse_address`), binds
    and listens beside it. Each number is handed out once per process, so a service still
    shutting down never meets a new one on its port. Costs one file descriptor per call;
    raises RuntimeError when the block is used up.

    Off Linux (Windows, macOS) it behaves like `block_port`: the number is probed, closed
    and returned, not held. Linux's bind-beside rule is what lets the service bind beside
    the hold; on Windows SO_REUSEADDR can bind beside a non-exclusive socket, so a hold
    there would not shut other sockets out anyway."""
    return default_block().reserved_port()


def refused_port() -> int:
    """A port on 127.0.0.1 that refuses every connection until the process ends: bound
    without SO_REUSEADDR, never listening, held. On Linux no socket, with SO_REUSEADDR or
    without, can bind it meanwhile; on Windows a socket with SO_REUSEADDR can bind beside a
    non-exclusive socket, so there that is not a guarantee. Each number is handed out once
    per process; raises RuntimeError when the block is used up."""
    return default_block().refused_port()


def block_port() -> int:
    """A port of this worker's block that no socket held when it was probed: bound
    without SO_REUSEADDR, closed, returned. Only for a consumer that may not set
    SO_REUSEADDR and so cannot bind beside a hold (Docker's host-port publish).

    Nothing holds it after the call, but no `bind(0)` and no outgoing connection can get
    it (the block is below the ephemeral range), the other workers' blocks are disjoint,
    and this process never hands the number out again. A second pytest session on the same
    machine could be handed it (module docstring). Raises RuntimeError when the block is
    used up."""
    return default_block().block_port()
