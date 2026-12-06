"""C8 (gateway-to-pod RTT, a companion of C10) and C11 (the gateway's p50 added overhead
against the real pod) on fakes (docs/phase1-m4-spec.md §4, §5, §7 "Secrets", §9 Q10): C8
reads C10's per-window RTT deltas and the direct path's raw samples and runs 20 TCP
connects in the poolmgr container; C11 pipes M1 item d's probe there with the key and the
pod token on stdin, never in argv, with new connections on both paths every 20 pairs, and
fails when a rotation was not verified.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_driver_kit import Kit, make_ctx

from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import NotRun, SessionCtx, Tenant, with_data

KEY = "loom_sk_c11tenantsecret"
TOKEN = "podtoken-c11secret"


def rtt_page(n: int, replica: str = "pod1") -> str:
    m = "loom_gateway_upstream_rtt_seconds"
    lab = f'model="qwen3-8b",replica="{replica}"'
    return (
        f'{m}_bucket{{{lab},le="0.01"}} {5 * n}\n{m}_bucket{{{lab},le="0.025"}} {10 * n}\n'
        f'{m}_bucket{{{lab},le="+Inf"}} {10 * n}\n{m}_count{{{lab}}} {10 * n}\n'
        f"{m}_sum{{{lab}}} {0.15 * n}\n"
    )


def ready(tmp_path: Path) -> tuple[SessionCtx, Kit]:
    ctx, k = make_ctx(tmp_path)
    k.platform.add_row(
        "pod1", ready=True, public_ip="198.51.100.7", proxy_port=40001, data_center="EU-RO-1"
    )
    k.platform.pools[ctx.model]["replicas"][0]["token"] = TOKEN
    ctx.tenant = Tenant("org-1", KEY)
    ctx.poolmgr.forbidden.add(KEY)
    return ctx, k


def tcp_fake(args: list[str], stdin: str) -> str:
    assert args == ["tcp-connect"]
    data = json.loads(json.loads(stdin.split("loads(", 1)[1].split(")\n", 1)[0]))
    assert data == {"host": "198.51.100.7", "port": 40001, "n": 20}
    return json.dumps({"ms": [20.0 + i * 0.5 for i in range(19)], "errors": 1}) + "\n"


# ---------------------------------------------------------------------------- C8


def test_c8_records_rtt_per_replica_over_c10s_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = ready(tmp_path)
    k.runner.scripts["tcp-connect"] = tcp_fake
    monkeypatch.setattr(load.DEPS, "metrics", lambda url: rtt_page(4))
    ctx.windows["c1"] = (load.dt.datetime(2026, 12, 7, 12, 0, tzinfo=load.dt.UTC),) * 2
    lead = load.Lead("c10")
    win = load.parse_histograms(rtt_page(1), load.RTT_METRIC, by="replica")
    # C10 ends while C8 waits: the fake clock moves only in C8's own sleep.
    k.clock.on_sleep.append(lambda t: lead.done.set() if t >= 30 else None)

    def c10_wrote(t: float) -> None:
        if t >= 10 and not ctx.shared.get("c10_rtt"):
            ctx.shared["c10_rtt"] = [{"start": None, "end": None, "replicas": win}] * 3
            ctx.shared["c10_direct_rtt"] = [
                {"start": None, "end": None, "ms": [20.0, 30.0], "per_connection": [25.0]}
            ] * 3

    k.clock.on_sleep.append(c10_wrote)
    res = ItemResult("c8", "")
    load.c8(ctx, res, lead)
    n = res.numbers
    assert n["pod_id"] == "pod1" and n["data_center"] == "EU-RO-1"
    assert n["c10_windows"] == 3
    assert n["c10"]["pod1"]["n"] == 30 and n["c10"]["pod1"]["p95_ms"] == pytest.approx(23.5)
    assert n["before_c10"]["pod1"]["n"] == 40
    assert n["tcp_connect"] == {
        "n": 19, "errors": 1, "p50_ms": 24.5, "p95_ms": pytest.approx(28.55), "min_ms": 20.0,
    }  # fmt: skip
    assert n["tcp_minus_rtt_p50_ms"] == pytest.approx(24.5 - 10.0)
    assert k.clock.t >= 30  # it waited for C10's end
    assert "c1_window" in n
    raw = n["c10_direct_raw"]
    assert n["c10_direct_windows"] == 3 and raw["per_request"]["n"] == 6
    assert raw["per_request"]["p95"] == pytest.approx(30.0) and raw["p95_ms"] == 25.0


def test_c8_is_not_run_without_c10(tmp_path: Path) -> None:
    ctx, _ = ready(tmp_path)
    with pytest.raises(NotRun, match="C10 is not selected"):
        load.c8(ctx, ItemResult("c8", ""), load.Lead("c10", standalone=True))


def test_c8_fails_when_c10_recorded_no_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = ready(tmp_path)
    k.runner.scripts["tcp-connect"] = tcp_fake
    monkeypatch.setattr(load.DEPS, "metrics", lambda url: "")
    lead = load.Lead("c10")
    lead.done.set()
    with pytest.raises(AcceptanceError, match="no measured window"):
        load.c8(ctx, ItemResult("c8", ""), lead)


def test_tcp_connect_script_measures_a_listening_port() -> None:
    """The piped script, run here against a local listener (the kernel's backlog
    completes the 3 connects; nothing needs to accept them)."""
    import socket

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]
        program = with_data(load.TCP_CONNECT_SRC, {"host": "127.0.0.1", "port": port, "n": 3})
        out: list[str] = []
        exec(compile(program, "tcp", "exec"), {"print": out.append, "__name__": "x"})
    doc = json.loads(out[-1])
    assert len(doc["ms"]) == 3 and doc["errors"] == 0


# ---------------------------------------------------------------------------- C11


def overhead_fake(p50: float, **over: Any) -> Any:
    def fn(args: list[str], stdin: str) -> str:
        assert args == ["overhead"]
        doc = {
            "pairs": 400, "overhead_p50_ms": p50, "direct_p50_ms": 101.25, "epochs": 20,
            "gateway_rotations_verified": 20, "gateway_metrics_read": True,
            "direct_new_connections": 20, "direct_p99_ms": 130.0,
        }  # fmt: skip
        doc.update(over)
        return json.dumps(doc) + "\n"

    return fn


def ov_page(n: int) -> str:
    m = "loom_gateway_overhead_seconds"
    out = ""
    for phase in ("pre_dispatch", "settle"):
        out += (
            f'{m}_bucket{{phase="{phase}",le="0.002"}} {9 * n}\n'
            f'{m}_bucket{{phase="{phase}",le="0.01"}} {10 * n}\n'
            f'{m}_bucket{{phase="{phase}",le="+Inf"}} {10 * n}\n'
            f'{m}_count{{phase="{phase}"}} {10 * n}\n{m}_sum{{phase="{phase}"}} {0.012 * n}\n'
        )
    return out


def test_c11_pipes_the_probe_with_secrets_on_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = ready(tmp_path)
    k.runner.scripts["overhead"] = overhead_fake(3.2)
    pages = iter([ov_page(1), ov_page(41)])
    monkeypatch.setattr(load.DEPS, "metrics", lambda url: next(pages))
    res = ItemResult("c11", "")
    load.c11(ctx, res)
    n = res.numbers
    assert n["overhead_p50_ms"] == 3.2 and n["pairs"] == 400 and n["pod_id"] == "pod1"
    assert n["gateway_overhead"]["pre_dispatch"]["n"] == 400
    assert n["gateway_overhead"]["settle"]["p99_ms"] == pytest.approx(9.2)
    assert n["epochs"] == 20 and n["direct_p99_ms"] == 130.0
    argv = next(c for c in k.runner.calls if c[-1:] == ["overhead"])
    assert all(KEY not in a and TOKEN not in a for a in argv)
    stdin = next(s for s in k.runner.stdins if s and "def main(" in s)
    assert KEY in stdin and TOKEN in stdin
    # The rotation's options travel in M4_DATA: every 20 pairs, the gateway's metrics
    # inside the compose network (where the poolmgr container reaches them).
    assert '\\"--rotate-every\\", \\"20\\"' in stdin
    assert "http://gateway:9100/metrics" in stdin
    assert KEY not in json.dumps(n) and TOKEN not in json.dumps(n)


def test_c11_fails_at_ten_ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, k = ready(tmp_path)
    k.runner.scripts["overhead"] = overhead_fake(10.0)
    monkeypatch.setattr(load.DEPS, "metrics", lambda url: "")
    with pytest.raises(AcceptanceError, match=r"p50 overhead 10\.000 ms"):
        load.c11(ctx, ItemResult("c11", ""))


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"gateway_rotations_verified": 19}, "renewed in 19 of 20 epochs"),
        ({"gateway_metrics_read": False}, "could not read the gateway's metrics"),
        ({"direct_new_connections": 21}, "opened 21 connections in 20 epochs"),
        ({"epochs": None, "gateway_rotations_verified": None}, "renewed in None of None"),
        (
            {"pairs": 60, "epochs": 3, "gateway_rotations_verified": 2,
             "direct_new_connections": 3, "stopped_early": True},
            "stopped after 60 of 400 pairs",
        ),
        ({"pairs": 380}, "measured 380 pairs, not 400"),
    ],
)  # fmt: skip
def test_c11_fails_when_the_connections_were_not_renewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any], message: str
) -> None:
    """A p50 under 10 ms on one draw of the routes is not C11's pass (§9 Q10): every epoch
    must start on new connections on both paths."""
    ctx, k = ready(tmp_path)
    k.runner.scripts["overhead"] = overhead_fake(3.0, **over)
    monkeypatch.setattr(load.DEPS, "metrics", lambda url: "")
    with pytest.raises(AcceptanceError, match=message):
        load.c11(ctx, ItemResult("c11", ""))


def test_c11_needs_a_ready_replica(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path)
    ctx.tenant = Tenant("org-1", KEY)
    with pytest.raises(AcceptanceError, match="no ready replica"):
        load.c11(ctx, ItemResult("c11", ""))


def test_overhead_program_calls_main_in_process_with_a_private_token_file() -> None:
    """The program as piped, with the probe's `main` swapped for a recorder: the
    arguments come from `M4_DATA`, the token sits in a 0600 file while `main` runs and is
    gone after."""
    program = load.overhead_program()
    compile(program, "overhead", "exec")
    real = "def main(argv: list[str] | None = None) -> None:"
    assert program.count(real) == 1
    program = with_data(program.replace(real, "def _probe_main(argv=None):"), {
        "key": KEY, "token": TOKEN, "url": "https://198.51.100.7:40001",
        "server_name": "pod1", "model": "qwen3-8b", "pairs": 400,
    })  # fmt: skip
    seen: dict[str, Any] = {}

    def main(argv: list[str]) -> None:
        f = Path(argv[argv.index("--token-file") + 1])
        seen.update(argv=argv, path=f, token=f.read_text(), mode=stat.S_IMODE(f.stat().st_mode))

    exec(compile(program, "overhead", "exec"), {"main": main, "__name__": "piped"})
    argv = seen["argv"]
    assert argv[argv.index("--api-key") + 1] == KEY
    assert argv[argv.index("--pairs") + 1] == "400"
    assert argv[argv.index("--server-name") + 1] == "pod1"
    assert "--rotate-every" not in argv  # M4_DATA has no "extra" here
    assert seen["token"] == TOKEN and not seen["path"].exists()
    if os.name == "posix":
        assert seen["mode"] == 0o600
