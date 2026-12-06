"""Gateway overhead on the compose network (M1 acceptance item d, M3's m3-d, M4's C11).

Runs inside a container on the compose network (the acceptance script pipes this file to
`python -` in the poolmgr container, which has httpx and the dev certificates), so both
paths start from the same place:

- direct: the pod's proxy at its pool URL (`--pod-url`, server name `--server-name`, the
  pod's token in the file `--token-file`) with the gateway's client certificate, i.e.
  exactly the gateway's own upstream request (mTLS, TLS 1.3). Without `--pod-url`, M1's
  mock pod: `https://<pod>:8443` and the token file `<certs>/<pod>.token`;
- gateway: `http://gateway:8080/v1/chat/completions` with an API key.

Requests alternate, over kept-alive connections; the added overhead is the difference of
the medians. Prints one JSON object, with p50, p90 and p99 of each path, the direct
connection's kernel min RTT (TCP_INFO, Linux) and its new TCP connections. Only the
standard library and httpx: no Loom imports, so it runs on any image that has httpx.

With `--rotate-every N` (M4's C11, docs/phase1-m4-spec.md §4 C11, §9 Q10) the pairs run in
epochs of N: each epoch starts on new connections on both paths, so the overhead is not
one draw of two network routes. The direct client is closed and opened again; the
gateway's connection to the pod is replaced by a hang-up (`rotate_gateway`): a stream
through the gateway cut after its first event, which makes the gateway close the
connection that carried it. That the next request through the gateway opened exactly one
new connection is checked on its metrics (`--gateway-metrics`), and an epoch counts as
rotated only then. `WARM_PER_EPOCH` unmeasured pairs follow, so the handshakes stay out of
the measured times. Nothing is subtracted from either path. The probe stops after the
first epoch whose rotation was not verified (`stopped_early`): that result cannot pass,
and each further epoch could spend `ROTATE_WINDOW_S` more on hang-ups.

    python overhead_probe.py --api-key loom_sk_... --pairs 300
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import statistics
import struct
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx

WARM_PER_EPOCH = 2  # unmeasured pairs after each rotation
ROTATE_WINDOW_S = 60.0  # hang-ups per epoch until the counter moves, at most this long
HANGUP_SETTLE_S = 0.5  # for the gateway to see the hang-up and close its upstream
HANGUP_MAX_TOKENS = 2000  # long enough to be cut on the mock engine too (~6 ms a token)
CONNECTS = "loom_gateway_upstream_connect_seconds_count"
TCP_CONNECTED = "connection.connect_tcp.complete"
_MIN_RTT_OFFSET = 148  # struct tcp_info's tcpi_min_rtt (µs), linux/tcp.h
_NO_SAMPLE = 0xFFFFFFFF


def min_rtt_ms(response: httpx.Response) -> float | None:
    """The kernel's minimum RTT of the connection that carried `response`, in ms; None
    off Linux or without a sample (as loom_gateway.upstream_timing, not importable here)."""
    tcp_info = getattr(socket, "TCP_INFO", None)
    if sys.platform != "linux" or tcp_info is None:
        return None
    try:
        stream = response.extensions.get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is None:
            return None
        buf = sock.getsockopt(socket.IPPROTO_TCP, tcp_info, 256)
    except Exception:
        return None
    if len(buf) < _MIN_RTT_OFFSET + 4:
        return None
    (us,) = struct.unpack_from("I", buf, _MIN_RTT_OFFSET)
    return None if us in (0, _NO_SAMPLE) else us / 1000.0


def upstream_connects(text: str, model: str) -> float:
    """New gateway-to-pod TCP connections for `model` so far (summed over replicas)."""
    total = 0.0
    for line in text.splitlines():
        if not line.startswith(CONNECTS + "{"):
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', line.split("}", 1)[0]))
        if labels.get("model") == model and labels.get("phase") == "tcp":
            total += float(line.rsplit(" ", 1)[1])
    return total


class Paths(Protocol):
    def via_pod(self) -> float: ...
    def via_gateway(self) -> float: ...
    def fresh_direct(self) -> None: ...
    def rotate_gateway(self) -> bool: ...
    def direct_min_rtt_ms(self) -> float | None: ...


class HttpPaths:
    """The two paths over httpx (sync): the direct client with the client certificate and
    the pod token, the gateway client with the API key."""

    def __init__(
        self,
        *,
        tls: ssl.SSLContext,
        direct_url: str,
        server_name: str,
        token: str,
        gw_url: str,
        api_key: str,
        body: dict[str, Any],
        model: str,
        metrics_url: str | None,
        get: Callable[[str], str] | None = None,
    ) -> None:
        self.tls = tls
        self.direct_url = direct_url
        self.server_name = server_name
        self.token = token
        self.gw_url = gw_url
        self.auth = {"Authorization": f"Bearer {api_key}"}
        self.body = body
        self.model = model
        self.metrics_url = metrics_url
        self.get = get or (lambda url: httpx.get(url, timeout=10, trust_env=False).text)
        self.direct_connects = 0
        self.metrics_failed = False
        self.rotation_tries = 0
        self.clock: Callable[[], float] = time.monotonic
        self._rtt: float | None = None
        self.direct = self._direct_client()
        self.gw = httpx.Client(timeout=30, trust_env=False)

    def _direct_client(self) -> httpx.Client:
        return httpx.Client(verify=self.tls, timeout=30, trust_env=False)

    def _trace(self, event: str, info: dict[str, Any]) -> None:
        if event == TCP_CONNECTED:
            self.direct_connects += 1

    def via_pod(self) -> float:
        t0 = time.perf_counter()
        r = self.direct.post(
            self.direct_url,
            json=self.body,
            headers={"X-Loom-Pod-Token": self.token},
            extensions={"sni_hostname": self.server_name, "trace": self._trace},
        )
        dt = time.perf_counter() - t0
        if r.status_code != 200:
            raise SystemExit(f"direct: {r.status_code} {r.text[:200]}")
        rtt = min_rtt_ms(r)
        if rtt is not None:
            self._rtt = rtt
        return dt

    def via_gateway(self) -> float:
        t0 = time.perf_counter()
        r = self.gw.post(self.gw_url, json=self.body, headers=self.auth)
        dt = time.perf_counter() - t0
        if r.status_code != 200:
            raise SystemExit(f"gateway: {r.status_code} {r.text[:200]}")
        return dt

    def direct_min_rtt_ms(self) -> float | None:
        """The current direct connection's min RTT, read at its last response (a minimum
        only falls, so the last read is the connection's floor so far)."""
        return self._rtt

    def fresh_direct(self) -> None:
        self.direct.close()
        self.direct = self._direct_client()
        self._rtt = None

    def _connects(self) -> float | None:
        if not self.metrics_url:
            return None
        try:
            return upstream_connects(self.get(self.metrics_url), self.model)
        except Exception:
            self.metrics_failed = True
            return None

    def _hang_up(self) -> None:
        """A long stream through the gateway, cut after its first event: the gateway sees
        the client gone and closes the pod connection that carried it."""
        body = dict(self.body, stream=True, max_tokens=HANGUP_MAX_TOKENS, ignore_eos=True)
        with (
            httpx.Client(timeout=30, trust_env=False) as c,
            c.stream("POST", self.gw_url, json=body, headers=self.auth) as r,
        ):
            if r.status_code != 200:
                raise SystemExit(f"gateway hang-up: {r.status_code}")
            for line in r.iter_lines():
                if line.startswith("data:"):
                    break

    def rotate_gateway(self) -> bool:
        """A new gateway client, then hang-ups until one request through the gateway
        opened exactly one new upstream connection (an idle pooled one may serve the
        first tries), at most `ROTATE_WINDOW_S`. True when that was seen."""
        self.gw.close()
        self.gw = httpx.Client(timeout=30, trust_env=False)
        if not self.metrics_url:
            return False
        deadline = self.clock() + ROTATE_WINDOW_S
        while self.clock() < deadline:
            self.rotation_tries += 1
            self._hang_up()
            time.sleep(HANGUP_SETTLE_S)
            before = self._connects()
            self.via_gateway()  # unmeasured
            after = self._connects()
            if before is None or after is None:
                return False
            if after - before == 1:
                return True
        return False

    def close(self) -> None:
        self.direct.close()
        self.gw.close()


def run_pairs(
    paths: Paths, pairs: int, *, warmup: int, rotate_every: int = 0
) -> tuple[list[float], list[float], list[dict[str, Any]]]:
    """The measured (direct, gateway) times and, with `rotate_every`, one record per
    epoch. Which path goes first alternates by pair, over all epochs."""
    d: list[float] = []
    g: list[float] = []
    epochs: list[dict[str, Any]] = []

    def pair(i: int) -> tuple[float, float]:
        # Alternate which goes first so drift in the engine's step clock is shared.
        if i % 2:
            dv = paths.via_pod()
            return dv, paths.via_gateway()
        gv = paths.via_gateway()
        return paths.via_pod(), gv

    if rotate_every <= 0:
        for _ in range(warmup):
            paths.via_pod()
            paths.via_gateway()
        for i in range(pairs):
            dv, gv = pair(i)
            d.append(dv)
            g.append(gv)
        return d, g, epochs
    i = 0
    while i < pairs:
        paths.fresh_direct()
        rotated = paths.rotate_gateway()
        for _ in range(WARM_PER_EPOCH):
            paths.via_pod()
            paths.via_gateway()
        n = min(rotate_every, pairs - i)
        ed: list[float] = []
        eg: list[float] = []
        for j in range(n):
            dv, gv = pair(i + j)
            ed.append(dv)
            eg.append(gv)
        rtt = paths.direct_min_rtt_ms()
        epochs.append(
            {
                "pairs": n,
                "rotated": rotated,
                "direct_min_rtt_ms": None if rtt is None else round(rtt, 3),
                "overhead_p50_ms": round((statistics.median(eg) - statistics.median(ed)) * 1000, 3),
            }
        )
        d += ed
        g += eg
        i += n
        if not rotated:
            # The epoch's rotation was not verified, so the result cannot pass (C11);
            # going on would spend up to `ROTATE_WINDOW_S` of pod time per epoch.
            epochs[-1]["stopped_here"] = True
            break
    return d, g, epochs


def q(xs: list[float], k: int) -> float:
    return statistics.quantiles(xs, n=100)[k - 1] * 1000.0


def report(
    d: list[float], g: list[float], epochs: list[dict[str, Any]], paths: Any
) -> dict[str, Any]:
    ms = 1000.0
    diffs = [gi - di for gi, di in zip(g, d, strict=True)]
    out: dict[str, Any] = {
        "pairs": len(d),
        "direct_p50_ms": statistics.median(d) * ms,
        "gateway_p50_ms": statistics.median(g) * ms,
        "overhead_p50_ms": (statistics.median(g) - statistics.median(d)) * ms,
        "direct_p90_ms": q(d, 90),
        "gateway_p90_ms": q(g, 90),
        "overhead_p90_ms": q(g, 90) - q(d, 90),
        "direct_p99_ms": q(d, 99),
        "gateway_p99_ms": q(g, 99),
        "overhead_p99_ms": q(g, 99) - q(d, 99),
        "paired_diff_p50_ms": statistics.median(diffs) * ms,
        "paired_diff_p99_ms": q(diffs, 99),
        "direct_new_connections": getattr(paths, "direct_connects", None),
    }
    if not epochs:
        out["direct_min_rtt_ms"] = paths.direct_min_rtt_ms()
        return out
    rtts = [e["direct_min_rtt_ms"] for e in epochs if e["direct_min_rtt_ms"] is not None]
    out.update(
        epochs=len(epochs),
        stopped_early=any(e.get("stopped_here") for e in epochs),
        gateway_rotations_verified=sum(1 for e in epochs if e["rotated"]),
        gateway_metrics_read=not getattr(paths, "metrics_failed", False),
        rotation_tries=getattr(paths, "rotation_tries", None),
        direct_min_rtt_ms={
            "per_epoch": [e["direct_min_rtt_ms"] for e in epochs],
            "p50": statistics.median(rtts) if rtts else None,
            "min": min(rtts) if rtts else None,
            "max": max(rtts) if rtts else None,
        },
        epoch_overhead_p50_ms=[e["overhead_p50_ms"] for e in epochs],
    )
    return out


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="overhead_probe")
    p.add_argument("--gateway", default="http://gateway:8080")
    p.add_argument("--pod", default="mock-pod-1")
    p.add_argument("--pod-url", help="the replica's URL from the pool hash")
    p.add_argument("--server-name", help="the replica's TLS server name (its pod id)")
    p.add_argument("--token-file", type=Path, help="a file holding the replica's pod token")
    p.add_argument("--model", default="qwen3-8b")
    p.add_argument("--certs", type=Path, default=Path("/certs"))
    p.add_argument("--api-key", required=True)
    p.add_argument("--pairs", type=int, default=300)
    p.add_argument("--warmup", type=int, default=20)
    p.add_argument("--max-tokens", type=int, default=1)
    p.add_argument("--rotate-every", type=int, default=0, help="new connections every N pairs")
    p.add_argument("--gateway-metrics", help="the gateway's /metrics, to verify rotations")
    args = p.parse_args(argv)

    certs: Path = args.certs
    ctx = ssl.create_default_context(cafile=str(certs / "ca.crt"))
    ctx.load_cert_chain(str(certs / "gateway.crt"), str(certs / "gateway.key"))
    token_file: Path = args.token_file or certs / f"{args.pod}.token"
    token = token_file.read_text().strip()
    body = {
        "model": args.model,
        "messages": [{"role": "user", "content": "Hello there."}],
        "max_tokens": args.max_tokens,
    }
    pod_url = (args.pod_url or f"https://{args.pod}:8443").rstrip("/")
    paths = HttpPaths(
        tls=ctx,
        direct_url=f"{pod_url}/v1/chat/completions",
        server_name=args.server_name or args.pod,
        token=token,
        gw_url=f"{args.gateway.rstrip('/')}/v1/chat/completions",
        api_key=args.api_key,
        body=body,
        model=args.model,
        metrics_url=args.gateway_metrics,
    )
    try:
        d, g, epochs = run_pairs(
            paths, args.pairs, warmup=args.warmup, rotate_every=args.rotate_every
        )
    finally:
        paths.close()
    print(json.dumps(report(d, g, epochs, paths)))


if __name__ == "__main__":
    main()
