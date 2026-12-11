"""`loom-deploy acceptance --driver m4 -- probe` (deploy.py): the probe runs only in serving
mode m4-8b, takes no --phase, --only or --kind, and its report is `m4-probe-<UTC>.json`, a
new name each run, never a session's report; the command line deploy builds is one the
driver accepts. Pure: no box, no container.
"""

from __future__ import annotations

import argparse
import datetime as dt
from typing import Any

import pytest

from loom_devstack import deploy
from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_probe as probe
from loom_devstack.m4_session import usd

RELEASE = "e5" * 20
SITE = ["--release", RELEASE, "--domain", "example.org", "--elastic-ip", "44.212.10.20"]


def test_the_probe_is_a_driver_command_with_its_own_report_name() -> None:
    assert "probe" in deploy.M4_COMMANDS
    args = deploy.m4_args(["probe", "--skip-sweep"])
    assert (args.command, args.phase, args.only) == ("probe", None, None)
    when = dt.datetime(2026, 12, 11, 1, 2, 3, tzinfo=dt.UTC)
    assert args.report(when) == "m4-probe-20261211T010203Z.json"
    assert probe.REPORT_NAME.match(args.report())
    for session in ("m4-8b.json", "m4-70b.json", "m4-start.json", "m4-verdict.json"):
        assert not probe.REPORT_NAME.match(session)


@pytest.mark.parametrize(
    "extra",
    [
        ["probe", "--phase", "8b"],
        ["probe", "--phase=70b"],
        ["probe", "--only", "c10"],
        ["probe", "--kind", "late"],
    ],
)
def test_deploy_refuses_a_phase_items_or_a_kind_for_the_probe(extra: list[str]) -> None:
    with pytest.raises(deploy.Refused, match="probe takes no --phase, --only or --kind"):
        deploy.m4_args(extra)


@pytest.mark.parametrize(("mode", "runs"), [("m4-8b", True), ("m4-70b", False), ("m3", False)])
def test_the_probe_runs_in_mode_m4_8b_only(mode: str, runs: bool) -> None:
    why = deploy.m4_mode_refusal("probe", None, mode)
    assert (why is None) is runs
    if not runs:
        assert "serving mode m4-8b" in str(why) and f"the box runs {mode}" in str(why)


def test_the_other_commands_mode_rules_are_unchanged() -> None:
    assert deploy.m4_mode_refusal("run", "8b", "m4-8b") is None
    assert deploy.m4_mode_refusal("run", "8b", "m3") is not None
    assert deploy.m4_mode_refusal("rehearse", None, "m3") is None
    assert deploy.m4_mode_refusal("rehearse", None, "m4-8b") is not None
    assert deploy.m4_mode_refusal("teardown-money", None, "m4-70b") is None
    assert deploy.m4_mode_refusal("teardown-money", None, "m3") is not None
    for command in ("plan", "teardown", "verdict", "c18-look"):
        assert deploy.m4_mode_refusal(command, None, "m3") is None


def test_the_command_line_deploy_builds_is_one_the_driver_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got: list[argparse.Namespace] = []

    def fake(args: argparse.Namespace) -> Any:
        got.append(args)
        return 0

    monkeypatch.setattr(m4, "cmd_probe", fake)
    monkeypatch.delenv("LOOM_DOMAIN", raising=False)
    monkeypatch.delenv("LOOM_ELASTIC_IP", raising=False)
    extra = ["probe", "--cap-usd", "2.00", "--skip-pod-logs"]
    report = deploy.m4_args(extra).report()
    with pytest.raises(SystemExit) as e:
        m4.main(deploy.m4_driver_args(extra, report, SITE))
    assert e.value.code == 0
    a = got[0]
    assert a.json == f"/var/lib/loom/acceptance/{report}"
    assert (a.release, a.domain, a.elastic_ip) == (RELEASE, "example.org", "44.212.10.20")
    plan = probe.plan_of(a)
    assert not plan.pod_logs and plan.sweep and usd(plan.cap_micros) == "2.0000"
