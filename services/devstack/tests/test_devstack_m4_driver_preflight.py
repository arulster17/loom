"""`loom-m4-acceptance`'s C0 (docs/phase1-m4-spec.md §4 C0, §3 step 1): the release and
its serving mode, the serving file as §3 has it (against the committed M4 templates), the
poolmgr container's prerequisites as booleans, the gateway's P4/P15 metrics, the Lab
files and request sets, no live pod, no hold, no other org's key, RunPod empty, the C5b
gate, C3's CSR, the FP8 smoke before the 70B, the plan, the operator's MANUAL
confirmation, and M4's start written only when everything passed. All on fakes.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from devstack_m4_driver_kit import T0, Kit, answer_manual, make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack.acceptance import AcceptanceError
from loom_devstack.m4_session import START_FILE, M4Start, SessionCtx
from loom_platform.serving import ServingConfig

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"
EIP = "44.212.10.20"
RELEASE = "a" * 40


def serving(phase: str, **spend: Any) -> ServingConfig:
    text = (DEPLOY / f"serving.m4-{phase}.yaml").read_text().replace("__LOOM_ELASTIC_IP__", EIP)
    doc = yaml.safe_load(text)
    doc["spend"].update(spend)
    return ServingConfig.model_validate(doc)


def csr_b64(curve: ec.EllipticCurve | None = None, *, pem: bool = False) -> str:
    key = ec.generate_private_key(curve or ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "laptop")]))
        .sign(key, hashes.SHA256())
    )
    enc = serialization.Encoding.PEM if pem else serialization.Encoding.DER
    return base64.b64encode(csr.public_bytes(enc)).decode()


# -- the pure checks


def test_check_csr_accepts_ec_p256_der_or_pem() -> None:
    got = m4.check_csr(csr_b64())
    assert got["key"] == "EC P-256" and len(got["spki_sha256"]) == 64
    assert m4.check_csr(csr_b64(pem=True))["key"] == "EC P-256"


@pytest.mark.parametrize(
    ("value", "why"),
    [
        (None, "missing"),
        ("not base64!", "not base64"),
        (base64.b64encode(b"hello").decode(), "does not parse"),
        ("p384", "not EC P-256"),
        ("tampered", "self-signature"),
    ],
)
def test_check_csr_refuses(value: str | None, why: str) -> None:
    if value == "p384":
        value = csr_b64(ec.SECP384R1())
    elif value == "tampered":
        der = bytearray(base64.b64decode(csr_b64()))
        der[-1] ^= 0x01  # the signature's last byte
        value = base64.b64encode(bytes(der)).decode()
    with pytest.raises(AcceptanceError, match=why):
        m4.check_csr(value)


def test_check_release() -> None:
    doc = {"release": RELEASE, "serving": "m4-8b", "manifest": {"podproxy_bundle": {"path": "p"}}}
    assert m4.check_release(doc, RELEASE, "8b") == []
    assert m4.check_release(None, RELEASE, "8b")
    assert any("m4-70b" in p for p in m4.check_release(doc, RELEASE, "70b"))
    assert any("--release" in p for p in m4.check_release(doc, "b" * 40, "8b"))
    assert any("P8" in p for p in m4.check_release({**doc, "manifest": {}}, None, "8b"))
    assert m4.check_release({"release": RELEASE}, None, "rehearse") == []  # m3 by default


def test_the_committed_m4_serving_files_pass_their_own_session() -> None:
    for phase in ("8b", "70b"):
        assert (
            m4.check_serving(serving(phase), phase, elastic_ip=EIP, earlier_months_micros=0) == []
        )
    wrong = m4.check_serving(serving("8b"), "70b", elastic_ip=EIP, earlier_months_micros=0)
    assert any("not exactly llama-3.3-70b-instruct-fp8" in p for p in wrong)
    other_ip = m4.check_serving(serving("8b"), "8b", elastic_ip="3.3.3.3", earlier_months_micros=0)
    assert any("gateway_egress_cidrs" in p for p in other_ip)


def test_monthly_cap_leaves_room_for_the_smoke_and_earlier_months() -> None:
    # $35 − $1.25 = $33.75 is the most the guard may allow in M4's first month.
    assert (
        m4.check_serving(
            serving("8b", monthly_cap_usd=33.75), "8b", elastic_ip=EIP, earlier_months_micros=0
        )
        == []
    )
    over = m4.check_serving(
        serving("8b", monthly_cap_usd=34), "8b", elastic_ip=EIP, earlier_months_micros=0
    )
    assert any("monthly_cap_usd" in p for p in over)
    # $10 spent in an earlier UTC month: the guard cannot see it, so at most $23.75.
    later = m4.check_serving(
        serving("8b", monthly_cap_usd=25), "8b", elastic_ip=EIP, earlier_months_micros=10_000_000
    )
    assert any("earlier UTC months" in p for p in later)


GOOD_FLAGS = {
    "p3_ssh_client": True,
    "p6_runpod_key": True,
    "p7_ssh_key_mode": "0o400",
    "p8_proxy_bundle": True,
    "p9_lease_credentials_mode": "0o400",
    "p10_lease_bucket": True,
    "mock_backend": False,
    "serving_yaml": "/etc/loom/serving/serving.yaml",
}


@pytest.mark.parametrize(
    ("flag", "value", "code"),
    [
        ("mock_backend", True, "P10"),
        ("p3_ssh_client", False, "P3"),
        ("p6_runpod_key", False, "P6"),
        ("p7_ssh_key_mode", "0o644", "P7"),
        ("p8_proxy_bundle", False, "P8"),
        ("p9_lease_credentials_mode", None, "P9"),
        ("p10_lease_bucket", False, "P10"),
    ],
)
def test_check_poolmgr_env(flag: str, value: Any, code: str) -> None:
    assert m4.check_poolmgr_env(GOOD_FLAGS, "8b") == []
    got = m4.check_poolmgr_env({**GOOD_FLAGS, flag: value}, "70b")
    assert len(got) == 1 and code in got[0]


def test_the_rehearsal_needs_the_mock_backend() -> None:
    assert m4.check_poolmgr_env({"mock_backend": True}, "rehearse") == []
    assert m4.check_poolmgr_env(GOOD_FLAGS, "rehearse")


def test_check_gateway_metrics() -> None:
    text = "\n".join(f"# HELP {n} x" for n in m4.GATEWAY_METRICS)
    assert m4.check_gateway_metrics(text) == []
    got = m4.check_gateway_metrics(text.replace("loom_gateway_stream_aborts_total", "x"))
    assert got == ["the gateway has no loom_gateway_stream_aborts_total (P4/P15)"]


def write_requests(d: Path, name: str = "chat-sharegpt-qwen3-8b.jsonl") -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text('{"prompt": "x"}\n')
    sha = hashlib.sha256((d / name).read_bytes()).hexdigest()
    (d / "manifest.json").write_text(json.dumps({name: sha}))


def test_check_request_sets(tmp_path: Path) -> None:
    d = tmp_path / "requests"
    assert m4.check_request_sets(d, "8b") == [f"{d / 'manifest.json'} is missing (P13)"]
    write_requests(d)
    assert m4.check_request_sets(d, "8b") == []
    assert m4.check_request_sets(d, "70b") == ["no fixed-1k-1k request set (P13)"]
    (d / "chat-sharegpt-qwen3-8b.jsonl").write_text("changed\n")
    assert "sha256" in m4.check_request_sets(d, "8b")[0]


@pytest.mark.parametrize(
    ("rehearsal", "enabled", "why"),
    [
        (None, False, "no rehearsal report"),
        ({"release": "b" * 40}, False, "for release"),
        ({"release": RELEASE, "session": {"c5b": {"cut_fired": False}}}, False, "not cut"),
        (
            {
                "release": RELEASE,
                "session": {"c5b": {"cut_fired": True, "bytes_at_cut": 7_000_000}},
            },
            False,
            "not under 6 MB",
        ),
        (
            {
                "release": RELEASE,
                "session": {"c5b": {"cut_fired": True, "bytes_at_cut": 5_999_999}},
            },
            True,
            "rehearsal cut",
        ),
    ],
)
def test_the_c5b_gate(rehearsal: dict[str, Any] | None, enabled: bool, why: str) -> None:
    got, reason = m4.c5b_gate("8b", RELEASE, rehearsal, None)
    assert got is enabled and why in reason


# -- C0 on the fakes


def box_ready(
    tmp_path: Path, ctx: SessionCtx, k: Kit, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A box on which C0 passes for `phase`."""
    acc = ctx.acceptance_dir
    acc.mkdir(parents=True, exist_ok=True)
    (acc / "release.json").write_text(
        json.dumps(
            {
                "release": RELEASE,
                "serving": f"m4-{phase}",
                "manifest": {"podproxy_bundle": {"path": "b"}},
            }
        )
    )
    gate = {"cut_fired": True, "bytes_at_cut": 2_000_000}
    (acc / "m4-rehearse.json").write_text(
        json.dumps({"release": RELEASE, "session": {"c5b": gate}})
    )
    (acc / "m4-8b.json").write_text(json.dumps({"release": RELEASE, "session": {"c5b": gate}}))
    for rel in m4.LAB_FILES:
        f = Path(ctx.args.lab_root) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("cell,ttft_p95\n")
    write_requests(Path(ctx.args.requests_dir), f"{m4.WORKLOAD[phase]}-set.jsonl")
    ctx.serving = serving(phase)
    k.runner.scripts["preflight"] = lambda args, stdin: json.dumps(GOOD_FLAGS)
    k.runner.scripts["list-pods"] = lambda args, stdin: "[]"
    k.platform.orgs = [("org-old", "m4 acceptance 1a2b")]  # the driver's own tenant
    monkeypatch.setattr(m4, "fetch_text", lambda url: "\n".join(m4.GATEWAY_METRICS))
    ctx.args.release = RELEASE
    ctx.args.c3_csr = csr_b64()
    ctx.args.selected = tuple(m4.select_items(phase, None))


CONFIRM = {"cap_usd": 35, "balance_usd": 23.5, "auto_pay_off": True, "auto_reload_off": True}


def test_c0_passes_and_records_m4s_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    assert ctx.c5b_enabled and ctx.report.session["c5b_gate"]["enabled"]
    assert res.numbers["release"] == RELEASE and res.numbers["balance_usd"] == 23.5
    assert res.numbers["runpod_pods"] == 0 and res.numbers["c3_csr"]["key"] == "EC P-256"
    assert res.numbers["plan"]["ok"] is True
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert start.started_at == T0  # before the first create
    # Nothing secret went into an argv: every exec is the script name or a CLI word.
    for call in k.runner.calls:
        assert "sk-" not in " ".join(call)


def test_c0_before_the_70b_records_the_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = "smoke-run-7", Decimal("0.93")
    answer_manual(
        ctx, k.clock, "c0", {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}, at=5
    )
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert start.fp8_smoke_run_id == "smoke-run-7" and start.smoke_micros == 930_000
    assert res.numbers["plan"]["m4_to_date_usd"] == "0.9300"
    assert res.numbers["plan"]["fp8_smoke_held_out"] is False


def mutate_live_row(ctx: SessionCtx, k: Kit) -> None:
    k.platform.add_row("stray", ready=True)


def mutate_other_org(ctx: SessionCtx, k: Kit) -> None:
    k.platform.orgs.append(("org-m3", "m3 acceptance tenant"))


def mutate_runpod(ctx: SessionCtx, k: Kit) -> None:
    k.runner.scripts["list-pods"] = lambda a, s: json.dumps([{"id": "zzz", "name": "loom-serve-x"}])


def mutate_hold(ctx: SessionCtx, k: Kit) -> None:
    k.platform.pools[ctx.model] = {"state": "unavailable", "reason": "crash_loop"}


def mutate_mode(ctx: SessionCtx, k: Kit) -> None:
    (ctx.acceptance_dir / "release.json").write_text(
        json.dumps({"release": RELEASE, "serving": "m3"})
    )


def mutate_csr(ctx: SessionCtx, k: Kit) -> None:
    ctx.args.c3_csr = csr_b64(ec.SECP384R1())


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (mutate_live_row, "live serving_pods"),
        (mutate_other_org, "other org"),
        (mutate_runpod, "RunPod lists 1 pod"),
        (mutate_hold, "held (crash_loop)"),
        (mutate_mode, "serving mode m3"),
        (mutate_csr, "not EC P-256"),
    ],
)
def test_c0_refuses_before_asking_the_operator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate: Callable[[SessionCtx, Kit], None],
    why: str,
) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    mutate(ctx, k)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any(why in n for n in res.notes), res.notes
    assert not ctx.report.manual  # refused before the MANUAL step
    assert not (ctx.acceptance_dir / START_FILE).exists()


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({**CONFIRM, "cap_usd": 25}, "cap is $25"),
        ({**CONFIRM, "balance_usd": 40}, "balance $40"),
        ({**CONFIRM, "auto_pay_off": False}, "not confirmed"),
        ({"cap_usd": 35}, "lacks"),
        (None, "no answer within 300 s"),
    ],
)
def test_c0_refuses_on_the_operators_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | None, why: str
) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    if answer is not None:
        answer_manual(ctx, k.clock, "c0", answer, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any(why in n for n in res.notes), res.notes
    assert not (ctx.acceptance_dir / START_FILE).exists()


def test_the_70b_c0_refuses_without_the_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b")
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("--fp8-smoke" in n for n in res.notes)


def test_the_rehearsal_c0_needs_no_runpod_and_no_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="rehearse")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    (ctx.acceptance_dir / "release.json").write_text(
        json.dumps({"release": RELEASE, "serving": "m3"})
    )
    k.runner.scripts["preflight"] = lambda args, stdin: json.dumps({"mock_backend": True})
    k.runner.scripts.pop("list-pods")
    ctx.serving = ServingConfig.model_validate(
        yaml.safe_load((DEPLOY / "serving.m3.yaml").read_text())
    )
    ctx.args.selected = tuple(m4.select_items("rehearse", None))
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    assert not ctx.report.manual and not (ctx.acceptance_dir / START_FILE).exists()
