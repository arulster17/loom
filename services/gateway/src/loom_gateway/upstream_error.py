"""Why an upstream attempt failed, for the `upstream attempt failed` log line
(docs/runbook-pod-ca.md, "Trust scan, every rollover"; acceptance B20).

The line used to carry only the exception's class (`error`), so a pod certificate the
gateway rejects (`httpx.ConnectError` around `ssl.SSLCertVerificationError`) read the
same as a refused connection (`httpx.ConnectError` around `ConnectionRefusedError`).
`describe` adds:

- `reason`: the exception's message and the messages of the exceptions it wraps
  (`__cause__`, `__context__`, and an exception passed as its first argument, which is
  how httpcore wraps the original after dropping the chain), as `Class: message` joined
  with ` <- `, at most `REASON_MAX` characters. The pod token is replaced and byte strings
  (`b'...'`, raw protocol data) are cut out, so no token, key, header or body can reach
  the log (logs.py: ids, model, status, counts, cost and timings only).
- `tls`: `null` when no TLS error is in the chain; else `verify_failed` (the gateway
  rejected the peer's certificate), `peer_alert` (the peer ended the handshake with a TLS
  alert, e.g. it rejected the gateway's client certificate) or `tls_error` (any other
  TLS failure, e.g. the peer closed mid-handshake).
- `tls_reason`: OpenSSL's reason code (`CERTIFICATE_VERIFY_FAILED`,
  `TLSV1_ALERT_UNKNOWN_CA`, ...), else `null`.
- `trust`: `true` when the failure is a trust failure: `verify_failed`, a certificate or
  CA alert, or any of B20's trust markers in the reason. A CloudWatch filter matches it
  as `{ $.msg = "upstream attempt failed" && $.trust IS TRUE }`.

Only the standard library: no gateway state, so it is tested on its own.
"""

from __future__ import annotations

import re
import ssl
from dataclasses import dataclass
from typing import Any

REASON_MAX = 600
CHAIN_MAX = 6
# B20's trust markers (docs/phase1-m3-spec.md, B20; the M4 driver's TRUST_MARKERS): a
# reason holding any of them is a trust failure whatever the classification says.
TRUST_MARKERS = (
    "CERTIFICATE_VERIFY_FAILED",
    "TLSV1_ALERT_UNKNOWN_CA",
    "PEER_DID_NOT_RETURN_A_CERTIFICATE",
    "certificate required",
)
# TLS alerts about the certificates or the CA (OpenSSL reason codes) beyond the markers:
# the peer refused what the gateway presented. Any reason naming a certificate counts too.
_TRUST_ALERTS = frozenset(
    {
        "TLSV1_ALERT_UNKNOWN_CA",
        "TLSV1_ALERT_ACCESS_DENIED",
        "TLSV1_ALERT_DECRYPT_ERROR",
        "SSLV3_ALERT_BAD_CERTIFICATE",
        "SSLV3_ALERT_UNSUPPORTED_CERTIFICATE",
        "SSLV3_ALERT_CERTIFICATE_REVOKED",
        "SSLV3_ALERT_CERTIFICATE_EXPIRED",
        "SSLV3_ALERT_CERTIFICATE_UNKNOWN",
        "TLSV13_ALERT_CERTIFICATE_REQUIRED",
        "PEER_DID_NOT_RETURN_A_CERTIFICATE",
    }
)
_SSL_REASON = re.compile(r"\[SSL: ([A-Z0-9_]+)\]")
_BYTES = re.compile(
    r"""(?<![A-Za-z0-9_])(?:bytearray\()?b(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\)?"""
)
REDACTED = "<redacted>"


@dataclass(frozen=True)
class UpstreamFailure:
    error: str  # the class name (as before) or the gateway's own word ("status 502")
    reason: str
    tls: str | None = None
    tls_reason: str | None = None
    trust: bool = False

    def fields(self) -> dict[str, Any]:
        return {
            "error": self.error,
            "reason": self.reason,
            "tls": self.tls,
            "tls_reason": self.tls_reason,
            "trust": self.trust,
        }


def plain(why: str) -> UpstreamFailure:
    """A failure that is no exception (a status, bad JSON, the deadline)."""
    return UpstreamFailure(error=why, reason=why)


def chain(e: BaseException) -> list[BaseException]:
    """`e` and what it wraps, outermost first, at most `CHAIN_MAX`."""
    out: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = e
    while cur is not None and id(cur) not in seen and len(out) < CHAIN_MAX:
        seen.add(id(cur))
        out.append(cur)
        nxt = cur.__cause__
        if nxt is None and not cur.__suppress_context__:
            nxt = cur.__context__
        if nxt is None and cur.args and isinstance(cur.args[0], BaseException):
            nxt = cur.args[0]  # httpcore: `to_exc(exc)`, then `raise ... from None`
        if nxt is None and isinstance(cur, BaseExceptionGroup) and cur.exceptions:
            nxt = cur.exceptions[0]
        cur = nxt
    return out


def _message(e: BaseException) -> str:
    try:
        text = str(e)
    except Exception:
        text = ""
    return " ".join(text.split())


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, REDACTED)
    return _BYTES.sub(REDACTED, text)


def _tls_reason(e: BaseException, text: str) -> str | None:
    reason = getattr(e, "reason", None) if isinstance(e, ssl.SSLError) else None
    if isinstance(reason, str) and reason:
        return reason
    m = _SSL_REASON.search(text)
    return m.group(1) if m else None


def describe(e: BaseException, *, secrets: tuple[str, ...] = ()) -> UpstreamFailure:
    """The log fields for an upstream attempt that raised `e`. `secrets` (the pod token)
    are replaced wherever they appear."""
    parts: list[str] = []
    tls: str | None = None
    tls_reason: str | None = None
    previous = None
    for link in chain(e):
        text = _message(link)
        name = type(link).__name__
        parts.append(name if not text or text == previous else f"{name}: {text}")
        previous = text
        is_ssl = isinstance(link, ssl.SSLError)
        found = _tls_reason(link, text)
        if tls is None and (is_ssl or found):
            tls_reason = found
            if isinstance(link, ssl.SSLCertVerificationError) or found == (
                "CERTIFICATE_VERIFY_FAILED"
            ):
                tls = "verify_failed"
            elif found and "ALERT" in found:
                tls = "peer_alert"
            else:
                tls = "tls_error"
        elif tls is not None and isinstance(link, ssl.SSLCertVerificationError):
            tls = "verify_failed"  # an inner, more exact error than the message said
            tls_reason = _tls_reason(link, text) or tls_reason
    full = " <- ".join(parts)
    trust = (
        tls == "verify_failed"
        or (tls_reason is not None and (tls_reason in _TRUST_ALERTS or "CERTIFICATE" in tls_reason))
        or any(m in full for m in TRUST_MARKERS)  # before the cut: a marker past it counts
    )
    reason = redact(full, secrets)
    if len(reason) > REASON_MAX:
        reason = reason[: REASON_MAX - 3] + "..."
    return UpstreamFailure(
        error=type(e).__name__, reason=reason, tls=tls, tls_reason=tls_reason, trust=trust
    )


__all__ = [
    "REASON_MAX",
    "TRUST_MARKERS",
    "UpstreamFailure",
    "chain",
    "describe",
    "plain",
    "redact",
]
