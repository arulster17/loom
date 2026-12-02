"""The pinned pod proxy bundle in the release (docs/phase1-m4-spec.md §2 P8).

`.github/workflows/images.yml` builds the bundle from the commit with
`loom-podproxy-bundle --check` (stdlib only, so the runner's python3 runs it from the
source tree), checks its sha256 against config/serving-artifacts.lock, puts it into the
deploy bundle at `podproxy/<file>` and names it in the manifest's `podproxy_bundle`, the
key loom-deploy reads. The step runs before the manifest is written and uses no action.
The `network`-marked test runs the step's command as written (it downloads the pinned
wheels) and checks the bundle against the lock.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
IMAGES = ROOT / ".github" / "workflows" / "images.yml"
DEPLOY_PY = ROOT / "services" / "devstack" / "src" / "loom_devstack" / "deploy.py"
LOCK = ROOT / "config" / "serving-artifacts.lock"


def steps() -> list[dict[str, Any]]:
    doc = yaml.safe_load(IMAGES.read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = doc["jobs"]["images"]["steps"]
    return out


def step(name: str) -> dict[str, Any]:
    found = [s for s in steps() if s.get("name") == name]
    assert len(found) == 1, f"images.yml has {len(found)} steps named {name!r}"
    return found[0]


def test_the_bundle_step_builds_checks_and_places_it() -> None:
    s = step("Pod proxy bundle")
    assert "uses" not in s, "the bundle step runs an action"
    run = s["run"]
    assert "set -euo pipefail" in run
    command = (
        "PYTHONPATH=services/podproxy/src python3 -m loom_podproxy.bundle --check "
        "--out out/podproxy"
    )
    assert command in run, run
    assert "config/serving-artifacts.lock" in run and "sha256sum --check" in run
    assert 'cp "out/podproxy/$file" "deploy/podproxy/$file"' in run
    assert 'echo "PODPROXY_PATH=podproxy/$file" >> "$GITHUB_ENV"' in run
    assert 'echo "PODPROXY_SHA256=$want" >> "$GITHUB_ENV"' in run


def test_it_runs_before_the_manifest_and_the_manifest_names_it() -> None:
    names = [s.get("name") for s in steps()]
    assert names.index("Pod proxy bundle") < names.index("Release manifest and bundle")
    run = step("Release manifest and bundle")["run"]
    assert '--arg podproxy_path "$PODPROXY_PATH" --arg podproxy_sha "$PODPROXY_SHA256"' in run
    assert "podproxy_bundle: {path: $podproxy_path, sha256: $podproxy_sha}" in run
    # The bundle is listed once and each file grepped from the listing: a `tar -tzf |
    # grep -q` pipeline fails under pipefail once the listing is long (run 46886749511).
    assert "listing=$(tar -tzf out/deploy.tar.gz)" in run
    assert re.search(r'^\s*for f in .*"\$PODPROXY_PATH".*; do$', run, re.M), run
    assert 'grep -qxF -- "$f" <<<"$listing"' in run
    code = "\n".join(ln for ln in run.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"\|\s*grep -q", code), "a `| grep -q` pipeline fails under pipefail"
    # The deploy bundle is the deploy/ directory, which now holds podproxy/<file>.
    assert "(cd deploy && find . -type f" in run


def test_loom_deploy_reads_the_key_the_workflow_writes() -> None:
    text = DEPLOY_PY.read_text(encoding="utf-8")
    assert 'manifest.get("podproxy_bundle")' in text


def test_the_bundle_module_is_stdlib_only() -> None:
    """The step runs it with the runner's python3 and no install."""
    src = (ROOT / "services" / "podproxy" / "src" / "loom_podproxy" / "bundle.py").read_text(
        encoding="utf-8"
    )
    imported = set(re.findall(r"^(?:from|import) ([a-z_0-9]+)", src, re.M))
    third_party = {m for m in imported if m not in sys.stdlib_module_names and m != "__future__"}
    assert not third_party, third_party
    init = ROOT / "services" / "podproxy" / "src" / "loom_podproxy" / "__init__.py"
    assert not re.search(r"^(?:from|import) ", init.read_text(encoding="utf-8"), re.M)


@pytest.mark.network
def test_the_steps_command_builds_the_locked_bundle(tmp_path: Path) -> None:
    out = tmp_path / "podproxy"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "services" / "podproxy" / "src")}
    r = subprocess.run(
        [sys.executable, "-m", "loom_podproxy.bundle", "--check", "--out", str(out)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=600,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8"))["podproxy-bundle"]
    data = (out / lock["file"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == lock["sha256"]
