"""Native open- and closed-loop drivers over the streaming client.

Open loop dispatches on the arrival schedule whatever the server does, for
latency SLOs; closed loop keeps a fixed number of requests in flight, for
saturation. Both use one t0 (`time.perf_counter()`) for every timestamp.

Connections are kept alive between requests (`keepalive_expiry_s`, default
`DEFAULT_KEEPALIVE_EXPIRY_S`). Both drivers count the new TCP connections their client
opens (httpcore's trace hook) and put them in `RunResult.meta["connections"]`: in total and,
for the open loop, in the measured window. The open loop can also measure its own event
loop's lag (`loop_lag=True`): a client whose loop falls behind stamps chunks late.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

import httpx
import numpy as np

from loom_bench.client.openai_stream import PreparedRequest, new_record, send
from loom_bench.loadgen.base import LoadContext, OpenLoopPlan, RunResult
from loom_bench.records import LoadMode, RequestRecord
from loom_bench.stats import percentile

# Idle connections are dropped after 4 s: below the 5 s keep-alive of uvicorn's default,
# which vLLM, SGLang and the mock engine serve with, so a request is never written to a
# connection the server is closing. Callers that know the server's (M4: the gateway's and
# the pod proxy's 75 s) pass their own. Ignored when a `transport` is given: httpx then
# takes the pool settings from that transport.
DEFAULT_KEEPALIVE_EXPIRY_S = 4.0
LOOP_LAG_TICK_S = 0.01  # the lag probe's period
TCP_CONNECTED = "connection.connect_tcp.complete"  # httpcore's trace event


def _client(
    max_connections: int,
    request_timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
    keepalive_expiry_s: float | None = None,
) -> httpx.AsyncClient:
    expiry = DEFAULT_KEEPALIVE_EXPIRY_S if keepalive_expiry_s is None else keepalive_expiry_s
    return httpx.AsyncClient(
        transport=transport,
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
            keepalive_expiry=expiry,
        ),
        timeout=httpx.Timeout(request_timeout_s),
        # Env proxies would put an extra hop inside every latency measurement.
        trust_env=False,
    )


class _Connections:
    """New TCP connections the client opened, as offsets from t0 (httpcore's trace)."""

    def __init__(self) -> None:
        self.t0 = time.perf_counter()
        self.at: list[float] = []

    async def trace(self, event: str, info: dict[str, Any]) -> None:
        if event == TCP_CONNECTED:
            self.at.append(time.perf_counter() - self.t0)

    def meta(self, window: tuple[float, float] | None = None) -> dict[str, int]:
        out = {"new_total": len(self.at)}
        if window is not None:
            out["new_in_window"] = sum(1 for t in self.at if window[0] <= t < window[1])
        return out


async def _loop_lag(t0: float, window: tuple[float, float], out: list[float]) -> None:
    """Every `LOOP_LAG_TICK_S`, how late the loop woke (s), for ticks in `window` (offsets
    from t0). Runs until cancelled."""
    while True:
        due = time.perf_counter() + LOOP_LAG_TICK_S
        await asyncio.sleep(LOOP_LAG_TICK_S)
        now = time.perf_counter()
        if window[0] <= now - t0 < window[1]:
            out.append(max(0.0, now - due))


def lag_summary_ms(lags_s: Sequence[float]) -> dict[str, Any]:
    """p50, p99 and max of loop-lag samples (seconds), in ms; exact (bench `percentile`)."""
    if not lags_s:
        return {"n": 0, "p50": None, "p99": None, "max": None}
    ms = [v * 1000 for v in lags_s]
    return {
        "n": len(ms),
        "p50": round(percentile(ms, 50), 3),
        "p99": round(percentile(ms, 99), 3),
        "max": round(max(ms), 3),
    }


async def run_open_loop(
    base_url: str,
    requests: Sequence[PreparedRequest],
    arrivals: Sequence[float] | np.ndarray,
    *,
    duration_s: float,
    warmup_s: float,
    max_inflight: int,
    drain_timeout_s: float,
    request_timeout_s: float,
    model: str | None = None,
    keep_output: bool = False,
    load_value: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    api_key: str | None = None,
    keepalive_expiry_s: float | None = None,
    loop_lag: bool = False,
) -> RunResult:
    """Send `requests[i]` at `arrivals[i]` seconds after t0.

    `api_key`, when given, goes in each request's `Authorization: Bearer` header (M4's
    load test through the gateway, docs/phase1-m4-spec.md §7); the Lab's runs against
    an engine send none.

    Arrivals before `warmup_s` are flagged warmup. When `max_inflight` requests
    are outstanding, dispatch waits for a slot; the lag shows up as
    `sent_at_s - scheduled_at_s` and in `client_saturated_count`. Nothing is
    dispatched after `duration_s`; in-flight requests get `drain_timeout_s`
    more, then are cancelled and recorded ABORTED.

    `meta` also holds `connections` (new TCP connections in total and in the measured
    window), `peak_inflight_window` (the most requests in flight at once while in the
    measured window) and, with `loop_lag`, `loop_lag_ms` (the event loop's lag over the
    measured window: p50, p99, max).
    """
    offsets = np.asarray(arrivals, dtype=np.float64)
    if len(requests) < offsets.size:
        raise ValueError(f"{offsets.size} arrivals but only {len(requests)} requests")
    if not 0 <= warmup_s < duration_s:
        raise ValueError("need 0 <= warmup_s < duration_s")
    if max_inflight < 1:
        raise ValueError("max_inflight must be >= 1")
    measured = int(np.count_nonzero((offsets >= warmup_s) & (offsets < duration_s)))
    if load_value is None:
        load_value = measured / (duration_s - warmup_s)

    slots = asyncio.Semaphore(max_inflight)
    records: list[RequestRecord] = []
    tasks: list[asyncio.Task[RequestRecord]] = []
    saturated = 0
    window = (warmup_s, duration_s)
    conns = _Connections()
    lags: list[float] = []
    inflight = peak = 0

    def released(_: object) -> None:
        nonlocal inflight
        inflight -= 1
        slots.release()

    async with (
        _client(max_inflight, request_timeout_s, transport, keepalive_expiry_s) as http,
        asyncio.TaskGroup() as tg,
    ):
        t0 = conns.t0 = time.perf_counter()
        deadline = t0 + duration_s
        # In the group, so an error in the loop below cancels it too; a cancelled child
        # is not an error to the group.
        lag_task = tg.create_task(_loop_lag(t0, window, lags)) if loop_lag else None
        for i, offset in enumerate(offsets):
            delay = t0 + offset - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            if slots.locked():
                saturated += 1
            try:
                async with asyncio.timeout(max(deadline - time.perf_counter(), 0.0)):
                    await slots.acquire()
            except TimeoutError:
                break
            rec = new_record(requests[i], t0, scheduled_at_s=float(offset))
            rec.warmup = bool(offset < warmup_s)
            records.append(rec)
            inflight += 1
            if window[0] <= time.perf_counter() - t0 < window[1]:
                peak = max(peak, inflight)
            task = tg.create_task(
                send(
                    http,
                    base_url,
                    requests[i],
                    t0,
                    timeout_s=request_timeout_s,
                    api_key=api_key,
                    keep_output=keep_output,
                    model=model,
                    record=rec,
                    trace=conns.trace,
                )
            )
            task.add_done_callback(released)
            tasks.append(task)

        pending = [t for t in tasks if not t.done()]
        if pending:
            remaining = deadline + drain_timeout_s - time.perf_counter()
            _, stragglers = await asyncio.wait(pending, timeout=max(remaining, 0.0))
            for t in stragglers:
                t.cancel()
        if lag_task is not None:
            lag_task.cancel()

    meta: dict[str, Any] = {
        "scheduled": int(offsets.size),
        "unsent": int(offsets.size) - len(records),
        "max_inflight": max_inflight,
        "connections": conns.meta(window),
        "peak_inflight_window": peak,
    }
    if loop_lag:
        meta["loop_lag_ms"] = lag_summary_ms(lags)

    return RunResult(
        records=records,
        mode=LoadMode.OPEN_LOOP,
        load_value=load_value,
        t_measure_start_s=warmup_s,
        t_measure_end_s=duration_s,
        client_saturated_count=saturated,
        meta=meta,
    )


async def run_closed_loop(
    base_url: str,
    requests: Sequence[PreparedRequest],
    *,
    concurrency: int,
    num_requests: int | None = None,
    duration_s: float | None = None,
    warmup_requests: int = 0,
    request_timeout_s: float,
    model: str | None = None,
    keep_output: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    api_key: str | None = None,
    keepalive_expiry_s: float | None = None,
) -> RunResult:
    """`concurrency` workers, each sending its next request when the previous ends.

    Stops after `warmup_requests + num_requests` requests, or once `duration_s`
    has elapsed (in-flight requests finish; none start after). The first
    `warmup_requests` dispatched are flagged warmup. `meta["connections"]["new_total"]`
    counts the new TCP connections the client opened.
    """
    if (num_requests is None) == (duration_s is None):
        raise ValueError("give exactly one of num_requests or duration_s")
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    total = len(requests) if num_requests is None else warmup_requests + num_requests
    if len(requests) < total:
        raise ValueError(f"need {total} requests, got {len(requests)}")

    queue = iter(enumerate(requests[:total]))
    records: list[RequestRecord] = []
    conns = _Connections()

    async def worker(http: httpx.AsyncClient, t0: float) -> None:
        for i, req in queue:  # shared iterator: each worker takes the next request
            if duration_s is not None and time.perf_counter() - t0 >= duration_s:
                return
            rec = new_record(req, t0)
            rec.warmup = i < warmup_requests
            records.append(rec)
            await send(
                http,
                base_url,
                req,
                t0,
                timeout_s=request_timeout_s,
                api_key=api_key,
                keep_output=keep_output,
                model=model,
                record=rec,
                trace=conns.trace,
            )

    async with _client(concurrency, request_timeout_s, transport, keepalive_expiry_s) as http:
        t0 = conns.t0 = time.perf_counter()
        async with asyncio.TaskGroup() as tg:
            for _ in range(concurrency):
                tg.create_task(worker(http, t0))
        ended_s = time.perf_counter() - t0

    measured = [r for r in records if not r.warmup]
    start = min((r.sent_at_s for r in measured), default=0.0)
    if duration_s is not None:
        end = duration_s
    else:
        end = max((r.finished_at_s or r.sent_at_s for r in measured), default=start)
    return RunResult(
        records=records,
        mode=LoadMode.CLOSED_LOOP,
        load_value=float(concurrency),
        t_measure_start_s=start,
        t_measure_end_s=end,
        meta={
            "concurrency": concurrency,
            # Duration runs that end early ran out of prepared requests.
            "exhausted": duration_s is not None and ended_s < duration_s,
            "connections": conns.meta(),
        },
    )


class NativeLoadGenerator:
    name = "native"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def run(self, ctx: LoadContext) -> RunResult:
        job, plan = ctx.job, ctx.plan
        if isinstance(plan, OpenLoopPlan):
            return await run_open_loop(
                job.base_url,
                ctx.requests,
                plan.arrivals,
                duration_s=plan.duration_s,
                warmup_s=plan.warmup_s,
                max_inflight=plan.max_inflight,
                drain_timeout_s=plan.drain_timeout_s,
                request_timeout_s=job.request_timeout_s,
                model=job.served_model,
                keep_output=job.keep_output,
                load_value=plan.load_value,
                transport=self._transport,
            )
        return await run_closed_loop(
            job.base_url,
            ctx.requests,
            concurrency=plan.concurrency,
            num_requests=plan.num_requests,
            duration_s=plan.duration_s,
            warmup_requests=plan.warmup_requests,
            request_timeout_s=job.request_timeout_s,
            model=job.served_model,
            keep_output=job.keep_output,
            transport=self._transport,
        )
