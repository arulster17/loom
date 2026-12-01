"""M4 acceptance items on the TLS path: C1, C2, C3 (box side, overlapped with C10, and
the laptop side of `--external`), C17 (docs/phase1-m4-spec.md §4).

Stubs: each raises NotImplementedError with its item id until it is built. The contract
(signatures, `SessionCtx`, `shared` keys, secrets rule) is `m4_session.py`'s docstring
and `SessionCtx`'s; the driver (`m4_acceptance.py`) registers these in `default_table()`.
"""

from __future__ import annotations

import argparse

from loom_devstack.acceptance import ItemResult
from loom_devstack.m4_session import Lead, SessionCtx


def c1(ctx: SessionCtx, res: ItemResult) -> None:
    """C1: mTLS path through the real gateway. The driver has already sent the wake
    request (`ctx.shared["wake"]`) and waited for readiness; C4's counters are open around
    this call. Put the SDK calls in `ctx.shared["c1_calls"]` for C4."""
    raise NotImplementedError("c1")


def c2(ctx: SessionCtx, res: ItemResult) -> None:
    """C2: refused without our client certificate (three cases, from the poolmgr
    container)."""
    raise NotImplementedError("c2")


def c3(ctx: SessionCtx, res: ItemResult, lead: Lead) -> None:
    """C3, box side, a companion of C10: sign `ctx.c3_csr` with the pod CA in the poolmgr
    container, print the certificate (base64), serial, validity, the pod's ip:port and pod
    id, then wait (`ctx.manual` or polling the proxy log, at most `ctx.manual_timeout_s`)
    for the laptop's probe. `ctx.other_ip` is the laptop's address."""
    raise NotImplementedError("c3")


def c17(ctx: SessionCtx, res: ItemResult) -> None:
    """C17: SIGHUP during a stream (README 6)."""
    raise NotImplementedError("c17")


def external_prepare(args: argparse.Namespace) -> int:
    """`--external --c3-prepare --c3-dir <dir>` on the laptop: print the public IPv4, make
    an EC P-256 key (0600 in `args.c3_dir`, never printed), print its CSR as one base64
    line. Returns the exit code."""
    raise NotImplementedError("c3 --external --c3-prepare")


def external_probe(args: argparse.Namespace) -> int:
    """`--external --c3-dir <dir> --pod <ip:port> --server-name <pod id> --client-cert
    <base64>` on the laptop: check the certificate, probe, delete the key and the
    certificate whatever the result. Returns the exit code."""
    raise NotImplementedError("c3 --external probe")
