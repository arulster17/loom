"""The upstream client's network backend: httpcore over the event loop's own transports.

httpcore 1.0.9's default backend on asyncio is anyio. Each read of a pod response there
enters an anyio cancel scope (`fail_after`, the read timeout), resumes and pauses the
socket transport, takes a loop turn, and decrypts TLS in Python (`anyio.streams.tls`
over `ssl.SSLObject`). Under C10's load shape that read path was about 30% of the
gateway's CPU (the CI profile of 2026-12-09, draft PR #108). `LoopBackend` gives httpcore
the same stream interface (`httpcore.AsyncNetworkBackend`, its documented extension
point) over `loop.create_connection` and `loop.start_tls`: TLS runs in the loop's SSL
transport (uvloop's, in production), and a read that finds data already received returns
it at once, with no timer and no loop turn.

What it keeps (httpcore's contract with a backend, and what the gateway relies on):

- connect: the TCP connect within the connect timeout (`ConnectTimeout`; any `OSError`
  is `ConnectError`), then the socket options (`upstream_socket_options`); the TLS
  handshake within the connect timeout, with the context and server name given (mTLS,
  the pod CA, TLS 1.3, the per-request `sni_hostname`). A failed handshake raises
  `ConnectError` around the `ssl` error, so `upstream_error.describe` still finds it.
- read: a read that has to wait for data waits at most its `timeout`, counted from that
  read's start (`ReadTimeout`), as anyio's `fail_after` around each read did. One timer
  per connection carries the deadline: a read only moves the deadline, and a timer that
  fires before the current deadline re-arms itself for it. The end of the stream reads
  `b""`; a connection lost with an error raises `ReadError` around it (a TLS alert from
  the pod included). One difference from anyio's path, in the loop's SSL layer
  (`_do_read__copied` in CPython 3.12's `asyncio/sslproto.py` and uvloop 0.23.0's
  `sslproto.pyx`, whose `try` catches only the SSL "again" errors): when one pass of
  that layer decrypts event records and then meets a fatal TLS alert (records that
  arrived together, as after a loop stall), the alert's `SSLError` escapes before the
  events are delivered, so they never reach the reader; the connection is lost with
  that error and the read raises `ReadError`. anyio delivered those events first and
  raised on the next read. A pod's TLS layer sends a fatal alert only in reply to a bad
  record from the gateway, which sends nothing mid-response. If it happens mid-stream,
  the client gets no more of the engine's events than on anyio's path (fewer, if those
  records completed one), then `upstream_lost` and `[DONE]`, and is billed for the
  events received. That is never more tokens, and never more cost while a model's
  `cached_input_per_mtok` equals its `input_per_mtok` (true of both priced models in
  `config/models.yaml` today), because a stream that loses the final usage chunk is
  billed with no cached tokens. If it happens before the gateway reads the first event,
  the attempt fails like any read error there, and nothing is billed for it: the
  request is retried once on another replica, if the model has one not yet tried, or
  else answered 502 `upstream_lost` with nothing billed. anyio's path would have
  delivered those events first: part of an answer and then `upstream_lost`, or the
  whole answer if they held `[DONE]`. So the client may get a 502 and no bill where
  anyio's path gave part or all of an answer (with one replica, as `max_replicas: 1` in
  `config/serving.yaml` gives both served models today), or a whole answer from another
  replica, billed once, where anyio's path gave part or all of the first replica's.
- write: `WriteTimeout` when the transport stays full for `timeout`; `WriteError` once
  the connection is lost.
- close: as anyio's close of a TLS stream that is not "standard compatible", which is
  how httpcore opens them: no TLS close_notify; the TCP half-close, the close, one loop
  turn, then the abort.
- `get_extra_info`: `socket` (the TCP socket: min_rtt, the local port, the dead-peer
  options), `ssl_object` (httpcore's ALPN check), `client_addr`, `server_addr` and
  `is_readable` (httpcore's check that the pod closed a pooled connection).
- a loop turn at least every `READ_TURN_BYTES` read: a read of data already received
  returns at once, but once the reads since the reader last gave up the loop would pass
  64 KiB, the read takes one turn first. anyio took a turn for each socket read of at
  most 64 KiB, and the stream cut relies on that bound (contracts §9 "Stream reading",
  "The cut": one turn of the loop lets the stream's writer send a burst from one network
  read). Without it, a reader could work through everything buffered (up to
  `READ_HIGH_WATER` plus one delivery) with no turn, and a client that reads could be cut
  `client_too_slow` after a loop stall. Small reads (the SSE events of a normal stream)
  take no turn while the total read since the reader last gave up the loop (a wait or
  a turn) stays within 64 KiB; when they pile up with no wait in between, as on a
  loaded loop, they take the turn too.
- reading pauses while more than `READ_HIGH_WATER` bytes wait unread, so a reader that
  stops reading leaves the rest in the kernel instead of the gateway's memory. The pause
  is the TCP transport's, under TLS, never the TLS transport's: uvloop's SSL protocol,
  on a TCP end with no close_notify (a pod that dies, or closes as httpcore does), drops
  what it holds and has not delivered, so with the TLS transport paused the bytes
  received before the end would be lost (anyio's TLS layer delivered them). With the TCP
  transport paused, the TLS layer delivers all it holds, and the end stays in the kernel
  behind the bytes still unread.

HTTP/1.1 reads from one task at a time (httpcore's connection state): one waiter.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import typing

from httpcore import (
    AsyncNetworkBackend,
    AsyncNetworkStream,
    ConnectError,
    ConnectTimeout,
    ReadError,
    ReadTimeout,
    WriteError,
    WriteTimeout,
)
from httpcore._utils import is_socket_readable

# Bytes received and not yet read above which the transport stops reading, and below
# which it starts again (httpcore reads up to 64 KiB at a time).
READ_HIGH_WATER = 256 * 1024
READ_LOW_WATER = READ_HIGH_WATER // 2
# The most bytes a reader takes from the buffer between two turns of the loop (anyio's
# socket read size, with a turn per read; see the module docstring).
READ_TURN_BYTES = 64 * 1024


class _Conn(asyncio.Protocol):
    """One connection's received bytes, its end, and the waits on it."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.transport: asyncio.Transport | None = None  # TCP, then the TLS one
        self.raw: asyncio.Transport | None = None  # TCP: the one reading pauses
        self.tls = False
        self.chunks: list[bytes] = []
        self.size = 0
        self.eof = False
        self.lost = False
        self.error: BaseException | None = None
        self.reading_paused = False
        self.taken_since_turn = 0  # bytes read since the reader last gave up the loop
        self.writing_paused = False
        self.waiter: asyncio.Future[None] | None = None  # the read waiting for data
        self.deadline: float | None = None  # when that read times out (loop time)
        self.drain: asyncio.Future[None] | None = None  # the write waiting for room
        self.timer: asyncio.TimerHandle | None = None
        self.timer_at = 0.0

    # -------------------------------------------------------------- the protocol

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = typing.cast(asyncio.Transport, transport)
        if self.raw is None:  # the first: TCP (the TLS layer's comes after the handshake)
            self.raw = self.transport

    def data_received(self, data: bytes) -> None:
        self.chunks.append(data)
        self.size += len(data)
        if self.size > READ_HIGH_WATER and not self.reading_paused and self.raw:
            self.reading_paused = True
            self.raw.pause_reading()
        self._wake()

    def eof_received(self) -> bool:
        self.eof = True
        self._wake()
        # Plain TCP: keep the write side open, as anyio does. Over TLS the transport
        # closes itself (and asyncio warns if asked to keep it open).
        return not self.tls

    def connection_lost(self, exc: Exception | None) -> None:
        self.lost = True
        if exc is not None and self.error is None:
            self.error = exc
        self._wake()
        self._room()
        self.cancel_timer()

    def pause_writing(self) -> None:
        self.writing_paused = True

    def resume_writing(self) -> None:
        self.writing_paused = False
        self._room()

    # -------------------------------------------------------------- the waits

    def _wake(self) -> None:
        w = self.waiter
        if w is not None and not w.done():
            w.set_result(None)

    def _room(self) -> None:
        d = self.drain
        if d is not None and not d.done():
            d.set_result(None)

    def wait_data(self, timeout: float | None) -> asyncio.Future[None]:
        """The future a read awaits; it fails with TimeoutError at `timeout` from now."""
        fut: asyncio.Future[None] = self.loop.create_future()
        self.waiter = fut
        if timeout is None:
            self.deadline = None
        else:
            deadline = self.deadline = self.loop.time() + timeout
            if self.timer is None or self.timer_at > deadline:
                self.cancel_timer()
                self._arm(deadline)
        return fut

    def _arm(self, when: float) -> None:
        self.timer_at = when
        self.timer = self.loop.call_at(when, self._on_timer)

    def cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _on_timer(self) -> None:
        self.timer = None
        w, deadline = self.waiter, self.deadline
        if w is None or w.done() or deadline is None:
            return  # no read is waiting: nothing to time out
        if self.timer_at >= deadline:
            w.set_exception(TimeoutError())
        else:
            self._arm(deadline)  # armed by an earlier read: wait for this read's deadline

    def take(self, max_bytes: int) -> bytes:
        chunks = self.chunks
        if self.size <= max_bytes:
            data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
            chunks.clear()
            self.size = 0
        else:
            # Only the chunks the read needs (the rest stay as they are).
            parts: list[bytes] = []
            need = max_bytes
            while need:
                first = chunks[0]
                if len(first) <= need:
                    parts.append(first)
                    del chunks[0]
                    need -= len(first)
                else:
                    parts.append(first[:need])
                    chunks[0] = first[need:]
                    need = 0
            data = parts[0] if len(parts) == 1 else b"".join(parts)
            self.size -= max_bytes
        if self.reading_paused and self.size <= READ_LOW_WATER and not self.lost:
            self.reading_paused = False
            if self.raw is not None:
                self.raw.resume_reading()
        return data


class LoopStream(AsyncNetworkStream):
    """One upstream connection, as httpcore reads and writes it."""

    def __init__(self, conn: _Conn, raw: asyncio.Transport) -> None:
        self._conn = conn
        self._raw = raw  # the TCP transport, under TLS once it started

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        c = self._conn
        if not c.size:
            if c.lost or c.eof:
                return self._ended()
            fut = c.wait_data(timeout)
            try:
                await fut
            except TimeoutError as exc:
                raise ReadTimeout(exc) from exc
            finally:
                c.waiter = None
                c.deadline = None
                c.taken_since_turn = 0
            if not c.size:
                return self._ended()
        elif c.taken_since_turn and c.taken_since_turn + min(c.size, max_bytes) > READ_TURN_BYTES:
            await asyncio.sleep(0)  # the turn anyio took per socket read (module docstring)
            c.taken_since_turn = 0
        data = c.take(max_bytes)
        c.taken_since_turn += len(data)
        return data

    def _ended(self) -> bytes:
        error = self._conn.error
        if error is not None:
            raise ReadError(error) from error
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        if not buffer:
            return
        c = self._conn
        t = c.transport
        if t is None or c.lost or t.is_closing():
            raise WriteError(c.error or ConnectionError("the connection is closed"))
        try:
            t.write(buffer)
        except (OSError, RuntimeError) as exc:
            raise WriteError(exc) from exc
        if not c.writing_paused:
            return
        fut: asyncio.Future[None] = c.loop.create_future()
        c.drain = fut
        try:
            async with asyncio.timeout(timeout):
                await fut
        except TimeoutError as exc:
            raise WriteTimeout(exc) from exc
        finally:
            c.drain = None
        if c.lost:
            raise WriteError(c.error or ConnectionError("the connection was lost"))

    async def aclose(self) -> None:
        self._conn.cancel_timer()
        raw = self._raw
        if raw.is_closing():
            return
        with contextlib.suppress(OSError, RuntimeError):
            raw.write_eof()
        raw.close()
        await asyncio.sleep(0)
        raw.abort()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore's interface)
    ) -> AsyncNetworkStream:
        c = self._conn
        # The connect timeout governs; asyncio's own handshake limit (60 s by default)
        # is set past it.
        cap = None if timeout is None else timeout + 1.0
        try:
            async with asyncio.timeout(timeout):
                tls = await c.loop.start_tls(
                    self._raw,
                    c,
                    ssl_context,
                    server_hostname=server_hostname,
                    ssl_handshake_timeout=cap,
                )
        except TimeoutError as exc:
            await self.aclose()
            raise ConnectTimeout(exc) from exc
        except OSError as exc:  # ssl.SSLError included; a reset during the handshake
            await self.aclose()
            raise ConnectError(exc) from exc
        except BaseException:
            await self.aclose()
            raise
        if tls is None:  # typeshed allows it; a client-side start_tls never returns None
            await self.aclose()
            raise ConnectError(ConnectionError("the TLS handshake gave no transport"))
        c.transport = typing.cast(asyncio.Transport, tls)
        c.tls = True
        return self

    def get_extra_info(self, info: str) -> typing.Any:
        c, raw = self._conn, self._raw
        if info == "socket":
            return raw.get_extra_info("socket")
        if info == "ssl_object":
            return c.transport.get_extra_info("ssl_object") if c.tls and c.transport else None
        if info == "client_addr":
            return raw.get_extra_info("sockname")
        if info == "server_addr":
            return raw.get_extra_info("peername")
        if info == "is_readable":
            # httpcore asks this of an idle pooled connection: anything received, the
            # pod's close seen by the loop, or bytes still in the kernel all mean it
            # cannot take a new request.
            if c.size or c.eof or c.lost:
                return True
            return is_socket_readable(raw.get_extra_info("socket"))
        return None


class LoopBackend(AsyncNetworkBackend):
    """httpcore's network backend on the running asyncio (or uvloop) event loop."""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore's interface)
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        conn = _Conn(loop)
        local = None if local_address is None else (local_address, 0)
        try:
            async with asyncio.timeout(timeout):
                raw, _ = await loop.create_connection(lambda: conn, host, port, local_addr=local)
        except TimeoutError as exc:
            raise ConnectTimeout(exc) from exc
        except OSError as exc:
            raise ConnectError(exc) from exc
        try:
            sock = raw.get_extra_info("socket")
            for option in socket_options or ():
                sock.setsockopt(*option)
        except OSError as exc:
            raw.abort()
            raise ConnectError(exc) from exc
        return LoopStream(conn, raw)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


__all__ = ["READ_HIGH_WATER", "READ_LOW_WATER", "READ_TURN_BYTES", "LoopBackend", "LoopStream"]
