"""The trust probe: one handshake from the gateway's upstream client to a server the
operator names, on request (docs/runbook-pod-ca.md, "Trust scan, every rollover").

A rollover's trust scan counts trust failures in the gateway's `upstream attempt failed`
lines. A count of 0 means something only if the same filter is shown to find a trust
failure in the same window: the positive control. The operator asks for one by writing a
request file next to the settle spool (`LOOM_SETTLE_SPOOL_PATH`'s directory, the volume
`/var/lib/loom-gateway` in the image):

    trust-probe   {"url": "https://caddy:443/", "server_name": "api.jacamar.dev"}

The gateway checks for the file every `POLL_S`, deletes it, and sends one GET to `url`
through its real upstream client: the same transport, the same TLS context (client
certificate and pod CA bundle, reloaded from disk) as every pod request, with
`server_name` as the SNI and the name checked. No pod token or other header is sent.
A server whose certificate chains to a CA outside the pod CA bundle (Caddy's public
certificate, for one) fails the handshake, and the gateway logs that failure as the
`upstream attempt failed` line a pod would get (`loom_gateway.upstream_error`), with
`replica` `trust-probe`, `model` null and `probe` true (every pod attempt's line has
`probe` false). If the handshake succeeds instead, the gateway logs the error line
`trust probe: the upstream TLS context accepted the server's certificate`: the control
failed. The probe touches no pool, replica, metric or request.

Without `LOOM_SETTLE_SPOOL_PATH` (dev's per-process temp file) there is no probe.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from loom_gateway.upstream_error import UpstreamFailure, describe

PROBE_FILE = "trust-probe"
POLL_S = 1.0
PROBE_TIMEOUT_S = 10.0
REQUEST_MAX_BYTES = 4096
REPLICA = "trust-probe"

log = logging.getLogger("loom_gateway.request")  # the logger of the pod attempts' lines


def probe_path(settle_spool_path: str | None) -> Path | None:
    return Path(settle_spool_path).parent / PROBE_FILE if settle_spool_path else None


def parse_request(raw: bytes) -> tuple[str, str]:
    """(url, server name) from a request file; ValueError when it is not one."""
    if len(raw) > REQUEST_MAX_BYTES:
        raise ValueError(f"over {REQUEST_MAX_BYTES} bytes")
    doc = json.loads(raw.decode())
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    url = doc.get("url")
    if not isinstance(url, str):
        raise ValueError("no url")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("url must be https://<host>[:port][/path]")
    server_name = doc.get("server_name", parts.hostname)
    if not isinstance(server_name, str) or not server_name:
        raise ValueError("server_name must be a non-empty string")
    return url, server_name


class TrustProbe:
    """Watches `path` and runs one probe per request file."""

    def __init__(self, client: httpx.AsyncClient, path: Path, poll_s: float = POLL_S) -> None:
        self.client = client
        self.path = path
        self.poll_s = poll_s
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._watch())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self.poll_s)
            try:
                await self.check()
            except Exception:
                log.exception("trust probe: the check failed")

    async def check(self) -> UpstreamFailure | None:
        """Run the probe if a request file is there (it is deleted first)."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            log.error("trust probe: the request file cannot be read: %s", type(e).__name__)
            return None
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        try:
            url, server_name = parse_request(raw)
        except (ValueError, UnicodeDecodeError) as e:
            log.error("trust probe: request refused: %s", e)
            return None
        return await self.probe(url, server_name)

    async def probe(self, url: str, server_name: str) -> UpstreamFailure | None:
        """One GET through the upstream client; the failure it logged, or None when the
        server's certificate was accepted (logged as an error)."""
        probe_id = f"trust-probe-{uuid.uuid4().hex[:12]}"
        target = {"url": url, "server_name": server_name}
        try:
            resp = await self.client.get(
                url, extensions={"sni_hostname": server_name}, timeout=PROBE_TIMEOUT_S
            )
        except httpx.HTTPError as e:
            failure = describe(e)
            log.warning(
                "upstream attempt failed",
                extra={
                    "fields": {
                        "request_id": probe_id,
                        "model": None,
                        "replica": REPLICA,
                        **failure.fields(),
                        "probe": True,
                        **target,
                    }
                },
            )
            return failure
        log.error(
            "trust probe: the upstream TLS context accepted the server's certificate",
            extra={
                "fields": {
                    "request_id": probe_id,
                    "replica": REPLICA,
                    "status": resp.status_code,
                    "probe": True,
                    **target,
                }
            },
        )
        return None


__all__ = ["POLL_S", "PROBE_FILE", "TrustProbe", "parse_request", "probe_path"]
