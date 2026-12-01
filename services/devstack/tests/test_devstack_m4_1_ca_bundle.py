"""M4-1 T6: the trust bundle `loom-deploy` renders, as a pure function
(docs/m4-1-ca-rollover-spec.md, "The new setting", "loom-deploy rules": Bundle (pure)).

`deploy.ca_bundle(pod_ca_crt, pod_ca_next)`: `pod_ca_crt` is the `crt` of the secret
`pod-ca`, `pod_ca_next` the raw value of `pod-ca-next` (None when it has no AWSCURRENT
version). It returns the bundle text the gateway (`pod-ca.crt`) and the manager
(`ca-bundle.crt`) get: `pod-ca`'s certificate plus `pod-ca-next`'s, each once (by DER),
sorted by sha256 of the DER, each re-encoded as PEM (`ssl.DER_cert_to_PEM_cert`). So the
switch step (A,B becoming B,A) leaves the file byte-identical.

`pod-ca-next` is empty in normal operation: absent, `{}` or a blank `crt` give `pod-ca`'s
certificate alone. Everything else that is not one or more CA certificates is refused
with `deploy.Refused` (exit 2) naming the secret and never its value: text outside
CERTIFICATE blocks (a pasted private key, junk), a key other than `crt`, not a JSON
object, a CERTIFICATE block that is not a certificate (bad base64, or base64 that is not
DER), a certificate that is not a CA; and `pod-ca`'s `crt` holding more or fewer than one
certificate. An expired CA in `pod-ca-next` is kept, with a warning (stderr).

`deploy.check_signer_left(signer_der, manager_starts)` (review round 3): the manager
refuses to start when its signing CA has `server_cert_renew_before_s` (2 days,
`config/serving.yaml`) or less left (`manager.py`, `Manager.start`). So an apply that
brings the poolmgr up refuses (naming `pod-ca`) a signer with 2 days or less left, expired
included; an apply that does not (`--only` without the poolmgr) only warns.

Pure: no openssl, no files; runs on Windows too. The CA checks that need openssl (v3
BasicConstraints, key pairs, the client certificate's chain) are T7's.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import ssl
from collections.abc import Callable

import pytest
import yaml
from devstack_m3_kit import ROOT, PodCa, make_pod_ca

from loom_devstack import deploy

DAY = dt.timedelta(days=1)


@pytest.fixture(scope="module")
def cas() -> dict[str, PodCa]:
    return {
        "a": make_pod_ca("Loom pod CA A"),
        "b": make_pod_ca("Loom pod CA B"),
        "c": make_pod_ca("Loom pod CA C"),
        "same-name": make_pod_ca("Loom pod CA A"),
        "expired": make_pod_ca(
            "Loom pod CA expired", days=30, start=dt.datetime.now(dt.UTC) - 60 * DAY
        ),
        "1-day": make_pod_ca("Loom pod CA 1 day", days=1),
        "3-days": make_pod_ca("Loom pod CA 3 days", days=3),
    }


def ders(text: str) -> list[bytes]:
    """The DER of each CERTIFICATE block in `text`, in order."""
    out = []
    rest = text
    begin, end = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
    while begin in rest:
        start = rest.index(begin)
        stop = rest.index(end, start) + len(end)
        out.append(ssl.PEM_cert_to_DER_cert(rest[start:stop]))
        rest = rest[stop:]
    return out


def canonical(*certs: PodCa) -> str:
    unique = {c.der: c for c in certs}
    ordered = sorted(unique, key=lambda d: hashlib.sha256(d).hexdigest())
    return "".join(ssl.DER_cert_to_PEM_cert(d) for d in ordered)


def nxt(*certs: PodCa, sep: str = "") -> str:
    return json.dumps({"crt": sep.join(c.crt for c in certs)})


# ---------------------------------------------------------------- empty pod-ca-next


@pytest.mark.parametrize(
    "value",
    [None, "{}", '{"crt": ""}', '{"crt": "  \\n\\n"}'],
    ids=["absent", "empty-object", "empty-crt", "blank-crt"],
)
def test_an_empty_pod_ca_next_gives_pod_ca_alone(cas: dict[str, PodCa], value: str | None) -> None:
    out = deploy.ca_bundle(cas["a"].crt, value)
    assert ders(out) == [cas["a"].der]
    assert out == canonical(cas["a"])


# ---------------------------------------------------------------- the bundle


def test_pod_ca_next_is_added(cas: dict[str, PodCa]) -> None:
    out = deploy.ca_bundle(cas["a"].crt, nxt(cas["b"]))
    assert sorted(ders(out)) == sorted([cas["a"].der, cas["b"].der])
    assert out == canonical(cas["a"], cas["b"])


def test_several_certificates_in_pod_ca_next(cas: dict[str, PodCa]) -> None:
    out = deploy.ca_bundle(cas["a"].crt, nxt(cas["b"], cas["c"], sep="\n"))
    assert out == canonical(cas["a"], cas["b"], cas["c"])


def test_the_switch_leaves_the_bundle_byte_identical(cas: dict[str, PodCa]) -> None:
    """Step 1 (pod-ca A, next B) and step 2 (pod-ca B, next A) render the same bytes."""
    step1 = deploy.ca_bundle(cas["a"].crt, nxt(cas["b"]))
    step2 = deploy.ca_bundle(cas["b"].crt, nxt(cas["a"]))
    assert step1 == step2
    assert [hashlib.sha256(d).hexdigest() for d in ders(step1)] == sorted(
        hashlib.sha256(d).hexdigest() for d in ders(step1)
    )


@pytest.mark.parametrize("dup", ["pod-ca-again", "twice-in-next"])
def test_a_certificate_appears_once(cas: dict[str, PodCa], dup: str) -> None:
    a, b = cas["a"], cas["b"]
    value = nxt(a) if dup == "pod-ca-again" else nxt(b, b)
    want = canonical(a) if dup == "pod-ca-again" else canonical(a, b)
    assert deploy.ca_bundle(a.crt, value) == want


def test_same_name_cas_are_both_kept(cas: dict[str, PodCa]) -> None:
    out = deploy.ca_bundle(cas["a"].crt, nxt(cas["same-name"]))
    assert out == canonical(cas["a"], cas["same-name"])


def test_certificates_are_re_encoded(cas: dict[str, PodCa]) -> None:
    """CRLF line ends, other line lengths and text-free whitespace between blocks: the
    output is the canonical PEM of each certificate."""
    b = cas["b"]
    body = base64.b64encode(b.der).decode()
    odd = (
        "-----BEGIN CERTIFICATE-----\r\n"
        + "\r\n".join(body[i : i + 76] for i in range(0, len(body), 76))
        + "\r\n-----END CERTIFICATE-----\r\n\r\n"
    )
    assert deploy.ca_bundle(cas["a"].crt, json.dumps({"crt": "\n" + odd})) == canonical(cas["a"], b)


def test_an_expired_ca_is_kept_with_a_warning(
    cas: dict[str, PodCa], capsys: pytest.CaptureFixture[str]
) -> None:
    out = deploy.ca_bundle(cas["a"].crt, nxt(cas["expired"]))
    assert out == canonical(cas["a"], cas["expired"])
    said = capsys.readouterr()
    assert "expired" in (said.out + said.err).lower(), said


def test_a_valid_bundle_prints_no_warning(
    cas: dict[str, PodCa], capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.ca_bundle(cas["a"].crt, nxt(cas["b"]))
    said = capsys.readouterr()
    assert "expired" not in (said.out + said.err).lower(), said


# ---------------------------------------------------------------- refusals


def junk_block() -> str:
    """A CERTIFICATE block whose base64 decodes, but not to a certificate."""
    body = base64.b64encode(b"m41-not-a-certificate-" + b"x" * 60).decode()
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


def bad_base64_block() -> str:
    return "-----BEGIN CERTIFICATE-----\nm41!!not*base64%%%\n-----END CERTIFICATE-----\n"


REFUSED_NEXT: dict[str, Callable[[dict[str, PodCa]], str]] = {
    "not-json": lambda c: "m41-not-json " + c["b"].crt,
    "json-array": lambda c: json.dumps([c["b"].crt]),
    "json-string": lambda c: json.dumps(c["b"].crt),
    "crt-not-a-string": lambda c: json.dumps({"crt": 41}),
    "a-key-besides-crt": lambda c: json.dumps({"crt": c["b"].crt, "key": c["b"].key}),
    "only-a-key": lambda c: json.dumps({"key": c["b"].key}),
    "a-private-key-in-crt": lambda c: json.dumps({"crt": c["b"].crt + c["b"].key}),
    "junk-text-before": lambda c: json.dumps({"crt": "m41-junk-text\n" + c["b"].crt}),
    "junk-text-after": lambda c: json.dumps({"crt": c["b"].crt + "m41-junk-text\n"}),
    "junk-text-only": lambda c: json.dumps({"crt": "m41-junk-text-only\n"}),
    "junk-der-in-a-block": lambda c: json.dumps({"crt": c["b"].crt + junk_block()}),
    "bad-base64-in-a-block": lambda c: json.dumps({"crt": bad_base64_block()}),
    "unterminated-block": lambda c: json.dumps({"crt": c["b"].crt.rsplit("-----END", 1)[0]}),
    "a-leaf-not-a-ca": lambda c: json.dumps({"crt": c["b"].client_crt}),
}


def value_parts(value: str) -> list[str]:
    """Pieces of a value that must not appear in a message: each line of 16 or more
    characters (PEM base64 lines; JSON's escaped newlines count as line ends) other than
    the PEM armour, and the `m41-` junk markers."""
    lines = [ln.strip() for ln in value.replace("\\n", "\n").splitlines()]
    parts = [ln for ln in lines if len(ln) >= 16 and not ln.startswith("-----")]
    return parts + re.findall(r"m41-[A-Za-z0-9*%!-]+", value)


@pytest.mark.parametrize("case", sorted(REFUSED_NEXT))
def test_a_bad_pod_ca_next_is_refused(cas: dict[str, PodCa], case: str) -> None:
    value = REFUSED_NEXT[case](cas)
    with pytest.raises(deploy.Refused) as e:
        deploy.ca_bundle(cas["a"].crt, value)
    message = str(e.value)
    assert "pod-ca-next" in message, message
    for part in value_parts(value):
        assert part not in message, f"the refusal shows part of the value: {message}"


@pytest.mark.parametrize("case", ["two-certificates", "no-certificate", "junk", "a-leaf"])
def test_pod_ca_must_hold_exactly_one_ca_certificate(cas: dict[str, PodCa], case: str) -> None:
    crt = {
        "two-certificates": cas["a"].crt + cas["b"].crt,
        "no-certificate": "m41-no-certificate-here\n",
        "junk": junk_block(),
        "a-leaf": cas["a"].client_crt,
    }[case]
    with pytest.raises(deploy.Refused) as e:
        deploy.ca_bundle(crt, None)
    message = str(e.value)
    assert "pod-ca" in message, message
    for part in value_parts(crt):
        assert part not in message, f"the refusal shows part of the value: {message}"


# ---------------------------------------------------------------- the signer's lifetime


def test_the_signer_minimum_matches_the_managers_renew_before() -> None:
    doc = yaml.safe_load((ROOT / "config" / "serving.yaml").read_text(encoding="utf-8"))
    assert doc["lifecycle"]["server_cert_renew_before_s"] == deploy.SIGNER_MIN_LEFT_S


@pytest.mark.parametrize("name", ["expired", "1-day"])
def test_a_signer_with_2_days_or_less_is_refused_when_the_manager_starts(
    cas: dict[str, PodCa], name: str
) -> None:
    with pytest.raises(deploy.Refused) as e:
        deploy.check_signer_left(cas[name].der, manager_starts=True)
    assert deploy.secret_id("pod-ca") in str(e.value), e.value
    assert cas[name].crt.splitlines()[1] not in str(e.value)


@pytest.mark.parametrize("name", ["expired", "1-day"])
def test_a_signer_with_2_days_or_less_is_a_warning_when_the_manager_does_not_start(
    cas: dict[str, PodCa], name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.check_signer_left(cas[name].der, manager_starts=False)
    said = capsys.readouterr()
    assert "warning" in (said.out + said.err).lower(), said
    assert deploy.secret_id("pod-ca") in said.out + said.err, said


@pytest.mark.parametrize("name", ["a", "3-days"])
def test_a_signer_with_more_than_2_days_passes_quietly(
    cas: dict[str, PodCa], name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.check_signer_left(cas[name].der, manager_starts=True)
    said = capsys.readouterr()
    assert "warning" not in (said.out + said.err).lower(), said


GOOD_PENDING = {"signer": "a" * 64, "bundle": ["a" * 64, "b" * 64], "client": None}


@pytest.mark.parametrize(
    "value",
    [
        "not a list",
        {"signer": "a" * 64},
        [GOOD_PENDING, {"signer": 1, "bundle": []}],
        [GOOD_PENDING, "junk"],
    ],
    ids=["not-a-list", "an-object", "a-bad-entry", "a-string-entry"],
)
def test_a_malformed_pod_ca_pending_is_a_warning(
    value: object, capsys: pytest.CaptureFixture[str]
) -> None:
    """`pending_pod_cas` keeps the readable entries and warns, as for a marker that cannot
    be read: the guards then check against fewer managers than may run."""
    got = deploy.pending_pod_cas({"pod_ca_pending": value})
    assert got == ([GOOD_PENDING] if isinstance(value, list) else []), got
    said = capsys.readouterr()
    assert "warning" in (said.out + said.err).lower(), said


@pytest.mark.parametrize(
    "marker",
    [None, {"release": "c3" * 20}, {"pod_ca_pending": []}, {"pod_ca_pending": [GOOD_PENDING]}],
)
def test_a_readable_pod_ca_pending_is_quiet(
    marker: dict[str, object] | None, capsys: pytest.CaptureFixture[str]
) -> None:
    """No marker, one from before M4-1 (no `pod_ca_pending`), or a well-formed list."""
    deploy.pending_pod_cas(marker)
    said = capsys.readouterr()
    assert "warning" not in (said.out + said.err).lower(), said
