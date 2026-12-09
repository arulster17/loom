"""Dispatch to a replica, stream back, settle exactly once (docs/phase1-contracts.md §6
steps 2-3, §8 steps 5-6, §9, §11, §12; docs/phase1-runpod-plan.md §8).

After a successful reserve every path ends in exactly one `settle` call, which releases
the reservation, charges the engine-reported tokens and appends the usage event:

- complete: the engine's final usage, status `ok`;
- any other end of a stream (client gone, client too slow, pod lost, the request
  timeout, shutdown): the usage of the events received from the engine (the engine's
  final usage if it arrived, else the prompt plus each choice's last running count,
  `sse.UsageTracker`), whether or not they reached the client, status `aborted`. The
  upstream is read independently of the client (`StreamResponse`), so a client that
  stops reading cannot make the engine run ahead of what is billed;
- engine 4xx, or no replica answered: nothing billed, status `error`.

A failure before the first byte reaches the client (connect error, TLS failure, 5xx,
stream closed before its first event) is retried once on another replica of the model.

Once a stream's `[DONE]` has been read, the engine's request is finished: the rest of the
upstream body (the HTTP/1.1 end of body) is read in the background, bounded, so the pod
connection goes back to the pool (`_drain`). Every other end of a stream closes the
upstream at once, which aborts the engine's request.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import math
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
from redis.exceptions import RedisError
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from loom_gateway.metrics import GatewayMetrics
from loom_gateway.request_body import Prepared
from loom_gateway.routing import Router
from loom_gateway.settings import GatewaySettings
from loom_gateway.spool import SettleSpool
from loom_gateway.sse import (
    DONE_EVENT,
    ChunkRewriter,
    Processed,
    SSEPayloads,
    UsageTracker,
    client_usage,
    sse_payloads,
    token_counts,
)
from loom_gateway.upstream_error import describe, plain
from loom_gateway.upstream_timing import (
    FirstByteStream,
    UpstreamTiming,
    connect_trace,
    local_port,
    min_rtt_s,
)
from loom_platform import errors
from loom_platform.auth import AuthRecord
from loom_platform.errors import ApiError
from loom_platform.limiter import Limiter
from loom_platform.pool import PoolState, Replica
from loom_platform.pricing import TOKENS_PER_MTOK, Price, cost_micros
from loom_platform.usage import UsageEvent, UsageStatus

log = logging.getLogger("loom_gateway.request")

PATHS = {"chat": "/v1/chat/completions", "completions": "/v1/completions"}
_PASS_THROUGH = (400, 413, 422)  # engine statuses that are the client's fault
_BACKGROUND: set[asyncio.Task[Any]] = set()
# How long shutdown waits for the settles it started (each retries Redis briefly).
SHUTDOWN_SETTLE_S = 5.0
# The trailing writes of a stream that ended early (backlog, error chunk, [DONE]).
STREAM_FLUSH_S = 5.0
# After a stream's [DONE]: how long, and how many bytes, the gateway reads the rest of the
# upstream body (normally just the chunked terminator, sent right after [DONE]) before it
# gives up and closes the connection instead of returning it to the pool. Read at call time.
STREAM_DRAIN_S = 1.0
STREAM_DRAIN_BYTES = 65536


async def shielded[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run `coro` to completion even if the caller is cancelled (client gone, shutdown)."""
    task = asyncio.ensure_future(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return await asyncio.shield(task)


async def wait_background(timeout_s: float) -> int:
    """Wait for shielded work (settles) still running; returns how many did not finish.
    Shutdown calls it before closing Redis, so no settle is cut off by the close."""
    pending = {t for t in _BACKGROUND if not t.done()}
    if not pending:
        return 0
    _, still = await asyncio.wait(pending, timeout=timeout_s)
    return len(still)


def cost_headers(cost: int) -> dict[str, str]:
    return {
        "X-Loom-Cost-Micros": str(cost),
        "X-Loom-Cost-USD": f"{cost // 1_000_000}.{cost % 1_000_000:06d}",
    }


@dataclass
class RequestCtx:
    request_id: uuid.UUID
    received_at: dt.datetime
    t0: float  # perf_counter at receipt
    record: AuthRecord
    price: Price
    prep: Prepared
    pool: PoolState
    headers: dict[str, str]
    settled: bool = False
    cost: int = 0
    status: str = ""
    t_dispatch: float | None = None
    # Dispatch state, so a timeout can release what an interrupted attempt held.
    held: Replica | None = None
    upstream: httpx.Response | None = None
    fitted: bool = False  # an omitted max_tokens was fitted to the prompt (once)
    # The request deadline's timer, so it can be switched off once the engine's answer is
    # in hand and only the settle remains (`_complete`).
    deadline: asyncio.Timeout | None = None
    # Upstream timing (the request log line): the latest `_send` attempt, which is the one
    # whose response was used (failed attempts come first, a context-fit resend last), and
    # every attempt, the context fit's `/tokenize` included, for the connects they made.
    timing: UpstreamTiming | None = None
    attempts: list[UpstreamTiming] = field(default_factory=list)

    @property
    def model_id(self) -> str:
        return self.prep.model_id

    @property
    def path(self) -> str:
        return PATHS[self.prep.endpoint]


def _engine_error(status: int, body: bytes) -> ApiError:
    """An engine 4xx as the client's 400, keeping the engine's message."""
    message, param = f"The model server rejected the request ({status}).", None
    try:
        err = json.loads(body).get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or message)
            param = err.get("param") if isinstance(err.get("param"), str) else None
        elif isinstance(err, str):
            message = err
    except (ValueError, AttributeError):
        pass
    low = message.lower()
    code = (
        "context_length_exceeded"
        if "context length" in low or "maximum context" in low
        else "invalid_request"
    )
    return errors.invalid_request(message, param, code)


class Proxy:
    def __init__(
        self,
        settings: GatewaySettings,
        limiter: Limiter,
        router: Router,
        client: httpx.AsyncClient,
        metrics: GatewayMetrics,
        spool: SettleSpool | None = None,
    ) -> None:
        self.settings = settings
        self.limiter = limiter
        self.router = router
        self.client = client
        self.metrics = metrics
        self.spool = spool
        # Open streams, so shutdown can cut and settle them (abort_streams).
        self.live: set[StreamResponse] = set()
        self.shutting_down = False
        # Upstream bodies read to their end after a stream's [DONE] (`_drain`), each with
        # the upstream it owns.
        self.drains: dict[asyncio.Task[None], httpx.Response] = {}
        self._drains_closed = False

    def start_drain(
        self,
        upstream: httpx.Response,
        body: AsyncIterator[bytes],
        payloads: AsyncIterator[bytes],
        *,
        model: str,
        request_id: str,
        replica_id: str,
    ) -> asyncio.Task[None] | None:
        """Read the rest of a finished stream's upstream body in the background (`_drain`).
        None once `close_drains` has run: the caller then closes the upstream itself."""
        if self._drains_closed:
            return None
        task = asyncio.create_task(
            _drain(
                self.metrics,
                upstream,
                body,
                payloads,
                model=model,
                request_id=request_id,
                replica_id=replica_id,
            )
        )
        self.drains[task] = upstream
        task.add_done_callback(lambda t: self.drains.pop(t, None))
        return task

    async def close_drains(self) -> None:
        """Gateway stop, before the upstream client closes: cancel the drains still
        running (each closes its connection) and start no more.

        A task cancelled before its first step never enters its coroutine, so its
        `finally` (the close, the count, the log line) would not run: one yield first
        lets every drain already created start, and the upstreams of drains that ended
        cancelled are closed here too (closing a closed response does nothing)."""
        self._drains_closed = True
        if not self.drains:
            return
        await asyncio.sleep(0)
        running = list(self.drains.items())
        for task, _ in running:
            task.cancel()
        await asyncio.gather(*(task for task, _ in running), return_exceptions=True)
        for task, upstream in running:
            if task.cancelled():
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(STREAM_DRAIN_S):
                        await upstream.aclose()

    async def abort_streams(self, timeout_s: float = SHUTDOWN_SETTLE_S) -> int:
        """Shutdown: cut every open stream (error chunk and [DONE] to the client, the
        tokens received billed as `aborted`, reservation released) and wait for them to
        finish. Streams that start afterwards are cut at once. Returns how many were cut."""
        self.shutting_down = True
        streams = list(self.live)
        for st in streams:
            st.abort()
        deadline = time.perf_counter() + timeout_s
        while self.live and time.perf_counter() < deadline:
            if all(not st.started for st in self.live):
                break
            await asyncio.sleep(0.02)
        # Never started (the response was created but not sent): settle it here.
        for st in [st for st in self.live if not st.started]:
            with contextlib.suppress(Exception):
                await shielded(st._finish())
        return len(streams)

    # ------------------------------------------------------------ settle

    async def settle(
        self,
        ctx: RequestCtx,
        usage: dict[str, Any] | None,
        status: UsageStatus,
        ttft_s: float | None,
        *,
        estimated: bool = False,
    ) -> int:
        """Charge the request once (later calls return the first result). `estimated`:
        `usage` is the gateway's estimate for a request cut at the timeout."""
        if ctx.settled:
            return ctx.cost
        ctx.settled = True
        ctx.status = status
        m = ctx.model_id
        prompt, completion, cached = token_counts(usage)
        if estimated:
            self.metrics.usage_estimated.labels(m).inc()
        elif usage is None and status != "error":
            self.metrics.usage_missing.labels(m).inc()
        cost = cost_micros(ctx.price, prompt, completion, cached)
        ctx.cost = cost
        if cost > ctx.prep.max_cost_micros:
            self.metrics.reservation_excess.labels(m).inc()
            log.warning(
                "cost above reservation",
                extra={
                    "fields": {
                        "request_id": str(ctx.request_id),
                        "cost_micros": cost,
                        "max_cost_micros": ctx.prep.max_cost_micros,
                    }
                },
            )
        now = time.perf_counter()
        event = UsageEvent(
            id=ctx.request_id,
            org_id=ctx.record.org_id,
            api_key_id=ctx.record.key_id,
            model_id=m,
            price_version=ctx.price.version,
            cloud=self.settings.cloud,
            region=self.settings.region or None,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cached_prompt_tokens=cached,
            latency_ms=int((now - ctx.t0) * 1000),
            ttft_ms=None if ttft_s is None else int(ttft_s * 1000),
            status=status,
            cost_micros=cost,
            created_at=ctx.received_at,
        )
        for attempt in range(3):
            try:
                await self.limiter.settle(event)
                break
            except (RedisError, OSError) as e:
                if attempt == 2:
                    await self._spool(event, e)
                else:
                    await asyncio.sleep(0.05 * 2**attempt)
        self.metrics.overhead.labels("settle").observe(time.perf_counter() - now)
        self.metrics.inflight.labels(m).dec()
        self.metrics.tokens.labels(m, "prompt").inc(prompt)
        self.metrics.tokens.labels(m, "completion").inc(completion)
        self.metrics.tokens.labels(m, "cached_prompt").inc(cached)
        self.metrics.cost.labels(m).inc(cost)
        self.metrics.duration.labels(ctx.prep.endpoint, m).observe(time.perf_counter() - ctx.t0)
        try:  # observability only: never fails a settle that has been recorded
            upstream = self._upstream_fields(ctx, ttft_s)
        except Exception:
            # The fields are then absent from the line (contracts §9 "Network timing").
            log.exception(
                "upstream timing fields failed",
                extra={"fields": {"request_id": str(ctx.request_id)}},
            )
            upstream = {}
        log.info(
            "request",
            extra={
                "fields": {
                    "request_id": str(ctx.request_id),
                    "org_id": str(ctx.record.org_id),
                    "api_key_id": str(ctx.record.key_id),
                    "endpoint": ctx.prep.endpoint,
                    "model": m,
                    "stream": ctx.prep.stream,
                    "status": status,
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "cached_prompt_tokens": cached,
                    "cost_micros": cost,
                    "max_cost_micros": ctx.prep.max_cost_micros,
                    "latency_ms": event.latency_ms,
                    "ttft_ms": event.ttft_ms,
                    **({"estimated": True} if estimated else {}),
                    **upstream,
                }
            },
        )
        return cost

    def _upstream_fields(self, ctx: RequestCtx, ttft_s: float | None) -> dict[str, Any]:
        """The request log line's upstream timing (contracts §9 "Network timing"), once the
        request was dispatched; and the phase histogram. Milliseconds as floats to the µs:
        C11-sized differences need it. A value not known is null. Measurements only."""
        t = ctx.timing
        if ctx.t_dispatch is None or t is None:
            return {}

        def ms(end: float | None, start: float | None) -> float | None:
            if end is None or start is None:
                return None
            return round((end - start) * 1000, 3)

        phases = {
            "wait": (t.wire_at, t.sent_at),
            "headers": (t.headers_at, t.wire_at),
            "first_byte": (t.first_byte_at, t.wire_at),
            "first_token": (t.first_token_at, t.wire_at),
        }
        stream = "true" if ctx.prep.stream else "false"
        for phase, (end, start) in phases.items():
            if end is not None and start is not None:
                self.metrics.upstream_phase.labels(ctx.model_id, stream, phase).observe(end - start)
        return {
            "pre_dispatch_ms": ms(ctx.t_dispatch, ctx.t0),
            "upstream_sent_ms": ms(t.sent_at, ctx.t0),
            **{f"upstream_{phase}_ms": ms(end, start) for phase, (end, start) in phases.items()},
            "first_token_sent_ms": None if ttft_s is None else round(ttft_s * 1000, 3),
            "upstream_connect_ms": None if t.connect_s is None else round(t.connect_s * 1000, 3),
            "upstream_new_connection": t.connects > 0,
            "upstream_connects": sum(a.connects for a in ctx.attempts),
            "upstream_min_rtt_us": None if t.min_rtt_s is None else round(t.min_rtt_s * 1e6),
            "upstream_local_port": t.local_port,
        }

    async def _spool(self, event: UsageEvent, error: Exception) -> None:
        """Redis refused the settle: keep it on disk for replay (loom_gateway.spool)."""
        fields = {"request_id": str(event.id), "error": repr(error)}
        if self.spool is not None:
            try:
                await self.spool.append(event)
                log.error("settle spooled: Redis unavailable", extra={"fields": fields})
                return
            except OSError as e:
                fields["spool_error"] = repr(e)
        self.metrics.settle_failures.inc()
        log.error("settle failed: usage not recorded", extra={"fields": fields})

    # ------------------------------------------------------------ upstream

    async def _send(self, ctx: RequestCtx, replica: Replica, *, stream: bool) -> httpx.Response:
        if ctx.t_dispatch is None:
            ctx.t_dispatch = time.perf_counter()
            self.metrics.overhead.labels("pre_dispatch").observe(ctx.t_dispatch - ctx.t0)
        timing = ctx.timing = UpstreamTiming(sent_at=time.perf_counter())
        ctx.attempts.append(timing)
        request = self.client.build_request(
            "POST",
            replica.url.rstrip("/") + ctx.path,
            content=ctx.prep.upstream_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
                "X-Loom-Pod-Token": replica.token,
                "X-Loom-Request-Id": str(ctx.request_id),
            },
            extensions=self._upstream_extensions(ctx, replica, timing),
        )
        resp = await self.client.send(request, stream=True)
        timing.headers_at = time.perf_counter()
        if isinstance(resp.stream, httpx.AsyncByteStream):  # always, on an async client
            resp.stream = FirstByteStream(resp.stream, timing)
        # Before the body: a response with `connection: close` (the pod proxy's own 502,
        # 503 and 403) closes its connection once the body is read.
        rtt = timing.min_rtt_s = min_rtt_s(resp)
        timing.local_port = local_port(resp)
        if rtt is not None:
            self.metrics.upstream_rtt.labels(ctx.model_id, replica.id).observe(rtt)
        if not stream:
            try:  # what httpx's send(stream=False) does
                await resp.aread()
            except BaseException:
                await resp.aclose()
                raise
        return resp

    def _upstream_extensions(
        self, ctx: RequestCtx, replica: Replica, timing: UpstreamTiming
    ) -> dict[str, Any]:
        """Per upstream request: the server name to check, and the trace that times a
        new connection's TCP connect and TLS handshake and stamps `timing`
        (loom_gateway.upstream_timing)."""
        return {
            "sni_hostname": replica.server_name,
            "trace": connect_trace(self.metrics, ctx.model_id, replica.id, timing=timing),
        }

    async def _send_fitting(
        self, ctx: RequestCtx, replica: Replica, *, stream: bool
    ) -> httpx.Response:
        """`_send`, plus: a chat request whose max_tokens the gateway filled in (the cap)
        that the engine refuses for the context (prompt + cap > context) is resent once
        with max_tokens = context - prompt tokens, counted by the engine's `/tokenize`.
        OpenAI fills an omitted max_tokens up to the context, so a long prompt must not
        fail; the reservation (made for the cap) still bounds the cost."""
        resp = await self._send(ctx, replica, stream=stream)
        if resp.status_code != 400 or not ctx.prep.default_max_tokens or ctx.fitted:
            return resp
        body = await resp.aread()
        if _engine_error(400, body).code != "context_length_exceeded":
            return resp
        ctx.fitted = True
        fitted = await self._fitted_max_tokens(ctx, replica)
        if fitted is None:
            return resp
        await resp.aclose()
        ctx.prep = ctx.prep.with_max_tokens(fitted)
        self.metrics.max_tokens_fitted.labels(ctx.model_id).inc()
        return await self._send(ctx, replica, stream=stream)

    async def _fitted_max_tokens(self, ctx: RequestCtx, replica: Replica) -> int | None:
        """min(current max_tokens, context - prompt tokens), or None if the prompt alone
        fills the context or the count is unavailable (the engine's 400 then stands)."""
        sent = json.loads(ctx.prep.upstream_body)
        timing = UpstreamTiming(sent_at=time.perf_counter())  # its connects count for ctx
        ctx.attempts.append(timing)
        keep = (
            "model",
            "messages",
            "tools",
            "add_generation_prompt",
            "continue_final_message",
            "chat_template_kwargs",
            "documents",
        )
        req = self.client.build_request(
            "POST",
            replica.url.rstrip("/") + "/tokenize",
            json={k: sent[k] for k in keep if k in sent},
            headers={"X-Loom-Pod-Token": replica.token, "Accept": "application/json"},
            extensions=self._upstream_extensions(ctx, replica, timing),
        )
        try:
            r = await self.client.send(req)
            data = r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        count = data.get("count") if isinstance(data, dict) else None
        context = data.get("max_model_len") if isinstance(data, dict) else None
        if not isinstance(count, int) or count < 0:
            return None
        limit = ctx.prep.max_context
        if isinstance(context, int) and context > 0:
            limit = min(limit, context)
        fitted = min(ctx.prep.max_tokens, limit - count)
        return fitted if fitted >= 1 else None

    def _release(self, ctx: RequestCtx, replica: Replica, *, failed: bool = False) -> None:
        ctx.held = None
        self.router.release(replica, failed=failed)

    def _failed(self, ctx: RequestCtx, replica: Replica, why: str | BaseException) -> None:
        """One failed attempt: the replica released as failed, counted and logged.
        `why` is the exception the attempt raised, or the gateway's own word for a
        failure that is none (`status 502`, `bad JSON`, `timeout`). The line keeps
        `error` (the class name, or that word) and adds the reason, its TLS class and
        whether it is a trust failure (`loom_gateway.upstream_error`)."""
        self._release(ctx, replica, failed=True)
        self.metrics.upstream_failures.labels(ctx.model_id, replica.id).inc()
        failure = plain(why) if isinstance(why, str) else describe(why, secrets=(replica.token,))
        log.warning(
            "upstream attempt failed",
            extra={
                "fields": {
                    "request_id": str(ctx.request_id),
                    "model": ctx.model_id,
                    "replica": replica.id,
                    **failure.fields(),
                    "probe": False,
                }
            },
        )

    def _next_replica(self, ctx: RequestCtx, tried: set[str]) -> Replica | None:
        if len(tried) >= 2:
            return None
        replica = self.router.pick(ctx.pool, tried)
        if replica is None:
            return None
        if tried:
            self.metrics.upstream_retries.labels(ctx.model_id).inc()
        tried.add(replica.id)
        self.router.acquire(replica)
        ctx.held = replica
        return replica

    async def _fail_request(self, ctx: RequestCtx, error: ApiError) -> Response:
        await shielded(self.settle(ctx, None, "error", None))
        return error_response(error, ctx.headers)

    async def complete(self, ctx: RequestCtx) -> Response:
        """A non-streaming request."""
        return await self._within_deadline(ctx, self._complete(ctx))

    async def stream(self, ctx: RequestCtx) -> Response:
        """A streaming request: commit to a replica once its first event arrives."""
        return await self._within_deadline(ctx, self._stream(ctx))

    async def _within_deadline(
        self, ctx: RequestCtx, attempts: Coroutine[Any, Any, Response]
    ) -> Response:
        """Run the attempts within LOOM_REQUEST_TIMEOUT_S of receipt, so the request
        settles well inside its reservation's TTL whatever the replicas do."""
        timeout = self.settings.request_timeout_s
        remaining = ctx.t0 + timeout - time.perf_counter()
        lost = ApiError(
            502,
            "server_error",
            "upstream_lost",
            f"The model server did not respond within {timeout} s.",
        )
        if remaining <= 0:
            # The deadline passed before any dispatch (a slow body): bill nothing.
            attempts.close()
            return await self._fail_request(ctx, lost)
        try:
            async with asyncio.timeout(remaining) as deadline:
                ctx.deadline = deadline
                return await attempts
        except TimeoutError:
            if ctx.upstream is not None:
                with contextlib.suppress(Exception):
                    await ctx.upstream.aclose()
            if ctx.held is not None:
                self._failed(ctx, ctx.held, "timeout")
                if not ctx.prep.stream and ctx.t_dispatch is not None:
                    # A non-streaming engine call reports usage only in its final body,
                    # so the tokens generated before the cut are estimated (contracts §6).
                    estimate = self._timeout_estimate(ctx)
                    await shielded(
                        self.settle(ctx, estimate, "aborted", None, estimated=estimate is not None)
                    )
                    if estimate is None:  # estimating is off: nothing billed
                        return error_response(lost, ctx.headers)
                    return error_response(lost, {**ctx.headers, **cost_headers(ctx.cost)})
            return await self._fail_request(ctx, lost)

    def _timeout_estimate(self, ctx: RequestCtx) -> dict[str, int] | None:
        """Usage to bill a non-streaming request cut at the timeout: completion tokens
        = sequences x min(max_tokens, floor(t x rate)) for the t seconds since the first
        dispatch, prompt tokens = prompts x min(prompt bound, ceil(body bytes / 4)).
        None when LOOM_TIMEOUT_BILL_TOKENS_PER_S is 0."""
        rate = self.settings.timeout_bill_tokens_per_s
        if rate <= 0 or ctx.t_dispatch is None:
            return None
        prep = ctx.prep
        t = time.perf_counter() - ctx.t_dispatch
        completion = prep.sequences * min(prep.max_tokens, math.floor(t * rate))
        prompt = prep.prompts * min(prep.prompt_upper, math.ceil(prep.body_bytes / 4))
        # Clamp to the reservation (a body above about 4 x the context could exceed it):
        # fewer prompt tokens first, then fewer completion tokens, so the usage event's
        # cost (which must match its tokens) is the largest one not above max_cost_micros.
        price = ctx.price
        budget = prep.max_cost_micros * TOKENS_PER_MTOK
        if prompt * price.input_per_mtok + completion * price.output_per_mtok > budget:
            if completion * price.output_per_mtok > budget:
                prompt, completion = 0, budget // price.output_per_mtok
            else:
                prompt = (budget - completion * price.output_per_mtok) // price.input_per_mtok
        return {"prompt_tokens": prompt, "completion_tokens": completion}

    async def _complete(self, ctx: RequestCtx) -> Response:
        tried: set[str] = set()
        while (replica := self._next_replica(ctx, tried)) is not None:
            try:
                resp = await self._send_fitting(ctx, replica, stream=False)
            except httpx.HTTPError as e:
                self._failed(ctx, replica, e)
                continue
            if resp.status_code in _PASS_THROUGH:
                self._release(ctx, replica)
                return await self._fail_request(ctx, _engine_error(resp.status_code, resp.content))
            if resp.status_code != 200:
                self._failed(ctx, replica, f"status {resp.status_code}")
                continue
            try:
                body = resp.json()
                if not isinstance(body, dict):
                    raise ValueError("not an object")
            except ValueError:
                self._failed(ctx, replica, "bad JSON")
                continue
            self._release(ctx, replica)
            # The engine's answer is in hand: only the settle remains, and it must not
            # be cut by the deadline (the client would get a 502 for work it is billed for).
            if ctx.deadline is not None:
                ctx.deadline.reschedule(None)
            usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
            cost = await shielded(self.settle(ctx, usage, "ok", None))
            if usage is not None:
                body["usage"] = client_usage(usage, cost)
            return Response(
                json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(),
                media_type="application/json",
                headers={**ctx.headers, **cost_headers(cost)},
            )
        return await self._fail_request(ctx, errors.upstream_lost())

    async def _stream(self, ctx: RequestCtx) -> Response:
        tried: set[str] = set()
        while (replica := self._next_replica(ctx, tried)) is not None:
            try:
                resp = ctx.upstream = await self._send_fitting(ctx, replica, stream=True)
            except httpx.HTTPError as e:
                self._failed(ctx, replica, e)
                continue
            if resp.status_code != 200:
                try:
                    body = await resp.aread()
                except httpx.HTTPError:
                    body = b""
                await resp.aclose()
                if resp.status_code in _PASS_THROUGH:
                    self._release(ctx, replica)
                    return await self._fail_request(ctx, _engine_error(resp.status_code, body))
                self._failed(ctx, replica, f"status {resp.status_code}")
                continue
            # The body's bytes and the events parsed from them: the drain after [DONE]
            # reads the rest of `raw_body` past the parser.
            raw_body = resp.aiter_bytes()
            payloads = sse_payloads(raw_body)
            try:
                first = await anext(payloads)
            except (httpx.HTTPError, StopAsyncIteration) as e:
                await resp.aclose()
                self._failed(ctx, replica, e)
                continue
            first_at = time.perf_counter()
            # The stream response owns the replica and the upstream from here.
            ctx.held = ctx.upstream = None
            return StreamResponse(
                self, ctx, replica, resp, payloads, first, raw_body=raw_body, first_at=first_at
            )
        return await self._fail_request(ctx, errors.upstream_lost())


def error_response(error: ApiError, headers: dict[str, str]) -> Response:
    return Response(
        json.dumps(error.body(), separators=(",", ":")).encode(),
        status_code=error.status,
        media_type="application/json",
        headers={**headers, **error.headers},
    )


class StreamResponse(Response):
    """SSE pass-through billed for what the engine sent (contracts §9 "Stream reading").

    `_read` takes the engine's events as fast as they come (every event of one network
    read in one pass), records each one's usage (`received`, what is billed) and queues
    it; a writer (`_pump`) hands the queue to the client. The writer is a task started
    eagerly by the reader when it queues an event and no writer is running: its sends
    run at once, in the reader's turn of the event loop, for as long as they do not have
    to wait, and it ends when the queue is empty. A send that has to wait (uvicorn waits
    for the transport to drain before it writes) suspends only the writer, and the reader
    goes on. A client that stops reading therefore never slows the reader: once the
    queue would hold more than LOOM_STREAM_BACKLOG_BYTES while the engine is still
    sending, the stream is cut (`client_too_slow`), which closes the upstream and so
    stops the engine. A send cancelled while waiting wrote nothing: the writer drops an
    event from the queue only once its send has returned, and the trailing writes resend
    it. It notices a client disconnect while waiting (uvicorn's `send` silently drops
    data after one) and always settles.

    `raw_body` is the upstream's byte iterator that `payloads` parses. Once the reader
    has read [DONE], the rest of `raw_body` (the end of the HTTP/1.1 body) is read in the
    background (`Proxy.start_drain`), so the pod connection goes back to the pool;
    `first_at` is when `first` was read."""

    media_type = "text/event-stream"

    def __init__(
        self,
        proxy: Proxy,
        ctx: RequestCtx,
        replica: Replica,
        upstream: httpx.Response,
        payloads: AsyncIterator[bytes],
        first: bytes,
        *,
        raw_body: AsyncIterator[bytes],
        first_at: float | None = None,
    ) -> None:
        self.status_code = 200
        self.background = None
        self.proxy = proxy
        self.ctx = ctx
        self.replica = replica
        self.upstream = upstream
        self.payloads = payloads
        self.raw_body = raw_body
        self.first = first
        self.first_at = time.perf_counter() if first_at is None else first_at
        # The drain that owns the upstream once [DONE] was read; None: `_finish` closes it.
        self.drain: asyncio.Task[None] | None = None
        prep = ctx.prep
        self.rewriter = ChunkRewriter(
            include_usage=prep.client_include_usage,
            continuous_usage=prep.client_continuous_usage,
            cost_of=lambda u: cost_micros(ctx.price, *token_counts(u)),
        )
        self.raw_headers = [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-cache"),
            (b"x-accel-buffering", b"no"),
            *((k.lower().encode(), v.encode()) for k, v in ctx.headers.items()),
        ]
        self.received = UsageTracker()  # every event read from the engine: what is billed
        self.forwarded = UsageTracker()  # the events sent to the client
        # Events read and not yet sent, with their size in bytes (0 for [DONE]).
        self.backlog: deque[tuple[Processed, int]] = deque()
        self.backlog_bytes = 0
        self.received_bytes = 0  # bytes of the events read, as queued for the client
        # The writer: the client's `send` (set while the response runs), the running
        # `_pump` task if any, and the outcome of the writes: a result once [DONE] was
        # sent, the exception of a send that failed.
        self._send: Send | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._written: asyncio.Future[None] | None = None
        self.done_received = False  # the engine's [DONE] was read
        self.done_sent = False  # [DONE] is being sent to the client: the stream completed
        self.engine_error = False
        self.client_gone = False
        self.lost: str | None = None  # upstream_lost | client_too_slow | timeout | shutdown
        self.first_token_at: float | None = None
        self._abort = asyncio.Event()
        self._finished = False
        self.started = False
        # Exported at 0 from a model's first stream, so a rise is visible from the start.
        proxy.metrics.aborts.labels(ctx.model_id, "client_too_slow")
        proxy.metrics.unforwarded.labels(ctx.model_id)
        for result in ("complete", "timeout"):
            proxy.metrics.upstream_drains.labels(ctx.model_id, result)
        # Registered from creation: it owns the replica and the upstream from here on.
        proxy.live.add(self)
        if proxy.shutting_down:
            self._abort.set()

    def abort(self) -> None:
        """Cut this stream (gateway shutdown)."""
        self._abort.set()

    def _end(self, reason: str) -> None:
        """Record why the stream ended early; the first reason stands."""
        if self.lost is None:
            self.lost = reason

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        read: asyncio.Task[None] | None = None
        watch: asyncio.Task[None] | None = None
        abort: asyncio.Task[bool] | None = None
        written = self._written = asyncio.get_running_loop().create_future()
        self.started = True
        try:
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            self._send = send
            read = asyncio.create_task(self._read())
            watch = asyncio.create_task(_wait_disconnect(receive))
            abort = asyncio.create_task(self._abort.wait())
            remaining = self.ctx.t0 + self.proxy.settings.request_timeout_s - time.perf_counter()
            try:
                async with asyncio.timeout(max(remaining, 0.001)):
                    pending: set[asyncio.Future[Any]] = {read, written, watch, abort}
                    while True:
                        done, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        # The reader is done once it has read [DONE]; the writer goes on.
                        if done != {read} or read.exception() is not None:
                            break
                        if not self.done_received:
                            break
            except TimeoutError:
                self._end("timeout")
        finally:
            self._send = None  # no writer starts from here on
            write_error = (
                written.exception() if written.done() and not written.cancelled() else None
            )
            completed = (
                written.done()
                and not written.cancelled()
                and write_error is None
                and self.done_sent
            )
            if not completed:
                if watch is not None and watch.done():
                    self.client_gone = True
                elif abort is not None and abort.done():
                    self._end("shutdown")
                elif self.lost is None and not (_failed(read) or write_error is not None):
                    self.client_gone = True  # cancelled from outside
            for t in (read, watch, abort):
                if t is not None:
                    t.cancel()
            pump = self._pump_task
            if pump is not None and not completed:
                pump.cancel()  # the trailing writes resend what it had not sent
            tasks = [t for t in (read, pump, watch, abort) if t]
            results: list[Any] = list(await asyncio.gather(*tasks, return_exceptions=True))
            if write_error is not None:
                results.append(write_error)
            for r in results:
                if isinstance(r, Exception):
                    self._end("upstream_lost")
                    log.error(
                        "stream task failed",
                        exc_info=r,
                        extra={"fields": {"request_id": str(self.ctx.request_id)}},
                    )
            try:
                # Settle (for what was received) and release before any trailing write:
                # a client that stopped reading would block them.
                await shielded(self._finish())
                if not self.client_gone:
                    await self._flush(send)
            finally:
                self._drop_backlog()

    # ------------------------------------------------------------ the reader and the writer

    async def _read(self) -> None:
        """Read the engine's events until [DONE], the end of the upstream or the cut."""
        limit = self.proxy.settings.stream_backlog_bytes
        timing = self.ctx.timing
        payloads = self.payloads
        # The gateway's own parser: every event of one network read is taken in one pass.
        parser = payloads if isinstance(payloads, SSEPayloads) else None
        source = None if parser is None else parser.source()
        batch = [self.first]
        if parser is not None:
            batch += parser.take_ready()
        read_at = self.first_at
        try:
            while True:
                stamp = False  # the batch's first event was stamped when it was read
                for payload in batch:
                    if stamp:
                        read_at = time.perf_counter()
                    stamp = True
                    p = self.rewriter.process(payload)
                    if p.content and timing is not None and timing.first_token_at is None:
                        timing.first_token_at = read_at
                    self.received.add(p)
                    if p.error:
                        self.engine_error = True
                    self._queue(p)
                    if p.done:
                        self.done_received = True
                        self._start_drain()
                        self._kick()
                        return
                    self._kick()
                    if self.backlog_bytes > limit:
                        # Events read in one burst (one network read holds several) are
                        # not a slow client: let the writer take what the transport
                        # accepts (one loop turn; its send only waits once the transport
                        # is full).
                        await asyncio.sleep(0)
                    if self.backlog_bytes > limit:
                        # Never wait for room: that would let the client slow the engine's
                        # reader, and the engine would run ahead of what is billed.
                        self._end("client_too_slow")
                        self._log_cut()
                        return
                # The events of the next network read (at least one); StopAsyncIteration
                # at the end of the upstream body.
                if parser is None or source is None:
                    batch = [await anext(payloads)]
                else:
                    batch = []
                    while not batch:
                        if parser.ended:
                            raise StopAsyncIteration
                        try:
                            chunk = await anext(source)
                        except StopAsyncIteration:
                            batch = parser.end()
                            if not batch:
                                raise
                        except BaseException:
                            parser.fail()
                            raise
                        else:
                            batch = parser.feed(chunk)
                read_at = time.perf_counter()
        except (StopAsyncIteration, httpx.HTTPError):
            self._end("upstream_lost")

    def _start_drain(self) -> None:
        """[DONE] was read: the engine's request is finished, so nothing is left to abort.
        Hand the upstream to a drain that reads the rest of its body (bounded), so the
        connection goes back to the pool. Whatever happens to the client or the stream
        from here, the drain owns the upstream. If no drain starts (the gateway is
        stopping, or creating it failed), `_finish` closes the upstream as before."""
        try:
            self.drain = self.proxy.start_drain(
                self.upstream,
                self.raw_body,
                self.payloads,
                model=self.ctx.model_id,
                request_id=str(self.ctx.request_id),
                replica_id=self.replica.id,
            )
        except Exception:
            log.exception(
                "could not start the upstream drain; closing the connection",
                extra={"fields": {"request_id": str(self.ctx.request_id)}},
            )
            self.drain = None

    def _kick(self) -> None:
        """Start a writer for the queue unless one is running (or the response is over).
        It starts eagerly: its sends run now, until one has to wait or the queue is
        empty."""
        pump = self._pump_task
        if pump is not None and not pump.done():
            return
        written = self._written
        if self._send is None or written is None or written.done():
            return
        self._pump_task = asyncio.Task(
            self._pump(self._send, written), loop=written.get_loop(), eager_start=True
        )

    async def _pump(self, send: Send, written: asyncio.Future[None]) -> None:
        """Send the queued events to the client, up to and including [DONE], and end when
        the queue is empty. A send that fails ends the stream through `written` (the
        writer's outcome), never by raising."""
        try:
            while self.backlog:
                p, _ = self.backlog[0]
                if p.done:
                    # Settle before the client sees [DONE]: the usage event exists once it has.
                    self.done_sent = True
                    await shielded(self._settle())
                    await send(
                        {"type": "http.response.body", "body": DONE_EVENT, "more_body": True}
                    )
                    self._pop()
                    if not written.done():
                        written.set_result(None)
                    return
                if p.out is not None:
                    await send({"type": "http.response.body", "body": p.out, "more_body": True})
                self._sent()
        except Exception as e:
            if not written.done():
                written.set_exception(e)

    def _queue(self, p: Processed) -> None:
        size = len(p.out) if p.out is not None and not p.done else 0
        self.backlog.append((p, size))
        self.backlog_bytes += size
        self.received_bytes += size
        self.proxy.metrics.stream_backlog.inc(size)

    def _pop(self) -> Processed:
        p, size = self.backlog.popleft()
        self.backlog_bytes -= size
        self.proxy.metrics.stream_backlog.dec(size)
        return p

    def _sent(self) -> None:
        """The event at the head of the backlog reached `send`."""
        p = self._pop()
        self.forwarded.add(p)
        if p.content and self.first_token_at is None:
            self.first_token_at = time.perf_counter()

    def _drop_backlog(self) -> None:
        self.proxy.metrics.stream_backlog.dec(self.backlog_bytes)
        self.backlog.clear()
        self.backlog_bytes = 0

    def _log_cut(self) -> None:
        _, completion, _ = token_counts(self.received.usage)
        log.warning(
            "stream cut: client too slow",
            extra={
                "fields": {
                    "request_id": str(self.ctx.request_id),
                    "model": self.ctx.model_id,
                    "received_bytes": self.received_bytes,
                    "backlog_bytes": self.backlog_bytes,
                    "completion_tokens_received": completion,
                }
            },
        )

    # ------------------------------------------------------------ the end

    def _tail(self) -> bytes:
        """What follows the backlog when the stream ended early: why, then [DONE]."""
        if self.done_sent:
            return b""
        if self.lost == "shutdown":
            error = errors.server_shutdown()
        elif self.lost == "client_too_slow":
            error = errors.client_too_slow()
        else:  # upstream_lost, timeout, or a failed task
            error = errors.upstream_lost()
        return error.sse_chunk() + DONE_EVENT

    async def _flush(self, send: Send) -> None:
        """The trailing writes (the backlog, the tail, the final empty body), bounded
        together at STREAM_FLUSH_S: a client that stopped reading must not hold the
        connection for long. The request is settled before they start."""
        tail = self._tail()
        with contextlib.suppress(Exception):
            async with asyncio.timeout(STREAM_FLUSH_S):
                while self.backlog:
                    p, _ = self.backlog[0]
                    if p.done:
                        if self.done_sent:  # the writer was cut while sending it
                            await send(
                                {
                                    "type": "http.response.body",
                                    "body": DONE_EVENT,
                                    "more_body": True,
                                }
                            )
                        self._pop()
                        continue
                    if p.out is not None:
                        await send({"type": "http.response.body", "body": p.out, "more_body": True})
                    self._sent()
                if tail:
                    await send({"type": "http.response.body", "body": tail, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})

    def _status(self) -> UsageStatus:
        if self.engine_error:
            return "error"
        if self.done_sent and not self.client_gone and not self.lost:
            return "ok"
        return "aborted"

    async def _settle(self) -> int:
        ttft = None if self.first_token_at is None else self.first_token_at - self.ctx.t0
        return await self.proxy.settle(self.ctx, self.received.usage, self._status(), ttft)

    async def _finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        proxy, ctx, m = self.proxy, self.ctx, self.ctx.model_id
        try:
            if self.drain is None:
                # The engine's [DONE] was not read (or no drain could start): closing the
                # upstream makes the pod proxy close the engine connection, and the engine
                # aborts the request. After [DONE] the drain owns the upstream instead.
                with contextlib.suppress(Exception):
                    await self.upstream.aclose()
            proxy.router.release(self.replica, failed=self.lost == "upstream_lost")
            await self._settle()
        finally:
            proxy.live.discard(self)
        if self.client_gone:
            proxy.metrics.aborts.labels(m, "client_gone").inc()
        elif self.lost:
            proxy.metrics.aborts.labels(m, self.lost).inc()
        proxy.metrics.requests.labels(ctx.prep.endpoint, m, "200").inc()
        # Billed but not sent to the client by the settle. Counted here, not after the
        # trailing writes: once the client is gone uvicorn's `send` drops data silently,
        # so a send that returns then proves nothing.
        _, billed, _ = token_counts(self.received.usage)
        _, sent, _ = token_counts(self.forwarded.usage)
        if billed > sent:
            proxy.metrics.unforwarded.labels(m).inc(billed - sent)
        if self.first_token_at is not None:
            proxy.metrics.ttft.labels(m).observe(self.first_token_at - ctx.t0)
            elapsed = time.perf_counter() - self.first_token_at
            if sent > 1 and elapsed > 0:
                proxy.metrics.tokens_per_s.labels(m).observe((sent - 1) / elapsed)


def _failed(task: asyncio.Task[Any] | None) -> bool:
    """The task ended with an exception (a bug or an unexpected error, logged)."""
    return (
        task is not None and task.done() and not task.cancelled() and task.exception() is not None
    )


async def _wait_disconnect(receive: Receive) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


async def _drain(
    metrics: GatewayMetrics,
    upstream: httpx.Response,
    body: AsyncIterator[bytes],
    payloads: AsyncIterator[bytes],
    *,
    model: str,
    request_id: str,
    replica_id: str,
) -> None:
    """Read the rest of a stream's upstream body after the engine's [DONE] (contracts §9
    "Stream reading", End of body). httpcore returns an HTTP/1.1 connection to the pool
    only once its response was read to the end; the pod proxy sends that end (the chunked
    terminator) once the engine's own response has ended, right after [DONE].

    Bounded by STREAM_DRAIN_S and STREAM_DRAIN_BYTES; then the upstream is closed, which
    is a no-op when the body ended (the connection is already back in the pool) and
    closes the connection otherwise. Never raises (a cancel is re-raised), and touches
    nothing of the request: billing, status and the replica's health were settled from
    the events. `body` is the byte iterator under `payloads`, whose parser is suspended
    at its last event, so reading `body` directly is safe and the byte cap holds even
    for data without event separators."""
    started = time.perf_counter()
    result, read = "error", 0
    try:
        async with asyncio.timeout(STREAM_DRAIN_S):
            async for chunk in body:
                read += len(chunk)
                if read > STREAM_DRAIN_BYTES:
                    result = "overflow"
                    break
            else:
                result = "complete"
    except TimeoutError:
        result = "timeout"
    except asyncio.CancelledError:
        result = "cancelled"
        raise
    except Exception:
        result = "error"
    finally:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(STREAM_DRAIN_S):
                await upstream.aclose()
                for it in (payloads, body):  # finalize the suspended async generators
                    aclose = getattr(it, "aclose", None)
                    if aclose is not None:
                        await aclose()
        with contextlib.suppress(Exception):
            metrics.upstream_drains.labels(model, result).inc()
            if result != "complete":
                log.info(
                    "upstream body did not end after [DONE]",
                    extra={
                        "fields": {
                            "request_id": request_id,
                            "model": model,
                            "replica": replica_id,
                            "result": result,
                            "bytes": read,
                            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                        }
                    },
                )
