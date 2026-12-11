"""`loom-m4-acceptance`'s step order and item selection (docs/phase1-m4-spec.md §3 "Steps
within a session", "`--only` refuses a selection that leaves out an item it depends on")
and its command line (§7): usage errors exit 2 before anything touches the box, and the
`--external` modes reach the C3 module's laptop functions.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
from typing import Any

import pytest

from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_items_tls

# §3, in order (C4 opens before C1 and closes after it; C10's companions follow it).
ORDER_8B = [
    "c0", "c7", "c13", "c14", "c4", "c1", "c2", "c5a", "c5b", "c16", "c17", "c11",
    "c10", "c3", "c8", "c9", "c19", "c12", "c6", "c15", "c18",
]  # fmt: skip
ORDER_70B = [i for i in ORDER_8B if i != "c15"]


def test_the_8b_session_order_is_the_specs() -> None:
    assert m4.select_items("8b", None) == ORDER_8B
    keys = [s.key for s in m4.session_steps("8b", ORDER_8B)]
    assert keys[-2:] == ["c6", "c15"]  # C15 last, on C6's replacement
    assert keys.index("c19") > keys.index("c10") and keys.index("c19") < keys.index("c12")


def test_the_70b_session_order_ends_with_c6() -> None:
    assert m4.select_items("70b", None) == ORDER_70B
    keys = [s.key for s in m4.session_steps("70b", ORDER_70B)]
    assert keys[-1] == "c6"
    assert "c15" not in keys


def test_counter_windows_pause_the_trickle_and_c10_has_its_companions() -> None:
    steps = {s.key: s for s in m4.session_steps("8b", ORDER_8B)}
    assert steps["c4"].inner == ("c1",) and steps["c4"].quiet
    assert steps["c5a"].quiet and steps["c5b"].quiet
    assert not steps["c10"].quiet
    # C11's rotations count the gateway's new connections: no trickle may share its pool.
    assert steps["c11"].quiet
    assert {s.key: s for s in m4.session_steps("70b", ORDER_70B)}["c11"].quiet
    assert steps["c10"].companions == ("c3", "c8", "c9", m4.RENEWAL)
    assert steps["c7"].creates and steps["c6"].creates
    assert not {s.key: s for s in m4.session_steps("70b", ORDER_70B)}["c6"].creates


def test_the_rehearsal_runs_no_pod_side_item() -> None:
    # C11 and both of C10's paths run on the mock first (§9 Q10).
    assert m4.select_items("rehearse", None) == [
        "c0", "c7", "c4", "c1", "c5a", "c5b", "c11", "c10", "c18",
    ]  # fmt: skip
    assert all(not s.companions for s in m4.session_steps("rehearse", m4.REHEARSE_ITEMS))
    with pytest.raises(m4.UsageError):
        m4.select_items("rehearse", "c13")


def test_only_always_adds_the_preflight_the_wake_and_the_teardown() -> None:
    assert m4.select_items("8b", "c13") == ["c0", "c7", "c13", "c18"]
    assert m4.select_items("8b", " C1 , c4 ") == ["c0", "c7", "c4", "c1", "c18"]


@pytest.mark.parametrize(
    ("phase", "only", "needs"),
    [
        ("8b", "c4", "c4 needs c1"),
        ("8b", "c15", "c15 needs c6"),
        ("8b", "c3", "c3 needs c10"),
        ("8b", "c8,c9", "c8 needs c10"),
        ("70b", "c12,c13", "c12 needs at least one of"),
        ("8b", "c12,c13", "c12 needs at least one of"),
        # §9 Q11: C12 judges engine.log's growth from C13's size.
        ("70b", "c1,c12", "c12 needs c13"),
        ("8b", "c10,c12", "c12 needs c13"),
    ],
)
def test_only_refuses_a_missing_dependency(phase: str, only: str, needs: str) -> None:
    with pytest.raises(m4.UsageError, match=needs):
        m4.select_items(phase, only)


def test_only_accepts_a_selection_with_its_dependencies() -> None:
    assert "c4" in m4.select_items("8b", "c1,c4")
    assert "c15" in m4.select_items("8b", "c6,c15")
    assert "c12" in m4.select_items("70b", "c1,c12,c13")


@pytest.mark.parametrize("only", ["", "c1,,c4", "c99", "m3-0"])
def test_only_refuses_empty_and_unknown_items(only: str) -> None:
    with pytest.raises(m4.UsageError):
        m4.select_items("8b", only)


def test_c15_is_not_a_70b_item() -> None:
    with pytest.raises(m4.UsageError, match="not items of the 70b session"):
        m4.select_items("70b", "c6,c15")


def test_c14s_renewal_follows_c10_or_stands_in_its_place() -> None:
    with_c10 = {s.key: s for s in m4.session_steps("8b", m4.select_items("8b", "c14,c10"))}
    assert with_c10["c10"].companions == (m4.RENEWAL,)
    alone = [s.key for s in m4.session_steps("8b", m4.select_items("8b", "c14"))]
    assert alone == ["c7", "c14", m4.RENEWAL]
    no_c14 = {s.key: s for s in m4.session_steps("8b", m4.select_items("8b", "c10"))}
    assert no_c14["c10"].companions == ()


def test_every_item_has_a_title_and_code() -> None:
    table = m4.default_table()
    for item in m4.ITEMS:
        assert item in m4.TITLES
        assert item in table.items or item in table.companions or item == "c4", (
            f"{item} has no code"
        )
    assert m4.RENEWAL in table.companions


# -- the command line


def usage_error(*argv: str) -> str:
    err = io.StringIO()
    with pytest.raises(SystemExit) as exit_, contextlib.redirect_stderr(err):
        m4.main(list(argv))
    assert exit_.value.code == 2, f"exit {exit_.value.code}: {err.getvalue()}"
    return err.getvalue()


RUN_8B = ["run", "--phase", "8b", "--domain", "example.test", "--elastic-ip", "44.212.10.20"]
RUN_70B = ["run", "--phase", "70b", "--domain", "example.test", "--elastic-ip", "44.212.10.20"]
C3 = ["--other-ip", "8.8.4.4", "--c3-csr", "AAAA"]


def test_run_refuses_an_only_without_its_dependency() -> None:
    assert "c4 needs c1" in usage_error(*RUN_8B, *C3, "--only", "c4")


def test_run_needs_c3s_arguments_unless_c3_is_left_out() -> None:
    assert "--other-ip" in usage_error(*RUN_8B)
    assert "public IPv4" in usage_error(*RUN_8B, "--other-ip", "10.0.0.1", "--c3-csr", "AAAA")


def test_the_70b_needs_the_fp8_smoke() -> None:
    err = usage_error(*RUN_70B, *C3)
    assert "--fp8-smoke" in err
    assert "outside" in usage_error(*RUN_70B, *C3, "--fp8-smoke", "r", "--fp8-smoke-usd", "9")


def test_the_70b_takes_the_benchs_run_record_as_its_smoke(tmp_path: Path) -> None:
    # §9 answer 21: a counted run's commit and pass come from the bench's run-record.json.
    missing = str(tmp_path / "run-record.json")
    err = usage_error(*RUN_70B, *C3, "--fp8-smoke-record", missing)
    assert "--fp8-smoke-record" in err and "cannot read it" in err
    # Records and pairs together: still at most two counted runs.
    import datetime as dt
    import uuid

    from loom_bench.run_record import write_run_record

    began = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.UTC)

    record = write_run_record(
        tmp_path,
        experiment_id=uuid.uuid4(),
        experiment="runpod-smoke-fp8",
        git_sha="a" * 40,
        git_dirty=False,
        status="failed",
        reason=None,
        spent_micros=900_000,
        events=[{"kind": "provisioned", "host": "p1"}],
        started_at=began,
        ended_at=began,
    )
    three = usage_error(
        *RUN_70B, *C3, *smoke(("r1", "1.1"), ("r2", "0.9")), "--fp8-smoke-record", str(record)
    )
    assert "at most 2 counted" in three


def smoke(*pairs: tuple[str, str]) -> list[str]:
    out: list[str] = []
    for run_id, cost in pairs:
        out += ["--fp8-smoke", run_id, "--fp8-smoke-usd", cost]
    return out


def test_the_fp8_smoke_comes_in_pairs_one_per_run_at_most_two() -> None:
    """§3 (PR #37): one pair per smoke run, the failed one too; a third run is
    not allowed (two failed runs stop M4 before the 70B)."""
    assert "pairs" in usage_error(*RUN_70B, *C3, "--fp8-smoke", "r1")
    assert "pairs" in usage_error(*RUN_70B, *C3, *smoke(("r1", "1.1")), "--fp8-smoke", "r2")
    assert "at most 2" in usage_error(
        *RUN_70B, *C3, *smoke(("r1", "1.1"), ("r2", "0.9"), ("r3", "0.9"))
    )
    args = m4.parser().parse_args([*RUN_70B, *C3, *smoke(("r1", "1.19"), ("r2", "0.93"))])
    runs = m4.smoke_runs_of(args)
    assert [(r.run_id, str(r.usd)) for r in runs] == [("r1", "1.19"), ("r2", "0.93")]
    # `plan` takes the costs alone.
    plan = m4.parser().parse_args(["plan", "--phase", "70b", "--fp8-smoke-usd", "0.93"])
    assert [str(r.usd) for r in m4.smoke_runs_of(plan)] == ["0.93"]


def test_run_needs_a_public_elastic_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """§4 C0 checks the serving file's [<EIP>/32]; without the EIP it could only check
    "one /32", and C2 and C13 would fail after a paid pod is up."""
    monkeypatch.delenv("LOOM_ELASTIC_IP", raising=False)
    no_eip = ["run", "--phase", "8b", "--domain", "example.test", *C3]
    assert "--elastic-ip" in usage_error(*no_eip)
    assert "public IPv4" in usage_error(*no_eip, "--elastic-ip", "10.1.2.3")
    assert "not an IP address" in usage_error(*no_eip, "--elastic-ip", "not-an-ip")


@pytest.mark.parametrize("value", ["900", "301", "0"])
def test_a_paid_run_waits_at_most_300_s_for_a_manual_step(value: str) -> None:
    """§3: MANUAL steps in paid sessions wait at most 300 s; the steps' planned lengths
    (the budget rule) assume it."""
    assert "at most 300 s" in usage_error(*RUN_8B, *C3, "--manual-timeout-s", value)


def test_a_rehearsal_may_wait_longer_for_a_manual_step() -> None:
    args = m4.parser().parse_args(["rehearse", "--manual-timeout-s", "900"])
    assert args.manual_timeout_s == 900


def test_gateway_url_is_for_a_local_rehearsal_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_DOMAIN", raising=False)
    err = usage_error(*RUN_8B, *C3, "--gateway-url", "http://gateway:8080/v1")
    assert "local rehearsal" in err
    assert "--domain" in usage_error("rehearse")
    args = m4.parser().parse_args(["rehearse", "--gateway-url", "http://gateway:8080/v1"])
    assert args.gateway_url == "http://gateway:8080/v1" and args.domain is None


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--phase", "8b", "--onl", "c1"],
        ["run", "--phase", "8b", "--doma", "x"],
        ["run", "--phase", "20b"],
        ["plan"],
        ["--external", "--c3-dir", "d", "--pod", "1.2.3.4:5"],
        ["--external", "--c3-prepare", "--c3-dir", "d", "--pod", "1.2.3.4:5"],
    ],
)
def test_usage_errors(argv: list[str]) -> None:
    usage_error(*argv)


def test_external_modes_reach_the_c3_module(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(m4_items_tls, "external_prepare", lambda a: seen.append(("prep", a)) or 0)
    monkeypatch.setattr(m4_items_tls, "external_probe", lambda a: seen.append(("probe", a)) or 4)
    with pytest.raises(SystemExit) as e:
        m4.main(["--external", "--c3-prepare", "--c3-dir", "/tmp/c3"])
    assert e.value.code == 0 and seen[-1][0] == "prep" and seen[-1][1].c3_dir == "/tmp/c3"
    argv = ["--external", "--c3-dir", "d", "--pod", "1.2.3.4:40001", "--server-name", "abc"]
    with pytest.raises(SystemExit) as e:
        m4.main([*argv, "--client-cert", "QUJD"])
    assert e.value.code == 4 and seen[-1][0] == "probe" and seen[-1][1].server_name == "abc"
