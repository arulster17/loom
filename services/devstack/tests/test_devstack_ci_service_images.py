"""The CI workflows' `services:` images (owner, 2026-12-09): Docker Hub's official images,
pinned by digest as `<name>:<tag>@sha256:<index digest>`, never a bare tag and no mirror. A
tag can move under CI, so a run would test against bytes nobody chose. How to refresh a
digest: docs/security.md, "CI service images"."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
SECURITY_DOC = ROOT / "docs" / "security.md"

# `<name>:<tag>@sha256:<index digest>` and nothing else: no registry or namespace prefix
# (no `/` at all), so the image is Docker Hub's official one. The tag stays for the reader,
# the digest decides what is pulled.
PINNED = re.compile(
    r"(?P<name>postgres|redis):(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})"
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

Image = tuple[str, str, str, str]  # (workflow file, job, service key, image)


def service_images() -> list[Image]:
    """Every `services:` entry of every workflow."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml")):
        doc: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (doc.get("jobs") or {}).items():
            for key, service in (job.get("services") or {}).items():
                image = service["image"] if isinstance(service, dict) else service
                found.append((path.name, str(job_name), str(key), str(image)))
    return found


def security_section() -> str:
    doc = SECURITY_DOC.read_text(encoding="utf-8")
    section = doc[doc.index("### CI service images") :]
    return section[: section.index("\n## ")]


def job_problems(images: list[Image]) -> list[str]:
    jobs = {(wf, job) for wf, job, _, _ in images}
    problems = []
    if jobs != EXPECTED:
        problems.append(f"jobs with services: {sorted(jobs)}, expected {sorted(EXPECTED)}")
    for wf, job in sorted(EXPECTED):
        keys = sorted(key for w, j, key, _ in images if (w, j) == (wf, job))
        if keys != ["postgres", "redis"]:
            problems.append(f"{wf} {job}: services {keys}")
    return problems


def form_problems(images: list[Image]) -> list[str]:
    problems = []
    for wf, job, key, image in images:
        m = PINNED.fullmatch(image)
        if not m:
            problems.append(
                f"{wf} {job} services.{key}: {image!r} is not <name>:<tag>@sha256:<64 hex>"
            )
        elif m["name"] != key:
            problems.append(f"{wf} {job} services.{key} pulls {m['name']}")
    return problems


def copy_problems(images: list[Image]) -> list[str]:
    """The flake hunt and every PR job test against the same bytes."""
    by_key: dict[str, set[str]] = {}
    for _, _, key, image in images:
        by_key.setdefault(key, set()).add(image)
    return [
        f"services.{key} differs between jobs: {sorted(refs)}"
        for key, refs in sorted(by_key.items())
        if len(refs) != 1
    ]


def doc_problems(images: list[Image], section: str) -> list[str]:
    """The version table and the refresh steps live in docs/security.md: a digest bumped in
    the workflows only would leave that table stale."""
    problems = []
    for wf, job, key, image in images:
        m = PINNED.fullmatch(image)
        if not m:
            problems.append(f"{wf} {job} services.{key}: {image!r} is not pinned")
            continue
        if f"`{m['name']}:{m['tag']}`" not in section:
            problems.append(f"services.{key}: `{m['name']}:{m['tag']}` not in docs/security.md")
        if f"`{m['digest']}`" not in section:
            problems.append(f"services.{key}: `{m['digest']}` not in docs/security.md")
    return problems


def test_the_expected_jobs_have_postgres_and_redis() -> None:
    assert job_problems(service_images()) == []


def test_every_service_image_is_docker_hub_pinned_by_digest() -> None:
    assert form_problems(service_images()) == []


def test_every_copy_of_a_service_image_is_the_same() -> None:
    assert copy_problems(service_images()) == []


def test_the_security_doc_names_each_pinned_digest() -> None:
    assert doc_problems(service_images(), security_section()) == []


# The checks themselves, on made-up input: each must fail what it is there to fail.

PG = "postgres:16@sha256:" + "a" * 64
RD = "redis:7.4-alpine@sha256:" + "b" * 64


def good() -> list[Image]:
    return [
        (wf, job, key, PG if key == "postgres" else RD)
        for wf, job in sorted(EXPECTED)
        for key in ("postgres", "redis")
    ]


def test_the_made_up_good_input_passes_every_check() -> None:
    images = good()
    section = f"`postgres:16` `sha256:{'a' * 64}` `redis:7.4-alpine` `sha256:{'b' * 64}`"
    assert job_problems(images) == []
    assert form_problems(images) == []
    assert copy_problems(images) == []
    assert doc_problems(images, section) == []


@pytest.mark.parametrize(
    "image",
    [
        "postgres:16",  # a bare tag
        "postgres",  # no tag, no digest
        "postgres@sha256:" + "a" * 64,  # no tag for the reader
        "docker.io/library/postgres:16@sha256:" + "a" * 64,  # a registry prefix
        "library/postgres:16@sha256:" + "a" * 64,  # a namespace prefix
        "public.ecr.aws/docker/library/postgres:16@sha256:" + "a" * 64,  # a mirror
        "ghcr.io/postgres:16@sha256:" + "a" * 64,  # another registry
        "postgres:16@sha256:" + "a" * 63,  # a short digest
        "postgres:16@sha256:" + "A" * 64,  # not lowercase hex
        "postgres:16@sha512:" + "a" * 128,  # another algorithm
        "redis:7.4-alpine@sha256:" + "b" * 64,  # the wrong image for the key
    ],
)
def test_the_form_check_fails_anything_but_the_pinned_docker_hub_form(image: str) -> None:
    images = good()
    assert images[0][2] == "postgres"
    images[0] = (*images[0][:3], image)
    assert form_problems(images)


def test_the_copy_check_fails_copies_that_differ() -> None:
    images = good()
    images[0] = (*images[0][:3], "postgres:16@sha256:" + "c" * 64)
    assert copy_problems(images)


def test_the_job_check_fails_a_job_that_lost_its_services() -> None:
    assert job_problems([i for i in good() if i[1] != "web"])
    assert job_problems([i for i in good() if not (i[1] == "web" and i[2] == "redis")])


def test_the_doc_check_fails_a_digest_the_doc_does_not_list() -> None:
    section = f"`postgres:16` `sha256:{'a' * 64}` `redis:7.4-alpine`"
    assert doc_problems(good(), section)
