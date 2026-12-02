"""The request sets in the release (docs/phase1-m4-spec.md §2 P13).

`.github/workflows/images.yml` builds them with `loom-m4-requests build` in the devstack
image the run pushed (it has the bench's code; the checkout is mounted read-only), checks
them with `loom-m4-requests verify`, puts them into the deploy bundle at
`acceptance-requests/<file>` and names each file's sha256 in the manifest's
`acceptance_requests`, the key `loom-deploy apply` reads. The step runs after the images
are pushed and before the manifest is written, uses no action, and passes no credential
into the container. Read as text; the workflow is never dispatched here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
IMAGES = ROOT / ".github" / "workflows" / "images.yml"
DEPLOY_PY = ROOT / "services" / "devstack" / "src" / "loom_devstack" / "deploy.py"
PYPROJECT = ROOT / "services" / "devstack" / "pyproject.toml"
STEP = "Acceptance request sets"


def steps() -> list[dict[str, Any]]:
    doc = yaml.safe_load(IMAGES.read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = doc["jobs"]["images"]["steps"]
    return out


def step(name: str) -> dict[str, Any]:
    found = [s for s in steps() if s.get("name") == name]
    assert len(found) == 1, f"images.yml has {len(found)} steps named {name!r}"
    return found[0]


def test_the_step_builds_verifies_and_places_the_sets() -> None:
    s = step(STEP)
    assert "uses" not in s, "the request sets step runs an action"
    run = s["run"]
    assert "set -euo pipefail" in run
    assert "grep '^devstack=' out/images.txt" in run, "not the devstack image this run pushed"
    assert 'docker pull --quiet "$image"' in run
    assert '-v "$PWD:/repo:ro"' in run, "the checkout is not mounted read-only"
    assert re.search(r"build --repo /repo --out /out/sets --download --cache-dir /data", run)
    assert '--source-commit "$GITHUB_SHA"' in run
    assert "verify --dir /out/sets" in run
    assert "cp out/requests/sets/* deploy/acceptance-requests/" in run
    assert 'echo "REQUESTS_FILES=$files" >> "$GITHUB_ENV"' in run
    assert 'error("no request set files")' in run, "an empty set list would not fail the step"


def test_no_credential_enters_the_container() -> None:
    run = step(STEP)["run"]
    assert "AWS_" not in run and "--env-file" not in run and "HF_TOKEN" not in run
    envs = re.findall(r"-e (\S+)", run)
    assert envs == ["HOME=/tmp"], envs


def test_it_runs_between_the_push_and_the_manifest() -> None:
    names = [s.get("name") for s in steps()]
    assert names.index("Build and push the images") < names.index(STEP)
    assert names.index(STEP) < names.index("Release manifest and bundle")


def test_the_manifest_names_the_sets_and_the_bundle_carries_them() -> None:
    run = step("Release manifest and bundle")["run"]
    assert '--argjson requests "$REQUESTS_FILES"' in run
    assert 'acceptance_requests: {path: "acceptance-requests", files: $requests}' in run
    # The bundle is listed once and each file grepped from the listing: a `tar -tzf |
    # grep -q` pipeline fails under pipefail once the listing is long (run 46886749511).
    assert "listing=$(tar -tzf out/deploy.tar.gz)" in run
    assert re.search(r"^\s*for f in .*acceptance-requests/manifest\.json.*; do$", run, re.M), run
    assert 'grep -qxF -- "$f" <<<"$listing"' in run
    code = "\n".join(ln for ln in run.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"\|\s*grep -q", code), "a `| grep -q` pipeline fails under pipefail"
    assert "(cd deploy && find . -type f" in run, "the bundle is no longer the deploy/ dir"


def test_loom_deploy_reads_the_key_the_workflow_writes() -> None:
    assert 'manifest.get("acceptance_requests")' in DEPLOY_PY.read_text(encoding="utf-8")


def test_the_console_scripts_exist() -> None:
    text = PYPROJECT.read_text(encoding="utf-8")
    assert 'loom-m4-requests = "loom_devstack.m4_requests:main"' in text
    assert 'loom-m4-acceptance = "loom_devstack.m4_acceptance:main"' in text
