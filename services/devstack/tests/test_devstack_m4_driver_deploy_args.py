"""The interface between `loom-deploy acceptance --driver m4` (PR #38) and the driver
(docs/phase1-m4-spec.md §2 P12, §7): every command line deploy builds from the operator's
words after `--` (`deploy.m4_args`, `deploy.m4_driver_args`) is one `loom-m4-acceptance`
accepts as it stands, with the report path, release, domain and Elastic IP deploy sets, and
the report names deploy picks are the ones C0 reads back (`m4-rehearse.json`,
`m4-8b.json`). Pure: no box, no container; the driver's commands are replaced by recorders.
"""

from __future__ import annotations

import argparse
import base64
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from loom_devstack import deploy
from loom_devstack import m4_acceptance as m4

RELEASE = "e5" * 20
DOMAIN = "example.org"
EIP = "44.212.10.20"
LAPTOP = "8.8.4.4"


def csr() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    req = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "laptop")]))
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(req.public_bytes(serialization.Encoding.DER)).decode()


def site_args(mode: str) -> list[str]:
    """`deploy.m4_site_args` for a site with an Elastic IP (it always has one in m4 modes)."""
    return ["--release", RELEASE, "--domain", DOMAIN, "--elastic-ip", EIP]


class Recorded(Exception):
    def __init__(self, command: str, args: argparse.Namespace, phase: str | None) -> None:
        self.command, self.ns, self.phase = command, args, phase


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`m4.main` with its commands replaced: returns what the command would have run on."""

    def session(args: argparse.Namespace, phase: str, table: Any = None) -> int:
        raise Recorded(args.command, args, phase)

    def plan(args: argparse.Namespace) -> int:
        raise Recorded("plan", args, args.phase)

    def teardown(args: argparse.Namespace, table: Any = None) -> int:
        raise Recorded("teardown", args, None)

    monkeypatch.setattr(m4, "cmd_session", session)
    monkeypatch.setattr(m4, "cmd_plan", plan)
    monkeypatch.setattr(m4, "cmd_teardown", teardown)

    def verdict(args: argparse.Namespace) -> int:
        raise Recorded("verdict", args, None)

    monkeypatch.setattr(m4, "cmd_verdict", verdict)
    monkeypatch.delenv("LOOM_DOMAIN", raising=False)
    monkeypatch.delenv("LOOM_ELASTIC_IP", raising=False)

    def call(extra: list[str], mode: str) -> tuple[Recorded, str]:
        report = deploy.m4_args(extra).report()
        argv = deploy.m4_driver_args(extra, report, site_args(mode))
        with pytest.raises(Recorded) as got:
            m4.main(argv)
        return got.value, report

    return call


def test_rehearse_as_deploy_passes_it(driver: Any) -> None:
    got, report = driver(["rehearse"], "m3")
    assert report == "m4-rehearse.json"  # the name C0 reads the rehearsal from
    assert got.phase == "rehearse"
    a = got.ns
    assert (a.json, a.release, a.domain, a.elastic_ip) == (
        "/var/lib/loom/acceptance/m4-rehearse.json",
        RELEASE,
        DOMAIN,
        EIP,
    )
    assert m4.report_path(a, "rehearse") == Path("/var/lib/loom/acceptance/m4-rehearse.json")


@pytest.mark.parametrize("phase", ["8b", "70b"])
def test_run_as_deploy_passes_it(driver: Any, phase: str) -> None:
    extra = ["run", "--phase", phase, "--other-ip", LAPTOP, "--c3-csr", csr()]
    if phase == "70b":
        extra += ["--fp8-smoke", "smoke-1", "--fp8-smoke-usd", "0.93"]
    got, report = driver(extra, f"m4-{phase}")
    assert report == f"m4-{phase}.json"  # the 70B's C0 reads m4-8b.json
    assert got.phase == phase and got.ns.json.endswith(report)
    assert got.ns.elastic_ip == EIP and got.ns.release == RELEASE
    if phase == "70b":
        assert [r.run_id for r in m4.smoke_runs_of(got.ns)] == ["smoke-1"]


def test_an_only_run_writes_its_own_report(driver: Any) -> None:
    got, report = driver(["run", "--phase", "8b", "--only", "C1,c4"], "m4-8b")
    assert report == "m4-8b-only-c1-c4.json"
    assert got.ns.only == "C1,c4" and m4.select_items("8b", got.ns.only)[:3] == [
        "c0",
        "c7",
        "c4",
    ]


@pytest.mark.parametrize(
    ("extra", "report"),
    [
        (["plan", "--phase", "8b"], "m4-plan-8b.json"),
        (["plan", "--phase", "70b", "--fp8-smoke-usd", "0.93"], "m4-plan-70b.json"),
        (["teardown"], "m4-teardown.json"),
        (["verdict"], "m4-verdict.json"),
    ],
)
def test_plan_and_teardown_as_deploy_passes_them(
    driver: Any, extra: list[str], report: str
) -> None:
    got, name = driver(extra, "m4-8b")
    assert name == report and got.command == extra[0]
    assert got.ns.json == f"/var/lib/loom/acceptance/{report}"


@pytest.mark.parametrize("mode", ["m3", "m4-8b", "m4-70b"])
def test_verdict_runs_in_any_serving_mode(driver: Any, mode: str) -> None:
    """`verdict` reads reports only: deploy's mode gate (rehearse in m3, run --phase P in
    m4-P) does not apply to it, and the driver takes the options deploy sets."""
    assert "verdict" in deploy.M4_COMMANDS
    got, name = driver(["verdict"], mode)
    assert name == "m4-verdict.json" and got.command == "verdict"
    assert (got.ns.release, got.ns.domain) == (RELEASE, DOMAIN)


def test_the_options_deploy_sets_are_the_drivers_box_options() -> None:
    """Every option deploy refuses after `--` because it sets it itself is one each of the
    driver's subcommands takes."""
    p = m4.parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    for name, sp in sub.choices.items():
        opts = {o for a in sp._actions for o in a.option_strings}
        assert set(deploy.M4_SET_OPTIONS) <= opts, name
    assert set(deploy.M4_COMMANDS) == set(sub.choices)


@pytest.mark.parametrize("opt", deploy.M4_LOCAL_OPTIONS)
@pytest.mark.parametrize("command", ["rehearse", "run --phase 8b", "teardown", "plan --phase 8b"])
def test_deploy_refuses_the_drivers_dev_stack_options(opt: str, command: str) -> None:
    """`--local` (the dev stack: no lock on the box, stops pods before C0),
    `--acceptance-dir` (moves m4-start.json and the lock: M4-to-date would restart at 0)
    and `--gateway-url` (a rehearsal off the public path would gate C5b) never reach the
    box's driver, in either spelling."""
    for words in ([opt, "x"], [f"{opt}=x"]) if opt != "--local" else ([opt],):
        with pytest.raises(deploy.Refused, match=f"{opt} is for a rehearsal on the dev stack"):
            deploy.m4_args([*command.split(), *words])
    # Each is one of the driver's own options, so the refusal is not of a typo.
    p = m4.parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    assert opt in {o for a in sub.choices["rehearse"]._actions for o in a.option_strings}


def test_ci_rehearses_locally_on_its_own_leg() -> None:
    """CI's `acceptance-suite` job runs the local rehearsal on its own leg and stack (in
    parallel with M1's and M2's legs), keeps its report, and job `acceptance` fails
    unless that leg passed (test_devstack_ci_acceptance_split.py)."""
    import yaml

    root = Path(__file__).resolve().parents[3]
    job = yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "acceptance-suite"
    ]
    assert "m4-rehearsal" in job["strategy"]["matrix"]["suite"]
    runs = [str(s.get("run") or "") for s in job["steps"]]
    m4_at = next(i for i, r in enumerate(runs) if "loom-m4-acceptance" in r)
    words = runs[m4_at].split()
    assert words[words.index("loom-m4-acceptance") + 1 :][:2] == ["rehearse", "--local"]
    assert job["steps"][m4_at].get("if") == "matrix.suite == 'm4-rehearsal'"
    upload = next(s for s in job["steps"] if "upload-artifact" in str(s.get("uses")))
    assert "m4-rehearse.json" in upload["with"]["path"]
