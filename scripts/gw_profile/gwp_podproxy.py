"""The real pod proxy (`loom_podproxy`) in front of the stand-in engine, as on a serving pod:
mTLS with the pod's certificate, the pod token, loopback only (measurement only).

    python gwp_podproxy.py --certs DIR --pod mock-pod-1 --port 8443 --engine-port 8000
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
from pathlib import Path

from loom_podproxy.proxy import PodProxy, ProxyConfig, parse_networks, server_ssl_context


async def run(args: argparse.Namespace) -> None:
    certs: Path = args.certs
    proxy = PodProxy(
        ProxyConfig(
            token=(certs / f"{args.pod}.token").read_text().strip(),
            upstream=f"http://127.0.0.1:{args.engine_port}",
            allowed_networks=parse_networks(["127.0.0.1/32"]),
        ),
        server_ssl_context(certs / f"{args.pod}.crt", certs / f"{args.pod}.key", certs / "ca.crt"),
    )
    await proxy.start("127.0.0.1", args.port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        await proxy.close()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--certs", type=Path, required=True)
    p.add_argument("--pod", default="mock-pod-1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--engine-port", type=int, required=True)
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
