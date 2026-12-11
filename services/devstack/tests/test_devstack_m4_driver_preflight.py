"""`loom-m4-acceptance`'s C0 (docs/phase1-m4-spec.md §4 C0, §3 steps 1 and 4): the
release and its serving mode, the serving file as §3 has it (against the committed M4
templates), the poolmgr container's prerequisites as booleans, the lease writer check,
the gateway's P4/P15 metrics, the Lab files and request sets (C10's inputs: the set, its
3 repetitions and §5's window, the Lab row's rate), no live pod, no hold, no other org's
key, RunPod empty, the rehearsal of this release, the 8B before the 70B, the C5b gate,
C3's CSR, the FP8 smoke runs before the 70B, the plan, the operator's MANUAL
confirmation, and M4's start written only when everything passed. All on fakes.
"""

from __future__ import annotations

import base64
import datetime as dt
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
from devstack_m4_c18_kit import FakeBilling
from devstack_m4_driver_kit import T0, Kit, answer_manual, make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack import m4_c18 as c18m
from loom_devstack import m4_items_load as load
from loom_devstack import m4_lab, m4_local, m4_requests
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import START_FILE, M4Start, PodRow, SessionCtx, SmokeRun
from loom_platform.serving import ServingConfig

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "deploy"
EIP = "44.212.10.20"
RELEASE = "a" * 40
PUBLIC = "https://api.example.test/v1"  # box_args' domain


def items_of(phase: str, **status: str) -> list[dict[str, Any]]:
    """A report's `items` as `M4Report.to_json` writes them: every item of the phase (C14's
    renewal half too in a paid session) PASS unless `status` says otherwise."""
    order = m4.run_order(phase) + ([m4.RENEWAL] if phase in ("8b", "70b") else [])
    return [
        {"item": i, "title": i, "status": status.get(i, "PASS"), "numbers": {}, "notes": []}
        for i in order
    ]


# The serving account's balance the billing fake answers in these C0 tests: above the
# 70B's plan ($23.87 at $9.24/h since 2026-12-11; C0 refuses a balance under the plan)
# and at most $50 (P5). It was 23.5 while the 70B's plan was $21.75.
BALANCE = "24.5"

GOOD_CUT = {"cut_fired": True, "bytes_at_cut": 2_000_000, "bytes_source": "gateway_log"}


def report_doc(phase: str, cut: dict[str, Any] | None = None, **status: str) -> dict[str, Any]:
    """A session report as the driver writes it: every item PASS unless `status` says
    otherwise, `passed` as the driver computes it, the C5b record of the gate."""
    items = items_of(phase, **status)
    for i in items:  # the session that started M4 at T0 recorded its balance there (the
        # billing fake's balance: nothing billed since, so a C0 baselined on it settles)
        if i["item"] == "c0" and phase in ("8b", "70b"):
            i["numbers"] = {"m4_started_at": T0.isoformat(), "balance_usd": BALANCE}
    return {
        "driver": "loom-m4-acceptance",
        "phase": phase,
        "model": m4.MODEL_OF[phase],
        "release": RELEASE,
        "started_at": (T0 - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "passed": all(i["status"] == "PASS" for i in items),
        "stop": None,
        "items": items,
        "session": {"c5b": dict(GOOD_CUT if cut is None else cut), "gateway_url": PUBLIC},
    }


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
        # §9 Q24: the guard is exactly the M4 guard, $29.50 (the user's answer of 2026-12-11).
        assert serving(phase).spend.monthly_cap_usd == float(m4.SERVING_GUARD_USD) == 29.5
        assert (
            m4.check_serving(serving(phase), phase, elastic_ip=EIP, earlier_months_micros=0) == []
        )
    wrong = m4.check_serving(serving("8b"), "70b", elastic_ip=EIP, earlier_months_micros=0)
    assert any("not exactly llama-3.3-70b-instruct-fp8" in p for p in wrong)
    other_ip = m4.check_serving(serving("8b"), "8b", elastic_ip="3.3.3.3", earlier_months_micros=0)
    assert any("gateway_egress_cidrs" in p for p in other_ip)


def test_the_guard_must_be_exactly_29_50_and_counts_earlier_months() -> None:
    # §9 Q24 (the user's answer of 2026-12-11): the guard is exactly $29.50. Before it, C0
    # took any guard up to the cap less two smoke caps ($32.50 at the $35 cap): a higher
    # or a lower value is now refused, so the check is stricter than before.
    def check(cap: float, earlier: int = 0) -> list[str]:
        return m4.check_serving(
            serving("8b", monthly_cap_usd=cap), "8b", elastic_ip=EIP, earlier_months_micros=earlier
        )

    assert check(29.5) == []
    for other in (29.49, 29.51, 32.5, 50, 1):
        problems = check(other)
        assert any("monthly_cap_usd" in p and "not the M4 guard $29.50" in p for p in problems), (
            other,
            problems,
        )
    # $10 spent in an earlier UTC month: the guard cannot see it, so it may be at most
    # $19.50; and it must be $29.50. Both checks apply, so no file passes in such a month.
    later = check(29.5, earlier=10_000_000)
    assert any("earlier UTC months" in p for p in later), later
    lowered = check(19.5, earlier=10_000_000)
    assert any("not the M4 guard" in p for p in lowered), lowered
    assert not any("earlier UTC months" in p for p in lowered), lowered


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


def write_lab_set(
    d: Path,
    phase: str,
    *,
    reps: int = 3,
    window: tuple[float, float, float] | None = None,
    rate: float | None = None,
    workload: str | None = None,
    source_commit: str | None = RELEASE,
) -> None:
    """A `loom-m4-requests/1` set for `phase` as C10 reads it (`m4_requests.load_set`): the
    Lab row's rate, §5's window and 3 repetitions unless overridden (two requests a
    repetition: C0 reads the layout, not the load), built from `source_commit`."""
    d.mkdir(parents=True, exist_ok=True)
    duration, warmup, drain = window or load.LAB_WINDOW[phase]
    lines, meta = [], []
    for rep in range(reps):
        for i in range(2):
            row = {
                "rep": rep,
                "i": i,
                "request_id": f"r{rep}-{i}",
                "arrival_s": 50.0 + i,
                "warmup": False,
                "endpoint": "chat",
                "expected_prompt_tokens": 1,
                "max_tokens": 16,
                "meta": {},
                "body": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "x"}],
                    "max_tokens": 16,
                },
            }
            lines.append(json.dumps(row))
        meta.append({"rep": rep, "seed": 100 + rep, "requests": 2})
    data = ("\n".join(lines) + "\n").encode()
    name = m4_requests.set_file(phase)
    (d / name).write_bytes(data)
    info = {
        "file": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "workload": workload or load.LAB[phase].workload,
        "rate_req_s": rate if rate is not None else load.lab_figures(phase, [REPO]).rate_req_s,
        "duration_s": duration,
        "warmup_s": warmup,
        "drain_timeout_s": drain,
        "repetitions": reps,
        "reps": meta,
    }
    doc = json.dumps(
        {"format": m4_requests.FORMAT, "source_commit": source_commit, "sets": {phase: info}}
    ).encode()
    (d / "sets.json").write_bytes(doc)
    manifest = {name: info["sha256"], "sets.json": hashlib.sha256(doc).hexdigest()}
    (d / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize("phase", ["8b", "70b"])
def test_check_load_inputs_passes_a_set_as_c10_reads_it(phase: str, tmp_path: Path) -> None:
    write_lab_set(tmp_path, phase)
    assert load.check_load_inputs(tmp_path, phase, [REPO]) == []


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"reps": 2}, "2 repetitions, not the Lab's 3"),
        ({"window": (180.0, 30.0, 90.0)}, "not §5's (255.0, 45.0, 60.0)"),
        ({"rate": 2.449}, "not the Lab row's 2.2133"),
        ({"workload": "fixed-1k-1k"}, "workload 'fixed-1k-1k', not chat-sharegpt"),
    ],
)
def test_check_load_inputs_refuses_what_c10_would(
    tmp_path: Path, over: dict[str, Any], why: str
) -> None:
    write_lab_set(tmp_path, "8b", **over)
    got = load.check_load_inputs(tmp_path, "8b", [REPO])
    assert any(why in p for p in got), got


def test_check_load_inputs_refuses_a_missing_set_or_lab_row(tmp_path: Path) -> None:
    write_lab_set(tmp_path, "8b")
    got = load.check_load_inputs(tmp_path, "70b", [REPO])  # no 70B set in sets.json
    assert any("has no set for phase '70b'" in p for p in got), got
    got = load.check_load_inputs(tmp_path, "8b", [tmp_path / "nowhere"])
    assert any("Lab row 8b" in p and "P12" in p for p in got), got


def test_check_request_sets(tmp_path: Path) -> None:
    """C0's P13 check is `m4_requests.verify` (every file's sha256), the phase's set (the
    rehearsal's is the 8B's) and the sets' `source_commit` against the release."""
    d = tmp_path / "requests"
    got = m4.check_request_sets(d, "8b", RELEASE)
    assert len(got) == 1 and "manifest.json" in got[0] and "(P13)" in got[0]
    write_lab_set(d, "8b")
    assert m4.check_request_sets(d, "8b", RELEASE) == []
    assert m4.check_request_sets(d, "rehearse", RELEASE) == []
    assert m4.check_request_sets(d, "rehearse", None) == []  # a local rehearsal: no release
    assert m4.check_request_sets(d, "70b", RELEASE) == [
        "no fixed-1k-1k-70b.jsonl request set (P13)"
    ]
    got = m4.check_request_sets(d, "8b", "b" * 40)
    assert got == [
        f"the request sets were built from {RELEASE[:12]}, not the release {'b' * 12} (P13)"
    ]
    (d / "chat-sharegpt-8b.jsonl").write_text("changed" + chr(10))
    got = m4.check_request_sets(d, "8b", RELEASE)
    assert len(got) == 1 and "sha256" in got[0], got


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
                "session": {"c5b": {**GOOD_CUT, "bytes_at_cut": 5_999_999}},
            },
            True,
            "rehearsal cut",
        ),
        # Missing or estimated bytes never open the gate (§9 Q11).
        (
            {"release": RELEASE, "session": {"c5b": {**GOOD_CUT, "bytes_at_cut": None}}},
            False,
            "not measured",
        ),
        (
            {"release": RELEASE, "session": {"c5b": {"cut_fired": True}}},
            False,
            "not measured",
        ),
        (
            {"release": RELEASE, "session": {"c5b": {**GOOD_CUT, "bytes_source": "estimate"}}},
            False,
            "not the gateway's",
        ),
        (
            {"release": RELEASE, "session": {"c5b": {**GOOD_CUT, "bytes_at_cut": True}}},
            False,
            "not measured",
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
    (acc / "m4-rehearse.json").write_text(json.dumps(report_doc("rehearse")))
    (acc / "m4-8b.json").write_text(json.dumps(report_doc("8b")))
    for rel in m4_lab.LAB_FILES:
        f = Path(ctx.args.lab_root) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes((REPO / rel).read_bytes())
    write_lab_set(Path(ctx.args.requests_dir), "8b" if phase == "rehearse" else phase)
    ctx.serving = serving(phase)
    k.runner.scripts["preflight"] = lambda args, stdin: json.dumps(GOOD_FLAGS)
    k.runner.scripts["list-pods"] = lambda args, stdin: "[]"
    k.runner.scripts["lease-check"] = lambda args, stdin: json.dumps(LEASE_OK)
    FakeBilling(k, balance=BALANCE)  # §9 Q16: C0 reads the balance itself
    k.platform.orgs = [("org-old", "m4 acceptance 1a2b")]  # the driver's own tenant
    monkeypatch.setattr(m4, "fetch_text", lambda url: "\n".join(m4.GATEWAY_METRICS))
    ctx.args.release = RELEASE
    ctx.args.c3_csr = csr_b64()
    ctx.args.selected = tuple(m4.select_items(phase, None))
    if phase == "70b" and not ctx.start.fp8_smoke_starts:
        # The start the check before an FP8 smoke run allowed on this release at T0: every
        # counted run must answer one (§9 answer 21, `M4Start.start_problems`).
        ctx.start = ctx.start.with_start(m4.SmokeStart(RELEASE, T0))


CONFIRM = {
    "cap_usd": 52.50,
    "auto_pay_off": True,
    "auto_reload_off": True,
    "no_top_up": True,
}
LEASE_OK = {
    "caller": "user/loom-poolmgr-lease-writer",
    "credentials_method": "shared-credentials-file",
    "steps": {"put": "ok", "get": "ok", "delete": "ok", "delete_again": "ok"},
    "problems": [],
}


PASS_EVENTS: list[dict[str, Any]] = [
    {"kind": "engine_started", "cell": "vllm"},
    {"kind": "quality", "cell": "vllm"},
    {"kind": "engine_started", "cell": "vllm-fp8"},
    {"kind": "quality", "cell": "vllm-fp8"},
    {
        "kind": "gate",
        "cell": "vllm-fp8",
        "baseline": "vllm",
        "decision": "pass",
        "blocked": False,
        "reasons": ["gsm8k: within limits", "divergence: mean KL 0.0100 nats", "sanity: ok"],
    },
]
# A failed run: the FP8 cell's eval failed, so its gate is inconclusive with no divergence.
FAIL_EVENTS: list[dict[str, Any]] = [
    *PASS_EVENTS[:3],
    {"kind": "quality_failed", "cell": "vllm-fp8", "error": "eval job failed"},
    {
        "kind": "gate",
        "cell": "vllm-fp8",
        "baseline": "vllm",
        "decision": "inconclusive",
        "blocked": True,
        "reasons": ["candidate eval failed: eval job failed"],
    },
]


def smoke_record(
    tmp_path: Path,
    run_id: str = "smoke-run-7",
    *,
    commit: str | None = RELEASE,
    passed: bool = True,
    usd: str = "0.93",
    dirty: bool | None = False,
    events: list[dict[str, Any]] | None = None,
    status: str | None = None,
    started: dt.datetime | None = None,
) -> Path:
    """A counted FP8 smoke run's run-record.json, written by the bench's own writer
    (loom_bench.run_record.write_run_record), so the driver reads the bench's real shape.
    `started`: when the run began (default T0 + 1 h); it ended 50 minutes later."""
    import uuid

    from loom_bench.run_record import write_run_record

    run_dir = tmp_path / f"bench-{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    path = write_run_record(
        run_dir,
        experiment_id=uuid.uuid5(uuid.NAMESPACE_URL, run_id),
        experiment="runpod-smoke-fp8",
        git_sha=commit,
        git_dirty=dirty,
        status=status or ("completed" if passed else "failed"),
        reason=None,
        spent_micros=int(Decimal(usd) * 1_000_000),
        events=events if events is not None else (PASS_EVENTS if passed else FAIL_EVENTS),
        started_at=started or T0 + dt.timedelta(hours=1),
        ended_at=(started or T0 + dt.timedelta(hours=1)) + dt.timedelta(minutes=50),
    )
    doc = json.loads(path.read_text())
    doc["experiment_id"] = run_id  # a readable id for the tests
    path.write_text(json.dumps(doc))
    return path


def allowed(*hours: float, release: str = RELEASE) -> M4Start:
    """M4 started at T0, and the check before an FP8 smoke run allowed a start on
    `release` at each of T0 + `hours`."""
    return M4Start(
        started_at=T0,
        fp8_smoke_starts=[m4.SmokeStart(release, T0 + dt.timedelta(hours=h)) for h in hours],
    )


def test_c0_passes_and_records_m4s_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    assert ctx.c5b_enabled and ctx.report.session["c5b_gate"]["enabled"]
    assert res.numbers["release"] == RELEASE and res.numbers["balance_usd"] == BALANCE
    # No baseline yet: this read becomes it, recorded as not checked (C18's identity is).
    assert res.numbers["balance_read"]["settled"] is None
    assert res.numbers["balance_read"]["basis"] == c18m.NO_BASELINE
    assert res.numbers["runpod_pods"] == 0 and res.numbers["c3_csr"]["key"] == "EC P-256"
    assert res.numbers["plan"]["ok"] is True
    # The lease writer as the user: its name, never the ARN with the account id.
    assert res.numbers["lease_writer"]["caller"] == "user/loom-poolmgr-lease-writer"
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert start.started_at == T0  # before the first create
    # §4 C18: the first paid C0's balance is the teardown's baseline (kept once set).
    assert start.balance_baseline_usd == Decimal(BALANCE) and start.balance_baseline_at == T0
    # Nothing secret went into an argv: every exec is the script name or a CLI word.
    for call in k.runner.calls:
        assert "sk-" not in " ".join(call)


def test_c0_before_the_70b_records_the_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    answer_manual(
        ctx, k.clock, "c0", {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}, at=5
    )
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    began = T0 + dt.timedelta(hours=1)
    assert start.fp8_smoke_runs == [
        SmokeRun(
            "smoke-run-7",
            Decimal("0.93"),
            commit=RELEASE,
            passed=True,
            started_at=began,
            ended_at=began + dt.timedelta(minutes=50),
        )
    ]
    assert start.release_pass(RELEASE) is not None and start.smoke_micros == 930_000
    assert res.numbers["fp8_smoke_passed_on_release"] == "smoke-run-7"
    assert res.numbers["plan"]["m4_to_date_usd"] == "0.9300"
    # One counted run may still start, for a new 70B release (§9 answer 21): its $1.25
    # stays held out of the 70B's open cap, $52.50 - $0.93 - $1.25 = $50.32.
    assert res.numbers["plan"]["fp8_smoke_held_out"] is True
    assert res.numbers["plan"]["open_cap_usd"] == "50.3200"
    assert ctx.start.smoke_runs_left == 1


def test_c0_before_the_70b_records_a_retried_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a failed first run and a passed retry both count in M4-to-date. Each answered
    its own allowed start (T0 and T0 + 2 h)."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=allowed(0, 2))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [
        str(smoke_record(tmp_path, "smoke-run-7", passed=False, usd="1.19")),
        str(smoke_record(tmp_path, "smoke-run-8", started=T0 + dt.timedelta(hours=3))),
    ]
    answer_manual(
        ctx, k.clock, "c0", {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}, at=5
    )
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert [r.run_id for r in start.fp8_smoke_runs] == ["smoke-run-7", "smoke-run-8"]
    assert res.numbers["plan"]["m4_to_date_usd"] == "2.1200"
    assert res.numbers["plan"]["open_cap_usd"] == "50.3800"  # 52.50 - 2.12


def test_c0_refuses_a_third_smoke_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [SmokeRun("smoke-run-1", Decimal("1.2")), SmokeRun("smoke-run-2", Decimal("1.1"))]
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0, fp8_smoke_runs=runs))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = ["smoke-run-3"], [Decimal("0.93")]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("at most 2" in n for n in res.notes), res.notes
    assert not ctx.report.manual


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


def mutate_no_rehearsal(ctx: SessionCtx, k: Kit) -> None:
    (ctx.acceptance_dir / "m4-rehearse.json").unlink()


def mutate_old_rehearsal(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-rehearse.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "release": "b" * 40}))


def mutate_failed_rehearsal(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-rehearse.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({**doc, "passed": False, "items": items_of("rehearse", c10="FAIL")}))


def mutate_lab_rate(ctx: SessionCtx, k: Kit) -> None:
    write_lab_set(Path(ctx.args.requests_dir), "8b", rate=2.449)


def mutate_lab_reps(ctx: SessionCtx, k: Kit) -> None:
    write_lab_set(Path(ctx.args.requests_dir), "8b", reps=1)


def mutate_lease_writer(ctx: SessionCtx, k: Kit) -> None:
    doc = {**LEASE_OK, "caller": "assumed-role/loom-platform/i-0"}
    doc["problems"] = [f"the caller is {doc['caller']}, not the IAM user"]
    k.runner.scripts["lease-check"] = lambda a, s: json.dumps(doc)


def mutate_no_eip(ctx: SessionCtx, k: Kit) -> None:
    ctx.args.elastic_ip = None


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (mutate_live_row, "live serving_pods"),
        (mutate_other_org, "other org"),
        (mutate_runpod, "RunPod lists 1 pod"),
        (mutate_hold, "held (crash_loop)"),
        (mutate_mode, "serving mode m3"),
        (mutate_csr, "not EC P-256"),
        (mutate_no_rehearsal, "no rehearsal report"),
        (mutate_old_rehearsal, "rehearsal report is for release bbbbbbbbbbbb"),
        (mutate_failed_rehearsal, "m4-rehearse.json: the session did not pass: c10 FAIL"),
        (mutate_lab_rate, "not the Lab row's"),
        (mutate_lab_reps, "1 repetitions, not the Lab's 3"),
        (mutate_lease_writer, "lease writer (P9): the caller is"),
        (mutate_no_eip, "--elastic-ip"),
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


def test_a_paid_c0_without_the_rehearsal_refuses_before_runpod_or_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§4 C0, §3 step 1: no paid pod on a release that was never rehearsed; nothing is
    asked of the operator and M4 does not start."""
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    mutate_no_rehearsal(ctx, k)
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("no rehearsal report" in n for n in res.notes)
    assert not ctx.report.manual and k.clock.t == 0
    assert not (ctx.acceptance_dir / START_FILE).exists()
    assert ctx.c5b_enabled is False  # the gate is still reported


def mutate_no_8b(ctx: SessionCtx, k: Kit) -> None:
    (ctx.acceptance_dir / "m4-8b.json").unlink()


def mutate_failed_8b(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-8b.json"
    path.write_text(json.dumps(report_doc("8b", c12="FAIL")))


def mutate_8b_passed_false(ctx: SessionCtx, k: Kit) -> None:
    """Items all PASS but the report records no pass: refused (never looser than the old
    rule, which read `passed`)."""
    path = ctx.acceptance_dir / "m4-8b.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "passed": False}))


def mutate_8b_stopped(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-8b.json"
    path.write_text(json.dumps({**report_doc("8b"), "stop": {"reason": "time_box"}}))


def mutate_8b_wrong_phase(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-8b.json"
    path.write_text(json.dumps({**report_doc("8b"), "phase": "rehearse"}))


def mutate_8b_other_release(ctx: SessionCtx, k: Kit) -> None:
    path = ctx.acceptance_dir / "m4-8b.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "release": "c" * 40}))


def mutate_no_start(ctx: SessionCtx, k: Kit) -> None:
    ctx.start = M4Start()


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (mutate_no_8b, "no 8B report"),
        (mutate_failed_8b, "the session did not pass: c12 FAIL"),
        (mutate_8b_passed_false, "the report does not record a pass"),
        (mutate_8b_stopped, "stopped (time_box)"),
        (mutate_8b_wrong_phase, "not 8b"),
        (mutate_8b_other_release, "m4-8b.json is for release cccccccccccc"),
        (mutate_no_start, "has no started_at"),
    ],
)
def test_the_70b_c0_refuses_without_a_passed_8b_and_m4s_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate: Callable[[SessionCtx, Kit], None],
    why: str,
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    mutate(ctx, k)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any(why in n for n in res.notes), res.notes
    assert not ctx.report.manual


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({**CONFIRM, "cap_usd": 25}, "cap_usd is $25"),
        # §9 Q23: the driver's cap and the user's M4 total are one number, $52.50; the
        # old cap ($35) and the old total ($48) are refused.
        ({**CONFIRM, "cap_usd": 35}, "cap_usd is $35, not the driver's $52.50"),
        ({**CONFIRM, "cap_usd": 48}, "cap_usd is $48, not the driver's $52.50"),
        ({**CONFIRM, "auto_pay_off": False}, "not confirmed"),
        # P5: a top-up would make the $50 bound per session, not for M4.
        ({**CONFIRM, "no_top_up": False}, "not confirmed"),
        ({"cap_usd": 52.50}, "lacks"),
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


@pytest.mark.parametrize("balance", ["50", "40", "29.50"])
def test_c0_takes_a_serving_balance_up_to_50(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, balance: str
) -> None:
    # The user's decision of 2026-12-04 (spec §9 Q8, P5): the balance may be up to $50, above
    # what the guard lets the manager spend ($29.50); it is a backstop, not the bound. The
    # driver reads it (§9 Q16), the operator no longer types it.
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    FakeBilling(k, balance=balance)
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    assert res.numbers["balance_usd"] == balance
    # The open cap before the first session: $52.50 less two smoke caps held out.
    assert res.numbers["plan"]["open_cap_usd"] == "50.0000"
    assert (ctx.acceptance_dir / START_FILE).exists()


@pytest.mark.parametrize(("balance", "ok"), [("23.8700", True), ("23.8699", False)])
def test_the_70b_c0_needs_a_balance_of_at_least_the_sessions_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, balance: str, ok: bool
) -> None:
    # P5: RunPod stops the pods when the balance runs out, so C0 takes no less than the
    # session's own plan: on the 70B its box and a lease, 9300 s x $9.24/h = $23.87
    # (§6; above the reaper's tail, $23.10).
    start = M4Start(started_at=T0, balance_baseline_usd=Decimal(balance), balance_baseline_at=T0)
    ctx, k = make_ctx(tmp_path, phase="70b", start=start)
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    FakeBilling(k, balance=balance)  # nothing billed since the baseline: settled
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    confirm = {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}
    answer_manual(ctx, k.clock, "c0", confirm, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.numbers["plan"]["estimate_usd"] == "23.8700"
    if ok:
        assert res.status == "PASS", res.notes
    else:
        assert res.status == "FAIL"
        assert any("< the session's plan $23.8700" in n for n in res.notes), res.notes
        # §9 answer 21: the driver keeps the smoke runs it was given, a failed C0 too.
        kept = M4Start.load(ctx.acceptance_dir / START_FILE)
        assert [r.run_id for r in kept.fp8_smoke_runs] == ["smoke-run-7"]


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


# -- rehearse --local (m4_local): the dev compose stack


def test_a_local_rehearsal_c0_needs_no_release_json_and_notes_other_orgs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dev stack has no loom-deploy (no release.json), runs the local provider under
    LOOM_ENV=dev, and may hold M1's and M2's tenants: C0 passes and notes them."""
    ctx, k = make_ctx(tmp_path, phase="rehearse", local=True, release=None)
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    (ctx.acceptance_dir / "release.json").unlink()
    ctx.args.release = None
    k.runner.scripts["preflight"] = lambda args, stdin: json.dumps(
        {"mock_backend": False, "dev_env": True, "serving_yaml": "/loom-config/serving.yaml"}
    )
    k.runner.scripts.pop("list-pods")
    k.platform.orgs = [("org-m1", "m1 tenant"), ("org-m4", "m4 acceptance 1a2b")]
    ctx.serving = ServingConfig.model_validate(
        yaml.safe_load((REPO / "config" / "serving.yaml").read_text())
    )
    ctx.args.selected = tuple(m4.select_items("rehearse", None))
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    assert res.numbers["local"] is True and ctx.report.release is None
    assert any("1 other org(s)" in n and "not refused" in n for n in res.notes)
    # Without --local the same box refuses (no release.json, no mock flag, another org).
    ctx2, k2 = make_ctx(tmp_path / "box", phase="rehearse")
    box_ready(tmp_path / "box", ctx2, k2, "8b", monkeypatch)
    (ctx2.acceptance_dir / "release.json").unlink()
    k2.runner.scripts["preflight"] = k.runner.scripts["preflight"]
    k2.platform.orgs = k.platform.orgs
    ctx2.serving = ctx.serving
    ctx2.args.selected = ctx.args.selected
    res2 = m4.run_item(ctx2, "c0", m4.c0)
    assert res2.status == "FAIL"
    assert any("release.json is missing" in n for n in res2.notes)
    assert any("needs the mock backend" in n for n in res2.notes)
    assert any("other org(s) hold an unrevoked API key" in n for n in res2.notes)


def test_a_paid_c0_refuses_a_local_rehearsal_report() -> None:
    box = report_doc("rehearse")
    local = {**box, "session": {**box["session"], "local": True}}
    got = m4.check_rehearsal(local, RELEASE, "example.test")
    assert got == ["the rehearsal report is a local one (--local, the dev stack), not the box's"]
    assert m4.check_rehearsal(box, RELEASE, "example.test") == []


@pytest.mark.parametrize("dropped", [("c10",), ("c11",), ("c10", "c11", "c18")])
def test_a_paid_c0_refuses_a_rehearsal_that_skipped_items(dropped: tuple[str, ...]) -> None:
    """Every rehearsal item must be in the report and PASS: a `rehearse --only c1` report
    (no C10 with both paths and their preflights, no C11) does not open a paid session."""
    doc = report_doc("rehearse")
    doc["items"] = [i for i in doc["items"] if i["item"] not in dropped]
    got = m4.check_rehearsal(doc, RELEASE, "example.test")
    assert got == [
        f"m4-rehearse.json: the session is incomplete: not run at all:"
        f" {', '.join(sorted(dropped))}: rerun the session"
    ]


@pytest.mark.parametrize(
    "gateway", ["http://gateway:8080/v1", "http://localhost:18080/v1", None, PUBLIC + "/"]
)
def test_a_paid_c0_refuses_a_rehearsal_that_skipped_the_public_url(gateway: str | None) -> None:
    """§3 step 1: the rehearsal's C5a and C5b go through Caddy, Docker's NAT and the
    public URL, the path the paid runs use; a report that went elsewhere (or does not say)
    cannot gate the paid C5b."""
    doc = report_doc("rehearse")
    doc["session"]["gateway_url"] = gateway
    got = m4.check_rehearsal(doc, RELEASE, "example.test")
    assert got == [f"the rehearsal went through {gateway}, not the public URL {PUBLIC} (§3 step 1)"]


def test_c0_refuses_a_rehearsal_through_the_internal_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    path = ctx.acceptance_dir / "m4-rehearse.json"
    doc = json.loads(path.read_text())
    doc["session"]["gateway_url"] = "http://gateway:8080/v1"
    path.write_text(json.dumps(doc))
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("not the public URL" in n for n in res.notes)
    assert not ctx.report.manual


@pytest.mark.parametrize(
    "argv",
    [
        ["rehearse", "--domain", "example.org", "--gateway-url", "http://gateway:8080/v1"],
        ["rehearse", "--gateway-url=http://gateway:8080/v1"],
    ],
)
def test_the_box_rehearsal_refuses_another_gateway_url(argv: list[str]) -> None:
    """`--gateway-url` is `--local`'s: the box's rehearsal must measure the public path."""
    with pytest.raises(SystemExit) as e:
        m4.main(argv)
    assert e.value.code == 2


def test_the_box_rehearsal_records_its_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report says which URL the session used (`box_ctx`), as C0 reads it back."""
    import redis as redis_lib

    from loom_devstack import acceptance, m4_session

    def no_docker(*a: Any, **kw: Any) -> str:
        raise AssertionError("no docker in this test")

    monkeypatch.setattr(m4_session.PoolmgrExec, "module", no_docker)
    monkeypatch.setattr(acceptance, "Db", lambda url: object())
    monkeypatch.setattr(redis_lib.Redis, "from_url", classmethod(lambda cls, url: object()))
    args = m4.parser().parse_args(["rehearse", "--domain", "example.test", "--project", "p"])
    m4.resolve_defaults(args)
    ctx = m4.box_ctx(args, "rehearse")
    assert ctx.report.session["gateway_url"] == PUBLIC == ctx.stack.gateway


def test_local_is_the_rehearsals_only_and_takes_the_dev_stacks_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("LOOM_ACCEPT_GATEWAY_URL", "LOOM_ACCEPT_DATABASE_URL", "LOOM_ACCEPT_REDIS_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_GATEWAY_PORT", "18080")
    monkeypatch.setenv("LOOM_GATEWAY_METRICS_PORT", "19100")
    monkeypatch.setenv("LOOM_PG_PORT", "25432")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "loom-ci")
    args = m4.parser().parse_args(["rehearse", "--local"])
    m4.resolve_defaults(args)
    assert args.gateway_url == "http://localhost:18080/v1"
    assert args.gateway_metrics == "http://localhost:19100/metrics"
    assert args.database_url == "postgresql://loom:loom@localhost:25432/loom_platform"
    assert args.project == "loom-ci"
    assert args.acceptance_dir == "results/m4-acceptance"
    assert Path(args.requests_dir) == Path("results/m4-acceptance/requests")
    assert Path(args.lab_root) == m4_lab.REPO_ROOT
    box = m4.parser().parse_args(["rehearse", "--domain", "example.org"])
    m4.resolve_defaults(box)
    assert (box.gateway_url, box.gateway_metrics, box.lab_root) == (
        None,
        "http://gateway:9100/metrics",
        "/app",
    )
    assert box.acceptance_dir == str(m4.ACCEPTANCE_DIR)
    with pytest.raises(SystemExit) as e:
        m4.parser().parse_args(["run", "--phase", "8b", "--local"])
    assert e.value.code == 2


def test_the_standin_request_set_is_built_once_and_reads_as_the_8bs(tmp_path: Path) -> None:
    d = tmp_path / "requests"
    got = m4_local.ensure_request_set(d, m4_lab.REPO_ROOT)
    assert got["standin"] is True and got["file"] == "chat-sharegpt-8b.jsonl"
    assert got["rate_req_s"] == pytest.approx(load.lab_figures("8b", [REPO]).rate_req_s)
    assert m4.check_request_sets(d, "rehearse", None) == []
    rset = m4_requests.load_set(d, "8b")
    assert len(rset.reps) == 3 and load.plan_reps(rset, rehearsal=True)[0].requests
    assert len(load.sample_substrings(rset.reps[0].requests)) == load.SUBSTRINGS  # for C12
    before = (d / "manifest.json").read_bytes()
    assert m4_local.ensure_request_set(d, m4_lab.REPO_ROOT) == {"standin": False, "dir": str(d)}
    assert (d / "manifest.json").read_bytes() == before


DEV_FLAGS = {"mock_backend": False, "dev_env": True, "serving_yaml": "/loom-config/serving.yaml"}


def dev_serving() -> ServingConfig:
    return ServingConfig.model_validate(
        yaml.safe_load((REPO / "config" / "serving.yaml").read_text())
    )


def test_local_prepare_stops_an_earlier_runs_mock_pods(tmp_path: Path) -> None:
    ctx, k = make_ctx(tmp_path, phase="rehearse", local=True)
    k.platform.add_row("mock-old", ready=True)
    k.runner.scripts["preflight"] = lambda args, stdin: json.dumps(DEV_FLAGS)
    ctx.serving = dev_serving()
    ctx.args.requests_dir = str(tmp_path / "requests")
    m4.local_prepare(ctx)
    assert ctx.report.session["local"] is True
    assert ctx.report.session["cleared_mock_pods"] == ["mock-old"]
    assert ctx.report.session["request_set"]["standin"] is True
    assert not ctx.live_rows()
    assert k.runner.cli_count("stop") == 1


@pytest.mark.parametrize(
    ("flags", "provider", "why"),
    [
        (GOOD_FLAGS, "runpod", "neither the mock backend nor LOOM_ENV=dev"),
        (DEV_FLAGS, "runpod", "provider is runpod"),
        ({**GOOD_FLAGS, "mock_backend": True}, "runpod", "provider is runpod"),
        (DEV_FLAGS, None, "serving file could not be read"),
        (None, "local", "flags could not be read"),
    ],
)
def test_local_prepare_stops_nothing_on_a_box_with_real_pods(
    tmp_path: Path, flags: dict[str, Any] | None, provider: str | None, why: str
) -> None:
    """`rehearse --local` by mistake in the box's acceptance container in mode m4-8b (it
    takes no lock there, its directory being the dev stack's): the paid session's live
    pod is left alone, and C0 refuses the runpod provider."""
    ctx, k = make_ctx(tmp_path, phase="rehearse", local=True)
    k.platform.add_row("paid-pod", ready=True)
    if flags is not None:
        k.runner.scripts["preflight"] = lambda args, stdin: json.dumps(flags)
    ctx.serving = None if provider is None else serving("8b")
    if provider == "local":
        ctx.serving = dev_serving()
    ctx.args.requests_dir = str(tmp_path / "requests")
    m4.local_prepare(ctx)
    assert why in ctx.report.session["cleared_mock_pods"]["skipped"]
    assert k.runner.cli_count("stop") == 0 and not k.platform.wakes_deleted
    assert [r.pod_id for r in ctx.live_rows()] == ["paid-pod"]


def test_the_local_load_goes_to_the_published_port(tmp_path: Path) -> None:
    """On the box C10 sends past Caddy inside the compose network (§5); run from the host
    against the dev stack, that name does not resolve: the gateway's published port."""
    from loom_devstack.acceptance import Stack

    ctx, _ = make_ctx(tmp_path, phase="rehearse")
    ctx.stack = Stack("", "http://localhost:18080/v1", "", "", "", "loom-ci", "", "")
    assert load.load_url(ctx) == "http://gateway:8080/v1"
    ctx.args.local = True
    assert load.load_url(ctx) == "http://localhost:18080/v1"


# -- the rehearsal's C5b and the 8B's NOT RUN items (§3 steps 1 and 4, §9 Q11)


NOT_CUT = {"measured": True, "cut_fired": False, "bytes_at_cut": 0, "bytes_source": None}
LATE_CUT = {**GOOD_CUT, "measured": True, "bytes_at_cut": 7_000_000}
EARLY_CUT = {**GOOD_CUT, "measured": True}
ESTIMATED_CUT = {**EARLY_CUT, "bytes_source": "estimate"}


@pytest.mark.parametrize(
    ("cut", "status", "why"),
    [
        # §9 Q11: a rehearsal C5b that failed (no cut, a cut at 6 MB or more) blocks the
        # paid sessions until C5b is re-planned and rehearsed clean. The old rule ran
        # them with C5b switched off.
        (NOT_CUT, {"c5b": "FAIL"}, "was not cut"),
        (LATE_CUT, {"c5b": "FAIL"}, "not under 6 MB"),
        # The cut fired under 6 MB but C5b failed (its billing): a real failure.
        (EARLY_CUT, {"c5b": "FAIL"}, "c5b FAIL"),
        # A passing item with bytes estimated, not read from the gateway's log.
        (ESTIMATED_CUT, {}, "not the gateway's"),
        # Another item failed, or did not run.
        (EARLY_CUT, {"c5a": "FAIL"}, "c5a FAIL"),
        (EARLY_CUT, {"c10": "NOT RUN"}, "c10 NOT RUN"),
    ],
)
def test_a_rehearsal_whose_c5b_failed_blocks_the_paid_sessions(
    cut: dict[str, Any], status: dict[str, str], why: str
) -> None:
    doc = report_doc("rehearse", cut, **status)
    got = m4.check_rehearsal(doc, RELEASE, "example.test")
    assert any(why in g for g in got), got
    if "C5b" in "".join(got):
        assert any("re-plan C5b" in g for g in got)
    enabled, _ = m4.c5b_gate("8b", RELEASE, doc, None)
    assert enabled is (cut is EARLY_CUT)


def test_a_clean_rehearsal_opens_the_gate() -> None:
    doc = report_doc("rehearse", EARLY_CUT)
    assert m4.check_rehearsal(doc, RELEASE, "example.test") == []
    assert m4.c5b_gate("8b", RELEASE, doc, None) == (True, "rehearsal cut at 2000000 bytes")


def test_the_8b_c0_refuses_after_a_rehearsal_that_did_not_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old rule ran the 8B with C5b switched off (NOT RUN, counted as passing)."""
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    (ctx.acceptance_dir / "m4-rehearse.json").write_text(
        json.dumps(report_doc("rehearse", NOT_CUT, c5b="FAIL"))
    )
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL", res.notes
    assert any("the C5b gate is off" in n for n in res.notes), res.notes
    assert any("re-plan C5b" in n for n in res.notes), res.notes
    assert not ctx.report.manual and ctx.c5b_enabled is False


def eight_b_with(path: Path, cut: dict[str, Any] | None = None, **status: str) -> None:
    doc = report_doc("8b", cut, **status)
    doc["passed"] = True  # as the old driver wrote it: NOT RUN counted as passing
    path.write_text(json.dumps(doc))


@pytest.mark.parametrize(
    ("status", "cut", "refused"),
    [
        ({"c19": "NOT RUN"}, None, "c19 NOT RUN"),  # mid-rollover after step 1's timeout
        ({"c3": "NOT RUN"}, None, "c3 NOT RUN"),
        ({"c5b": "NOT RUN"}, None, "c5b NOT RUN"),
        # C5b switched off by its gate: the old rule's one intended NOT RUN, now refused.
        ({"c5b": "NOT RUN"}, NOT_CUT, "c5b NOT RUN"),
        ({"c18": "NOT RUN"}, None, "c18 NOT RUN"),
        ({"c3": "N/A"}, None, "c3 N/A"),  # N/A only where the plan skips the item
        ({}, ESTIMATED_CUT, "not the gateway's"),
        ({}, None, None),
    ],
)
def test_the_70b_c0_refuses_an_8b_item_that_did_not_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: dict[str, str],
    cut: dict[str, Any] | None,
    refused: str | None,
) -> None:
    """§3 step 4: the 70B only after every 8B gate passed, recomputed from the 8B's items
    (never its stored `passed`): any NOT RUN refuses the 70B, C5b's included."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    eight_b_with(ctx.acceptance_dir / "m4-8b.json", cut, **status)
    answer_manual(ctx, k.clock, "c0", CONFIRM_70B, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    if refused is None:
        assert res.status == "PASS", res.notes
    else:
        assert res.status == "FAIL" and any(refused in n for n in res.notes), res.notes
        assert not ctx.report.manual


def test_a_partial_8b_report_does_not_open_the_70b() -> None:
    """A report without C19 (a partial written to m4-8b.json) is incomplete."""
    doc = report_doc("8b")
    doc["items"] = [i for i in doc["items"] if i["item"] != "c19"]
    got = m4.check_before_70b(doc, RELEASE, M4Start(started_at=T0))
    assert any("not run at all: c19" in g for g in got), got


# -- C0's 70B MANUAL gates (§4 C0, §6: P11 live, the FP8 smoke passed)

CONFIRM_70B = {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({k: v for k, v in CONFIRM_70B.items() if k != "p11_reaper_live"}, "lacks"),
        ({k: v for k, v in CONFIRM_70B.items() if k != "fp8_smoke_passed"}, "lacks"),
        ({**CONFIRM_70B, "p11_reaper_live": False}, "not confirmed: ['p11_reaper_live']"),
        ({**CONFIRM_70B, "fp8_smoke_passed": False}, "not confirmed: ['fp8_smoke_passed']"),
        ({**CONFIRM_70B, "fp8_smoke_passed": "yes"}, "not confirmed: ['fp8_smoke_passed']"),
    ],
)
def test_the_70b_c0_needs_p11_live_and_the_smoke_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], why: str
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    answer_manual(ctx, k.clock, "c0", answer, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any(why in n for n in res.notes), res.notes
    assert "p11_reaper_live" in ctx.report.manual[-1]["prompt"]
    assert "fp8_smoke_passed" in ctx.report.manual[-1]["prompt"]
    # A failed C0 still keeps the smoke run it was given (§9 answer 21: the driver keeps
    # its own list), and nothing of the pass path.
    kept = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert [r.run_id for r in kept.fp8_smoke_runs] == ["smoke-run-7"]
    assert kept.started_at == T0 and kept.balance_baseline_usd is None


def test_the_8b_c0_does_not_ask_for_the_70bs_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="8b")
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    prompt = ctx.report.manual[-1]["prompt"]
    assert "p11_reaper_live" not in prompt and "fp8_smoke_passed" not in prompt


# ---------------------------------------------------------------------------- C18's baseline


def test_c0_takes_the_baseline_from_the_session_that_started_m4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M4 started (m4-start.json's `started_at`) before a C0 recorded a balance: the
    teardown's window must still start at M4's start, so its baseline is the balance the
    C0 of the session that set `started_at` recorded (here the 8B's), at `started_at`."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path))]
    answer_manual(
        ctx, k.clock, "c0", {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}, at=5
    )
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert start.balance_baseline_usd == Decimal(BALANCE) and start.balance_baseline_at == T0
    assert res.numbers["balance_baseline"]["from"] == "m4-8b.json"
    assert not any(m.get("prompt", "").count("m4_start_balance_usd") for m in ctx.report.manual)


def test_c0_reads_a_moved_aside_report_for_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 8B re-run: the first 8B's report was moved aside (`<name>.<mtime>.json`)."""
    ctx, k = make_ctx(tmp_path, phase="8b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    first = ctx.acceptance_dir / "m4-8b.json"
    first.rename(ctx.acceptance_dir / "m4-8b.2026-12-04T12-30-00Z.json")
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert start.balance_baseline_usd == Decimal(BALANCE) and start.balance_baseline_at == T0


def test_c0_never_takes_a_later_sessions_balance_as_m4s_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report that began after M4's start is not the session that started it (its
    balance is lower): no report holds the start, so the operator gives it."""
    ctx, k = make_ctx(tmp_path, phase="8b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    path = ctx.acceptance_dir / "m4-8b.json"
    doc = json.loads(path.read_text())
    doc["started_at"] = (T0 + dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(doc))
    answer_manual(ctx, k.clock, "c0", CONFIRM, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and "lacks ['m4_start_balance_usd']" in " ".join(res.notes)


@pytest.mark.parametrize(
    ("given", "why"),
    [
        (None, "lacks ['m4_start_balance_usd']"),
        (BALANCE, None),  # nothing billed since M4's start: it settles
        # §9 Q16: the operator's start balance must settle against RunPod's bill too.
        ("40.00", "not settled"),
        ("10.00", "not settled"),
        ("60", "m4_start_balance_usd"),
        ("lots", "m4_start_balance_usd"),
    ],
)
def test_c0_asks_the_operator_for_m4s_start_balance_when_no_report_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str | None, why: str | None
) -> None:
    """From RunPod's billing history, at most $50; the driver's settled read then checks
    it: its drop to today's balance (`BALANCE`) must equal RunPod's per-pod bill since then."""
    ctx, k = make_ctx(tmp_path, phase="8b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "8b", monkeypatch)
    (ctx.acceptance_dir / "m4-8b.json").unlink()
    answer = dict(CONFIRM) if given is None else {**CONFIRM, "m4_start_balance_usd": given}
    answer_manual(ctx, k.clock, "c0", answer, at=10)
    res = m4.run_item(ctx, "c0", m4.c0)
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    if why is None:
        assert res.status == "PASS", res.notes
        assert start.balance_baseline_usd == Decimal(given or "0")
        assert start.balance_baseline_at == T0
        assert res.numbers["balance_baseline"]["from"].startswith("the operator")
    else:
        assert res.status == "FAIL" and why in " ".join(res.notes), res.notes
        assert start.balance_baseline_usd is None


# --- an FP8 smoke run refused before any engine started (§9 answer 20, 2026-12-11) --------


def refused_record(tmp_path: Path, run_id: str = "smoke-run-6", **over: Any) -> Path:
    """The bench's refused-before-engine.json (loom_bench.refused_pods.write_record)."""
    doc: dict[str, Any] = {
        "kind": m4.REFUSED_RECORD_KIND,
        "experiment_id": run_id,
        "experiment": "runpod-smoke-fp8",
        "git_sha": "0" * 40,
        "status": "failed",
        "reason": "PodMisplaced: placed outside data_center_ids",
        "engine_started": False,
        "spent_micros": 4_200,
        "spent_usd": "0.0042",
        "spent_is_estimate": True,
        "spent_excludes": [],
        "pods": [
            {
                "pod": "fakepod000001",
                "stage": "create",
                "reason": "misplaced",
                "error": "pod fakepod000001 is in US-TX-3, outside data_center_ids; terminated",
                "accrued_micros": 4_200,
                "terminated": True,
                "data_center": "US-TX-3",
            }
        ],
    }
    doc.update(over)
    path = tmp_path / f"{run_id}-refused.json"
    path.write_text(json.dumps(doc))
    return path


def test_c0_records_a_refused_smoke_run_with_its_cost_but_not_as_one_of_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failed counted run, a run refused before its engine, and a passed retry: three
    # runs given, two counted, all three in M4-to-date. Each counted run answered its own
    # allowed start (T0 and T0 + 2 h).
    ctx, k = make_ctx(tmp_path, phase="70b", start=allowed(0, 2))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [
        str(smoke_record(tmp_path, "smoke-run-5", passed=False, usd="1.19")),
        str(smoke_record(tmp_path, "smoke-run-7", started=T0 + dt.timedelta(hours=3))),
    ]
    ctx.args.fp8_smoke_refused = [str(refused_record(tmp_path))]
    answer_manual(
        ctx, k.clock, "c0", {**CONFIRM, "p11_reaper_live": True, "fp8_smoke_passed": True}, at=5
    )
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "PASS", res.notes
    start = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert [r.run_id for r in start.fp8_smoke_runs] == ["smoke-run-5", "smoke-run-7", "smoke-run-6"]
    assert [r.run_id for r in start.counted_smoke_runs] == ["smoke-run-5", "smoke-run-7"]
    (refused,) = [r for r in start.fp8_smoke_runs if not r.counted]
    assert refused.usd == Decimal("0.0042")
    assert refused.refused_pods[0]["pod"] == "fakepod000001"
    assert refused.refused_pods[0]["reason"] == "misplaced"
    assert refused.refused_pods[0]["terminated"] is True
    assert res.numbers["plan"]["m4_to_date_usd"] == "2.1242"
    doc = json.loads((ctx.acceptance_dir / START_FILE).read_text())
    assert doc["fp8_smoke"][2]["refused_before_engine"][0]["pod"] == "fakepod000001"


def test_c0_needs_a_counted_smoke_run_besides_refused_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = [], []
    ctx.args.fp8_smoke_refused = [str(refused_record(tmp_path))]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("--fp8-smoke-record" in n for n in res.notes)


def test_a_refused_run_does_not_open_a_third_counted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [SmokeRun("smoke-run-1", Decimal("1.2")), SmokeRun("smoke-run-2", Decimal("1.1"))]
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0, fp8_smoke_runs=runs))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = ["smoke-run-3"], [Decimal("0.93")]
    ctx.args.fp8_smoke_refused = [str(refused_record(tmp_path))]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL" and any("at most 2" in n for n in res.notes), res.notes


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"kind": "something-else"}, "not a bench"),
        ({"experiment": "runpod-smoke-lab-terms"}, "not runpod-smoke-fp8"),
        ({"engine_started": True}, "no engine started"),
        ({"engine_started": None}, "no engine started"),
        ({"pods": []}, "names no refused pod"),
        ({"pods": [{"pod": "p1", "reason": "persistent_volume"}]}, "id, reason and stage"),
        ({"spent_usd": "n/a"}, "not a number"),
        ({"spent_usd": "-1"}, "not a cost"),
        ({"experiment_id": ""}, "no experiment_id"),
    ],
)
def test_a_record_that_does_not_show_the_refusal_is_refused(
    tmp_path: Path, over: dict[str, Any], why: str
) -> None:
    # Only the bench's own record of the run decides: anything else is given as
    # --fp8-smoke and counts (the stricter reading).
    with pytest.raises(m4.UsageError, match=why):
        m4.refused_smoke_run(refused_record(tmp_path, **over))


def test_an_unreadable_record_is_refused(tmp_path: Path) -> None:
    with pytest.raises(m4.UsageError, match="cannot read it"):
        m4.refused_smoke_run(tmp_path / "missing.json")


def test_a_run_given_both_ways_is_refused(tmp_path: Path) -> None:
    args = m4.parser().parse_args(
        [
            "plan",
            "--phase",
            "70b",
            "--fp8-smoke-usd",
            "0.93",
            "--fp8-smoke-refused",
            str(refused_record(tmp_path)),
        ]
    )
    (counted, refused) = m4.smoke_runs_of(args)
    assert counted.counted and not refused.counted
    args.fp8_smoke = ["smoke-run-6"]
    with pytest.raises(m4.UsageError, match="given twice"):
        m4.smoke_runs_of(args)


def test_the_start_file_keeps_a_refused_run_apart(tmp_path: Path) -> None:
    path = tmp_path / START_FILE
    refused = m4.refused_smoke_run(refused_record(tmp_path))
    runs = [SmokeRun("smoke-run-5", Decimal("1.19")), refused]
    M4Start(started_at=T0, fp8_smoke_runs=runs).save(path)
    got = M4Start.load(path)
    assert got.fp8_smoke_runs == runs
    assert got.smoke_runs_left == 1  # the refused run is not one of the two
    assert got.smoke_micros == 1_194_200  # but its cost counts


@pytest.mark.parametrize("where", ["record", "pod"])
def test_a_refused_runs_cost_that_leaves_out_a_volume_is_refused(
    tmp_path: Path, where: str
) -> None:
    # A persistent volume's charge is not in the bench's estimate: taken as it is, the
    # run's cost would make M4-to-date too low. The owner decides how it counts.
    pod = {
        "pod": "fakepod000002",
        "stage": "create",
        "reason": "persistent_volume",
        "error": "pod fakepod000002's create answer has a persistent volume",
        "accrued_micros": 4_200,
        "terminated": True,
    }
    over: dict[str, Any]
    if where == "record":
        over = {"spent_excludes": ["persistent volume charge"], "pods": [pod]}
    else:
        over = {"pods": [{**pod, "excludes": "persistent volume charge"}]}
    with pytest.raises(m4.UsageError, match="leaves out the persistent volume charge"):
        m4.refused_smoke_run(refused_record(tmp_path, **over))


@pytest.mark.parametrize("terminated", [False, None, "missing"])
def test_a_refused_runs_pod_left_running_at_create_is_refused(
    tmp_path: Path, terminated: Any
) -> None:
    # A pod refused at create whose terminate failed: no teardown knows it, it can bill
    # until its TTL or the reaper, and the bench accrued it only up to the failed
    # terminate. Its cost is known to be too low, so the record is refused, for the owner,
    # in C0 and in the before-fp8-smoke check alike (both read it through here).
    pod: dict[str, Any] = {
        "pod": "fakepod000003",
        "stage": "create",
        "reason": "misplaced",
        "error": "pod fakepod000003 is in US-TX-3, outside data_center_ids; terminated",
        "accrued_micros": 4_200,
    }
    if terminated != "missing":
        pod["terminated"] = terminated
    path = refused_record(tmp_path, pods=[pod])
    with pytest.raises(m4.UsageError, match="fakepod000003 refused at create were not terminated"):
        m4.refused_smoke_run(path)
    args = m4.parser().parse_args(["plan", "--phase", "70b", "--fp8-smoke-refused", str(path)])
    with pytest.raises(m4.UsageError, match="not terminated"):
        m4.smoke_runs_of(args)


def test_a_refused_runs_host_pod_whose_terminate_failed_is_kept_with_that_fact(
    tmp_path: Path,
) -> None:
    # At `start` the pod is a host: the runner's teardown terminates it and its own spend
    # rows count it until then, so the record is taken; the failed terminate is kept.
    pod = {
        "pod": "fakepod000004",
        "stage": "start",
        "reason": "misplaced",
        "error": "fakepod000004 placed outside data_center_ids; terminated",
        "accrued_micros": None,
        "terminated": False,
    }
    run = m4.refused_smoke_run(refused_record(tmp_path, pods=[pod]))
    assert run.refused_pods[0]["terminated"] is False
    path = tmp_path / START_FILE
    M4Start(started_at=T0, fp8_smoke_runs=[run]).save(path)
    doc = json.loads(path.read_text())
    assert doc["fp8_smoke"][0]["refused_before_engine"][0]["terminated"] is False


# --- §3's stop rule before an FP8 smoke run (§9 answer 20) --------------------------------


def serving_row(usd: str) -> PodRow:
    """A finished 8B pod that cost `usd` (one hour at that rate), after M4's start."""
    return PodRow(
        id="r8b",
        model_id="qwen3-8b",
        state="terminated",
        created_at=T0,
        pod_id="p8b",
        cost_per_hr_micros=int(Decimal(usd) * 1_000_000),
        terminated_at=T0 + dt.timedelta(hours=1),
    )


NOW = T0 + dt.timedelta(hours=5)


def test_the_first_smoke_run_may_start_with_two_caps_held_out() -> None:
    # The 8B's open cap: $52.50 - 2 x $1.25 = $50.00; at it, the first run may start.
    v = m4.smoke_room_verdict([serving_row("50.00")], M4Start(started_at=T0), NOW)
    assert v.ok and v.smoke_runs_left == 2
    doc = v.to_json()
    assert (doc["m4_to_date_usd"], doc["held_out_usd"], doc["refused"]) == (
        "50.0000",
        "2.5000",
        None,
    )


def test_a_refused_run_is_not_held_out_so_the_next_run_can_be_stopped() -> None:
    # The 8B took M4 to $50.00 (its open cap, $52.50 - 2 x $1.25); one refused run of
    # $0.30 then leaves $50.30 + 2 x $1.25 = $52.80 > $52.50: stop and report, though no
    # counted run has run.
    refused = SmokeRun("smoke-run-1", Decimal("0.30"), ({"pod": "p1", "reason": "misplaced"},))
    v = m4.smoke_room_verdict(
        [serving_row("50.00")], M4Start(started_at=T0), NOW, smoke_runs=[refused]
    )
    assert not v.ok and v.smoke_runs_left == 2
    why = v.to_json()["refused"]
    assert "50.3" in why and "52.8" in why and "stop and report" in why
    # Under the cap a refused run leaves both counted runs allowed.
    ok = m4.smoke_room_verdict(
        [serving_row("30.00")], M4Start(started_at=T0), NOW, smoke_runs=[refused]
    )
    assert ok.ok and ok.smoke_runs_left == 2


def test_after_a_failed_counted_run_one_cap_is_held_out() -> None:
    failed = SmokeRun("smoke-run-1", Decimal("1.25"), commit=RELEASE, passed=False)
    v = m4.smoke_room_verdict(
        [serving_row("50.00")], M4Start(started_at=T0), NOW, smoke_runs=[failed]
    )
    assert v.ok and v.smoke_runs_left == 1  # 50.00 + 1.25 + 1.25 = 52.50
    over = m4.smoke_room_verdict(
        [serving_row("50.01")], M4Start(started_at=T0), NOW, smoke_runs=[failed]
    )
    assert not over.ok


def test_no_smoke_run_after_two_counted_runs() -> None:
    runs = [
        SmokeRun("smoke-run-1", Decimal("1"), commit=RELEASE, passed=False),
        SmokeRun("smoke-run-2", Decimal("1"), commit=RELEASE, passed=False),
    ]
    two = m4.smoke_room_verdict([], M4Start(started_at=T0), NOW, smoke_runs=runs, release=B)
    assert not two.ok and "counted FP8 smoke runs have run" in two.to_json()["refused"]


# --- §9 answer 21: one more counted run after a pass, only for a new 70B release -----------

B = "b" * 40  # a later release than RELEASE (release A)


def run_on(run_id: str, commit: str | None, passed: bool, usd: str = "0.93") -> SmokeRun:
    return SmokeRun(run_id, Decimal(usd), commit=commit, passed=passed)


def room(*runs: SmokeRun, release: str | None, spent: str = "10.00") -> m4.SmokeRoomVerdict:
    return m4.smoke_room_verdict(
        [serving_row(spent)], M4Start(started_at=T0), NOW, smoke_runs=list(runs), release=release
    )


def test_a_pass_on_a_release_allows_no_second_run_on_that_release() -> None:
    v = room(run_on("s1", RELEASE, True), release=RELEASE)
    assert not v.ok and "already passed on this release" in v.to_json()["refused"]


def test_a_pass_on_a_then_one_run_for_release_b_then_none() -> None:
    v = room(run_on("s1", RELEASE, True), release=B)
    assert v.ok and v.smoke_runs_left == 1 and v.to_json()["held_out_usd"] == "1.2500"
    # Run 2 on B is counted, passed or failed: no third run, on any release.
    for passed in (True, False):
        after = room(run_on("s1", RELEASE, True), run_on("s2", B, passed), release="c" * 40)
        assert not after.ok and after.smoke_runs_left == 0
        assert "counted FP8 smoke runs have run" in after.to_json()["refused"]


def test_a_fail_then_a_pass_on_a_leaves_no_run_for_b() -> None:
    v = room(run_on("s1", RELEASE, False), run_on("s2", RELEASE, True), release=B)
    assert not v.ok and v.smoke_runs_left == 0


def test_a_run_refused_before_its_engine_uses_no_run() -> None:
    refused = SmokeRun("s0", Decimal("0.30"), ({"pod": "p1", "reason": "misplaced"},))
    v = room(run_on("s1", RELEASE, True), refused, release=B)
    assert v.ok and v.smoke_runs_left == 1


@pytest.mark.parametrize("dirty", [True, None])
def test_a_pass_with_no_recorded_commit_allows_no_second_run(tmp_path: Path, dirty: Any) -> None:
    # The bench recorded a tree with changes (or did not know): the commit is not
    # recorded, so a new release cannot be shown (the stricter reading).
    run = m4.smoke_record_run(smoke_record(tmp_path, "s1", dirty=dirty))
    assert run.passed is True and run.commit is None
    v = room(run, release=B)
    assert not v.ok and "no clean commit" in v.to_json()["refused"]
    no_sha = m4.smoke_record_run(smoke_record(tmp_path, "s2", commit=None))
    assert no_sha.commit is None and not room(no_sha, release=B).ok


def test_a_run_given_without_its_record_allows_no_further_run() -> None:
    # Given by id and cost alone (--fp8-smoke): whether it passed is not recorded.
    v = room(SmokeRun("s1", Decimal("0.93")), release=B)
    assert not v.ok and "--fp8-smoke-record" in v.to_json()["refused"]


def test_the_old_passed_flag_alone_allows_no_further_run() -> None:
    start = M4Start(
        started_at=T0, fp8_smoke_runs=[run_on("s1", RELEASE, False)], fp8_smoke_passed=True
    )
    v = m4.smoke_room_verdict([], start, NOW, release=B)
    assert not v.ok and "records a passed FP8 smoke run but no run" in v.to_json()["refused"]


def test_a_pass_needs_the_box_release_to_be_known() -> None:
    v = room(run_on("s1", RELEASE, True), release=None)
    assert not v.ok and "is not known" in v.to_json()["refused"]


def test_after_a_pass_on_an_old_release_the_open_cap_still_holds_one_smoke_cap() -> None:
    # Run 1 passed on A at $0.93; one counted run may still start for B, so $1.25 stays
    # held out: M4-to-date + $1.25 x 1 must be at most the cap, $52.50.
    # $50.32 of serving + $0.93 = $51.25; + $1.25 = $52.50: the run on B may start.
    edge = room(run_on("s1", RELEASE, True), release=B, spent="50.32")
    assert edge.ok and edge.to_date_micros == 51_250_000 and edge.held_micros == 1_250_000
    # One cent more: $51.26 + $1.25 = $52.51 > $52.50: stop and report.
    over = room(run_on("s1", RELEASE, True), release=B, spent="50.33")
    assert not over.ok and "52.51" in over.to_json()["refused"]
    # The same $1.25 is held out of the 70B's own open cap on A:
    # $52.50 - $51.25 - $1.25 = $0.
    start = M4Start(started_at=T0, fp8_smoke_runs=[run_on("s1", RELEASE, True)])
    assert start.smoke_runs_left == 1
    assert m4.open_cap_micros(51_250_000, smoke_runs_left=start.smoke_runs_left) == 0


def test_the_70b_c0_on_release_b_refuses_a_pass_made_on_release_a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The box runs RELEASE; the only pass was made on another commit.
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path, commit=B))]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any("recorded as passed on this release" in n for n in res.notes), res.notes
    assert any(f"passed on other commits: smoke-run-7 on {B[:12]}" in n for n in res.notes)
    assert not ctx.report.manual  # refused before the operator is asked


def test_the_70b_c0_refuses_a_failed_run_on_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [str(smoke_record(tmp_path, passed=False))]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any("recorded as passed on this release" in n for n in res.notes), res.notes


# --- the pass rule read from the bench's record (§3 step 3) --------------------------------


def test_a_passing_record_passes_and_carries_its_commit(tmp_path: Path) -> None:
    run = m4.smoke_record_run(smoke_record(tmp_path))
    assert (run.run_id, run.usd, run.commit, run.passed) == (
        "smoke-run-7",
        Decimal("0.93"),
        RELEASE,
        True,
    )
    assert run.counted and run.failed_checks == ()


def _without(kind: str, cell: str) -> list[dict[str, Any]]:
    return [e for e in PASS_EVENTS if not (e["kind"] == kind and e["cell"] == cell)]


@pytest.mark.parametrize(
    ("events", "status", "why"),
    [
        (_without("engine_started", "vllm"), None, "no engine_started event for vllm"),
        (_without("engine_started", "vllm-fp8"), None, "no engine_started event for vllm-fp8"),
        (_without("quality", "vllm"), None, "no quality event for vllm"),
        (_without("quality", "vllm-fp8"), None, "no quality event for vllm-fp8"),
        (_without("gate", "vllm-fp8"), None, "no gate event for vllm-fp8"),
        (
            [
                *PASS_EVENTS[:4],
                {**PASS_EVENTS[4], "reasons": ["divergence: not measured: capture failed"]},
            ],
            None,
            "no measured divergence",
        ),
        (
            [*PASS_EVENTS, {"kind": "divergence_failed", "cell": "vllm-fp8"}],
            None,
            "divergence_failed for vllm-fp8",
        ),
        (
            [*PASS_EVENTS, {"kind": "quality_failed", "cell": "vllm"}],
            None,
            "quality_failed for vllm",
        ),
        (PASS_EVENTS, "aborted", "status is 'aborted'"),
    ],
)
def test_a_record_that_misses_a_pass_check_is_a_failed_run(
    tmp_path: Path, events: list[dict[str, Any]], status: str | None, why: str
) -> None:
    run = m4.smoke_record_run(smoke_record(tmp_path, events=events, status=status or "completed"))
    assert run.passed is False and run.counted
    assert any(why in c for c in run.failed_checks), run.failed_checks


def test_a_run_record_whose_cost_is_not_known_complete_is_refused(tmp_path: Path) -> None:
    path = smoke_record(tmp_path)
    doc = json.loads(path.read_text())
    doc["unknown_creates"] = ["loom-bench-abcd1234-1700000000-a1b2c3"]
    path.write_text(json.dumps(doc))
    with pytest.raises(m4.UsageError, match="whether RunPod made a pod is not known"):
        m4.smoke_record_run(path)
    doc["unknown_creates"] = []
    doc["refused_pods"] = [{"pod": "p1", "stage": "create", "reason": "misplaced"}]
    path.write_text(json.dumps(doc))
    with pytest.raises(m4.UsageError, match="not terminated"):
        m4.smoke_record_run(path)


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"kind": "loom-bench/refused-before-engine/1"}, "not a bench"),
        ({"experiment": "runpod-smoke-lab-terms"}, "not runpod-smoke-fp8"),
        ({"experiment_id": ""}, "no experiment_id"),
        ({"spent_usd": "n/a"}, "not a number"),
    ],
)
def test_a_run_record_that_is_not_the_smokes_is_refused(
    tmp_path: Path, over: dict[str, Any], why: str
) -> None:
    path = smoke_record(tmp_path)
    path.write_text(json.dumps({**json.loads(path.read_text()), **over}))
    with pytest.raises(m4.UsageError, match=why):
        m4.smoke_record_run(path)


def test_the_record_kinds_are_the_benchs() -> None:
    from loom_bench import refused_pods, run_record

    assert m4.REFUSED_RECORD_KIND == refused_pods.RECORD_KIND
    assert m4.RUN_RECORD_KIND == run_record.RUN_RECORD_KIND
    assert m4.UNKNOWN_CREATE_REASON == refused_pods.UNKNOWN_REASON


def test_the_driver_reads_a_refused_record_the_bench_wrote(tmp_path: Path) -> None:
    import uuid

    from loom_bench.refused_pods import write_record

    pod = {
        "kind": "pod_refused",
        "pod": "fakepod000009",
        "stage": "create",
        "reason": "misplaced",
        "error": "placed outside data_center_ids; terminated",
        "terminated": True,
        "accrued_micros": 4_200,
    }
    exp_id = uuid.uuid4()
    path = write_record(
        tmp_path,
        experiment_id=exp_id,
        experiment="runpod-smoke-fp8",
        git_sha=RELEASE,
        status="failed",
        reason="PodMisplaced",
        spent_micros=4_200,
        refused=[pod],
        started_at=T0,
        ended_at=T0,
    )
    run = m4.refused_smoke_run(path)
    assert run.run_id == str(exp_id) and run.usd == Decimal("0.0042") and not run.counted
    # The same record with a create whose pod is not known: refused, for the owner.
    unknown = {
        "kind": "pod_create_unknown",
        "pod": "loom-bench-abcd1234-1700000000-a1b2c3",
        "stage": "create",
        "reason": "create_unknown",
        "error": "the create got no usable answer and the search found no pod",
        "terminated": None,
        "accrued_micros": 0,
    }
    path = write_record(
        tmp_path,
        experiment_id=exp_id,
        experiment="runpod-smoke-fp8",
        git_sha=RELEASE,
        status="failed",
        reason="RunpodApiError",
        spent_micros=4_200,
        refused=[pod, unknown],
        started_at=T0,
        ended_at=T0,
    )
    with pytest.raises(m4.UsageError, match="whether RunPod made a pod is not known"):
        m4.refused_smoke_run(path)


def test_box_release_reads_only_the_acceptance_directorys_release_json(tmp_path: Path) -> None:
    args = m4.parser().parse_args(["plan", "--phase", "70b", "--before-fp8-smoke"])
    args.release_json, args.release = None, None
    rel, why = m4.box_release(args, tmp_path)
    assert rel is None and why is not None and "release.json is missing" in why
    # A typed release never stands in for a missing file (the review of ad11717).
    args.release = B
    rel, why = m4.box_release(args, tmp_path)
    assert rel is None and why is not None and "release.json is missing" in why
    (tmp_path / "release.json").write_text(json.dumps({"release": B}))
    assert m4.box_release(args, tmp_path) == (B, None)
    args.release = RELEASE
    rel, why = m4.box_release(args, tmp_path)
    assert rel == B and why is not None and "is not --release" in why
    # --release-json may name only that same file.
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps({"release": B}))
    args.release, args.release_json = None, str(other)
    rel, why = m4.box_release(args, tmp_path)
    assert rel is None and why is not None and "only from the acceptance" in why
    args.release_json = str(tmp_path / "release.json")
    assert m4.box_release(args, tmp_path) == (B, None)
    (tmp_path / "release.json").write_text(json.dumps({"release": "b" * 12}))
    rel, why = m4.box_release(args, tmp_path)
    assert rel is None and why is not None and "not a 40-hex sha" in why


# --- the driver's own list of smoke runs (the review of ad11717; §9 answer 21) --------------


def check_ctx(
    tmp_path: Path, release: str | None, start: M4Start | None = None
) -> tuple[SessionCtx, Kit]:
    """A box for `plan --phase 70b --before-fp8-smoke`: `release` in release.json (None:
    no file), M4 started at T0, $10 of serving spend."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=start or M4Start(started_at=T0))
    ctx.acceptance_dir.mkdir(parents=True, exist_ok=True)
    if release is not None:
        (ctx.acceptance_dir / "release.json").write_text(json.dumps({"release": release}))
    ctx.args.release = None
    ctx.args.fp8_smoke_refused = None
    k.platform.rows = [serving_row("10.00")]
    return ctx, k


def check(ctx: SessionCtx, *records: Path, refused: tuple[Path, ...] = ()) -> tuple[dict, int]:
    """One `plan --before-fp8-smoke` call, as a new process: m4-start.json read afresh."""
    ctx.start = M4Start.load(ctx.acceptance_dir / START_FILE)
    ctx.args.fp8_smoke_record = [str(r) for r in records] or None
    ctx.args.fp8_smoke_refused = [str(r) for r in refused] or None
    return m4.before_smoke_check(ctx, ctx.args)


def saved(ctx: SessionCtx) -> M4Start:
    return M4Start.load(ctx.acceptance_dir / START_FILE)


def test_the_check_keeps_the_runs_it_is_given_and_its_allowed_start(tmp_path: Path) -> None:
    ctx, k = check_ctx(tmp_path, RELEASE)
    doc, code = check(ctx)
    assert code == 0 and doc["ok"], doc
    (allowed_start,) = saved(ctx).fp8_smoke_starts
    assert allowed_start.release == RELEASE and allowed_start.at == T0
    # Run 1 began a minute later and failed; its record answers the allowed start, and the
    # driver keeps it: the next check needs no record again.
    k.clock.sleep(60)
    run1 = smoke_record(tmp_path, "s1", passed=False, started=T0 + dt.timedelta(minutes=1))
    k.clock.sleep(3600)
    doc, code = check(ctx, run1)
    assert code == 0, doc
    kept = saved(ctx)
    assert [r.run_id for r in kept.fp8_smoke_runs] == ["s1"]
    # The first start is kept for good, beside the new one.
    assert [s.at for s in kept.fp8_smoke_starts] == [T0, T0 + dt.timedelta(seconds=3660)]
    assert doc["fp8_smoke_runs_left"] == 1


def test_s2_a_second_run_on_the_same_release_after_a_pass_is_refused(tmp_path: Path) -> None:
    # The review's S2: before the 70B's first C0, run 1 passes on A; the next check is
    # given no record. Refused: the start it allowed has no record yet.
    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(4000)
    doc, code = check(ctx)
    assert code == 3 and "no run record that began after it" in doc["refused"], doc
    # Given run 1's record (passed on A, the box still on A): refused by answer 21.
    run1 = smoke_record(tmp_path, "s1", started=T0 + dt.timedelta(minutes=1))
    doc, code = check(ctx, run1)
    assert code == 3 and "already passed on this release" in doc["refused"], doc
    kept = saved(ctx)
    assert [r.run_id for r in kept.fp8_smoke_runs] == ["s1"] and kept.start_problems() == []
    assert len(kept.fp8_smoke_starts) == 1  # the refused check allowed nothing
    # Run 2 started on A anyway, without the check: the 70B's C0 on A refuses the pair by
    # their times, though run 1 passed on A, and because both answered one start.
    run2 = smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3))
    both = kept.with_runs([m4.smoke_record_run(run2)])
    order = both.order_problems()
    assert order and "after run s1 passed on it" in order[0]
    assert any("each run, counted or not, needs its own check" in p for p in both.start_problems())


def test_s2_at_the_70b_c0_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [
        str(smoke_record(tmp_path, "s1", started=T0 + dt.timedelta(minutes=1))),
        str(smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3))),
    ]
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any("after run s1 passed on it" in n for n in res.notes), res.notes
    # A failed run on A before a pass on A is a retry, not a run after a pass.
    # Each answered its own allowed start (T0 and T0 + 2 h).
    ctx2, k2 = make_ctx(tmp_path / "retry", phase="70b", start=allowed(0, 2))
    box_ready(tmp_path / "retry", ctx2, k2, "70b", monkeypatch)
    ctx2.args.fp8_smoke_record = [
        str(smoke_record(tmp_path, "f1", passed=False, started=T0 + dt.timedelta(minutes=1))),
        str(smoke_record(tmp_path, "p2", started=T0 + dt.timedelta(hours=3))),
    ]
    answer_manual(ctx2, k2.clock, "c0", CONFIRM_70B, at=5)
    res2 = m4.run_item(ctx2, "c0", m4.c0)
    assert res2.status == "PASS", res2.notes


def test_a_pass_and_a_run_on_its_commit_with_no_start_time_are_refused() -> None:
    start = M4Start(
        started_at=T0,
        fp8_smoke_runs=[
            SmokeRun("s1", Decimal("0.9"), commit=RELEASE, passed=True, started_at=T0),
            SmokeRun("s2", Decimal("0.9"), commit=RELEASE, passed=False),
        ],
    )
    (why,) = start.order_problems()
    assert "no recorded start time" in why


def test_s1_a_third_counted_run_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The review's S1: run 1 passed on A and was kept; the box moves to B; the check
    # allows run 2 on B; run 2 fails; the 70B's C0 on B fails (no pass on B) but keeps
    # run 2; the next check sees two counted runs. Without C0, it waits for run 2's record.
    run1 = m4.smoke_record_run(smoke_record(tmp_path, "s1", started=T0 + dt.timedelta(minutes=1)))
    first = allowed(0)
    first.fp8_smoke_runs.append(run1)
    ctx, k = check_ctx(tmp_path, B, first)
    ctx.start.save(ctx.acceptance_dir / START_FILE)
    k.clock.sleep(3 * 3600)
    doc, code = check(ctx)
    assert code == 0 and doc["fp8_smoke_runs_left"] == 1, doc
    k.clock.sleep(3600)
    doc, code = check(ctx)  # run 2's record not given: refused
    assert code == 3 and "no run record that began after it" in doc["refused"], doc
    run2 = smoke_record(
        tmp_path, "s2", commit=B, passed=False, started=T0 + dt.timedelta(hours=3, minutes=1)
    )
    # The 70B's C0 on B, given run 2's record: FAIL (no pass on B), run 2 kept.
    c0_ctx, c0_k = make_ctx(tmp_path, phase="70b", start=saved(ctx))
    box_ready(tmp_path, c0_ctx, c0_k, "70b", monkeypatch)
    (c0_ctx.acceptance_dir / "release.json").write_text(
        json.dumps({"release": B, "serving": "m4-70b", "manifest": {"podproxy_bundle": {}}})
    )
    c0_ctx.args.release = B
    c0_ctx.args.fp8_smoke_record = [str(run2)]
    res = m4.run_item(c0_ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    kept = saved(ctx)
    assert [r.run_id for r in kept.counted_smoke_runs] == ["s1", "s2"]
    assert [s.release for s in kept.fp8_smoke_starts] == [RELEASE, B]
    assert kept.start_problems() == []
    # The next check, given no record at all: two counted runs, refused.
    (ctx.acceptance_dir / "release.json").write_text(json.dumps({"release": "c" * 40}))
    doc, code = check(ctx)
    assert code == 3 and "counted FP8 smoke runs have run" in doc["refused"], doc


def test_a_run_that_got_no_pod_answers_the_start_and_is_not_counted(tmp_path: Path) -> None:
    # It only waited for stock (or the bench's planner refused it): no pod, $0.
    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(1800)
    stock = smoke_record(
        tmp_path, "w1", passed=False, usd="0", events=[], started=T0 + dt.timedelta(minutes=1)
    )
    run = m4.smoke_record_run(stock)
    assert run.no_pod and not run.counted
    doc, code = check(ctx, stock)
    assert code == 0 and doc["fp8_smoke_runs_left"] == 2, doc
    assert saved(ctx).fp8_smoke_runs[0].no_pod
    # A record with spend, or one written before the bench named its pods, counts.
    assert m4.smoke_record_run(
        smoke_record(tmp_path, "w2", passed=False, usd="0.01", events=[])
    ).counted
    old = smoke_record(tmp_path, "w3", passed=False, usd="0", events=[])
    doc_old = json.loads(old.read_text())
    del doc_old["pods_seen"]
    old.write_text(json.dumps(doc_old))
    assert m4.smoke_record_run(old).counted


def test_a_refused_runs_record_answers_the_start_too(tmp_path: Path) -> None:
    import uuid

    from loom_bench.refused_pods import write_record

    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(1800)
    pod = {
        "kind": "pod_refused",
        "pod": "fakepod000011",
        "stage": "create",
        "reason": "misplaced",
        "error": "placed outside data_center_ids; terminated",
        "terminated": True,
        "accrued_micros": 4_200,
    }
    refused = write_record(
        tmp_path,
        experiment_id=uuid.uuid4(),
        experiment="runpod-smoke-fp8",
        git_sha=RELEASE,
        status="failed",
        reason="PodMisplaced",
        spent_micros=4_200,
        refused=[pod],
        started_at=T0 + dt.timedelta(minutes=2),
        ended_at=T0 + dt.timedelta(minutes=5),
    )
    doc, code = check(ctx, refused=(refused,))
    assert code == 0 and doc["fp8_smoke_runs_left"] == 2, doc


def test_a_record_of_a_run_that_began_before_the_allowed_start_does_not_answer_it(
    tmp_path: Path,
) -> None:
    ctx, k = check_ctx(tmp_path, RELEASE)
    k.clock.sleep(7200)
    assert check(ctx)[1] == 0  # allowed at T0 + 2 h
    k.clock.sleep(600)
    early = smoke_record(tmp_path, "e1", passed=False, started=T0 + dt.timedelta(hours=1))
    doc, code = check(ctx, early)
    assert code == 3 and "no run record that began after it" in doc["refused"], doc


C = "c" * 40  # a commit that is not the box's release


def test_a_run_from_another_commit_does_not_answer_the_box_releases_start(
    tmp_path: Path,
) -> None:
    # The review of 9d6cca0: the box is on release A and the check allows a start (pending:
    # A). The smoke runs from a checkout at another commit C and passes. Without this rule,
    # the next check on A would see a pass on C (not A) and allow a second counted run on
    # the same release A.
    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(4000)
    run1 = smoke_record(tmp_path, "s1", commit=C, started=T0 + dt.timedelta(minutes=1))
    doc, code = check(ctx, run1)
    assert code == 3 and not doc["ok"], doc
    assert "ran on commit cccccccccccc, not on the box's release aaaaaaaaaaaa" in doc["refused"]
    assert "go to the owner" in doc["refused"] and "pending_start" not in doc
    kept = saved(ctx)
    # Run 1 is kept and counted, and so is the start it answered, so every later check
    # refuses.
    assert [r.run_id for r in kept.counted_smoke_runs] == ["s1"]
    assert [s.release for s in kept.fp8_smoke_starts] == [RELEASE]
    k.clock.sleep(600)
    doc, code = check(ctx)
    assert code == 3 and "not on the box's release" in doc["refused"], doc
    # Run 2 on A anyway (started without the check): still refused, at the check too.
    run2 = smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3))
    doc, code = check(ctx, run2)
    assert code == 3 and "FP8 smoke run s1 ran on commit cccccccccccc" in doc["refused"], doc


def test_a_run_from_another_commit_stops_the_70b_c0_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The review's full sequence: run 1 passed on C (answering the start allowed on A),
    # run 2 passed on A. Both runs are used and A has a pass, but the 70B's C0 on A fails.
    pend = m4.SmokeStart(RELEASE, T0)
    ctx, k = make_ctx(tmp_path, phase="70b", start=M4Start(started_at=T0, fp8_smoke_starts=[pend]))
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.args.fp8_smoke_record = [
        str(smoke_record(tmp_path, "s1", commit=C, started=T0 + dt.timedelta(minutes=1))),
        str(smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3))),
    ]
    answer_manual(ctx, k.clock, "c0", CONFIRM_70B, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any("s1 ran on commit cccccccccccc" in n for n in res.notes), res.notes
    kept = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert kept.fp8_smoke_starts == [pend] and len(kept.counted_smoke_runs) == 2
    why = "; ".join(kept.start_problems())
    assert "not on the box's release aaaaaaaaaaaa" in why
    assert "each run, counted or not, needs its own check" in why


def test_a_counted_run_with_no_clean_commit_does_not_answer_the_start(tmp_path: Path) -> None:
    # A failed run from a tree with changes: no recorded clean commit, so it cannot be
    # shown to have run on the box's release (the stricter reading).
    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(4000)
    run1 = smoke_record(
        tmp_path, "d1", passed=False, dirty=True, started=T0 + dt.timedelta(minutes=1)
    )
    doc, code = check(ctx, run1)
    assert code == 3 and "ran on no recorded clean commit" in doc["refused"], doc
    # A run on the release's own commit answers it (the default record: commit A, failed).
    ok_ctx, ok_k = check_ctx(tmp_path / "ok", RELEASE)
    assert check(ok_ctx)[1] == 0
    ok_k.clock.sleep(4000)
    run = smoke_record(tmp_path / "ok", "f1", passed=False, started=T0 + dt.timedelta(minutes=1))
    doc, code = check(ok_ctx, run)
    assert code == 0 and doc["fp8_smoke_runs_left"] == 1, doc


def test_the_check_refuses_a_typed_release_with_no_release_json(tmp_path: Path) -> None:
    # The review of ad11717: a pass on A, no release.json, --release B: exit 3.
    run1 = m4.smoke_record_run(smoke_record(tmp_path, "s1", started=T0 + dt.timedelta(minutes=1)))
    ctx, _ = check_ctx(tmp_path, None, M4Start(started_at=T0, fp8_smoke_runs=[run1]))
    ctx.args.release = B
    ctx.start.save(ctx.acceptance_dir / START_FILE)
    doc, code = check(ctx)
    assert code == 3 and not doc["ok"] and "release.json is missing" in doc["refused"], doc
    assert saved(ctx).fp8_smoke_starts == []


def test_a_record_time_that_is_not_one_is_refused(tmp_path: Path) -> None:
    path = smoke_record(tmp_path, "t1")
    doc = json.loads(path.read_text())
    doc["started_at"] = "yesterday"
    path.write_text(json.dumps(doc))
    with pytest.raises(m4.UsageError, match="started_at 'yesterday' is not a time"):
        m4.smoke_record_run(path)
    doc["started_at"] = "2026-12-11T12:00:00"
    path.write_text(json.dumps(doc))
    with pytest.raises(m4.UsageError, match="no time zone"):
        m4.smoke_record_run(path)


def test_the_start_file_keeps_the_allowed_start_and_the_times(tmp_path: Path) -> None:
    path = tmp_path / START_FILE
    run = SmokeRun("s1", Decimal("0.9"), commit=RELEASE, passed=True, started_at=T0, ended_at=T0)
    starts = [m4.SmokeStart(RELEASE, T0), m4.SmokeStart(B, T0 + dt.timedelta(hours=1))]
    M4Start(started_at=T0, fp8_smoke_runs=[run], fp8_smoke_starts=starts).save(path)
    got = M4Start.load(path)
    assert got.fp8_smoke_runs == [run] and got.fp8_smoke_starts == starts
    # Round 7's layout kept only the last start, as `fp8_smoke_pending`: read as a start.
    doc = json.loads(path.read_text())
    del doc["fp8_smoke_starts"]
    doc["fp8_smoke_pending"] = {"release": B, "at": starts[1].at.isoformat()}
    path.write_text(json.dumps(doc))
    assert M4Start.load(path).fp8_smoke_starts == starts[1:]


def test_plan_takes_the_before_fp8_smoke_flag(tmp_path: Path) -> None:
    args = m4.parser().parse_args(
        [
            "plan",
            "--phase",
            "70b",
            "--before-fp8-smoke",
            "--fp8-smoke-refused",
            str(refused_record(tmp_path)),
        ]
    )
    assert args.before_fp8_smoke is True
    (refused,) = m4.smoke_runs_of(args)
    assert not refused.counted


# --- the review of d884ea4: every start kept, every counted run matched to its own -------
# (the result must not depend on the order the records come in, nor on the command)


def c0_70b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: M4Start,
    *records: Path,
    refused: tuple[Path, ...] = (),
) -> tuple[ItemResult, M4Start]:
    """One 70B C0 on release A (RELEASE), as a new process on its own box directory,
    reading `start` as m4-start.json; returns its result and the file it left."""
    ctx, k = make_ctx(tmp_path, phase="70b", start=start)
    box_ready(tmp_path, ctx, k, "70b", monkeypatch)
    ctx.start = start  # exactly the given file (box_ready adds a start only to an empty one)
    start.save(ctx.acceptance_dir / START_FILE)
    ctx.args.fp8_smoke_record = [str(r) for r in records] or None
    ctx.args.fp8_smoke_refused = [str(r) for r in refused] or None
    answer_manual(ctx, k.clock, "c0", CONFIRM_70B, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    return res, M4Start.load(ctx.acceptance_dir / START_FILE)


def smoke_state(start: M4Start) -> tuple[Any, ...]:
    """What the check, the 70B's C0 and `verdict` read from m4-start.json about the smoke."""
    passed = start.release_pass(RELEASE)
    return (
        sorted((r.run_id, str(r.usd), r.commit, r.passed) for r in start.fp8_smoke_runs),
        sorted((s.release, s.at) for s in start.fp8_smoke_starts),
        sorted(start.start_problems()),
        sorted(start.order_problems()),
        None if passed is None else passed.run_id,
        start.next_smoke_refusal(RELEASE),
    )


def test_records_given_out_of_order_do_not_allow_two_counted_runs_on_one_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The review's first sequence: the check allows a start on A (T0). Run 1 from commit C
    # passes (T0 + 1 min). Run 2 on A starts without a check (T0 + 3 h) and passes. The
    # operator gives run 2's record first, then run 1's. Round 7 dropped the start once
    # run 2 answered it, so run 1 on C was never compared with A and both runs read clean.
    ends = []
    for order in (("s2", "s1"), ("s1", "s2")):
        ctx, k = check_ctx(tmp_path / "-".join(order), RELEASE)
        assert check(ctx)[1] == 0
        k.clock.sleep(5 * 3600)
        recs = {
            "s1": smoke_record(tmp_path, "s1", commit=C, started=T0 + dt.timedelta(minutes=1)),
            "s2": smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3)),
        }
        for run_id in order:
            doc, code = check(ctx, recs[run_id])
            assert code == 3, doc
        assert "FP8 smoke run s1 ran on commit cccccccccccc" in doc["refused"], doc
        assert "FP8 smoke runs s1, s2 all began after the one start" in doc["refused"]
        kept = saved(ctx)
        assert kept.fp8_smoke_starts == [m4.SmokeStart(RELEASE, T0)]  # never dropped
        ends.append(smoke_state(kept))
        # The 70B's C0 on A, given run 2's record again: FAIL, for the same reasons.
        res, _ = c0_70b(tmp_path / "c0" / "-".join(order), monkeypatch, kept, recs["s2"])
        assert res.status == "FAIL"
        assert any("s1 ran on commit cccccccccccc" in n for n in res.notes), res.notes
        assert any("all began after the one start" in n for n in res.notes), res.notes
    assert ends[0] == ends[1]


def test_a_refused_runs_record_at_a_failed_c0_does_not_clear_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The review's second sequence: the check allows a start on A (T0). Run R is refused
    # before its engine (T0 + 2 min). Run X from commit C passes (T0 + 30 min), started
    # without its own check. The 70B's C0 is given R alone: it fails (no counted run) and
    # in round 7 cleared the start, so a later check given X saw a pass on C while the box
    # was on A, and allowed a second counted run on A.
    r = refused_record(tmp_path, "r1", started_at=(T0 + dt.timedelta(minutes=2)).isoformat())
    x = smoke_record(tmp_path, "x1", commit=C, started=T0 + dt.timedelta(minutes=30))
    ctx, k = check_ctx(tmp_path / "box", RELEASE)
    assert check(ctx)[1] == 0
    res, after_c0 = c0_70b(tmp_path / "c0", monkeypatch, saved(ctx), refused=(r,))
    assert res.status == "FAIL"
    assert [s.run_id for s in after_c0.fp8_smoke_runs] == ["r1"]
    assert after_c0.fp8_smoke_starts == [m4.SmokeStart(RELEASE, T0)]  # kept
    after_c0.save(ctx.acceptance_dir / START_FILE)
    k.clock.sleep(4 * 3600)
    doc, code = check(ctx, x)
    assert code == 3 and "x1 ran on commit cccccccccccc" in doc["refused"], doc
    assert "pending_start" not in doc
    first = smoke_state(saved(ctx))
    # The same records the other way round (the check sees R and X first, then the C0):
    # the same file and the same refusals.
    ctx2, k2 = check_ctx(tmp_path / "box2", RELEASE)
    assert check(ctx2)[1] == 0
    k2.clock.sleep(4 * 3600)
    doc2, code2 = check(ctx2, x, refused=(r,))
    assert code2 == 3 and "x1 ran on commit cccccccccccc" in doc2["refused"], doc2
    res2, after2 = c0_70b(tmp_path / "c0b", monkeypatch, saved(ctx2), refused=(r,))
    assert res2.status == "FAIL" and smoke_state(after2) == first
    assert any("x1 ran on commit cccccccccccc" in n for n in res2.notes), res2.notes


def test_the_same_records_in_every_order_give_the_same_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One start allowed on A at T0. Run R refused (T0 + 2 min), run S1 from commit C
    # passed (T0 + 1 min), run S2 on A passed (T0 + 3 h, no check of its own). Each order
    # of the three records, each given to its own 70B C0 in turn (C0 adds no start), leaves
    # the same file, the same problems and the same C0 verdict at the end.
    import itertools

    recs = {
        "r1": (
            "refused",
            refused_record(tmp_path, "r1", started_at=(T0 + dt.timedelta(minutes=2)).isoformat()),
        ),
        "s1": (
            "record",
            smoke_record(tmp_path, "s1", commit=C, started=T0 + dt.timedelta(minutes=1)),
        ),
        "s2": ("record", smoke_record(tmp_path, "s2", started=T0 + dt.timedelta(hours=3))),
    }
    ends = set()
    for n, order in enumerate(itertools.permutations(recs)):
        state = allowed(0)
        for i, run_id in enumerate(order):
            kind, path = recs[run_id]
            given = (path,) if kind == "record" else ()
            refused = (path,) if kind == "refused" else ()
            _, state = c0_70b(
                tmp_path / f"p{n}" / str(i), monkeypatch, state, *given, refused=refused
            )
        # The last C0, given every record again (each the same record: no change): FAIL.
        res, state = c0_70b(
            tmp_path / f"p{n}" / "last",
            monkeypatch,
            state,
            recs["s1"][1],
            recs["s2"][1],
            refused=(recs["r1"][1],),
        )
        assert res.status == "FAIL", (order, res.notes)
        end = smoke_state(state)
        assert end[2] and end[5] is not None  # start problems, and the check refuses
        ends.add(repr(end))
    assert len(ends) == 1, ends


def test_a_typed_cost_never_replaces_a_run_from_the_benchs_record(tmp_path: Path) -> None:
    # The review of d884ea4: `--fp8-smoke f1 --fp8-smoke-usd 0` after f1's run-record.json
    # ($1.20) was kept replaced it, cost included, and the change was saved.
    ctx, k = check_ctx(tmp_path, RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(4000)
    f1 = smoke_record(
        tmp_path, "f1", passed=False, usd="1.20", started=T0 + dt.timedelta(minutes=1)
    )
    assert check(ctx, f1)[1] == 0
    before = saved(ctx)
    assert before.smoke_micros == 1_200_000
    ctx.start = before
    ctx.args.fp8_smoke_record = None
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = ["f1"], ["0"]
    doc, code = m4.before_smoke_check(ctx, ctx.args)
    assert code == 3 and "a typed --fp8-smoke entry never replaces" in doc["refused"], doc
    after = saved(ctx)
    assert after.smoke_micros == 1_200_000 and after.fp8_smoke_runs == before.fp8_smoke_runs
    assert after.fp8_smoke_starts == before.fp8_smoke_starts  # nothing allowed


def test_a_typed_cost_never_replaces_a_recorded_run_at_the_70b_c0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The review's C0 case: f1 (failed, $1.20, from its record) kept; C0 given
    # `--fp8-smoke f1 --fp8-smoke-usd 0` and p2's record (passed on A). It was PASS with
    # M4-to-date $0.93 where $2.13 was spent, and f1 was saved at $0.
    f1 = m4.smoke_record_run(
        smoke_record(tmp_path, "f1", passed=False, usd="1.20", started=T0 + dt.timedelta(minutes=1))
    )
    start = allowed(0, 2)
    start.fp8_smoke_runs.append(f1)
    ctx, k = make_ctx(tmp_path / "c0", phase="70b", start=start)
    box_ready(tmp_path / "c0", ctx, k, "70b", monkeypatch)
    start.save(ctx.acceptance_dir / START_FILE)
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = ["f1"], ["0"]
    p2 = smoke_record(tmp_path, "p2", started=T0 + dt.timedelta(hours=3))
    ctx.args.fp8_smoke_record = [str(p2)]
    answer_manual(ctx, k.clock, "c0", CONFIRM_70B, at=5)
    res = m4.run_item(ctx, "c0", m4.c0)
    assert res.status == "FAIL"
    assert any("a typed --fp8-smoke entry never replaces" in n for n in res.notes), res.notes
    kept = M4Start.load(ctx.acceptance_dir / START_FILE)
    assert kept.smoke_micros == 2_130_000  # f1's $1.20 kept, p2's $0.93 added
    assert res.numbers["plan"]["m4_to_date_usd"] == "2.1300"
    # Without the typed entry, the same C0 passes.
    ctx.args.fp8_smoke, ctx.args.fp8_smoke_usd = None, None
    ctx.start = kept
    assert m4.run_item(ctx, "c0", m4.c0).status == "PASS"


def test_which_given_run_may_replace_a_kept_one() -> None:
    typed = SmokeRun("r1", Decimal("1.00"))
    rec = SmokeRun("r1", Decimal("1.10"), commit=RELEASE, passed=False, started_at=T0)
    low = SmokeRun("r1", Decimal("0.90"), commit=RELEASE, passed=False, started_at=T0)
    other = SmokeRun("r1", Decimal("1.10"), commit=RELEASE, passed=True, started_at=T0)
    start = M4Start(started_at=T0, fp8_smoke_runs=[typed])
    # A bench record replaces a typed entry at a cost at least as high.
    assert start.run_conflicts([rec]) == [] and start.with_runs([rec]).fp8_smoke_runs == [rec]
    # A lower cost never replaces a kept one, and the kept run stays.
    (why,) = start.run_conflicts([low])
    assert "a lower cost never replaces a kept one" in why
    assert start.with_runs([low]).fp8_smoke_runs == [typed]
    # A typed entry never replaces a typed one either (unless it is the same).
    assert start.run_conflicts([typed]) == []
    assert start.run_conflicts([SmokeRun("r1", Decimal("2"))]) != []
    kept = start.with_runs([rec])
    # The same record again changes nothing; a different record or a typed entry: refused.
    assert kept.run_conflicts([rec]) == [] and kept.with_runs([rec]) == kept
    assert "differs from the bench record kept" in kept.run_conflicts([other])[0]
    assert "never replaces a run from the bench" in kept.run_conflicts([typed])[0]
    assert kept.with_runs([other, typed]) == kept


def test_a_run_record_kept_round_trips_equal(tmp_path: Path) -> None:
    # A record given again after m4-start.json was read back is the same entry, a run
    # that got no pod too (its commit and result are kept now).
    stock = m4.smoke_record_run(
        smoke_record(tmp_path, "w1", passed=False, usd="0", events=[], started=T0)
    )
    assert stock.no_pod and stock.recorded
    # A counted run and a run refused before its engine, from their records, too.
    counted = m4.smoke_record_run(smoke_record(tmp_path, "c1", passed=False, started=T0))
    refused = m4.refused_smoke_run(
        refused_record(tmp_path, "r1", started_at=(T0 + dt.timedelta(minutes=2)).isoformat())
    )
    assert counted.recorded and refused.recorded
    path = tmp_path / START_FILE
    runs = [stock, counted, refused]
    M4Start(started_at=T0, fp8_smoke_runs=runs).save(path)
    back = M4Start.load(path)
    assert back.run_conflicts(runs) == [] and back.with_runs(runs) == back


def test_a_run_after_a_refused_run_needs_its_own_check(tmp_path: Path) -> None:
    # One check, one run, counted or not (the operator's reading, stricter than one
    # counted run per start). The check allows a start on A (T0); run R is refused before
    # its engine (T0 + 2 min); run X on A passes (T0 + 30 min) with no check of its own.
    r = refused_record(tmp_path, "r1", started_at=(T0 + dt.timedelta(minutes=2)).isoformat())
    x = smoke_record(tmp_path, "x1", started=T0 + dt.timedelta(minutes=30))
    ctx, k = check_ctx(tmp_path / "no-check", RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(3600)
    doc, code = check(ctx, x, refused=(r,))
    assert code == 3 and "FP8 smoke runs r1, x1 all began after the one start" in doc["refused"]
    assert "each run, counted or not, needs its own check" in doc["refused"]
    # With a check of its own between them (T0 + 10 min), the same two runs are clean.
    ctx2, k2 = check_ctx(tmp_path / "own-check", RELEASE)
    assert check(ctx2)[1] == 0
    k2.clock.sleep(600)
    doc2, code2 = check(ctx2, refused=(r,))
    assert code2 == 0, doc2
    k2.clock.sleep(3600)
    kept = saved(ctx2).with_runs([m4.smoke_record_run(x)])
    assert kept.start_problems() == [] and kept.order_problems() == []
    assert kept.release_pass(RELEASE) is not None


# --- the review of 0a79936: a refused run's two records give the same answer ---------------


def refused_run_both_records(tmp_path: Path, run_id: str) -> tuple[Path, Path]:
    """A run whose one pod was refused at create before any engine started, and the two
    records the bench writes for it (runner.py `_write_run_records`), by the bench's own
    writers: its `run-record.json` and its `refused-before-engine.json`, one experiment id."""
    import uuid

    from loom_bench.refused_pods import refused_before_engine, write_record
    from loom_bench.run_record import write_run_record

    run_dir = tmp_path / f"bench-{run_id}"
    run_dir.mkdir(parents=True)
    events: list[dict[str, Any]] = [
        {"kind": "pod_create_answer", "pod": "fakepod000021"},
        {
            "kind": "pod_refused",
            "pod": "fakepod000021",
            "stage": "create",
            "reason": "misplaced",
            "error": "placed outside data_center_ids; terminated",
            "terminated": True,
            "accrued_micros": 4_200,
        },
    ]
    refused = refused_before_engine(events)
    assert refused is not None  # the bench writes both records for this run
    started = T0 + dt.timedelta(minutes=2)
    common: dict[str, Any] = {
        "experiment_id": uuid.uuid5(uuid.NAMESPACE_URL, run_id),
        "experiment": "runpod-smoke-fp8",
        "git_sha": RELEASE,
        "status": "failed",
        "reason": "PodMisplaced",
        "spent_micros": 4_200,
        "started_at": started,
        "ended_at": started + dt.timedelta(minutes=3),
    }
    ref = write_record(run_dir, refused=refused, **common)
    rec = write_run_record(run_dir, git_dirty=False, events=events, **common)
    return rec, ref


REFUSED_RUN_RECORD = "give that run's refused-before-engine.json"


def test_a_refused_runs_run_record_is_refused_so_the_order_does_not_count_it(
    tmp_path: Path,
) -> None:
    # The review of 0a79936: given as --fp8-smoke-record first, the run-record of a run
    # refused before its engine was a counted, failed run, and its refused record was then
    # refused as a conflict; given the other way, it was not counted. Now only the refused
    # record is taken for such a run, so both orders keep one run that is not counted.
    rec, ref = refused_run_both_records(tmp_path, "r2")
    with pytest.raises(m4.UsageError, match=REFUSED_RUN_RECORD):
        m4.smoke_record_run(rec)
    assert not m4.refused_smoke_run(ref).counted
    ends = []
    for first in ("run-record", "refused"):
        ctx, k = check_ctx(tmp_path / first, RELEASE)
        assert check(ctx)[1] == 0
        k.clock.sleep(3600)
        if first == "run-record":
            with pytest.raises(m4.UsageError, match=REFUSED_RUN_RECORD):
                check(ctx, rec)
            assert saved(ctx).fp8_smoke_runs == []  # nothing kept from the refused call
            doc, code = check(ctx, refused=(ref,))
        else:
            doc, code = check(ctx, refused=(ref,))
            with pytest.raises(m4.UsageError, match=REFUSED_RUN_RECORD):
                check(ctx, rec)
        assert code == 0 and doc["fp8_smoke_runs_left"] == 2, doc
        kept = saved(ctx)
        run_id = m4.refused_smoke_run(ref).run_id
        assert [(r.run_id, r.counted) for r in kept.fp8_smoke_runs] == [(run_id, False)]
        ends.append(smoke_state(kept))
    assert ends[0] == ends[1]
    # Both in one call: refused too (the run-record, not a "given twice").
    ctx, k = check_ctx(tmp_path / "both", RELEASE)
    assert check(ctx)[1] == 0
    k.clock.sleep(3600)
    with pytest.raises(m4.UsageError, match=REFUSED_RUN_RECORD):
        check(ctx, rec, refused=(ref,))


def test_a_refused_runs_run_record_at_the_70bs_c0_is_refused_in_either_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Allowed starts on A at T0 and T0 + 1 h. Run R (both records) is refused before its
    # engine at T0 + 2 min; run S1 on A passes at T0 + 1 h 1 min. At the 70B's C0, R's
    # run-record is refused whichever order the records come in, and R is never counted.
    rec, ref = refused_run_both_records(tmp_path, "r3")
    s1 = smoke_record(tmp_path, "s1", started=T0 + dt.timedelta(hours=1, minutes=1))
    ends = []
    for first in ("run-record", "refused"):
        start = allowed(0, 1)
        if first == "run-record":
            res, start = c0_70b(tmp_path / "a1", monkeypatch, start, s1, rec)
            assert res.status == "FAIL"
            assert any(REFUSED_RUN_RECORD in n for n in res.notes), res.notes
            res, start = c0_70b(tmp_path / "a2", monkeypatch, start, s1, refused=(ref,))
            assert res.status == "PASS", res.notes
        else:
            res, start = c0_70b(tmp_path / "b1", monkeypatch, start, s1, refused=(ref,))
            assert res.status == "PASS", res.notes
            res, start = c0_70b(tmp_path / "b2", monkeypatch, start, s1, rec)
            assert res.status == "FAIL"
            assert any(REFUSED_RUN_RECORD in n for n in res.notes), res.notes
        assert [r.run_id for r in start.counted_smoke_runs] == ["s1"]
        ends.append(sorted((r.run_id, r.counted, str(r.usd)) for r in start.fp8_smoke_runs))
    assert ends[0] == ends[1]
