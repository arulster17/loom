"""The Grafana dashboard reads only gateway metrics the gateway exports, and shows the
gateway-to-pod RTT next to (not inside) the gateway overhead (plan §4 "Latency", §13 row
M4; contracts §9).

In-process, no servers: the dashboard JSON (`deploy/grafana/dashboards/loom-platform.json`)
against a bare `GatewayMetrics()` registry.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DASHBOARD = ROOT / "deploy" / "grafana" / "dashboards" / "loom-platform.json"

RTT = "loom_gateway_upstream_rtt_seconds"
CONNECT = "loom_gateway_upstream_connect_seconds"
_NAME = re.compile(r"\bloom_gateway_[a-z0-9_]+")
_SUFFIX = re.compile(r"_(bucket|count|sum|total)$")


def panels() -> list[dict[str, Any]]:
    data = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = data["panels"]
    return out


def exprs(panel: dict[str, Any]) -> list[str]:
    return [str(t.get("expr", "")) for t in panel.get("targets", [])]


def gateway_families() -> set[str]:
    from loom_gateway.metrics import GatewayMetrics

    return {family.name for family in GatewayMetrics().registry.collect()}


def test_every_gateway_series_on_the_dashboard_is_exported() -> None:
    """Guard: a renamed or missing gateway metric would leave a panel empty, silently."""
    exported = gateway_families()
    named = {_SUFFIX.sub("", name) for p in panels() for e in exprs(p) for name in _NAME.findall(e)}
    assert named, "the dashboard names no gateway metric"
    assert named <= exported, sorted(named - exported)


def test_panels_have_unique_ids_and_do_not_overlap() -> None:
    """Guard: a new panel is appended, never stacked on an existing one."""
    ps = panels()
    ids = [p["id"] for p in ps]
    assert len(ids) == len(set(ids)), ids
    cells: dict[tuple[int, int], int] = {}
    for p in ps:
        g = p["gridPos"]
        for x in range(g["x"], g["x"] + g["w"]):
            for y in range(g["y"], g["y"] + g["h"]):
                assert (x, y) not in cells, (p["id"], cells[(x, y)], (x, y))
                cells[(x, y)] = p["id"]


def test_rtt_panel_shows_rtt_and_new_connection_setup() -> None:
    """One panel, in seconds, shows the RTT p50 per replica and the new-connection tcp and
    tls p50; the overhead panel stays without them (RTT is reported next to the
    overhead, not in it)."""
    found = [p for p in panels() if any(RTT in e for e in exprs(p))]
    assert len(found) == 1, f"one panel should read {RTT}, found {len(found)}"
    [panel] = found
    es = exprs(panel)
    assert panel["fieldConfig"]["defaults"]["unit"] == "s"
    assert any(f"{RTT}_bucket" in e and "histogram_quantile(0.5" in e for e in es), es
    assert any("replica" in e for e in es if RTT in e), es
    assert any(f"{CONNECT}_bucket" in e and "phase" in e for e in es), es
    for p in panels():
        if any("loom_gateway_overhead_seconds" in e for e in exprs(p)):
            assert not any("upstream" in e for e in exprs(p)), p["title"]
