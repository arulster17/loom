"""Trivy findings pinned per resource (gate audit 2.18, 2026-12-05): `scripts/trivy_pin.py`,
the pin `.github/terraform/trivy-findings.json` against the ignore file, the code and the
README, and the CI step that runs trivy without the ignore file.

The ignore file matches a check ID and a file, so a resource added later to an accepted
file was muted with no review. The pin lists each finding per resource with who reviewed
it: the user (2026-11-19, M3 test mode; CI checks trivy reports it on that tree) or
nobody yet (pending, LM11). Both sets are frozen here, so a change to either shows in a
test diff."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
PIN = ROOT / ".github" / "terraform" / "trivy-findings.json"
IGNORE = ROOT / ".github" / "terraform" / "trivyignore.yaml"
CI = ROOT / ".github" / "workflows" / "ci.yml"
PLATFORM = ROOT / "infra" / "aws" / "platform"
STACKS = ("infra/aws/platform", "infra/aws/state")

M3_SECRETS = (
    "stripe",
    "auth",
    "internal-token",
    "app-db-password",
    "redis",
    "pod-ca",
    "poolmgr-client",
    "ses-smtp",
    "grafana",
    "serving-runpod-key",
)
ECR = ("gateway", "billing", "web", "poolmgr", "devstack", "caddy")

# (stack, check ID, resource): what the user accepted for M3 on 2026-11-19 (test mode
# only), per resource. Adding to this set records a user's acceptance: it needs the user's
# words, by name, in the PR.
USER_ACCEPTED = frozenset(
    {
        ("infra/aws/platform", "AWS-0017", "aws_cloudwatch_log_group.platform"),
        ("infra/aws/platform", "AWS-0017", "aws_cloudwatch_log_group.prometheus"),
        ("infra/aws/platform", "AWS-0017", "aws_cloudwatch_log_group.serving_reaper"),
        ("infra/aws/platform", "AWS-0027", "aws_ebs_volume.data"),
        *(("infra/aws/platform", "AWS-0033", f'aws_ecr_repository.loom["{k}"]') for k in ECR),
        ("infra/aws/platform", "AWS-0066", "aws_lambda_function.serving_reaper"),
        ("infra/aws/platform", "AWS-0089", "aws_s3_bucket.leases"),
        ("infra/aws/platform", "AWS-0089", "aws_s3_bucket.releases"),
        ("infra/aws/platform", "AWS-0090", "aws_s3_bucket.leases"),
        ("infra/aws/platform", "AWS-0090", "aws_s3_bucket.releases"),
        ("infra/aws/platform", "AWS-0095", "aws_sns_topic.alerts"),
        *(
            ("infra/aws/platform", "AWS-0098", f'aws_secretsmanager_secret.platform["{k}"]')
            for k in M3_SECRETS
        ),
        ("infra/aws/platform", "AWS-0104", "aws_security_group.instance"),
        (
            "infra/aws/platform",
            "AWS-0132",
            "aws_s3_bucket_server_side_encryption_configuration.leases",
        ),
        (
            "infra/aws/platform",
            "AWS-0132",
            "aws_s3_bucket_server_side_encryption_configuration.releases",
        ),
        ("infra/aws/platform", "AWS-0133", "aws_db_instance.platform"),
        ("infra/aws/platform", "AWS-0143", "aws_iam_user.ses_smtp"),
        ("infra/aws/platform", "AWS-0178", "aws_vpc.platform"),
        ("infra/aws/state", "AWS-0089", "aws_s3_bucket.state"),
        ("infra/aws/state", "AWS-0132", "aws_s3_bucket_server_side_encryption_configuration.state"),
    }
)
# Muted since M4 with no review by the user (LM11). A new entry here is a new finding nobody
# reviewed: it needs the user's review, not just a test change.
PENDING_LM11 = frozenset(
    {
        ("infra/aws/platform", "AWS-0098", 'aws_secretsmanager_secret.platform["pod-ca-next"]'),
        (
            "infra/aws/platform",
            "AWS-0098",
            'aws_secretsmanager_secret.platform["poolmgr-runpod-key"]',
        ),
        ("infra/aws/platform", "AWS-0098", 'aws_secretsmanager_secret.platform["poolmgr-ssh"]'),
        (
            "infra/aws/platform",
            "AWS-0098",
            'aws_secretsmanager_secret.platform["poolmgr-lease-writer"]',
        ),
        ("infra/aws/platform", "AWS-0143", "aws_iam_user.poolmgr_lease_writer"),
    }
)


@pytest.fixture(scope="module")
def pin_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("trivy_pin", ROOT / "scripts/trivy_pin.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def pins() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(PIN.read_text(encoding="utf-8"))
    return doc


def entries() -> list[tuple[str, dict[str, str]]]:
    return [(name, f) for name, stack in pins()["stacks"].items() for f in stack["findings"]]


# ------------------------------------------------------------------ the script


def scan(path: Path, findings: list[tuple[str, str, str]], **extra: Any) -> Path:
    """A trivy JSON report: FAIL findings (id, target, resource), one PASS, targets."""
    targets = sorted({t for _, t, _ in findings} | set(extra.get("targets", ())))
    results = []
    for t in targets:
        mis = [
            {"ID": i, "Status": "FAIL", "CauseMetadata": {"Resource": r}}
            for i, tt, r in findings
            if tt == t
        ]
        mis.append({"ID": "AWS-0001", "Status": "PASS", "CauseMetadata": {"Resource": "x.y"}})
        results.append({"Target": t, "Class": "config", "Misconfigurations": mis})
    path.write_text(json.dumps({"Results": results}))
    return path


A = ("AWS-0098", "secrets.tf", 'aws_secretsmanager_secret.platform["a"]')
B = ("AWS-0143", "iam.tf", "aws_iam_user.u")


def pin_doc(*rows: tuple[tuple[str, str, str], str], targets: tuple[str, ...]) -> dict[str, Any]:
    findings = [{"id": i, "target": t, "resource": r, "review": lab} for (i, t, r), lab in rows]
    return {"stacks": {"s": {"targets": list(targets), "findings": findings}}}


def ignore_file(path: Path, entries: list[tuple[str, str]]) -> Path:
    """An ignore file in the documented form: one entry per (check ID, file)."""
    lines = ["misconfigurations:"]
    for check, file in entries:
        lines += [f"  - id: {check}", f'    paths: ["{file}"]', "    statement: >-", "      x"]
    path.write_text("\n".join(lines) + "\n")
    return path


def run_check(
    pin_script: ModuleType,
    tmp_path: Path,
    doc: dict[str, Any],
    head: list[tuple[str, str, str]],
    accepted: list[tuple[str, str, str]],
    ignored: list[tuple[str, str]] | None = None,
    **extra: Any,
) -> list[str]:
    """`ignored`: the accepted tree's ignore entries (default: one per accepted finding)."""
    h = scan(tmp_path / "head.json", head, **extra)
    a = scan(tmp_path / "accepted.json", accepted)
    entries = [(i, t) for i, t, _ in accepted] if ignored is None else ignored
    ig = ignore_file(tmp_path / "accepted-trivyignore.yaml", entries or [("AWS-0000", "x.tf")])
    problems, _ = pin_script.check("s", doc, h, a, ig)
    return list(problems)


def test_the_pinned_set_passes_and_any_difference_fails(
    pin_script: ModuleType, tmp_path: Path
) -> None:
    user, pending = pin_script.USER, pin_script.PENDING
    doc = pin_doc((A, user), (B, pending), targets=("iam.tf", "secrets.tf"))
    assert run_check(pin_script, tmp_path, doc, [A, B], [A]) == []
    # A new resource with an accepted check ID in an accepted file: fails.
    new = ("AWS-0098", "secrets.tf", 'aws_secretsmanager_secret.platform["b"]')
    (problem,) = run_check(pin_script, tmp_path, doc, [A, B, new], [A])
    assert "new finding" in problem and "needs the user's review" in problem
    # A second instance of a pinned finding: fails.
    (problem,) = run_check(pin_script, tmp_path, doc, [A, A, B], [A])
    assert "new finding (x1)" in problem
    # A pinned finding trivy no longer reports: fails (it leaves the pin).
    (problem,) = run_check(pin_script, tmp_path, doc, [A], [A], targets=("iam.tf",))
    assert "pinned but not reported" in problem


def test_scanned_files_must_match_the_pin(pin_script: ModuleType, tmp_path: Path) -> None:
    """A file trivy could not read drops out of its targets; a new file joins them."""
    doc = pin_doc((A, pin_script.USER), targets=("secrets.tf", "variables.tf"))
    assert run_check(pin_script, tmp_path, doc, [A], [A], targets=("variables.tf",)) == []
    problems = run_check(pin_script, tmp_path, doc, [A], [A])
    assert problems == ["pinned but not scanned: variables.tf (gone, or trivy could not read it)"]
    problems = run_check(pin_script, tmp_path, doc, [A], [A], targets=("variables.tf", "x.tf"))
    assert problems == ["scanned but not pinned: x.tf (a new file)"]


def test_review_labels_are_checked_against_the_accepted_tree(
    pin_script: ModuleType, tmp_path: Path
) -> None:
    user, pending = pin_script.USER, pin_script.PENDING
    targets = ("iam.tf", "secrets.tf")
    mislabelled_user = pin_doc((A, user), (B, user), targets=targets)
    (problem,) = run_check(pin_script, tmp_path, mislabelled_user, [A, B], [A])
    assert "no recorded review covers it" in problem
    mislabelled_pending = pin_doc((A, pending), (B, pending), targets=targets)
    (problem,) = run_check(pin_script, tmp_path, mislabelled_pending, [A, B], [A])
    assert "but the user accepted it on 2026-11-19" in problem
    unknown = pin_doc((A, "ok"), (B, pending), targets=targets)
    (problem,) = run_check(pin_script, tmp_path, unknown, [A, B], [A])
    assert "not exactly one of" in problem


def test_the_users_label_needs_an_entry_the_user_accepted(
    pin_script: ModuleType, tmp_path: Path
) -> None:
    """A finding trivy reports on the accepted tree is the user's only if that tree's
    ignore file (the user's 13 entries) mutes its check ID in its file: a check a newer
    trivy adds fires on old resources too, and nobody reviewed it."""
    user, pending = pin_script.USER, pin_script.PENDING
    targets = ("iam.tf", "secrets.tf")
    only_a = [(A[0], A[1])]
    doc = pin_doc((A, user), (B, user), targets=targets)
    (problem,) = run_check(pin_script, tmp_path, doc, [A, B], [A, B], only_a)
    assert "has no entry for its check ID and file" in problem, problem
    doc = pin_doc((A, user), (B, pending), targets=targets)
    assert run_check(pin_script, tmp_path, doc, [A, B], [A, B], only_a) == []
    # Same check ID, another file: not covered either.
    other_file = [(A[0], A[1]), (B[0], "secrets.tf")]
    doc = pin_doc((A, user), (B, user), targets=targets)
    (problem,) = run_check(pin_script, tmp_path, doc, [A, B], [A, B], other_file)
    assert "has no entry for its check ID and file" in problem, problem


def test_the_ignore_file_is_read_in_its_documented_form(
    pin_script: ModuleType, tmp_path: Path
) -> None:
    """The script reads the ignore file without YAML (stdlib only on the runner): the
    current file reads as YAML does, and an entry in another form fails rather than
    dropping out."""
    entries = yaml.safe_load(IGNORE.read_text(encoding="utf-8"))["misconfigurations"]
    want = {(e["id"], path) for e in entries for path in e["paths"]}
    assert pin_script.read_ignore(IGNORE) == want
    assert len(entries) == 13
    odd = tmp_path / "odd.yaml"
    odd.write_text(
        'misconfigurations:\n  - id: AWS-0001\n    paths: ["a.tf"]\n'
        "  - id: AWS-0002\n    paths:\n      - b.tf\n"
    )
    with pytest.raises(pin_script.Unusable, match="1 of them in the documented form"):
        pin_script.read_ignore(odd)


def test_unusable_trivy_output_fails(pin_script: ModuleType, tmp_path: Path) -> None:
    doc = pin_doc(targets=())
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"Results": []}))
    ig = ignore_file(tmp_path / "ignore.yaml", [(A[0], A[1])])
    problems, _ = pin_script.check("s", doc, empty, empty, ig)
    assert problems and "no Results" in problems[0]
    missing = tmp_path / "missing.json"
    problems, _ = pin_script.check("s", doc, missing, empty, ig)
    assert problems and "unreadable" in problems[0]
    head = scan(tmp_path / "head.json", [A])
    problems, _ = pin_script.check("s", doc, head, head, tmp_path / "no-ignore.yaml")
    assert problems and "unreadable" in problems[0]
    assert pin_script.check("other", doc, empty, empty, ig)[0] == ["no pin for stack other"]


def test_a_mismatch_prints_the_pin_trivy_makes(
    pin_script: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ready to paste after review; a finding the user did not accept is pending."""
    doc = {"stacks": {"s": {"targets": [], "findings": []}}}
    pins_file = tmp_path / "pins.json"
    pins_file.write_text(json.dumps(doc))
    head = scan(tmp_path / "head.json", [A, B])
    accepted = scan(tmp_path / "accepted.json", [A])
    ig = ignore_file(tmp_path / "ignore.yaml", [(A[0], A[1])])
    args = ["--stack", "s", "--pins", str(pins_file), "--accepted", str(accepted)]
    args += ["--accepted-ignore", str(ig), str(head)]
    assert pin_script.main(args) == 1
    out = capsys.readouterr().out
    printed = json.loads(out[out.index("{") :])
    assert printed["targets"] == ["iam.tf", "secrets.tf"]
    assert {(f["resource"], f["review"]) for f in printed["findings"]} == {
        (A[2], pin_script.USER),
        (B[2], pin_script.PENDING),
    }
    pins_file.write_text(json.dumps({"stacks": {"s": printed}}))
    assert pin_script.main(args) == 0
    assert pin_script.check_id("AVD-AWS-0098") == "AWS-0098"


# ------------------------------------------------------------------ the pin


def test_review_labels_are_the_frozen_sets() -> None:
    """Who reviewed what, per resource. The user's set is the 2026-11-19 acceptance; the
    pending set is what M4 added under it with no review (README "Muted since M4")."""
    labelled: dict[str, set[tuple[str, str, str]]] = {}
    for stack, f in entries():
        labelled.setdefault(f["review"], set()).add((stack, f["id"], f["resource"]))
    assert set(labelled) <= {"user-2026-11-19", "pending-LM11"}, set(labelled)
    assert labelled.get("user-2026-11-19", set()) == USER_ACCEPTED
    assert labelled.get("pending-LM11", set()) == PENDING_LM11
    assert set(pins()["stacks"]) == set(STACKS)
    counts = Counter((stack, f["id"], f["target"], f["resource"]) for stack, f in entries())
    assert max(counts.values()) == 1, "a duplicate pin entry: say why trivy reports it twice"


def test_pin_and_ignore_file_cover_each_other() -> None:
    """Each pinned (ID, file) is muted by an ignore entry naming that file, and each
    ignore entry's (ID, file) mutes at least one pinned finding: no stale ignore."""
    ignores = yaml.safe_load(IGNORE.read_text(encoding="utf-8"))["misconfigurations"]
    ignored = {(e["id"], path) for e in ignores for path in e["paths"]}
    pinned = {(f["id"], f["target"]) for _, f in entries()}
    assert pinned - ignored == set(), "pinned findings no ignore entry mutes"
    assert ignored - pinned == set(), "ignore entries that mute no pinned finding"


def test_instance_keys_in_the_pin_are_the_codes() -> None:
    """The for_each keys of the secrets and the ECR repositories, as the code has them:
    a new secret or repository is a new finding to review."""
    secrets_tf = (PLATFORM / "secrets.tf").read_text(encoding="utf-8")
    block = secrets_tf[secrets_tf.index("platform_secrets = {") :]
    block = block[: block.index("\n  }\n")]
    secret_keys = set(re.findall(r'^\s+"([a-z0-9-]+)"\s+=', block, re.M))
    ecr_tf = (PLATFORM / "ecr.tf").read_text(encoding="utf-8")
    ecr_keys = set(re.findall(r'"([a-z]+)"', re.search(r"toset\(\[([^\]]*)\]\)", ecr_tf)[1]))  # type: ignore[index]
    pinned = {f["resource"] for _, f in entries()}
    pinned_secrets = {
        m[1]
        for r in pinned
        if (m := re.fullmatch(r'aws_secretsmanager_secret\.platform\["(.+)"\]', r))
    }
    pinned_ecr = {
        m[1] for r in pinned if (m := re.fullmatch(r'aws_ecr_repository\.loom\["(.+)"\]', r))
    }
    assert secret_keys == pinned_secrets and len(secret_keys) == 14
    assert ecr_keys == pinned_ecr == set(ECR)


def table_rows(text: str) -> list[list[str]]:
    """The data rows (cells stripped) of the first Markdown table in `text`, which must be
    one block of `|` lines: a row cut off from its table by other text renders as text."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("|"))
    end = next((i for i in range(start, len(lines)) if not lines[i].startswith("|")), len(lines))
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in lines[start:end]]
    assert set(rows[1][0]) <= {"-"} and rows[1][0], f"no header row: {lines[start : start + 2]}"
    return rows[2:]


def test_the_readme_lists_every_pending_resource_for_the_users_review() -> None:
    """The accepted table holds every check ID the user accepted (and no other); the
    unreviewed table holds exactly the pending resources; no table row sits anywhere else
    in the section (a row cut off from its table renders as text, under whichever heading
    it fell, and reads as reviewed or unreviewed by its place)."""
    readme = (PLATFORM / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## Accepted findings") :]
    section = section[: section.index("\n## ", 1)]
    accepted, pending = section.split("### Muted since M4, NOT reviewed by the user (LM11)")
    accepted_rows, pending_rows = table_rows(accepted), table_rows(pending)
    assert sorted(r[0] for r in accepted_rows) == sorted({c for _, c, _ in USER_ACCEPTED})
    platform_pending = {(c, r) for s, c, r in PENDING_LM11 if s == "infra/aws/platform"}
    assert sorted((r[0], r[2].strip("`")) for r in pending_rows) == sorted(platform_pending)
    in_tables = len(accepted_rows) + len(pending_rows) + 4  # two header and two rule lines
    assert sum(line.startswith("|") for line in section.splitlines()) == in_tables
    assert "poolmgr_lease_writer" not in accepted and "fourteen" not in accepted
    for key in ("pod-ca-next", "poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer"):
        assert key not in accepted, key


# ------------------------------------------------------------------ CI


def test_ci_runs_trivy_without_the_ignore_file_against_the_pin() -> None:
    job = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]["terraform"]
    assert job["strategy"]["matrix"]["dir"] == list(STACKS)
    steps = [str(s.get("run") or "") for s in job["steps"]]
    (step,) = [r for r in steps if "trivy_pin.py" in r]
    assert steps.index(step) == len(steps) - 1
    assert "--ignorefile" not in step
    assert "--include-non-failures" in step and "--format json" in step
    assert "--exit-code 0" in step
    # The job's steps run in the stack's directory: paths go from the workspace.
    assert 'python3 "$GITHUB_WORKSPACE/scripts/trivy_pin.py" --stack "$STACK"' in step
    assert 'pins="$GITHUB_WORKSPACE/.github/terraform/trivy-findings.json"' in step
    # The accepted tree is the infra commit of the 2026-11-19 acceptance.
    assert "accepted=2a52a13b44466b7db4595a25b8ec3aad6f0cfb71" in step
    # ...and its ignore file, the 13 entries the user accepted, from that commit.
    assert 'show "$accepted:.github/terraform/trivyignore.yaml"' in step
    assert '--accepted-ignore "$RUNNER_TEMP/trivy/accepted-trivyignore.yaml"' in step
    assert 'scan "/repo/$STACK" head' in step and 'scan "/runner/accepted/$STACK" accepted' in step
    # The ignore-file step stays as it was.
    (old,) = [r for r in steps if "--ignorefile" in r]
    assert "--exit-code 1" in old
