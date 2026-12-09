"""The load client of the gateway profile (measurement only): one process, the same
program on both paths, as C10's direct generator is (`loom_devstack.m4_c10_direct`) and as
the c3 test change would make the gateway one.

1. Baseline: `--baseline` requests one at a time (short answers), so the gateway's own
   time per request is also known unloaded.
2. At `--load-at` (unix time): the shape file's requests at its arrival times, with the
   bench's open loop (`loom_bench.loadgen.native.run_open_loop`, connections kept alive
   60 s, its loop-lag probe), C10's window (duration, warmup, drain).

Path `gateway`: the public API with an API key, as C10's gateway path sends. Path
`direct`: straight to the pod proxy with mTLS, the pod's server name and token and the
gateway's upstream body (`m4_c10_direct.upstream_payload`, `build_transport`), as C10's
direct path sends; its transport's per-request times (wire, headers, first byte) are kept
per request.

Writes one JSON document to `--out`: per-request records keyed by the shape index.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import ssl
import time
from pathlib import Path
from typing import Any

import httpx

from loom_bench.client.openai_stream import PreparedRequest, new_record, send
from loom_bench.loadgen.native import run_open_loop
from loom_bench.records import RequestRecord
from loom_devstack import m4_c10_direct

KEEPALIVE_S = 60.0  # m4_items_load.CLIENT_KEEPALIVE_S
MAX_INFLIGHT = 4096
REQUEST_TIMEOUT_S = 600.0
BASELINE_MAX_TOKENS = 32
CHARS_PER_TOKEN = 4
MARKER = re.compile(rb"\[\[gwp i=(\d+) ")
FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def body(item: dict[str, Any], i: int, max_tokens: int | None = None) -> dict[str, Any]:
    p, n = int(item["prompt_tokens"]), int(item["completion_tokens"])
    marker = f"[[gwp i={i} p={p} n={n} t={item['pod_first_token_ms']}]] "
    size = max(0, p * CHARS_PER_TOKEN - len(marker))
    text = marker + (FILLER * (size // len(FILLER) + 1))[:size]
    return {
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens if max_tokens is not None else n,
        "chat_template_kwargs": {"enable_thinking": False},
    }


def scaled(shape: list[dict[str, Any]], k: int, rate: float) -> list[dict[str, Any]]:
    """`k` copies of the shape, copy c shifted by c / (k x rate) seconds, in arrival order:
    k times C10's request rate with the same request mix."""
    out = [
        {**item, "arrival_s": round(float(item["arrival_s"]) + c / (k * rate), 3)}
        for c in range(k)
        for item in shape
    ]
    return sorted(out, key=lambda x: x["arrival_s"])


def prepared(shape: list[dict[str, Any]], path: str, max_tokens: int | None = None) -> list[Any]:
    out = []
    for i, item in enumerate(shape):
        payload = body(item, i, max_tokens)
        if path == "direct":
            payload = m4_c10_direct.upstream_payload(payload, "chat")
        out.append(
            PreparedRequest(
                request_id=f"gwp-{i}",
                endpoint="chat",
                payload=payload,
                expected_prompt_tokens=int(item["prompt_tokens"]),
                max_tokens=int(payload["max_tokens"]),
            )
        )
    return out


class Tagging(httpx.AsyncBaseTransport):
    """Keeps the direct transport's per-request sample under the request's shape index."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.by_index: dict[int, Any] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        m = MARKER.search(request.content[:4096])
        response = await self.inner.handle_async_request(request)
        # DirectTransport appended this request's sample just before returning, with no
        # await in between, so the last one is ours.
        if m is not None and self.inner.samples:
            self.by_index[int(m[1])] = self.inner.samples[-1]
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


def tls_context(certs: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(certs / "ca.crt"))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(certs / "gateway.crt"), str(certs / "gateway.key"))
    return ctx


def record_doc(r: RequestRecord) -> dict[str, Any]:
    itl = r.itl_s
    return {
        "i": int(r.request_id.split("-")[1]),
        "warmup": r.warmup,
        "scheduled_s": r.scheduled_at_s,
        "sent_s": round(r.sent_at_s, 6),
        "ttft_ms": None if r.ttft_s is None else round(r.ttft_s * 1000, 3),
        "tpot_ms": round(sum(itl) / len(itl) * 1000, 3) if itl else None,
        "itl_max_ms": round(max(itl) * 1000, 3) if itl else None,
        "completion_tokens": r.completion_tokens,
        "prompt_tokens": r.prompt_tokens,
        "status": r.status.value,
        "http_status": r.http_status,
        "error": (r.error or "")[:200] or None,
    }


def sample_doc(s: Any, t0: float) -> dict[str, Any]:
    def rel(v: float | None) -> float | None:
        return None if v is None else round((v - t0) * 1000, 3)

    return {
        "sent_ms": rel(s.sent),
        "wire_ms": rel(s.wire),
        "headers_ms": rel(s.headers),
        "first_byte_ms": rel(s.first_byte),
        "new_conn": s.new_conn,
        "min_rtt_ms": None if s.min_rtt_s is None else round(s.min_rtt_s * 1000, 3),
    }


async def run(args: argparse.Namespace, doc: dict[str, Any]) -> dict[str, Any]:
    shape = scaled(doc["shape"], args.scale, float(doc["rate_req_s"]))
    transport: Any = None
    tagging: Tagging | None = None
    base = args.url.rstrip("/") + "/v1"
    if args.path == "direct":
        d = {"url": args.url, "server_name": args.server_name, "token": args.token}
        tagging = Tagging(m4_c10_direct.build_transport(d, MAX_INFLIGHT, tls_context(args.certs)))
        transport = tagging
    api_key = args.api_key if args.path == "gateway" else None
    out: dict[str, Any] = {"path": args.path, "baseline": [], "load": {}}

    # 1. Baseline: one at a time, short answers, its own client (connections kept alive).
    base_reqs = prepared(shape, args.path, BASELINE_MAX_TOKENS)[: args.baseline]
    t0 = time.perf_counter()
    out["baseline_t0_unix"] = time.time()
    if base_reqs:
        if args.path == "direct":
            d = {"url": args.url, "server_name": args.server_name, "token": args.token}
            btransport: Any = m4_c10_direct.build_transport(d, 4, tls_context(args.certs))
            http = httpx.AsyncClient(transport=btransport, timeout=REQUEST_TIMEOUT_S)
        else:
            http = httpx.AsyncClient(
                limits=httpx.Limits(keepalive_expiry=KEEPALIVE_S),
                timeout=REQUEST_TIMEOUT_S,
                trust_env=False,
            )
        async with http:
            for req in base_reqs:
                rec = new_record(req, t0)
                await send(
                    http,
                    base,
                    req,
                    t0,
                    timeout_s=REQUEST_TIMEOUT_S,
                    api_key=api_key,
                    model=args.model,
                    record=rec,
                )
                out["baseline"].append(record_doc(rec))

    # 2. The load window, at --load-at.
    wait = args.load_at - time.time()
    if wait > 0:
        await asyncio.sleep(wait)
    out["load_t0_unix"] = time.time()
    load_t0 = time.perf_counter()
    result = await run_open_loop(
        base,
        prepared(shape, args.path),
        [float(x["arrival_s"]) for x in shape],
        duration_s=float(doc["duration_s"]),
        warmup_s=float(doc["warmup_s"]),
        max_inflight=MAX_INFLIGHT,
        drain_timeout_s=float(doc["drain_timeout_s"]),
        request_timeout_s=REQUEST_TIMEOUT_S,
        model=args.model,
        load_value=float(doc["rate_req_s"]),
        transport=transport,
        api_key=api_key,
        keepalive_expiry_s=KEEPALIVE_S,
        loop_lag=True,
    )
    out["load"] = {
        "meta": result.meta,
        "client_saturated_count": result.client_saturated_count,
        "records": [record_doc(r) for r in result.records],
    }
    if tagging is not None:
        out["load"]["direct_samples"] = {
            str(i): sample_doc(s, load_t0) for i, s in sorted(tagging.by_index.items())
        }
        await tagging.aclose()
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--path", choices=("gateway", "direct"), required=True)
    p.add_argument("--url", required=True, help="gateway base URL or the pod proxy's https URL")
    p.add_argument("--shape", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--load-at", type=float, required=True)
    p.add_argument("--baseline", type=int, default=40)
    p.add_argument("--scale", type=int, default=1, help="k times C10's request rate")
    p.add_argument("--model", default="qwen3-8b")
    p.add_argument("--api-key")
    p.add_argument("--certs", type=Path)
    p.add_argument("--server-name", default="mock-pod-1")
    p.add_argument("--token")
    args = p.parse_args()
    out = asyncio.run(run(args, json.loads(Path(args.shape).read_text())))
    Path(args.out).write_text(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main()
