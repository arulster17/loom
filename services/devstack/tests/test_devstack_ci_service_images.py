"""The CI workflows' `services:` images (owner, 2026-12-09): pinned by digest and pulled
from ECR Public's copy of Docker Hub's official images, never by a bare Docker Hub tag. A
tag can move under CI, so a run would test against bytes nobody chose. How to refresh a
digest: docs/security.md, "CI service images"."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
SECURITY_DOC = ROOT / "docs" / "security.md"

# `<mirror>/<name>:<tag>@sha256:<index digest>`: the tag stays for the reader, the digest
# decides what is pulled.
PINNED = re.compile(
    r"public\.ecr\.aws/docker/library/(?P<name>[a-z0-9._-]+):(?P<tag>[\w.-]+)"
    r"@(?P<digest>sha256:[0-9a-f]{64})"
)
# The jobs that run the tests against Postgres and Redis: the check must not pass because
# a job lost its services or the workflows could not be found.
EXPECTED = {
    ("ci.yml", "bench"),
    ("ci.yml", "flake-session"),
    ("ci.yml", "web"),
    ("flake-hunt.yml", "suite"),
}


def service_images() -> list[tuple[str, str, str, str]]:
    """(workflow file, job, service key, image) for every `services:` entry."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml")):
        doc: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (doc.get("jobs") or {}).items():
            for key, service in (job.get("services") or {}).items():
                image = service["image"] if isinstance(service, dict) else service
                found.append((path.name, str(job_name), str(key), str(image)))
    return found


def test_the_expected_jobs_have_postgres_and_redis() -> None:
    images = service_images()
    jobs = {(wf, job) for wf, job, _, _ in images}
    assert jobs == EXPECTED, f"jobs with services changed: {sorted(jobs)}"
    for wf, job in EXPECTED:
        keys = sorted(key for w, j, key, _ in images if (w, j) == (wf, job))
        assert keys == ["postgres", "redis"], f"{wf} {job}: services {keys}"


def test_every_service_image_is_the_mirror_pinned_by_digest() -> None:
    for wf, job, key, image in service_images():
        m = PINNED.fullmatch(image)
        assert m, (
            f"{wf} {job} services.{key}: {image!r} is not "
            "public.ecr.aws/docker/library/<name>:<tag>@sha256:<index digest>"
        )
        assert m["name"] == key, f"{wf} {job} services.{key} pulls {m['name']}"


def test_every_copy_of_a_service_image_is_the_same() -> None:
    """The flake hunt and every PR job test against the same bytes."""
    by_key: dict[str, set[str]] = {}
    for _, _, key, image in service_images():
        by_key.setdefault(key, set()).add(image)
    for key, refs in by_key.items():
        assert len(refs) == 1, f"services.{key} differs between jobs: {sorted(refs)}"


def test_the_security_doc_names_each_pinned_digest() -> None:
    """The refresh steps and the version table live in docs/security.md: a digest bumped
    in the workflows only leaves that table stale."""
    doc = SECURITY_DOC.read_text(encoding="utf-8")
    section = doc[doc.index("### CI service images") :]
    section = section[: section.index("\n## ")]
    for _, _, key, image in service_images():
        m = PINNED.fullmatch(image)
        assert m, image
        assert f"`{m['name']}:{m['tag']}`" in section, f"{key}: tag not in docs/security.md"
        assert f"`{m['digest']}`" in section, f"{key}: digest not in docs/security.md"
